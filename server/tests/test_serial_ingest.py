import copy
import json

import pytest

from bluehanded.config import DEFAULTS
from bluehanded.db import Database
from bluehanded.engine import Engine
from bluehanded.serial_ingest import SerialIngest


class FakePort:
    def __init__(self):
        self.written = b""

    def write(self, data):
        self.written += data


@pytest.fixture
def ingest(tmp_path):
    cfg = copy.deepcopy(DEFAULTS)
    cfg["database"]["path"] = str(tmp_path / "t.db")
    cfg["nodes"] = [{"id": "node-1", "x": 0, "y": 0}]
    engine = Engine(Database(cfg["database"]["path"]), cfg, emit=lambda ev, data: None)
    return SerialIngest(engine, cfg["serial"])


def line(msg, rssi=-50):
    return (json.dumps({"rssi": rssi, "from": "aa:bb:cc:dd:ee:ff", "msg": msg}) + "\n").encode()


def test_scan_line_reaches_engine(ingest):
    ingest.handle_line(line({"t": "scan", "node": "node-1", "seq": 1,
                             "devices": [{"mac": "D4:3A:2C:11:22:01", "rssi": -60, "name": "Buds"}]}))
    assert "d4:3a:2c:11:22:01" in ingest.engine.devices


def test_status_line_stores_link_rssi(ingest):
    ingest.handle_line(line({"t": "status", "node": "node-1", "fw": "2.0.0", "uptime": 5}, rssi=-61))
    node = ingest.engine.db.one("SELECT * FROM nodes WHERE id='node-1'")
    assert node["online"] == 1 and node["wifi_rssi"] == -61 and node["firmware"] == "2.0.0"


@pytest.mark.parametrize("raw", [
    b"ets Jun  8 2016 00:22:57 rst:0x1\n",  # boot noise
    b"{not json\n",
    b"[1, 2]\n",
    line({"t": "scan", "node": "<img src=x>", "devices": []}),  # hostile node id
    line({"t": "scan", "devices": []}),  # no node id
    line("text"),
])
def test_bad_lines_are_ignored(ingest, raw):
    ingest.handle_line(raw)
    assert ingest.engine.devices == {}
    assert {n["id"] for n in ingest.engine.db.query("SELECT id FROM nodes")} == {"node-1"}


def test_config_pushed_on_central_ready_and_settings_change(ingest):
    ingest.push_node_config(ingest.engine.settings)  # port closed: must not fail
    ingest.ser = FakePort()
    ingest.handle_line(b'{"central":"ready","mac":"aa:bb:cc:dd:ee:ff"}\n')
    assert ingest.ser.written == b'{"min_rssi": -90, "scan_seconds": 3}\n'
    ingest.engine.update_settings({"node_min_rssi": -80})
    assert ingest.ser.written.endswith(b'{"min_rssi": -80, "scan_seconds": 3}\n')


def test_status_fields_from_radio_are_typed(ingest):
    # The node closes "msg" early so a second top-level "rssi" (a string) wins in json.loads.
    evil = (b'{"rssi":-50,"from":"aa:bb:cc:dd:ee:ff","msg":{"t":"status","node":"node-1",'
            b'"wifi_rssi":"<img src=x>","uptime":"<b>","fw":"' + b"x" * 100 + b'"},"rssi":"<img src=x>"}\n')
    ingest.handle_line(evil)
    node = ingest.engine.db.one("SELECT * FROM nodes WHERE id='node-1'")
    assert node["online"] == 1
    assert node["wifi_rssi"] is None and node["uptime_s"] is None and node["firmware"] == "x" * 16


def test_line_split_by_readline_timeout_is_joined(ingest):
    # pyserial's readline() returns half a line when its timeout ends mid-line.
    full = line({"t": "scan", "node": "node-1", "seq": 1, "devices": [{"mac": "aa:bb:cc:00:00:01", "rssi": -60}]})
    chunks = [full[:20], full[20:], b"x" * 5000, b""]

    class Port:
        def readline(self):
            if not chunks:
                ingest._stop.set()
                return b""
            return chunks.pop(0)

        def write(self, data):
            pass

        def close(self):
            pass

    ingest._open = lambda: Port()
    ingest._run()
    assert "aa:bb:cc:00:00:01" in ingest.engine.devices
