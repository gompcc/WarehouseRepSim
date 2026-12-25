"""The live decision service: the simulator's controller behind HTTP.

    python -m warehouse_brain.service --journal floor-journal.jsonl

Scanners, the WMS and the RCS post events; phones poll for their next walk.
Every accepted event is written to an append-only journal before it is acted
on. On restart the journal is replayed, and because the controller is
deterministic the floor resumes exactly where it stopped.

    POST /event   {"id": "unique", "type": "...", ...}      -> commands issued
    GET  /picker/<id>   current walk for that picker's phone
    GET  /state         carts, robots, slots, backlog
    GET  /alerts        whatever has stopped flowing, worst first
    GET  /health

With ``--tokens`` every request needs ``Authorization: Bearer <token>``, and a
token's role limits what it may send.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import inspect
import json
import math
import os
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from urllib.parse import unquote

from . import controller, policy as policy_module
from .economics import Costs
from .controller import MOVING, Controller
from .layout import Layout
from .policy import Policy
from .rcs import AlreadySent, RcsAdapter, RecordingRcs, Refused


class BadEvent(ValueError):
    """The event contradicts what the engine knows; nothing was changed."""


class WrongJournal(RuntimeError):
    """The journal was written by other code, another policy or another layout."""


ROLES = {"lead": None,              # None: everything
         "wms": {"order"},
         "rcs": {"agv_left", "agv_arrived"},
         "depot": {"cart_loaded", "cart_packed"},
         "picker": {"picker_on", "picker_off", "dropped", "short"}}


def _fingerprint(layout, policy) -> str:
    """Replay works decisions out again, so it needs exactly the same rules."""
    h = hashlib.sha256()
    for m in (controller, policy_module):
        h.update(inspect.getsource(m).encode())
    h.update(inspect.getsource(Brain).encode())
    h.update(repr(policy).encode())
    h.update(json.dumps(layout.data, sort_keys=True).encode())
    return h.hexdigest()[:16]


def _number(v, what, low, high, whole=False):
    if isinstance(v, bool) or not isinstance(v, (int, float, str)):
        raise BadEvent(f"{what} is not a number: {v!r}")
    try:
        x = float(v)
    except ValueError:
        raise BadEvent(f"{what} is not a number: {v!r}") from None
    if not math.isfinite(x) or not low <= x <= high or (whole and x != int(x)):
        raise BadEvent(f"{what} is out of range: {v!r}")
    return x


class Brain:
    """Names in, numbers inside. Thread safe: one event at a time."""

    def __init__(self, layout: Layout, policy: Policy, rcs: RcsAdapter,
                 journal: str | None = None, clock=time.time) -> None:
        problems = layout.validate()
        if problems:
            raise ValueError("layout is unusable: " + "; ".join(problems[:5]))
        self.layout, self.rcs, self.clock = layout, rcs, clock
        self.ctl = Controller(layout, policy)
        self.slot_no = {s.id: i for i, s in enumerate(layout.slots)}
        self.loc_no = {l["id"]: i for i, l in enumerate(layout.locations)}
        self.ids = {"cart": {}, "agv": {}, "picker": {}}      # name -> number
        self.names = {"cart": [], "agv": [], "picker": []}
        self.order_names: list[str] = []
        self.walks: dict[int, dict] = {}
        self.missions: dict[str, dict] = {}                   # by robot name
        self.sent_at: dict[str, float] = {}                   # by robot name
        self.seen: dict[str, list] = {}
        self.costs = Costs()
        self.done_at: deque = deque()                         # (time, lines dropped)
        self.boxes_at: deque = deque()                        # (time, boxes loaded)
        self.shift: dict[int, list] = {}                      # picker -> [on, off or None]
        self.unsent: list[dict] = []
        self.walk_due: dict[int, tuple] = {}                  # started, seconds planned
        self.shorts: list[dict] = []
        self.faults: list[str] = []                           # events that broke the engine
        self.n_missions, self.now = 0, 0.0
        self.lock = threading.RLock()
        self.sending = threading.Lock()          # one sender; never held with self.lock
        self.wake: threading.Event | None = None      # set: a thread does the sending
        rules = _fingerprint(layout, policy)
        self.replaying = False
        self.journal = None
        if journal:
            if os.path.exists(journal):
                self._replay(journal, rules)
            _trim_torn_line(journal)
            self.journal = open(journal, "a", encoding="utf-8")
            if self.journal.tell() == 0:
                self._log({"rules": rules})
            self.flush_rcs()

    def _replay(self, path, rules):
        self.replaying, sent, first = True, set(), True
        with open(path, encoding="utf-8") as f:
            for raw in f:
                try:
                    ev = json.loads(raw)
                except json.JSONDecodeError:
                    break                      # torn final line after a crash
                if first and ev.get("rules") != rules:
                    raise WrongJournal(
                        f"{path} was written with other code, policy or layout. Replaying it "
                        "could forget jobs robots are already doing. Go back to that version, "
                        "or let the robots finish and start a new journal.")
                first = False
                if "sent" in ev:
                    sent.add(ev["sent"])
                elif "rules" not in ev:
                    try:
                        self._apply(ev)
                    except Exception:              # noqa: BLE001 - failed live too
                        pass
        self.replaying = False
        # Decided but never confirmed as sent: send again. Mission ids are
        # stable, so an RCS that de-duplicates on them cannot move twice.
        self.unsent = [m for m in self.missions.values() if m["mission"] not in sent]

    # ------------------------------------------------------------------
    def handle(self, ev: dict) -> list[dict]:
        """Validate, journal, apply, decide. Safe to resend (same ``id``)."""
        with self.lock:
            if not ev.get("id") or not isinstance(ev["id"], (str, int)):
                raise BadEvent("event needs a unique 'id'")
            if ev["id"] in self.seen:
                return self.seen[ev["id"]]
            ev = dict(ev, t=self.clock())
            for k in ("type", "cart", "agv", "picker", "slot", "order", "cart_slot"):
                if k in ev and not isinstance(ev[k], str):
                    raise BadEvent(f"{k} must be text")
            self._check(ev)
            self._log(ev)
            out = self._apply(ev)
        if self.unsent:
            self.wake.set() if self.wake else self.flush_rcs()
        return out

    def _log(self, record):
        if self.journal:
            self.journal.write(json.dumps(record) + "\n")
            self.journal.flush()
            os.fsync(self.journal.fileno())

    def _need(self, ev, kind):
        name = ev.get(kind)
        if name not in self.ids[kind]:
            raise BadEvent(f"unknown {kind}: {name!r}")
        return self.ids[kind][name]

    def _slot(self, ev):
        if ev.get("slot") not in self.slot_no:
            raise BadEvent(f"unknown slot: {ev.get('slot')!r}")
        return self.slot_no[ev["slot"]]

    def _check(self, ev):
        c, t = self.ctl, ev.get("type")
        if t in ("add_cart", "add_agv"):
            kind = t[4:]
            here = c.carts if kind == "cart" else c.agvs     # a mended robot may return
            if not ev.get(kind) or self.ids[kind].get(ev[kind]) in here:
                raise BadEvent(f"{kind} missing or already registered")
            s = self._slot(ev)
            taken = c.slot_cart if kind == "cart" else c.slot_agv
            if taken[s] is not None:
                raise BadEvent(f"slot {ev['slot']} already holds a {kind}")
            if c.slot_res[s] is not None or any(m["slot"] == ev["slot"]
                                                for m in self.missions.values()):
                raise BadEvent(f"slot {ev['slot']} is promised to one on its way")
            if kind == "cart" and self.layout.slots[s].kind == "pack":
                raise BadEvent("register empty carts anywhere but the pack-off")
        elif t == "picker_on":
            if not ev.get("picker"):
                raise BadEvent("picker missing")
            if self.ids["picker"].get(ev["picker"]) in c.pickers:
                raise BadEvent("picker already on shift")
            s = self._slot(ev)
            if self.layout.zone_of_pt[self.layout.slot_pt[s]] < 0:
                raise BadEvent("that slot is not on a picking zone")
        elif t == "picker_off":
            if self._need(ev, "picker") not in c.pickers:
                raise BadEvent("picker is not on shift")
        elif t == "order":
            if not ev.get("order") or not ev.get("lines"):
                raise BadEvent("order needs 'order' and 'lines'")
            if ev["order"] in self.order_names:
                raise BadEvent("order already received")
            if not isinstance(ev["lines"], list):
                raise BadEvent("lines must be a list")
            for l in ev["lines"]:
                if not isinstance(l, dict) or not isinstance(l.get("location"), str):
                    raise BadEvent(f"line without a location: {l!r}")
                if l["location"] not in self.loc_no:
                    raise BadEvent(f"unknown location: {l['location']!r}")
                if not isinstance(l.get("sku"), (str, int)) or l["sku"] == "":
                    raise BadEvent(f"line without a sku: {l!r}")
                _number(l.get("qty", 1), "qty", 1, 100_000, whole=True)
                for k in ("litres", "kg"):
                    if k in l:
                        _number(l[k], k, 0, 100_000)
        elif t == "cart_loaded":
            if c.carts[self._need(ev, "cart")].state != "loading":
                raise BadEvent("cart was not being loaded")
        elif t == "cart_packed":
            if c.carts[self._need(ev, "cart")].state != "packing":
                raise BadEvent("cart is not at pack-off")
        elif t == "agv_left":
            a = c.agvs[self._need(ev, "agv")]
            if not a.busy or a.slot is None:
                raise BadEvent("robot was not due to leave")
        elif t == "agv_arrived":
            a, name = c.agvs[self._need(ev, "agv")], ev["agv"]
            m = self.missions.get(name)
            if m is None or not a.busy:
                raise BadEvent("robot was not driving")
            if ev.get("mission", m["mission"]) != m["mission"]:
                raise BadEvent(f"robot is on {m['mission']}, not {ev['mission']}")
            if m["slot"] != ev.get("slot"):
                raise BadEvent(f"robot was sent to {m['slot']}, not {ev.get('slot')}")
        elif t == "dropped":
            w = self.walks.get(self._need(ev, "picker"))
            if w is None:
                raise BadEvent("picker has no current walk")
            d = w["drops"][w["step"]]
            if d["cart"] != ev.get("cart"):
                raise BadEvent(f"next drop is cart {d['cart']}")
            if c.slot_cart[self.slot_no[d["slot"]]] != self.ids["cart"][d["cart"]]:
                raise BadEvent("that cart has not arrived yet")
        elif t == "cart_moved":
            n, s = self._need(ev, "cart"), self._slot(ev)
            x = c.carts[n]
            if x.state == MOVING or x.agv_coming is not None or x.slot is None:
                raise BadEvent("a robot has a job on that cart: remove the robot first")
            if x.slot == s:
                raise BadEvent("cart is already there")
            if c.hand_slot_problem(n, s):
                raise BadEvent(c.hand_slot_problem(n, s))
        elif t == "agv_removed":
            n = self._need(ev, "agv")
            if n not in c.agvs:
                raise BadEvent("robot is not on the floor")
            m = self.missions.get(ev["agv"])
            if m and m["do"] == "carry":
                if ev.get("cart_slot") not in self.slot_no:
                    raise BadEvent(f"say where cart {m['cart']} is now: 'cart_slot'")
                bad = c.hand_slot_problem(self.ids["cart"][m["cart"]],
                                          self.slot_no[ev["cart_slot"]])
                if bad:
                    raise BadEvent(bad)
        elif t == "short":
            w = self.walks.get(self._need(ev, "picker"))
            if w is None or not any(p["order"] == ev.get("order") and p["sku"] == ev.get("sku")
                                    for p in w["picks"]):
                raise BadEvent("that line is not on this picker's walk")
            _number(ev.get("picked"), "picked", 0, 100_000, whole=True)
        elif t != "tick":
            raise BadEvent(f"unknown event type: {t!r}")

    def _new(self, kind, name):
        self.ids[kind][name] = len(self.names[kind])
        self.names[kind].append(name)
        return self.ids[kind][name]

    def _apply(self, ev) -> list[dict]:
        """If the engine itself breaks, say so in /alerts and answer the same way
        after a restart, rather than leaving the floor with no dispatcher."""
        self.now = ev["t"]
        try:
            return self._do(ev)
        except Exception as e:                     # noqa: BLE001
            self.faults.append(f"{ev['type']} {ev['id']}: {e!r}")
            self.seen[ev["id"]] = []
            raise

    def _do(self, ev) -> list[dict]:
        c, t, now = self.ctl, ev["type"], ev["t"]
        num = lambda k: self.ids[k][ev[k]]
        if t == "add_cart":
            c.add_cart(self._new("cart", ev["cart"]), self._slot(ev))
        elif t == "add_agv":
            c.add_agv(self._new("agv", ev["agv"]), self._slot(ev))
        elif t == "picker_on":
            pt = self.layout.slot_pt[self._slot(ev)]
            c.add_picker(self._new("picker", ev["picker"]), pt, self.layout.zone_of_pt[pt])
            self.shift[num("picker")] = [now, None]
        elif t == "picker_off":
            w = self.walks.pop(num("picker"), None)
            self.walk_due.pop(num("picker"), None)
            self.shift[num("picker")][1] = now
            c.picker_left(num("picker"), w["step"] if w else 0)
        elif t == "cart_moved":
            c.cart_moved(num("cart"), self._slot(ev), now)
            self._redirect(ev["cart"], ev["slot"])
        elif t == "agv_removed":
            c.agv_removed(num("agv"), self.slot_no.get(ev.get("cart_slot")), now)
            m = self.missions.pop(ev["agv"], None)
            self.unsent = [x for x in self.unsent if x is not m]
            if m and m["do"] == "carry":
                self._redirect(m["cart"], ev["cart_slot"])
        elif t == "short":
            self.shorts.append({k: ev[k] for k in ("order", "sku", "picked", "picker")})
        elif t == "order":
            self.order_names.append(ev["order"])
            c.add_order(len(self.order_names) - 1,
                        [(l["sku"], self.loc_no[l["location"]], int(float(l.get("qty", 1))),
                          *((float(l["litres"]), float(l["kg"])) if "litres" in l
                            and "kg" in l else ()))
                         for l in ev["lines"]])
        elif t == "cart_loaded":
            c.cart_loaded(num("cart"), now)
        elif t == "cart_packed":
            c.cart_packed(num("cart"), now)
        elif t == "agv_left":
            c.slot_cleared(c.agvs[num("agv")].slot, now)
        elif t == "agv_arrived":
            if c.agvs[num("agv")].slot is not None:       # its "left" message was lost
                c.slot_cleared(c.agvs[num("agv")].slot, now)
            m = self.missions.pop(ev["agv"])
            self.unsent = [x for x in self.unsent if x is not m]
            s = self.slot_no[m["slot"]]
            if m["do"] == "carry":
                c.cart_arrived(num("agv"), self.ids["cart"][m["cart"]], s, now)
            else:
                c.agv_arrived(num("agv"), s, now)
        elif t == "dropped":
            k = num("picker")
            w = self.walks[k]
            d = w["drops"][w["step"]]
            c.lines_in_box(self.ids["cart"][d["cart"]], len(d["lines"]), now)
            self.done_at.append((now, len(d["lines"])))
            w["step"] += 1
            if w["step"] == len(w["drops"]):
                del self.walks[k], self.walk_due[k]
                c.picker_free(k, self.layout.slot_pt[self.slot_no[d["slot"]]], now)
        out = [self._issue(cmd) for cmd in c.decide(now)]
        self.sent_at.update({m["agv"]: now for m in out if m["do"] in ("move", "carry")})
        self.seen[ev["id"]] = out
        return out

    def _issue(self, cmd) -> dict:
        lay, kind = self.layout, cmd[0]
        if kind == "load":
            _, cart, boxes = cmd
            self.boxes_at.append((self.now, sum(self.ctl.box_count(l) for _, l in boxes)))
            return {"do": "load", "cart": self.names["cart"][cart],
                    "boxes": [self.order_names[o] for o, lines in boxes
                              for _ in range(self.ctl.box_count(lines))]}
        if kind == "walk":
            _, picker, trip = cmd
            w = {"do": "walk", "picker": self.names["picker"][picker], "step": 0,
                 "picks": [{"location": lay.locations[l.loc]["id"], "sku": l.sku,
                            "qty": l.qty, "order": self.order_names[l.order]}
                           for l in trip.lines],
                 "drops": [{"cart": self.names["cart"][cid], "slot": lay.slots[s].id,
                            "lines": [{"sku": l.sku, "qty": l.qty, "box": l.box + 1,
                                       "order": self.order_names[l.order]} for l in ls]}
                           for cid, s, ls in trip.drops]}
            self.walks[picker] = w
            self.walk_due[picker] = (self.now, trip.seconds)
            return w
        self.n_missions += 1
        m = {"do": kind, "mission": f"M{self.n_missions:07d}",
             "agv": self.names["agv"][cmd[1]], "slot": lay.slots[cmd[-1]].id}
        if kind == "carry":
            m["cart"] = self.names["cart"][cmd[2]]
        self.missions[m["agv"]] = m
        self.unsent.append(m)            # sent once the event is safely recorded
        return m

    def _redirect(self, cart, slot):
        for w in self.walks.values():
            for d in w["drops"][w["step"]:]:
                if d["cart"] == cart:
                    d["slot"] = slot

    def flush_rcs(self) -> int:
        """Send what is waiting. One refused job never holds up the other robots,
        and scanners never wait for the RCS: the floor lock is not held meanwhile."""
        with self.sending:
            with self.lock:
                todo = list(self.unsent)
            for m in todo:
                with self.lock:
                    if not any(x is m for x in self.unsent):
                        continue                    # robot was taken off the floor
                try:
                    if m["do"] == "move":
                        self.rcs.move(m["mission"], m["agv"], m["slot"])
                    else:
                        self.rcs.carry(m["mission"], m["agv"], m["cart"], m["slot"])
                except AlreadySent:
                    pass                            # it arrived; only the reply was lost
                except Refused as e:
                    print(f"will retry {m['mission']}: {e}")
                    continue
                except Exception as e:              # noqa: BLE001 - RCS unreachable
                    print(f"RCS send failed, will retry {m['mission']}: {e}")
                    break
                with self.lock:
                    self.unsent = [x for x in self.unsent if x is not m]
                    self._log({"sent": m["mission"]})
            return len(self.unsent)

    # ------------------------------------------------------------------
    def picker_view(self, name: str) -> dict:
        with self.lock:
            k = self.ids["picker"].get(name)
            if k is None or k not in self.ctl.pickers:
                raise KeyError(name)
            return self.walks.get(k) or {"do": "wait"}

    def state(self) -> dict:
        with self.lock:
            c, lay = self.ctl, self.layout
            sid = lambda s: None if s is None else lay.slots[s].id
            return {
                "carts": [{"cart": self.names["cart"][x.id], "state": x.state,
                           "slot": sid(x.slot), "going_to": sid(x.dest),
                           "lines_waiting": len(x.open), "lines_in_hand": x.in_hand,
                           "lines_later": len(x.later)} for x in c.carts.values()],
                "agvs": [{"agv": self.names["agv"][a.id], "slot": sid(a.slot),
                          "mission": self.missions.get(self.names["agv"][a.id])}
                         for a in c.agvs.values()],
                "pickers": {"live": len(c.pickers),       # logged on now
                            "on_a_walk": sum(k.busy for k in c.pickers.values()),
                            "free": sum(not k.busy for k in c.pickers.values())},
                "zone_backlog": c.zone_backlog(), "orders_waiting": len(c.pool),
                "lines_done": c.lines_done, "rcs_unsent": len(self.unsent),
                "short_lines": list(self.shorts),
                "last_hour": self.performance(),
            }

    def performance(self, window_s: float = 3600.0, hours_a_day: float = 14.33) -> dict:
        """The number to run the floor by: lines per pound over the last hour, with
        everybody logged on, box handling, robots and carts all counted."""
        with self.lock:
            now = self.clock()
            start = max(now - window_s, min((s[0] for s in self.shift.values()), default=now))
            hours = (now - start) / 3600
            for q in (self.done_at, self.boxes_at):
                while q and q[0][0] < now - window_s:
                    q.popleft()
            lines, boxes = (sum(n for t, n in q if t >= start)
                            for q in (self.done_at, self.boxes_at))
            people = sum(max(0.0, (now if off is None else off) - max(on, start))
                         for on, off in self.shift.values()) / 3600
            if hours <= 0 or people <= 0:
                return {"minutes": 0.0, "lines_per_hour": None, "lines_per_pound": None,
                        "lines_per_picker_hour": None}
            spend = hours * self.costs.spend_per_hour(
                people / hours, len(self.ctl.agvs), len(self.ctl.carts), boxes / hours,
                hours_a_day)
            return {"minutes": round(hours * 60, 1), "lines_per_hour": round(lines / hours),
                    "lines_per_pound": round(lines / spend, 2),
                    "lines_per_picker_hour": round(lines / people)}

    def alerts(self, robot_s: float = 240.0, finished_s: float = 300.0,
               untouched_s: float = 600.0, silent_s: float = 600.0) -> list[dict]:
        """What a floor lead should walk over to. Robot faults show on the RCS
        screen, not in its replies, so a fault is inferred from no progress."""
        with self.lock:
            now, c, out = self.clock(), self.ctl, []

            def add(why, name, since, slot, limit, do):
                if now - since > limit:
                    out.append({"why": why, "what": name, "slot": slot, "do": do,
                                "minutes": round((now - since) / 60, 1)})
            for name, m in self.missions.items():
                add("robot late", name, self.sent_at[name], m["slot"], robot_s,
                    "read the RCS screen for a fault, then clear the track")
            for k, (since, planned) in self.walk_due.items():
                w = self.walks[k]
                add("picker silent", w["picker"], since, w["drops"][w["step"]]["slot"],
                    max(silent_s, 3 * planned), "find them, or log them off to free the work")
            for f in self.faults[-20:]:
                out.append({"why": "an event broke the engine", "what": f, "slot": None,
                            "minutes": 0.0, "do": "check the floor against /state"})
            for x in c.carts.values():
                if x.slot is None or x.state not in ("picking", "finished"):
                    continue
                name, slot = self.names["cart"][x.id], self.layout.slots[x.slot].id
                since = max(x.since, x.touched)
                if x.open:
                    add("cart neglected", name, since, slot, untouched_s,
                        "send the nearest free picker")
                elif not x.in_hand:
                    add("finished cart not leaving", name, since, slot, finished_s,
                        "check pack-off is being emptied and a robot is free")
            for m in self.unsent:
                add("RCS not accepting jobs", m["mission"], self.sent_at.get(m["agv"], now),
                    m["slot"], 10.0, "check the link to the RCS")
            return sorted(out, key=lambda a: -a["minutes"])


def _trim_torn_line(path):
    """Drop a half-written final line so new events start on a clean one."""
    if not os.path.exists(path):
        return
    with open(path, "rb+") as f:
        data = f.read()
        f.truncate(data.rfind(b"\n") + 1)


def make_handler(brain: Brain, tokens: dict[str, str] | None = None):
    """*tokens*: token -> role, or "picker:NAME" to tie a phone to one person."""
    class Handler(BaseHTTPRequestHandler):
        timeout = 30                                 # a stalled phone frees its thread

        def _role(self):
            """The caller's role, or None after refusing them."""
            if not tokens:
                return "lead"
            given = (self.headers.get("Authorization") or "").removeprefix("Bearer ").encode()
            role = None
            for t, r in tokens.items():
                if hmac.compare_digest(t.encode(), given):
                    role = r
            if role is None:
                self.close_connection = True
                self._reply(401, {"error": "token missing or unknown"})
            return role

        def _reply(self, code, body):
            data = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path == "/health":
                return self._reply(200, {"ok": True, "rcs_unsent": len(brain.unsent)})
            role = self._role()
            if role is None:
                return
            if self.path == "/state":
                self._reply(200, brain.state())
            elif self.path == "/alerts":
                self._reply(200, brain.alerts())
            elif self.path.startswith("/picker/"):
                try:
                    self._reply(200, brain.picker_view(unquote(self.path[8:])))
                except KeyError:
                    self._reply(404, {"error": "unknown picker"})
            else:
                self._reply(404, {"error": "not found"})

        def do_POST(self):
            if self.path != "/event":
                return self._reply(404, {"error": "not found"})
            role = self._role()
            if role is None:
                return
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if n > 1_000_000:
                    return self._reply(413, {"error": "event too large"})
                ev = json.loads(self.rfile.read(n))
                if not isinstance(ev, dict):
                    raise BadEvent("event must be a JSON object")
                kind, _, who = role.partition(":")
                allowed = ROLES[kind]
                if allowed is not None and (ev.get("type") not in allowed or
                                            who and ev.get("picker") != who):
                    return self._reply(403, {"error": "not allowed with this token"})
                self._reply(200, {"commands": brain.handle(ev)})
            except (BadEvent, json.JSONDecodeError) as e:
                self._reply(409 if isinstance(e, BadEvent) else 400, {"error": str(e)})
            except (TimeoutError, ConnectionError):
                self.close_connection = True
            except Exception as e:                  # noqa: BLE001 - keep serving
                self._reply(500, {"error": f"not applied cleanly, see /alerts: {e!r}"})

        def log_message(self, *a):
            pass
    return Handler


