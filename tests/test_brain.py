"""warehouse_brain: layout, controller rules, simulator physics, live service."""
import json
import threading
import urllib.error
import urllib.request

import pytest

from warehouse_brain.controller import Controller
from warehouse_brain.demand import CsvDemand, DemandModel
from warehouse_brain.economics import Costs
from warehouse_brain.layout import Layout, from_legacy_map
from warehouse_brain.policy import BASELINE, Policy
from warehouse_brain.rcs import AlreadySent, Refused, RcsAdapter, RecordingRcs
from warehouse_brain.service import BadEvent, Brain, WrongJournal, make_handler
from warehouse_brain.world import Physics, World


@pytest.fixture(scope="module")
def lay():
    return from_legacy_map()


@pytest.fixture(scope="module")
def orders(lay):
    return DemandModel().orders(lay, 1500, 3)


def build(lay, orders, policy=Policy(), **kw):
    kw = {"pickers": 10, "agvs": 10, "carts": 20, "seed": 5, **kw}
    return World(lay, policy, orders, **kw)


# -- layout -----------------------------------------------------------------
def test_layout_is_usable_and_round_trips(lay, tmp_path):
    assert lay.validate() == []
    assert lay.n_zones == 3                      # west, central, east
    lay.to_json(tmp_path / "l.json")
    again = Layout.from_json(tmp_path / "l.json")
    assert again.dist == lay.dist and again.track_m == lay.track_m


def test_pickers_cannot_cross_unless_crossings_exist(lay):
    zone = {s.station: lay.zone_of_pt[lay.slot_pt[i]]
            for i, s in enumerate(lay.slots) if s.kind == "pick"}
    assert zone["S1"] == zone["S3"] != zone["S2"] != zone["S9"]
    assert from_legacy_map(crossings=True).n_zones == 1


def test_validate_reports_a_stranded_location(lay):
    data = json.loads(json.dumps(lay.data))
    x, y = data["locations"][0]["stand"]
    data["racks"] += [[x + 1, y], [x - 1, y], [x, y + 1], [x, y - 1]]
    assert any("cannot reach" in p for p in Layout(data).validate())


# -- economics ----------------------------------------------------------------
def test_labour_and_pick_cost_by_hand():
    c = Costs()
    assert c.employer_cost == 27_000 * 1.5
    assert c.labour_hour == pytest.approx(c.employer_cost / 1702.5)
    day = c.equipment_day(0, 0)
    assert day == 0
    assert c.pence_per_pick(100, 1, 0, 0) == pytest.approx(c.labour_hour)


# -- the floor -----------------------------------------------------------------
@pytest.mark.parametrize("policy", [
    BASELINE, Policy(), Policy().but(rcs_mode="predict"), Policy().but(freeze=3),
    Policy().but(precall=20.0), Policy().but(late_bind=False),
    Policy().but(lookahead=2)])
def test_every_line_is_picked_exactly_once(lay, orders, policy):
    w = build(lay, orders, policy)
    w.run_until_empty()
    assert w.stats["lines"] == sum(map(len, orders))
    assert w.stats["boxes"] == len(orders)
    assert not any(c.open or c.later or c.in_hand for c in w.ctl.carts.values())


def test_controller_and_floor_agree_on_where_everything_is(lay, orders):
    w = build(lay, orders)
    for t in range(600, 9000, 600):
        w.run(t)
        assert w.slot_cart == w.ctl.slot_cart
        on_track = [a.id for a in w.agvs if a.slot is None]
        tiles = [a.node for a in w.agvs if a.slot is None]
        assert len(tiles) == len(set(tiles)), "two robots on one tile"
        assert sorted(on_track + [a for a in w.slot_agv if a is not None
                                  and w.agvs[a].slot is not None]) == sorted(
            a.id for a in w.agvs)


def test_same_seed_same_day(lay, orders):
    a, b = build(lay, orders), build(lay, orders)
    assert a.run_until_empty() == b.run_until_empty()
    assert a.stats == b.stats


def test_floor_does_not_lock_up_when_flooded_with_carts(lay, orders):
    """Regression: every pick slot full of carts waiting for each other."""
    p = BASELINE.but(wip_per_picker=9.0, reserve_slots=0)
    w = build(lay, orders, p, pickers=6, carts=60, agvs=14)
    w.run_until_empty(limit=40 * 3600)


