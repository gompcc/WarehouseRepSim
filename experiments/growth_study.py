"""How to grow: the most lines per pound at the volume needed (``runner.reward``).

    python -m experiments.growth_study orders steps walks crews fleet shift mixes days carry ranking doubts ceiling

One shift: it starts at 10:00 and ends when every order is picked (``shift``). The other
sections compare choices in steady running. Loads are real; each is split into boxes as
full as the ones in the 16 December file, one line to nearly thirty. Every pound
counts pickers, box handling, robots and carts. Steady running leaves out paid breaks for
robots and for hand picking alike; ``shift`` includes them.
"""
from __future__ import annotations

import json
import os
import statistics as st
import sys
import time
from dataclasses import replace

from experiments.brain_study import DAYS, HAVE, SAMPLE, SKIP, _boxes, _real
from experiments.brain_study import _today as _today_policy
from warehouse_brain.demand import RealDays
from warehouse_brain.economics import Costs
from warehouse_brain.manual import manual
from warehouse_brain.runner import full_day, layout_for, pmap, simulate
from warehouse_brain.world import Physics

OUT = os.path.join("results", "growth")
SEEDS = (1, 2, 3)
SHIFT_H = 7.5 - 1 / 3                       # worked in a shift, after the paid break
START = 10.0                                # the shift starts at 10:00
# Off the shelf 7.2 s, into the box 4.8 s: fitted, with the real spread of box sizes, so
# that a hand picker, who puts each line straight into its box, does 120 an hour. With
# robots each line is handled twice more: onto the trolley, then found on it again and
# picked up beside the cart. A basket is closer to hand, and holds less to search.
TWICE = {"basket": dict(stow_s=1.0, unstow_s=1.5, unstow_unit=0.5),
         "in-aisle trolley": dict(stow_s=2.0, unstow_s=3.0, unstow_unit=0.5)}
FLOOR = Physics(handle_pick=7.2, handle_drop=4.8, **TWICE["in-aisle trolley"])
# Sorting on the walk instead: into the right box's bag (as long as into a box), then one
# lift and one drop for each bag
BAGS = FLOOR.but(bag_per_box=True, stow_s=4.8)
QUICK = FLOOR.but(load_box_s=10, pack_box_s=5)
FAST = QUICK.but(handle_pick=6.0, stow_s=1.5, unstow_s=2.5, handle_drop=4.0)   # 14 s, not 17
LOADS = RealDays(tuple(DAYS[:2]), SAMPLE, box_file=DAYS[2])     # boxes stay with their load
HAND = 120.0                                # lines an hour, given, box work included
KEYS = ("lines_per_pound", "lines_per_hour", "lines_per_person", "per_picker_hour",
        "spend_per_hour", "boxes_per_hour", "lines_per_trip", "metres_per_line",
        "second_walks", "walk_share", "handle_share", "idle_share", "cycle_min")
# What one person can bring back in one walk: items, litres of space, kilograms
CARRY = {"basket": dict(units_per_trip=15, carry_litres=40.0, carry_kg=15.0),
         "in-aisle trolley": dict(units_per_trip=30, carry_litres=120.0, carry_kg=50.0)}


def picks_into(s, what):
    """Change what pickers carry, and what it costs them to handle each line."""
    return s.but(policy=s.policy.but(**CARRY[what]), physics=s.physics.but(**TWICE[what]))


def crew(n):
    """Robots and carts that keep *n* pickers busy."""
    return dict(pickers=n, agvs=round(1.1 * n), carts=min(68, round(12 + 2.2 * n)))


def plan(**kw):
    """In-aisle trolleys, walks that serve several carts, carts topped up to six boxes."""
    b, pol = _real(warmup_h=0.75, hours=2.5, physics=FLOOR, hours_a_day=SHIFT_H,
                   demand=replace(LOADS, loose=True))
    return b.but(policy=pol.but(orders_per_cart=99, lines_per_box=0), **crew(10)).but(**kw)


def as_loaded(s):
    """Carts exactly as the WMS filled them, instead of topped up to six boxes."""
    return s.but(demand=replace(s.demand, loose=False),
                 policy=s.policy.but(orders_per_cart=1))


def _today(**kw):
    """How the exports suggest it runs: as loaded, about 3 lines a walk for one cart. More
    than a quarter of confirmations hold over 15 items, too many for a basket."""
    b = as_loaded(plan())
    return b.but(policy=b.policy.but(**{k: getattr(_today_policy().policy, k)
                                        for k in ("lines_per_trip", "multi_cart")})).but(**kw)


