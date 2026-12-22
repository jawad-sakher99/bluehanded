import copy
import csv
import io
import re
import sqlite3

import pytest

from bluehanded.config import DEFAULTS
from bluehanded.db import Database
from bluehanded.engine import Engine, SessionRunning
from bluehanded.rssi import PathLossModel
from bluehanded.simulator import default_nodes
from bluehanded.web import create_app, create_user, socketio

# The tables of a database made before halls existed (main at c02bd49), with real-looking data.
OLD_DDL = """
CREATE TABLE sessions (id INTEGER PRIMARY KEY, name TEXT NOT NULL, room TEXT,
                       started_at REAL NOT NULL, ended_at REAL);
CREATE TABLE nodes (id TEXT PRIMARY KEY, label TEXT, x REAL NOT NULL DEFAULT 0, y REAL NOT NULL DEFAULT 0,
                    enabled INTEGER NOT NULL DEFAULT 1, last_seen REAL, ip TEXT, wifi_rssi INTEGER,
                    uptime_s INTEGER, firmware TEXT, online INTEGER NOT NULL DEFAULT 0);
CREATE TABLE calibration_points (id INTEGER PRIMARY KEY, created_at REAL NOT NULL, node_id TEXT NOT NULL,
                    mac TEXT NOT NULL, distance REAL NOT NULL, mean_rssi REAL NOT NULL, samples INTEGER NOT NULL);
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def make_cfg(tmp_path):
    c = copy.deepcopy(DEFAULTS)
    c["database"]["path"] = str(tmp_path / "h.db")
    c["nodes"] = default_nodes(12, 8)
    c["web"]["secret_key"] = "x"
    return c


@pytest.fixture
def cfg(tmp_path):
    return make_cfg(tmp_path)


@pytest.fixture
def engine(cfg):
    e = Engine(Database(cfg["database"]["path"]), cfg)
    e.events = []
    e.emit = lambda ev, data: e.events.append((ev, data))
    return e


def hall_b(engine, **kw):
    args = dict(name="Hall B", width=20, height=6, rssi_at_1m=-50, path_loss_n=2.0)
    args.update(kw)
    return engine.create_hall(*args.values())


# ---------------------------------------------------------------- first start / CRUD
def test_fresh_database_gets_one_active_hall_from_config(engine, cfg):
    halls = engine.hall_list()
    assert len(halls) == 1 and halls[0]["active"] == 1
    assert (halls[0]["name"], halls[0]["width"], halls[0]["height"]) == ("Exam Hall", 12.0, 8.0)
    assert engine.room["name"] == "Exam Hall" and (engine.room["width"], engine.room["height"]) == (12.0, 8.0)
    assert (engine.room["zone_rows"], engine.room["zone_cols"]) == (3, 4)  # automatic cells of about 3 m
    assert engine.session["hall_id"] == halls[0]["id"]
    assert set(engine.nodes) == {"node-1", "node-2", "node-3", "node-4"}


def test_hall_crud(engine):
    b = hall_b(engine)
    assert b["name"] == "Hall B" and not b["active"]
    renamed = engine.update_hall(b["id"], "  Hall   Beta ", 21, 7, -55, 3)
    assert renamed["name"] == "Hall Beta" and renamed["width"] == 21 and renamed["path_loss_n"] == 3
    with pytest.raises(ValueError, match="already exists"):
        hall_b(engine, name="Exam Hall")
    for bad in [dict(name=""), dict(width=0), dict(height="abc"), dict(rssi_at_1m=5),
                dict(path_loss_n=float("nan")), dict(name="x" * 65)]:
        with pytest.raises(ValueError):
            hall_b(engine, **{"name": "Other", **bad})
    engine.delete_hall(b["id"])
    assert [h["name"] for h in engine.hall_list()] == ["Exam Hall"]


def test_delete_rules(engine):
    active = engine.hall["id"]
    with pytest.raises(ValueError, match="active hall"):
        engine.delete_hall(active)
    b = hall_b(engine)
    engine.handle_scan("node-1", {"devices": [{"mac": "aa:bb:cc:dd:ee:07", "rssi": -60}]})
    engine.set_active_hall(b["id"], end_session=True)
    # Exam Hall has an ended session now, so it cannot be deleted even though it is inactive.
    with pytest.raises(ValueError, match="sessions"):
        engine.delete_hall(active)
    with pytest.raises(ValueError, match="not found"):
        engine.delete_hall(999)


def test_delete_removes_nodes_and_calibration_of_that_hall(engine):
    b = hall_b(engine)
    engine.set_active_hall(b["id"])  # empty session: moves along, Exam Hall keeps no sessions
    engine.upsert_node("node-1", "A", 1, 1, True)
    engine.db.execute("INSERT INTO calibration_points(created_at,node_id,mac,distance,mean_rssi,samples,hall_id)"
                      " VALUES (1,'node-1','aa',1,-60,3,?)", (b["id"],))
    engine.set_active_hall(1)  # the empty session moves back, so Hall B has none
    engine.delete_hall(b["id"])
    assert engine.db.query("SELECT * FROM hall_nodes WHERE hall_id=?", (b["id"],)) == []
    assert engine.db.query("SELECT * FROM calibration_points WHERE hall_id=?", (b["id"],)) == []


# ---------------------------------------------------------------- switching + engine
def test_switch_reloads_nodes_model_and_size_without_restart(engine):
    b = hall_b(engine)
    engine.set_active_hall(b["id"])
    assert (engine.room["name"], engine.room["width"], engine.room["height"]) == ("Hall B", 20.0, 6.0)
    assert (engine.room["zone_rows"], engine.room["zone_cols"]) == (2, 7)
    assert engine.settings["rssi_at_1m"] == -50 and engine.settings["path_loss_n"] == 2.0
    # Boards are known but not placed in the new hall yet.
    assert all(not n["enabled"] and n["x"] == 0 for n in engine.nodes.values())
    engine.upsert_node("node-1", "Corner", 5, 3, True)
    assert engine.nodes["node-1"]["x"] == 5
    engine.set_active_hall(1)
    assert engine.nodes["node-1"]["x"] == 0 and engine.nodes["node-1"]["enabled"] == 1  # Exam Hall's own
    assert engine.model == PathLossModel(-60.0, 2.5)
    snap = engine.snapshot()
    assert snap["room"]["name"] == "Exam Hall" and snap["hall_id"] == 1
    assert sum(1 for ev, _ in engine.events if ev == "snapshot") >= 2  # dashboard redraws


def test_only_one_hall_is_active(engine):
    b = hall_b(engine)
    engine.set_active_hall(b["id"])
    assert [h["id"] for h in engine.hall_list() if h["active"]] == [b["id"]]
    assert engine.db.active_hall()["id"] == b["id"]


def test_engine_uses_active_hall_model_and_positions(engine):
    b = hall_b(engine)
    engine.set_active_hall(b["id"])
    for i, (x, y) in enumerate([(0, 0), (20, 0), (0, 6), (20, 6)], start=1):
        engine.upsert_node(f"node-{i}", f"N{i}", x, y, True)
    model, spot = PathLossModel(-50, 2.0), (14.0, 2.0)  # Hall B's model, not Exam Hall's
    t = 1000.0
    for _ in range(6):
        for i, (x, y) in enumerate([(0, 0), (20, 0), (0, 6), (20, 6)], start=1):
            d = ((x - spot[0]) ** 2 + (y - spot[1]) ** 2) ** 0.5
            engine.handle_scan(f"node-{i}", {"devices": [{"mac": "aa:bb:cc:dd:ee:01",
                                                          "rssi": round(model.rssi(d))}]}, ts=t)
        engine.tick(now=t)
        t += 1
    pos = engine.device_list(t)[0]["position"]
    assert abs(pos["x"] - spot[0]) < 1.5 and abs(pos["y"] - spot[1]) < 1.5
    assert pos["x"] <= 20 and engine.heatmap()["cols"] == 40  # 20 m / 0.5 m cells


def test_same_rssi_gives_different_distance_per_hall(engine):
    def distance():
        engine.handle_scan("node-1", {"devices": [{"mac": "aa:bb:cc:dd:ee:02", "rssi": -70}]}, ts=5.0)
        return engine.devices["aa:bb:cc:dd:ee:02"].links["node-1"].distance
    a = distance()
    b = hall_b(engine)
    engine.set_active_hall(b["id"], end_session=True)
    assert a == pytest.approx(10 ** (10 / 25)) and distance() == pytest.approx(10.0)


def test_calibration_saves_to_active_hall_only(engine):
    b = hall_b(engine)
    engine.set_active_hall(b["id"])
    for d, node in [(1, "node-1"), (2, "node-1"), (4, "node-2")]:
        engine.handle_scan(node, {"devices": [{"mac": "aa:bb:cc:dd:ee:03", "rssi": -50 - int(10 * d / 2)}]})
        engine.calibration_sample(node, "aa:bb:cc:dd:ee:03", d)
    assert len(engine.calibration_points()) == 3
    engine.set_hall_model(-48.5, 3.1)
    assert engine.hall["rssi_at_1m"] == -48.5 and engine.model.n == 3.1
    engine.set_active_hall(1, end_session=True)
    assert engine.calibration_points() == [] and engine.model == PathLossModel(-60.0, 2.5)
    assert engine.db.get_hall(b["id"])["path_loss_n"] == 3.1


def test_global_update_cannot_change_calibration(engine):
    engine.update_settings({"rssi_at_1m": "-10", "path_loss_n": "5", "proximity_m": "2"})
    assert engine.model == PathLossModel(-60.0, 2.5) and engine.settings["proximity_m"] == 2.0


# ---------------------------------------------------------------- sessions
def test_switch_blocked_while_session_has_data(engine):
    b = hall_b(engine)
    engine.handle_scan("node-1", {"devices": [{"mac": "aa:bb:cc:dd:ee:04", "rssi": -60}]})
    sid = engine.session["id"]
    with pytest.raises(SessionRunning, match="running"):
        engine.set_active_hall(b["id"])
    assert engine.hall["name"] == "Exam Hall" and engine.session["id"] == sid and engine.devices
    engine.set_active_hall(b["id"], end_session=True)
    old = engine.db.one("SELECT * FROM sessions WHERE id=?", (sid,))
    assert old["ended_at"] is not None and old["hall_id"] == 1
    assert engine.session["id"] != sid and engine.session["hall_id"] == b["id"]
    assert engine.session["room"] == "Hall B" and not engine.devices


def test_empty_session_moves_with_the_switch(engine):
    b = hall_b(engine)
    sid = engine.session["id"]
    engine.set_active_hall(b["id"])
    assert engine.session["id"] == sid and engine.session["hall_id"] == b["id"]
    assert engine.db.one("SELECT COUNT(*) AS c FROM sessions")["c"] == 1


def test_new_session_records_active_hall(engine):
    b = hall_b(engine)
    engine.set_active_hall(b["id"])
    s = engine.new_session("Midterm")
    assert s["hall_id"] == b["id"] and s["room"] == "Hall B"


# ---------------------------------------------------------------- migration
def make_old_db(path):
    c = sqlite3.connect(path)
    c.executescript(OLD_DDL)
    c.execute("INSERT INTO sessions(id,name,room,started_at,ended_at) VALUES (1,'Old exam','Exam Hall',100,200)")
    c.execute("INSERT INTO sessions(id,name,room,started_at) VALUES (2,'Running','Exam Hall',300)")
    for i, (x, y, en) in enumerate([(0, 0, 1), (9, 0, 1), (0, 10, 1), (9, 10, 0)], start=1):
        c.execute("INSERT INTO nodes(id,label,x,y,enabled,online) VALUES (?,?,?,?,?,1)", (f"node-{i}", f"N{i}", x, y, en))
    c.execute("INSERT INTO calibration_points(created_at,node_id,mac,distance,mean_rssi,samples) "
              "VALUES (1,'node-1','aa:bb:cc:dd:ee:ff',2,-66,10)")
    c.execute("INSERT INTO settings VALUES ('rssi_at_1m','-57.5'), ('path_loss_n','2.9'), ('proximity_m','2.5')")
    c.commit()
    c.close()


def test_migration_of_old_database_keeps_everything(tmp_path):
    cfg = make_cfg(tmp_path)
    cfg["room"] = {"name": "Main Hall", "width": 9.0, "height": 10.0}
    cfg["nodes"] = []
    make_old_db(cfg["database"]["path"])
    e = Engine(Database(cfg["database"]["path"]), cfg)
    hall = e.hall
    assert (hall["name"], hall["width"], hall["height"], hall["active"]) == ("Main Hall", 9.0, 10.0, 1)
    assert (hall["rssi_at_1m"], hall["path_loss_n"]) == (-57.5, 2.9)  # the calibrated values win over config
    assert e.settings["proximity_m"] == 2.5
    assert {n["id"]: (n["x"], n["y"], n["enabled"]) for n in e.node_list()} == {
        "node-1": (0, 0, 1), "node-2": (9, 0, 1), "node-3": (0, 10, 1), "node-4": (9, 10, 0)}
    assert [r["hall_id"] for r in e.db.query("SELECT hall_id FROM sessions ORDER BY id")] == [hall["id"]] * 2
    assert e.db.one("SELECT hall_id FROM calibration_points")["hall_id"] == hall["id"]
    assert e.session["id"] == 2 and len(e.calibration_points()) == 1


def test_migration_runs_twice_without_changes(tmp_path):
    cfg = make_cfg(tmp_path)
    make_old_db(cfg["database"]["path"])
    Engine(Database(cfg["database"]["path"]), cfg)
    db = Database(cfg["database"]["path"])  # second start; must not fail or duplicate anything
    e = Engine(db, cfg)
    assert len(e.hall_list()) == 1
    assert db.one("SELECT COUNT(*) AS c FROM hall_nodes")["c"] == 4
    assert db.one("SELECT COUNT(*) AS c FROM sessions")["c"] == 2
    cols = [r["name"] for r in db.query("PRAGMA table_info(sessions)")]
    assert cols.count("hall_id") == 1


def test_config_nodes_do_not_override_existing_hall_nodes(tmp_path):
    cfg = make_cfg(tmp_path)  # config lists 4 nodes at the corners of 12 x 8
    make_old_db(cfg["database"]["path"])
    e = Engine(Database(cfg["database"]["path"]), cfg)
    assert e.nodes["node-2"]["x"] == 9  # the database position, not the config's 12


# ---------------------------------------------------------------- web
@pytest.fixture
def app(cfg):
    engine = Engine(Database(cfg["database"]["path"]), cfg)
    create_user(engine.db, "admin", "adminpass123", "admin")
    create_user(engine.db, "proc", "procpass123", "proctor")
    app = create_app(engine, cfg)
    socketio.init_app(app, async_mode="threading")
    app.engine = engine
    return app


def login(app, user="admin", pw="adminpass123"):
    c = app.test_client()
    c.post("/login", data={"username": user, "password": pw})
    html = c.get("/").get_data(as_text=True)
    return c, re.search(r'name="csrf-token" content="([0-9a-f]+)"', html).group(1)


def post(c, tok, url, **data):
    return c.post(url, data={"csrf": tok, **data}, follow_redirects=True)


def test_halls_routes_need_admin_and_csrf(app):
    c = app.test_client()
    assert c.post("/admin/halls", data={}).status_code in (302, 400)
    pc, ptok = login(app, "proc", "procpass123")
    assert pc.post("/admin/halls", data={"csrf": ptok, "action": "create"}).status_code == 403
    ac, atok = login(app)
    assert ac.post("/admin/halls", data={"action": "create", "name": "X"}).status_code == 400
    assert len(app.engine.hall_list()) == 1


def test_admin_hall_flow(app):
    c, tok = login(app)
    r = post(c, tok, "/admin/halls", action="create", name="Hall B", width="20", height="6",
             rssi_at_1m="-50", path_loss_n="2")
    assert b"Hall &#39;Hall B&#39; created" in r.data
    b = next(h for h in app.engine.hall_list() if h["name"] == "Hall B")
    r = post(c, tok, "/admin/halls", action="save", id=b["id"], name="Hall Bee", width="21", height="6",
             rssi_at_1m="-50", path_loss_n="2")
    assert app.engine.db.get_hall(b["id"])["name"] == "Hall Bee"
    r = post(c, tok, "/admin/halls", action="activate", id=b["id"])
    assert b"now active" in r.data and app.engine.hall["id"] == b["id"]
    assert c.get("/api/state").get_json()["room"]["width"] == 21
    assert b"Hall Bee" in c.get("/").data
    r = post(c, tok, "/admin/halls", action="create", name="Hall B", width="x", height="6",
             rssi_at_1m="-50", path_loss_n="2")
    assert b"Width (m) must be a number" in r.data
    r = post(c, tok, "/admin/halls", action="activate", id=1)  # empty session moves, allowed
    assert app.engine.hall["id"] == 1


def test_web_switch_blocked_during_session_then_allowed_with_end(app):
    c, tok = login(app)
    eng = app.engine
    b = hall_b(eng)
    eng.handle_scan("node-1", {"devices": [{"mac": "aa:bb:cc:dd:ee:05", "rssi": -60}]})
    r = post(c, tok, "/admin/halls", action="activate", id=b["id"])
    assert b"is running" in r.data and eng.hall["id"] == 1
    r = post(c, tok, "/admin/halls", action="activate", id=b["id"], end_session="1")
    assert eng.hall["id"] == b["id"]


def test_calibration_form_targets_active_hall(app):
    c, tok = login(app)
    eng = app.engine
    b = hall_b(eng)
    post(c, tok, "/admin/halls", action="activate", id=b["id"])
    for d, rssi in [(1, -50), (2, -56), (4, -62), (8, -68)]:
        eng.db.execute("INSERT INTO calibration_points(created_at,node_id,mac,distance,mean_rssi,samples,hall_id)"
                       " VALUES (1,'node-1','aa',?,?,5,?)", (d, rssi, b["id"]))
    eng.db.execute("INSERT INTO calibration_points(created_at,node_id,mac,distance,mean_rssi,samples,hall_id)"
                   " VALUES (1,'node-1','aa',1,-90,5,1)")
    r = post(c, tok, "/admin/calibration", action="fit")
    assert b"Calibrated hall" in r.data
    assert eng.db.get_hall(b["id"])["rssi_at_1m"] == pytest.approx(-50, abs=0.5)
    assert eng.db.get_hall(b["id"])["path_loss_n"] == pytest.approx(2.0, abs=0.1)
    assert eng.db.get_hall(1)["rssi_at_1m"] == -60.0
    post(c, tok, "/admin/calibration", action="clear")
    assert eng.db.one("SELECT COUNT(*) AS c FROM calibration_points")["c"] == 1  # Exam Hall's point stays


def test_hall_names_are_escaped_everywhere(app):
    c, tok = login(app)
    evil = "<script>alert(1)</script>"
    hall_b(app.engine, name=evil)
    page = c.get("/admin").get_data(as_text=True)
    assert evil not in page and "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    h = next(h for h in app.engine.hall_list() if h["name"] == evil)
    r = post(c, tok, "/admin/halls", action="activate", id=h["id"])
    assert evil not in r.get_data(as_text=True)
    assert evil not in c.get("/").get_data(as_text=True)
    # The name is placed in data-confirm attributes, never inside inline JS strings.
    assert "confirm('Switch" not in page and "confirm('Delete hall" not in page


def test_export_shows_hall_and_is_formula_safe(app):
    c, tok = login(app)
    eng = app.engine
    b = hall_b(eng, name="=HYPERLINK(\"http://x\")")
    post(c, tok, "/admin/halls", action="activate", id=b["id"])
    sid = eng.session["id"]
    eng.db.execute("INSERT INTO alerts(session_id,mac,name,created_at,reason,severity,note) VALUES (?,?,?,?,?,?,?)",
                   (sid, "aa:bb:cc:dd:ee:06", "@evil", 1.0, "+cmd", "high", "-2+3"))
    rows = list(csv.reader(io.StringIO(c.get(f"/admin/export/{sid}.csv").get_data(as_text=True))))
    assert rows[0][2:4] == ["Hall", "'=HYPERLINK(\"http://x\")"]
    alert = next(r for r in rows if r and r[2] == "aa:bb:cc:dd:ee:06")
    assert alert[3] == "'@evil" and alert[5] == "'+cmd" and alert[-1] == "'-2+3"
    assert alert[8] == "" and alert[6] == ""  # empty numeric cells stay empty
    js = c.get(f"/admin/export/{sid}.json").get_json()
    assert js["session"]["hall"] == b["name"] and js["session"]["hall_id"] == b["id"]
    assert b"Hall" in c.get("/admin").data


# ---------------------------------------------------------------- localization routes
def test_localization_settings_form(app):
    c, tok = login(app)
    r = post(c, tok, "/admin/halls", action="params", id=app.engine.hall["id"], method="wls", zone_rows="4",
             zone_cols="5", outlier_ratio="2.5", pos_q="0.4", pos_r="1.5", zone_margin_m="0.6", zone_confirm="4",
             knn_k="5")
    assert b"Localization settings" in r.data
    h = app.engine.hall
    assert (h["zone_rows"], h["zone_cols"], h["outlier_ratio"], h["zone_confirm"], h["knn_k"]) == (4, 5, 2.5, 4, 5)
    assert c.get("/api/state").get_json()["room"]["zone_cols"] == 5
    r = post(c, tok, "/admin/halls", action="params", id=h["id"], zone_rows="500")
    assert b"zone_rows must be a number" in r.data and app.engine.hall["zone_rows"] == 4
    r = post(c, tok, "/admin/halls", action="params", id=h["id"], method="magic")
    assert b"must be one of" in r.data


def test_localization_routes_are_admin_only_and_need_csrf(app):
    pc, ptok = login(app, "proc", "procpass123")
    for url, data in [("/admin/halls", {"action": "autocal", "id": 1}), ("/admin/survey", {"action": "clear"})]:
        assert pc.post(url, data={"csrf": ptok, **data}).status_code == 403
    assert pc.get("/admin/survey").status_code == 403
    ac, atok = login(app)
    assert ac.post("/admin/survey", data={"action": "clear"}).status_code == 400
    assert ac.post("/admin/halls", data={"action": "autocal", "id": 1}).status_code == 400


def test_auto_calibrate_button_reports_numbers_or_why_not(app):
    c, tok = login(app)
    r = post(c, tok, "/admin/halls", action="autocal", id=app.engine.hall["id"])
    assert b"3 or more node pairs" in r.data and app.engine.hall["path_loss_n"] == 2.5
    eng = app.engine
    eng.update_settings({"node_min_rssi": -100})
    for node in eng.node_list():
        eng.handle_status(node["id"], {"ble_mac": f"10:00:00:00:00:0{node['id'][-1]}"})
    model = PathLossModel(-60, 3.0)
    for i in range(20):
        for rx in eng.node_list():
            beacons = [{"id": tx["id"], "mac": f"10:00:00:00:00:0{tx['id'][-1]}", "n": 3,
                        "rssi": round(model.rssi(((rx["x"] - tx["x"]) ** 2 + (rx["y"] - tx["y"]) ** 2) ** 0.5))}
                       for tx in eng.node_list() if tx["id"] != rx["id"]]
            eng.handle_scan(rx["id"], {"seq": i, "devices": [], "beacons": beacons}, ts=1000.0 + i)
    import time
    eng.beacons = {k: type(v)((time.time(), r, n) for _, r, n in v) for k, v in eng.beacons.items()}
    r = post(c, tok, "/admin/halls", action="autocal", id=eng.hall["id"])
    assert b"Auto-calibrated n = " in r.data and eng.hall["path_loss_n"] == pytest.approx(3.0, abs=0.2)


def test_survey_page_record_evaluate_delete(app):
    import math
    import time
    c, tok = login(app)
    eng = app.engine
    assert b"Record at least 4 points" in c.get("/admin/survey").data
    model = PathLossModel(-60, 2.5)
    for i, (x, y) in enumerate([(2, 2), (6, 2), (10, 2), (2, 6), (6, 6), (10, 6)]):
        eng.db.execute("DELETE FROM readings")
        for node in eng.node_list():
            d = math.hypot(x - node["x"], y - node["y"])
            eng.handle_scan(node["id"], {"seq": i, "devices": [{"mac": "aa:bb:cc:00:00:01", "rssi": round(model.rssi(d))}]},
                            ts=time.time())
        r = post(c, tok, "/admin/survey", action="record", mac="aa:bb:cc:00:00:01", x=str(x), y=str(y))
    assert b"6 points" in r.data
    page = c.get("/admin/survey").get_data(as_text=True)
    assert "WLS (path loss model)" in page and "Fingerprint (kNN" in page and "Mean error" in page
    r = post(c, tok, "/admin/survey", action="record", mac="aa:bb:cc:00:00:01", x="99", y="1")
    assert b"inside the hall" in r.data
    r = post(c, tok, "/admin/survey", action="delete", id=eng.fingerprints[0]["id"])
    assert len(eng.fingerprints) == 5
    post(c, tok, "/admin/survey", action="clear")
    assert eng.fingerprints == []


def test_export_has_zone_columns(app):
    c, tok = login(app)
    eng = app.engine
    eng.db.execute("INSERT INTO alerts(session_id,mac,created_at,reason,severity,zone) VALUES (?,?,?,?,?,?)",
                   (eng.session["id"], "aa:bb:cc:dd:ee:09", 1.0, "t", "high", "Row 2, Col 3"))
    rows = list(csv.reader(io.StringIO(c.get(f"/admin/export/{eng.session['id']}.csv").get_data(as_text=True))))
    header = next(r for r in rows if r and r[0] == "alert_id")
    assert "zone" in header
    alert = next(r for r in rows if len(r) > 2 and r[2] == "aa:bb:cc:dd:ee:09")
    assert alert[header.index("zone")] == "Row 2, Col 3"
    assert c.get(f"/admin/export/{eng.session['id']}.json").get_json()["alerts"][0]["zone"] == "Row 2, Col 3"
