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
    handle_unit: float = 1.0         # each unit after the first
    handle_drop: float = 4.0         # scan the box, put the units in
    # Picking into a basket or trolley handles every line twice more: down onto it at
    # the shelf, then found and picked up again beside the cart. One line rides in the hand.
    stow_s: float = 0.0
    unstow_s: float = 0.0
    unstow_unit: float = 0.0         # each unit after the first, picked up again
    bag_per_box: bool = False        # sorted while walking: one lift and one drop a box
    handle_noise: float = 0.35
    pause_every: float = 2700.0      # a chat or a glass of water
    pause_mean: float = 150.0
    agv_tile_s: float = 1.0          # 1 m/s laden
    turn_s: float = 2.0
    lift_s: float = 5.0
    stall_every: float = 14400.0     # per AGV, driving or not
    stall_mean: float = 60.0
    load_box_s: float = 20.0         # each box put on a cart at the depot
    pack_box_s: float = 7.0          # each box taken off at pack-off
    cross_hold_s: float = 4.0        # a robot stops for someone crossing
    cross_radius_m: float = 3.0      # if it is moving this close to them
    station_noise: float = 0.2

    def but(self, **kw) -> "Physics":
        return replace(self, **kw)

    def calm(self) -> "Physics":
        """No variance at all: the world a forward plan would like."""
        return self.but(walk_speed_sd=0.0, leg_noise=0.0, handle_noise=0.0,
                        pause_every=1e12, stall_every=1e12, station_noise=0.0)


