# warehouse_brain

One decision engine for carts, robots and pickers. The simulator and the live
service run the same `controller.py`, so what you test is what you deploy.
Python 3.10+, standard library only. Findings: `results/brain/REPORT.md`.

## Run it

```bash
python -m warehouse_brain simulate            # lines/hour and pence per pick
python -m warehouse_brain day                 # 20,000 lines, cold start to last box
python -m warehouse_brain size                # rank fleets around the current one
python -m warehouse_brain flow                # what holds bays and robots up, and for how long
python -m warehouse_brain.replay replay.html  # watch it
python -m warehouse_brain.tune                # search for better decision weights
python -m experiments.brain_study fleet rcs   # rebuild sections of the study
```

**Which floor?** If `data/private/floor.json` exists (or `BRAIN_LAYOUT` names a
file) everything runs on it. That folder is never committed, because the repository
is public. Without it the old approximate map is used, and results differ. To
rebuild it from a live floor export and its track graph:

```bash
python -m warehouse_brain.floor_export export.json graph.json data/private/floor.json
```

**What it optimises.** `runner.reward`: useful lines per pound, for the lines an hour the day
needs. Pickers, box handling, robots and carts all cost, extra speed nobody needs earns nothing,
and falling short is cut hard. For one fixed crew this is the same as the most lines an hour,
which is what the live rules chase. `python -m experiments.growth_study` rebuilds the results.

**Two cost figures.** `pence` counts pickers and robots only and suits comparing
rules. `all_in_pence` (from `day`) is the one to quote: whole half shifts, paid
breaks, overtime, and the people who load and empty carts. It leaves out
supervision, sealing and labelling, software and floor space.

## Use your real warehouse

`python -m warehouse_brain template --out mysite` writes three example files in
the exact format needed. Replace their contents, then:

```bash
python -m warehouse_brain check --layout mysite/layout.json --orders mysite/orders.csv --products mysite/products.csv
python -m warehouse_brain size  --layout mysite/layout.json --orders mysite/orders.csv --products mysite/products.csv
```

| File | Contents |
|---|---|
| `layout.json` | `tile_m` (metres per tile), `track` tiles and one-way `edges`, `slots` (kind `pick`/`pack`/`depot`/`park`, cell, track tile it opens onto), `racks`, `barriers`, `crossings`, `locations` (id and where a picker stands) |
| `products.csv` | `sku,location_id` |
| `orders.csv` | `order_id,sku,qty` |

Then set the true walking speed, handling time and interruptions in
`world.Physics` from a stopwatch study. Those move the answer most.

## Live service

```bash
python -m warehouse_brain.service --layout mysite/layout.json --journal floor.jsonl
```

It starts in **shadow mode**: it decides and records, and sends nothing to any
robot. Events go to `POST /event`, each with a unique `id` (resending is safe):

| Event `type` | Sent by | Fields |
|---|---|---|
| `add_cart`, `add_agv` | start of day | `cart` or `agv`, `slot` |
| `picker_on`, `picker_off` | phone login | `picker`, `slot` (where they start) |
| `order` | WMS | `order`, `lines: [{sku, location, qty, litres, kg}]` (line totals; the last two are optional and stop a walk carrying too much) |
| `cart_loaded`, `cart_packed` | depot, pack-off scan | `cart` |
| `agv_left` | RCS | `agv` has physically left its slot |
| `agv_arrived` | RCS | `agv`, `slot`; for a carry, after the cart is lowered |
| `dropped` | ring scanner | `picker`, `cart`: all lines for that cart are in their boxes |
| `short` | phone | `picker`, `order`, `sku`, `picked`: fewer found than ordered. The walk carries on |
| `cart_moved` | floor lead | `cart`, `slot`: a cart no robot was working on was pushed there by hand |
| `agv_removed` | floor lead | `agv`, and `cart_slot` if it was carrying: the robot is off the floor. `add_agv` brings it back |

An `agv_arrived` also covers a lost `agv_left`. Send its `mission` too if the RCS gives it, so
a stale message is refused. Each reply lists the new commands. Phones read `GET /picker/<id>`;
a wallboard can read `GET /state`, with pickers live, on a walk and free, any short lines, and `last_hour`: lines an hour, lines per
picker-hour and **lines per pound**, the number to run the floor by.
`GET /alerts` lists whatever has stopped flowing: a robot late by its clock (the RCS shows
faults on its screen and does not send them), a silent picker, a finished cart still in its
bay, a cart nobody has touched, or an RCS refusing jobs. Impossible or malformed events are
refused with 409 and change nothing.

**Access.** Without `--tokens` the service only opens on this computer. The file maps tokens
to roles: `{"long-random-token": "picker:NAME"}`, or `wms`, `rcs`, `depot`, `lead`. Traffic is
plain HTTP, so put a TLS proxy in front or keep it on a closed network.

**Restart.** Events are written to disk before they are acted on. Restarting
with the same `--journal` replays them and resumes. Start a new journal each day. A journal
written by other code, policy or layout is refused: replaying it could forget jobs robots are
already doing. Upgrade between shifts, with the robots stopped.

**Robot control system.** Commands are only ever `move` (drive empty, wait under
a cart) and `carry` (lift, drive, lower). Neither is ever cancelled, and a cart is
never sent to a slot that is not already empty. Implement `rcs.RcsAdapter` for your
middleware. `HikRcs` is an **unverified template**: its field names come from
community examples, not from Hikrobot's specification. If a command was decided
but not confirmed sent before a crash it is sent again with the same mission id,
so the receiver must ignore repeated ids.

## Before it runs a real floor

- No TLS of its own (see Access), and the real RCS interface is untested.
- After `picker_off`, undropped lines go back to the queue. Whatever is still in that
  person's hands must go back on the shelf.
- A cart may be loaded with more than six boxes when one order needs it.
- The journal is never trimmed: start a new one each day.

## Files

`policy.py` holds every decision weight. `controller.py` decides. `world.py` is the
simulated floor. `runner.py` runs paired-seed experiments. `manual.py` is the
trolley benchmark. `rollout.py` is the Monte Carlo alternative.