def with_policy(s, **kw):
    return s.but(policy=s.policy.but(**kw))


def _one(job):
    s, box_s, costs = job
    c = Costs(station_s_per_box=box_s, **costs)
    r = simulate(s, c)
    return {**{k: r[k] for k in KEYS}}


def _hand(job):
    s, box_s, costs = job
    return manual(s, Costs(**costs), boxes=6, tours=60, handover_s=box_s)["per_picker_hour"]


def run(arms, hand=False, seeds=SEEDS):
    """arms: name -> (scenario, seconds a box, cost changes). *hand* adds the same
    change made for people with trolleys, scaled so that today gives 120 an hour."""
    n = len(seeds)
    jobs = [(s.but(seed=k), b, c) for s, b, c in arms.values() for k in seeds]
    r = pmap(_one, jobs)
    if hand:
        many = range(1, 9)
        base = st.mean(pmap(_hand, [(plan(seed=k), 27.0, {}) for k in many]))
        h = pmap(_hand, [(s.but(seed=k), b, c) for s, b, c in arms.values() for k in many])
    out = {}
    for i, (name, (s, _, costs)) in enumerate(arms.items()):
        x = r[i * n:i * n + n]
        out[name] = {k: st.mean(q[k] for q in x) for k in KEYS}
        out[name].update(pickers=s.pickers, robots=s.agvs, carts=s.carts,
                         se=st.stdev(q["lines_per_pound"] for q in x) / n ** 0.5)
        if hand:
            rate = HAND * st.mean(h[i * 8:i * 8 + 8]) / base
            out[name].update(hand_per_person=rate,
                             hand_per_pound=rate / Costs(**costs).labour_hour)
    return out


def steps():
    """One change at a time, for a crew of 10 and a crew of 18."""
    out = {}
    for n in (10, 18):
        t = plan(**crew(n))
        near = replace(t.demand, reslot=0.2)
        a = lambda box=27.0, **kw: (t.but(**kw), box, {})
        out[f"{n} pickers"] = run({
            "today": (_today(warmup_h=0.75, hours=2.5, **crew(n)), 27.0, {}),
            "+ several carts a walk": (as_loaded(t), 27.0, {}),
            "+ carts topped up": a(),
            "+ 15 s a box": a(15.0, physics=QUICK),
            "+ 14 s a line": a(15.0, physics=FAST),
            "+ fast sellers by the stops": a(15.0, physics=FAST, demand=near)}, hand=True)
    return out


def walks():
    """What a longer walk is worth: most lines allowed on it, and most carts it serves.
    Carts are as loaded today and pickers push in-aisle trolleys, as in ``steps``."""
    t = as_loaded(plan())
    arms = {f"lines {n}": (with_policy(t, lines_per_trip=n), 27.0, {})
            for n in (1, 2, 3, 4, 6, 8, 10, 15)}
    arms["carts 1"] = (with_policy(t, multi_cart=False), 27.0, {})
    arms.update({f"carts {n}": (with_policy(t, carts_per_trip=n), 27.0, {})
                 for n in (2, 3, 4, 6)})
    return run(arms)


def crews():
    """How far the floor grows, and what each extra pair of pickers brings."""
    arms = {f"{n} pickers": (plan(**crew(n)), 27.0, {}) for n in range(6, 29, 2)}
    arms.update({f"today, {n} pickers": (_today(warmup_h=0.75, hours=2.5, **crew(n)), 27.0, {})
                 for n in (6, 10, 14, 18, 22)})
    for n in (10, 18):
        for x in (0.6, 0.7, 0.8, 0.9, 1.0, 1.3, 1.5):
            arms[f"{n} pickers, {round(x * n)} robots"] = (
                plan(**crew(n)).but(agvs=round(x * n)), 27.0, {})
    return run(arms)


def fleet():
    """Robots needed, with carts topped up to six boxes or as the WMS loads them."""
    arms = {}
    for n, robots in ((10, (7, 8, 11)), (18, (13, 14, 20))):
        for a in robots:
            t = plan(**crew(n)).but(agvs=a)
            arms[f"topped up, {n} pickers, {a} robots"] = (t, 27.0, {})
            arms[f"as loaded today, {n} pickers, {a} robots"] = (as_loaded(t), 27.0, {})
    return run(arms)


