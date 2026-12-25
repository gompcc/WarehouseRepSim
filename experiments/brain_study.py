"""The study behind results/brain/REPORT.md. Each section runs on its own:

    python -m experiments.brain_study fleet ladder lines rcs ...

Every section writes results/brain/<section>.json. All arms in a section see
the same orders per seed.
"""
from __future__ import annotations

import json
from dataclasses import replace
import os
import statistics as st
import sys
import time

from warehouse_brain.demand import DemandModel, RealDays, SampledDemand
from warehouse_brain.economics import Costs
from warehouse_brain.manual import manual
from warehouse_brain.policy import BASELINE, Policy
from warehouse_brain.flow import FlowWorld
from warehouse_brain.runner import (ONE_SHIFT, RECOMMENDED, TWO_SHIFTS, Scenario, compare,
                                    full_day, layout_for, paired, pmap, show,
                                    simulate)
from warehouse_brain.world import Physics, World

OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                   "results", "brain")
P = RECOMMENDED.policy
R = RECOMMENDED.but(warmup_h=0.5, hours=2.0)
ONE = ONE_SHIFT.but(warmup_h=0.5, hours=2.0)
BIG_ORDERS = DemandModel(lines_mean=11.0, lines_sd=5.0, lines_max=40)  # 66 a cart


def _days(arms, seeds=(11, 12, 13), keep=("finish_h", "clock_h", "paid_h", "pence",
          "all_in_pence", "pick_labour", "station_labour", "equipment",
          "metres_per_line", "km_per_picker", "lines_per_hour", "crossings")):
    r = pmap(full_day, [s.but(seed=k) for s in arms.values() for k in seeds])
    n = len(seeds)
    return {name: {**{m: st.mean(x[m] for x in r[i * n:(i + 1) * n]) for m in keep},
                   "latest_clock_h": max(x["clock_h"] for x in r[i * n:(i + 1) * n])}
            for i, name in enumerate(arms)}


def fleet():
    """Which crew and fleet picks 20,000 lines cheapest, in whole half shifts?"""
    return _days({f"{p} pickers, {a} robots": R.but(pickers=p, agvs=a, carts=c)
                  for p, a, c in ((7, 7, 26), (8, 7, 28), (9, 8, 30), (10, 6, 28), (10, 8, 30),
                                  (10, 10, 34), (11, 9, 32), (12, 10, 34), (14, 16, 44),
                                  (16, 20, 48))}, (11, 12))


def crossing():
    """What crossing the track is worth, and how few crossing points will do."""
    at = lambda v, **k: RECOMMENDED.but(layout=R.layout + v, **k)
    return _days({"cross anywhere": at(""), "marked points every 4 m": at(":gates4"),
                  "marked points every 8 m": at(":gates8"),
                  "marked points every 12 m": at(":gates12"),
                  "never cross, 4+6": at(":no_crossing", staffing=(4, 6)),
                  "never cross, 4+7, 12 robots": at(":no_crossing", pickers=11, staffing=(4, 7),
                                                    agvs=12, carts=34)})


def ladder():
    """From simple rules to the recommendation, one change at a time."""
    p1 = P.but(lines_per_trip=1)
    big = R.but(pickers=16, agvs=20, carts=48)
    return compare({
        "Simple rules, one line a walk": big.but(policy=BASELINE),
        "+ decision engine": big.but(policy=p1),
        "+ 3 lines a walk": big.but(policy=P.but(lines_per_trip=3)),
        "+ 6 lines a walk": big,
        "without the pack-off queue": big.but(policy=P.but(pack_direct=1e9)),
    }, (1, 2, 3))


def ablation():
    """Switch one part of the recommended policy off at a time."""
    return compare({"recommended": R, **{k: R.but(policy=P.but(**v)) for k, v in {
        "no order matching": dict(match_orders=False),
        "one cart per walk": dict(carts_per_trip=1, multi_cart=False),
        "no picking ahead of arrival": dict(anticipate=False),
        "stop at every nearest station": dict(stop_cost=0.0),
        "ignore zone balance": dict(w_load=0.0),
        "nearest robot, first come": dict(stay_value=0, w_unblock=0, w_wait=0,
                                          wait_closer=False, precall=0.0),
        "nearest-first walks": dict(far_value=0.0, seeds=1),
        "no queue beside pack-off": dict(pack_direct=1e9),
        "ignore neglected carts": dict(w_neglect=0.0),
        "choose stop at lift": dict(late_bind=True),
    }.items()}}, (1, 2, 3, 4))


def lines():
    """Lines carried per walk."""
    return compare({str(k): R.but(policy=P.but(lines_per_trip=k))
                    for k in (1, 2, 3, 4, 6, 8, 10, 12)}, (1, 2, 3))


