"""Method "probability": works with any number of nodes, unknown transmit strength, silent nodes; and the engine fixes."""

import copy
import math

import pytest

from bluehanded.config import DEFAULTS
from bluehanded.db import Database
from bluehanded.engine import Engine
from bluehanded.localization import Anchor
from bluehanded.probmap import inside_threshold, locate_map, probability_map
from bluehanded.rssi import PathLossModel
from bluehanded.simulator import default_nodes

MODEL = PathLossModel(-60, 2.5)
NODES = {"a": (0, 0), "b": (12, 0), "c": (0, 8), "d": (12, 8), "e": (3.5, 4), "f": (8.5, 4), "g": (6, 0), "h": (6, 8)}


def rssi(at, ids, tx=0.0):
    return {i: MODEL.rssi(max(0.3, math.dist(at, NODES[i]))) + tx for i in ids}


def fix(at, ids, tx=0.0, silent=(), **kw):
    nodes = {i: tuple(map(float, NODES[i])) for i in [*ids, *silent]}
    return locate_map(rssi(at, ids, tx), silent, nodes, MODEL, 12.0, 8.0, -90.0, (3, 4), **kw)


@pytest.mark.parametrize("tx", [-10, 0, 6])
def test_position_does_not_depend_on_the_transmit_strength(tx):
    for at in [(2, 2), (6, 4), (9.5, 6)]:
        f = fix(at, "abcdefgh", tx)
        assert math.dist((f.pos.x, f.pos.y), at) < 1.0
        assert f.p_inside > 0.5


def test_any_number_of_nodes_gives_a_fix_and_more_nodes_narrow_it():
    spread = []
    for ids in ("a", "ab", "abc", "abcd", "abcdef", "abcdefgh"):
        f = fix((4, 5), ids, inside_hint=True)
        assert 0 <= f.pos.x <= 12 and 0 <= f.pos.y <= 8 and not f.pos.approximate
        spread.append(f.spread)
    assert spread == sorted(spread, reverse=True)
    assert fix((4, 5), "") is None


def test_a_silent_node_pushes_the_device_away_from_it():
    near = {"a": -80.0}
    nodes = {"a": (0.0, 0.0), "b": (12.0, 0.0)}
    without = locate_map(near, [], nodes, MODEL, 12.0, 8.0, -90.0, inside_hint=True)
    with_b = locate_map(near, ["b"], nodes, MODEL, 12.0, 8.0, -90.0, inside_hint=True)
    assert with_b.pos.x < without.pos.x - 0.5


def test_one_blocked_link_does_not_decide_the_position():
    at, ids = (4, 3), "abcdefgh"
    heard = rssi(at, ids)
    heard["e"] -= 12  # a body in front of the nearest node
    nodes = {i: tuple(map(float, NODES[i])) for i in ids}
    f = locate_map(heard, [], nodes, MODEL, 12.0, 8.0, -90.0)
    assert math.dist((f.pos.x, f.pos.y), at) < 1.6


def test_map_is_a_distribution_and_zones_are_sorted():
    f = fix((4, 5), "abcd")
    p = probability_map(rssi((4, 5), "abcd"), [], {i: tuple(map(float, NODES[i])) for i in "abcd"}, MODEL, 12.0, 8.0, -90.0)
    assert p.sum() == pytest.approx(1) and (p >= 0).all()
    probs = [z[1] for z in f.zones]
    assert len(f.zones) == 3 and probs == sorted(probs, reverse=True) and sum(probs) <= 1.001


def test_alert_needs_more_certainty_without_nodes_in_the_middle():
    walls, mid = [(0, 0), (12, 0), (0, 8), (12, 8)], [(3.5, 4), (8.5, 4)]
    assert inside_threshold(walls, 12, 8) > inside_threshold(walls + mid[:1], 12, 8) > inside_threshold(walls + mid, 12, 8) == 0.5


# ---------------------------------------------------------------- engine
@pytest.fixture
def engine(tmp_path):
    c = copy.deepcopy(DEFAULTS)
    c["database"]["path"] = str(tmp_path / "p.db")
    c["nodes"] = default_nodes(12, 8) + [{"id": "node-5", "label": "", "x": 3.5, "y": 4}, {"id": "node-6", "label": "", "x": 8.5, "y": 4}]
    e = Engine(Database(c["database"]["path"]), c)
    e.events = []
    e.emit = lambda ev, data: e.events.append((ev, data))
    e.update_hall_params(e.hall["id"], method="probability")
    return e