def ceiling():
    """What holds the floor back once there are plenty of people."""
    t = plan(**crew(26))
    b = lambda **kw: (t.but(**kw), 27.0, {})
    return run({
        "26 pickers": b(), "more robots": b(agvs=36),
        "more carts at work": (with_policy(t, wip_per_picker=3.0), 27.0, {}),
        "15 s a box": (t.but(physics=QUICK), 15.0, {}),
        "15 s a box, 14 s a line": (t.but(physics=FAST), 15.0, {}),
        "22 pickers, 15 s a box, 14 s a line": (plan(physics=FAST, **crew(22)), 15.0, {})})


def orders():
    """What goes through: the spread in the files, and in the simulated days."""
    from collections import Counter
    lay, loads = layout_for(plan().layout), LOADS.groups()
    qty = [q for g in loads for _, q in g]
    out = {"files": {"lines a load": Counter(map(len, loads)),
                     "lines a box": Counter(LOADS.box_sizes()), "units a line": Counter(qty)}}
    sim, per_day = {k: Counter() for k in ("lines a load", "lines a box", "boxes a load")}, []
    for seed in range(1, 11):
        o = LOADS.orders(lay, 20_000, seed)
        per_day.append({"loads": len(o), "lines": sum(map(len, o)),
                        "boxes": sum(max(l[5] for l in x) + 1 for x in o)})
        for x in o:
            c = Counter(l[5] for l in x)
            sim["lines a load"][len(x)] += 1
            sim["boxes a load"][len(c)] += 1
            sim["lines a box"].update(c.values())
    flat = lambda d: {k: {str(a): b for a, b in sorted(v.items())} for k, v in d.items()}
    return {"files": flat(out["files"]), "simulated": flat(sim), "days": per_day}


def _shift(s):
    """One day from 10:00 to the last box, and the pay it needs: everybody is on the
    clock from the start, breaks included, for 7.5 hours at least."""
    d, c = full_day(s), Costs()
    paid = max(c.shift_h, d["clock_h"])
    boxes = d["boxes"] * c.station_s_per_box / 3600 * d["clock_h"] / d["finish_h"]
    kit = c.equipment_day(s.agvs, s.carts)
    spend = (s.pickers * paid + boxes) * c.labour_hour + kit
    extra = max(0.0, paid - c.shift_h) * s.pickers * c.labour_hour * (c.overtime - 1)
    return {"finish": START + d["clock_h"], "lines": d["lines"], "boxes": d["boxes"],
            "lines_per_pound": d["lines"] / spend,
            "lines_per_pound_overtime": d["lines"] / (spend + extra),
            "lines_per_hour": d["lines_per_hour"]}


def _shifts(arms, seeds):
    r, n, out = pmap(_shift, [s.but(seed=k) for s in arms.values() for k in seeds]), len(seeds), {}
    for i, (name, s) in enumerate(arms.items()):
        x = r[i * n:i * n + n]
        out[name] = {**{k: st.mean(q[k] for q in x) for k in x[0]}, "pickers": s.pickers,
                     "robots": s.agvs, "earliest": min(q["finish"] for q in x),
                     "latest": max(q["finish"] for q in x)}
    return out


def shift():
    """When the last order is picked, by volume and crew."""
    return _shifts({f"{lines} lines, {n} pickers": plan(daily_lines=lines, **crew(n))
                    for lines in (7_000, 13_000, 20_000, 26_000) for n in (6, 8, 10, 12, 14, 16, 20, 24)
                    if 700 < lines / n < 2_200}, (21, 22))


def mixes():
    """20,000 lines made of small loads, large loads or the usual mix; and by today's way."""
    t = plan(**crew(14))
    return _shifts({"usual mix": t,
                    "small loads only": t.but(demand=replace(t.demand, mix="small")),
                    "large loads only": t.but(demand=replace(t.demand, mix="large")),
                    "today's way": _today(**crew(14))}, (21, 22, 23, 24))


def days():
    """Twenty different days of 20,000 lines with the same 14 pickers."""
    r = pmap(_shift, [plan(seed=k, **crew(14)) for k in range(31, 51)])
    return {"finish": sorted(q["finish"] for q in r), "boxes": [q["boxes"] for q in r]}