class Agv:
    __slots__ = ("id", "slot", "cart", "dest", "dirn", "wait_from",
                 "next_stall", "phase", "path", "node", "hold")

    def __init__(self, id, slot):
        self.id, self.slot, self.cart = id, slot, None
        self.dest, self.dirn, self.wait_from, self.phase = None, None, None, "idle"
        self.path, self.node = [], None      # nodes still to visit; where it is
        self.next_stall = 0.0
        self.hold = 0.0                      # seconds to wait for a person crossing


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
        self.n_track = len(layout.track)
        self.tile_occ = [None] * (self.n_track + n)      # tiles, then slots
        self.tile_q = [deque() for _ in self.tile_occ]
        self.slot_cart, self.slot_agv = [None] * n, [None] * n
        self.waiting_for: dict[int, list] = {}
        self.go_rounds = 0
        self.stall_once = 0.0
        self.stats = dict(lines=0, walk=0.0, handle=0.0, pause=0.0, wait=0.0,
                          trips=0, metres=0.0, carts=0, stops=0, blocked=0.0,
                          drive=0.0, cycle=0.0, boxes=0, active=0.0,
                          laden=0.0, empty=0.0, crossings=0, held=0, orders=0, extra_trips=0)
        self.hourly: list[int] = []
        self.finished_at = 0.0
        self.left_pick = {}

        by = self.ctl.by_kind
        homes = by["depot"] + (by["pick"] + by["park"] if policy.pack_direct < 1e9
                               else by["park"] + by["pick"])
        if carts > len(homes) - 10:
            raise ValueError("too many carts: keep at least 10 places free, or "
                             "the floor locks solid")
        for i in range(carts):
            self.slot_cart[homes[i]] = i
            self.ctl.add_cart(i, homes[i])
        # AGVs start under the carts in the depot, then in empty parking
        spots = homes[:carts] if agvs <= carts else homes[:agvs]
        self.agvs = [Agv(i, spots[i]) for i in range(agvs)]
        for a in self.agvs:
            a.next_stall = self.rng.expovariate(1 / physics.stall_every)
            self.slot_agv[a.slot] = a.id
            a.node = self.n_track + a.slot
            self.tile_occ[a.node] = a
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
            if self.stats["orders"] >= total:
                self.finished_at = self.now
                return self.now
        raise RuntimeError(f"orders not finished: {self.stats['orders']}/{total} "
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
        n = sum(self.ctl.p.box_count(lines) for _, lines in boxes)
        self.at(self.ph.load_box_s * n * self._noise(self.ph.station_noise), "loaded", cart)
        self.left_pick[cart] = (n, self.now, len(boxes))

    def _do_move(self, agv, slot):
        a = self.agvs[agv]
        assert a.phase == "idle" and a.dest is None, "robot already has a mission"
        a.dest, a.phase = slot, "to_cart"
        self._depart(a)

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
        lay, ph = self.layout, self.ph
        t, m, pt = 0.0, 0.0, w.pt
        for l in trip.lines:
            t += self._walk_t(w, pt, l.pt, t)
            m += lay.metres(pt, l.pt)
            h = (ph.handle_pick + ph.handle_unit * (l.qty - 1)
                 + (ph.stow_s if len(trip.lines) > 1 else 0.0)
                 ) * self._noise(ph.handle_noise)
            self.stats["handle"] += h
            t += h
            pt = l.pt
        if self.rec:
            self.rec.walk(self, w, trip, t)
        first = lay.slot_pt[trip.drops[0][1]]
        t += self._walk_t(w, pt, first, t)
        m += lay.metres(pt, first)
        for l in trip.lines:                      # too big for one go: back again
            for _ in range(math.ceil(l.load - 1e-9) - 1):
                t += self._walk_t(w, first, l.pt, t)
                t += self._walk_t(w, l.pt, first, t)
                m += 2 * lay.metres(first, l.pt)
                h = ph.handle_drop * self._noise(ph.handle_noise)   # one more set-down
                self.stats["handle"] += h
                t += h
                self.stats["extra_trips"] += 1
        w.pt = first
        self.stats["metres"] += m
        self.at(t + self._pause(w, t), "at_drop", w)

    def _walk_t(self, w, a, b, start=0.0):
        """Seconds to walk a leg that begins *start* seconds from now."""
        d = self.layout.dist[a][b]
        t = d / w.speed * self._noise(self.ph.leg_noise)
        for cell, at in self.layout.crossed(a, b):
            self.at(start + t * at / d, "cross", cell)
        self.stats["walk"] += t
        return t

    def _cross(self, cell, _):
        """Somebody steps over the track: moving robots close by stop."""
        lay, r = self.layout, self.ph.cross_radius_m / self.layout.tile_m
        self.stats["crossings"] += 1
        for a in self.agvs:
            if a.dest is not None and a.node < self.n_track and a.hold == 0.0:
                x, y = lay.track[a.node]
                if math.hypot(x - cell[0], y - cell[1]) <= r:
                    a.hold = self.ph.cross_hold_s
                    self.stats["held"] += 1
        return False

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
        ph, twice = self.ph, len(w.trip.lines) > 1
        if ph.bag_per_box and twice:
            h = sum((ph.unstow_s + ph.handle_drop) * self._noise(ph.handle_noise)
                    for _ in {l.box for l in lines})
        else:
            h = sum((ph.handle_drop + (ph.unstow_s + ph.unstow_unit * (l.qty - 1) if twice else 0))
                    * self._noise(ph.handle_noise) for l in lines)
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
            self.stats["metres"] += self.layout.metres(w.pt, nxt)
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
        boxes, t0, orders = self.left_pick[cart]
        self.stats["orders"] += orders
        self.stats["boxes"] += boxes
        self.stats["carts"] += 1
        self.stats["cycle"] += self.now - t0
        self.stats["stops"] += self.ctl.carts[cart].stops
        self.ctl.cart_packed(cart, self.now)
        return True

    # -- AGVs ----------------------------------------------------------------
    def _lifted(self, a, cart):
        a.cart = cart
        self._depart(a)
        return False

    def _depart(self, a):
        """Plan the route and set off. Laden robots keep to the one-way track;
        empty ones may also pass under parked carts."""
        lay = self.layout
        a.path = (lay.laden_path(a.slot, a.dest) if a.cart is not None else
                  lay.empty_path(a.node, a.dest, self._busy_slots()))
        self._next_node(a)

    def _busy_slots(self):
        return {i for i, x in enumerate(self.tile_occ[self.n_track:]) if x is not None}

    def _lock_row(self, a) -> bool:
        """An empty robot about to drive under carts locks the whole stretch,
        and only once it is right beside it: two robots never meet head on,
        and nobody on the track waits for a robot that is stuck behind them."""
        n, lay = self.n_track, self.layout

        def row():
            out = []
            for k in a.path:
                if k < n:
                    break
                out.append(k)
            return out
        free = lambda ks: all(self.tile_occ[k] in (None, a) for k in ks)
        if not free(row()):
            a.path = lay.empty_path(a.node, a.dest, self._busy_slots())
            if not free(row()):                  # its own destination is busy
                a.path = lay.track_path(a.node, a.dest)
        ks = row()
        if ks and not free(ks):
            return a.node < n                    # queue at the slot's own entry
        for k in ks:
            self.tile_occ[k] = a
        return True

    def _release(self, node):
        q = self.tile_q[node]
        if not q:
            self.tile_occ[node] = None
            return
        a = q.popleft()
        self.tile_occ[node] = a
        self.stats["blocked"] += self.now - a.wait_from
        a.wait_from = None
        self._roll(a, node)

    def _next_node(self, a):
        """Take the next node on the route, or queue for it."""
        n = self.n_track
        if a.cart is None and a.path[0] >= n and self.tile_occ[a.path[0]] is not a:
            if not self._lock_row(a):
                self.at(3.0, "retry", a)
                return
        node = a.path[0]
        if node >= n and self.tile_occ[node] is not a:
            holder = self.tile_occ[node]
            parked = holder is not None and holder.slot == node - n
            if a.node < n and (parked or (a.cart is not None and
                                          self.slot_cart[node - n] is not None)):
                self.go_rounds += 1           # slot still taken: do a full lap
                a.path = self.layout.lap(a.dest)
                node = a.path[0]
        ring = self.layout.block_of.get(node)
        if ring and self.layout.block_of.get(a.node) is not ring and (
                self.tile_occ[node] is not None or
                sum(self.tile_occ[t] is not None for t in ring["tiles"]) >= ring["max"]):
            self.stats["blocked"] += 1.0
            self.at(1.0, "retry", a)              # hold outside the ring
            return
        if self.tile_occ[node] is None or self.tile_occ[node] is a:
            self.tile_occ[node] = a
            self._roll(a, node)
        else:
            self.tile_q[node].append(a)
            a.wait_from = self.now

    def _retry(self, a, _):
        self._next_node(a)
        return False

    def _roll(self, a, node):
        lay, n = self.layout, self.n_track
        m = lay.leg_m(a.node, node)
        x, y = lay.node_cell(a.node)
        u, v = lay.node_cell(node)
        size = math.hypot(u - x, v - y) or 1.0
        dirn = ((u - x) / size, (v - y) / size)
        t = m * self.ph.agv_tile_s
        if (a.node >= n) != (node >= n):          # swinging in or out of a slot
            t += self.ph.turn_s
            dirn = None
        elif a.dirn and dirn[0] * a.dirn[0] + dirn[1] * a.dirn[1] < 0.5:
            t += self.ph.turn_s
        a.dirn = dirn
        t += self._stall(a) + a.hold
        a.hold = 0.0
        self.stats["drive"] += t
        self.stats["laden" if a.cart is not None else "empty"] += m
        if self.rec:
            self.rec.agv(self, a, (u, v), t)
        self.at(t, "rolled", a, node)

    def _rolled(self, a, node):
        old, a.node = a.node, node
        a.path.pop(0)
        tell = False
        if a.slot is not None:                    # clear of the slot it stood in
            s, a.slot, tell = a.slot, None, True
            self.slot_agv[s] = None
            if a.cart is not None:
                self.slot_cart[s] = None
            self.ctl.slot_cleared(s, self.now)
        self._release(old)
        if a.path:
            self._next_node(a)
            return tell
        a.slot, a.dest = a.dest, None
        self.slot_agv[a.slot] = a.id
        if a.cart is None:
            a.phase = "idle"
            self.ctl.agv_arrived(a.id, a.slot, self.now)
            return True
        self.at(self.ph.lift_s, "lowered", a)
        return tell

    def _lowered(self, a, _):
        cart, a.cart, a.phase = a.cart, None, "idle"
        self.slot_cart[a.slot] = cart
        self.ctl.cart_arrived(a.id, cart, a.slot, self.now)
        if self.layout.slots[a.slot].kind == "pack":
            self.at(self.ph.pack_box_s * self.left_pick[cart][0]
                    * self._noise(self.ph.station_noise), "packed", cart)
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
        for _, loc, *_ in o:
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