def feed(engine, mac, at, t, seq, tx=0.0, skip=(), ticks=3, **item):
    for n in engine.node_list():
        got = [] if n["id"] in skip else [{"mac": mac, "rssi": round(MODEL.rssi(max(0.3, math.dist(at, (n["x"], n["y"])))) + tx),
                                           "n": 5, "addr_type": "random", **item}]
        engine.handle_scan(n["id"], {"seq": seq, "devices": got}, ts=t)
    for k in range(ticks):
        engine.tick(now=t + k)


def test_weak_device_is_located_and_alerts_with_its_likely_zones(engine):
    for i in range(10):
        feed(engine, "aa:bb:cc:dd:ee:01", (4.5, 5), 1000.0 + 3 * i, i, tx=-10)
    d = engine.device_list(1029.0)[0]
    assert d["position"]["method"] == "probability" and math.dist((d["position"]["x"], d["position"]["y"]), (4.5, 5)) < 1.0
    a = [data for ev, data in engine.events if ev == "alert"]
    assert len(a) == 1 and "most likely Row" in a[0]["reason"] and "%" in a[0]["reason"]


def test_corridor_device_does_not_alert(engine):
    for i in range(10):
        feed(engine, "aa:bb:cc:dd:ee:02", (-3, 4), 1000.0 + 3 * i, i, tx=-4)
    d = engine.device_list(1029.0)[0]
    assert not d["suspicious"] and d["position"]["p_inside"] < 0.5 and d["zone"] == "Outside"


def test_only_nodes_that_scan_count_as_silent(engine):
    mac = "aa:bb:cc:dd:ee:03"
    feed(engine, mac, (4, 3), 1000.0, 1, skip=("node-4",), ticks=1)
    heard = set(engine.devices[mac].links)
    assert engine._silent_nodes(engine.devices[mac], heard, 1001.0) == ["node-4"]
    assert engine._silent_nodes(engine.devices[mac], heard, 1040.0) == []  # node-4 itself is gone: no evidence


def test_the_same_readings_are_used_once_per_scan_not_once_per_tick(engine):
    mac = "aa:bb:cc:dd:ee:04"
    feed(engine, mac, (4, 3), 1000.0, 1, ticks=1)
    kf = engine.devices[mac].kf
    t = kf.t
    engine.tick(now=1001.0)
    engine.tick(now=1002.0)
    assert kf.t == t
    engine.tick(now=1003.0)
    assert kf.t == 1003.0


def test_rotated_mac_keeps_the_position_filter(engine):
    for i in range(6):
        feed(engine, "aa:bb:cc:dd:ee:05", (4.5, 4), 1000.0 + 3 * i, i, name="Buds")
    kf = engine.devices["aa:bb:cc:dd:ee:05"].kf
    feed(engine, "aa:bb:cc:dd:ee:06", (4.5, 4), 1019.0, 7, name="Buds")
    assert "aa:bb:cc:dd:ee:05" not in engine.devices and engine.devices["aa:bb:cc:dd:ee:06"].kf is kf


def test_fingerprint_method_gets_weak_readings_too(engine):
    seen = {}
    engine.fingerprints = [{"x": 1, "y": 1, "vector": {"node-1": -50}}]
    engine.hall["method"] = "fingerprint"
    from bluehanded import fingerprint
    orig, fingerprint.knn_locate = fingerprint.knn_locate, lambda r, p, k: seen.update(r) or (1.0, 1.0)
    try:
        feed(engine, "aa:bb:cc:dd:ee:07", (1, 1), 1000.0, 1, tx=-2)
    finally:
        fingerprint.knn_locate = orig
    assert min(seen.values()) < -87 and len(seen) == 6


def test_hall_can_set_its_own_alert_certainty(engine):
    assert engine.inside_threshold == 0.5
    engine.update_hall_params(engine.hall["id"], min_p_inside=0.8)
    assert engine.inside_threshold == 0.8


