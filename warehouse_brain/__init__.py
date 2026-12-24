"""warehouse_brain: one decision engine, used by the simulator AND the live floor.

layout.py      the map: AGV track, cart slots, racking, walking distances
demand.py      orders and product locations (synthetic, or your CSVs)
economics.py   pence per pick
policy.py      every tunable decision parameter
controller.py  the decision engine (deterministic, event driven)
world.py       the simulated warehouse: people, AGVs, traffic, disruption
runner.py      paired-seed experiments across CPU cores
service.py     HTTP service that runs the same controller live
rcs.py         robot control system adapters (mock + HIK template)
replay.py      records a run and writes a self-contained HTML replay
"""
