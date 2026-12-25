"""The decision engine: what should each cart, AGV and picker do next?

It never sees the simulator. It is told what happened (``cart_loaded``,
``agv_arrived``, ``lines_in_box`` ...), and ``decide(now)`` returns commands:

    ("load", cart, boxes)       put these orders on this empty cart
    ("move", agv, slot)         drive empty to a slot and wait under its cart
    ("carry", agv, cart, slot)  lift, drive, lower
    ("walk", picker, trip)      the next walk to show on the picker's phone

The same class therefore runs unchanged in the simulator and on the live
floor. Given the same events it always returns the same commands.
"""
from __future__ import annotations

from itertools import combinations

from .layout import INF, Layout
from .policy import Policy

EMPTY, LOADING, LOADED, MOVING, PICKING, FINISHED, PACKING, PACKED = (
    "empty", "loading", "loaded", "moving", "picking", "finished", "packing",
    "packed")


class Line:
    __slots__ = ("id", "order", "box", "sku", "loc", "pt", "zone", "qty", "cart",
                 "load")

    def __init__(self, id, order, box, sku, loc, pt, zone, qty, cart, load=0.0):
        self.id, self.order, self.box, self.sku = id, order, box, sku
        self.loc, self.pt, self.zone, self.qty, self.cart = loc, pt, zone, qty, cart
        self.load = load             # share of what one walk can carry


class CartState:
    __slots__ = ("id", "state", "slot", "dest", "eta", "agv_coming", "later",
                 "open", "in_hand", "since", "kind_dest", "stops", "loaded_at", "touched",
                 "full")

    def __init__(self, id, slot):
        self.id, self.state, self.slot = id, EMPTY, slot
        self.dest = None          # slot being driven to
        self.eta = 0.0            # expected arrival at dest
        self.agv_coming = None    # AGV assigned to move this cart
        self.later: list[Line] = []   # lines for later stops
        self.open: list[Line] = []    # lines at this stop nobody has taken
        self.in_hand = 0              # lines a picker is currently fetching
        self.since = 0.0              # when it entered this state
        self.full = False             # has orders on it that are not packed yet
        self.touched = 0.0            # when somebody last put a line in it
        self.kind_dest = None         # early-bound destination, if any
        self.stops = 0
        self.loaded_at = 0.0


class Trip:
    """One walk: collect ``lines`` in order, then visit ``drops`` in order."""
    __slots__ = ("lines", "drops", "seconds", "score")

    def __init__(self, lines, drops, seconds, score):
        self.lines = lines        # [Line]
        self.drops = drops        # [(cart_id, slot, [Line])]
        self.seconds = seconds
        self.score = score


class PickerState:
    __slots__ = ("id", "pt", "zone", "busy", "queue", "since", "trip")

    def __init__(self, id, pt, zone):
        self.id, self.pt, self.zone = id, pt, zone
        self.busy, self.queue, self.since, self.trip = False, [], 0.0, None


class AgvState:
    __slots__ = ("id", "slot", "busy", "for_cart", "free_slot", "free_at")

    def __init__(self, id, slot):
        self.id, self.slot, self.busy, self.for_cart = id, slot, False, None
        self.free_slot, self.free_at = None, 0.0   # where / when a carry ends