def test_strict_mode_never_sends_a_robot_to_an_occupied_slot(lay, orders):
    w = build(lay, orders)
    w.run_until_empty()                 # World asserts this on every command
    assert w.go_rounds == 0


def test_a_lost_picker_hands_back_their_work(lay, orders):
    w = build(lay, orders)
    w.run(1800)
    k = next(k for k in w.ctl.pickers.values() if k.trip)
    c = w.ctl.carts[k.trip.drops[0][0]]
    n, held = len(c.open) + c.in_hand, c.in_hand
    w.ctl.picker_left(k.id)
    assert len(c.open) + c.in_hand == n and c.in_hand < held


# -- csv -------------------------------------------------------------------
def test_csv_demand(lay, tmp_path):
    (tmp_path / "p.csv").write_text("sku,location_id\nA,L0001\nB,L0002\n")
    (tmp_path / "o.csv").write_text("order_id,sku,qty\n1,A,2\n1,B,1\n2,B,4\n2,ZZ,1\n")
    d = CsvDemand(str(tmp_path / "o.csv"), str(tmp_path / "p.csv"))
    got = d.orders(lay, 3, 0)
    assert got == [[("A", 0, 2), ("B", 1, 1)], [("B", 1, 4)]]
    assert d.skipped == [("2", "ZZ")]


# -- live service -------------------------------------------------------------
def _service_run(lay, orders, tmp_path, hours=1.0):
    """Drive the live service from a simulated floor, event by event."""
    clock = [0.0]
    brain = Brain(lay, Policy(), RecordingRcs(), str(tmp_path / "j.jsonl"),
                  clock=lambda: clock[0])
    w = build(lay, orders)
    n = [0]

    def send(type, **kw):
        n[0] += 1
        clock[0] = w.now
        return brain.handle({"id": f"e{n[0]}", "type": type, **kw})

    sid = lambda s: lay.slots[s].id
    # Register the floor before any order exists, as a real morning would
    for c in w.ctl.carts.values():
        send("add_cart", cart=f"C{c.id}", slot=sid(c.slot))
    for a in w.ctl.agvs.values():
        send("add_agv", agv=f"A{a.id}", slot=sid(a.slot))
    for k in w.ctl.pickers.values():
        slot = next(i for i, p in enumerate(lay.slot_pt) if p == k.pt)
        send("picker_on", picker=f"P{k.id}", slot=sid(slot))
    for i, o in enumerate(orders):
        send("order", order=f"O{i}", lines=[
            {"sku": s, "location": lay.locations[l]["id"], "qty": q} for s, l, q in o])
    return brain, w, send, sid


