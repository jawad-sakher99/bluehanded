import copy
import math
import random
import sqlite3

import numpy as np
import pytest

from bluehanded.config import DEFAULTS
from bluehanded.db import Database
from bluehanded.engine import Engine
from bluehanded.fingerprint import evaluate, knn_locate
from bluehanded.localization import Anchor, locate, weights
from bluehanded.rssi import PathLossModel, fit_exponent
from bluehanded.simulator import SimDevice, Simulator, default_nodes
from bluehanded.tracking import (PositionKalman, ZoneTracker, same_device, zone_at, zone_cell, zone_grid)

MODEL = PathLossModel(-60, 2.5)


def exact_anchors(nodes, x, y, **kw):
    return [Anchor(f"n{i}", nx, ny, math.hypot(x - nx, y - ny), -50.0, **kw) for i, (nx, ny) in enumerate(nodes)]


# ---------------------------------------------------------------- solver: any layout
LAYOUTS = {
    "corners": [(0, 0), (12, 0), (0, 8), (12, 8)],
    "irregular": [(1, 0.5), (11, 1), (6, 7.5), (0.5, 5), (11.5, 6)],
    "one wall": [(0, 0), (4, 0), (8, 0), (12, 0)],  # not collinear with the device, but all on one wall
    "triangle": [(0, 0), (12, 1), (5, 8)],
    "six nodes": [(0, 0), (6, 0), (12, 0), (0, 8), (6, 8), (12, 8)],
}


@pytest.mark.parametrize("name", [n for n in LAYOUTS if n != "one wall"])
def test_wls_recovers_known_positions_for_any_layout(name):
    rng = random.Random(3)
    for _ in range(25):
        x, y = rng.uniform(1, 11), rng.uniform(1, 7)
        pos = locate(exact_anchors(LAYOUTS[name], x, y), 12, 8)
        assert (pos.raw_x, pos.raw_y) == pytest.approx((x, y), abs=0.05), name
        assert pos.method == "trilateration" and not pos.approximate


def test_collinear_nodes_give_a_point_on_the_line_and_a_large_error():
    nodes = LAYOUTS["one wall"]
    pos = locate(exact_anchors(nodes, 5.0, 3.0), 12, 8)
    assert pos.method == "collinear" and pos.error >= 2.0
    assert pos.raw_x == pytest.approx(5.0, abs=0.3)  # along the line it is right
    assert abs(pos.raw_y) == pytest.approx(3.0, abs=0.5)  # the distance from the line is right, the side is not known


def test_fewer_than_three_nodes_is_approximate_zone_only():
    a = exact_anchors(LAYOUTS["corners"], 2.0, 2.0)
    a[1].rssi = -40.0  # the strongest node
    pos = locate(a[:2], 12, 8)
    assert pos.approximate and pos.method == "approximate" and (pos.x, pos.y) == (12, 0)
    assert pos.used == ("n1",)
    assert locate([], 12, 8) is None


def test_weights_follow_samples_and_distance():
    a = [Anchor("a", 0, 0, 2.0, -60, count=8), Anchor("b", 0, 0, 2.0, -60, count=2), Anchor("c", 0, 0, 4.0, -60, count=8)]
    w = weights(a)
    assert w[0] == pytest.approx(4 * w[1]) and w[0] == pytest.approx(4 * w[2])
    assert weights([Anchor("z", 0, 0, 0.0, -30)])[0] == pytest.approx(1 / 0.3**2)  # floor


def test_samples_count_pulls_the_fit_towards_better_links():
    nodes = LAYOUTS["corners"]
    truth = (5.0, 3.0)
    good = exact_anchors(nodes, *truth, count=12)
    bad = exact_anchors(nodes, *truth, count=12)
    bad[0].distance += 3.0
    for i in (1, 2, 3):
        pass
    heavy = locate(bad, 12, 8, outlier_ratio=100)  # no rejection: only the weights decide
    bad[0].count = 1
    light = locate(bad, 12, 8, outlier_ratio=100)
    assert math.dist((light.raw_x, light.raw_y), truth) < math.dist((heavy.raw_x, heavy.raw_y), truth)
    assert math.dist((locate(good, 12, 8).raw_x, 0), (truth[0], 0)) < 0.05


