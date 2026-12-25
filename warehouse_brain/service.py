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
"""
from __future__ import annotations

import argparse
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .controller import Controller
from .layout import Layout
from .policy import Policy
from .rcs import RcsAdapter, RecordingRcs


class BadEvent(ValueError):
    """The event contradicts what the engine knows; nothing was changed."""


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
        self.unsent: list[tuple] = []
        self.n_missions = 0
        self.lock = threading.RLock()
        self.replaying = False
        self.journal = None
        if journal:
            if os.path.exists(journal):
                self._replay(journal)
            _trim_torn_line(journal)
            self.journal = open(journal, "a", encoding="utf-8")
            self.flush_rcs()

    def _replay(self, path):
        self.replaying, sent = True, set()
        with open(path, encoding="utf-8") as f:
            for raw in f:
                try:
                    ev = json.loads(raw)
                except json.JSONDecodeError:
                    break                      # torn final line after a crash
                if "sent" in ev:
                    sent.add(ev["sent"])
                else:
                    self._apply(ev)
        self.replaying = False
        # Decided but never confirmed as sent: send again. Mission ids are
        # stable, so an RCS that de-duplicates on them cannot move twice.
        self.unsent = [m for m in self.missions.values() if m["mission"] not in sent]

    # ------------------------------------------------------------------
    def handle(self, ev: dict) -> list[dict]:
        """Validate, journal, apply, decide. Safe to resend (same ``id``)."""
        with self.lock:
            if not ev.get("id"):
                raise BadEvent("event needs a unique 'id'")
            if ev["id"] in self.seen:
                return self.seen[ev["id"]]
            ev = dict(ev, t=self.clock())
            self._check(ev)
            self._log(ev)
            return self._apply(ev)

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
            if not ev.get(kind) or ev[kind] in self.ids[kind]:
                raise BadEvent(f"{kind} missing or already registered")
            s = self._slot(ev)
            taken = c.slot_cart if kind == "cart" else c.slot_agv
            if taken[s] is not None:
                raise BadEvent(f"slot {ev['slot']} already holds a {kind}")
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
            for l in ev["lines"]:
                if l.get("location") not in self.loc_no:
                    raise BadEvent(f"unknown location: {l.get('location')!r}")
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
            if m is None or a.slot is not None:
                raise BadEvent("robot was not driving")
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
        elif t != "tick":
            raise BadEvent(f"unknown event type: {t!r}")

    def _new(self, kind, name):
        self.ids[kind][name] = len(self.names[kind])
        self.names[kind].append(name)
        return self.ids[kind][name]

    def _apply(self, ev) -> list[dict]:
        c, t, now = self.ctl, ev["type"], ev["t"]
        num = lambda k: self.ids[k][ev[k]]
        if t == "add_cart":
            c.add_cart(self._new("cart", ev["cart"]), self._slot(ev))
        elif t == "add_agv":
            c.add_agv(self._new("agv", ev["agv"]), self._slot(ev))
        elif t == "picker_on":
            pt = self.layout.slot_pt[self._slot(ev)]
            c.add_picker(self._new("picker", ev["picker"]), pt, self.layout.zone_of_pt[pt])
        elif t == "picker_off":
            self.walks.pop(num("picker"), None)
            c.picker_left(num("picker"))
        elif t == "order":
            self.order_names.append(ev["order"])
            c.add_order(len(self.order_names) - 1,
                        [(l["sku"], self.loc_no[l["location"]], int(l.get("qty", 1)),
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
            m = self.missions.pop(ev["agv"])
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
            w["step"] += 1
            if w["step"] == len(w["drops"]):
                del self.walks[k]
                c.picker_free(k, self.layout.slot_pt[self.slot_no[d["slot"]]], now)
        out = [self._issue(cmd) for cmd in c.decide(now)]
        self.sent_at.update({m["agv"]: now for m in out if m["do"] in ("move", "carry")})
        self.seen[ev["id"]] = out
        return out

    def _issue(self, cmd) -> dict:
        lay, kind = self.layout, cmd[0]
        if kind == "load":
            _, cart, boxes = cmd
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
            return w
        self.n_missions += 1
        m = {"do": kind, "mission": f"M{self.n_missions:07d}",
             "agv": self.names["agv"][cmd[1]], "slot": lay.slots[cmd[-1]].id}
        if kind == "carry":
            m["cart"] = self.names["cart"][cmd[2]]
        self.missions[m["agv"]] = m
        if not self.replaying:
            self._transmit(m)
        return m

    def _transmit(self, m):
        """An RCS outage must not lose a mission: queue it and retry."""
        self.unsent.append(m)
        self.flush_rcs()

    def flush_rcs(self) -> int:
        with self.lock:
            while self.unsent:
                m = self.unsent[0]
                try:
                    if m["do"] == "move":
                        self.rcs.move(m["mission"], m["agv"], m["slot"])
                    else:
                        self.rcs.carry(m["mission"], m["agv"], m["cart"], m["slot"])
                except Exception as e:              # noqa: BLE001 - any RCS fault
                    print(f"RCS send failed, will retry {m['mission']}: {e}")
                    break
                self.unsent.pop(0)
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
            }

    def alerts(self, robot_s: float = 240.0, finished_s: float = 300.0,
               untouched_s: float = 600.0) -> list[dict]:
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
            if self.unsent:
                m = self.unsent[0]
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


def make_handler(brain: Brain):
    class Handler(BaseHTTPRequestHandler):
        def _reply(self, code, body):
            data = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path == "/health":
                self._reply(200, {"ok": True, "rcs_unsent": len(brain.unsent)})
            elif self.path == "/state":
                self._reply(200, brain.state())
            elif self.path == "/alerts":
                self._reply(200, brain.alerts())
            elif self.path.startswith("/picker/"):
                try:
                    self._reply(200, brain.picker_view(self.path[8:]))
                except KeyError:
                    self._reply(404, {"error": "unknown picker"})
            else:
                self._reply(404, {"error": "not found"})

        def do_POST(self):
            if self.path != "/event":
                return self._reply(404, {"error": "not found"})
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if n > 1_000_000:
                    return self._reply(413, {"error": "event too large"})
                ev = json.loads(self.rfile.read(n))
                if not isinstance(ev, dict):
                    raise BadEvent("event must be a JSON object")
                self._reply(200, {"commands": brain.handle(ev)})
            except (BadEvent, json.JSONDecodeError) as e:
                self._reply(409 if isinstance(e, BadEvent) else 400, {"error": str(e)})

        def log_message(self, *a):
            pass
    return Handler


def serve(brain: Brain, host="127.0.0.1", port=8080, heartbeat_s=10.0):
    """Serve until interrupted. The heartbeat retries the RCS and re-decides."""
    httpd = ThreadingHTTPServer((host, port), make_handler(brain))
    stop = threading.Event()

    def beat():
        while not stop.wait(heartbeat_s):
            brain.flush_rcs()
            brain.handle({"id": f"tick-{time.time_ns()}", "type": "tick"})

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
                    help="there is no authentication: keep this on a private network")
    ap.add_argument("--port", type=int, default=8080)
    a = ap.parse_args()
    from .layout import from_legacy_map
    layout = Layout.from_json(a.layout) if a.layout else from_legacy_map()
    # Shadow mode by default: decisions are recorded, no robot moves. Swap in
    # HikRcs (or your middleware's adapter) once its interface is verified.
    brain = Brain(layout, Policy(), RecordingRcs(), a.journal)
    print(f"decision service on http://{a.host}:{a.port} (shadow mode: no robot commands sent)")
    serve(brain, a.host, a.port)


if __name__ == "__main__":
    main()
