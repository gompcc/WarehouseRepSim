"""Command line: python -m warehouse_brain <command> --help

    template   write an editable layout JSON plus example CSVs
    check      find problems in a layout and order files before trusting them
    simulate   throughput and pence per pick for a fleet
    day        pick one full day from a cold start
    size       try fleets around the given one and rank them
    flow       where bays, carts and robots get stuck, and for how long
"""
from __future__ import annotations

import argparse
import csv
import os
import statistics as st
import sys

from .demand import CsvDemand, DemandModel
from .layout import Layout
from .runner import RECOMMENDED, compare, full_day, layout_for, pmap, reward, show


def scenario(a):
    if bool(a.orders) != bool(a.products):
        sys.exit("--orders and --products go together")
    demand = CsvDemand(a.orders, a.products) if a.orders else DemandModel()
    crew = RECOMMENDED.staffing if (a.pickers == RECOMMENDED.pickers and not a.layout) else None
    return RECOMMENDED.but(staffing=crew,
        layout=a.layout or RECOMMENDED.layout, demand=demand, pickers=a.pickers,
        agvs=a.agvs, carts=a.carts, daily_lines=a.lines,
        policy=RECOMMENDED.policy.but(lines_per_trip=a.per_walk, boxes_per_cart=a.boxes))


def template(a):
    os.makedirs(a.out, exist_ok=True)
    lay = layout_for("base")
    lay.to_json(os.path.join(a.out, "layout.json"))
    d = DemandModel()
    where = d.sku_locations(lay)
    with open(os.path.join(a.out, "products.csv"), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["sku", "location_id"])
        w.writerows([f"SKU{i:04d}", lay.locations[l]["id"]] for i, l in enumerate(where))
    with open(os.path.join(a.out, "orders.csv"), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["order_id", "sku", "qty"])
        for i, o in enumerate(d.orders(lay, 13_000, 1)):
            w.writerows([f"ORD{i:05d}", f"SKU{s:04d}", q] for s, _, q in o)
    print(f"wrote layout.json, products.csv and orders.csv to {a.out} (synthetic examples)")


def check(a):
    lay = Layout.from_json(a.layout) if a.layout else layout_for(RECOMMENDED.layout)
    bad = lay.validate()
    kinds = {k: sum(s.kind == k for s in lay.slots) for k in ("pick", "pack", "depot", "park")}
    print(f"layout: {len(lay.track)} track tiles, slots {kinds}, "
          f"{len(lay.locations)} locations, {lay.n_zones} walking zones")
    if a.orders:
        d = CsvDemand(a.orders, a.products)
        o = d.orders(lay, 1, 0) and d.orders(lay, 13_000, 0)
        n = [len(x) for x in o]
        print(f"orders: {st.mean(n):.1f} lines each on average, biggest {max(n)}; "
              f"{len(d.skipped)} lines skipped (no known location)")
        if d.skipped:
            print("  first skipped:", d.skipped[:5])
    for p in bad[:20]:
        print("PROBLEM:", p)
    sys.exit(1 if bad else 0)


def simulate_cmd(a):
    print(show(compare({"fleet": scenario(a).but(hours=2.0)}, range(1, a.seeds + 1))))


def day(a):
    runs = pmap(full_day, [scenario(a).but(seed=s) for s in range(1, a.seeds + 1)])
    h = [r["clock_h"] for r in runs]
    m = lambda k: st.mean(r[k] for r in runs)
    print(f"{a.lines:,} lines in {st.mean(h):.1f} h with breaks (range {min(h):.1f}-{max(h):.1f}), "
          f"{m('paid_h'):.2f} paid h a picker\n"
          f"{m('all_in_pence'):.2f}p per pick all in: pickers {m('pick_labour'):.2f}, "
          f"loading and pack-off {m('station_labour'):.2f}, robots and carts {m('equipment'):.2f}\n"
          f"{m('pence'):.2f}p counting pickers and robots only")


def size(a):
    s = scenario(a).but(hours=2.0)
    arms = {f"{p} pickers, {g} robots": s.but(pickers=p, agvs=g, carts=round(2.5 * p) + 8)
            for p in (a.pickers - 2, a.pickers, a.pickers + 2)
            for g in (a.agvs - 3, a.agvs, a.agvs + 3) if g > 0}
    res = compare(arms, range(1, a.seeds + 1))
    need = s.daily_lines / s.hours_a_day
    print(f"best first: most useful lines per pound, for {need:,.0f} lines an hour")
    print(show(dict(sorted(res.items(), key=lambda kv: -reward(kv[1], need)))))


def flow(a):
    from .flow import FlowWorld, show as show_flow
    s = scenario(a)
    lay = layout_for(s.layout)
    w = FlowWorld(lay, s.policy, s.demand.orders(lay, 24000, 1), s.pickers, s.agvs, s.carts,
                  list(s.staffing) if s.staffing else None, s.physics, 1, after=2700)
    w.run(2700 + 3 * 3600)
    print(show_flow(w.report()))


def main():
    ap = argparse.ArgumentParser(description=__doc__, prog="warehouse_brain",
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("template")
    t.add_argument("--out", default="mysite")
    t.set_defaults(fn=template)
    for name, fn in (("check", check), ("simulate", simulate_cmd), ("day", day), ("size", size),
                     ("flow", flow)):
        p = sub.add_parser(name)
        p.add_argument("--layout", help="layout JSON (default: the real floor if present, else the old map)")
        p.add_argument("--orders", help="CSV: order_id,sku,qty")
        p.add_argument("--products", help="CSV: sku,location_id")
        p.add_argument("--pickers", type=int, default=RECOMMENDED.pickers)
        p.add_argument("--agvs", type=int, default=RECOMMENDED.agvs)
        p.add_argument("--carts", type=int, default=RECOMMENDED.carts)
        p.add_argument("--per-walk", type=int, default=RECOMMENDED.policy.lines_per_trip)
        p.add_argument("--boxes", type=int, default=RECOMMENDED.policy.boxes_per_cart)
        p.add_argument("--lines", type=int, default=RECOMMENDED.daily_lines)
        p.add_argument("--seeds", type=int, default=3)
        p.set_defaults(fn=fn)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
