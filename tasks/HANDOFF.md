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
- New package `warehouse_brain/`; legacy package kept as the map source, untouched.
- One `controller.py` drives both simulator and live service.
- "20,000 per hour" in the brief read as **per day** (stated both ways). Unconfirmed.
- Real quoted figure is the full cold-start day, not steady running.
- Compare against people with trolleys, not only against the old simulation.

## Findings (data in `results/brain/*.json`, rebuilt by `experiments/brain_study.py`)
1. Lines per walk dominates. One line a walk is far worse than trolleys; ~4 is parity.
2. Recommended: 6 lines a walk, 12 pickers (3/3/6), 18 robots, 38 carts, 8 pack-off
   positions, pick from bays facing each station: 10.2 h, 12.4p. 14 + 21: 8.8 h, 12.7p.
3. Trolley, 3 boxes: 13.6-14.3p. **Trolley, 6 boxes: 10.4-11.1p, beats the robots.**
4. Too few robots per picker is a cliff; keep ~1.5. One picker in the wrong zone: +1.5-4p.
5. Pack-off slots were the hidden ceiling (~2,200 lines/h): slot is held for the journey.
6. Relaxing the empty-slot rule is worth nothing measurable. Do not change the RCS.
7. Committing walks ahead always costs; forecasts are stale after ~2 min.
8. Decision weights sit on a plateau (two searches); structure matters, tuning does not.
9. All pick slots full of waiting carts = permanent lock. Engine parks stuck carts.

## Assumptions to replace with real data
Map distances, product locations, orders (synthetic, 6.7 lines), walking 1.3 m/s,
handling 10 s a line, 3 boxes a cart, pauses, robot speed 1 m/s, 5-year robot life.

## Open items
- [ ] Owner: photos and video (mentioned twice, never arrived in the session).
- [ ] The repository is PUBLIC: live floor data stays in `data/private/` (gitignored).
- [ ] Owner: exact map, order list, product locations, floor photos or video.
- [ ] Owner: today's real picks per person-hour, trolley size, boxes per cart.
- [ ] Owner: RCS / middleware interface document. `HikRcs` is an unverified template.
- [ ] Live service: short picks, carts moved by hand, robot withdrawn mid-mission, auth.