def test_service_runs_a_floor_and_survives_a_restart(lay, orders, tmp_path):
    """The world executes the SERVICE's commands; half way through, the
    service is killed and rebuilt from its journal."""
    orders = orders[:90]
    brain, w, send, sid = _service_run(lay, orders, tmp_path)
    holder = {"b": brain}

    class Remote:
        """Looks like a Controller to the world; is really the HTTP brain."""
        p, by_kind = Policy(), w.ctl.by_kind
        pool = [None] * 999                       # orders already sent

        @property
        def carts(self):
            return holder["b"].ctl.carts

        def cart_loaded(self, c, now): self.q("cart_loaded", cart=f"C{c}")
        def cart_packed(self, c, now): self.q("cart_packed", cart=f"C{c}")
        def slot_cleared(self, s, now):
            a = holder["b"].ctl.slot_agv[s]
            self.q("agv_left", agv=f"A{a}")
        def agv_arrived(self, a, s, now): self.q("agv_arrived", agv=f"A{a}", slot=sid(s))
        def cart_arrived(self, a, c, s, now): self.q("agv_arrived", agv=f"A{a}", slot=sid(s))
        def lines_in_box(self, c, k, now): self.last = c
        def picker_free(self, p, pt, now): pass
        def q(self, t, **kw): self.out.extend(self.send(t, **kw))
        out: list = []

        def decide(self, now):
            out, self.out = self.out, []
            return [self.back(m) for m in out]

        def send(self, t, **kw):
            n = len(holder["b"].seen) + 1
            clock[0] = w.now
            return holder["b"].handle({"id": f"x{n}", "type": t, **kw})

        def back(self, m):
            ctl = holder["b"].ctl
            slot = {s.id: i for i, s in enumerate(lay.slots)}
            if m["do"] == "load":
                return ("load", int(m["cart"][1:]), [(b, ()) for b in m["boxes"]])
            if m["do"] == "move":
                return ("move", int(m["agv"][1:]), slot[m["slot"]])
            if m["do"] == "carry":
                return ("carry", int(m["agv"][1:]), int(m["cart"][1:]), slot[m["slot"]])
            k = int(m["picker"][1:])
            return ("walk", k, ctl.pickers[k].trip)

    clock = [0.0]
    brain.clock = lambda: clock[0]
    w.ctl = remote = Remote()
    remote.out = [m for ms in brain.seen.values() for m in ms]

    dropped = w._dropped

    def dropped_and_tell(person, _):
        cart = person.trip.drops[person.step][0]
        r = dropped(person, _)
        remote.q("dropped", picker=f"P{person.id}", cart=f"C{cart}")
        return r
    w._dropped = dropped_and_tell

    w.run(1200)
    clock[0] = w.now
    before = brain.state()
    brain.journal.close()
    with open(tmp_path / "j.jsonl", "a") as f:
        f.write('{"id": "torn')                         # crash mid-write
    holder["b"] = Brain(lay, Policy(), RecordingRcs(), str(tmp_path / "j.jsonl"),
                        clock=lambda: clock[0])
    assert holder["b"].state() == before
    assert holder["b"].unsent == [] and holder["b"].rcs.sent == []
    w.run_until_empty()
    assert w.stats["lines"] == sum(map(len, orders)) == holder["b"].ctl.lines_done


@pytest.fixture
def small(lay, tmp_path):
    b = Brain(lay, Policy(), RecordingRcs(), str(tmp_path / "j.jsonl"), clock=lambda: 0.0)
    b.handle({"id": "1", "type": "add_cart", "cart": "C1", "slot": "Depot-1"})
    b.handle({"id": "2", "type": "add_agv", "agv": "A1", "slot": "Depot-1"})
    return b


def test_resent_event_is_not_applied_twice(small):
    ev = {"id": "3", "type": "order", "order": "O1",
          "lines": [{"sku": "S", "location": "L0001", "qty": 1}]}
    first = small.handle(ev)
    assert first[0]["do"] == "load"
    assert small.handle(ev) == first and len(small.order_names) == 1


@pytest.mark.parametrize("ev", [
    {"type": "order", "order": "O", "lines": [{"sku": 1, "location": "NOPE"}]},
    {"type": "add_agv", "agv": "A2", "slot": "Depot-1"},
    {"type": "agv_arrived", "agv": "A1", "slot": "S1-1"},
    {"type": "cart_loaded", "cart": "C1"}, {"type": "cart_loaded", "cart": "C9"},
    {"type": "dropped", "picker": "P1", "cart": "C1"}, {"type": "nonsense"}])
def test_impossible_events_are_refused_and_not_journalled(small, tmp_path, ev):
    n = (tmp_path / "j.jsonl").read_text()
    with pytest.raises(BadEvent):
        small.handle({"id": "bad", **ev})
    assert (tmp_path / "j.jsonl").read_text() == n


def test_rcs_outage_queues_missions_and_restart_resends(lay, tmp_path):
    class Down(RcsAdapter):
        def carry(self, *a): raise OSError("no route")
    t = [0.0]
    b = Brain(lay, Policy(), Down(), str(tmp_path / "j.jsonl"), clock=lambda: t[0])
    for i, ev in enumerate([
            {"type": "add_cart", "cart": "C1", "slot": "Depot-1"},
            {"type": "add_agv", "agv": "A1", "slot": "Depot-1"},
            {"type": "picker_on", "picker": "P1", "slot": "S1-1"},
            {"type": "order", "order": "O1",
             "lines": [{"sku": "S", "location": "L0001", "qty": 1}]},
            {"type": "cart_loaded", "cart": "C1"}]):
        b.handle({"id": str(i), **ev})
    assert len(b.unsent) == 1
    b.journal.close()
    up = RecordingRcs()
    b2 = Brain(lay, Policy(), up, str(tmp_path / "j.jsonl"), clock=lambda: t[0])
    assert [m[:3] for m in up.sent] == [("carry", "M0000001", "A1")] and not b2.unsent


