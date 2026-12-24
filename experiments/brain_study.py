"""The study behind results/brain/REPORT.md. Each section runs on its own:

    python -m experiments.brain_study fleet ladder lines rcs ...

Every section writes results/brain/<section>.json. All arms in a section see
the same orders per seed.
"""
from __future__ import annotations

import json
import os
import statistics as st
import sys
import time

from warehouse_brain.demand import DemandModel
from warehouse_brain.economics import Costs
from warehouse_brain.manual import manual
from warehouse_brain.policy import BASELINE, Policy
from warehouse_brain.runner import (RECOMMENDED, Scenario, compare, full_day,
                                    layout_for, paired, pmap, show, simulate)
from warehouse_brain.world import Physics, World

OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                   "results", "brain")
P = RECOMMENDED.policy
R = RECOMMENDED.but(warmup_h=0.5, hours=2.0)
TODAY = R.but(layout="base", staffing=None)          # the map as drawn


def fleet():
    """Pickers x robots: cheapest way to pick 20,000 lines a day."""
    arms = {f"{p}p {a}a": R.but(pickers=p, agvs=a, carts=round(2.5 * p) + 8, staffing=None)
            for p in (10, 12, 14, 16, 18, 20) for a in (10, 14, 18, 22)}
    return compare(arms, (1, 2))


def ladder():
    """From simple rules to the recommendation, one change at a time."""
    base = TODAY.but(policy=BASELINE, pickers=16, agvs=22, carts=30)
    p1 = P.but(lines_per_trip=1)
    big = dict(pickers=16, agvs=22, carts=38)
    return compare({
        "Simple rules, map as drawn": base,
        "+ decision engine": TODAY.but(policy=p1, **big),
        "+ 4 lines per walk": TODAY.but(policy=p1.but(lines_per_trip=4), **big),
        "+ 6 lines per walk": TODAY.but(policy=P, **big),
        "+ 8 pack-off positions": TODAY.but(policy=P, layout="pack8", **big),
        "+ pick from facing bays": TODAY.but(policy=P, layout="pack8+more_slots",
                                             pickers=16, agvs=22, carts=48),
        "+ right-sized fleet": R,
    }, (1, 2, 3, 4))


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
        "no parking when stuck": dict(park_after=1e9),
        "choose stop at lift": dict(late_bind=True),
    }.items()}}, (1, 2, 3, 4))


def lines():
    """Lines carried per walk."""
    return compare({str(k): R.but(policy=P.but(lines_per_trip=k))
                    for k in (1, 2, 3, 4, 6, 8, 10, 12)}, (1, 2, 3))


def rcs():
    """What does 'never send to an occupied slot' cost?"""
    pred = P.but(rcs_mode="predict")
    out = {}
    for name, sc in {"recommended": R, "map as drawn": TODAY.but(pickers=16, agvs=22, carts=38)}.items():
        out[f"{name}: strict"] = sc
        out[f"{name}: predictive, 10 s margin"] = sc.but(policy=pred)
        out[f"{name}: predictive, no margin"] = sc.but(policy=pred.but(predict_margin=0.0))
    return compare(out, tuple(range(1, 9)))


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
            "handling 6 s a line": phy(handle_pick=3.5, handle_drop=2.5),
            "handling 16 s a line": phy(handle_pick=10.0, handle_drop=6.0),
            "robots 0.7 m/s": phy(agv_tile_s=1 / 0.7), "robots 1.5 m/s": phy(agv_tile_s=1 / 1.5),
            "lift 10 s": phy(lift_s=10.0),
            "no interruptions": phy(pause_every=1e12),
            "interruptions doubled": phy(pause_every=1350.0),
            "robot stalls x4": phy(stall_every=3600.0),
            "2 boxes a cart": R.but(policy=P.but(boxes_per_cart=2)),
            "4 boxes a cart": R.but(policy=P.but(boxes_per_cart=4)),
            "4 lines an order": R.but(demand=DemandModel(lines_mean=4.0, lines_sd=3.0)),
            "10 lines an order": R.but(demand=DemandModel(lines_mean=10.0, lines_sd=6.0)),
            "80/20 demand": R.but(demand=DemandModel(popularity="pareto")),
            "80/20, hot stock by track": R.but(demand=DemandModel(popularity="pareto", slotting="near_track")),
            "pickers may cross": R.but(layout=R.layout + "+crossings", staffing=None,
                                       policy=P.but(stop_cost=60.0))}
    return compare(arms, (1, 2, 3))


def human():
    """Today's model: people with trolleys, same map, orders and pace."""
    out = {}
    for b in (3, 6):
        for how in ("fifo", "matched"):
            r = [manual(Scenario(seed=s), batching=how, boxes=b, tours=60) for s in (1, 2, 3)]
            out[f"{b} boxes, {how}"] = {k: st.mean(x[k] for x in r) for k in r[0]}
    return out


def day():
    """20,000 lines from a cold start to the last box packed."""
    runs = pmap(full_day, [RECOMMENDED.but(seed=s) for s in range(11, 19)])
    return {"runs": [{k: v for k, v in r.items()} for r in runs],
            "finish_h": [min(r["finish_h"] for r in runs), st.mean(r["finish_h"] for r in runs),
                         max(r["finish_h"] for r in runs)],
            "pence": st.mean(r["pence"] for r in runs)}


def options():
    """Full 20,000-line days for the set-ups the report compares."""
    arms = {"recommended": RECOMMENDED,
            "14 pickers, 21 robots": RECOMMENDED.but(pickers=14, agvs=21, carts=43),
            "map as drawn": RECOMMENDED.but(layout="base"),
            "4 lines a walk": RECOMMENDED.but(policy=P.but(lines_per_trip=4)),
            "1 line a walk": RECOMMENDED.but(policy=P.but(lines_per_trip=1)),
            "13,000 lines": RECOMMENDED.but(daily_lines=13_000)}
    jobs = [s.but(seed=k) for s in arms.values() for k in (11, 12, 13)]
    r = pmap(full_day, jobs)
    return {n: {m: st.mean(x[m] for x in r[i * 3:i * 3 + 3]) for m in ("finish_h", "pence")}
            for i, n in enumerate(arms)}


def payback():
    """Cash case for robots against each trolley benchmark (needs day, human)."""
    c = Costs()
    load = lambda n: json.load(open(os.path.join(OUT, n + ".json")))
    robots, r = load("day")["pence"], RECOMMENDED
    picks = r.daily_lines * c.working_days
    kit = 100 * c.equipment_day(r.agvs, r.carts) / r.daily_lines
    buy = c.fleet_to_buy(r.agvs)
    capital = buy * c.agv_price + r.carts * c.cart_price
    out = {"robots_bought": buy, "capital": capital, "kit_pence": kit}
    for k, v in load("human").items():
        saving = (v["pence"] - (robots - kit)) / 100 * picks - buy * c.agv_price * c.agv_maintenance
        out[k] = {"cash_saving_per_year": saving,
                  "payback_years": capital / saving if saving > 0 else None}
    return out


def _shock(job):
    kind, seed = job
    s = RECOMMENDED.but(seed=seed)
    lay = layout_for(s.layout)
    w = World(lay, s.policy, s.demand.orders(lay, 14000, seed), s.pickers, s.agvs,
              s.carts, list(s.staffing) if s.staffing else None, s.physics, seed)
    w.run(5400)
    if kind == "robot dead on track 5 min":
        a = next(a for a in w.agvs if a.tile is not None)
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
    w.run(1800 + 2400)
    return {"lines_per_hour": (w.stats["lines"] - a) * 1.5, "changed": w.changed,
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
