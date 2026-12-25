"""Warehouse layout: AGV track graph, cart slots, racking and walking distances.

A layout is plain JSON (see ``Layout.to_json``), so an exact site survey can
replace the approximate legacy map without touching any code. All distances
are derived from geometry: AGVs follow the directed track, pickers walk the
floor around racking and may not step on the track unless a crossing exists.
"""
from __future__ import annotations

import heapq
import json
from collections import deque
from dataclasses import dataclass

INF = 10 ** 6


@dataclass(frozen=True)
class SlotDef:
    """One place a cart can stand."""
    id: str
    kind: str          # 'pick' | 'depot' | 'pack' | 'park'
    station: str       # e.g. 'S1' (empty for parking)
    cell: tuple        # (x, y) tile
    access: int        # index of the track tile AGVs enter from
    spur: float        # metres from there into the slot
    exit: int          # track tile they leave by (often further on)
    spur_out: float


class Layout:
    """Geometry plus precomputed AGV and walking distances (immutable)."""

    def __init__(self, data: dict) -> None:
        self.data = data
        self.name = data["name"]
        self.tile_m = float(data.get("tile_m", 1.0))
        self.width, self.height = data["width"], data["height"]
        self.track = [tuple(c) for c in data["track"]]
        self.succ = [[] for _ in self.track]
        self.edge_m: dict[tuple, float] = {}      # (from, to) -> metres
        for a, b, *length in data["edges"]:
            self.succ[a].append(b)
            self.edge_m[a, b] = float(length[0]) if length else self.tile_m
        self.slots = [SlotDef(s["id"], s["kind"], s.get("station", ""),
                              tuple(s["cell"]), s["access"], s["spur"],
                              s.get("exit", s["access"]),
                              s.get("spur_out", s["spur"]))
                      for s in data["slots"]]
        # Slot-to-slot moves that never touch the track: [slot, slot, metres].
        # "under": empty robots drive beneath parked carts, either way.
        # "cross": straight over the track to the facing slot, laden or not.
        n = len(self.track)
        self.under: dict[tuple, float] = {}
        self.cross: dict[tuple, float] = {}
        for key, table in (("under", self.under), ("cross", self.cross)):
            for a, b, m in data.get(key, []):
                if any(self.slots[i].access == self.slots[i].exit for i in (a, b)):
                    continue      # one doorway: a robot passing through meets
                                  # the cart waiting to come in, head on
                table[a, b] = table[b, a] = float(m)
        # One graph for empty robots: tiles 0..n-1, then slots n..
        self.empty_succ: list[list[tuple]] = [
            [(b, self.edge_m[a, b]) for b in outs] for a, outs in enumerate(self.succ)
        ] + [[(sl.exit, sl.spur_out)] for sl in self.slots]
        for i, sl in enumerate(self.slots):
            self.empty_succ[sl.access].append((n + i, sl.spur))
        for (a, b), m in {**self.under, **self.cross}.items():
            self.empty_succ[n + a].append((n + b, m))
        # Tight rings: at most "max" robots inside, or they lock each other in
        self.blocks = data.get("blocks", [])
        self.block_of = {t: b for b in self.blocks for t in b["tiles"]}
        self.racks = {tuple(c) for c in data["racks"]}
        self.barriers = {tuple(c) for c in data.get("barriers", [])}
        self.crossings = {tuple(c) for c in data.get("crossings", [])}
        self.crossing_penalty_m = float(data.get("crossing_penalty_m", 4.0))
        self.locations = data["locations"]
        self.stations = sorted({s.station for s in self.slots if s.kind == "pick"})
        self._build_track()
        self._build_drive()
        self._build_walk()

    # A layout never changes during a run: sharing it makes cloning a
    # simulated world (Monte Carlo rollouts) cheap.
    def __deepcopy__(self, memo):
        return self

    # -- AGV track ---------------------------------------------------------
    def _build_track(self) -> None:
        n = len(self.track)
        pred = [[] for _ in range(n)]
        for a, outs in enumerate(self.succ):
            for b in outs:
                pred[b].append(a)
        self.nxt: dict[int, list[int]] = {}     # dest -> next hop per tile
        self.track_m: dict[int, list[float]] = {}   # dest -> metres per tile
        for dest in sorted({s.access for s in self.slots}):
            dist, nxt = [INF] * n, [-1] * n
            dist[dest] = 0.0
            heap = [(0.0, dest)]
            while heap:
                d, b = heapq.heappop(heap)
                if d > dist[b]:
                    continue
                for a in pred[b]:
                    nd = d + self.edge_m[a, b]
                    if nd < dist[a] - 1e-9:
                        dist[a], nxt[a] = nd, b
                        heapq.heappush(heap, (nd, a))
            # Next hop from the destination itself = start of a full lap,
            # used when an AGV must go round again because a slot is taken.
            outs = [o for o in self.succ[dest] if dist[o] < INF]
            nxt[dest] = min(outs, key=lambda o: dist[o] + self.edge_m[dest, o]
                            ) if outs else -1
            self.nxt[dest], self.track_m[dest] = nxt, dist

    def _build_drive(self) -> None:
        """Slot-to-slot driving distances, laden and empty: [from][to] metres."""
        n, S = len(self.track), self.slots
        self.laden_m = [[
            0.0 if i == j else self.cross.get((i, j)) or
            a.spur_out + self.track_m[b.access][a.exit] + b.spur
            for j, b in enumerate(S)] for i, a in enumerate(S)]
        self.empty_m, self.empty_prev = [], []
        for i in range(len(S)):
            dist, prev = self.empty_route(n + i)
            self.empty_prev.append(prev)
            self.empty_m.append([dist[n + j] for j in range(len(S))])

    def empty_route(self, src: int, blocked=()) -> tuple[list, list]:
        """Shortest empty drives from node *src*, avoiding *blocked* slots."""
        n = len(self.track)
        size = len(self.empty_succ)
        dist, prev = [INF] * size, [-1] * size
        dist[src] = 0.0
        heap = [(0.0, src)]
        while heap:
            d, a = heapq.heappop(heap)
            if d > dist[a]:
                continue
            for b, m in self.empty_succ[a]:
                if d + m < dist[b] - 1e-9 and not (b >= n and b - n in blocked):
                    dist[b], prev[b] = d + m, a
                    heapq.heappush(heap, (d + m, b))
        return dist, prev

    def empty_path(self, node: int, dst: int, blocked=()) -> list[int]:
        """Nodes after *node* (tiles, or len(track)+slot) up to slot dst."""
        n = len(self.track)

        def walk_back(prev):
            out, c = [], n + dst
            while c >= 0 and c != node:
                out.append(c)
                c = prev[c]
            return out[::-1]
        if node >= n:
            path = walk_back(self.empty_prev[node - n])
            if not any(b >= n and b - n in blocked for b in path[:-1]):
                return path
        return walk_back(self.empty_route(node, set(blocked) - {dst})[1])

    def track_path(self, node: int, dst: int) -> list[int]:
        """The same, keeping to the track until the slot itself."""
        n, acc = len(self.track), self.slots[dst].access
        path = [self.slots[node - n].exit] if node >= n else []
        here = path[-1] if path else node
        while here != acc:
            here = self.nxt[acc][here]
            path.append(here)
        return path + [n + dst]

    def laden_path(self, src: int, dst: int) -> list[int]:
        n, a, b = len(self.track), self.slots[src], self.slots[dst]
        if (src, dst) in self.cross:             # over to the facing slot, but
            return [b.access, n + dst]           # queue for it where all do
        path = [a.exit]
        while path[-1] != b.access:
            path.append(self.nxt[b.access][path[-1]])
        return path + [n + dst]

    def lap(self, dst: int) -> list[int]:
        """From a slot's entry tile, once round the loop and back into it."""
        acc = self.slots[dst].access
        path = [self.nxt[acc][acc]]
        while path[-1] != acc:
            path.append(self.nxt[acc][path[-1]])
        return path + [len(self.track) + dst]

    def leg_m(self, a: int, b: int) -> float:
        """Metres between two neighbouring nodes of a path."""
        n = len(self.track)
        if a < n and b < n:
            return self.edge_m[a, b]
        if a < n:
            return self.slots[b - n].spur
        if b < n:                                # 1 m: stepping across
            sl = self.slots[a - n]
            return sl.spur_out if b == sl.exit else 1.0
        return self.under.get((a - n, b - n)) or self.cross[a - n, b - n]

    def node_cell(self, node: int) -> tuple:
        n = len(self.track)
        return self.track[node] if node < n else self.slots[node - n].cell

    # -- walking -----------------------------------------------------------
    def _build_walk(self) -> None:
        """Distances between every stand point (pick faces + slots), metres."""
        track = set(self.track)
        pts: dict[tuple, int] = {}
        self.loc_pt = [pts.setdefault(tuple(l["stand"]), len(pts))
                       for l in self.locations]
        self.slot_pt = [pts.setdefault(s.cell, len(pts)) for s in self.slots]
        self.points = list(pts)
        w, h = self.width, self.height
        cost = {}
        pad = 1                                   # one tile of floor all round
        for x in range(-pad, w + pad):
            for y in range(-pad, h + pad):
                c = (x, y)
                if c in self.racks or c in self.barriers:
                    continue
                if c in self.crossings:
                    cost[c] = self.tile_m + self.crossing_penalty_m
                elif c not in track:
                    cost[c] = self.tile_m
        uniform = not self.crossings
        self.dist: list[list[float]] = []
        self._cost, self._crossed = cost, []
        for p in self.points:
            if uniform:
                d = _bfs(p, cost, self.tile_m)
            else:
                d, over = _dijkstra(p, cost, self.crossings)
                self._crossed.append({j: over[q] for j, q in enumerate(self.points)
                                      if over.get(q)})
            self.dist.append([d.get(q, INF) for q in self.points])
        # Zones: groups of points mutually reachable on foot
        self.zone_of_pt = [-1] * len(self.points)
        z = 0
        for i in range(len(self.points)):
            if self.zone_of_pt[i] < 0:
                for j, d in enumerate(self.dist[i]):
                    if d < INF:
                        self.zone_of_pt[j] = z
                z += 1
        # Only zones that hold product matter; renumber them 0..k-1
        used = sorted({self.zone_of_pt[p] for p in self.loc_pt})
        remap = {old: i for i, old in enumerate(used)}
        self.zone_of_pt = [remap.get(v, -1) for v in self.zone_of_pt]
        self.n_zones = len(used)

    def crossed(self, a: int, b: int) -> tuple:
        """((track cell, walking cost to reach it), ...) on the way a -> b."""
        return self._crossed[a].get(b, ()) if self._crossed else ()

    def metres(self, a: int, b: int) -> float:
        """Metres really walked: ``dist`` also prices the pause to look."""
        return self.dist[a][b] - self.crossing_penalty_m * len(self.crossed(a, b))

    def walk_cells(self, a: int, b: int) -> list[tuple]:
        """An actual shortest walking path (for the replay viewer)."""
        s, t = self.points[a], self.points[b]
        prev, dist, heap = {s: None}, {s: 0.0}, [(0.0, s)]
        while heap:
            d, c = heapq.heappop(heap)
            if c == t:
                break
            if d > dist[c]:
                continue
            for dx, dy in ((0, 1), (0, -1), (1, 0), (-1, 0)):
                n = (c[0] + dx, c[1] + dy)
                if n in self._cost and d + self._cost[n] < dist.get(n, INF):
                    dist[n], prev[n] = d + self._cost[n], c
                    heapq.heappush(heap, (dist[n], n))
        path, c = [], t if t in prev else None
        while c is not None:
            path.append(c)
            c = prev[c]
        return path[::-1] or [s, t]

    # -- io ----------------------------------------------------------------
    def to_json(self, path: str) -> None:
        with open(path, "w") as f:
            json.dump(self.data, f)

    @classmethod
    def from_json(cls, path: str) -> "Layout":
        with open(path) as f:
            return cls(json.load(f))

    def validate(self) -> list[str]:
        """Problems that would strand a cart, an AGV or a picker."""
        out = []
        pick = [i for i, s in enumerate(self.slots) if s.kind == "pick"]
        for kind in ("pick", "depot", "pack", "park"):
            if not any(s.kind == kind for s in self.slots):
                out.append(f"no '{kind}' slots")
        for a in self.slots:
            for b in self.slots:
                if a is not b and self.track_m[b.access][a.exit] >= INF:
                    out.append(f"AGV cannot drive {a.id} -> {b.id}")
        served = {self.zone_of_pt[self.slot_pt[i]] for i in pick}
        for l, p in zip(self.locations, self.loc_pt):
            if self.zone_of_pt[p] not in served:
                out.append(f"location {l['id']} cannot reach any pick slot on foot")
        return out