def test_a_silent_robot_raises_an_alert(lay, tmp_path):
    """The RCS does not report faults, so no progress has to be the signal."""
    t = [0.0]
    b = Brain(lay, Policy(), RecordingRcs(), str(tmp_path / "j.jsonl"), clock=lambda: t[0])
    for i, ev in enumerate([
            {"type": "add_cart", "cart": "C1", "slot": "Depot-1"},
            {"type": "add_agv", "agv": "A1", "slot": "Depot-1"},
            {"type": "picker_on", "picker": "P1", "slot": "S1-1"},
            {"type": "order", "order": "O1",
             "lines": [{"sku": "S", "location": "L0001", "qty": 1}]},
            {"type": "cart_loaded", "cart": "C1"}]):
        b.handle({"id": str(i), **ev})
    t[0] = 120.0
    assert b.alerts() == []
    t[0] = 300.0
    assert [(a["why"], a["what"]) for a in b.alerts()] == [("robot late", "A1")]


def test_http_round_trip(small):
    from http.server import ThreadingHTTPServer
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(small))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_port}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        body = json.dumps({"id": "9", "type": "picker_on", "picker": "P1",
                           "slot": "S1-1"}).encode()
        assert json.loads(opener.open(url + "/event", body).read()) == {"commands": []}
        assert json.loads(opener.open(url + "/picker/P1").read()) == {"do": "wait"}
        with pytest.raises(urllib.error.HTTPError) as e:
            opener.open(url + "/event", b"{not json")
        assert e.value.code == 400
        assert json.loads(opener.open(url + "/state").read())["carts"][0]["cart"] == "C1"
    finally:
        srv.shutdown()
        srv.server_close()


def _floor(lay, tmp_path, rcs=None, carts=1, lines=1, policy=None, t=None):
    """A small live floor with every cart loaded and on its way to a pick slot."""
    t = t if t is not None else [0.0]
    b = Brain(lay, policy or Policy(), rcs or RecordingRcs(), str(tmp_path / "j.jsonl"),
              clock=lambda: t[0])
    n = [0]

    def send(type, **kw):
        n[0] += 1
        return b.handle({"id": f"f{n[0]}", "type": type, **kw})
    for i in range(1, carts + 1):
        send("add_cart", cart=f"C{i}", slot=f"Depot-{i}")
        send("add_agv", agv=f"A{i}", slot=f"Depot-{i}")
    send("picker_on", picker="P1", slot="S1-1")
    for i in range(1, carts + 1):
        send("order", order=f"O{i}", lines=[
            {"sku": f"S{j}", "location": "L0001", "qty": 1} for j in range(lines)])
    for i in range(1, carts + 1):
        send("cart_loaded", cart=f"C{i}")
    return b, send


def test_logging_off_mid_walk_keeps_what_was_already_dropped(lay, tmp_path):
    b, send = _floor(lay, tmp_path, carts=3, policy=Policy(boxes_per_cart=1, wip_per_picker=3))
    for m in list(b.missions.values()):
        send("agv_left", agv=m["agv"])
        send("agv_arrived", agv=m["agv"], slot=m["slot"])
    while len(b.walks[0]["drops"]) < 2:                 # finish single-cart walks first
        send("dropped", picker="P1", cart=b.walks[0]["drops"][0]["cart"])
    first, second = (d["cart"] for d in b.walks[0]["drops"])
    send("dropped", picker="P1", cart=first)
    send("picker_off", picker="P1")
    c = {b.names["cart"][x.id]: x for x in b.ctl.carts.values()}
    assert (c[first].in_hand, len(c[first].open)) == (0, 0)
    assert (c[second].in_hand, len(c[second].open)) == (0, 1)


