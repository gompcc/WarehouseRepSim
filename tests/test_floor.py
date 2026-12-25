"""Real-floor behaviour: flow account, all-in cost, end of day, lock-ups.

Tests marked ``site`` need the private layout file and are skipped without it.
"""
import copy
import json
import os
import random

import pytest

from warehouse_brain.demand import DemandModel, RealDays, SampledDemand
from warehouse_brain.economics import Costs
from warehouse_brain.flow import BAY, FlowWorld, show
from warehouse_brain.layout import Layout, from_legacy_map
from warehouse_brain.policy import Policy
from warehouse_brain.runner import ON_SITE, ONE_SHIFT, RECOMMENDED, SITE, layout_for
from warehouse_brain.world import Physics, World

site = pytest.mark.skipif(not ON_SITE, reason="private floor layout not present")


@pytest.fixture(scope="module")
def floor():
    return Layout.from_json(SITE)


@pytest.fixture(scope="module")
def under():
    """The old map plus lanes beneath parked carts between next-door bays."""
    data = copy.deepcopy(from_legacy_map().data)
    pick = [i for i, s in enumerate(data["slots"]) if s["kind"] == "pick"]
    near = lambda a, b: sum(abs(p - q) for p, q in zip(
        data["slots"][a]["cell"], data["slots"][b]["cell"]))
    data["under"] = [[a, b, 1.5] for a in pick for b in pick if a < b and near(a, b) <= 2]
    nxt = {a: b for a, b, *_ in reversed(data["edges"])}
    for i in pick:                                   # leave one tile further on
        data["slots"][i]["exit"] = nxt[data["slots"][i]["access"]]
    assert data["under"]
    return Layout(data)


def test_all_in_cost_by_hand():
    c = Costs()
    r = c.all_in(7.0, 10, 0, 0, 10_000, 500)
    gross = c.shift_h / (c.shift_h - c.paid_break_min / 60)
    assert 7.0 * gross < 7.5                                  # fits two blocks
    paid = min(7.5, 3.75 + (7.0 * gross - 3.75) * c.overtime)
    assert r["pick_labour"] == pytest.approx(100 * 10 * paid * c.labour_hour / 10_000)
    assert r["station_labour"] == pytest.approx(
        100 * 500 * c.station_s_per_box / 3600 * gross * c.labour_hour / 10_000)
    assert r["all_in_pence"] == pytest.approx(
        r["pick_labour"] + r["station_labour"] + r["equipment"])


def test_all_in_cost_never_falls_when_the_day_gets_longer():
    c = Costs()
    xs = [c.all_in(h / 10, 10, 12, 30, 20_000, 1000)["all_in_pence"] for h in range(10, 160)]
    assert all(b >= a - 1e-9 for a, b in zip(xs, xs[1:]))


def test_robots_under_parked_carts_finish_the_day(under):
    """Regression: an empty robot locking a row could face a cart waiting for it."""
    orders = DemandModel().orders(under, 1500, 3)
    for agvs in (8, 14):
        w = World(under, Policy(), orders, 10, agvs, 30, None, seed=5)
        w.run_until_empty(limit=6 * 3600)
        assert w.stats["lines"] == sum(len(o) for o in orders)


def test_no_lanes_through_a_bay_with_a_single_doorway(under):
    """Regression: robot inside, cart outside, same tile: neither can move."""
    data = copy.deepcopy(under.data)
    i = data["under"][0][0]
    data["slots"][i]["exit"] = data["slots"][i]["access"]
    assert not any(i in pair for pair in Layout(data).under)


def test_flow_account_adds_up(under):
    w = FlowWorld(under, Policy(), DemandModel().orders(under, 6000, 1), 10, 12, 30,
                  None, seed=1, after=900)
    w.run(2 * 3600)
    r = w.report()
    assert set(r["share"]) == set(BAY)
    assert sum(r["share"].values()) == pytest.approx(1.0)
    assert 0 < r["bays_in_use"] <= 1
    assert "Pick bays spoken for" in show(r)


def test_too_many_carts_is_refused_not_deadlocked(under):
    with pytest.raises(ValueError, match="too many carts"):
        World(under, Policy(), [], 10, 10, len(under.slots), None)


