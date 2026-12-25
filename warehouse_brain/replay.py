"""Record a simulated shift and write it as one self-contained HTML replay.

    python -m warehouse_brain.replay out.html
"""
from __future__ import annotations

import json
import os
import sys

from .economics import Costs


class Recorder:
    """Compact movement log for the window [start, end) seconds."""

    def __init__(self, start: float, end: float) -> None:
        self.a, self.b = start, end
        self.agvs: dict[int, list] = {}
        self.people: dict[int, list] = {}
        self.drops: list = []

    def _in(self, t):
        return self.a - 600 <= t <= self.b

    def agv(self, w, a, cell, dt):
        """AGV *a* starts moving to *cell*, arriving in *dt* seconds."""
        if not self._in(w.now):
            return
        track = self.agvs.setdefault(a.id, [])
        here = w.layout.node_cell(a.node)
        load = -1 if a.cart is None else a.cart
        t0, t1 = round(w.now - self.a, 1), round(w.now + dt - self.a, 1)
        if len(track) > 1:            # extend a straight, unbroken run
            p, q = track[-2], track[-1]
            if (q[0] >= t0 - 0.05 and q[3] == load and p[3] == load
                    and (q[1] - p[1]) * (cell[1] - here[1]) == (q[2] - p[2]) * (cell[0] - here[0])
                    and abs(dt - 1.0) < 0.01 and abs((q[0] - p[0])
                                                     - abs(q[1] - p[1]) - abs(q[2] - p[2])) < 0.2):
                track[-1] = [t1, *cell, load]
                return
        track.append([t0, *here, load])
        track.append([t1, *cell, load])

    def walk(self, w, person, trip, seconds):
        """Lay the whole walk out at even speed along real floor paths."""
        if not self._in(w.now):
            return
        lay = w.layout
        stops = [person.pt] + [l.pt for l in trip.lines] + [lay.slot_pt[trip.drops[0][1]]]
        t, out = w.now - self.a, []
        for i, (p, q) in enumerate(zip(stops, stops[1:])):
            cells = lay.walk_cells(p, q)
            step = lay.dist[p][q] / person.speed / max(1, len(cells) - 1)
            out.append([round(t, 1), *cells[0], i])
            for j in range(1, len(cells)):
                t += step
                last = j == len(cells) - 1
                if last or (cells[j + 1][0] - cells[j][0], cells[j + 1][1] - cells[j][1]) != (
                        cells[j][0] - cells[j - 1][0], cells[j][1] - cells[j - 1][1]):
                    out.append([round(t, 1), *cells[j], i])
            if i < len(trip.lines):
                t += w.ph.handle_pick + (w.ph.stow_s if len(trip.lines) > 1 else 0)
        self.people.setdefault(person.id, []).extend(out)

    def dropped(self, w, person, cart, n):
        if not self._in(w.now):
            return
        slot = w.trip_slot(person)
        x, y = w.layout.slots[slot].cell
        t = round(w.now - self.a, 1)
        self.people.setdefault(person.id, []).append([t, x, y, 0])
        self.drops.append([t, cart, n])


class CartLog:
    """Samples where carts stand, and how full, once every few seconds."""

    def __init__(self, world, rec, every=5.0):
        self.w, self.rec, self.every = world, rec, every
        self.rows: dict[int, list] = {}

    def run(self):
        w, rec = self.w, self.rec
        w.run(rec.a)
        t = 0.0
        while rec.a + t < rec.b:
            w.run(rec.a + t)
            for i, c in w.ctl.carts.items():
                standing = next((s for s in (c.slot,) if s is not None
                                 and w.slot_cart[s] == i), None)
                left = len(c.open) + c.in_hand
                row = [standing if standing is not None else -1, c.state, left, len(c.later)]
                log = self.rows.setdefault(i, [])
                if not log or log[-1][1:] != row:
                    log.append([round(t), *row])
            t += self.every


def record(scenario, start_h=1.0, minutes=30, costs=Costs(), day_starts=0.0) -> dict:
    from .runner import layout_for
    from .world import World
    s, lay = scenario, layout_for(scenario.layout)
    rec = Recorder(start_h * 3600, start_h * 3600 + minutes * 60)
    orders = s.demand.orders(lay, int(400 * s.pickers * (start_h + minutes / 60)), s.seed)
    w = World(lay, s.policy, orders, s.pickers, s.agvs, s.carts,
              list(s.staffing) if s.staffing else None, s.physics, s.seed, rec)
    carts = CartLog(w, rec)
    carts.run()
    x0 = min(c[0] for c in lay.racks) if lay.racks else 0
    return {
        "w": lay.width, "h": lay.height, "x0": x0, "clock": round((day_starts + start_h) * 3600), "secs": minutes * 60,
        "track": lay.track, "edges": lay.data["edges"],
        "spurs": [[i, s.access, s.exit] for i, s in enumerate(lay.slots)], "racks": sorted(lay.racks),
        "slots": [[s.id, s.kind, s.station, *s.cell] for s in lay.slots],
        "agvs": [rec.agvs.get(a.id) or [[0, *lay.slots[a.slot].cell, -1]] for a in w.agvs],
        "people": [rec.people.get(p.id) or [[0, *lay.walk_cells(p.pt, p.pt)[0], 0]] for p in w.people],
        "carts": [carts.rows[i] for i in sorted(carts.rows)],
        "drops": sorted(d for d in rec.drops if d[0] >= 0),
        "cost": {"labour_s": s.pickers * costs.labour_hour / 3600,
                 "kit_per_line": (100 * costs.equipment_day(s.agvs, s.carts) / (s.hours_a_day * w.stats["lines"]
                                     / (start_h + minutes / 60))
                                  + 100 * costs.labour_hour * costs.station_s_per_box / 3600
                                  * w.stats["boxes"] / max(1, w.stats["lines"]))},
    }


TEMPLATE = os.path.join(os.path.dirname(__file__), "replay.html")


def write_html(data: dict, path: str) -> None:
    with open(TEMPLATE, encoding="utf-8") as f:
        page = f.read()
    with open(path, "w", encoding="utf-8") as f:
        f.write(page.replace("/*DATA*/null", json.dumps(data, separators=(",", ":"))))


if __name__ == "__main__":
    from .runner import RECOMMENDED
    out = sys.argv[1] if len(sys.argv) > 1 else "replay.html"
    write_html(record(RECOMMENDED), out)
    print(f"wrote {out}")
