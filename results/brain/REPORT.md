# Findings

## Latest: lines per pound, to grow (25 December, night)

Robots are decided. The score is now **useful lines per pound** (`runner.reward`): pickers, box
handling, robots and carts all cost, only lines the day needs count, and the day must finish.
`python -m experiments.growth_study` rebuilds everything into `results/growth/` (about 6 minutes).

Terms: £23.79 a person-hour, 27 s a box (20 on, 7 off), 13.0 s a line (7.8 pick, 5.2 drop),
fitted to 120 an hour by hand. Two real mornings, steady running, two shifts a day.

| 10 pickers, 11 robots, one step at a time | Lines/£ | Lines/h | Per person-hour |
|---|---|---|---|
| Today, as the exports suggest | 4.2 | 1,248 | 103 |
| + several carts a walk, in-aisle trolleys | 4.9 | 1,529 | 122 |
| + carts topped up to six boxes | 5.0 | 1,562 | 124 |
| + 15 s a box | 5.4 | 1,543 | 134 |
| + 10 s a line | 6.3 | 1,832 | 156 |
| + fast sellers by the stops | 6.6 | 1,944 | 164 |

* **Extra pickers:** about 5.2 extra lines per extra pound up to 20 pickers, 2.5 from 20 to 24, none
  beyond. The ceiling is about 3,480 lines an hour, or 4,760 with 15 s a box and 10 s a line.
* **Fill carts before buying robots:** topped up, 7 robots do the work of 11 (10 pickers) and 14 of
  20 (18 pickers). As loaded today, 7 robots give 965 lines an hour instead of 1,559.
* **Baskets** (15 items, 40 l, 15 kg) give 4.05 lines per pound, in-aisle trolleys (30 items, 120 l,
  50 kg) 5.02. A second walk is needed for 1 line in 14, and 1 in 270.
* **By hand** at 120 an hour is 5.04 lines per pound, level with the plan; 6.8 with the same faster
  handling and slotting, against 6.6.
* **Sizes** of unknown products now follow how many are ordered. Six other draws: 4.92 to 4.99.
* A policy search with this score found nothing beyond noise on held-out seeds.
* Whole days run 1% (10 pickers) to 5% (18) below steady rates. `audit.py`: 2.1 million checks, clean.

**Everything below is older** and scored on pence per pick, with 12.6 s a line and random sizes.

## Earlier: real cart loads, 120 lines an hour by hand (25 December, late)

By hand is **19.8p** (120 lines an hour, box work included). Robots cost **21.6p** with walks
that serve several carts, about **25.1p** run as the exports suggest, and 20.5-21.6p
across other draws of the unknown product sizes. The owner confirms about 6 boxes a trolley. Buy no more robots yet.
`python -m experiments.brain_study path crews drivers doubts one_shift real_flow check_today`

**Terms, both sides:** pence per hour worked, no paid breaks or part shifts, 27 s a box. Demand
is the carts of two real mornings (3,805 lines, 246 jobs), repeated to 20,000 lines. Seconds a
line (12.6) are fitted so that a six-box trolley gives 120 an hour.

| 10 pickers, 12 robots, one change at a time | Robots | By hand |
|---|---|---|
| As it seems to run: about 3 lines a walk | 25.1p | 19.8p |
| + walks serving several carts, 120 litres | 21.6p | 19.8p |
| + 15 s a box | 19.7p | 17.9p |
| + fast sellers by the stops | 18.7p | 16.8p |
| + 10 s a line | 16.9p | 15.0p |

| Biggest inputs (good to bad) | Swing, robots | By hand |
|---|---|---|
| Litres back per walk, 200 to 40 | 6.7p | - |
| Robots for 10 pickers, 12 to 7 | 6.1p | - |
| Seconds a line, 10 to 16 | 4.3p | 4.2p |
| Cost of a person, +/-10% | 4.1p | 4.0p |
| Seconds a box, 15 to 40 | 3.7p | 4.0p |
| Several carts a walk, or one | 3.6p | - |

