"""How to grow: the most lines per pound at the volume needed (``runner.reward``).

    python -m experiments.growth_study steps crews tomorrow ceiling carry ranking doubts

Steady running on the real cart loads, two shifts a day unless stated. Every pound
counts pickers, box handling, robots and carts for each hour worked. Paid breaks, part
shifts and overheads are left out for robots and for hand picking alike.
"""
from __future__ import annotations

import json
import os
import statistics as st
import sys
import time
from dataclasses import replace

from experiments.brain_study import FLOOR, HAVE, QUICK, SKIP, _boxes, _real, _today
from warehouse_brain.economics import Costs
from warehouse_brain.manual import manual
from warehouse_brain.runner import full_day, pmap, reward, simulate

OUT = os.path.join("results", "growth")
SEEDS = (1, 2, 3)
SHIFT_H = 7.5 - 1 / 3                       # worked in a shift, after the paid break
RAMP_H = 0.4                                # lost starting and finishing (whole_day)
HAND = 120.0                                # lines an hour, given, box work included
KEYS = ("lines_per_pound", "lines_per_hour", "lines_per_person", "per_picker_hour",
        "spend_per_hour", "boxes_per_hour", "lines_per_trip", "metres_per_line",
        "second_walks", "walk_share", "handle_share", "idle_share", "cycle_min")
# What one person can bring back in one walk: items, litres of space, kilograms
CARRY = {"basket": dict(units_per_trip=15, carry_litres=40.0, carry_kg=15.0),
         "in-aisle trolley": dict(units_per_trip=30, carry_litres=120.0, carry_kg=50.0)}


def crew(n):
    """Robots and carts that keep *n* pickers busy."""
    return dict(pickers=n, agvs=round(1.1 * n), carts=min(68, round(12 + 2.2 * n)))


def plan(**kw):
    """In-aisle trolleys, walks that serve several carts, carts topped up to six boxes."""
    b, pol = _real(warmup_h=0.75, hours=2.5)
    return b.but(policy=pol.but(orders_per_cart=99), **crew(10)).but(**kw)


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
        fast = QUICK.but(handle_pick=6.0, handle_drop=4.0)
        a = lambda box=27.0, **kw: (t.but(**kw), box, {})
        out[f"{n} pickers"] = run({
            "today": (_today(warmup_h=0.75, hours=2.5, **crew(n)), 27.0, {}),
            "+ several carts a walk, in-aisle trolley": (with_policy(t, orders_per_cart=1), 27.0, {}),
            "+ carts topped up": a(),
            "+ 15 s a box": a(15.0, physics=QUICK),
            "+ 10 s a line": a(15.0, physics=fast),
            "+ fast sellers by the stops": a(15.0, physics=fast, demand=near)}, hand=True)
    return out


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
            arms[f"as loaded today, {n} pickers, {a} robots"] = (
                with_policy(t, orders_per_cart=1), 27.0, {})
    return run(arms)


def ceiling():
    """What holds the floor back once there are plenty of people."""
    t = plan(**crew(26))
    b = lambda **kw: (t.but(**kw), 27.0, {})
    fast = QUICK.but(handle_pick=6.0, handle_drop=4.0)
    return run({
        "26 pickers": b(), "more robots": b(agvs=36),
        "more carts at work": (with_policy(t, wip_per_picker=3.0), 27.0, {}),
        "15 s a box": (t.but(physics=QUICK), 15.0, {}),
        "15 s a box, 10 s a line": (t.but(physics=fast), 15.0, {}),
        "22 pickers, 15 s a box, 10 s a line": (plan(physics=fast, **crew(22)), 15.0, {})})