def rcs():
    """What does 'never send to an occupied slot' cost, and what does it prevent?"""
    pred = P.but(rcs_mode="predict")
    arms = {}
    for name, sc in {"recommended": R, "one shift": ONE}.items():
        arms[f"{name}: strict"] = sc
        arms[f"{name}: predictive, 10 s margin"] = sc.but(policy=pred)
        arms[f"{name}: predictive, no margin"] = sc.but(policy=pred.but(predict_margin=0.0))
    seeds = range(1, 7)
    r = pmap(simulate, [a.but(seed=k) for a in arms.values() for k in seeds])
    out = {}
    for i, name in enumerate(arms):
        runs = [x["lines_per_hour"] for x in r[i * 6:i * 6 + 6]]
        out[name] = {"lines_per_hour": runs, "median": st.median(runs)}
    for name, x in out.items():
        base = out[name.split(":")[0] + ": strict"]["median"]
        x["jammed"] = sum(v < 0.8 * base for v in x["lines_per_hour"])
    return out


def horizon():
    """Commit pickers N walks ahead, in a calm, normal and rough world."""
    ph = Physics()
    rough = ph.but(leg_noise=0.3, handle_noise=0.7, pause_every=1200.0, pause_mean=240.0,
                   stall_every=3600.0)
    arms = {}
    for n in (1, 2, 3, 5):
        for w, phy in (("calm", ph.calm()), ("normal", ph), ("rough", rough)):
            arms[f"{w} {n}"] = R.but(physics=phy, policy=P.but(freeze=n))
    arms["normal, evaluate 2 ahead"] = R.but(policy=P.but(lookahead=2))
    return compare(arms, (1, 2, 3))


def _forecast(seed):
    """Freeze the floor, forecast it with no noise, compare with reality."""
    import copy
    import random
    s = R.but(seed=seed)
    lay = layout_for(s.layout)
    w = World(lay, s.policy, s.demand.orders(lay, 9000, seed), s.pickers, s.agvs,
              s.carts, list(s.staffing) if s.staffing else None, s.physics, seed)
    err = {}
    for start in range(1800, 1800 + 6 * 900, 900):
        w.run(start)
        f = copy.deepcopy(w)
        f.ph = s.physics.calm()
        for x in f.people:
            x.next_pause, x.speed = 1e12, s.physics.walk_speed
        for a in f.agvs:
            a.next_stall = 1e12
        f.rng = random.Random(0)
        real = copy.deepcopy(w)
        for h in (30, 60, 120, 300, 600):
            f.run(start + h)
            real.run(start + h)
            same = sum(1 for a, b in zip(f.ctl.carts.values(), real.ctl.carts.values())
                       if (a.slot, a.dest, a.state) == (b.slot, b.dest, b.state))
            nxt = sum(1 for a, b in zip(f.people, real.people)
                      if (a.trip and [l.id for l in a.trip.lines]) ==
                      (b.trip and [l.id for l in b.trip.lines]))
            err.setdefault(h, []).append((same / len(w.ctl.carts), nxt / len(w.people)))
    return err


def forecast():
    """How long does a prediction of the floor stay true?"""
    runs = pmap(_forecast, range(1, 9))
    return {str(h): {"carts_right": st.mean(x[0] for r in runs for x in r[h]),
                     "walks_right": st.mean(x[1] for r in runs for x in r[h])}
            for h in runs[0]}


def sensitivity():
    """Which assumptions move the answer? Each varied alone."""
    ph, d = Physics(), DemandModel()
    phy = lambda **k: R.but(physics=ph.but(**k))
    arms = {"base": R,
            "walking 1.0 m/s": phy(walk_speed=1.0), "walking 1.5 m/s": phy(walk_speed=1.5),
            "everyone 10% slower": phy(walk_speed=1.3 / 1.1, handle_pick=6.6, handle_drop=4.4),
            "handling 6 s a line": phy(handle_pick=3.5, handle_drop=2.5),
            "handling 16 s a line": phy(handle_pick=10.0, handle_drop=6.0),
            "robots 0.7 m/s": phy(agv_tile_s=1 / 0.7), "robots 1.5 m/s": phy(agv_tile_s=1 / 1.5),
            "lift 10 s": phy(lift_s=10.0),
            "no interruptions": phy(pause_every=1e12),
            "interruptions doubled": phy(pause_every=1350.0),
            "robot stalls x4": phy(stall_every=3600.0),
            "3 boxes a cart": R.but(policy=P.but(boxes_per_cart=3)),
            "robots wait 10 s per crossing": phy(cross_hold_s=10.0),
            "66 lines a cart": R.but(demand=BIG_ORDERS),
            "8 lines a walk": R.but(policy=P.but(lines_per_trip=8)),
            "3 units a line": R.but(demand=DemandModel(qty_mean=3.0)),
            "80/20 demand": R.but(demand=DemandModel(popularity="pareto")),
            "80/20, hot stock by track": R.but(demand=DemandModel(
                popularity="pareto", slotting="near_track"))}
    return compare(arms, (1, 2, 3))


