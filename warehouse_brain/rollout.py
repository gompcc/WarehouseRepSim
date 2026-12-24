"""Probabilistic alternative: choose each walk by simulating what happens next.

At every picker decision the floor is cloned once per option and per random
future. Each clone takes that option, then runs ``horizon`` seconds with
fresh walking noise, pauses and robot stalls. The option whose futures
deliver most lines on average wins. This is the strongest version of a
"play it out and see" controller that still fits a live decision window.
"""
from __future__ import annotations

import copy
import random
import time

from .world import World


class RolloutWorld(World):
    options, futures, horizon = 3, 5, 480.0
    start_at = 0.0                  # run the plain policy until this time

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.think: list[float] = []
        self.changed = 0

    def _decide(self):
        k = None
        if self.now >= self.start_at:
            k = next((k for k in self.ctl.pickers.values()
                      if not k.busy and self.ctl._open_work(k.zone, self.now)), None)
        if k is not None:
            t0 = time.perf_counter()
            totals = [0.0] * self.options
            for f in range(self.futures):
                for o in range(self.options):
                    w = copy.deepcopy(self)
                    w.start_at = float("inf")
                    w.rng = random.Random(f * 7919 + int(self.now))   # same luck
                    w.ctl.force = (k.id, o)
                    w._decide()
                    before = w.stats["lines"]
                    w.run(self.now + self.horizon)
                    totals[o] += w.stats["lines"] - before
            best = max(range(self.options), key=lambda o: (totals[o], -o))
            self.changed += best != 0
            self.ctl.force = (k.id, best)
            self.think.append(time.perf_counter() - t0)
        super()._decide()
        self.ctl.force = None
