"""Run paired experiments: every arm sees the same orders for a given seed."""
from __future__ import annotations

import os
import statistics as st
import time
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field, replace

from .demand import DemandModel
from .economics import Costs
from .layout import from_legacy_map
from .policy import Policy
from .world import Physics, World

_LAYOUTS: dict = {}


def gates(layout, every: int):
    """The same floor, crossed only at marked points *every* so many metres."""
    from .layout import Layout
    d, cells = dict(layout.data), sorted(map(tuple, layout.crossings))
    step, wide = round(every / layout.tile_m), round(1.5 / layout.tile_m)
    keep = [c for c in cells if (c[0] + c[1]) % step < wide]
    shut = set(cells) - set(keep)
    d.update(crossings=[list(c) for c in keep],
             barriers=d["barriers"] + [list(c) for c in sorted(shut)])
    return Layout(d)


def layout_for(variant: str = "base"):
    """'base', a path to a layout JSON, or any of these joined with '+':
    'crossings' 'more_slots' 'all_slots' 'pack6' 'pack8' 'no_track'"""
    if variant.endswith(".json:no_track") and variant not in _LAYOUTS:
        from .layout import Layout              # the same floor without robots
        d = dict(layout_for(variant[:-9]).data)
        d.update(crossings=d["track"], barriers=[], crossing_penalty_m=0.0)
        _LAYOUTS[variant] = Layout(d)
    if ".json:gates" in variant and variant not in _LAYOUTS:
        base, n = variant.split(":gates")
        _LAYOUTS[variant] = gates(layout_for(base), int(n))
    if ".json:no_crossing" in variant and variant not in _LAYOUTS:
        from .layout import Layout
        d = dict(layout_for(variant[:-12]).data)
        d.update(barriers=d["barriers"] + d["crossings"], crossings=[])
        _LAYOUTS[variant] = Layout(d)
    if variant not in _LAYOUTS:
        from .layout import Layout
        _LAYOUTS[variant] = (
            Layout.from_json(variant) if variant.endswith(".json") else
            from_legacy_map(crossings="crossings" in variant,
                            extra_pick_slots=("all" if "all_slots" in variant else
                                              "opposite" if "more_slots" in variant
                                              else ""),
                            extra_pack_slots=(4 if "pack8" in variant else
                                              2 if "pack6" in variant else 0),
                            no_track="no_track" in variant))
    return _LAYOUTS[variant]


@dataclass(frozen=True)
class Scenario:
    policy: Policy = Policy()
    physics: Physics = Physics()
    demand: DemandModel = field(default_factory=DemandModel)
    layout: str = "base"
    pickers: int = 14
    agvs: int = 14
    carts: int = 30
    staffing: tuple | None = None
    warmup_h: float = 0.75
    hours: float = 3.0                # measured after warm-up
    daily_lines: int = 20_000
    seed: int = 1
    hours_a_day: float = 2 * 7.5 - 2 / 3     # worked: two shifts less paid breaks

    def but(self, **kw) -> "Scenario":
        return replace(self, **kw)


def simulate(s: Scenario, costs: Costs = Costs(), recorder=None) -> dict:
    """Steady-state run: endless orders, warm-up excluded."""
    t0 = time.perf_counter()
    lay = layout_for(s.layout)
    orders = s.demand.orders(lay, int(400 * s.pickers * (s.warmup_h + s.hours)), s.seed)
    w = World(lay, s.policy, orders, s.pickers, s.agvs, s.carts,
              list(s.staffing) if s.staffing else None, s.physics, s.seed, recorder)
    w.run(s.warmup_h * 3600)
    a, g0 = dict(w.stats), w.go_rounds
    w.run((s.warmup_h + s.hours) * 3600)
    d = {k: v - a[k] for k, v in w.stats.items()}
    secs = s.hours * 3600
    spend = costs.spend_per_hour(s.pickers, s.agvs, s.carts, d["boxes"] / s.hours, s.hours_a_day)
    lph, L, C = d["lines"] / s.hours, max(1, d["lines"]), max(1, d["carts"])
    ps = s.pickers * secs
    return {
        "lines_per_hour": lph,
        "lines_per_pound": lph / spend, "spend_per_hour": spend,
        "boxes_per_hour": d["boxes"] / s.hours,
        "lines_per_person": lph / costs.people(s.pickers, d["boxes"] / s.hours),
        "pence": costs.pence_per_pick(lph, s.pickers, s.agvs, s.carts, s.daily_lines),
        "per_picker_hour": lph / s.pickers,
        "hours_for_day": s.daily_lines / lph if lph else float("inf"),
        "walk_share": d["walk"] / ps, "handle_share": d["handle"] / ps,
        "pause_share": d["pause"] / ps, "wait_share": d["wait"] / ps,
        "idle_share": max(0.0, 1 - (d["walk"] + d["handle"] + d["pause"] + d["wait"]) / ps),
        "metres_per_line": d["metres"] / L, "crossings_per_hour": d["crossings"] / s.hours,
        "lines_per_trip": L / max(1, d["trips"]), "second_walks": d["extra_trips"] / L,
        "stops_per_cart": d["stops"] / C, "cycle_min": d["cycle"] / C / 60,
        "agv_drive_share": d["drive"] / (s.agvs * secs),
        "agv_blocked_share": d["blocked"] / (s.agvs * secs),
        "laden_m_per_cart": d["laden"] / C, "empty_m_per_cart": d["empty"] / C,
        "parked": w.ctl.parked,
        "go_rounds": w.go_rounds - g0, "carts_per_hour": d["carts"] / s.hours,
        "wall_s": time.perf_counter() - t0,
    }