def site():
    """What the unknowns about the building are worth (needs the raw export)."""
    raw, graph = os.environ.get("FLOOR_EXPORT"), os.environ.get("FLOOR_GRAPH")
    if not raw:
        return {"skipped": "set FLOOR_EXPORT and FLOOR_GRAPH"}
    from warehouse_brain.floor_export import build
    e, g = json.load(open(raw)), json.load(open(graph))
    arms = {"base": R}
    for name, kw in {"aisles half as long": dict(pitch=0.2), "aisles 12% longer": dict(pitch=0.45),
                     "aisles open at both ends": dict(open_ends=True),
                     "far aisles included": dict(far_aisles=True),
                     "fifth pack-off position": dict(extra_pack=True)}.items():
        path = os.path.join("data", "private", name.replace(" ", "_").replace("%", "") + ".json")
        build(e, g, **kw).to_json(path)
        same = layout_for(path).n_zones == layout_for(R.layout).n_zones
        arms[name] = R.but(layout=path, staffing=R.staffing if same else None)
    return compare(arms, (1, 2, 3))


def human():
    """Today's model: people with trolleys, same map, orders and pace."""
    out = {}
    for name, dem in (("", R.demand), (", 66 lines", BIG_ORDERS)):
        for b, how in ((3, "fifo"), (6, "fifo"), (6, "matched")):
            r = [manual(R.but(seed=s, demand=dem), batching=how, boxes=b, tours=40)
                 for s in (1, 2, 3)]
            out[f"{b} boxes, {how}{name}"] = {k: st.mean(x[k] for x in r) for k in r[0]}
    return out


def day():
    """20,000 lines from a cold start to the last box packed."""
    return _days({"recommended": RECOMMENDED, "one shift": ONE_SHIFT, "two shifts": TWO_SHIFTS}, tuple(range(11, 16)))


def options():
    """Full days for the set-ups the report compares."""
    r = RECOMMENDED
    return _days({
        "13,000 lines, same crew": r.but(daily_lines=13_000),
        "66 lines a cart": r.but(demand=BIG_ORDERS, agvs=6, carts=24),
        "3 boxes a cart, 12 robots": r.but(policy=P.but(boxes_per_cart=3), agvs=12, carts=38),
        "3 lines a walk": r.but(policy=P.but(lines_per_trip=3)),
        "10 lines a walk": r.but(policy=P.but(lines_per_trip=10)),
        "everyone 10% slower": r.but(physics=Physics(walk_speed=1.3 / 1.1, handle_pick=6.6,
                                                     handle_drop=4.4)),
        "simple rules, 1 line a walk": r.but(policy=BASELINE)}, (11, 12))


def _flow(s):
    lay = layout_for(s.layout)
    w = FlowWorld(lay, s.policy, s.demand.orders(lay, 24000, s.seed), s.pickers, s.agvs,
                  s.carts, list(s.staffing) if s.staffing else None, s.physics,
                  s.seed, after=2700)
    w.run(2700 + 3 * 3600)
    return w.report()


def flow():
    """Where pick-bay time goes, and the longest anything gets stuck."""
    arms = {"recommended": R, "one shift": ONE,
            "one shift, no pack-off queue": ONE.but(policy=P.but(pack_direct=1e9))}
    r = pmap(_flow, [s.but(seed=k) for s in arms.values() for k in (1, 2, 3)])
    out = {}
    for i, n in enumerate(arms):
        x = r[i * 3:i * 3 + 3]
        out[n] = {"share": {k: st.mean(q["share"][k] for q in x) for k in x[0]["share"]},
                  **{m: {p: st.mean(q[m][p] for q in x) for p in x[0][m]} for m in
                     ("visit_min", "unattended_min", "finished_but_there_min", "robot_wait_s")},
                  "bays_in_use": st.mean(q["bays_in_use"] for q in x)}
    return out


def real_flow():
    """Where bay time goes, and the longest anything waits, on real-shaped orders."""
    if not HAVE:
        return SKIP
    r = pmap(_flow, [_real(seed=k)[0] for k in (1, 2, 3)])
    return {"10 pickers, 12 robots": {
        "share": {k: st.mean(q["share"][k] for q in r) for k in r[0]["share"]},
        **{m: {p: st.mean(q[m][p] for q in r) for p in r[0][m]} for m in
           ("visit_min", "unattended_min", "finished_but_there_min", "robot_wait_s")},
        "bays_in_use": st.mean(q["bays_in_use"] for q in r)}}


