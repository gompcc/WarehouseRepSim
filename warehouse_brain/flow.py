"""Where does the flow stop? Second-by-second account of bays and robots.

    python -m warehouse_brain flow --layout floor.json --pickers 12 --agvs 12

Every second a pick bay is spoken for is charged to one cause, so a cart that
sits finished for ten minutes shows up even when the averages look healthy.
"""
from __future__ import annotations

from collections import defaultdict

from .controller import MOVING, PICKING
from .world import World

BAY = {
    "arriving": "reserved, cart still driving there",
    "untouched": "cart there, nobody has started on it",
    "worked": "somebody is fetching or boxing its lines",
    "abandoned": "part picked, nobody on it now",
    "pack full": "finished, no free pack-off position to send it to",
    "no slot": "more to pick, every bay it needs is taken",
    "no robot": "finished, could leave, but no robot assigned yet",
    "robot coming": "finished, its robot is on the way",
    "leaving": "being lifted or waiting to pull out",
    "storing": "holding a cart with nothing left to pick (overflow)",
}


class FlowWorld(World):
    """A World that keeps the books on bays and robots."""

    def __init__(self, *a, after: float = 0.0, **kw):
        self.after = after                      # ignore the warm-up
        self.bay_state: dict[int, tuple] = {}   # slot -> (cause, since)
        self.bay_time = defaultdict(float)
        self.visit: dict[int, dict] = {}
        self.visits: list[dict] = []
        self.tile_wait = defaultdict(float)
        self.robot_waits: list[tuple] = []
        self._waiting: dict[int, tuple] = {}
        super().__init__(*a, **kw)

    # -- bays --------------------------------------------------------------
    def _cause(self, s):
        c = self.ctl
        cid = self.slot_cart[s]
        if cid is None:
            return "arriving" if c.slot_res[s] is not None else None
        k = c.carts[cid]
        if k.state == MOVING:
            return "leaving"
        if k.state != PICKING:
            return "storing"
        if k.in_hand:
            return "worked"
        if k.open:
            v = self.visit.get(s)
            return "abandoned" if v and v["t"]["worked"] else "untouched"
        if k.agv_coming is not None:
            return "robot coming"
        if not c._free("pick" if k.later else "pack", s, self.now):
            return "no slot" if k.later else "pack full"
        return "no robot"

    def _decide(self):
        super()._decide()
        now = self.now
        for s in self.ctl.by_kind["pick"]:
            was, since = self.bay_state.get(s, (None, now))
            cause = self._cause(s)
            if cause == was:
                continue
            if was is not None:
                d = now - max(since, self.after)
                if d > 0:
                    self.bay_time[was] += d
                self.visit[s]["t"][was] += now - since
            if cause is None:
                v = self.visit.pop(s)
                v["left"] = now
                if now > self.after:
                    self.visits.append(v)
            elif was is None or (cause == "arriving" and was != "arriving"):
                if was is not None:
                    self.visits.append(dict(self.visit.pop(s), left=now))
                self.visit[s] = {"slot": s, "from": now, "t": defaultdict(float)}
            self.bay_state[s] = (cause, now)

    # -- robots --------------------------------------------------------------
    def _next_node(self, a):
        super()._next_node(a)
        if a.wait_from is not None and a.id not in self._waiting:
            self._waiting[a.id] = (self.now, a.path[0])

    def _roll(self, a, node):
        w = self._waiting.pop(a.id, None)
        if w and self.now > self.after:
            d = self.now - w[0]
            self.tile_wait[w[1]] += d
            self.robot_waits.append((d, a.id, w[0], self.name(w[1])))
        super()._roll(a, node)

    def _retry(self, a, b):
        self._waiting.setdefault(a.id, (self.now, a.path[0]))
        return super()._retry(a, b)

    def name(self, node):
        return (self.layout.slots[node - self.n_track].id if node >= self.n_track
                else f"track {self.layout.track[node]}")

    # -- the account -----------------------------------------------------------
    def report(self) -> dict:
        q = lambda xs, p: sorted(xs)[min(len(xs) - 1, int(p * len(xs)))] if xs else 0.0
        real = [v for v in self.visits if v["t"].get("worked")]
        done = [sum(v["t"].get(k, 0) for k in
                    ("pack full", "no slot", "no robot", "robot coming", "leaving")) for v in real]
        idle = [v["t"].get("untouched", 0) + v["t"].get("abandoned", 0) for v in real]
        tot = sum(self.bay_time.values()) or 1.0
        span = (self.now - self.after) * len(self.ctl.by_kind["pick"])
        waits = [w[0] for w in self.robot_waits]
        return {
            "bays_in_use": tot / span,
            "share": {k: self.bay_time.get(k, 0.0) / tot for k in BAY},
            "visit_min": {p: q([v["left"] - v["from"] for v in real], x) / 60
                          for p, x in (("median", .5), ("p95", .95), ("worst", 1))},
            "unattended_min": {p: q(idle, x) / 60
                               for p, x in (("median", .5), ("p95", .95), ("worst", 1))},
            "finished_but_there_min": {p: q(done, x) / 60 for p, x in
                                       (("median", .5), ("p95", .95), ("worst", 1))},
            "robot_wait_s": {p: q(waits, x) for p, x in
                             (("median", .5), ("p95", .95), ("worst", 1))},
            "worst_visits": sorted(({"bay": self.layout.slots[v["slot"]].id,
                                     "at_min": round(v["from"] / 60),
                                     "minutes": round((v["left"] - v["from"]) / 60, 1),
                                     **{k: round(x / 60, 1) for k, x in v["t"].items()
                                        if x > 30}} for v in real),
                                   key=lambda v: -v["minutes"])[:8],
            "worst_tiles": [(self.name(n), round(t)) for n, t in
                            sorted(self.tile_wait.items(), key=lambda x: -x[1])[:6]],
        }


def show(r: dict) -> str:
    out = [f"Pick bays spoken for {r['bays_in_use']:.0%} of the time. Of that:"]
    for k, x in sorted(r["share"].items(), key=lambda kv: -kv[1]):
        out.append(f"  {x:6.1%}  {k:<14} {BAY[k]}")
    for k in ("visit_min", "unattended_min", "finished_but_there_min", "robot_wait_s"):
        out.append(f"{k:<24}" + "  ".join(f"{p} {x:.1f}" for p, x in r[k].items()))
    out.append("Longest bay visits (minutes):")
    out += ["  " + ", ".join(f"{k} {x}" for k, x in v.items()) for v in r["worst_visits"]]
    out.append("Robots queue most for: " + ", ".join(f"{n} {t}s" for n, t in r["worst_tiles"]))
    return "\n".join(out)
