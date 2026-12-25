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

Each reply lists the new commands. Phones read `GET /picker/<id>`; a wallboard
can read `GET /state`, which includes how many pickers are live, on a walk and free. `GET /alerts` lists whatever has stopped flowing: a robot
late by its clock (the RCS shows faults on its screen and does not send them), a
finished cart still in its bay, a cart nobody has touched, or an RCS refusing jobs.
Impossible events are refused with 409 and change nothing.

**Restart.** Events are written to disk before they are acted on. Restarting
with the same `--journal` replays them and resumes. Start a new journal each day.

**Robot control system.** Commands are only ever `move` (drive empty, wait under
a cart) and `carry` (lift, drive, lower). Neither is ever cancelled, and a cart is
never sent to a slot that is not already empty. Implement `rcs.RcsAdapter` for your
middleware. `HikRcs` is an **unverified template**: its field names come from
community examples, not from Hikrobot's specification. If a command was decided
but not confirmed sent before a crash it is sent again with the same mission id,
so the receiver must ignore repeated ids.

## Before it runs a real floor

- No authentication or TLS. Keep it on a private network behind your own gateway.
- Not handled yet: short picks, a cart moved by hand, a robot removed from
  service mid-mission. Today these need a stop and a clean journal.
- `picker_off` hands unpicked work back, but assumes nothing is in the picker's hands.

## Files

`policy.py` holds every decision weight. `controller.py` decides. `world.py` is the
simulated floor. `runner.py` runs paired-seed experiments. `manual.py` is the
trolley benchmark. `rollout.py` is the Monte Carlo alternative.
