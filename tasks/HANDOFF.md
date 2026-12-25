# HANDOFF: read this first (warehouse_brain)

Single source of truth for whoever orchestrates this work. Update it when a
decision, finding or open item changes. Older notes in `todo.md` / `lessons.md`
describe the previous `agv_simulation` package.

## Goal (from the owner)
Lowest **pence per pick** at 20,000 lines a day with AGV carts, human pickers with
phones and ring scanners, and a robot control system (RCS) in front of HIK robots.
Need: a repeatable simulation, the variables that matter, a live decision program,
a concise report. Prefer deterministic code; compare with a probabilistic approach.
Current volume ~13,000 a day. AGVs run ~04:00-11:00 today, then people take over.

## Fixed constraints
- A robot move is irrevocable, and goes only to a slot that is already empty.
- **Crossing the track is ALLOWED** (owner, 25 Dec; replaces the earlier never-cross rule).
  One walking zone. Marked points every 8-12 m cost the same: recommend those for safety.
  Variants: `SITE + ":gates8"`, `SITE + ":no_crossing"`.
- **Owner's numbers, 25 Dec:** 1.5 x £27,000 per person, 6 boxes a cart, 4 lines a box,
  **120** lines an hour by hand as the comparison (was 130; includes box work).
- RCS (owner, 24 Dec): a job cannot be changed or cancelled once running. The link is
  partly improvised: robot error codes are **read off the screen, not returned by the
  API**. Treat faults as late or missed: detect trouble from missing progress as well.
- Empty robots drive under parked carts both ways; laden robots only one way round.
- Stock is scattered; do not assume the warehouse can be re-slotted.
- Plans must survive chats, water breaks and varying walking speeds.

## Key decisions
- New package `warehouse_brain/`; legacy package kept as the fallback map, untouched.
- One `controller.py` drives both simulator and live service.
- Volume is **per day** (owner's own two-pager: ~1,500 an hour now, 2,000 target).
- Quote `all_in_pence` from full cold-start days. `pence` is for comparing rules only.
- Real floor lives in `data/private/floor.json`, rebuilt by `warehouse_brain.floor_export`.
- Policy re-checked 25 Dec with crossing: `far_value` 1.0, the rest unchanged. Do not re-tune on fewer than 4 paired days.

## NOW (25 Dec, night): lines per pound, growth, not justification
Owner: robots are decided; optimise throughput per pound, SME cost-conscious. **One shift from
10:00 until every order is picked** (next-day delivery). Every line is handled twice with a
trolley or basket (`TWICE`). Box sizes vary (`RealDays.box_file`). Top of `results/brain/REPORT.md`
and the report page are current. Code: `runner.reward`, `experiments/growth_study.py`.
The 3D aisle with a stopwatch is done: `aisle.html` in the report artifact (one walk, 73.2 s, three lines).
- [ ] Owner: people picking on 17 and 22 Dec; order cut-off and carrier collection times; which
  boxes belong to one customer; time 100 picks and 30 boxes; do carts roll freely by hand?

## EARLIER (25 Dec, late): real cart loads, 120 an hour, independently reviewed
Top of `results/brain/REPORT.md` is current; so is the report page. Real days are private, in
`data/private/days/`. `_real()` = the plan, `_today()` = as exports suggest, `_boxes()` = the
simulated 16 December file, a cross-check only. Never mix files between arms, and keep robots
and by hand on the same terms (`_day`).
Plan 21.6p, today 25.1p (modelled), by hand 19.8p, 20.5-21.6p across size draws.
Owner confirmed: a trolley carries about 6 boxes at 120 an hour, as modelled.
The live service now has tokens, manual fixes (`cart_moved`, `agv_removed`, `short`), a
rules fingerprint on its journal, and per-robot RCS retries.
- [ ] Owner: how many people picked on 17 and 22 Dec; litres and kg per stock code; one full day; time 30 boxes and 100 picks.

## LATEST (25 Dec, later): audit and focus list
Owner confirmed the orders are typical. Shelving gaps and a stranded last cart fixed;
`audit.py` checks every movement. `floor.json` and `floor_far.json` (private) were rebuilt.
Ranking and path to 18.3p: top of `results/brain/REPORT.md`. Real-order runs use `_real()` in
`experiments/brain_study.py`. The video still quotes old prices.
- [ ] Owner: time 30 boxes on and off, and 100 picks; confirm which aisle ends are closed.

## EARLIER (25 Dec): real-shaped orders change the answer
Seven real orders arrived (`data/private/sample_orders.json`, private). `SampledDemand` copies
their shape; `Policy.carry_litres/carry_kg/lines_per_box` limit a walk and keep orders whole.
Robots 22-24p against 18.3p by hand; hand basket 33p. Trolley model gives 128 lines an hour
against the owner's 130. Section: `brain_study real_orders`. Findings below predate this.
- [ ] Owner: a full day of orders in the same format; what pickers carry; who picks BULK.

## Findings (real floor, 25 Dec inputs; `results/brain/REPORT.md`)
1. Recommended: 10 pickers live, 8 robots (buy 10), 30 carts: 19.3p all in, 11.6 h.
2. One shift: 16 pickers, 20 robots, 48 carts: 20.3p, 7.4 h.
3. By hand at 130 lines an hour, box work included: 18.3p. Robots get under it with 21 s a
   box plus 10 lines a walk (17.6p). Trolleys grouped by route: ~17.0p (`gap.json`).
4. Box handling (4.6p) is the swing item; picking with robots is 14.7p.
5. Keep the empty-slot rule: sending early jams the floor in 6 of 24 runs and gains nothing.
6. Fewer than about 0.8 robots per picker is a cliff (+5p). Committing ahead costs.
7. Figures quoted before 25 Dec (14.2p) used other wages, box sizes and crossing rules.

## Assumptions to replace with real data
Product locations, orders (synthetic, ~24 lines a cart), aisle lengths, walking 1.3 m/s,
handling 10 s a line, 27 s a box on and off, pauses, robot speed 1 m/s, 5-year robot life,
south walking route, stations for four far aisles.

## Open items
- [ ] Owner: photos and video (mentioned twice, never arrived in the session).
- [ ] The repository is PUBLIC: live floor data stays in `data/private/` (gitignored).
- [ ] Owner: `shelfandpickdata` folder and floor-map HTML (mentioned, never arrived).
- [ ] Owner: one full day of orders with times; aisle lengths and shelf numbering.
- [ ] Owner: today's real picks per person-hour, trolley size, boxes per cart.
- [ ] Owner: RCS / middleware interface document. `HikRcs` is an unverified template.
- [x] Owner, 25 Dec: 130 lines an hour INCLUDES box work, so 18.3p is the bar to beat.
- [ ] Owner: time 30 boxes on and off (27 s assumed; 21 s is break-even).
- [ ] The narrated video (24 Dec) shows the OLD numbers.
- [ ] Live service: short picks, carts moved by hand, robot withdrawn mid-mission, auth.