@site
def test_floor_is_one_zone_only_because_people_may_cross(floor):
    assert floor.validate() == []
    assert floor.n_zones == 1
    assert layout_for(SITE + ":no_crossing").n_zones == 2
    marked = layout_for(SITE + ":gates8")
    assert marked.n_zones == 1 and marked.validate() == []
    assert 0 < len(marked.crossings) < len(floor.crossings) / 3


@site
def test_walks_are_real_metres(floor):
    """No leg beats the straight grid distance, the pause to look is priced as
    time and not as metres, and the drawn path has the length that was charged."""
    rng = random.Random(3)
    n, crossed = len(floor.points), 0
    for _ in range(300):
        a, b = rng.randrange(n), rng.randrange(n)
        (x, y), (u, v) = floor.points[a], floor.points[b]
        m, k = floor.metres(a, b), len(floor.crossed(a, b))
        crossed += k > 0
        assert m >= (abs(x - u) + abs(y - v)) * floor.tile_m - 1e-6
        assert floor.dist[a][b] == pytest.approx(m + k * floor.crossing_penalty_m)
        if a != b:
            assert (len(floor.walk_cells(a, b)) - 1) * floor.tile_m == pytest.approx(m)
    assert crossed > 20


@site
def test_robots_stop_for_people_crossing(floor):
    def run(ph):
        w = World(floor, Policy(), DemandModel().orders(floor, 5000, 1), 10, 8, 30, None, ph, 1)
        w.run(3600)
        return w.stats
    calm = Physics().calm()
    a, b = run(calm.but(cross_radius_m=0.0)), run(calm.but(cross_hold_s=10.0))
    assert a["crossings"] > 50 and b["held"] > 5
    assert b["drive"] / b["carts"] > a["drive"] / a["carts"]


@site
@pytest.mark.parametrize("crew", [RECOMMENDED, ONE_SHIFT], ids=["recommended", "one shift"])
def test_day_drains_to_the_last_box(floor, crew):
    """Regression: finished carts were stranded once no robot would take them."""
    orders = DemandModel().orders(floor, 5000, 2)
    w = World(floor, crew.policy, orders, crew.pickers, crew.agvs, crew.carts,
              None, crew.physics, 2)
    w.run_until_empty(limit=6 * 3600)
    assert w.stats["lines"] == sum(len(o) for o in orders)


@site
def test_no_cart_hogs_a_bay(floor):
    """The flow promise: finished carts leave, and nobody forgets a cart."""
    r = RECOMMENDED
    w = FlowWorld(floor, r.policy, r.demand.orders(floor, 9000, 1), r.pickers, r.agvs,
                  r.carts, None, r.physics, 1, after=2700)
    w.run(2700 + 2 * 3600)
    rep = w.report()
    assert rep["finished_but_there_min"]["p95"] < 6
    assert rep["visit_min"]["worst"] < 45


def test_owner_numbers():
    """25 Dec: 1.5 x salary, 6 boxes, 4 lines a box, 120 lines an hour by hand."""
    c = Costs()
    assert c.employer_cost == 40_500
    assert c.human_pence == pytest.approx(100 * c.labour_hour / 120)
    assert Policy().boxes_per_cart == 6
    orders = DemandModel().orders(from_legacy_map(), 40_000, 1)
    lines = [l for o in orders for l in o]
    assert len(lines) / len(orders) == pytest.approx(4.0, abs=0.15)
    assert sum(l[2] for l in lines) / len(lines) == pytest.approx(1.3, abs=0.03)


@pytest.fixture()
def shelves():
    """The old map with shelves named like the real floor: number, then aisle."""
    data = copy.deepcopy(from_legacy_map().data)
    for i, l in enumerate(data["locations"]):
        l["id"] = f"{i % 40 + 1}{chr(65 + i // 40 % 26)}{chr(65 + i // 1040)}"
    return Layout(data)


