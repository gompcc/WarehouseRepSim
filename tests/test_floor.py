"""Real-floor behaviour: flow account, all-in cost, end of day, lock-ups.

Tests marked ``site`` need the private layout file and are skipped without it.
"""
import copy
import random

import pytest

from warehouse_brain.demand import DemandModel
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
    """25 Dec: 1.5 x salary, 6 boxes, 4 lines a box, 130 lines an hour by hand."""
    c = Costs()
    assert c.employer_cost == 40_500
    assert c.human_pence == pytest.approx(100 * c.labour_hour / 130)
    assert Policy().boxes_per_cart == 6
    orders = DemandModel().orders(from_legacy_map(), 40_000, 1)
    lines = [l for o in orders for l in o]
    assert len(lines) / len(orders) == pytest.approx(4.0, abs=0.15)
    assert sum(l[2] for l in lines) / len(lines) == pytest.approx(1.3, abs=0.03)