def test_outlier_node_is_dropped():
    nodes = LAYOUTS["irregular"]
    truth = (6.0, 4.0)
    a = exact_anchors(nodes, *truth)
    a[2].distance += 6.0  # one node is badly wrong (a body in the way)
    pos = locate(a, 12, 8)
    assert "n2" not in pos.used and len(pos.used) == 4
    assert math.dist((pos.raw_x, pos.raw_y), truth) < 0.1
    kept = locate(a, 12, 8, outlier_ratio=1000)  # rejection off
    assert "n2" in kept.used and math.dist((kept.raw_x, kept.raw_y), truth) > 0.5


def test_no_rejection_with_only_three_nodes_or_small_noise():
    a = exact_anchors(LAYOUTS["triangle"], 6, 4)
    a[0].distance += 4.0
    assert len(locate(a, 12, 8).used) == 3  # a 3-node fit is exact, nothing can be told apart
    rng = random.Random(1)
    b = exact_anchors(LAYOUTS["corners"], 6, 4)
    for x in b:
        x.distance += rng.uniform(-0.3, 0.3)
    assert len(locate(b, 12, 8).used) == 4  # below the 1.5 m floor


def test_search_is_limited_around_the_strongest_node():
    # Mirror ambiguity: with nodes in a triangle far from a corner device the box keeps the solution on the near side.
    a = exact_anchors(LAYOUTS["corners"], 1.0, 1.0)
    a[0].rssi = -40.0
    pos = locate(a, 12, 8)
    assert (pos.raw_x, pos.raw_y) == pytest.approx((1.0, 1.0), abs=0.05)


# ---------------------------------------------------------------- position Kalman
def test_position_kalman_follows_a_walker_and_cuts_noise():
    rng = random.Random(5)
    kf = PositionKalman(sigma_a=0.3, sigma_m=1.0)
    raw_err, kf_err = [], []
    for t in range(60):
        tx, ty = 2 + 0.4 * t, 3.0
        zx, zy = tx + rng.gauss(0, 1.2), ty + rng.gauss(0, 1.2)
        fx, fy = kf.update(float(t), zx, zy, rms=0.5)
        if t > 10:
            raw_err.append(math.hypot(zx - tx, zy - ty))
            kf_err.append(math.hypot(fx - tx, fy - ty))
    assert np.mean(kf_err) < 0.75 * np.mean(raw_err)
    assert kf.s[2] == pytest.approx(0.4, abs=0.2)  # learned the velocity


def test_position_kalman_trusts_a_bad_fit_less_and_resets_after_a_gap():
    def after_jump(rms):
        kf = PositionKalman()
        for t in range(10):
            kf.update(float(t), 5.0, 5.0, 0.2)
        return kf.update(10.0, 9.0, 5.0, rms)[0]
    assert after_jump(0.2) > after_jump(4.0) > 5.0
    kf = PositionKalman(reset_after_s=45)
    kf.update(0, 1, 1)
    assert kf.update(100, 8, 8) == (8, 8)  # long silence: start again


# ---------------------------------------------------------------- zones
def test_zone_grid_auto_and_manual():
    assert zone_grid(12, 8) == (3, 4) and zone_grid(9, 10) == (3, 3) and zone_grid(2, 2) == (1, 1)
    assert zone_grid(12, 8, rows=5, cols=6) == (5, 6) and zone_grid(12, 8, rows=5) == (5, 4)
    assert zone_at(0.1, 0.1, 12, 8, 3, 4) == "Row 1, Col 1"
    assert zone_at(11.9, 7.9, 12, 8, 3, 4) == "Row 3, Col 4"
    assert zone_at(12, 8, 12, 8, 3, 4) == "Row 3, Col 4"  # the far walls belong to the last cell
    assert zone_at(-0.1, 3, 12, 8, 3, 4) == "Outside" and zone_cell(5, 9, 12, 8, 3, 4) is None