def carry():
    """What people pick into: a basket or an in-aisle trolley."""
    arms = {}
    for n in (10, 18):
        for k in CARRY:
            arms[f"{k}, {n} pickers"] = (picks_into(plan(**crew(n)), k), 27.0, {})
        arms[f"in-aisle trolley, a bag for each box, {n} pickers"] = (
            plan(**crew(n)).but(physics=BAGS), 27.0, {})
        arms[f"in-aisle trolley, no second handling, {n} pickers"] = (       # the prize
            plan(**crew(n)).but(physics=FLOOR.but(stow_s=0.0, unstow_s=0.0, unstow_unit=0.0)),
            27.0, {})
        arms[f"in-aisle trolley, pushed 10% slower, {n} pickers"] = (
            plan(**crew(n)).but(physics=FLOOR.but(walk_speed=1.17)), 27.0, {})
    return run(arms)


def ranking():
    """What moves lines per pound. Times and speeds all move by the same 25%."""
    t = plan()
    ph, d = t.physics, t.demand
    a = lambda box=27.0, costs=None, **kw: (t.but(**kw), box, costs or {})
    f = lambda **kw: a(physics=ph.but(**kw))
    pairs = {
        "How pickers walk": ("several carts a walk", "one cart, about 3 lines", a(),
                             a(policy=t.policy.but(multi_cart=False, lines_per_trip=4))),
        "What pickers pick into": ("in-aisle trolley", "basket", a(),
                                   (picks_into(t, "basket"), 27.0, {})),
        "Seconds to handle a line, all four touches": ("13", "21", *(
            f(**{k: getattr(ph, k) * x for k in ("handle_pick", "stow_s", "unstow_s",
                                                 "handle_drop")}) for x in (.75, 1.25))),
        "Seconds to load and unload a box": ("20", "34",
            a(20.25, physics=ph.but(load_box_s=15, pack_box_s=5.25)),
            a(33.75, physics=ph.but(load_box_s=25, pack_box_s=8.75))),
        "Robots for 10 pickers": ("11", "7", a(), a(agvs=7)),
        "Boxes on each cart": ("topped up to 6", "as loaded today", a(),
                               (as_loaded(t), 27.0, {})),
        "Walking speed": ("25% faster", "25% slower", f(walk_speed=1.625), f(walk_speed=0.975)),
        "Robot speed": ("25% faster", "25% slower", f(agv_tile_s=0.8), f(agv_tile_s=1 / 0.75)),
        "Fast sellers beside the cart stops": ("busiest fifth moved", "as today",
                                               a(demand=replace(d, reslot=0.2)), a()),
        "Chats and stoppages": ("half", "double", f(pause_mean=75.0), f(pause_mean=300.0)),
        "Size of orders": ("larger half of loads", "smaller half", a(demand=replace(d, mix="large")),
                           a(demand=replace(d, mix="small"))),
        "Crossing the track": ("allowed", "never", a(), a(layout=t.layout + ":no_crossing")),
        "Price of a robot": ("£7,500", "£12,500", a(costs={"agv_price": 7500.0}),
                             a(costs={"agv_price": 12500.0}))}
    arms = {f"{k}|{e}": v[i] for k, v in pairs.items() for i, e in ((2, "good"), (3, "bad"))}
    r = run(arms)
    rows = [{"input": k, "good": v[0], "bad": v[1], "good_run": r[k + "|good"],
             "bad_run": r[k + "|bad"],
             "swing": r[k + "|good"]["lines_per_pound"] / r[k + "|bad"]["lines_per_pound"] - 1}
            for k, v in pairs.items()]
    return {"rows": sorted(rows, key=lambda q: -q["swing"])}


def doubts():
    """The guesses that could move the answer, and the other order file."""
    t = plan()
    arms = {"plan": (t, 27.0, {}), "16 December file": (
        _boxes(warmup_h=0.75, hours=2.5, physics=FLOOR, hours_a_day=SHIFT_H, **crew(10)),
        27.0, {})}
    for k in range(1, 7):
        arms[f"other sizes {k}"] = (t.but(demand=replace(t.demand, size_seed=k)), 27.0, {})
    return run(arms, hand=True)


def main(names):
    if not HAVE:
        return print(SKIP["skipped"])
    os.makedirs(OUT, exist_ok=True)
    for name in names:
        t = time.time()
        res = globals()[name]()
        with open(os.path.join(OUT, name + ".json"), "w") as f:
            json.dump(res, f, indent=1)
        print(f"== {name} ({time.time() - t:.0f}s)", flush=True)


if __name__ == "__main__":
    main(sys.argv[1:] or ["orders", "steps", "walks", "crews", "fleet", "shift", "mixes", "days",
                          "carry", "ranking", "doubts", "ceiling"])
