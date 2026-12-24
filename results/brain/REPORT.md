# Cost per pick with cart robots: findings

**20,000 lines a day costs 14.2p a pick all in**, with 11 pickers (4 one side of the
track, 7 the other), 12 working robots and 34 carts, in 11.2 hours including breaks.
In about one 7.5-hour shift it takes 17 pickers and 20 robots, at 15.2p. An ideal
three-box trolley round costs 14.4-14.6p, so robots pay only if trolley pickers manage
**fewer than about 144 lines per person-hour** today. A six-box trolley (10.9p) beats both.

Figures come from the private real-floor layout (not in this public repository).
Rebuild: `python -m experiments.brain_study <section>`; data in this folder.

## Cost

| All-in pence per pick | Pickers | Loading and pack-off | Robots and carts | Total |
|---|---|---|---|---|
| Recommended, 4+7 pickers, 12 robots | 11.3 | 2.1 | 0.9 | **14.2** |
| One shift, 6+11 pickers, 20 robots | 11.7 | 2.1 | 1.4 | **15.2** |
| Simple rules, one line a walk | 30.0 | 2.1 | 0.9 | **32.9** |

Included: whole half shifts or overtime, paid breaks, loading and emptying carts.
Left out: supervision, sealing and labelling, software, floor space (an independent
check put these at roughly 2-6p). 1p is about £51,000 a year.

## What sets the cost (pickers and robots only, steady running)

| Change | Pence |
|---|---|
| 1 line a walk instead of 6 | +5.9 |
| 2 boxes a cart instead of 3 | +3.3 ± 0.6 |
| Handling 16 s a line instead of 10 (6 s: -1.5) | +2.9 ± 0.1 |
| Each walk serves one cart only | +2.9 ± 0.2 |
| Carts stop at every nearest station | +1.5 ± 0.2 |
| Walking 1.0 m/s instead of 1.3 (1.5: -0.6) | +1.2 ± 0.1 |
| Far aisles included | +1.1 ± 0.1 |
| 66 lines a cart instead of 20 | -1.8 ± 0.2 |
| 8 lines a walk instead of 6 (steady; about nothing over a full day) | -0.5 ± 0.2 |
| Robots at 1.5 m/s instead of 1.0 | -0.1 ± 0.2 |

All-in, 9 robots for 11 pickers costs +2.4p, 14 instead of 12 nothing, and a twelfth
picker on either side about +1p.

## Constraints and timing

- **Only send to an empty slot:** costs at most 0.2p (about £10,000 a year). Keep it.
- **No cancelling:** decide each cart's next stop only when it is ready to leave.
- **Plan ahead:** no. Committing 2, 3 or 5 walks ahead costs 0.2, 0.3 and 0.9p on a
  normal day. A forecast of walks is 86% right after 1 minute, 8% after 5.
- **Hardware:** 0.1 ms a decision, 9 ms at worst, one CPU core.
- **Rules or probabilities:** simulating 15 futures before every walk gave 1,842 lines an hour
  against 1,877 for the rules (-35 ± 23, noise) at 1.3 s a decision. Keep the rules.

## Flow

At the recommended crew a finished cart leaves its bay in 0.6 min (95%: 2.1, worst 5.2).
A cart goes unattended 0.7 min (95%: 5.0, worst 9.0). Locks found and fixed: finished
carts stranded at the end of the day; stored empties filling a station; head-on meetings
in bays with one doorway. 48 of 48 fleet and rule combinations then ran four hours
without a lock, though 6 robots for 8 pickers slowed badly at times.

## Limits

Comparisons share orders and luck, over 2-6 repeats; under about 0.3p is noise. Orders,
product positions, aisle lengths, walking and handling times are assumed. With simple
rules the model gives 66 lines per picker-hour; January's trials gave 66-80. The plan is
the best found, not a proven minimum: with 6 lines a walk nothing can go below 7.2p for
pickers and robots, against 11.5p here.