@pytest.fixture()
def sample(tmp_path, shelves):
    """Made-up orders in the shape of the private ones."""
    line = lambda loc, q=1, per=1, l=2.0, kg=1.0: dict(
        location=loc, qty=q, per_case=per, litres=l, kg=kg)
    ids = [x["id"] + "1" for x in shelves.locations[::97]]       # shelf level 1
    p = tmp_path / "orders.json"
    p.write_text(json.dumps([
        [line(ids[0]), line(ids[1], 25, 10), line("BULK", l=60.0), line(ids[2], l=18.0),
         line(ids[3], kg=9.0), line(ids[4])],
        [line(ids[0]), line(ids[5], 3), line(ids[6], 30, 1, 3.0)]]))
    return str(p)


def test_no_walk_carries_more_than_a_person_can(under):
    p = Policy(lines_per_box=4)
    rng = random.Random(1)
    n = len(under.locations)
    orders = [[(k, rng.randrange(n), 1, rng.choice([1.0, 9.0, 25.0, 90.0]), 2.0)
               for k in range(rng.randint(1, 12))] for _ in range(150)]
    w = World(under, p, orders, 10, 10, 30, None, Physics(), 2)
    trips, walk = [], w._do_walk
    w._do_walk = lambda k, t: (trips.append(t), walk(k, t))
    w.run_until_empty(limit=12 * 3600)
    assert w.stats["lines"] == sum(map(len, orders))
    assert all(len(t.lines) == 1 or sum(l.load for l in t.lines) <= 1 + 1e-9 for t in trips)
    # 90 litres in a 40 litre basket: three goes, so two extra round trips each
    assert w.stats["extra_trips"] == 2 * sum(l[3] == 90.0 for o in orders for l in o)