def test_controller_hands_back_only_undropped_lines(lay, orders):
    w = build(lay, orders)
    w.run(1200)
    k = next(k for k in w.ctl.pickers.values() if k.trip and len(k.trip.drops) > 1)
    carts = {c: w.ctl.carts[c] for c, _, _ in k.trip.drops}
    was = {i: (c.in_hand, len(c.open)) for i, c in carts.items()}
    done, *rest = k.trip.drops
    w.ctl.lines_in_box(done[0], len(done[2]), w.now)
    w.ctl.picker_left(k.id, dropped=1)
    assert (carts[done[0]].in_hand, len(carts[done[0]].open)) == (
        was[done[0]][0] - len(done[2]), was[done[0]][1])
    for cid, _, ls in rest:
        assert (carts[cid].in_hand, len(carts[cid].open)) == (
            was[cid][0] - len(ls), was[cid][1] + len(ls))


@pytest.mark.parametrize("line", [
    {"sku": "S", "location": "L0001", "qty": None}, {"location": "L0001"},
    {"sku": "S", "location": "L0001", "qty": -5}, {"sku": "S", "location": ["L0001"]},
    {"sku": "S", "location": "L0001", "litres": "big", "kg": 1}, "nonsense",
    {"sku": "S", "location": "L0001", "kg": float("nan")}])
def test_a_bad_order_is_refused_and_can_be_corrected(small, tmp_path, line):
    before = (tmp_path / "j.jsonl").read_text()
    with pytest.raises(BadEvent):
        small.handle({"id": "o", "type": "order", "order": "O1", "lines": [line]})
    assert (tmp_path / "j.jsonl").read_text() == before
    assert small.handle({"id": "o", "type": "order", "order": "O1", "lines": [
        {"sku": "S", "location": "L0001", "qty": 1}]})[0]["do"] == "load"


def test_an_event_that_breaks_the_engine_does_not_block_a_restart(small, lay, tmp_path):
    real, small.ctl.decide = small.ctl.decide, lambda now: 1 / 0
    with pytest.raises(ZeroDivisionError):
        small.handle({"id": "x", "type": "tick"})
    small.ctl.decide = real
    assert small.alerts()[0]["why"] == "an event broke the engine"
    small.journal.close()
    assert Brain(lay, Policy(), RecordingRcs(), str(tmp_path / "j.jsonl"),
                 clock=lambda: 0.0).state() == small.state()


def test_a_refused_or_doubled_job_does_not_hold_up_other_robots(lay, tmp_path):
    class Fussy(RecordingRcs):
        have, lost = set(), True

        def carry(self, mission, agv, *a):
            if agv == "A1" and mission not in self.have:
                self.have.add(mission)
                raise TimeoutError("accepted, reply lost")
            if mission in self.have:
                raise AlreadySent(mission)
            if agv == "A2" and self.lost:
                raise Refused("no")
            super().carry(mission, agv, *a)
    rcs = Fussy()
    b, _ = _floor(lay, tmp_path, rcs, carts=3, policy=Policy(boxes_per_cart=1, wip_per_picker=3))
    b.flush_rcs()
    assert [m["agv"] for m in b.unsent] == ["A2"] and [s[2] for s in rcs.sent] == ["A3"]
    rcs.lost = False
    assert b.flush_rcs() == 0


def test_a_journal_from_other_rules_is_refused(lay, tmp_path):
    b, _ = _floor(lay, tmp_path)
    b.journal.close()
    with pytest.raises(WrongJournal):
        Brain(lay, Policy(wip_per_picker=1.0), RecordingRcs(), str(tmp_path / "j.jsonl"))


def test_nothing_can_be_registered_into_a_promised_slot(lay, tmp_path):
    b, send = _floor(lay, tmp_path)
    slot = b.missions["A1"]["slot"]
    for ev in ({"type": "add_cart", "cart": "C9"}, {"type": "add_agv", "agv": "A9"}):
        with pytest.raises(BadEvent, match="promised"):
            send(**ev, slot=slot)


def test_arrival_covers_a_lost_left_message_but_not_a_stale_one(lay, tmp_path):
    b, send = _floor(lay, tmp_path)
    slot = b.missions["A1"]["slot"]
    with pytest.raises(BadEvent):
        send("agv_arrived", agv="A1", slot=slot, mission="M0000099")
    send("agv_arrived", agv="A1", slot=slot, mission="M0000001")
    assert b.state()["carts"][0]["slot"] == b.state()["agvs"][0]["slot"] == slot
    assert b.ctl.slot_cart[b.slot_no["Depot-1"]] is None


