"""Orders and product placement: synthetic generators and CSV loaders."""
from __future__ import annotations

import bisect
import csv
import json
import math
import random
from dataclasses import dataclass, field


@dataclass
class DemandModel:
    """Synthetic demand. One order = one box; a cart carries several boxes."""
    n_skus: int = 2000
    lines_mean: float = 4.0        # lines per box (owner, 25 Dec)
    lines_sd: float = 2.4
    lines_max: int = 25
    popularity: str = "legacy"     # 'legacy' half-normal | 'uniform' | 'pareto'
    qty_mean: float = 1.3          # units per line (the one live cart: 58 units, 45 lines)
    slotting: str = "scattered"    # 'scattered' | 'near_track'
    slot_seed: int = 7

    def weights(self) -> list[float]:
        n = self.n_skus
        if self.popularity == "uniform":
            return [1.0] * n
        if self.popularity == "pareto":           # ~80% of lines from 20% of SKUs
            return [1.0 / (i + 1 + 0.01 * n) ** 0.95 for i in range(n)]
        return [math.exp(-0.5 * (3.0 * i / (n - 1)) ** 2) for i in range(n)]

    def sku_locations(self, layout) -> list[int]:
        """sku index -> location index."""
        locs = list(range(len(layout.locations)))
        if self.slotting == "scattered":
            random.Random(self.slot_seed).shuffle(locs)
        elif self.slotting == "near_track":       # hottest SKUs nearest a slot
            pick = [layout.slot_pt[i] for i, s in enumerate(layout.slots)
                    if s.kind == "pick"]
            locs.sort(key=lambda l: min(layout.dist[layout.loc_pt[l]][p] for p in pick))
        else:
            raise ValueError(f"unknown slotting {self.slotting!r}")
        return [locs[i % len(locs)] for i in range(self.n_skus)]

    def orders(self, layout, total_lines: int, seed: int) -> list[list[tuple]]:
        """Orders as lists of (sku, location, qty) until total_lines is met."""
        rng = random.Random(seed * 7919 + 13)
        cum, acc = [], 0.0
        for w in self.weights():
            acc += w
            cum.append(acc)
        where = self.sku_locations(layout)
        s2 = math.log(1 + (self.lines_sd / self.lines_mean) ** 2)
        mu = math.log(self.lines_mean) - s2 / 2
        tail = math.log(1 + 1 / max(self.qty_mean - 1, 1e-6))   # rate that hits the mean
        out, n = [], 0
        while n < total_lines:
            k = max(1, min(self.lines_max, round(rng.lognormvariate(mu, math.sqrt(s2)))))
            skus = set()
            while len(skus) < k:
                skus.add(bisect.bisect_left(cum, rng.random() * acc))
            out.append([(s, where[s], 1 + min(20, int(rng.expovariate(tail)))) for s in sorted(skus)])
            n += k
        return out


