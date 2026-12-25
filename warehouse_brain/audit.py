"""Follow every picker, cart and robot through a run and check the physics.

    from warehouse_brain.audit import audit
    audit(scenario)      # -> {"problems": [...], "checked": {...}, "seen": {...}}

It rebuilds everything from the individual movements and compares, rather
than trusting the simulator's own totals.
"""
from __future__ import annotations

import heapq
import re
from collections import Counter, defaultdict

from .economics import Costs
from .runner import Scenario, layout_for
from .world import World


class _Floor:
    """Walking routes worked out again from the raw layout data."""

    def __init__(self, lay):
        d = lay.data
        self.lay, self.tile = lay, lay.tile_m
        self.solid = {tuple(c) for c in d["racks"]} | {tuple(c) for c in d.get("barriers", [])}
        self.over = {tuple(c) for c in d.get("crossings", [])}
        self.track = {tuple(c) for c in d["track"]}
        self.look = float(d.get("crossing_penalty_m", 0.0))
        self.trees, self.routes = {}, {}
        # An aisle bank: neighbouring shelves of one aisle. Its way in: the lowest
        # number, and the highest too where aisles are open at both ends
        by = defaultdict(list)
        for l in d["locations"]:
            m = re.fullmatch(r"(\d+)([A-Z]+)", l["id"])
            if m:
                by[m[2]].append((int(m[1]), tuple(l["stand"])))
        self.bank, self.mouth = {}, {}
        for aisle, shelves in by.items():
            shelves.sort()
            k, last = 0, None
            for n, c in shelves:
                if last and abs(c[0] - last[0]) + abs(c[1] - last[1]) > 1:
                    k += 1
                self.bank[c] = (aisle, k)
                ends = self.mouth.setdefault((aisle, k), [c, c])
                if d.get("open_ends"):
                    ends[1] = c
                last = c

    def route(self, a, b):
        if (a, b) not in self.routes:
            if a not in self.trees:
                s = self.lay.points[a]
                dist, prev, heap = {s: 0.0}, {s: None}, [(0.0, s)]
                while heap:
                    d, c = heapq.heappop(heap)
                    if d > dist[c]:
                        continue
                    for n in ((c[0] + 1, c[1]), (c[0] - 1, c[1]),
                              (c[0], c[1] + 1), (c[0], c[1] - 1)):
                        if not (-1 <= n[0] <= self.lay.width and -1 <= n[1] <= self.lay.height):
                            continue
                        if n in self.solid or (n in self.track and n not in self.over):
                            continue
                        e = d + self.tile + (self.look if n in self.over else 0.0)
                        if e < dist.get(n, 1e9) - 1e-9:
                            dist[n], prev[n] = e, c
                            heapq.heappush(heap, (e, n))
                self.trees[a] = dist, prev
            dist, prev = self.trees[a]
            c, path = self.lay.points[b], []
            total = dist.get(c)
            while c is not None and total is not None:
                path.append(c)
                c = prev[c]
            self.routes[a, b] = total, path[::-1]
        return self.routes[a, b]