def track(points, margin=0.5, confirm=3):
    t = ZoneTracker(margin, confirm)
    return [t.update(x, y, 12, 8, 3, 4) for x, y in points]


def test_zone_first_position_is_taken_at_once():
    assert track([(1, 1)]) == ["Row 1, Col 1"]


def test_zone_hysteresis_ignores_border_flicker():
    # Cells are 3 m wide: the border is x = 3. Hovering within 0.5 m of it must not flip the zone.
    seq = [(2.8, 1), (3.2, 1), (2.9, 1), (3.3, 1), (3.1, 1), (2.7, 1)]
    assert set(track(seq)) == {"Row 1, Col 1"}


def test_zone_switches_when_far_enough_inside_the_new_cell():
    assert track([(2.5, 1), (3.6, 1)])[-1] == "Row 1, Col 2"  # 0.6 m inside


def test_zone_switches_after_three_consecutive_updates_near_the_border():
    out = track([(2.5, 1), (3.2, 1), (3.2, 1), (3.2, 1)])
    assert out == ["Row 1, Col 1", "Row 1, Col 1", "Row 1, Col 1", "Row 1, Col 2"]
    # an interrupted run starts counting again
    assert track([(2.5, 1), (3.2, 1), (3.2, 1), (2.8, 1), (3.2, 1), (3.2, 1)])[-1] == "Row 1, Col 1"


def test_zone_parameters_are_configurable():
    assert track([(2.5, 1), (3.2, 1)], margin=0.1)[-1] == "Row 1, Col 2"
    assert track([(2.5, 1), (3.2, 1)], confirm=1)[-1] == "Row 1, Col 2"


# ---------------------------------------------------------------- beacons: fit of n
def test_fit_exponent_recovers_n_and_reports_r2():
    true_n = 3.1
    pairs = [(d, -55 - 10 * true_n * math.log10(d)) for d in (2, 3, 5, 8, 11)]
    n, a, r2 = fit_exponent(pairs)
    assert n == pytest.approx(true_n, abs=1e-6) and a == pytest.approx(-55, abs=1e-6) and r2 == pytest.approx(1.0)
    rng = random.Random(2)
    noisy = [(d, r + rng.gauss(0, 3)) for d, r in pairs * 4]
    n2, _, r2n = fit_exponent(noisy)
    assert n2 == pytest.approx(true_n, abs=0.7) and 0.5 < r2n < 1.0


def test_fit_exponent_needs_enough_pairs():
    with pytest.raises(ValueError):
        fit_exponent([(3, -60), (5, -65)])
    with pytest.raises(ValueError):
        fit_exponent([(3, -60), (3, -61), (3, -59)])


# ---------------------------------------------------------------- fingerprint kNN
def test_knn_locates_in_rssi_space():
    pts = [{"x": x, "y": y, "vector": {"a": -50 - 5 * x, "b": -80 + 5 * x}} for x, y in [(0, 0), (2, 0), (4, 0), (6, 0)]]
    assert knn_locate({"a": -60, "b": -70}, pts, k=1) == (2.0, 0.0)
    x, y = knn_locate({"a": -65, "b": -65}, pts, k=2)
    assert 2.0 < x < 4.0 and y == 0.0
    assert knn_locate({"a": -60}, [], 3) is None
    # a node that heard nothing counts as -100 dBm
    assert knn_locate({"a": -50}, pts, k=1) == (0.0, 0.0)