def payback():
    """Robots against people at the owner's 120 lines an hour (130 before 25 Dec, late)."""
    c, out = Costs(), {}
    for n, s in (("recommended", RECOMMENDED), ("one shift", ONE_SHIFT)):
        r = json.load(open(os.path.join(OUT, "day.json")))[n]
        buy, a, st_ = c.fleet_to_buy(s.agvs), r["all_in_pence"], r["station_labour"]
        out[n] = {"robots_bought": buy, "capital": buy * c.agv_price + s.carts * c.cart_price,
                  "robots_pence": a, "human_pence": c.human_pence,
                  "human_pence_if_others_handle_boxes": c.human_pence + st_,
                  "break_even_lines_per_person_hour": 100 * c.labour_hour / a,
                  "break_even_if_others_handle_boxes": 100 * c.labour_hour / (a - st_),
                  "seconds_a_box_to_match_human": c.station_s_per_box * max(
                      0.0, (c.human_pence - a + st_) / st_)}
    return out


def _gap(job):
    s, box_s = job
    return full_day(s, Costs(station_s_per_box=box_s))


def gap():
    """120 by hand includes box work (owner, 25 Dec): what gets robots under it?"""
    arms = {}
    for lines in (6, 10):
        for on, off in ((20, 7), (15, 6), (10, 5)):
            arms[f"{lines} lines a walk, {on + off} s a box"] = (RECOMMENDED.but(
                layout=R.layout + ":gates8", policy=P.but(lines_per_trip=lines),
                physics=Physics(load_box_s=on, pack_box_s=off)), on + off)
    seeds = (11, 12, 13, 14)
    r = pmap(_gap, [(s.but(seed=k), b) for s, b in arms.values() for k in seeds])
    out = {}
    for i, name in enumerate(arms):
        x = [q["all_in_pence"] for q in r[i * 4:i * 4 + 4]]
        out[name] = {"all_in_pence": st.mean(x), "low": min(x), "high": max(x),
                     "against_hand": st.mean(x) - Costs().human_pence}
    # No robots: the same people, but orders grouped by route instead of by age.
    # On generated orders only: ``real_orders`` finds a gain of about 1%.
    pair = [[manual(R.but(seed=k), batching=h, boxes=6, tours=60)["per_picker_hour"]
             for h in ("fifo", "matched")] for k in range(1, 7)]
    gain = [b / a for a, b in pair]
    rate = 120 * st.mean(gain)
    out["trolleys with orders grouped by route"] = {
        "gain": st.mean(gain), "gain_low": min(gain), "gain_high": max(gain), "lines_per_hour": rate,
        "all_in_pence": 100 * Costs().labour_hour / rate}
    return out


SAMPLE = os.path.join("data", "private", "sample_orders.json")
FAR_FLOOR = os.path.join("data", "private", "floor_far.json")      # far aisles included


def real_orders():
    """Orders shaped on seven real ones, far aisles in, and a limit on carrying."""
    if not (os.path.exists(SAMPLE) and os.path.exists(FAR_FLOOR)):
        return {"skipped": "needs the private sample orders"}
    d, small = SampledDemand(SAMPLE), SampledDemand(SAMPLE, only="small")
    basket = P.but(lines_per_box=4)                                 # 40 litres, 15 kg
    push = basket.but(carry_litres=120.0, carry_kg=50.0, units_per_trip=40, lines_per_trip=10)
    base = RECOMMENDED.but(layout=FAR_FLOOR, demand=d, policy=push)
    quick = Physics(load_box_s=10, pack_box_s=5)
    arms = {
        "hand basket, 40 litres": (base.but(policy=basket), 27),
        "push trolley": (base, 27),
        "push trolley, 7 pickers, 7 robots": (base.but(pickers=7, agvs=7, carts=26), 27),
        "push trolley, 12 pickers, 10 robots": (base.but(pickers=12, agvs=10, carts=34), 27),
        "push trolley, 16 pickers, 16 robots": (base.but(pickers=16, agvs=16, carts=46), 27),
        "push trolley, 15 s a box": (base.but(physics=quick), 15),
        "small items only, hand basket": (base.but(demand=small, policy=basket), 27),
        "small items only, push trolley": (base.but(demand=small), 27)}
    seeds = (11, 12, 13)
    r = pmap(_gap, [(s.but(seed=k), b) for s, b in arms.values() for k in seeds])
    keep = ("all_in_pence", "pick_labour", "station_labour", "equipment", "clock_h",
            "lines_per_hour", "metres_per_line", "km_per_picker")
    out = {}
    for i, (name, (s, _)) in enumerate(arms.items()):
        x = r[i * 3:i * 3 + 3]
        out[name] = {k: st.mean(q[k] for q in x) for k in keep}
        out[name].update(low=min(q["all_in_pence"] for q in x), high=max(q["all_in_pence"] for q in x),
                         per_picker_hour=out[name]["lines_per_hour"] / s.pickers)
    for name, dem in (("trolley model", d), ("trolley model, small items only", small)):
        for how in ("fifo", "matched"):
            x = [manual(base.but(seed=k, demand=dem), batching=how, boxes=6, tours=80)
                 for k in range(1, 7)]
            out[f"{name}, {how}"] = {k: st.mean(q[k] for q in x) for k in x[0]}
    return out