def test_a_dead_robot_and_a_pushed_cart_can_be_put_right(lay, tmp_path):
    b, send = _floor(lay, tmp_path)
    send("agv_left", agv="A1")
    with pytest.raises(BadEvent, match="cart_slot"):
        send("agv_removed", agv="A1")
    a, c = [s.id for s in lay.slots if s.kind == "pick" and s.id != b.missions["A1"]["slot"]][:2]
    promised = b.slot_no[b.missions["A1"]["slot"]]
    send("agv_removed", agv="A1", cart_slot=a)
    assert b.ctl.slot_res[promised] is None and not b.missions
    send("cart_moved", cart="C1", slot=c)
    assert b.walks[0]["drops"][0]["slot"] == c
    pick = b.walks[0]["picks"][0]
    send("short", picker="P1", order=pick["order"], sku=pick["sku"], picked=0)
    send("dropped", picker="P1", cart="C1")
    assert b.state()["short_lines"][0]["picked"] == 0
    out = send("add_agv", agv="A1", slot="Depot-1")            # mended, back to work
    assert out[0]["do"] == "move" and out[0]["slot"] == c
    before = b.state()
    b.journal.close()
    assert Brain(lay, Policy(), RecordingRcs(), str(tmp_path / "j.jsonl"),
                 clock=lambda: 0.0).state() == before


def test_live_lines_per_pound_adds_up(lay, tmp_path):
    t = [0.0]
    b, send = _floor(lay, tmp_path, lines=3, t=t)
    send("agv_arrived", agv="A1", slot=b.missions["A1"]["slot"])
    t[0] = 1800.0
    done = len(b.walks[0]["drops"][0]["lines"])
    send("dropped", picker="P1", cart="C1")
    p, c = b.performance(), b.costs
    spend = 0.5 * c.labour_hour + 27 / 3600 * c.labour_hour + 0.5 * c.equipment_day(1, 1) / 14.33
    assert p["minutes"] == 30 and p["lines_per_hour"] == 2 * done
    assert p["lines_per_pound"] == pytest.approx(done / spend, abs=0.01)
    send("picker_off", picker="P1")
    t[0] = 3 * 3600.0
    assert b.performance()["lines_per_pound"] is None              # nobody has been on


def test_reward_cannot_be_won_by_swamping_or_by_staying_small():
    from warehouse_brain.runner import reward
    plan = lambda lph, per: {"lines_per_hour": lph, "lines_per_pound": per}
    right = reward(plan(1000, 5.0), 1000)
    assert right == 5.0 and right > reward(plan(2000, 5.0), 1000)
    assert right > reward(plan(700, 5.5), 1000)
    assert reward(plan(700, 5.5)) == 5.5


def test_real_box_sizes_vary_and_no_line_is_lost(tmp_path):
    from dataclasses import replace
    from types import SimpleNamespace
    from warehouse_brain.demand import RealDays
    shelf = lambda i: f"{i % 9 + 1}A"
    loads, boxes, sizes = (tmp_path / n for n in ("loads.csv", "boxes.csv", "sizes.json"))
    loads.write_text("job_id,location,qty\n" + "".join(
        f"{j},{shelf(j * 7 + i)},{i % 3 + 1}\n" for j in range(12) for i in range(3 + 2 * j)))
    boxes.write_text("box_id\n" + "".join(f"b{b}\n" * n for b, n in enumerate((1, 2, 3, 9))))
    sizes.write_text(json.dumps([[dict(location=shelf(i), qty=q, per_case=1, litres=2.0, kg=1.0)
                                  for i, q in enumerate((1, 1, 2, 3, 4))]]))
    floor = SimpleNamespace(locations=[{"id": f"{i}A"} for i in range(1, 10)])
    d = RealDays((str(loads),), str(sizes), box_file=str(boxes))
    whole, loose = (x.orders(floor, 600, 1) for x in (d, replace(d, loose=True)))
    lines = lambda o: sum(map(len, o))
    assert 600 <= lines(whole) < 630 and 600 <= lines(loose) < 630
    counts = [Policy().box_count(o) for o in whole]
    assert len(set(counts)) > 2 and max(counts) <= 6
    assert len({len(o) for o in loose}) > 3 and all(Policy().box_count(o) == 1 for o in loose)
    small = replace(d, mix="small").orders(floor, 600, 1)
    assert max(map(len, small)) < max(map(len, whole))


