"""Turn a live-floor export (JSON, millimetres) into a simulator layout.

    python -m warehouse_brain.floor_export export.json graph.json out.json

The export holds AGV points, areas and aisles. It does not (yet) hold the
track itself, so ``graph.json`` supplies the directed edges: ``edges`` as
[from_code, to_code, mm], ``slot_access_directed`` and the list of edges only
empty robots may use. When ``map_edges`` can be exported, use that instead.

What the export does NOT say, and is assumed here:
  * the true length of an aisle (all are drawn 6 m): 0.4 m per shelf column
  * low shelf numbers at the track end, two shelf numbers per column
  * aisles are open at both ends (owner, 25 Dec); people may step over the picking loop anywhere
    (owner, 25 Dec), pausing about 2 s to look each time. ``crossing=False``
    gives the earlier rule: round the south end only
"""
from __future__ import annotations

import json
import math
import sys

from .layout import Layout

CELL = 0.5                               # walking grid, metres
LOOK_M = 2.6                             # looking both ways, as metres of walking
LOOP_FROM = 1                            # rows below the depot track
SHELF_PITCH = 0.4                        # metres of aisle per shelf column
PICK = ("es1", "es2", "ee1", "en1", "en2")
KINDS = {**{a: "pick" for a in PICK}, "box": "depot", "pack": "pack",
         "packpark": "park"}
# Aisles more than 15 m from any pick slot: who serves them is unknown
FAR = ("RR", "BD", "BE", "BF")


