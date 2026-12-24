"""The simulated warehouse floor.

Event driven: nothing is ticked, so an eight hour shift runs in seconds. The
world owns the truth (real walking speeds, chats, AGV stalls, tile blocking)
and the ``Controller`` only hears about events, exactly as it would live.
"""
from __future__ import annotations

import heapq
import math
import random
from collections import deque
from dataclasses import dataclass, replace

from .controller import Controller
from .layout import Layout
from .policy import Policy


@dataclass(frozen=True)
class Physics:
    """What the floor is really like. Seconds, metres."""
    walk_speed: float = 1.3          # mean across people
    walk_speed_sd: float = 0.13      # person to person
    leg_noise: float = 0.15          # walk to walk (lognormal sigma)
    handle_pick: float = 6.0         # find, scan location, take the units
    handle_drop: float = 4.0         # scan the box, put the units in
    handle_noise: float = 0.35
    pause_every: float = 2700.0      # a chat or a glass of water
    pause_mean: float = 150.0
    agv_tile_s: float = 1.0          # 1 m/s laden
    turn_s: float = 2.0
    lift_s: float = 5.0
    stall_every: float = 14400.0     # per AGV, driving or not
    stall_mean: float = 60.0
    load_s: float = 60.0             # boxes onto a cart at the depot
    pack_s: float = 20.0             # cart emptied at pack-off
    station_noise: float = 0.2

    def but(self, **kw) -> "Physics":
        return replace(self, **kw)

    def calm(self) -> "Physics":
        """No variance at all: the world a forward plan would like."""
        return self.but(walk_speed_sd=0.0, leg_noise=0.0, handle_noise=0.0,
                        pause_every=1e12, stall_every=1e12, station_noise=0.0)


class Agv:
    __slots__ = ("id", "slot", "tile", "cart", "dest", "dirn", "wait_from",
                 "next_stall", "phase")

    def __init__(self, id, slot):
        self.id, self.slot, self.tile, self.cart = id, slot, None, None
        self.dest, self.dirn, self.wait_from, self.phase = None, None, None, "idle"
        self.next_stall = 0.0


class Person:
    __slots__ = ("id", "pt", "speed", "trip", "step", "next_pause", "t0",
                 "long_pause")

    def __init__(self, id, pt, speed):
        self.id, self.pt, self.speed = id, pt, speed
        self.trip, self.step, self.next_pause, self.t0 = None, 0, 0.0, 0.0
        self.long_pause = 0.0