def _bfs(src, cost, step):
    dist, q = {src: 0.0}, deque([src])
    while q:
        c = q.popleft()
        nd = dist[c] + step
        x, y = c
        for n in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
            if n in cost and n not in dist:
                dist[n] = nd
                q.append(n)
    return dist


def _dijkstra(src, cost, mark=frozenset()):
    """(distances, marked cells each shortest path steps on)"""
    dist, heap, over = {src: 0.0}, [(0.0, src)], {src: ()}
    while heap:
        d, c = heapq.heappop(heap)
        if d > dist[c]:
            continue
        x, y = c
        for n in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
            if n in cost:
                nd = d + cost[n]
                if nd < dist.get(n, INF):
                    dist[n] = nd
                    over[n] = over[c] + ((n, nd),) if n in mark else over[c]
                    heapq.heappush(heap, (nd, n))
    return dist, over


def from_legacy_map(crossings: bool = False, extra_pick_slots: str = "",
                    no_track: bool = False, extra_pack_slots: int = 0) -> Layout:
    """Convert the original 86x40 tile map (1 tile = 1 m) to a Layout.

    crossings         pickers may cross the track at the gaps between stations
    extra_pack_slots  more drop spots along the pack-off conveyor (up to 4)
    no_track          people walk anywhere (today's floor: no robots running)
    extra_pick_slots  'opposite': the parking bays facing each station are also
                      picked from; 'all': so is every bay along both columns
    """
    from agv_simulation.map_builder import build_graph, build_map
    from agv_simulation.enums import TileType as T
    from agv_simulation.aisles import _layout_locations

    tiles = build_map()
    graph = build_graph(tiles)
    spur_cells = {(x, 6) for x in range(29, 37)} | {
        (x, y) for x in range(63, 67) for y in (5, 6)}
    track = sorted(p for p, t in tiles.items()
                   if t.tile_type == T.HIGHWAY and p not in spur_cells)
    idx = {p: i for i, p in enumerate(track)}
    edges = [[idx[a], idx[b]] for a in track for b in sorted(graph[a]) if b in idx]

    slots, count = [], {}

    def add(kind, station, cell, access, spur):
        key = station or "P"
        count[key] = count.get(key, 0) + 1
        slots.append({"id": f"{key}-{count[key]}", "kind": kind, "station": station,
                      "cell": list(cell), "access": idx[access], "spur": spur})

    station_rows = {}                                    # (highway col, row) -> id
    for (x, y), t in sorted(tiles.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        if t.tile_type == T.PICK_STATION:
            hx = 23 if x < 40 else 52
            station_rows[(hx, y)] = t.station_id
            add("pick", t.station_id, (x, y), (hx, y), 1)
    for (x, y), t in sorted(tiles.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        if t.tile_type != T.PARKING:
            continue
        if t.station_id == "Box_Depot":
            add("depot", "Depot", (x, y), (x, 7), 2)
        elif t.station_id == "Pack_off":
            add("pack", "Pack", (x, y), (x, 7), 3)
        else:
            acc = next((a for a in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1))
                        if a in idx), None)
            if acc is None:
                continue
            opposite = station_rows.get((acc[0], y)) if x in (22, 24, 51, 53) else None
            if (extra_pick_slots == "all" and not opposite and acc[0] in (23, 52)
                    and 9 <= y <= 37):
                row = min((r for c, r in station_rows if c == acc[0]),
                          key=lambda r: (abs(r - y), r))
                near = station_rows[(acc[0], row)]
                # same side of the track as that station, or facing it?
                same = any(t2.station_id == near and t2.tile_type == T.PICK_STATION
                           and p2[0] == x for p2, t2 in tiles.items())
                add("pick", near if same else near + "x", (x, y), acc, 1)
                continue
            if extra_pick_slots and opposite:
                add("pick", opposite + "x", (x, y), acc, 1)
            else:
                add("park", "", (x, y), acc, 1)

    for x in (62, 67, 61, 68)[:extra_pack_slots]:
        add("pack", "Pack", (x, 4), (x, 7), 3)

    locs = [{"id": f"L{l.index:04d}", "level": l.level,
             "stand": [int(round(l.x)), int(l.walkway_row)],
             "rack": [int(round(l.x)), l.run_row]} for l in _layout_locations()]
    racks = [list(p) for p, t in tiles.items() if t.tile_type == T.AISLE_RACK]
    # Pickers may not walk round the outside of the loop between banks: the
    # north end is AGV spawn / depot / pack-off, the south is off the map.
    barriers = [[x, y] for x in range(-1, 88) for y in range(-1, 42)
                if (y < 9 or y > 38) and (x, y) not in idx]
    cross = []
    if crossings:
        for hx, rows in ((23, (9, 16, 22, 28, 34)), (52, (9, 15, 21, 27, 33))):
            cross += [[hx, y] for y in rows]
    penalty = 4.0
    if no_track:
        cross, barriers, penalty = [list(t) for t in track], [], 0.0
    return Layout({"name": "legacy-86x40", "tile_m": 1.0, "width": 86, "height": 40,
                   "track": [list(p) for p in track], "edges": edges, "slots": slots,
                   "racks": racks, "barriers": barriers, "crossings": cross,
                   "crossing_penalty_m": penalty,
                   "locations": locs})
