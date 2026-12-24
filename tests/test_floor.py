"""Real-floor behaviour: flow account, all-in cost, end of day, lock-ups.

Tests marked ``site`` need the private layout file and are skipped without it.
"""
import copy

import pytest

from warehouse_brain.demand import DemandModel
from warehouse_brain.economics import Costs
from warehouse_brain.flow import BAY, FlowWorld, show
from warehouse_brain.layout import Layout, from_legacy_map
from warehouse_brain.policy import Policy
from warehouse_brain.runner import ON_SITE, ONE_SHIFT, RECOMMENDED, SITE
from warehouse_brain.world import World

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
        100 * 500 * c.station_s_per_cart / 3600 * gross * c.labour_hour / 10_000)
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
def test_floor_is_valid_and_splits_pickers_by_the_track(floor):
    assert floor.validate() == []
    assert floor.n_zones == 2


@site
@pytest.mark.parametrize("crew", [RECOMMENDED, ONE_SHIFT], ids=["recommended", "one shift"])
def test_day_drains_to_the_last_box(floor, crew):
    """Regression: finished carts were stranded once no robot would take them."""
    orders = DemandModel().orders(floor, 5000, 2)
    w = World(floor, crew.policy, orders, crew.pickers, crew.agvs, crew.carts,
              list(crew.staffing), crew.physics, 2)
    w.run_until_empty(limit=6 * 3600)
    assert w.stats["lines"] == sum(len(o) for o in orders)


@site
def test_no_cart_hogs_a_bay(floor):
    """The flow promise: finished carts leave, and nobody forgets a cart."""
    r = RECOMMENDED
    w = FlowWorld(floor, r.policy, r.demand.orders(floor, 9000, 1), r.pickers, r.agvs,
                  r.carts, list(r.staffing), r.physics, 1, after=2700)
    w.run(2700 + 2 * 3600)
    rep = w.report()
    assert rep["finished_but_there_min"]["p95"] < 6
    assert rep["visit_min"]["worst"] < 45