class World:
    def __init__(self, layout: Layout, policy: Policy, orders: list,
                 pickers: int = 14, agvs: int = 14, carts: int = 30,
                 staffing: list[int] | None = None, physics: Physics = Physics(),
                 seed: int = 1, recorder=None) -> None:
        self.layout, self.ph = layout, physics
        self.rng = random.Random(seed * 1_000_003 + 17)
        self.ctl = Controller(layout, policy)
        self.now, self.seq = 0.0, 0
        self.heap: list[tuple] = []
        self.rec = recorder
        self.orders, self.next_order = _Shared(orders), 0
        n = len(layout.slots)
        self.tile_occ = [None] * len(layout.track)
        self.tile_q = [deque() for _ in layout.track]
        self.slot_cart, self.slot_agv = [None] * n, [None] * n
        self.waiting_for: dict[int, list] = {}
        self.go_rounds = 0
        self.stall_once = 0.0
        self.stats = dict(lines=0, walk=0.0, handle=0.0, pause=0.0, wait=0.0,
                          trips=0, metres=0.0, carts=0, stops=0, blocked=0.0,
                          drive=0.0, cycle=0.0, boxes=0, active=0.0,
                          laden=0.0, empty=0.0)
        self.hourly: list[int] = []
        self.finished_at = 0.0
        self.left_pick = {}

        by = self.ctl.by_kind
        homes = by["depot"] + by["park"] + by["pick"]
        if carts > len(homes):
            raise ValueError("more carts than places to stand them")
        for i in range(carts):
            self.slot_cart[homes[i]] = i
            self.ctl.add_cart(i, homes[i])
        # AGVs start under the carts in the depot, then in empty parking
        spots = homes[:carts] if agvs <= carts else homes[:agvs]
        self.agvs = [Agv(i, spots[i]) for i in range(agvs)]
        for a in self.agvs:
            a.next_stall = self.rng.expovariate(1 / physics.stall_every)
            self.slot_agv[a.slot] = a.id
            self.ctl.add_agv(a.id, a.slot)
        staffing = staffing or staff_zones(layout, orders, pickers)
        self.staffing = staffing
        self.people = []
        for z, k in enumerate(staffing):
            pts = [layout.slot_pt[s] for s in by["pick"]
                   if layout.zone_of_pt[layout.slot_pt[s]] == z]
            for j in range(k):
                sp = min(1.7, max(0.9, self.rng.gauss(physics.walk_speed,
                                                      physics.walk_speed_sd)))
                w = Person(len(self.people), pts[(j * len(pts)) // k], sp)
                w.next_pause = self.rng.expovariate(1 / physics.pause_every)
                self.people.append(w)
                self.ctl.add_picker(w.id, w.pt, z)
        self._feed()
        self.at(30.0, "tick")

    # ------------------------------------------------------------------
    def _tick(self, a, b):
        self.at(30.0, "tick")
        return True

    def at(self, dt, kind, a=None, b=None):
        self.seq += 1
        heapq.heappush(self.heap, (self.now + dt, self.seq, kind, a, b))

    def run(self, until: float) -> None:
        if self.now == 0.0:
            self._decide()
        heap = self.heap
        while heap and heap[0][0] <= until:
            self.now, _, kind, a, b = heapq.heappop(heap)
            if getattr(self, "_" + kind)(a, b):
                self._decide()
        self.now = until

    def run_until_empty(self, limit: float = 48 * 3600) -> float:
        """Run until every order is packed; returns the finish time."""
        total = len(self.orders)
        if self.now == 0.0:
            self._decide()
        while self.heap and self.heap[0][0] <= limit:
            self.now, _, kind, a, b = heapq.heappop(self.heap)
            if getattr(self, "_" + kind)(a, b):
                self._decide()
            if self.stats["boxes"] >= total:
                self.finished_at = self.now
                return self.now
        raise RuntimeError(f"orders not finished: {self.stats['boxes']}/{total} "
                           f"packed at {self.now:.0f}s")

    def _feed(self):
        c = self.ctl
        while len(c.pool) < c.p.order_pool + 6 and self.next_order < len(self.orders):
            c.add_order(self.next_order, self.orders[self.next_order])
            self.next_order += 1

    def _decide(self):
        self._feed()
        for cmd in self.ctl.decide(self.now):
            getattr(self, "_do_" + cmd[0])(*cmd[1:])

    def _noise(self, sigma):
        return math.exp(self.rng.gauss(-sigma * sigma / 2, sigma)) if sigma else 1.0

    # -- commands ----------------------------------------------------------
    def _do_load(self, cart, boxes):
        self.at(self.ph.load_s * self._noise(self.ph.station_noise), "loaded", cart)
        self.left_pick[cart] = (len(boxes), self.now)

    def _do_move(self, agv, slot):
        a = self.agvs[agv]
        assert a.phase == "idle" and a.dest is None, "robot already has a mission"
        a.dest, a.phase = slot, "to_cart"
        self._leave_slot(a)

    def _do_carry(self, agv, cart, slot):
        a = self.agvs[agv]
        assert a.phase == "idle" and self.slot_cart[a.slot] == cart
        if self.ctl.p.rcs_mode == "strict":
            assert self.slot_cart[slot] is None and self.slot_agv[slot] is None, \
                "robot sent to an occupied slot"
        a.dest, a.phase = slot, "carrying"
        self.at(self.ph.lift_s, "lifted", a, cart)

    def _do_walk(self, picker, trip):
        w = self.people[picker]
        w.trip, w.step, w.t0 = trip, 0, self.now
        lay, D, ph = self.layout, self.layout.dist, self.ph
        t, m, pt = 0.0, 0.0, w.pt
        for l in trip.lines:
            t += self._walk_t(w, pt, l.pt)
            m += D[pt][l.pt]
            h = ph.handle_pick * self._noise(ph.handle_noise)
            self.stats["handle"] += h
            t += h
            pt = l.pt
        if self.rec:
            self.rec.walk(self, w, trip, t)
        first = lay.slot_pt[trip.drops[0][1]]
        t += self._walk_t(w, pt, first)
        m += D[pt][first]
        w.pt = first
        self.stats["metres"] += m
        self.at(t + self._pause(w, t), "at_drop", w)

    def _walk_t(self, w, a, b):
        t = self.layout.dist[a][b] / w.speed * self._noise(self.ph.leg_noise)
        self.stats["walk"] += t
        return t

    def _pause(self, w, span):
        if self.now + span < w.next_pause:
            return 0.0
        d = w.long_pause or self.rng.expovariate(1 / self.ph.pause_mean)
        w.long_pause = 0.0
        w.next_pause = self.now + span + d + self.rng.expovariate(1 / self.ph.pause_every)
        self.stats["pause"] += d
        return d

    # -- people ------------------------------------------------------------
    def _at_drop(self, w, _):
        cart, slot, lines = w.trip.drops[w.step]
        if self.slot_cart[slot] != cart:           # cart still on its way
            self.waiting_for.setdefault(cart, []).append((w, self.now))
            return False
        h = sum(self.ph.handle_drop * self._noise(self.ph.handle_noise) for _ in lines)
        self.stats["handle"] += h
        self.at(h, "dropped", w)
        return False

    def _dropped(self, w, _):
        cart, slot, lines = w.trip.drops[w.step]
        self.stats["lines"] += len(lines)
        hr = int(self.now // 3600)
        while len(self.hourly) <= hr:
            self.hourly.append(0)
        self.hourly[hr] += len(lines)
        self.ctl.lines_in_box(cart, len(lines), self.now)
        if self.rec:
            self.rec.dropped(self, w, cart, len(lines))
        w.step += 1
        if w.step < len(w.trip.drops):
            nxt = self.layout.slot_pt[w.trip.drops[w.step][1]]
            self.stats["metres"] += self.layout.dist[w.pt][nxt]
            t = self._walk_t(w, w.pt, nxt)
            w.pt = nxt
            self.at(t, "at_drop", w)
        else:
            self.stats["trips"] += 1
            self.stats["active"] += self.now - w.t0
            w.trip = None
            self.ctl.picker_free(w.id, w.pt, self.now)
        return True

    def trip_slot(self, w):
        return w.trip.drops[w.step][1]

    # -- stations ------------------------------------------------------------
    def _loaded(self, cart, _):
        self.ctl.cart_loaded(cart, self.now)
        return True

    def _packed(self, cart, _):
        boxes, t0 = self.left_pick[cart]
        self.stats["boxes"] += boxes
        self.stats["carts"] += 1
        self.stats["cycle"] += self.now - t0
        self.stats["stops"] += self.ctl.carts[cart].stops
        self.ctl.cart_packed(cart, self.now)
        return True

    # -- AGVs ----------------------------------------------------------------
    def _lifted(self, a, cart):
        a.cart = cart
        self._leave_slot(a)
        return False

    def _claim(self, a, tile) -> bool:
        """Take a track tile, or queue for it (one robot per tile)."""
        if self.tile_occ[tile] is None:
            self.tile_occ[tile] = a
            return True
        self.tile_q[tile].append(a)
        a.wait_from = self.now
        return False

    def _release(self, tile):
        q = self.tile_q[tile]
        if not q:
            self.tile_occ[tile] = None
            return
        a = q.popleft()
        self.tile_occ[tile] = a
        self.stats["blocked"] += self.now - a.wait_from
        a.wait_from = None
        if a.tile is None:
            self._back_out(a, tile)
        else:
            self._roll(a, tile)

    def _leave_slot(self, a):
        tile = self.layout.slots[a.slot].access
        if self._claim(a, tile):
            self._back_out(a, tile)

    def _back_out(self, a, tile):
        t = self.layout.slots[a.slot].spur * self.ph.agv_tile_s + self.ph.turn_s
        t += self._stall(a)
        self.stats["drive"] += t
        if self.rec:
            self.rec.agv(self, a, self.layout.track[tile], t)
        self.at(t, "on_track", a, tile)

    def _on_track(self, a, tile):
        s = a.slot
        a.slot, a.tile, a.dirn = None, tile, None
        self.slot_agv[s] = None
        if a.cart is not None:
            self.slot_cart[s] = None
        self.ctl.slot_cleared(s, self.now)
        self._next_tile(a)
        return True

    def _next_tile(self, a):
        lay, d = self.layout, a.dest
        acc = lay.slots[d].access
        if a.tile == acc:
            if self.slot_agv[d] is None and (a.cart is None or self.slot_cart[d] is None):
                self.slot_agv[d] = a.id
                t = lay.slots[d].spur * self.ph.agv_tile_s + self.ph.turn_s
                self.stats["drive"] += t
                if self.rec:
                    self.rec.agv(self, a, lay.slots[d].cell, t)
                self.at(t, "in_slot", a)
                return
            self.go_rounds += 1               # slot still taken: do a full lap
        nxt = lay.nxt[acc][a.tile]
        if self._claim(a, nxt):
            self._roll(a, nxt)

    def _roll(self, a, tile):
        x, y = self.layout.track[a.tile]
        u, v = self.layout.track[tile]
        dirn = (u - x, v - y)
        t = self.ph.agv_tile_s
        if a.dirn is not None and dirn != a.dirn:
            t += self.ph.turn_s
        a.dirn = dirn
        t += self._stall(a)
        self.stats["drive"] += t
        self.stats["laden" if a.cart is not None else "empty"] += 1
        if self.rec:
            self.rec.agv(self, a, (u, v), t)
        self.at(t, "rolled", a, tile)

    def _rolled(self, a, tile):
        old, a.tile = a.tile, tile
        self._release(old)
        self._next_tile(a)
        return False

    def _in_slot(self, a, _):
        old, a.tile, a.slot, a.dest = a.tile, None, a.dest, None
        self._release(old)
        if a.cart is None:
            a.phase = "idle"
            self.ctl.agv_arrived(a.id, a.slot, self.now)
            return True
        self.at(self.ph.lift_s, "lowered", a)
        return False

    def _lowered(self, a, _):
        cart, a.cart, a.phase = a.cart, None, "idle"
        self.slot_cart[a.slot] = cart
        self.ctl.cart_arrived(a.id, cart, a.slot, self.now)
        if self.layout.slots[a.slot].kind == "pack":
            self.at(self.ph.pack_s * self._noise(self.ph.station_noise), "packed", cart)
        for w, t0 in self.waiting_for.pop(cart, []):
            self.stats["wait"] += self.now - t0
            self.at(0.0, "at_drop", w)
        return True

    def _stall(self, a):
        if self.now < a.next_stall:
            return 0.0
        a.next_stall = self.now + self.rng.expovariate(1 / self.ph.stall_every)
        if self.stall_once:                       # a staged breakdown
            t, self.stall_once = self.stall_once, 0.0
            return t
        return self.rng.expovariate(1 / self.ph.stall_mean)


class _Shared(list):
    """A read-only list that cloned worlds share instead of copying."""
    def __deepcopy__(self, memo):
        return self


def staff_zones(layout, orders, pickers) -> list[int]:
    """Split pickers across zones in proportion to expected work (min 1 each)."""
    pick = [layout.slot_pt[i] for i, s in enumerate(layout.slots) if s.kind == "pick"]
    work = [0.0] * layout.n_zones
    near = {}
    for o in orders[:1500]:
        for _, loc, _ in o:
            pt = layout.loc_pt[loc]
            if pt not in near:
                near[pt] = 14.0 + min(layout.dist[pt][q] for q in pick) / 1.3
            work[layout.zone_of_pt[pt]] += near[pt]
    if pickers < layout.n_zones:
        raise ValueError(f"need at least {layout.n_zones} pickers, one per zone")
    out = [1] * layout.n_zones
    for _ in range(pickers - layout.n_zones):      # give to the most loaded
        z = max(range(layout.n_zones), key=lambda i: work[i] / out[i])
        out[z] += 1
    return out