def real_levers():
    """The levers again on real-shaped orders (typical, says the owner)."""
    if not (os.path.exists(SAMPLE) and os.path.exists(FAR_FLOOR)):
        return {"skipped": "needs the private sample orders"}
    push = P.but(lines_per_box=4, carry_litres=120.0, carry_kg=50.0, units_per_trip=40,
                 lines_per_trip=10)
    b = RECOMMENDED.but(layout=FAR_FLOOR, demand=SampledDemand(SAMPLE), policy=push,
                        pickers=7, agvs=7, carts=26)
    at = lambda v, **k: b.but(layout=FAR_FLOOR + v, **k)
    quick = Physics(load_box_s=10, pack_box_s=5)
    arms = {
        "base": (b, 27),
        "marked crossings every 8 m": (at(":gates8"), 27),
        "never cross": (at(":no_crossing"), 27),
        "5 robots": (b.but(agvs=5, carts=22), 27), "9 robots": (b.but(agvs=9, carts=30), 27),
        "4 lines a walk": (b.but(policy=push.but(lines_per_trip=4)), 27),
        "6 lines a walk": (b.but(policy=push.but(lines_per_trip=6)), 27),
        "15 lines a walk": (b.but(policy=push.but(lines_per_trip=15)), 27),
        "80 litres a walk": (b.but(policy=push.but(carry_litres=80.0, carry_kg=30.0)), 27),
        "200 litres a walk": (b.but(policy=push.but(carry_litres=200.0, carry_kg=80.0)), 27),
        "handling 7 s a line": (b.but(physics=Physics(handle_pick=4.2, handle_drop=2.8)), 27),
        "15 s a box": (b.but(physics=quick), 15),
        "all together": (at(":gates8", physics=quick, policy=push.but(
            lines_per_trip=15, carry_litres=200.0, carry_kg=80.0)), 15)}
    seeds = (11, 12, 13)
    r = pmap(_gap, [(s.but(seed=k), x) for s, x in arms.values() for k in seeds])
    keep = ("all_in_pence", "pick_labour", "station_labour", "clock_h", "metres_per_line",
            "lines_per_hour", "crossings")
    out = {}
    for i, (name, (s, _)) in enumerate(arms.items()):
        x = r[i * 3:i * 3 + 3]
        d = [q["all_in_pence"] - z["all_in_pence"] for q, z in zip(x, r[:3])]
        out[name] = {**{k: st.mean(q[k] for q in x) for k in keep}, "against_base": st.mean(d),
                     "se": st.stdev(d) / 3 ** 0.5,
                     "per_picker_hour": st.mean(q["lines_per_hour"] for q in x) / s.pickers,
                     "crossings_per_hour": st.mean(q["crossings"] / q["finish_h"] for q in x)}
    return out


DAYS = [os.path.join("data", "private", "days", n + ".csv")
        for n in ("2026-12-17", "2026-12-22", "boxes")]
HAVE = all(map(os.path.exists, DAYS + [SAMPLE]))
SKIP = {"skipped": "needs the private picking days"}
# Seconds a line are fitted, not measured: with them, and the same 27 s a box that the
# robots' boxes cost, the trolley model gives the owner's 120 lines an hour.
FLOOR = Physics(handle_pick=7.6, handle_drop=5.0)
QUICK = FLOOR.but(load_box_s=10, pack_box_s=5)


def _real(**kw):
    """The plan on the two real mornings: carts as the WMS loaded them, walks that
    serve several carts and carry what a small push trolley holds."""
    pol = P.but(boxes_per_cart=6, orders_per_cart=1, lines_per_box=5, lines_per_trip=10,
                units_per_trip=40, carry_litres=120.0, carry_kg=50.0)
    b = Scenario(layout=RECOMMENDED.layout, demand=RealDays(tuple(DAYS[:2]), SAMPLE),
                 policy=pol, physics=FLOOR, pickers=10, agvs=12, carts=36)
    return b.but(**kw), pol


def _today(**kw):
    """How the exports suggest it runs: about 3 lines confirmed together, one cart."""
    b, pol = _real()
    return b.but(policy=pol.but(lines_per_trip=4, multi_cart=False)).but(**kw)


def _boxes(**kw):
    """The 16 December file (marked simulated): the dispatcher fills carts itself."""
    b, pol = _real()
    return b.but(demand=RealDays((DAYS[2],), SAMPLE, by_box=True),
                 policy=pol.but(orders_per_cart=99, lines_per_box=0)).but(**kw)