def test_evaluate_leave_one_out_compares_both_methods():
    nodes = {f"n{i}": p for i, p in enumerate(LAYOUTS["corners"])}
    pts = []
    for x in (2, 5, 8, 10):
        for y in (2, 4, 6):
            pts.append({"x": x, "y": y, "vector": {n: round(MODEL.rssi(math.hypot(x - nx, y - ny)))
                                                   for n, (nx, ny) in nodes.items()}})
    r = evaluate(pts, nodes, MODEL, 12, 8, 3, 4, k=3)
    assert r["points"] == 12
    assert r["wls"]["mean_error_m"] < 0.5 and r["wls"]["zone_accuracy"] >= 0.9  # the model is exact here
    assert 0 < r["fingerprint"]["mean_error_m"] < 3 and r["fingerprint"]["n"] == 12


# ---------------------------------------------------------------- engine
@pytest.fixture
def cfg(tmp_path):
    c = copy.deepcopy(DEFAULTS)
    c["database"]["path"] = str(tmp_path / "l.db")
    c["nodes"] = default_nodes(12, 8)
    c["web"]["secret_key"] = "x"
    return c


@pytest.fixture
def engine(cfg):
    e = Engine(Database(cfg["database"]["path"]), cfg)
    e.events = []
    e.emit = lambda ev, data: e.events.append((ev, data))
    return e


def feed(engine, mac, at, t, seq, name=None, skip=(), n=5, ticks=3):
    for node in engine.node_list():
        if node["id"] in skip:
            continue
        d = math.hypot(at[0] - node["x"], at[1] - node["y"])
        item = {"mac": mac, "rssi": round(MODEL.rssi(d)), "n": n, "addr_type": "random"}
        if name:
            item["name"] = name
        engine.handle_scan(node["id"], {"seq": seq, "devices": [item]}, ts=t)
    for k in range(ticks):
        engine.tick(now=t + k)


def test_stale_link_is_not_used(engine):
    mac = "aa:bb:cc:dd:ee:01"
    feed(engine, mac, (4, 3), 1000.0, 1, skip=("node-4",), ticks=1)
    feed(engine, mac, (4, 3), 1005.0, 2, ticks=1)
    assert len(engine.device_list(1005.0)[0]["position"]["used"]) == 4
    feed(engine, mac, (4, 3), 1030.0, 3, skip=("node-4",), ticks=1)  # node-4 last heard 25 s ago > stale_s
    pos = engine.device_list(1030.0)[0]["position"]
    assert "node-4" not in pos["used"] and len(pos["used"]) == 3


def test_two_fresh_nodes_give_an_approximate_zone(engine):
    feed(engine, "aa:bb:cc:dd:ee:02", (2, 2), 1000.0, 1, skip=("node-3", "node-4"), ticks=1)
    d = engine.device_list(1000.0)[0]
    assert d["position"]["approximate"] and d["zone"] == "Row 1, Col 1"  # zone of the strongest node (front left)


def test_engine_gives_zone_and_smooths(engine):
    mac = "aa:bb:cc:dd:ee:03"
    for i in range(8):
        feed(engine, mac, (10, 6.5), 1000.0 + 3 * i, i + 1)
    d = engine.device_list(1021.0)[0]
    assert d["zone"] == "Row 3, Col 4"
    assert d["position"]["x"] == pytest.approx(10, abs=0.8) and d["position"]["y"] == pytest.approx(6.5, abs=0.8)
    assert engine.db.one("SELECT zone FROM devices WHERE mac=?", (mac,))["zone"] == "Row 3, Col 4"


def test_alert_and_export_carry_the_zone(engine):
    bud = SimDevice("d4:3a:2c:11:22:01", "Galaxy Buds2", 4.5, 4.0, ["184e"], appearance=0x0941)
    sim = Simulator(engine.node_list(), [bud], 12, 8, noise_db=2, seed=1)
    t = 1000.0
    for i in range(12):
        sim.seq += 1
        for node in engine.node_list():
            engine.handle_scan(node["id"], sim.batch(node, 10), ts=t)
        for k in range(3):
            engine.tick(now=t + k)
        t += 3
    a = [d for ev, d in engine.events if ev == "alert"]
    assert len(a) == 1 and a[0]["zone"] == "Row 2, Col 2"
    assert "zone Row 2, Col 2" in a[0]["reason"]


