"""Policy search for the most lines per pound (``runner.reward``).

Random sampling, successive halving, then local refinement.

Every candidate faces the same orders and the same bad luck (common random
numbers), so small differences are real. Winners are always re-scored on
seeds the search never saw.
"""
from __future__ import annotations

import json
import random
import sys
from dataclasses import asdict

from .policy import Policy
from .runner import Scenario, compare, reward, show

SPACE = {
    "stop_cost": (10, 20, 30, 45, 60, 80, 110, 150, 200),
    "w_travel": (0.0, 0.1, 0.2, 0.3, 0.5, 0.8, 1.2),
    "w_load": (0, 5, 10, 20, 40, 60, 100, 150),
    "reserve_slots": (0, 1, 2, 3, 5),
    "wip_per_picker": (1.2, 1.5, 1.8, 2.1, 2.5, 3.0, 3.5),
    "w_finish": (0, 5, 10, 20, 40, 60),
    "w_age": (0.0, 0.25, 0.5, 1.0, 2.0, 4.0),
    "lookahead": (1, 1, 2),
    "stay_value": (0, 20, 40, 60, 90, 120, 160),
    "w_unblock": (0, 20, 40, 80, 120),
    "w_wait": (0.0, 0.1, 0.3, 0.6, 1.0),
    "wait_closer": (True, False),
    "precall": (0.0, 0.0, 10.0, 30.0),
    "late_bind": (True, True, False),
    "park_after": (30.0, 60.0, 120.0, 240.0),
    "far_value": (0.0, 0.25, 0.5, 1.0, 2.0, 4.0),
    "seeds": (2, 3, 5, 8, 12),
    "seed_gap": (3.0, 5.0, 8.0),
    "neighbours": (12, 24, 40),
    "carts_per_trip": (3, 4, 6, 8),
    "lines_per_trip": (6, 8, 10, 12, 15),
}


def sample(base: Policy, rng) -> Policy:
    return base.but(**{k: rng.choice(v) for k, v in SPACE.items()})


def nudge(base: Policy, rng, n=2) -> Policy:
    kw = {}
    for k in rng.sample(list(SPACE), n):
        vals = sorted(set(SPACE[k]))
        cur = getattr(base, k)
        i = min(range(len(vals)), key=lambda j: abs(vals[j] - cur))
        kw[k] = vals[max(0, min(len(vals) - 1, i + rng.choice((-1, 1))))]
    return base.but(**kw)


def search(scn: Scenario, start: Policy, n: int = 96, rounds: int = 5,
           seed: int = 0, log=print, need: float = 0.0) -> Policy:
    score = lambda res: {k: reward(r, need) for k, r in res.items()}
    rng = random.Random(seed)
    pool = [start] + [sample(start, rng) for _ in range(n // 2)] + \
           [nudge(start, rng, rng.choice((1, 2, 3))) for _ in range(n - n // 2 - 1)]
    for keep, seeds in ((n // 4, (101,)), (max(4, n // 12), (101, 102, 103))):
        res = compare({str(i): scn.but(policy=p) for i, p in enumerate(pool)}, seeds)
        got = score(res)
        order = sorted(got, key=lambda k: -got[k])
        pool = [pool[int(k)] for k in order[:keep]]
        log(f"  halving: best {got[order[0]]:.3f} lines per pound, first {got['0']:.3f}")
    best = pool[0]
    for r in range(rounds):
        cand = [best] + pool[1:4] + [nudge(best, rng, rng.choice((1, 2))) for _ in range(12)]
        res = compare({str(i): scn.but(policy=p) for i, p in enumerate(cand)},
                      (101, 102, 103, 104))
        got = score(res)
        order = sorted(got, key=lambda k: -got[k])
        pool = [cand[int(k)] for k in order[:4]]
        log(f"  refine {r}: {got['0']:.3f} -> {got[order[0]]:.3f} lines per pound")
        if order[0] == "0" and r >= 2:
            break
        best = pool[0]
    return best


def diff(a: Policy, b: Policy) -> dict:
    x, y = asdict(a), asdict(b)
    return {k: v for k, v in y.items() if x[k] != v}


if __name__ == "__main__":
    k = int(sys.argv[1]) if len(sys.argv) > 1 else Policy().lines_per_trip
    start = Policy().but(lines_per_trip=k)
    scn = Scenario(warmup_h=0.5, hours=2.0)
    best = search(scn, start)
    res = compare({"start": scn.but(policy=start), "tuned": scn.but(policy=best)},
                  range(1, 9))
    print(show(res))
    print("held-out lines per pound:", {k: round(reward(r), 3) for k, r in res.items()})
    print(json.dumps(diff(Policy(), best)))