class AuditWorld(World):
    def __init__(self, layout, *args, **kw):
        self.bad, self.n = Counter(), Counter()
        self.floor = _Floor(layout)
        self.stays = defaultdict(list)           # aisle bank -> (in, out, picker)
        self.holds, self.at_node, self.cart_at = {}, {}, {}
        self.on_cart, self.done, self.busy = Counter(), set(), Counter()
        self.first_drop, self.cur, self.loading = {}, None, []
        super().__init__(layout, *args, **kw)
        self.where = {w.id: w.pt for w in self.people}
        self.free_since = {w.id: 0.0 for w in self.people}
        self.spent, self.floor_m = Counter(), 0.0
        for a in self.agvs:
            self.at_node[a.id] = a.node
            self.holds[a.node] = a.id
        for s, c in enumerate(self.slot_cart):
            if c is not None:
                self.cart_at[c] = s

    def check(self, ok, what):
        self.n[what] += 1
        if not ok:
            self.bad[what] += 1

    # -- people ------------------------------------------------------------
    def _time(self):
        s = self.stats
        return s["walk"] + s["handle"] + s["pause"]

    def _walk_t(self, w, a, b, start=0.0):
        self.check(self.where[w.id] == a, "a picker starts each leg where the last one ended")
        self.where[w.id] = b
        t = super()._walk_t(w, a, b, start)
        total, path = self.floor.route(a, b)
        lay, f = self.layout, self.floor
        over = sum(c in f.over for c in path[1:])
        self.check(total is not None and abs(total - lay.dist[a][b]) < 1e-6,
                   "walking distance agrees with a route worked out separately")
        self.check(abs((len(path) - 1) * f.tile - lay.metres(a, b)) < 1e-6 and
                   over == len(lay.crossed(a, b)), "metres and track crossings agree")
        self.check(not any(c in f.solid for c in path[1:-1]),
                   "nobody walks through shelving or the robot-only area")
        ok = all(f.bank.get(c) == f.bank.get(p) or
                 all(f.bank.get(q) is None or q in f.mouth[f.bank[q]] for q in (c, p))
                 for p, c in zip(path, path[1:]))
        self.check(ok, "aisles are entered and left at their ends only")
        self.floor_m += (len(path) - 1) * f.tile
        if w.speed * t > 0:
            self.n["walk seconds"] += t
            self.n["walk metres"] += (len(path) - 1) * f.tile
        k, t0 = max(1, len(path) - 1), self.now + start
        for i, c in enumerate(path):                      # when in which aisle
            if c in f.bank:
                self._stay(f.bank[c], t0 + t * i / k, t0 + t * min(i + 1, k) / k, w.id)
        return t

    def _stay(self, bank, t0, t1, who):
        log = self.stays[bank]
        for i in range(len(log) - 1, max(-1, len(log) - 12), -1):
            if log[i][2] == who:
                if t0 - log[i][1] < 90 and self.last_bank.get(who) == bank:
                    log[i][1] = max(t1, log[i][1])
                    return
                break
        self.last_bank[who] = bank
        log.append([t0, t1, who])
    last_bank: dict = {}

    def _do_walk(self, picker, trip):
        w = self.people[picker]
        self.check(self.free_since.get(picker) is not None, "one walk at a time per picker")
        self.spent["idle"] += self.now - self.free_since[picker]
        self.free_since[picker] = None
        self.check(len(trip.lines) == 1 or sum(l.load for l in trip.lines) <= 1 + 1e-9,
                   "a walk is within what a person can carry")
        self.check(sorted(l.id for l in trip.lines) ==
                   sorted(l.id for _, _, ls in trip.drops for l in ls),
                   "everything picked is dropped")
        t = self._time()
        super()._do_walk(picker, trip)
        self.first_drop[picker] = self.now + self._time() - t
        self.busy[picker] = self._time() - t

    def _at_drop(self, w, x):
        if w.id in self.first_drop:
            self.check(abs(self.first_drop.pop(w.id) - self.now) < 1e-6,
                       "arrival time is the sum of walking, picking and pauses")
        t = self._time()
        cart, slot, lines = w.trip.drops[w.step]
        here = self.slot_cart[slot] == cart
        self.check(self.layout.slot_pt[slot] == self.where[w.id], "a picker is at the cart to drop")
        r = super()._at_drop(w, x)
        self.busy[w.id] += self._time() - t
        if here:
            self.cart_busy[cart] += 1
        return r

    @property
    def cart_busy(self):
        return self.__dict__.setdefault("_cart_busy", Counter())

    def _dropped(self, w, x):
        cart, slot, lines = w.trip.drops[w.step]
        self.check(self.cart_at.get(cart) == slot, "a cart stays put while goods go on it")
        self.cart_busy[cart] -= 1
        for l in lines:
            self.check(l.id not in self.done and l.cart == cart,
                       "each line is picked once, onto its own cart")
            self.done.add(l.id)
            self.on_cart[cart] += 1
        t, t0 = self._time(), w.t0
        r = super()._dropped(w, x)
        self.busy[w.id] += self._time() - t
        if w.trip is None:
            waited = self.now - t0 - self.busy[w.id]
            self.check(waited > -1e-6, "no picker is in two places at once")
            self.spent["wait"] += waited
            self.free_since[w.id] = self.now
        return r

    # -- carts and robots --------------------------------------------------
    def _do_load(self, cart, boxes):
        s = self.cart_at.get(cart)
        self.check(s is not None and self.layout.slots[s].kind == "depot", "boxes go on at the depot")
        self.want = self.__dict__.setdefault("want", {})
        self.want[cart] = sum(len(lines) for _, lines in boxes)
        self.on_cart[cart] = 0
        self.loading.append((self.now, 1, "load"))
        super()._do_load(cart, boxes)

    def _loaded(self, cart, x):
        self.loading.append((self.now, -1, "load"))
        return super()._loaded(cart, x)

    def _packed(self, cart, x):
        self.check(self.on_cart[cart] == self.want[cart], "a cart is complete before pack-off")
        self.loading.append((self.now, -1, "pack"))
        return super()._packed(cart, x)

    def _lifted(self, a, cart):
        self.check(self.cart_at.get(cart) == a.slot, "a robot lifts the cart it is under")
        self.check(self.cart_busy[cart] == 0, "a cart never leaves with a picker at it")
        self.cart_at.pop(cart, None)
        return super()._lifted(a, cart)

    def _lowered(self, a, x):
        self.check(a.slot not in self.cart_at.values(), "one cart per place")
        self.cart_at[a.cart] = a.slot
        self.n["cart moves"] += 1
        if self.layout.slots[a.slot].kind == "pack":
            self.loading.append((self.now, 1, "pack"))
        return super()._lowered(a, x)

    def _roll(self, a, node):
        lay, n = self.layout, len(self.layout.track)
        p = a.node
        self.check(self.at_node[a.id] == p, "a robot moves on from where it stopped")
        self.check(self.holds.get(node) in (None, a.id), "one robot per point on the track")
        self.holds[node] = a.id
        if p < n and node < n:
            ok = node in lay.succ[p]
        elif p < n:
            ok = lay.slots[node - n].access == p or (p, node) == (p, a.path[0])
        elif node < n:
            ok = lay.slots[p - n].exit == node or any(
                i == p - n and lay.slots[j].access == node for i, j in lay.cross)
        else:
            ok = (p - n, node - n) in lay.cross or (
                a.cart is None and (p - n, node - n) in lay.under)
        self.check(ok, "robots follow the one-way track; only empty ones go under carts")
        t = self.stats["drive"]
        super()._roll(a, node)
        self.check(self.stats["drive"] - t >= lay.leg_m(p, node) * self.ph.agv_tile_s - 1e-9,
                   "robots never beat their top speed")

    def _rolled(self, a, node):
        if self.holds.get(a.node) == a.id and a.node != node:
            self.holds[a.node] = None
        self.at_node[a.id] = node
        return super()._rolled(a, node)