# ---------------------------------------------------------------- method "nearest": one node per table
def test_nearest_puts_the_device_at_the_table_that_hears_it_best(engine):
    engine.update_hall_params(engine.hall["id"], method="nearest")
    engine.upsert_node("node-5", "mid left", 3.5, 4, True)
    for i in range(8):
        feed(engine, "aa:bb:cc:dd:ee:10", (3.9, 4.4), 1000.0 + 3 * i, i, tx=-10)
    d = engine.device_list(1023.0)[0]
    assert (d["position"]["x"], d["position"]["y"]) == (3.5, 4) and d["position"]["method"] == "nearest"
    assert d["zone"] == "mid left" and d["position"]["zones"][0][0] == "mid left"
    a = [data for ev, data in engine.events if ev == "alert"]
    assert len(a) == 1 and "zone mid left" in a[0]["reason"]


def test_nearest_does_not_jump_on_a_small_or_short_change(engine):
    engine.update_hall_params(engine.hall["id"], method="nearest")
    mac = "aa:bb:cc:dd:ee:11"
    feed(engine, mac, (3.5, 4.2), 1000.0, 1)
    dev = engine.devices[mac]
    anchors = lambda a, b: [Anchor("node-5", 3.5, 4, 1, a), Anchor("node-6", 8.5, 4, 1, b)]  # noqa: E731
    dev.near_node, dev.near_count = "node-5", 0
    for _ in range(10):
        assert engine._locate_nearest(dev, anchors(-60, -57)).nearest_node == "node-5"  # only 3 dB stronger
    assert engine._locate_nearest(dev, anchors(-70, -60)).nearest_node == "node-5"  # strong, but once
    assert engine._locate_nearest(dev, anchors(-60, -60)).nearest_node == "node-5"
    got = [engine._locate_nearest(dev, anchors(-70, -60)).nearest_node for _ in range(3)]
    assert got == ["node-5", "node-5", "node-6"]


# ---------------------------------------------------------------- method "combined": the map drawn to the strong nodes
def combined(engine):
    engine.update_hall_params(engine.hall["id"], method="combined", pos_q=0.05, pos_r=2)
    engine.upsert_node("node-5", "mid left", 3.5, 4, True)
    engine.upsert_node("node-6", "mid right", 8.5, 4, True)


def test_combined_uses_all_nodes_for_the_point_and_names_the_table(engine):
    combined(engine)
    for i in range(8):
        feed(engine, "aa:bb:cc:dd:ee:20", (4.4, 4.8), 1000.0 + 3 * i, i, tx=-8)
    d = engine.device_list(1023.0)[0]
    p = d["position"]
    assert p["method"] == "combined" and d["zone"] == "mid left" and p["zones"][0][0] == "mid left"
    assert math.dist((p["x"], p["y"]), (4.4, 4.8)) < 1.0
    assert math.dist((p["x"], p["y"]), (3.5, 4)) > 0.2  # not stuck on the node


def test_combined_puts_a_device_between_two_tables_between_them(engine):
    combined(engine)
    for i in range(8):
        feed(engine, "aa:bb:cc:dd:ee:21", (6, 4), 1000.0 + 3 * i, i)
    p = engine.device_list(1023.0)[0]["position"]
    assert 5.0 < p["x"] < 7.0 and 3.0 < p["y"] < 5.0


def test_combined_follows_a_device_that_moves_and_stays_calm_otherwise(engine):
    combined(engine)
    mac = "aa:bb:cc:dd:ee:22"
    for i in range(8):
        feed(engine, mac, (3.6, 4.2), 1000.0 + 3 * i, i)
    before = engine.device_list(1023.0)[0]["position"]
    feed(engine, mac, (3.6, 4.2), 1024.0, 8)
    after = engine.device_list(1026.0)[0]["position"]
    assert math.dist((before["x"], before["y"]), (after["x"], after["y"])) < 0.2
    for i in range(9, 16):
        feed(engine, mac, (8.4, 4.2), 1000.0 + 3 * i, i)
    d = engine.device_list(1047.0)[0]
    assert d["zone"] == "mid right" and d["position"]["x"] > 7


def test_combined_keeps_corridor_devices_outside(engine):
    combined(engine)
    for i in range(10):
        feed(engine, "aa:bb:cc:dd:ee:23", (-3, 4), 1000.0 + 3 * i, i, tx=-4)
    d = engine.device_list(1029.0)[0]
    assert not d["suspicious"] and d["zone"] == "Outside"