def _day(job):
    """One full day, robots and by hand on the same orders and the same terms: pence
    per hour worked, no paid breaks or shift rounding on either side, and the same
    seconds a box. "quoted" adds breaks and whole half-shifts, for robots only."""
    s, box_s, costs = job
    c = Costs(station_s_per_box=box_s, **costs)
    r = full_day(s, c)
    gross = c.shift_h / (c.shift_h - c.paid_break_min / 60.0)
    pick = 100 * s.pickers * r["clock_h"] / gross * c.labour_hour / r["lines"]
    boxes = r["station_labour"] / gross
    hand = manual(s, c, boxes=6, tours=120,
                  handover_s=box_s)
    return {"robots": pick + boxes + r["equipment"], "hand_model": hand["pence"],
            "quoted": r["all_in_pence"], "lines_per_hour": r["lines"] / r["clock_h"] * gross,
            "clock_h": r["clock_h"], "metres_per_line": r["metres_per_line"],
            "pick": pick, "boxes": boxes, "kit": r["equipment"]}


def _real_days(arms, seeds=(11, 12, 13)):
    """arms: name -> (scenario, seconds a box, cost changes). Hand picking is
    scaled so that today's inputs give the owner's 120 lines an hour."""
    r = pmap(_day, [(s.but(seed=k), b, c) for s, b, c in arms.values() for k in seeds])
    n, bar, out = len(seeds), Costs().human_pence, {}
    base = r[:n]
    for i, (name, (sc, _, _)) in enumerate(arms.items()):
        x = r[i * n:i * n + n]
        out[name] = {k: st.mean(q[k] for q in x) for k in x[0]}
        d = [q["robots"] - z["robots"] for q, z in zip(x, base)]
        out[name].update(change=st.mean(d), se=st.stdev(d) / n ** 0.5,
                         per_picker_hour=out[name]["lines_per_hour"] / sc.pickers,
                         by_hand=bar * st.mean(q["hand_model"] / z["hand_model"]
                                               for q, z in zip(x, base)))
    return out


def _run(arms):
    return _real_days(arms) if HAVE else SKIP


def _pairs():
    b, pol_ = _real()
    d, ph = b.demand, b.physics
    arm = lambda box=27.0, costs=None, **kw: (b.but(**kw), box, costs or {})
    pol = lambda **kw: arm(policy=pol_.but(**kw))
    phy = lambda **kw: arm(physics=ph.but(**kw))
    return {
        "How pickers walk": ("several carts a walk", "one cart, 3 lines, as today", arm(),
                             (_today(), 27.0, {})),
        "What a picker can bring back in one walk": ("200 litres", "40 litres",
            pol(carry_litres=200.0, carry_kg=80.0), pol(carry_litres=40.0, carry_kg=15.0)),
        "Seconds to load and unload a box": ("15", "40", arm(15.0, physics=QUICK),
            arm(40.0, physics=ph.but(load_box_s=30, pack_box_s=10))),
        "Seconds to pick and drop a line": ("10", "16",
            phy(handle_pick=6.0, handle_drop=4.0), phy(handle_pick=9.6, handle_drop=6.4)),
        "Fast sellers beside the cart stops": ("busiest fifth moved", "as today",
            arm(demand=replace(d, reslot=0.2)), arm()),
        "Size of what customers order": ("half the volume", "1.5 times",
            arm(demand=replace(d, size=0.5)), arm(demand=replace(d, size=1.5))),
        "Walking speed": ("1.45 m/s", "1.15 m/s", phy(walk_speed=1.45), phy(walk_speed=1.15)),
        "Robots running for 10 pickers": ("12", "7", arm(), arm(agvs=7)),
        "Robot speed": ("1.3 m/s", "0.7 m/s", phy(agv_tile_s=1 / 1.3), phy(agv_tile_s=1 / 0.7)),
        "Chats and stoppages": ("half", "double", phy(pause_mean=75.0), phy(pause_mean=300.0)),
        "Lines a day": ("30,000", "7,000", arm(daily_lines=30_000), arm(daily_lines=7_000)),
        "Price of a robot": ("£7,000", "£13,000", arm(costs={"agv_price": 7000.0}),
                             arm(costs={"agv_price": 13000.0})),
        "Crossing the track": ("allowed", "never", arm(),
                               arm(layout=b.layout + ":no_crossing")),
        "Full cost of a person": ("£36,450", "£44,550", arm(costs={"employer_multiple": 1.35}),
                                  arm(costs={"employer_multiple": 1.65}))}