def test_an_order_stays_whole_on_one_cart(under):
    p = Policy(lines_per_box=4)
    orders = [[(k, (31 * i + k) % len(under.locations), 1) for k in range(1 + i % 19)]
              for i in range(120)]
    w = World(under, p, orders, 8, 8, 26, None, Physics(), 3)
    carts, load = [], w._do_load
    w._do_load = lambda c, b: (carts.append(b), load(c, b))
    w.run_until_empty(limit=12 * 3600)
    assert sorted(o for b in carts for o, _ in b) == list(range(120))
    assert all(sum(w.ctl.box_count(l) for _, l in b) <= p.boxes_per_cart for b in carts)
    assert w.stats["boxes"] == sum(-(-len(o) // 4) for o in orders)


def test_sampled_orders_keep_the_shape_of_the_real_ones(sample, shelves):
    orders = SampledDemand(sample).orders(shelves, 4000, 1)
    assert {len(o) for o in orders} == {5, 3}                 # BULK left out
    assert orders == SampledDemand(sample).orders(shelves, 4000, 1)
    assert len({o[0][:2] for o in orders}) == 1               # in every sample order
    assert {l[2] for o in orders for l in o} >= {1, 3, 7, 30}  # 25 = 2 cases + 5
    small = SampledDemand(sample, only="small").orders(shelves, 4000, 1)
    assert all(l[3] <= 15 and l[4] <= 5 for o in small for l in o)


def test_real_days_replay_cart_loads_exactly(sample, shelves, tmp_path):
    ids = [x["id"] for x in shelves.locations]
    f = tmp_path / "day.csv"
    rows = [("j1", "b1", ids[0] + "1", 3), ("j1", "b2", ids[9] + "1", 2),
            ("j1", "b2", ids[50] + "1", 1), ("j2", "b3", ids[0] + "1", 12)]
    f.write_text("job_id,box_id,location,qty\n" + "".join("%s,%s,%s,%d\n" % r for r in rows))
    jobs = RealDays((str(f),), sample).orders(shelves, 300, 1)
    assert jobs == RealDays((str(f),), sample).orders(shelves, 300, 1)
    assert {tuple((l[0], l[1]) for l in o) for o in jobs} == {
        ((ids[0] + "1", 0), (ids[9] + "1", 9), (ids[50] + "1", 50)), ((ids[0] + "1", 0),)}
    assert {len(o) for o in RealDays((str(f),), sample, by_box=True).orders(shelves, 300, 1)} == {1, 2}
    half = RealDays((str(f),), sample, size=0.5).orders(shelves, 300, 1)
    assert sum(l[3] for o in half for l in o) == pytest.approx(
        sum(l[3] for o in jobs for l in o) / 2)
    moved = RealDays((str(f),), sample, reslot=0.4).orders(shelves, 300, 1)
    near = lambda i: min(shelves.dist[shelves.loc_pt[i]][shelves.slot_pt[k]]
                         for k, s in enumerate(shelves.slots) if s.kind == "pick")
    spot = {l[0]: l[1] for o in moved for l in o}
    assert near(spot[ids[0] + "1"]) == min(map(near, range(len(ids))))     # the best seller


def test_fixed_cart_loads_are_never_merged(sample, shelves):
    jobs = SampledDemand(sample).orders(shelves, 300, 1)
    w = World(shelves, Policy(orders_per_cart=1, lines_per_box=4), jobs, 6, 6, 20)
    most, real = [], w.ctl._choose_orders
    w.ctl._choose_orders = lambda *a, **k: most.append(real(*a, **k)) or most[-1]
    w.run(2400)
    assert most and max(len(m) for m in most if m is not None) == 1


def test_audit_passes_a_sound_floor_and_catches_a_picker_who_teleports(shelves, sample):
    from warehouse_brain import audit as A
    from warehouse_brain import runner
    s = runner.RECOMMENDED.but(demand=SampledDemand(sample), policy=Policy(lines_per_box=4),
                               layout="audit-test", pickers=8, agvs=8, carts=26)
    runner._LAYOUTS["audit-test"] = shelves
    r = A.audit(s, lines=600)
    r["problems"].pop("aisles are entered and left at their ends only", None)  # made-up names
    assert not r["problems"], r["problems"]
    assert min(r["checked"].values()) > 0 and len(r["checked"]) >= 24

    class Cheat(A.AuditWorld):                    # a picker teleports now and then
        def _do_walk(self, k, trip):
            if self.stats["trips"] == 20:
                self.people[k].pt = trip.lines[0].pt
            super()._do_walk(k, trip)
    real, A.AuditWorld = A.AuditWorld, Cheat
    try:
        assert "a picker starts each leg where the last one ended" in A.audit(s, 600)["problems"]
    finally:
        A.AuditWorld = real


@pytest.mark.skipif(not os.path.exists("data/private/floor_far.json"), reason="private floor")
def test_the_real_floor_has_no_short_cuts_through_aisles():
    from warehouse_brain import audit as A
    from warehouse_brain import runner
    s = runner.RECOMMENDED.but(layout="data/private/floor_far.json")
    r = A.audit(s, lines=1500)
    assert not r["problems"], r["problems"]
    d = copy.deepcopy(runner.layout_for(s.layout).data)
    gap = {tuple(c) for l in d["locations"] if l["id"].endswith("SE")
           for c in [(x, l["stand"][1]) for x in range(l["stand"][0] - 2, l["stand"][0] + 3)]
           if l["stand"][1] % 2}
    d["racks"] = [c for c in d["racks"] if tuple(c) not in gap]      # the fault we once had
    runner._LAYOUTS["holed"] = Layout(d)
    assert "aisles are entered and left at their ends only" in A.audit(
        s.but(layout="holed"), lines=1500)["problems"]


@pytest.mark.skipif(not (os.path.exists("data/private/floor_far.json") and
                         os.path.exists("data/private/sample_orders.json")),
                    reason="private floor and orders")
def test_the_last_cart_gets_out_when_empties_fill_the_depot():
    """With 52 carts, emptied ones once blocked pack-off for good at day end.
    Only a whole day shows it, so this replays the one that failed."""
    lay = layout_for("data/private/floor_far.json")
    p = RECOMMENDED.policy.but(lines_per_box=4, carry_litres=120.0, carry_kg=50.0,
                               units_per_trip=40, lines_per_trip=10)
    orders = SampledDemand("data/private/sample_orders.json").orders(lay, 20_000, 12)
    w = World(lay, p, orders, 20, 18, 52, None, Physics(), 12)
    w.run_until_empty(limit=12 * 3600)
    assert w.stats["orders"] == len(orders)