def test_zone_grid_of_a_hall_is_configurable(engine):
    h = engine.update_hall_params(engine.hall["id"], zone_rows=4, zone_cols=6)
    assert (engine.room["zone_rows"], engine.room["zone_cols"]) == (4, 6) and h["zone_rows"] == 4
    with pytest.raises(ValueError):
        engine.update_hall_params(engine.hall["id"], zone_rows=99)
    with pytest.raises(ValueError):
        engine.update_hall_params(engine.hall["id"], method="magic")
    assert engine.update_hall_params(engine.hall["id"], zone_rows="")["zone_rows"] == 4  # empty = keep


# ---------------------------------------------------------------- MAC randomization
def test_same_device_features():
    assert same_device({"name": "Buds"}, {"name": "Buds"})
    assert not same_device({"name": "Buds"}, {"name": "Phone"})
    assert same_device({"company_id": 76, "mfg_type": 7}, {"company_id": 76, "mfg_type": 7, "name": None})
    assert not same_device({"company_id": 76, "mfg_type": 7}, {"company_id": 76, "mfg_type": 16})
    assert not same_device({}, {})  # nothing to compare: do not guess
    assert not same_device({"name": "A"}, {"company_id": 76})


def test_rotated_mac_continues_the_track_and_does_not_alert_twice(engine):
    old, new = "d4:3a:2c:11:22:01", "d4:3a:2c:99:88:77"
    t = 1000.0
    for i in range(10):  # the old MAC is seen for 30 s and raises its alert
        feed(engine, old, (4, 3), t, i + 1, name="Galaxy Buds2")
        t += 3
    alerts = [d for ev, d in engine.events if ev == "alert"]
    assert len(alerts) == 1 and alerts[0]["mac"] == old
    first_seen = engine.devices[old].first_seen
    for i in range(10, 20):  # it rotates its MAC: the new one appears where the old one went silent
        feed(engine, new, (4, 3), t, i + 1, name="Galaxy Buds2")
        t += 3
    assert old not in engine.devices and engine.devices[new].track == old
    assert engine.devices[new].first_seen == first_seen
    assert len([d for ev, d in engine.events if ev == "alert"]) == 1  # location + persistence, not MAC identity


def test_different_zone_or_features_are_not_stitched(engine):
    feed(engine, "d4:3a:2c:11:22:01", (2, 2), 1000.0, 1, name="Galaxy Buds2")
    feed(engine, "d4:3a:2c:11:22:02", (10, 6.5), 1004.0, 2, name="Galaxy Buds2")  # same name, other zone
    feed(engine, "d4:3a:2c:11:22:03", (2, 2), 1004.0, 2, name="Redmi Note 12")  # same zone, other name
    assert len(engine.devices) == 3 and all(d.track == d.mac for d in engine.devices.values())


# ---------------------------------------------------------------- beacons and auto-calibration
def test_simulator_batches_have_median_count_and_beacons():
    nodes = default_nodes(12, 8)
    sim = Simulator(nodes, [SimDevice("aa:bb:cc:dd:ee:09", "X", 6, 4, [])], 12, 8, seed=4)
    b = sim.batch(nodes[0], 10)
    d = b["devices"][0]
    assert 1 <= d["n"] <= 7 and d["max"] >= d["rssi"]
    assert {x["id"] for x in b["beacons"]} <= {"node-2", "node-3", "node-4"} and len(b["beacons"]) >= 2
    assert all(-100 <= x["rssi"] <= -20 for x in b["beacons"])


