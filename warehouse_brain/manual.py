"""Benchmark: today's operation. One person pushes one trolley round the floor.

Each tour carries the same boxes as an AGV cart, starts at the depot, visits
every line in a near-optimal route (nearest neighbour + 2-opt) and ends at
pack-off. Walking speed, handling and pauses match the AGV simulation, so
the comparison isolates the operating model.
"""
from __future__ import annotations

import random

from .economics import Costs
from .policy import Policy
from .runner import Scenario, layout_for


def route(D, start, stops, end):
    left, path, cur = set(stops), [], start
    while left:
        cur = min(left, key=lambda p: (D[cur][p], p))
        left.remove(cur)
        path.append(cur)
    path = [start] + path + [end]
    better = True
    while better:
        better = False
        for i in range(1, len(path) - 2):
            for j in range(i + 1, len(path) - 1):
                a, b, c, d = path[i - 1], path[i], path[j], path[j + 1]
                if D[a][c] + D[b][d] < D[a][b] + D[c][d] - 1e-9:
                    path[i:j + 1] = path[i:j + 1][::-1]
                    better = True
    return sum(D[p][q] for p, q in zip(path, path[1:]))


def manual(s: Scenario, costs: Costs = Costs(), batching: str = "fifo",
           boxes: int = 6, tours: int = 250, handover_s: float = 13.0) -> dict:
    """Lines per person-hour and pence per pick for trolley picking."""
    lay = layout_for(s.layout.split(".json")[0] + ".json:no_track" if ".json" in s.layout
                     else "no_track")            # no robots, so nowhere is closed off
    D, ph = lay.dist, s.physics
    orders = s.demand.orders(lay, 40 * boxes * tours + 4000, s.seed)
    depot = lay.slot_pt[next(i for i, x in enumerate(lay.slots) if x.kind == "depot")]
    pack = lay.slot_pt[next(i for i, x in enumerate(lay.slots) if x.kind == "pack")]
    size = s.policy.box_count
    pool, metres, lines, units, filled = orders[:66], 0.0, 0, 0, 0
    nxt = 66
    for _ in range(tours):
        first = pool.pop(0)
        room = boxes - size(first)
        filled += size(first)
        units += sum(l[2] for l in first)
        pts = [lay.loc_pt[l[1]] for l in first]
        while room > 0:
            fits = [k for k in range(min(60, len(pool))) if size(pool[k]) <= room]
            if not fits:
                break
            i = fits[0]
            if batching == "matched":      # the order that adds least walking
                near = lambda o: sum(min(D[lay.loc_pt[l[1]]][p] for p in pts)
                                     for l in o) / len(o)
                i = min(fits, key=lambda k: near(pool[k]))
            more = pool.pop(i)
            room -= size(more)
            filled += size(more)
            units += sum(l[2] for l in more)
            pts += [lay.loc_pt[l[1]] for l in more]
        while len(pool) < 66:
            pool.append(orders[nxt])
            nxt += 1
        metres += route(D, depot, pts, pack) + D[pack][depot]
        lines += len(pts)
    secs = (metres / ph.walk_speed + lines * (ph.handle_pick + ph.handle_drop)
            + (units - lines) * ph.handle_unit
            + filled * handover_s) * (1 + ph.pause_mean / ph.pause_every)
    rate = lines / secs * 3600
    # Quotable: paid breaks, plus the loading and unloading others do for them
    gross = costs.shift_h / (costs.shift_h - costs.paid_break_min / 60.0)
    others = filled * max(0.0, costs.station_s_per_box - handover_s)
    return {"per_picker_hour": rate,
            "all_in_pence": 100 * costs.labour_hour * gross * (secs + others) / 3600 / lines, "metres_per_line": metres / lines,
            "pence": 100 * costs.labour_hour / rate, "lines_per_tour": lines / tours}