| What could move the plan's 21.6p | Robots |
|---|---|
| Trolley carries one job, or 12 boxes, at 120 an hour (owner: about 6, as modelled) | 19.7p, 23.3p |
| Six other draws of the unknown product sizes | 20.5-21.3p |
| The simulated 16 December file (by hand 18.8p on it) | 19.0p |

* One shift needs 2,790 lines an hour worked. 20 pickers and 22 robots reach 2,508; with carts
  topped up to six boxes, 2,816 at 22.5p. At 10 pickers topping up saves only 0.1p.
* `audit.py`: 2.6 million checks over four days, no errors.
* An independent review found that an earlier draft used the simulated file for its headline,
  charged breaks and box time unevenly, and credited cart filling with a change of file. It
  also found the live-service faults now covered by `tests/test_brain.py`.

**Everything below is older: 130 lines an hour, generated orders, uneven terms.**

## Earlier: what to focus on, after a physics audit

The owner says the seven orders are typical. Robots 21.9-24.0p, by hand 18.3p.
`python -m experiments.brain_study drivers path ceiling real_flow`

| Input (good to bad) | Swing, robots | Swing, by hand |
|---|---|---|
| Litres back per walk, 200 to 40 | 12.1p | does not apply |
| Seconds a box, 15 to 40 | 6.0p | 2.4p |
| Lines a box, 6 to 3 | 5.1p | 4.8p |
| Robots for 10 pickers, 13 to 7 | 4.4p | - |
| Cost of a person, +/-10% | 4.4p | 3.7p |
| Seconds a line, 7 to 13 | 3.8p | 4.1p |
| Order volume, half to 1.5 times | 3.2p | not modelled |
| Lines a day; walking speed; chats | 1.6; 1.6; 1.4p | -; 1.8; 1.4p |
| Robot speed; slotting; crossing; robot price | 1.1; 0.9; 0.5; 0.4p | -; 0.5; -; - |

* Quicker boxes, slotting and quicker picks take robots to 17.2p, but people to 14.6p.
* The box depot caps output near 2,100-2,300 lines an hour at 27 s a box; 2,780 at 15 s.
  One shift needs 2,790.
* `warehouse_brain/audit.py` follows every picker, cart and robot: 2.7 million checks over
  four days, no errors. Faults found and fixed: gaps in some shelving that 6% of walking legs
  used (about 0.1p), and a last cart stranded when 52 carts filled the depot.
* Still simplified: pickers pass in an aisle for free, heavy items take no longer, depot
  staff are not paid for waiting.

## Real-shaped orders, first run (before the audit fixes)

**On orders shaped like seven real ones, robots cost 22-24p a pick against 18.3p by hand
(130 lines an hour, box work included). They do not pay on this evidence.**

| Three full days each, far aisles in | All in | Lines per picker-hour |
|---|---|---|
| By hand (given) | 18.3p | 130 (model: 128) |
| Push trolley (120 l, 50 kg), 7 pickers, 7 robots | 22.0p | 159 |
| Push trolley, 10 pickers, 8 robots | 24.1p | 141 |
| ... and 15 s a box instead of 27 | 21.1p | 155 |
| Push trolley, 16 pickers, 16 robots | 27.0p | 136 |
| Hand basket (40 l, 15 kg), 10 pickers, 8 robots | 33.0p | 93 |
| Small light items only, hand basket | 23.1p | 158 (trolley model: 151) |

The sample has 3.9 units a line (up to 60), 11.5 litres and 4.6 kg a line, 12 lines an order,
18% of lines from the four far aisles, and 18% bulk lines, which are left out. Whole orders stay
on one cart. The sample is small and may not be typical. Grouping trolley orders by route gains
about 1% on it, not the 8% below. **Everything below used lighter generated orders with no
carrying limit: trust its comparisons more than its pence.**

**20,000 lines a day costs 19.3p a pick all in**, with 10 pickers live, 8 working robots
and 30 six-box carts, in 11.6 hours including breaks. **A person with a trolley at 130
lines an hour costs 18.3p.** Picking itself is cheaper with robots (14.7p, about 180 lines
per picker-hour); loading and emptying boxes adds 4.6p. The 130 includes box work (owner, 25 Dec), so as planned
robots lose by 1.0p.