def serve(brain: Brain, host="127.0.0.1", port=8080, heartbeat_s=10.0, tokens=None):
    """Serve until interrupted. The heartbeat retries the RCS and re-decides."""
    if not tokens and host not in ("127.0.0.1", "localhost", "::1"):
        raise SystemExit("refusing to open to the network without --tokens")
    httpd = ThreadingHTTPServer((host, port), make_handler(brain, tokens))
    stop = threading.Event()
    brain.wake = threading.Event()

    def send():
        while not stop.is_set():
            brain.wake.wait(heartbeat_s)
            brain.wake.clear()
            brain.flush_rcs()

    def beat():
        while not stop.wait(heartbeat_s):
            try:
                brain.handle({"id": f"tick-{time.time_ns()}", "type": "tick"})
            except Exception as e:                  # noqa: BLE001 - shown in /alerts
                print(f"tick failed: {e!r}")

    threading.Thread(target=send, daemon=True).start()
    threading.Thread(target=beat, daemon=True).start()
    try:
        httpd.serve_forever()
    finally:
        stop.set()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--layout", help="layout JSON (default: the legacy map)")
    ap.add_argument("--journal", default="floor-journal.jsonl")
    ap.add_argument("--host", default="127.0.0.1",
                    help="anything but this computer needs --tokens")
    ap.add_argument("--tokens", help='JSON file: {"long random token": role}, role one of '
                    + ", ".join(ROLES) + ' or "picker:NAME"')
    ap.add_argument("--port", type=int, default=8080)
    a = ap.parse_args()
    from .layout import from_legacy_map
    layout = Layout.from_json(a.layout) if a.layout else from_legacy_map()
    # Shadow mode by default: decisions are recorded, no robot moves. Swap in
    # HikRcs (or your middleware's adapter) once its interface is verified.
    brain = Brain(layout, Policy(), RecordingRcs(), a.journal)
    print(f"decision service on http://{a.host}:{a.port} (shadow mode: no robot commands sent)")
    tokens = None
    if a.tokens:
        with open(a.tokens, encoding="utf-8") as f:
            tokens = json.load(f)
        if not tokens or any(len(t) < 16 or r.partition(":")[0] not in ROLES
                             for t, r in tokens.items()):
            raise SystemExit("--tokens needs tokens of 16+ characters with known roles")
    serve(brain, a.host, a.port, tokens=tokens)


if __name__ == "__main__":
    main()