def test_trolley_lines_are_handled_twice_but_one_in_the_hand_is_not(lay):
    from warehouse_brain.world import Physics, World
    base = Physics(handle_unit=0.0).calm()
    double = base.but(stow_s=2.0, unstow_s=3.0)

    def handling(ph, most):
        orders = DemandModel().orders(lay, 300, 1)
        w = World(lay, Policy(lines_per_trip=most), orders, 4, 4, 14, None, ph, 1)
        w.run_until_empty()
        return w.stats["handle"] / w.stats["lines"]
    assert handling(double, 1) == pytest.approx(handling(base, 1)) == pytest.approx(10.0)
    assert 10.0 < handling(double, 8) <= 15.0
    assert handling(double.but(bag_per_box=True), 8) < handling(double, 8)


def test_a_silent_picker_raises_an_alert(lay, tmp_path):
    t = [0.0]
    b, send = _floor(lay, tmp_path, t=t)
    slot = b.missions["A1"]["slot"]
    send("agv_arrived", agv="A1", slot=slot)
    t[0] = 4 * 3600.0
    assert "picker silent" in [a["why"] for a in b.alerts()]


def test_tokens_limit_who_may_send_what(small):
    from http.server import ThreadingHTTPServer
    tok = {"a" * 20: "picker:Jo Smith", "b" * 20: "lead"}
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(small, tok))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def call(path, token=None, **ev):
        h = {"Authorization": f"Bearer {token}"} if token else {}
        r = urllib.request.Request(f"http://127.0.0.1:{srv.server_port}{path}",
                                   json.dumps(ev).encode() if ev else None, h)
        try:
            return opener.open(r).status
        except urllib.error.HTTPError as e:
            return e.code
    try:
        on = dict(id="t1", type="picker_on", picker="Jo Smith", slot="S1-1")
        assert call("/event", **on) == call("/state") == call("/event", "wrong", **on) == 401
        assert call("/event", "a" * 20, **on) == call("/picker/Jo%20Smith", "a" * 20) == 200
        assert call("/event", "a" * 20, id="t2", type="picker_off", picker="Al") == 403
        assert call("/event", "a" * 20, id="t3", type="agv_left", agv="A1") == 403
        assert call("/state", "b" * 20) == call("/health") == 200
    finally:
        srv.shutdown()
        srv.server_close()


# -- benchmark, rollouts, replay --------------------------------------------
def test_trolley_route_is_optimal_on_a_line():
    from warehouse_brain.manual import route
    D = [[abs(a - b) for b in range(6)] for a in range(6)]
    assert route(D, 0, [4, 2, 3, 1], 5) == 5


def test_rollouts_do_not_disturb_the_real_floor(lay, orders):
    """Thinking ahead must have no side effects on the world it copies."""
    from warehouse_brain.rollout import RolloutWorld

    class OneOption(RolloutWorld):              # only ever takes the default
        options, futures, horizon = 1, 1, 60.0
    args = (lay, Policy(), orders)
    kw = dict(pickers=6, agvs=8, carts=16, seed=5)
    a, b = World(*args, **kw), OneOption(*args, **kw)
    b.start_at = 900.0
    a.run(1000)
    b.run(1000)
    assert b.think and a.stats == b.stats


def test_replay_page_is_self_contained(tmp_path):
    from warehouse_brain.replay import record, write_html
    from warehouse_brain.runner import RECOMMENDED
    d = record(RECOMMENDED, start_h=0.3, minutes=2)
    assert d["drops"] and all(d["people"]) and len(d["agvs"]) == RECOMMENDED.agvs
    write_html(d, tmp_path / "r.html")
    page = (tmp_path / "r.html").read_text()
    assert "/*DATA*/" not in page and "http" not in page.replace("http-equiv", "")