## What beats 18.3p (four full days each, marked crossings)

| Seconds a box, on and off | 6 lines a walk | 10 lines a walk |
|---|---|---|
| 27 (assumed today) | 19.4p | 18.7p |
| 21 | 18.3p | 17.6p |
| 15 | 17.1p | 16.6p |

Without robots, grouping six-box trolley orders by route rather than by age is 7-9% faster in
the model: about 140 lines an hour, 17.0p. Superseded: about 1% on real-shaped orders.

Inputs from the owner: 1.5 x £27,000 per person (£23.79 per hour worked), 6 boxes a cart,
4 lines a box, crossing the track allowed, 130 lines an hour by hand.
Figures come from the private real-floor layout (not in this public repository).
Rebuild: `python -m experiments.brain_study <section>`; data in this folder.

## Cost and pickers live

| Pickers live | Robots | Finish | All in | Pickers | Boxes | Robots and carts |
|---|---|---|---|---|---|---|
| 7 | 7 | 16.7 h | 19.8p | 14.6 | 4.6 | 0.5 |
| **10** | **8** | **11.6 h** | **19.3p** | 14.0 | 4.6 | 0.6 |
| 16 | 20 | 7.4 h | 20.3p | 14.3 | 4.6 | 1.4 |

Left out: supervision, sealing and labelling, software, floor space. 1p is about £51,000 a year.
Box handling (27 s a box, on and off) is a guess: at 21 s robots match 18.3p.

## Crossing the track (three full days each, all in)

Cross anywhere 19.4p; marked points every 8 m 19.3p, every 12 m 19.5p; never cross 20.2p
(11 pickers, 12 robots) or 22.5p (10 and 8). About 350 crossings an hour, so use marked
points. A crossing costs the picker 2 s; a moving robot within 3 m stops for 4 s.

## What sets the cost (pickers and robots only, steady running)

| Change | Pence |
|---|---|
| 1 line a walk instead of 6 (10 lines: -0.4) | +8.1 |
| Robots at 0.7 m/s instead of 1.0 (1.5: -0.3) | +5.4 +- 1.1 |
| Handling 16 s a line instead of 10 (6 s: -0.6) | +4.6 +- 0.3 |
| Carts stop at every nearest station | +3.2 +- 0.2 |
| Each walk serves one cart only | +2.9 +- 0.1 |
| Walking 1.0 m/s instead of 1.3 (1.5: -0.2) | +1.6 +- 0.1 |
| Everyone 10% slower (21.5p all in) | +1.2 +- 0.1 |
| Far aisles included | +0.7 |
| 66 lines a cart instead of 24 (15.5p all in) | -1.5 +- 0.1 |

All in, 6 robots for 10 pickers costs +5.3p: eight is near the edge, so buy 10.
Three boxes a cart with 12 robots: 23.0p.

## Constraints and timing

- **Only send to an empty slot: keep it.** Sending early gained nothing and slowed or jammed
  the floor in 6 of 24 runs. The strict rule never jammed: 12 of 12, plus 48 stress cases.
- **Plan ahead:** no. Committing 2, 3 or 5 walks ahead costs 0.2, 0.4 and 0.7p on a normal
  day. A forecast of walks is 87% right after 1 minute, 6% after 5.
- **Hardware:** under 0.1 ms a decision, 14 ms at worst, one CPU core.
- **Rules or probabilities:** last compared under the earlier no-crossing inputs, where
  simulating 15 futures per walk gained nothing at 1.3 s a decision.

## Distance

Walks are shortest paths on a 0.5 m grid round the racking; tests check that no leg beats
the straight grid distance and that drawn paths match the metres charged. 10.2 m a line, about
13 km per picker per 7.5 h. Robot distances reproduce the live export (a lap is about 105 m).
Check: the same speeds give a trolley 123 lines an hour with 3 boxes, 143 with 6, against 130.

## Limits

Comparisons share orders and luck, over 2-6 repeats; under about 0.3p is noise. Orders and
product positions are generated: `data/order_book.json` is synthetic too. Units per line (1.3)
come from the one live cart. Aisle lengths, handling and box times are assumed.