def run_beacons(engine, true_n, rounds=30, seed=2, bias=2.0):
    engine.update_settings({"node_min_rssi": -100})
    for node in engine.node_list():  # the nodes' own BLE addresses, as sent in their heartbeats
        engine.handle_status(node["id"], {"ble_mac": f"10:00:00:00:00:{node['id'][-1].zfill(2)}"})
    sim = Simulator(engine.node_list(), [], 12, 8, model=PathLossModel(-60, true_n), noise_db=3, seed=seed,
                    bias_db=bias, beacon_offset_db=0.0, min_rssi=-100)
    for i in range(rounds):
        sim.seq += 1
        for node in engine.node_list():
            batch = sim.batch(node, 100)
            for b in batch["beacons"]:
                b["mac"] = f"10:00:00:00:00:{b['id'][-1].zfill(2)}"
            engine.handle_scan(node["id"], batch, ts=1000.0 + 3 * i)
    return 1000.0 + 3 * rounds


def test_auto_calibrate_n_from_beacons(engine):
    now = run_beacons(engine, true_n=3.2)
    r = engine.auto_calibrate_n(now=now)
    assert r["n"] == pytest.approx(3.2, abs=0.6) and r["r2"] > 0.5 and 6 <= r["pairs"] <= 12
    assert engine.hall["path_loss_n"] == r["n"] and engine.hall["rssi_at_1m"] == -60.0  # P0 untouched
    assert engine.model.n == r["n"]


def test_auto_calibrate_refuses_bad_data(engine):
    with pytest.raises(ValueError, match="3 or more"):
        engine.auto_calibrate_n(now=1.0)  # no beacons yet
    now = run_beacons(engine, true_n=3.0, rounds=10, bias=25.0)  # shadowing drowns the distance trend
    with pytest.raises(ValueError, match="Not saved"):
        engine.auto_calibrate_n(now=now)
    assert engine.hall["path_loss_n"] == 2.5


def test_beacons_are_dropped_after_a_hall_switch(engine):
    run_beacons(engine, 2.5, rounds=3)
    assert engine.beacons
    b = engine.create_hall("B", 10, 10, -60, 2.5)
    engine.set_active_hall(b["id"], end_session=True)
    assert not engine.beacons


# ---------------------------------------------------------------- fingerprint method in the engine
def survey(engine, spots):
    t = 5000.0
    for i, (x, y) in enumerate(spots):
        for node in engine.node_list():
            d = math.hypot(x - node["x"], y - node["y"])
            engine.handle_scan(node["id"], {"seq": i, "devices": [{"mac": "aa:bb:cc:00:00:01", "rssi": round(MODEL.rssi(d))}]},
                               ts=t + i)
        engine.db.execute("UPDATE readings SET ts=ts - 5000 + ?", (__import__("time").time(),))
        engine.record_fingerprint("aa:bb:cc:00:00:01", x, y, seconds=60)
        engine.db.execute("DELETE FROM readings")


def test_survey_records_vectors_with_missing_nodes_and_checks_the_point(engine):
    with pytest.raises(ValueError, match="inside the hall"):
        engine.record_fingerprint("aa:bb:cc:00:00:01", 50, 1)
    with pytest.raises(ValueError, match="No readings"):
        engine.record_fingerprint("aa:bb:cc:00:00:01", 1, 1)
    survey(engine, [(2, 2)])
    p = engine.fingerprints[0]
    assert set(p["vector"]) == {"node-1", "node-2", "node-3", "node-4"} and (p["x"], p["y"]) == (2, 2)
    engine.delete_fingerprints(p["id"])
    assert engine.fingerprints == []


def test_fingerprint_method_positions_a_device_from_the_survey(engine):
    survey(engine, [(x, y) for x in (2, 5, 8, 10) for y in (2, 4, 6)])
    assert engine.evaluate_methods()["points"] == 12
    engine.update_hall_params(engine.hall["id"], method="fingerprint", knn_k=3)
    for i in range(4):
        feed(engine, "aa:bb:cc:dd:ee:07", (5, 4), 9000.0 + 3 * i, i + 1)
    pos = engine.device_list(9010.0)[0]["position"]
    assert pos["method"] == "fingerprint"
    assert math.dist((pos["x"], pos["y"]), (5, 4)) < 1.5
    # a hall without survey points falls back to WLS
    engine.delete_fingerprints()
    feed(engine, "aa:bb:cc:dd:ee:08", (5, 4), 9100.0, 9)
    assert [d for d in engine.device_list(9100.0) if d["mac"].endswith("08")][0]["position"]["method"] == "trilateration"