def drivers():
    """Every input swung from a good to a bad but believable value."""
    if not HAVE:
        return SKIP
    pairs = _pairs()
    arms = {"base": (_real()[0], 27.0, {})}
    for k, (_, _, good, bad) in pairs.items():
        arms[k + "|good"], arms[k + "|bad"] = good, bad
    r = _real_days(arms)
    rows = []
    for k, (g, h, *_) in pairs.items():
        x, y = r[k + "|good"], r[k + "|bad"]
        rows.append({"input": k, "good": g, "bad": h, "good_run": x, "bad_run": y,
                     "swing": y["robots"] - x["robots"],
                     "hand_swing": y["by_hand"] - x["by_hand"]})
    rows.sort(key=lambda q: -q["swing"])
    return {"base": r["base"], "rows": rows}


def path():
    """From how the floor seems to run today to the best plan, one change at a time,
    all on the same real orders."""
    b = _real()[0]
    near = replace(b.demand, reslot=0.2)
    fast = QUICK.but(handle_pick=6.0, handle_drop=4.0)
    return _run({
        "plan": (b, 27.0, {}),                     # first: by hand is scaled to this one
        "as today: 3 lines a walk": (_today(), 27.0, {}),
        "+ 15 s a box": (b.but(physics=QUICK), 15.0, {}),
        "+ fast sellers by the stops": (b.but(physics=QUICK, demand=near), 15.0, {}),
        "+ 10 s a line": (b.but(physics=fast, demand=near), 15.0, {})})


def crews():
    b = _real()[0]
    arms = {"crew 10": (b, 27.0, {})}
    for k, a, c in ((6, 7, 24), (7, 8, 27), (8, 10, 30), (12, 14, 42), (16, 18, 48),
                    (20, 22, 54), (24, 26, 58)):
        arms[f"crew {k}"] = (b.but(pickers=k, agvs=a, carts=c), 27.0, {})
    for a in (6, 8, 10, 14):
        arms[f"crew 10, {a} robots"] = (b.but(agvs=a), 27.0, {})
    arms["crew 6 at 7,000 lines"] = (b.but(daily_lines=7000, pickers=6, agvs=7, carts=24),
                                     27.0, {})
    return _run(arms)


def one_shift():
    """What it takes to finish 20,000 lines inside one shift."""
    b, pol = _real(pickers=20, agvs=22, carts=54)
    top = pol.but(orders_per_cart=99)
    return _run({
        "20 pickers, 22 robots": (b, 27.0, {}),
        "15 s a box": (b.but(physics=QUICK), 15.0, {}),
        "carts topped up to 6 boxes": (b.but(policy=top), 27.0, {}),
        "15 s a box, topped up": (b.but(policy=top, physics=QUICK), 15.0, {}),
        "15 s a box, 24 pickers, 26 robots": (
            b.but(physics=QUICK, pickers=24, agvs=26, carts=58), 15.0, {})})


def doubts():
    """The guesses that could move the answer most, robots and by hand alike."""
    b, pol = _real()
    d = b.demand
    arms = {"plan": (b, 27.0, {}),
            "carts topped up to 6 boxes": (b.but(policy=pol.but(orders_per_cart=99)), 27.0, {}),
            "16 December file": (_boxes(), 27.0, {})}
    # The owner's 120 an hour implies different seconds a line for different trolley loads
    for name, h in (("trolley of one job", 10.1), ("trolley of 12 boxes", 15.2)):
        ph = FLOOR.but(handle_pick=0.6 * h, handle_drop=0.4 * h)
        arms[name] = (b.but(physics=ph), 27.0, {})
        arms[name + ", as today"] = (_today(physics=ph), 27.0, {})
    for k in range(1, 7):
        arms[f"other sizes {k}"] = (b.but(demand=replace(d, size_seed=k)), 27.0, {})
    for k in (0, 1):
        arms[f"only {DAYS[k][-14:-4]}"] = (b.but(demand=replace(d, files=(DAYS[k],))), 27.0, {})
    return _run(arms)


def _rate(s):
    return simulate(s)


def check_today():
    """The floor as it seems to run today: lines an hour for each crew size, to set
    against what the two real mornings recorded."""
    if not HAVE:
        return SKIP
    out = {}
    arms = {f"{k} pickers": _today(pickers=k, agvs=max(6, k + 2), carts=30)
            for k in (4, 5, 6, 7, 8, 10)}
    arms["the plan, 10 pickers"] = _real()[0]
    for name, s in arms.items():
        r = pmap(_rate, [s.but(seed=x, warmup_h=0.75, hours=2.0) for x in (1, 2, 3)])
        out[name] = {q: st.mean(z[q] for z in r) for q in (
            "lines_per_hour", "per_picker_hour", "lines_per_trip", "metres_per_line")}
    return out