def tomorrow():
    """The right crew for each day's volume: highest reward, people paid the whole shift."""
    with open(os.path.join(OUT, "crews.json")) as f:
        d = json.load(f)
    grid = {n: d[f"{n} pickers"] for n in range(6, 29, 2)}
    for n in range(7, 28, 2):                    # crews between the ones simulated
        grid[n] = {k: (grid[n - 1][k] + grid[n + 1][k]) / 2 for k in grid[n - 1]}
        grid[n].update({k: round(grid[n][k]) for k in ("pickers", "robots", "carts")})
    c, out = Costs(), {}
    for lines in (7_000, 13_000, 20_000, 30_000, 40_000):
        for shifts in (1, 2):
            h, best = shifts * SHIFT_H, None
            need = lines / (h - RAMP_H)
            for v in grid.values():
                spend = c.spend_per_hour(v["pickers"], v["robots"], v["carts"],
                                         v["boxes_per_hour"], h)
                q = dict(v, lines_per_pound=v["lines_per_hour"] / spend)
                q["score"] = reward(q, need)
                q["met"] = v["lines_per_hour"] >= need      # the day must get done
                if best is None or (q["met"], q["score"]) > (best["met"], best["score"]):
                    best = q
            out[f"{lines} lines, {shifts} shift"] = {
                "need": need, "met": best["met"],
                "hand_people": lines / h / HAND,
                "people": best["pickers"] + min(need, best["lines_per_hour"])
                * best["boxes_per_hour"] / best["lines_per_hour"] * 27 / 3600,
                **{k: best[k] for k in ("pickers", "robots", "carts", "lines_per_hour", "score")}}
    return out


def whole_day():
    """20,000 lines from an empty floor to the last cart, against steady running."""
    arms = {"today, 10 pickers": _today(**crew(10)), "10 pickers": plan(),
            "18 pickers": plan(**crew(18))}
    r = pmap(full_day, [s.but(seed=k) for s in arms.values() for k in (11, 12, 13)])
    out = {}
    for i, name in enumerate(arms):
        h = st.mean(q["finish_h"] for q in r[3 * i:3 * i + 3])
        out[name] = {"finish_h": h, "lines_per_hour": 20_000 / h}
    return out


def carry():
    """What people pick into: a basket or an in-aisle trolley."""
    arms = {}
    for n in (10, 18):
        for k, v in CARRY.items():
            arms[f"{k}, {n} pickers"] = (with_policy(plan(**crew(n)), **v), 27.0, {})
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
                                   a(policy=t.policy.but(**CARRY["basket"]))),
        "Seconds to pick and drop a line": ("9.8", "16.3",
            f(handle_pick=7.8 * .75, handle_drop=5.2 * .75),
            f(handle_pick=7.8 * 1.25, handle_drop=5.2 * 1.25)),
        "Seconds to load and unload a box": ("20", "34",
            a(20.25, physics=ph.but(load_box_s=15, pack_box_s=5.25)),
            a(33.75, physics=ph.but(load_box_s=25, pack_box_s=8.75))),
        "Robots for 10 pickers": ("11", "7", a(), a(agvs=7)),
        "Boxes on each cart": ("topped up to 6", "as loaded today", a(),
                               a(policy=t.policy.but(orders_per_cart=1))),
        "Walking speed": ("25% faster", "25% slower", f(walk_speed=1.625), f(walk_speed=0.975)),
        "Robot speed": ("25% faster", "25% slower", f(agv_tile_s=0.8), f(agv_tile_s=1 / 0.75)),
        "Fast sellers beside the cart stops": ("busiest fifth moved", "as today",
                                               a(demand=replace(d, reslot=0.2)), a()),
        "Chats and stoppages": ("half", "double", f(pause_mean=75.0), f(pause_mean=300.0)),
        "Hours the robots run": ("two shifts", "one shift", a(), a(hours_a_day=SHIFT_H)),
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
        _boxes(warmup_h=0.75, hours=2.5, **crew(10)), 27.0, {})}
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
    main(sys.argv[1:] or ["steps", "crews", "carry", "ranking", "doubts", "ceiling", "fleet",
                          "whole_day",
                          "tomorrow"])
