"""USB serial link to the central ESP32, the ESP-NOW gateway (report 5.1.3).

central -> server, one JSON line per ESP-NOW packet a node sent (the central has already checked
its HMAC signature and freshness, see esp32-node/include/espnow_link.h, and stripped it):
  {"rssi": -48, "from": "aa:bb:cc:dd:ee:ff", "msg": {"t": "scan", "node": "node-1", "seq": 42, "devices": [...]}}
  {"rssi": -50, "from": "...", "msg": {"t": "status", "node": "node-1", "uptime": 360, "fw": "2.0.0", ...}}
  {"central": "ready", ...}   when the central boots (the server then re-sends the config)
  {"central": "rejected", "bad_tag": 3, "too_old": 0, ...}   dropped packets, every 10 s
server -> central, one JSON line, broadcast by the central to every node:
  {"min_rssi": -85, "scan_seconds": 3}
"""

from __future__ import annotations

import json
import logging
import re
import threading

import serial

from .engine import Engine

log = logging.getLogger(__name__)

# ESP-NOW is unauthenticated: anyone nearby can send packets, so node ids are checked here.
NODE_ID = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
MAX_LINE = 4096  # longest real line is ~1.5 KB (one 1470-byte ESP-NOW packet plus the wrapper)


class SerialIngest:
    def __init__(self, engine: Engine, cfg: dict):
        self.engine = engine
        self.cfg = cfg
        self.ser: serial.Serial | None = None
        self._write_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        engine.on_settings_changed = self.push_node_config

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="serial-ingest", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        ser = self.ser
        if ser:
            ser.close()

    def _open(self) -> serial.Serial:
        ser = serial.Serial()
        ser.port = self.cfg["port"]
        ser.baudrate = int(self.cfg["baud"])
        ser.timeout = 1
        # DTR/RTS drive the ESP32's reset and boot pins: keep them released so
        # opening the port does not hold the central in reset or in the bootloader.
        ser.dtr = False
        ser.rts = False
        ser.open()
        return ser

    def _run(self) -> None:
        port = self.cfg["port"]
        while not self._stop.is_set():
            try:
                self.ser = self._open()
                log.info("Central connected on %s", port)
                self.push_node_config(self.engine.settings)
                buf = b""
                while not self._stop.is_set():
                    # readline() returns a partial line when its timeout ends mid-line: keep it.
                    buf += self.ser.readline()
                    if buf.endswith(b"\n"):
                        self.handle_line(buf)
                        buf = b""
                    elif len(buf) > MAX_LINE:
                        buf = b""  # noise without newlines
            except (serial.SerialException, OSError) as e:
                if not self._stop.is_set():
                    log.warning("Central not available on %s (%s), retrying in 3 s", port, e)
            finally:
                ser, self.ser = self.ser, None
                if ser:
                    ser.close()
            self._stop.wait(3)

    def handle_line(self, line: bytes) -> None:
        text = line.decode("utf-8", "replace").strip()
        if not text.startswith("{"):
            if text:
                log.debug("central: %s", text)  # boot messages and other noise
            return
        try:
            obj = json.loads(text)
        except ValueError:
            log.warning("Bad line from central: %.120s", text)
            return
        if not isinstance(obj, dict):
            return
        if "central" in obj:
            # "rejected": unsigned, wrongly signed (other key) or replayed ESP-NOW packets
            log.log(logging.WARNING if obj["central"] == "rejected" else logging.INFO, "Central: %s", obj)
            if obj["central"] == "ready":
                self.push_node_config(self.engine.settings)
            return
        msg = obj.get("msg")
        if not isinstance(msg, dict):
            return
        node_id = msg.get("node")
        if not isinstance(node_id, str) or not NODE_ID.match(node_id):
            log.warning("Ignoring packet from %s with bad node id", obj.get("from"))
            return
        try:
            if msg.get("t") == "scan":
                self.engine.handle_scan(node_id, msg)
            elif msg.get("t") == "status":
                # Pass on only typed fields: a node can put anything in its JSON, or even end
                # "msg" early and add its own top-level keys, and these values reach the dashboard.
                def typed(v, t):
                    return v if type(v) is t else None
                fw = typed(msg.get("fw"), str)
                self.engine.handle_status(node_id, {
                    "status": "offline" if msg.get("status") == "offline" else "online",
                    "wifi_rssi": typed(obj.get("rssi"), int),  # ESP-NOW link strength at the central
                    "uptime": typed(msg.get("uptime"), int),
                    "fw": fw[:16] if fw else None,
                })
        except Exception:
            log.exception("Bad message from %s", node_id)

    def push_node_config(self, settings: dict) -> None:
        """Send detection threshold and scan duration to the central, which broadcasts them."""
        body = json.dumps({"min_rssi": int(settings["node_min_rssi"]),
                           "scan_seconds": int(settings["scan_seconds"])}) + "\n"
        with self._write_lock:
            ser = self.ser
            if ser is None:
                return
            try:
                ser.write(body.encode())
            except (serial.SerialException, OSError) as e:
                log.warning("Could not send config to the central: %s", e)