class Controller:
    def __init__(self, layout: Layout, policy: Policy) -> None:
        self.layout, self.p = layout, policy
        self.carts: dict[int, CartState] = {}
        self.agvs: dict[int, AgvState] = {}
        self.pickers: dict[int, PickerState] = {}
        self.pool: list[tuple[int, list]] = []        # (order id, lines)
        n = len(layout.slots)
        self.slot_cart = [None] * n
        self.slot_agv = [None] * n
        self.slot_res = [None] * n                    # cart on its way here
        self.slot_clear_at = [None] * n               # when it should be empty
        self.by_kind = {k: [i for i, s in enumerate(layout.slots) if s.kind == k]
                        for k in ("pick", "depot", "pack", "park")}
        self.next_line = 0
        self.lines_done = 0
        self.parked = 0
        self.zone_dirty = [True] * layout.n_zones
        self.decisions = {"load": 0, "move": 0, "carry": 0, "walk": 0}
        self.force: tuple | None = None       # (picker, n): take its nth-best walk
        self._plans = plan_tables(layout, policy)
        self._ovec: dict[int, list] = {}

    # ------------------------------------------------------------------
    # What happened
    # ------------------------------------------------------------------
    def add_order(self, order_id: int, lines: list) -> None:
        """lines: [(sku, location index, qty)]"""
        self.pool.append((order_id, lines))

    def add_cart(self, cart: int, slot: int) -> None:
        self.carts[cart] = CartState(cart, slot)
        self.slot_cart[slot] = cart

    def add_agv(self, agv: int, slot: int) -> None:
        self.agvs[agv] = AgvState(agv, slot)
        self.slot_agv[slot] = agv

    def add_picker(self, picker: int, pt: int, zone: int) -> None:
        self.pickers[picker] = PickerState(picker, pt, zone)
        self.zone_dirty[zone] = True

    def cart_loaded(self, cart: int, now: float) -> None:
        c = self.carts[cart]
        c.state, c.since = LOADED, now

    def cart_packed(self, cart: int, now: float) -> None:
        c = self.carts[cart]
        c.state, c.since, c.full = PACKED, now, False

    def slot_cleared(self, slot: int, now: float) -> None:
        """An AGV (with its cart, if carrying) has physically left a slot."""
        agv = self.slot_agv[slot]
        self.slot_agv[slot] = None
        self.slot_clear_at[slot] = None
        if agv is not None:
            a = self.agvs[agv]
            a.slot = None
            cid = self.slot_cart[slot]
            if cid is not None and self.carts[cid].state == MOVING and \
                    self.carts[cid].slot == slot:
                self.slot_cart[slot] = None
                self.carts[cid].slot = None

    def agv_arrived(self, agv: int, slot: int, now: float) -> None:
        """An empty AGV is parked in a slot, ready under any cart there."""
        a = self.agvs[agv]
        a.slot, a.busy, a.for_cart, a.free_slot = slot, False, None, None
        self.slot_agv[slot] = agv

    def cart_arrived(self, agv: int, cart: int, slot: int, now: float) -> None:
        """Cart lowered into its slot; the AGV stays underneath, idle."""
        self.agv_arrived(agv, slot, now)
        self._cart_down(cart, slot, now)

    def _cart_down(self, cart, slot, now):
        c = self.carts[cart]
        c.slot, c.dest, c.agv_coming, c.since, c.eta = slot, None, None, now, now
        self.slot_cart[slot] = cart
        self.slot_res[slot] = None
        kind = self.layout.slots[slot].kind
        if kind == "pick" and not (c.open or c.in_hand or c.later or c.full):
            c.state = EMPTY          # overflow storage: nothing to pick or pack
        elif kind == "pick":
            c.state = PICKING
            self.zone_dirty[self.layout.zone_of_pt[self.layout.slot_pt[slot]]] = True
        elif kind == "pack":
            c.state = PACKING
        else:                        # parked mid-route, or empty
            c.state = LOADED if c.later else FINISHED if c.full else EMPTY

    def lines_in_box(self, cart: int, n: int, now: float) -> None:
        c = self.carts[cart]
        c.in_hand -= n
        c.touched = now
        self.lines_done += n

    def picker_free(self, picker: int, pt: int, now: float) -> None:
        k = self.pickers[picker]
        k.pt, k.busy, k.since, k.trip = pt, False, now, None
        self.zone_dirty[k.zone] = True

    def picker_left(self, picker: int, dropped: int = 0) -> None:
        """Picker logged off or went silent: hand their unfinished work back.
        *dropped*: how many of the current walk's drops they had already made."""
        k = self.pickers.pop(picker)
        back = [ls for _, _, ls in k.trip.drops[dropped:]] if k.trip else []
        for ls in back + [t.lines for t in k.queue]:
            for l in ls:
                c = self.carts[l.cart]
                c.in_hand -= 1
                c.open.append(l)
        self.zone_dirty[k.zone] = True

    # -- put right by hand -------------------------------------------------
    def hand_slot_problem(self, cart: int, slot: int) -> str | None:
        """Why a person may not put this cart in that slot, or None if they may."""
        c, kind = self.carts[cart], self.layout.slots[slot].kind
        if self.slot_cart[slot] not in (None, cart) or self.slot_res[slot] not in (None, cart):
            return "that slot is taken or promised to another cart"
        if (c.open or c.in_hand) and kind != "pick":
            return "that cart is still being picked: put it in a pick slot"
        if c.state == LOADING and kind != "depot" or c.state == PACKING and kind != "pack":
            return f"that cart is still {c.state}"
        if kind == "pack" and c.state != PACKING and (c.later or not c.full):
            return "only finished carts may go to the pack-off"
        return None

    def cart_moved(self, cart: int, slot: int, now: float) -> None:
        """A person pushed a cart that no robot was working on to another slot."""
        c = self.carts[cart]
        self.slot_cart[c.slot] = None
        if c.state in (LOADING, PACKING):
            c.slot, self.slot_cart[slot] = slot, cart
        else:
            self._cart_down(cart, slot, now)
        self._redirect(cart, slot)

    def agv_removed(self, agv: int, cart_slot: int | None, now: float) -> int | None:
        """A robot failed and was taken off the floor. A cart it was carrying was
        put down by hand in *cart_slot*. Returns that cart, if there was one."""
        a, moved = self.agvs.pop(agv), None
        if a.slot is not None:
            self.slot_agv[a.slot] = self.slot_clear_at[a.slot] = None
        for c in self.carts.values():
            if c.agv_coming != agv:
                continue
            c.agv_coming = None
            if c.state == MOVING:
                self.slot_res[c.dest] = None
                if c.slot is not None:
                    self.slot_cart[c.slot] = None
                self._cart_down(c.id, cart_slot, now)
                self._redirect(c.id, cart_slot)
                moved = c.id
            elif c.kind_dest:
                self.slot_res[c.kind_dest[0]] = c.kind_dest = None
        return moved

    def _redirect(self, cart, slot):
        """Walks already under way must drop at the cart's new place."""
        for k in self.pickers.values():
            for t in ([k.trip] if k.trip else []) + k.queue:
                t.drops = [(c, slot if c == cart else s, ls) for c, s, ls in t.drops]

    # ------------------------------------------------------------------
    # What to do next
    # ------------------------------------------------------------------
    def decide(self, now: float) -> list[tuple]:
        out: list[tuple] = []
        self._load_carts(now, out)
        self._move_carts(now, out)
        self._send_pickers(now, out)
        for cmd in out:
            self.decisions[cmd[0]] += 1
        return out

    # -- building carts ----------------------------------------------------
    def _load_carts(self, now, out):
        for s in self.by_kind["depot"]:
            cid = self.slot_cart[s]
            if cid is None or not self.pool:
                continue
            c = self.carts[cid]
            if c.state != EMPTY:
                continue
            boxes = self._choose_orders()
            c.state, c.since, c.stops, c.loaded_at = LOADING, now, 0, now
            c.full = True
            c.later = []
            first, per = 0, self.p.lines_per_box
            for oid, lines in boxes:
                for n, (sku, loc, qty, *size) in enumerate(lines):
                    b = first + (size[2] if len(size) > 2 else n // per if per else 0)
                    load = max(size[0] / self.p.carry_litres,
                               size[1] / self.p.carry_kg) if size else 0.0
                    pt = self.layout.loc_pt[loc]
                    c.later.append(Line(self.next_line, oid, b, sku, loc, pt,
                                        self.layout.zone_of_pt[pt], qty, cid, load))
                    self.next_line += 1
                first += self.box_count(lines)
            out.append(("load", cid, boxes))

    def _order_vec(self, oid, lines):
        v = self._ovec.get(oid)
        if v is None:
            v = self._ovec[oid] = self._plans.vector([l[1] for l in lines])
        return v

    def _choose_orders(self):
        """Oldest order first, then the orders that share most of its route,
        until the cart has no room for another whole order."""
        chosen = [self.pool.pop(0)]
        room = self.p.boxes_per_cart - self.box_count(chosen[0][1])
        acc = self._order_vec(*chosen[0]) if self.p.match_orders else None
        while room > 0 and len(chosen) < self.p.orders_per_cart:
            fits = [i for i, (_, lines) in enumerate(self.pool[:self.p.order_pool])
                    if self.box_count(lines) <= room]
            if not fits:
                break
            i = fits[0]
            if self.p.match_orders:
                plans, best = self._plans, -1e18
                base = plans.cost(acc)
                for k in fits:
                    v = self._order_vec(*self.pool[k])
                    saving = base + plans.cost(v) - plans.cost_sum(acc, v)
                    if saving > best:
                        best, i = saving, k
            o = self.pool.pop(i)
            if self.p.match_orders:
                acc = plans.add(acc, self._order_vec(*o))
            room -= self.box_count(o[1])
            chosen.append(o)
        for oid, _ in chosen:
            self._ovec.pop(oid, None)
        return chosen

    def box_count(self, lines) -> int:
        return self.p.box_count(lines)

    # -- moving carts --------------------------------------------------------
    def _slot_ok(self, s, eta):
        """May a laden cart be sent to slot *s*, arriving in *eta* seconds?"""
        if self.slot_res[s] is not None:
            return False
        if self.slot_cart[s] is None and self.slot_agv[s] is None:
            return True
        if self.p.rcs_mode == "predict":
            t = self.slot_clear_at[s]
            return t is not None and t + self.p.predict_margin <= eta
        return False

    def drive_s(self, a: int, b: int) -> float:
        """Expected seconds to carry a cart from slot a to b (no lift/lower)."""
        return self.layout.laden_m[a][b] * self.p.agv_tile_s + 4.0

    def reach_s(self, a: int, b: int) -> float:
        """Expected seconds for an empty robot: it may pass under carts."""
        return self.layout.empty_m[a][b] * self.p.agv_tile_s + 4.0

    def _free(self, kind, src, now):
        lift = self.p.lift_s
        return [s for s in self.by_kind[kind]
                if self._slot_ok(s, now + lift + self.drive_s(src, s))]

    def zone_backlog(self):
        """Lines waiting on each zone's floor (including carts on the way)."""
        b = [0] * self.layout.n_zones
        for c in self.carts.values():
            if c.open or c.in_hand:
                s = c.slot if c.slot is not None and c.state == PICKING else c.dest
                if s is not None:
                    z = self.layout.zone_of_pt[self.layout.slot_pt[s]]
                    if z >= 0:
                        b[z] += len(c.open) + c.in_hand
        return b

    def _best_stop(self, c, free, load):
        """Best free pick slot for this cart's remaining lines.

        Returns (score, slot, lines for that stop) or None.
        """
        p, lay, plans = self.p, self.layout, self._plans
        vec = plans.vector([l.loc for l in c.later])
        by_station = {}
        for s in free:
            by_station.setdefault(plans.station_idx[lay.slots[s].station], s)
        best = None
        for z in {l.zone for l in c.later}:
            zb, _ = plans.zone_best(vec, z, None)
            for st in plans.zone_stations[z]:
                s = by_station.get(st)
                if s is None:
                    continue
                cost, subset = plans.zone_best(vec, z, st)
                score = (cost - zb + p.w_travel * self.drive_s(c.slot, s)
                         + p.w_load * load[z])
                if best is None or score < best[0]:
                    best = (score, s, z, st, subset)
        if best is None:
            return None
        score, s, z, st, subset = best
        mine = [l for l in c.later
                if l.zone == z and plans.owner(l.loc, subset) == st]
        if not mine:                 # never stop for nothing
            mine = [l for l in c.later if l.zone == z]
        return score, s, mine

    def _choose_dest(self, c, now, load):
        """(slot, lines for the stop or None, score) for a cart ready to move."""
        p = self.p
        if c.state in (PICKING, LOADED) and c.later:
            free = self._free("pick", c.slot, now)
            r = self._best_stop(c, free, load) if free else None
            if r:
                return r[1], r[2], r[0]
            # Every slot it needs is full. Holding its own slot while it
            # waits can lock the whole floor (all carts waiting for each
            # other), so after a while it gives the slot up and parks.
            if c.state == PICKING and now - c.since >= p.park_after:
                free = self._free("park", c.slot, now)
                if free:
                    return (min(free, key=lambda s: (self.drive_s(c.slot, s), s)),
                            None, 0.0)
            return None
        if c.state == PICKING:
            # A pack-off position is taken from the moment a cart sets off, so
            # long drives starve it: queue next door and go in when one clears.
            free = self._free("pack", c.slot, now)
            queue = sum(1 for x in self.carts.values() if x.state == FINISHED)
            near = min(free, key=lambda s: (self.drive_s(c.slot, s), s), default=None)
            park = self._free("park", c.slot, now) if p.pack_direct < 1e9 else []
            if near is not None and len(free) > queue and (
                    not park or self.drive_s(c.slot, near) <= p.pack_direct):
                return near, None, 0.0
            if park:
                return min(park, key=lambda s: (self.drive_s(c.slot, s), s)), None, 0.0
            return None
        kind = {FINISHED: "pack", LOADED: "pack", PACKED: "depot",
                EMPTY: "depot"}[c.state]
        free = self._free(kind, c.slot, now)
        if not free and c.state == PACKED and now - c.since >= p.overflow_after and (
                len(self._free("pack", c.slot, now)) <= 1):
            free = self._free("park", c.slot, now)
            if p.pack_direct < 1e9 and len(free) <= 4:   # kept for the pack queue
                free = []
            if not free:                                 # overflow: spare pick bays
                free = self._spare_bays(c.slot, now)
        if not free:
            return None
        return min(free, key=lambda s: (self.drive_s(c.slot, s), s)), None, 0.0

    def _spare_bays(self, slot, now, keep=2):
        """Pick bays that may store an empty cart. Stored carts must leave
        every station *keep* working bays, or loaded carts could never get in."""
        free = self._free("pick", slot, now)
        if not self.pool and not any(c.later or c.state == LOADED
                                     for c in self.carts.values()):
            return free                # nothing left to pick: every bay is spare
        if len(free) < 10:
            return []
        open_ = {}
        for i in self.by_kind["pick"]:
            cart = self.slot_cart[i] if self.slot_cart[i] is not None else self.slot_res[i]
            c = None if cart is None else self.carts[cart]
            stored = c is not None and not (c.open or c.in_hand or c.later or c.full) and (
                c.state in (EMPTY, PACKED, MOVING))
            st = self.layout.slots[i].station
            open_[st] = open_.get(st, 0) + (not stored)
        return [i for i in free if open_[self.layout.slots[i].station] > keep]

    def _move_carts(self, now, out):
        p, lay = self.p, self.layout
        ready = []
        floor = 0
        # A cart stored elsewhere must not take the depot bay that a cart
        # still blocking the pack-off needs
        emptied = any(c.state == PACKED for c in self.carts.values())
        for c in self.carts.values():
            if c.open or c.in_hand or (c.later and c.state in (PICKING, MOVING)):
                floor += 1               # finished carts must not hold up new work
            if c.state == PICKING:
                if not c.open and c.in_hand == 0:
                    ready.append((0, c.since, c))
                elif (p.precall > 0 and not c.open and c.agv_coming is None
                      and self.slot_agv[c.slot] is None):
                    ready.append((4, c.since, c))
            elif c.state == FINISHED:
                ready.append((0, c.since, c))
            elif c.state == PACKED:
                ready.append((1, c.since, c))
            elif c.state == LOADED:
                ready.append((2, c.since, c))
            elif c.state == EMPTY and lay.slots[c.slot].kind != "depot" and not (
                    p.stored_last and emptied):
                ready.append((3, c.since, c))
        if not ready:
            return
        load = [b / max(1, sum(1 for k in self.pickers.values() if k.zone == z)) / 10.0
                for z, b in enumerate(self.zone_backlog())]
        limit = min(len(self.by_kind["pick"]) - p.reserve_slots,
                    max(1, round(p.wip_per_picker * max(1, len(self.pickers)))))
        # Carts already called but not yet lifted count towards the limit
        floor += sum(1 for c in self.carts.values()
                     if c.state == LOADED and c.agv_coming is not None)
        idle = [a for a in self.agvs.values() if not a.busy and a.slot is not None]

        ready.sort(key=lambda r: (r[0], r[1], r[2].id))
        # 1. A robot is already under the cart: no empty driving at all.
        calls, cands = [], []
        for prio, since, c in ready:
            if prio == 4:
                self._precall(c, now, idle, out)
            elif prio == 2:
                if c.agv_coming is not None and self.slot_agv[c.slot] != c.agv_coming:
                    continue                         # its AGV is still driving
                d = c.kind_dest or self._choose_dest(c, now, load)
                if d:                                # best-suited cart first
                    cands.append((d[2] - 0.05 * (now - since), c.id, since, c))
            elif self.slot_agv[c.slot] is not None:
                self._advance(c, now, load, out)
            elif c.agv_coming is None:
                calls.append((prio, since, c))
        cands.sort()
        for _, _, since, c in cands:
            called = c.agv_coming is not None
            if not called and floor >= limit:
                continue
            if self.slot_agv[c.slot] is not None:
                if self._advance(c, now, load, out) and not called:
                    floor += 1
            else:
                calls.append((2, since, c))
                floor += 1
        # 2. Everything else needs a robot to drive over: match by cost.
        idle = [a for a in idle if not a.busy]
        self._match(calls, idle, now, load, out)

    def _match(self, calls, idle, now, load, out):
        """Repeatedly pick the cheapest (cart, robot) pair."""
        p = self.p
        if not calls or not idle:
            return
        busy = [a for a in self.agvs.values() if a.busy and a.free_slot is not None]
        keep = {}
        for a in idle:                   # what leaving its current cart costs
            cid = self.slot_cart[a.slot]
            c = self.carts[cid] if cid is not None else None
            if c is None:
                keep[a.id] = 0.0
            elif c.agv_coming == a.id:
                keep[a.id] = INF
            elif c.state == PICKING:
                keep[a.id] = max(0.0, p.stay_value - 8.0 * (3 * len(c.open) + c.in_hand))
            else:
                keep[a.id] = p.pack_stay if c.state in (FINISHED, PACKING, PACKED) else p.stay_value
        pairs = []
        for prio, since, c in calls:
            soon = min((max(0.0, a.free_at - now) + self.reach_s(a.free_slot, c.slot)
                        for a in busy), default=INF) if p.wait_closer else INF
            gain = (p.w_unblock if prio == 0 else p.w_unpack if prio == 1 else 0.0) + p.w_wait * (now - since)
            for a in idle:
                d = self.reach_s(a.slot, c.slot)
                if keep[a.id] < INF and d <= soon + 10.0:
                    pairs.append((d + keep[a.id] - gain, c.id, a.id, c, a))
        pairs.sort(key=lambda x: x[:3])
        used = set()
        for _, cid, aid, c, a in pairs:
            if cid in used or -1 - aid in used:
                continue
            dest = self._choose_dest(c, now, load)
            if dest is None:
                used.add(cid)
                continue
            if not p.late_bind:                      # reserve the destination now
                c.kind_dest = dest
                self.slot_res[dest[0]] = c.id
            used.add(cid)
            used.add(-1 - aid)
            self._call(a, c, out)

    def _precall(self, c, now, idle, out):
        """Send an empty AGV early so it is there when the last pick lands."""
        free = [a for a in idle if not a.busy and self.slot_cart[a.slot] is None]
        if not free:
            return
        a = min(free, key=lambda a: (self.reach_s(a.slot, c.slot), a.id))
        expected = max((k.since + k.trip.seconds for k in self.pickers.values()
                        if k.trip and any(d[0] == c.id for d in k.trip.drops)),
                       default=now)
        if expected - now <= self.reach_s(a.slot, c.slot) + self.p.precall:
            self._call(a, c, out)

    def _call(self, a, c, out):
        a.busy, a.for_cart, a.free_slot = True, c.id, None
        c.agv_coming = a.id
        out.append(("move", a.id, c.slot))

    def _advance(self, c, now, load, out) -> bool:
        """Carry a cart that has an idle AGV underneath, if it can go."""
        a = self.agvs[self.slot_agv[c.slot]]
        if a.busy or a.slot != c.slot:
            return False
        dest = c.kind_dest or self._choose_dest(c, now, load)
        if dest is None:
            return False
        c.kind_dest = None
        self._carry(a, c, dest[0], dest[1], now, out)
        return True

    def _carry(self, a, c, s, mine, now, out):
        lay = self.layout
        a.busy, a.for_cart = True, c.id
        c.agv_coming = a.id
        self.slot_res[s] = c.id
        self.slot_clear_at[c.slot] = now + self.p.lift_s + 4.0
        c.eta = now + 2 * self.p.lift_s + self.drive_s(c.slot, s)
        a.free_slot, a.free_at = s, c.eta
        c.dest, c.state, c.since = s, MOVING, now
        if lay.slots[s].kind == "park":
            self.parked += 1
        if mine is not None:
            ids = {l.id for l in mine}
            c.open = list(mine)
            c.later = [l for l in c.later if l.id not in ids]
            c.stops += 1
            self.zone_dirty[lay.zone_of_pt[lay.slot_pt[s]]] = True
        out.append(("carry", a.id, c.id, s))

    # -- sending pickers -------------------------------------------------------
    def _send_pickers(self, now, out):
        for z, dirty in enumerate(self.zone_dirty):
            if not dirty:
                continue
            self.zone_dirty[z] = False
            idle = [k for k in self.pickers.values() if k.zone == z and not k.busy]
            for k in list(idle):                       # committed plan first
                if k.queue:
                    self._start(k, k.queue.pop(0), now, out)
                    idle.remove(k)
            while idle:
                work = self._open_work(z, now)
                if not work:
                    break
                best = None
                for k in idle:
                    nth = 0
                    if self.force and self.force[0] == k.id:
                        nth, self.force = self.force[1], None
                    t = self._best_trip(k.pt, work, now, self.p.lookahead, nth=nth)
                    if t and (best is None or t.score < best[1].score):
                        best = (k, t)
                if best is None:
                    break
                k, t = best
                idle.remove(k)
                self._reserve(t)
                self._start(k, t, now, out)
                pt, when = self.layout.slot_pt[t.drops[-1][1]], now + t.seconds
                for _ in range(self.p.freeze - 1):     # commit further ahead
                    work = self._open_work(z, when)
                    t2 = self._best_trip(pt, work, when, 1) if work else None
                    if not t2:
                        break
                    self._reserve(t2)
                    k.queue.append(t2)
                    pt = self.layout.slot_pt[t2.drops[-1][1]]
                    when += t2.seconds

    def _open_work(self, z, now):
        """[(cart, slot, wait seconds until it is there, open lines)]"""
        lay, out = self.layout, []
        for c in self.carts.values():
            if not c.open:
                continue
            if c.state == PICKING:
                s, wait = c.slot, 0.0
            elif c.state == MOVING and self.p.anticipate:
                s, wait = c.dest, max(0.0, c.eta - now)
            else:
                continue
            if lay.zone_of_pt[lay.slot_pt[s]] == z:
                out.append((c, s, wait, c.open))
        return out

    def _reserve(self, t):
        for cid, _, lines in t.drops:
            c, ids = self.carts[cid], {l.id for l in lines}
            c.open = [l for l in c.open if l.id not in ids]
            c.in_hand += len(lines)

    def _start(self, k, t, now, out):
        k.busy, k.since, k.trip = True, now, t
        out.append(("walk", k.id, t))

    def _best_trip(self, pt, work, now, depth, used=frozenset(), nth=0):
        """Cheapest walk per line from *pt*, looking *depth* walks ahead."""
        p, D, slot_pt = self.p, self.layout.dist, self.layout.slot_pt
        here, sp = D[pt], p.walk_speed
        seeds, pool = [], []
        for c, s, wait, lines in work:
            q = slot_pt[s]
            bonus = p.w_age * max(0.0, now - c.since) / 60.0
            if not c.in_hand:
                bonus += p.w_neglect * max(0.0, now - max(c.since, c.touched)) / 60.0
            for l in lines:
                if l.id in used:
                    continue
                out = D[l.pt][q]
                walk = here[l.pt] + out
                # A far line is worth more: whoever is out there should take
                # it, or somebody pays for a lonely walk later.
                worth = 1.0 + p.far_value * out / 20.0
                pool.append((l, c, s, q, wait, bonus, worth))
                seeds.append(((max(walk / sp, wait) - bonus) / worth, l.id,
                              len(pool) - 1, walk))
        if not seeds:
            return None
        seeds.sort()
        # Try walks into different parts of the zone, not three variations
        # of the nearest one.
        starts = []
        for sd in seeds:
            pt_l = pool[sd[2]][0].pt
            if all(D[pt_l][pool[o[2]][0].pt] >= p.seed_gap for o in starts):
                starts.append(sd)
                if len(starts) == p.seeds:
                    break
        trips = []
        for _, _, i, walk in starts:
            t = self._grow(pt, pool, i, walk)
            if depth > 1:
                nxt = self._best_trip(slot_pt[t.drops[-1][1]], work, now + t.seconds,
                                      depth - 1, used | {l.id for l in t.lines})
                if nxt:
                    n1, n2 = len(t.lines), len(nxt.lines)
                    t.score = (t.score * n1 + nxt.score * n2) / (n1 + n2)
            trips.append(t)
        trips.sort(key=lambda t: t.score)
        return trips[min(nth, len(trips) - 1)]

    def _grow(self, pt, pool, i, walk):
        """Extend a one-line walk by cheapest insertion while it pays."""
        p, D = self.p, self.layout.dist
        sp = p.walk_speed
        l0, c0, s0, q0, wait, bonus, worth = pool[i]
        route, drops = [l0.pt], [q0]                # stand points
        units, load = l0.qty, l0.load
        picked, by_cart = [l0], {c0.id: (s0, q0, [l0], c0)}
        if p.lines_per_trip > 1:
            near, home = D[l0.pt], D[q0]
            cand = [e for j, e in enumerate(pool) if j != i
                    and (p.multi_cart or e[1] is c0)]
            cand.sort(key=lambda e: (near[e[0].pt] + home[e[3]], e[0].id))
            cand = cand[:p.neighbours]
            while cand and len(picked) < p.lines_per_trip:
                best = None
                legs = list(zip([pt] + route, route + [drops[0]]))
                legs = [(D[u], D[v], D[u][v]) for u, v in legs]
                full = len(by_cart) >= p.carts_per_trip
                for e in cand:
                    if units + e[0].qty > p.units_per_trip or load + e[0].load > 1.0:
                        continue
                    x = e[0].pt
                    known = e[1].id in by_cart
                    if full and not known:
                        continue
                    add, pos = INF, 0
                    for k, (du, dv, duv) in enumerate(legs):
                        a = du[x] + dv[x] - duv
                        if a < add:
                            add, pos = a, k
                    dpos = -1
                    if not known:
                        dq = D[e[3]]
                        extra, dpos = dq[drops[-1]], len(drops)
                        for k in range(1, len(drops)):
                            a = dq[drops[k - 1]] + dq[drops[k]] - D[drops[k - 1]][drops[k]]
                            if a < extra:
                                extra, dpos = a, k
                        add += extra
                    t = (max((walk + add) / sp, wait, e[4]) - bonus - e[5]) / (worth + e[6])
                    if best is None or t < best[0]:
                        best = (t, e, pos, dpos, add)
                if best is None:
                    break
                t, e, pos, dpos, add = best
                if t >= (max(walk / sp, wait) - bonus) / worth:
                    break
                walk += add
                units += e[0].qty
                load += e[0].load
                wait = max(wait, e[4])
                bonus += e[5]
                worth += e[6]
                route.insert(pos, e[0].pt)
                picked.insert(pos, e[0])
                if dpos >= 0:
                    drops.insert(dpos, e[3])
                    by_cart[e[1].id] = (e[2], e[3], [e[0]], e[1])
                else:
                    by_cart[e[1].id][2].append(e[0])
                cand.remove(e)
        n = len(picked)
        secs = max(walk / sp + n * p.handle_pick, wait) + n * p.handle_drop
        done = sum(1 for _, _, ls, c in by_cart.values()
                   if len(ls) == len(c.open) and c.in_hand == 0)
        out, seen = [], set()
        for q in drops:
            for cid, (s, cq, ls, _) in by_cart.items():
                if cq == q and cid not in seen:
                    seen.add(cid)
                    out.append((cid, s, ls))
        cost = max(walk / sp, wait) - bonus - p.w_finish * done
        return Trip(picked, out, secs, cost / worth)


# ----------------------------------------------------------------------
# Which stations should a cart visit? Precomputed walking cost of serving
# each product location from every sensible combination of stations.
# ----------------------------------------------------------------------
class PlanTables:
    def __init__(self, layout: Layout, policy: Policy) -> None:
        self.stop_cost = policy.stop_cost
        self.station_idx = {s: i for i, s in enumerate(layout.stations)}
        pts = [[] for _ in layout.stations]
        zone = [0] * len(layout.stations)
        for i, s in enumerate(layout.slots):
            if s.kind == "pick":
                k = self.station_idx[s.station]
                pts[k].append(layout.slot_pt[i])
                zone[k] = layout.zone_of_pt[layout.slot_pt[i]]
        self.zone_stations = [[k for k, z in enumerate(zone) if z == zz]
                              for zz in range(layout.n_zones)]
        # Carrying several lines per walk dilutes the walking a stop saves
        eff = 2.0 / policy.walk_speed / (1 + 0.5 * (policy.lines_per_trip - 1))
        self.subsets, self.range, self.sizes = [], [], []
        for sts in self.zone_stations:
            a = len(self.subsets)
            top = len(sts) if len(sts) <= 5 else 3 if len(sts) <= 8 else 2
            for r in range(1, top + 1):
                self.subsets += list(combinations(sts, r))
            self.range.append((a, len(self.subsets)))
        self.fixed = [self.stop_cost * len(s) for s in self.subsets]
        self.having = [{st: [i for i in range(a, b) if st in self.subsets[i]]
                        for st in sts}
                       for (a, b), sts in zip(self.range, self.zone_stations)]
        n = len(self.subsets)
        self.walk, self.rows = [], []
        for pt in layout.loc_pt:
            z = layout.zone_of_pt[pt]
            d = [min(layout.dist[pt][q] for q in ps) * eff if zone[k] == z else INF
                 for k, ps in enumerate(pts)]
            row = [0.0] * n
            a, b = self.range[z]
            for i in range(a, b):
                row[i] = min(d[k] for k in self.subsets[i])
            self.walk.append(d)
            self.rows.append((z, row))

    def __deepcopy__(self, memo):
        return self

    def vector(self, locs):
        """([zone has lines], [summed walking cost per station subset])"""
        used = [False] * len(self.range)
        rows = []
        for l in locs:
            z, r = self.rows[l]
            used[z] = True
            rows.append(r)
        return used, [sum(c) for c in zip(*rows)] if rows else [0.0] * len(self.subsets)

    @staticmethod
    def add(a, b):
        return ([x or y for x, y in zip(a[0], b[0])],
                [x + y for x, y in zip(a[1], b[1])])

    def cost(self, v):
        t, tot = [x + f for x, f in zip(v[1], self.fixed)], 0.0
        for (a, b), u in zip(self.range, v[0]):
            if u:
                tot += min(t[a:b])
        return tot

    def cost_sum(self, v, w):
        t, tot = [x + y + f for x, y, f in zip(v[1], w[1], self.fixed)], 0.0
        for (a, b), u, u2 in zip(self.range, v[0], w[0]):
            if u or u2:
                tot += min(t[a:b])
        return tot

    def zone_best(self, v, z, st):
        a, b = self.range[z]
        it = range(a, b) if st is None else self.having[z][st]
        c, i = min((v[1][i] + self.fixed[i], i) for i in it)
        return c, self.subsets[i]

    def owner(self, loc, subset):
        d = self.walk[loc]
        return min(subset, key=lambda k: (d[k], k))


def plan_tables(layout, policy) -> PlanTables:
    """Kept on the layout itself, so one layout can never get another's tables."""
    mine = layout.__dict__.setdefault("_plan_tables", {})
    key = (policy.stop_cost, policy.walk_speed, policy.lines_per_trip)
    if key not in mine:
        mine[key] = PlanTables(layout, policy)
    return mine[key]