def build(export: dict, graph: dict, group: int = 5, top_shelf: int = 80,
          pitch: float = SHELF_PITCH, far_aisles: bool = False,
          open_ends: bool = True, extra_pack: bool = False,
          crossing: bool = True) -> Layout:
    """*group*: slots per planning station (a real station is 18 m long, so
    where a cart stands inside it matters as much as which station it is)."""
    pts = {p["location_code"]: p for p in export["points"]}
    area = {c: p["area_code"] for c, p in pts.items()}
    access = graph["slot_access_directed"]
    empty_only = {tuple(e) for e in graph["evidence"]["empty_only_edges"]}
    mm = {(a, b): m for a, b, m in graph["edges"]}

    use = {}                                             # slot code -> kind
    for c, p in pts.items():
        k = KINDS.get(area[c])
        if k == "pack" and p["element"] != "10" and not extra_pack:
            k = "park"                                   # fifth spot, off-row
        if k:
            use[c] = k
    # The circulating track: everything reachable from, and back to, the loop
    out_, in_ = {}, {}
    for (a, b) in mm:
        if (a, b) in empty_only or a in access or b in access:
            continue
        out_.setdefault(a, []).append(b)
        in_.setdefault(b, []).append(a)

    def reach(nbrs, start):
        seen, todo = {start}, [start]
        while todo:
            for n in nbrs.get(todo.pop(), []):
                if n not in seen:
                    seen.add(n)
                    todo.append(n)
        return seen
    start = access[next(c for c in use if area[c] == "en1")]["in_from"][0]
    x_hi = max(pts[c]["coo_x"] for c in use) + 2000
    x_lo = min(pts[c]["coo_x"] for c in use) - 2000
    track = sorted(c for c in reach(out_, start) & reach(in_, start)
                   if x_lo <= pts[c]["coo_x"] <= x_hi)
    idx = {c: i for i, c in enumerate(track)}

    aisles = [a for a in export["aisles"] if far_aisles or a["aisle"] not in FAR]
    ends = []
    for a in aisles:
        t = math.radians(round(a["angle_deg"] / 90) * 90)
        a = dict(a, dx=round(math.cos(t)), dy=round(math.sin(t)),
                 top=min(a["range_max"], top_shelf if a["range_max"] != 100
                         or a["range_min"] == 50 else 50))
        a["cols"] = (a["top"] - a["range_min"]) // 2 + 1
        a["len"] = a["cols"] * pitch
        ends.append(a)
    xs = [pts[c]["coo_x"] / 1000 for c in track] + [
        a["x"] / 1000 + a["dx"] * a["len"] * s for a in ends for s in (0, 1)]
    ys = [pts[c]["coo_y"] / 1000 for c in [*track, *use]] + [
        a["y"] / 1000 + a["dy"] * a["len"] * s for a in ends for s in (0, 1)]
    x0, y1 = min(xs) - 2, max(ys) + 2

    def cell(x, y):                                      # metres -> grid, y down
        return (round((x - x0) / CELL), round((y1 - y) / CELL))

    def at(c):
        return cell(pts[c]["coo_x"] / 1000, pts[c]["coo_y"] / 1000)

    edges = [[idx[a], idx[b], m / 1000] for (a, b), m in mm.items()
             if a in idx and b in idx]
    slots, names = [], {}
    counts: dict[str, int] = {}
    lane: dict[str, float] = {}

    def leg_mm(a, b):
        return mm.get((a, b)) or 1.17 * math.hypot(
            pts[a]["coo_x"] - pts[b]["coo_x"], pts[a]["coo_y"] - pts[b]["coo_y"])
    order = sorted(use, key=lambda c: (area[c], pts[c]["coo_y"], pts[c]["coo_x"]))
    size = {a: sum(area[c] == a for c in use) for a in PICK}
    for c in order:
        d, x, y = access[c], pts[c]["coo_x"], pts[c]["coo_y"]
        ins = [t for t in d["in_from"] if t in idx]
        outs = [t for t in d["out_to"] if t in idx]
        if use[c] == "park" and not (ins and outs):      # reached past its row
            near = [t for t in track if pts[t]["coo_y"] == 121750]
            ins = ins or [max((t for t in near if pts[t]["coo_x"] < x),
                              key=lambda t: pts[t]["coo_x"])]
            outs = outs or [min((t for t in near if pts[t]["coo_x"] >= x),
                                key=lambda t: pts[t]["coo_x"])]
        for t in [] if outs else d["out_to"]:            # leaves by a lane of its own
            far = leg_mm(c, t)
            while t not in idx and len(out_.get(t, [])) == 1:
                far += leg_mm(t, out_[t][0])
                t = out_[t][0]
            if t in idx:
                outs, lane[c] = [t], far
                break
        if not ins or not outs:
            continue

        def leg(a, b):
            return mm.get((a, b)) or 1.17 * math.hypot(
                pts[a]["coo_x"] - pts[b]["coo_x"], pts[a]["coo_y"] - pts[b]["coo_y"])
        i = min(ins, key=lambda t: leg(t, c))
        tail = lane.get(c, 0.0)
        o = min(outs, key=lambda t: leg(c, t))
        k = counts[area[c]] = counts.get(area[c], 0) + 1
        st = ""
        if use[c] == "pick":
            parts = max(1, round(size[area[c]] / group))
            st = area[c] + "abcdefgh"[(k - 1) * parts // size[area[c]]]
        elif use[c] != "park":
            st = area[c]
        names[c] = len(slots)
        slots.append({"id": f"{area[c]}-{k}", "kind": use[c], "station": st,
                      "cell": list(at(c)), "access": idx[i], "spur": leg(i, c) / 1000,
                      "exit": idx[o], "spur_out": leg(c, o) / 1000 if not tail else tail / 1000})
    under, cross = [], []
    for (a, b), m in mm.items():
        if a in names and b in names and a < b:
            if (a, b) in empty_only or (b, a) in empty_only:
                under.append([names[a], names[b], m / 1000])
            elif area[a] in PICK:
                cross.append([names[a], names[b], m / 1000])

    blocks = _rings(len(track), edges)
    for b in [b for b in blocks if b["max"] == 1]:       # a stub beside the loop:
        for t in b["tiles"]:                             # treat it as slot entry
            pre = [e for e in edges if e[1] == t]
            if len(pre) == 1 and any(s["access"] == t for s in slots):
                for s in slots:
                    if s["access"] == t:
                        s["access"], s["spur"] = pre[0][0], s["spur"] + pre[0][2]
                    if s["exit"] == t:
                        s["exit"] = next(e[1] for e in edges if e[0] == t)
                edges = [e for e in edges if t not in e[:2]]
                break
    blocks = _rings(len(track), edges)

    # Walking over the track is a crossing; nobody walks north of it (depot, pack-off, robots)
    barriers = set()
    for (a, b) in mm:
        if a in idx and b in idx:
            barriers |= _line(at(a), at(b))
    width = cell(max(xs) + 2, 0)[0]
    height = cell(0, min(ys) - 2)[1]
    north = min(c[1] for c in barriers)
    for x in range(-1, width + 1):
        for y in range(-1, height + 1):
            if y < north:
                barriers.add((x, y))

    racks, open_cells, locations = set(), set(), []
    for a in sorted(ends, key=lambda a: a["dy"] != 0):   # racking either side
        bx, by = cell(a["x"] / 1000, a["y"] / 1000)
        dx, dy = a["dx"], -a["dy"]                       # grid steps, y down
        side_of = lambda c, n: (c[0] + n * abs(dy), c[1] + n * abs(dx))
        # Whole grid steps from the mouth: rounding each point on its own left
        # gaps in the shelving that people walked through
        steps = lambda m: int(m / CELL + 0.5)
        last = steps((a["cols"] - 0.5) * pitch)
        # Lengths are assumed. One that would run into another aisle stops short
        # of its shelving: the export shows no way through
        room = next((k for k in range(1, last + 1)
                     if (bx + dx * k, by + dy * k) in open_cells), last + 5) - 4
        squeeze = min(1.0, room / last) if last else 1.0
        last = min(last, room)
        for k in range(last + 1):
            c = (bx + dx * k, by + dy * k)
            open_cells.add(c)
            racks.update(side_of(c, n) for n in (-2, -1, 1, 2))
        if not open_ends:                                # closed right behind the last shelf
            racks.update(side_of((bx + dx * (last + 1), by + dy * (last + 1)), n)
                         for n in (-2, -1, 0, 1, 2))
        for s in range(a["range_min"], a["top"] + 1):
            k = min(last, steps(((s - a["range_min"]) // 2 + 0.5) * pitch * squeeze))
            while (bx + dx * k, by + dy * k) in barriers:       # aisle meets the track
                k -= 1
            c = (bx + dx * k, by + dy * k)
            locations.append({"id": f"{s}{a['aisle']}", "level": 1, "stand": list(c),
                              "rack": list(side_of(c, 1 if s % 2 else -1))})
    slot_cells = {tuple(s["cell"]) for s in slots}
    racks -= open_cells | slot_cells
    over = {c for c in barriers if c[1] >= north + LOOP_FROM} - slot_cells if crossing else set()
    barriers -= over
    barriers -= slot_cells
    return Layout({
        "name": "floor-export", "tile_m": CELL, "width": width, "height": height,
        "track": [list(at(c)) for c in track], "edges": edges, "slots": slots,
        "under": under, "cross": cross, "blocks": blocks, "racks": sorted(map(list, racks)),
        "barriers": sorted(map(list, barriers)), "crossings": sorted(map(list, over)),
        "crossing_penalty_m": LOOK_M, "open_ends": open_ends, "locations": locations})


def _rings(n, edges, longest=8):
    """Groups of tiles on rings so short that a few robots could fill them."""
    succ = [[] for _ in range(n)]
    for a, b, _ in edges:
        succ[a].append(b)
    group, short = {}, {}
    for a in range(n):
        prev, todo = {b: a for b in succ[a]}, list(succ[a])
        while todo and a not in prev:
            t = todo.pop(0)
            for b in succ[t]:
                if b not in prev:
                    prev[b] = t
                    todo.append(b)
        ring, t = [a], prev.get(a)
        while t is not None and t != a:
            ring.append(t)
            t = prev[t]
        if t == a and len(ring) <= longest:
            keys = {group[r] for r in ring if r in group} | {a}
            k = min(keys)
            for r in [*ring, *[x for x, g in group.items() if g in keys]]:
                group[r] = k
            short[k] = min([len(ring)] + [short[x] for x in keys if x in short])
    return [{"tiles": sorted(t for t, g in group.items() if g == k),
             "max": max(1, short[k] - 1)} for k in sorted(set(group.values()))]


def _line(a, b):
    """Grid cells under a straight line (no gap a walker could step through)."""
    (x, y), (u, v) = a, b
    n = max(abs(u - x), abs(v - y), 1)
    return {(round(x + (u - x) * i / n), round(y + (v - y) * i / n))
            for i in range(n + 1)}


if __name__ == "__main__":
    with open(sys.argv[1]) as f, open(sys.argv[2]) as g:
        lay = build(json.load(f), json.load(g))
    for problem in lay.validate():
        print("PROBLEM:", problem)
    lay.to_json(sys.argv[3])
    print(f"{len(lay.track)} track points, {len(lay.slots)} slots, "
          f"{len(lay.locations)} shelves, {lay.n_zones} walking zones -> {sys.argv[3]}")
