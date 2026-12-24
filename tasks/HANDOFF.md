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
- **Safety: pickers never cross or step on the track.** On the real map this gives two
  walking zones: the bank enclosed by the loop, and everything outside it, joined
  round the south end (owner's rule 2026-07-15; still to be confirmed as safe).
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
- Policy frozen 24 Dec after the flow work. Do not re-tune on fewer than 4 paired days.

## Findings (real floor; `results/brain/REPORT.md`, data in `results/brain/*.json`)
1. Recommended: 4+7 pickers, 12 robots, 34 carts, 6 lines a walk: 14.2p all in, 11.2 h.
2. One shift: 6+11 pickers, 20 robots, 44 carts: 15.2p, about 7.5 h.
3. Ideal 3-box trolley 14.4-14.6p; robots pay below ~144 trolley lines per person-hour.
   6-box trolley 10.9p. At 66 lines a cart: robots 11.0p, 3-box trolley 10.0p.
4. Crew must match the two walking zones (36/64 of shelves). ~1.1 robots per picker.
5. The empty-slot rule costs at most 0.2p. Committing ahead always costs.
6. Queueing finished carts beside pack-off fixes long dwell, but is cost-neutral.
7. Rejected after testing: strong neglect bonus, fifth pack-off, parking everything,
   more carts and higher WIP, moving hot stock to the track with this crew split.

## Assumptions to replace with real data
Product locations, orders (synthetic, ~20 lines a cart), aisle lengths, walking 1.3 m/s,
handling 10 s a line, 3 boxes a cart, pauses, robot speed 1 m/s, 5-year robot life,
south walking route, stations for four far aisles.

## Open items
- [ ] Owner: photos and video (mentioned twice, never arrived in the session).
- [ ] The repository is PUBLIC: live floor data stays in `data/private/` (gitignored).
- [ ] Owner: `shelfandpickdata` folder and floor-map HTML (mentioned, never arrived).
- [ ] Owner: one full day of orders with times; aisle lengths and shelf numbering.
- [ ] Owner: today's real picks per person-hour, trolley size, boxes per cart.
- [ ] Owner: RCS / middleware interface document. `HikRcs` is an unverified template.
- [ ] Live service: short picks, carts moved by hand, robot withdrawn mid-mission, auth.