# ---------------------------------------------------------------- migration of the localization columns
def test_localization_columns_are_added_to_a_halls_database_twice_safely(tmp_path):
    path = str(tmp_path / "m.db")
    db = Database(path)
    db.migrate_halls({"name": "Old Hall", "width": 9.0, "height": 10.0, "rssi_at_1m": -57.0, "path_loss_n": 2.9})
    db.execute("INSERT INTO alerts(session_id, mac, created_at, severity) VALUES (1, 'aa', 1, 'high')")
    db.conn.close()
    raw = sqlite3.connect(path)  # make it look like the previous release: no localization columns
    for col in ("method", "outlier_ratio", "pos_q", "pos_r", "zone_rows", "zone_cols", "zone_margin_m",
                "zone_confirm", "knn_k"):
        raw.execute(f"ALTER TABLE halls DROP COLUMN {col}")
    raw.execute("ALTER TABLE alerts DROP COLUMN zone")
    raw.execute("ALTER TABLE devices DROP COLUMN zone")
    raw.execute("DROP TABLE fingerprints")
    raw.commit()
    raw.close()
    for _ in range(2):  # twice
        h = Database(path).active_hall()
        assert (h["name"], h["width"], h["rssi_at_1m"], h["path_loss_n"]) == ("Old Hall", 9.0, -57.0, 2.9)
        assert (h["method"], h["outlier_ratio"], h["pos_q"], h["pos_r"], h["zone_rows"], h["zone_margin_m"],
                h["zone_confirm"], h["knn_k"]) == ("wls", 3.0, 0.3, 1.0, 0, 0.5, 3, 3)
    db = Database(path)
    assert db.one("SELECT zone FROM alerts")["zone"] is None  # existing alert kept
    assert db.fingerprints(h["id"]) == []


# ---------------------------------------------------------------- security: spoofed beacons, whitelist
def test_forged_beacon_is_ignored_and_the_forger_stays_visible(engine):
    engine.handle_status("node-2", {"ble_mac": "10:00:00:00:00:02"})
    forged = {"id": "node-2", "mac": "de:ad:be:ef:00:01", "rssi": -50, "n": 3}
    real = {"id": "node-2", "mac": "10:00:00:00:00:02", "rssi": -60, "n": 3}
    engine.handle_scan("node-1", {"seq": 1, "devices": [{"mac": "de:ad:be:ef:00:01", "rssi": -50}],
                                  "beacons": [forged, real]}, ts=1.0)
    assert len(engine.beacons[("node-1", "node-2")]) == 1  # only the real one
    assert "de:ad:be:ef:00:01" in engine.devices  # the forger is a normal device, so it can still alert
    engine.handle_scan("node-1", {"seq": 2, "devices": [{"mac": "10:00:00:00:00:02", "rssi": -60}]}, ts=2.0)
    assert "10:00:00:00:00:02" not in engine.devices  # a real node beacon is not a student's device


def test_whitelist_is_not_inherited_by_a_rotated_mac(engine):
    old, new = "d4:3a:2c:11:22:01", "d4:3a:2c:99:88:77"
    engine.add_whitelist(old, "invigilator earbuds")
    t = 1000.0
    for i in range(4):
        feed(engine, old, (4, 3), t, i + 1, name="Galaxy Buds2")
        t += 3
    for i in range(4, 14):
        feed(engine, new, (4, 3), t, i + 1, name="Galaxy Buds2")
        t += 3
    assert engine.devices[new].track == old  # stitched...
    d = [x for x in engine.device_list(t) if x["mac"] == new][0]
    assert not d["whitelisted"] and d["suspicious"]  # ...but not trusted