@dataclass
class SampledDemand:
    """Orders shaped on a few real ones (JSON: orders of {location, qty, per_case,
    litres, kg}, line totals = qty x litres).

    Each order takes a real order's length. Each line copies a real line's
    quantity, size and aisle; its shelf moves up to *spread* numbers either way,
    or a small sample would send everyone to the same few shelves. A product
    found in every sample order goes in every order. BULK lines are left out.
    """
    path: str
    spread: int = 12
    exact: float = 0.1          # share of lines that keep their exact shelf
    only: str = "all"           # 'small': light, compact lines outside the far aisles
    near: float = 0.0           # share of lines re-slotted to the quarter of shelves
                                # closest to a cart stop (0: products stay put)
    size: float = 1.0           # scales every line's litres and kilograms
    popularity: str = "sampled"

    def orders(self, layout, total_lines: int, seed: int) -> list[list[tuple]]:
        import re
        with open(self.path) as f:
            book = [[l for l in o if l["location"] != "BULK"] for o in json.load(f)]
        if self.only == "small":
            book = [[l for l in o if l["qty"] * l["litres"] <= 15 and l["qty"] * l["kg"] <= 5
                     and not re.fullmatch(r"\d+(B[DEF]|RR)\d+", l["location"])] for o in book]
        shelf, by = {}, {}
        for i, l in enumerate(layout.locations):
            n, aisle = re.fullmatch(r"(\d+)([A-Z]+)", l["id"]).groups()
            shelf[aisle, int(n)] = i
            by.setdefault(aisle, []).append(int(n))
        every = [i for i in range(len(layout.locations))]
        stops = [layout.slot_pt[i] for i, s in enumerate(layout.slots) if s.kind == "pick"]
        close = sorted(every, key=lambda i: min(layout.dist[layout.loc_pt[i]][p] for p in stops)
                       )[:len(every) // 4] if self.near else []
        move = random.Random(seed * 104_729 + 5)
        rng = random.Random(seed * 7919 + 13)

        def place(loc, exact):
            m = re.match(r"(\d+)([A-Z]+)", loc)
            # An aisle the map does not hold: next one in the alphabet, else anywhere
            aisle = next((a for a in (m[2], chr(ord(m[2][0]) - 1), chr(ord(m[2][0]) + 1))
                          if a in by), None) if m else None
            if aisle is None:
                return rng.choice(every)
            n = int(m[1]) + (0 if exact else rng.randint(-self.spread, self.spread))
            return shelf[aisle, min(by[aisle], key=lambda k: abs(k - n))]

        def line(l, exact=False):
            loc, per, q = place(l["location"], exact), max(1, l["per_case"]), l["qty"]
            if self.near and move.random() < self.near:
                loc = move.choice(close)
            moves = q // per + q % per                 # whole cases move as one
            return ((l["location"] if exact else loc), loc, moves,
                    q * l["litres"] * self.size, q * l["kg"] * self.size)

        in_all = [l for l in book[0] if all(any(x["location"] == l["location"]
                                                for x in o) for o in book)]
        rest = [l for o in book for l in o
                if all(l["location"] != a["location"] for a in in_all)]
        out, n = [], 0
        while n < total_lines:
            k = len(rng.choice(book)) - len(in_all)
            o = [line(l, True) for l in in_all]
            o += [line(rng.choice(rest), rng.random() < self.exact) for _ in range(k)]
            out.append(o)
            n += len(o)
        return out


@dataclass
class RealDays:
    """Cart loads exactly as the WMS built them, from its picking exports.

    One "order" is one job: everything that rode on one cart. With *by_box* it
    is one box instead, so the dispatcher may fill carts itself. Jobs are drawn
    at random, with repeats, until there are enough lines. The exports hold no
    sizes, so litres and kilograms come from *sizes* (see ``SampledDemand``):
    the same shelf if it is there, else a product ordered in similar numbers.
    """
    files: tuple
    sizes: str
    by_box: bool = False
    size: float = 1.0           # scales every line's litres and kilograms
    reslot: float = 0.0         # this share of shelves, the busiest, move beside the stops
    size_seed: int = 99         # which products get which unknown size
    popularity: str = "real"
    box_file: str = ""          # split loads into boxes as full as the ones in this file
    loose: bool = False         # each box may ride on any cart, not only with its load
    mix: str = "all"            # or "small"/"large": only the smaller/larger half of loads

    def box_sizes(self) -> list[int]:
        """Lines in each box of *box_file*: one line to nearly thirty."""
        n = {}
        with open(self.box_file, newline="") as f:
            for r in csv.DictReader(f):
                if r["box_id"]:
                    n[r["box_id"]] = n.get(r["box_id"], 0) + 1
        return sorted(n.values())

    def groups(self) -> list[list[tuple]]:
        out = []
        for path in self.files:
            rows = {}
            with open(path, newline="") as f:
                for r in csv.DictReader(f):
                    key = r.get("box_id", "") if self.by_box else r["job_id"]
                    if key:
                        rows.setdefault(key, []).append((r["location"].upper(), int(r["qty"])))
            out += rows.values()
        return out

    def orders(self, layout, total_lines: int, seed: int) -> list[list[tuple]]:
        import re
        with open(self.sizes) as f:
            known = [l for o in json.load(f) for l in o if l["location"] != "BULK"
                     and not re.fullmatch(r"\d+(B[DEF]|RR)\d+", l["location"])]
        same = {l["location"]: l for l in known}
        shelf, by = {}, {}
        for i, l in enumerate(layout.locations):
            n, aisle = re.fullmatch(r"(\d+)([A-Z]+)", l["id"]).groups()
            shelf[aisle, int(n)] = i
            by.setdefault(aisle, []).append(int(n))
        pick = random.Random(self.size_seed)                   # a product keeps its size
        size, spot = {}, {}
        rng, groups, out, n = random.Random(seed * 7919 + 13), self.groups(), [], 0
        usual = {}
        for g in groups:
            for loc, q in g:
                usual.setdefault(loc, []).append(q)

        def guess(loc):
            """An unknown product looks like one ordered in similar numbers: nobody
            orders 60 of something bulky, so size and quantity must not be mixed."""
            m = math.log(sorted(usual[loc])[len(usual[loc]) // 2])
            return pick.choice(sorted(known, key=lambda l: abs(math.log(l["qty"]) - m))[:10]
                               if m else [l for l in known if l["qty"] == 1] or known)
        for g in groups:
            for loc, _ in g:
                if loc not in size:
                    size[loc] = same.get(loc) or guess(loc)
                    m = re.match(r"(\d+)([A-Z]+)", loc)
                    k = int(m[1])
                    spot[loc] = shelf[m[2], min(by[m[2]], key=lambda j: abs(j - k))]
        if self.reslot:
            hits = {}
            for g in groups:
                for loc, _ in g:
                    hits[loc] = hits.get(loc, 0) + 1
            stops = [layout.slot_pt[i] for i, s in enumerate(layout.slots) if s.kind == "pick"]
            close = sorted(range(len(layout.locations)), key=lambda i: (
                min(layout.dist[layout.loc_pt[i]][p] for p in stops), i))
            top = sorted(hits, key=lambda k: (-hits[k], k))[:int(len(hits) * self.reslot)]
            for k, loc in enumerate(top):          # five levels to a shelf
                spot[loc] = close[k // 5]
        if self.mix != "all":
            groups.sort(key=len)
            half = len(groups) // 2
            groups = groups[:half] if self.mix == "small" else groups[half:]
        fill = self.box_sizes() if self.box_file else []
        while n < total_lines:
            if fill:                              # with replacement, so days differ
                batch = rng.choices(groups, k=len(groups))
            else:
                batch = groups[:]
                rng.shuffle(batch)
            for g in batch:
                o = []
                for loc, q in g:
                    z = size[loc]
                    per = max(1, z["per_case"])
                    o.append((loc, spot[loc], q // per + q % per, q * z["litres"] * self.size,
                              q * z["kg"] * self.size))
                n += len(o)
                if not fill:
                    out.append(o)
                else:                             # which line is in which box is not known
                    rng.shuffle(o)
                    boxes, k = [], 0
                    while k < len(o):
                        size_k = rng.choice(fill) if len(boxes) < 5 else len(o)
                        boxes.append(o[k:k + size_k])
                        k += size_k
                    out += ([[(*l, 0) for l in b] for b in boxes] if self.loose else
                            [[(*l, i) for i, b in enumerate(boxes) for l in b]])
                if n >= total_lines:
                    break
        return out


@dataclass
class CsvDemand:
    """Real data: orders.csv (order_id,sku,qty) + products.csv (sku,location_id).

    ``orders`` returns whole orders in file order; the seed rotates the start
    point so that repeated runs see different windows of the same history.
    """
    orders_csv: str
    products_csv: str
    skipped: list = field(default_factory=list)

    def orders(self, layout, total_lines: int, seed: int) -> list[list[tuple]]:
        loc_idx = {l["id"]: i for i, l in enumerate(layout.locations)}
        with open(self.products_csv, newline="") as f:
            where = {r["sku"]: loc_idx.get(r["location_id"]) for r in csv.DictReader(f)}
        book: dict[str, list] = {}
        self.skipped = []
        with open(self.orders_csv, newline="") as f:
            for r in csv.DictReader(f):
                loc = where.get(r["sku"])
                if loc is None:
                    self.skipped.append((r["order_id"], r["sku"]))
                    continue
                book.setdefault(r["order_id"], []).append(
                    (r["sku"], loc, int(float(r.get("qty") or 1))))
        src = list(book.values())
        if not src:
            raise ValueError("no usable order lines: check SKU and location ids match")
        out, n, i = [], 0, (seed * 997) % len(src)
        while n < total_lines:
            out.append(src[i % len(src)])
            n += len(out[-1])
            i += 1
        return out