def _shock(job):
    kind, seed = job
    s = RECOMMENDED.but(seed=seed)
    lay = layout_for(s.layout)
    w = World(lay, s.policy, s.demand.orders(lay, 14000, seed), s.pickers, s.agvs,
              s.carts, list(s.staffing) if s.staffing else None, s.physics, seed)
    w.run(5400)
    if kind == "robot dead on track 5 min":
        while not (on := [a for a in w.agvs if a.node < w.n_track]):
            w.run(w.now + 1.0)
        a = on[0]
        a.next_stall = w.now
        w.stall_once = 300.0
    elif kind == "20% of pickers stop for 15 min":
        for x in w.people[::5]:
            x.next_pause, x.long_pause = w.now, 900.0
    before = w.stats["lines"]
    marks = []
    for q in range(1, 9):
        w.run(5400 + q * 900)
        marks.append(w.stats["lines"] - before)
        before = w.stats["lines"]
    return marks


def shocks():
    """Lines per quarter hour after a disruption at time zero."""
    kinds = ("nothing", "robot dead on track 5 min", "20% of pickers stop for 15 min")
    jobs = [(k, s) for k in kinds for s in range(1, 9)]
    res = pmap(_shock, jobs)
    return {k: [st.mean(r[q] for (kk, _), r in zip(jobs, res) if kk == k)
                for q in range(8)] for k in kinds}


def floor_cost():
    """A bound no policy can beat: every walk goes at least to its lines."""
    c, lay, out = Costs(), layout_for(R.layout), {}
    pick = [lay.slot_pt[i] for i, s in enumerate(lay.slots) if s.kind == "pick"]
    orders = R.demand.orders(lay, 20000, 1)
    near = [min(lay.dist[lay.loc_pt[l[1]]][q] for q in pick) for o in orders for l in o]
    kit = 100 * c.equipment_day(R.agvs, R.carts) / 20000
    for k in (1, 4, 6, 8, 12):
        secs = (2 * st.mean(near) / k / 1.3 + 10.0) * (1 + 150 / 2700)
        out[str(k)] = {"pence": 100 * c.labour_hour * secs / 3600 + kit}
    return out


def _roll(job):
    from warehouse_brain.rollout import RolloutWorld
    seed, on = job
    s = R.but(seed=seed)
    lay = layout_for(s.layout)
    w = RolloutWorld(lay, s.policy, s.demand.orders(lay, 9000, seed), s.pickers, s.agvs,
                     s.carts, list(s.staffing) if s.staffing else None, s.physics, seed)
    w.start_at = 1800.0 if on else float("inf")
    w.run(1800)
    a = w.stats["lines"]
    w.run(1800 + 1200)
    return {"lines_per_hour": (w.stats["lines"] - a) * 3.0, "changed": w.changed,
            "decisions": len(w.think), "think_s": st.mean(w.think) if w.think else 0.0}


def probabilistic():
    """Rules versus Monte Carlo rollouts for every picker decision (slow)."""
    seeds = range(1, 9)
    jobs = [(s, on) for on in (False, True) for s in seeds]
    res = pmap(_roll, jobs)
    n = len(seeds)
    d = [b["lines_per_hour"] - a["lines_per_hour"] for a, b in zip(res[:n], res[n:])]
    return {"rules": st.mean(r["lines_per_hour"] for r in res[:n]),
            "rollouts": st.mean(r["lines_per_hour"] for r in res[n:]),
            "gain": st.mean(d), "gain_se": st.stdev(d) / n ** 0.5,
            "think_s": st.mean(r["think_s"] for r in res[n:]),
            "changed_share": sum(r["changed"] for r in res[n:]) / sum(r["decisions"] for r in res[n:])}


def speed():
    """Decision latency on one CPU core."""
    s, lay = RECOMMENDED, layout_for(RECOMMENDED.layout)
    w = World(lay, s.policy, s.demand.orders(lay, 9000, 1), s.pickers, s.agvs, s.carts,
              list(s.staffing) if s.staffing else None, s.physics, 1)
    took, real = [], w.ctl.decide

    def timed(now):
        t = time.perf_counter()
        r = real(now)
        took.append((time.perf_counter() - t) * 1000)
        return r
    w.ctl.decide = timed
    w.run(2.5 * 3600)
    took.sort()
    return {"decisions": len(took), "median_ms": took[len(took) // 2],
            "p99_ms": took[int(len(took) * 0.99)], "max_ms": took[-1]}


def main(names):
    os.makedirs(OUT, exist_ok=True)
    for name in names:
        t = time.time()
        res = globals()[name]()
        with open(os.path.join(OUT, name + ".json"), "w") as f:
            json.dump(res, f, indent=1)
        print(f"== {name} ({time.time() - t:.0f}s)")
        first = next(iter(res.values()))
        if isinstance(first, dict) and "runs" in first:
            print(show(res))
            k0 = next(iter(res))
            for k in list(res)[1:]:
                m, se = paired(res[k0], res[k])
                print(f"   {k:<44} {m:+.2f}p ± {se:.2f}")
        else:
            print(json.dumps(res, indent=1)[:2500])


if __name__ == "__main__":
    main(sys.argv[1:])