def audit(s: Scenario, lines: int | None = None, costs: Costs = Costs()) -> dict:
    lay = layout_for(s.layout)
    orders = s.demand.orders(lay, lines or s.daily_lines, s.seed)
    AuditWorld.last_bank = {}
    w = AuditWorld(lay, s.policy, orders, s.pickers, s.agvs, s.carts, None, s.physics, s.seed)
    end = w.run_until_empty()
    n = sum(map(len, orders))
    w.check(len(w.done) == n == w.stats["lines"], "every line is delivered")
    w.check(abs(w.floor_m - w.stats["metres"]) < 1.0, "total metres match the sum of every leg")
    idle = w.spent["idle"] + sum(end - t for t in w.free_since.values() if t is not None)
    shift = w._time() + w.spent["wait"] + idle
    w.check(abs(shift - s.pickers * end) < 1.0, "every paid second of every picker is accounted for")
    # The bill, by hand
    r = costs.all_in(end / 3600, s.pickers, s.agvs, s.carts, n, w.stats["boxes"])
    rate = 27_000 * 1.5 / (1950 - 210 - 37.5)
    gross = 7.5 / (7.5 - 1 / 3)
    bill = (s.pickers * r["paid_h"] * rate
            + w.stats["boxes"] * 27 / 3600 * gross * rate + costs.equipment_day(s.agvs, s.carts))
    w.check(abs(100 * bill / n - r["all_in_pence"]) < 1e-6 and
            r["paid_h"] >= end / 3600 * gross - 1e-9, "the bill adds up")
    meet = shared = inside = 0.0
    for log in w.stays.values():
        log.sort()
        for i, (a, b, who) in enumerate(log):
            inside += b - a
            for c, d, other in log[i + 1:]:
                if c >= b:
                    break
                if other != who:
                    meet += 1
                    shared += min(b, d) - c
    peak, avg = {}, {}
    for kind in ("load", "pack"):
        k = last = area = top = 0.0
        for t, d, _ in sorted(x for x in w.loading if x[2] == kind):
            area += k * (t - last)
            k, last = k + d, t
            top = max(top, k)
        peak[kind], avg[kind] = top, area / end
    pay = s.pickers * end
    return {"problems": dict(w.bad),
            "checked": {k: v for k, v in w.n.items() if not k.startswith(("walk ", "cart m"))},
            "seen": {"hours": end / 3600, "all_in_pence": r["all_in_pence"], "lines": n,
                     "metres": w.floor_m, "walk_m_per_s": w.n["walk metres"] / w.n["walk seconds"],
                     "walk_share": w.stats["walk"] / pay, "handle_share": w.stats["handle"] / pay,
                     "pause_share": w.stats["pause"] / pay, "wait_share": w.spent["wait"] / pay,
                     "idle_share": idle / pay, "extra_trips": w.stats["extra_trips"],
                     "cart_moves": w.n["cart moves"], "stops_per_cart": w.stats["stops"] / w.stats["carts"],
                     "aisle_meetings_per_h": meet / end * 3600,
                     "aisle_shared_s_per_line": shared / n,
                     "carts_loading_avg": avg["load"], "carts_loading_peak": peak["load"],
                     "carts_packing_avg": avg["pack"], "carts_packing_peak": peak["pack"]}}