def full_day(s: Scenario, costs: Costs = Costs(), recorder=None) -> dict:
    """Pick exactly one day's orders, cold start to last box packed."""
    lay = layout_for(s.layout)
    orders = s.demand.orders(lay, s.daily_lines, s.seed)
    w = World(lay, s.policy, orders, s.pickers, s.agvs, s.carts,
              list(s.staffing) if s.staffing else None, s.physics, s.seed, recorder)
    end = w.run_until_empty()
    lines, h = w.stats["lines"], end / 3600
    return {"finish_h": h, "lines": lines, "lines_per_hour": lines / h,
            "pence": costs.pence_per_pick(lines / h, s.pickers, s.agvs, s.carts, lines),
            **costs.all_in(h, s.pickers, s.agvs, s.carts, lines, w.stats["boxes"]),
            "metres_per_line": w.stats["metres"] / lines, "crossings": w.stats["crossings"],
            "km_per_picker": w.stats["metres"] / s.pickers / 1000,
            "hourly": w.hourly, "boxes": w.stats["boxes"]}


_POOL = None


def pmap(fn, items, workers: int | None = None) -> list:
    """Parallel map. Workers are forked, so they share the loaded layouts."""
    global _POOL
    if _POOL is None:
        layout_for("base")
        _POOL = ProcessPoolExecutor(workers or os.cpu_count())
    return list(_POOL.map(fn, items, chunksize=1))


def reward(r: dict, need: float = 0.0) -> float:
    """What the study optimises: useful lines per pound spent.

    With *need* (lines an hour the day requires), lines beyond it earn nothing while
    their people and robots still cost, so nobody can win by swamping the floor. A plan
    that falls short is cut hard, so nobody can win by staying small either. Without
    *need* it is plain lines per pound: right for comparing rules with one fixed crew."""
    if not need:
        return r["lines_per_pound"]
    share = r["lines_per_hour"] / need
    return r["lines_per_pound"] * min(1.0, 1 / share) * min(1.0, share) ** 3


def compare(arms: dict[str, Scenario], seeds=(1, 2, 3, 4), fn=simulate) -> dict:
    """{arm: {metric: mean, 'runs': [...], 'se': standard error of pence}}"""
    jobs = [sc.but(seed=s) for sc in arms.values() for s in seeds]
    res = pmap(fn, jobs)
    out = {}
    for i, name in enumerate(arms):
        runs = res[i * len(seeds):(i + 1) * len(seeds)]
        m = {k: st.mean(r[k] for r in runs) for k in runs[0]
             if isinstance(runs[0][k], (int, float))}
        m["runs"] = [r["pence"] for r in runs]
        m["se"] = st.stdev(m["runs"]) / len(runs) ** 0.5 if len(runs) > 1 else 0.0
        out[name] = m
    return out


def paired(a: dict, b: dict) -> tuple[float, float]:
    """Mean and standard error of (b - a) in pence, paired by seed."""
    d = [y - x for x, y in zip(a["runs"], b["runs"])]
    return st.mean(d), (st.stdev(d) / len(d) ** 0.5 if len(d) > 1 else 0.0)


def show(res: dict) -> str:
    cols = [("lines_per_hour", "lines/h", "%.0f"), ("lines_per_pound", "lines/£", "%.2f"),
            ("lines_per_person", "/person", "%.0f"), ("pence", "pence", "%.2f"),
            ("se", "±se", "%.2f"), ("per_picker_hour", "/picker", "%.0f"),
            ("walk_share", "walk", "%.2f"), ("idle_share", "idle", "%.2f"),
            ("wait_share", "wait", "%.2f"), ("lines_per_trip", "l/trip", "%.2f"),
            ("stops_per_cart", "stops", "%.1f"), ("cycle_min", "cycle", "%.0f"),
            ("agv_drive_share", "agv", "%.2f"), ("agv_blocked_share", "blk", "%.2f"),
            ("laden_m_per_cart", "laden", "%.0f"), ("empty_m_per_cart", "empty", "%.0f"),
            ("parked", "parkd", "%.0f"), ("wall_s", "wall", "%.1f")]
    w = max(len(k) for k in res) + 1
    lines = [" " * w + " ".join(f"{c[1]:>8}" for c in cols)]
    for k, r in res.items():
        lines.append(f"{k:<{w}}" + " ".join(f"{c[2] % r[c[0]]:>8}" for c in cols if c[0] in r))
    return "\n".join(lines)


# The real floor, when its (private) layout file is present; else the old map
SITE = os.environ.get("BRAIN_LAYOUT", "data/private/floor.json")
ON_SITE = os.path.exists(SITE)

# Recommended set-ups: see results/brain/REPORT.md. On the real floor pickers may
# cross the track, so the whole floor is one zone and needs no fixed crew split.
if ON_SITE:
    RECOMMENDED = Scenario(layout=SITE, pickers=10, agvs=10, carts=34)
    ONE_SHIFT = RECOMMENDED.but(pickers=16, agvs=20, carts=48)
    TWO_SHIFTS = RECOMMENDED.but(pickers=7, agvs=7, carts=26)
else:
    RECOMMENDED = Scenario(layout="pack8+more_slots", pickers=12, agvs=18, carts=38)
    ONE_SHIFT = RECOMMENDED.but(pickers=17, agvs=25, carts=48)
    TWO_SHIFTS = RECOMMENDED.but(pickers=9, agvs=14, carts=30)
