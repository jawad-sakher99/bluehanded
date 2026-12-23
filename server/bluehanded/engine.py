"""The localization and detection engine (report Chapter 4 and flow chart 6.2.1 Raspberry Pi).

For every scan message from an ESP32 node it:
  1. parses the payload (node id, MAC, RSSI, advert hints),
  2. smooths each (device, node) RSSI stream with a 1D Kalman filter,
  3. converts filtered RSSI to distance with the calibrated path loss model,
  4. stores raw + filtered readings in SQLite.

Once per second (tick) it:
  5. estimates the (x, y) position of every active device by multilateration,
  6. classifies devices as suspicious (proximity + persistence + profile, minus whitelist),
  7. raises an alert the first time a device becomes suspicious,
  8. pushes the live state to the dashboard through the `emit` callback.
"""

from __future__ import annotations

import json
import logging
import math
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Callable

from . import profiles
from . import fingerprint, probmap
from .db import Database, clean_hall
from .localization import Anchor, Position, locate
from .rssi import Kalman1D, PathLossModel, fit_exponent, proximity_band
from .tracking import (PositionKalman, ZoneTracker, same_device, zone_cell, zone_grid)

log = logging.getLogger(__name__)

Emit = Callable[[str, object], None]

NEAR_MAJORITY = 0.6
FLOOR_MARGIN_DB = 3  # readings within this many dB of node_min_rssi are not used for positioning
COVERAGE_SLACK = 1.25  # allowed overshoot of the nearest-node distance for "inside the hall"  # fraction of the last ticks in which the device must be near


STITCH_WINDOW_S = 15.0  # a rotated MAC joins a track that went silent at most this long ago
STITCH_NEW_S = 10.0  # ...and is only tried while the new MAC is this young
FINGERPRINT_ERROR_M = 1.5
NEAREST_SWITCH_DB = 4.0  # method "nearest": another node must be this much stronger to take the device over
JUMP_M = 1.5  # method "combined": this far from the smoothed position twice in a row = the device really moved
SHARE_LEAD = 0.1  # ...and a new table needs this much more probability than the current one
P_INSIDE_GAIN = 0.4  # smoothing of the inside probability from fix to fix
BEACON_KEEP = 60  # beacon reports kept per (listener, beacon) pair
AUTO_N_MIN_R2 = 0.5
AUTO_N_WINDOW_S = 300

HALL_KEYS = ("rssi_at_1m", "path_loss_n")  # per-hall calibration, not global settings


class SessionRunning(ValueError):
    """The active exam session has data, so the hall cannot change under it."""


def norm_mac(mac: str) -> str:
    return mac.strip().lower().replace("-", ":")


@dataclass
class LinkState:
    """State for one (device, node) pair."""

    kalman: Kalman1D
    raw: int = 0
    filtered: float = 0.0
    distance: float = 0.0
    count: int = 1  # samples behind the window median
    last_ts: float = 0.0
    history: deque = field(default_factory=lambda: deque(maxlen=120))  # (ts, raw, filtered)


@dataclass
class DeviceState:
    mac: str
    first_seen: float
    last_seen: float
    name: str | None = None
    addr_type: str | None = None
    is_audio: bool = False
    audio_reason: str = ""
    links: dict[str, LinkState] = field(default_factory=dict)
    cycles: dict[str, deque] = field(default_factory=lambda: defaultdict(lambda: deque(maxlen=64)))
    position: dict | None = None
    suspicious: bool = False
    reasons: list[str] = field(default_factory=list)
    persistence: int = 0
    kf: PositionKalman | None = None  # position Kalman filter
    zone_tracker: ZoneTracker | None = None
    zone: str | None = None
    track: str = ""  # identity that survives MAC rotation (the first MAC of the track)
    stitch_done: bool = False
    company_id: int | None = None
    mfg_type: int | None = None
    appearance: int | None = None
    near_hist: deque = field(default_factory=lambda: deque(maxlen=10))
    last_pos: Position | None = None  # result of the last position update
    fix_ts: float = 0.0  # ...when it was made
    fix_nodes: int = 0  # ...and from how many nodes
    near_node: str | None = None  # method "nearest": the node (table) the device is at
    moved: int = 0  # method "combined": updates in a row far from the smoothed position
    shares: dict = field(default_factory=dict)  # ...and the probability of each table
    near_count: int = 0  # ...and for how many updates another one has been clearly stronger
    zones: list | None = None  # method "probability": most probable zones [(name, probability)]
    p_inside: float | None = None  # method "probability": smoothed probability of being inside the hall


class Engine:
    def __init__(self, db: Database, config: dict, emit: Emit | None = None):
        self.db = db
        self.config = config
        self.emit: Emit = emit or (lambda event, data: None)
        self.lock = threading.RLock()
        self.devices: dict[str, DeviceState] = {}
        self.nodes: dict[str, dict] = {}
        self.whitelist: dict[str, str] = {}
        self.alerted: set[str] = set()  # MACs that already have an alert this session
        self.settings: dict = {}
        self.session: dict = {}
        self.hall: dict = {}
        self.fingerprints: list[dict] = []
        self.node_macs: dict[str, str] = {}  # node id -> its own BLE address, from its heartbeat
        self.node_scans: dict[str, float] = {}  # node id -> time of its last scan message
        self.beacons: dict[tuple[str, str], deque] = {}  # (listener, beacon) -> [(ts, rssi, n)]
        self.on_settings_changed: Callable[[dict], None] | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_position_log: dict[str, float] = {}
        self.reload()

    # ------------------------------------------------------------------ setup
    def reload(self) -> None:
        with self.lock:
            room = self.config["room"]
            base = self.db.get_settings(self.config["settings"])
            # Old databases: the config [room] and the calibrated model become the first hall.
            hall = self.db.migrate_halls(
                {"name": room["name"], "width": float(room["width"]), "height": float(room["height"]),
                 "rssi_at_1m": base["rssi_at_1m"], "path_loss_n": base["path_loss_n"]},
                self.config.get("nodes", []))
            self.settings = base
            self._apply_hall(hall)
            self.whitelist = {r["mac"]: r["label"] for r in self.db.query("SELECT * FROM whitelist")}
            self.session = self.db.active_session() or self._start_session(
                time.strftime("Exam %Y-%m-%d %H:%M"))
            self.alerted = {r["mac"] for r in self.db.query(
                "SELECT DISTINCT mac FROM alerts WHERE session_id = ?", (self.session["id"],))}

    def _apply_hall(self, hall: dict) -> None:
        """Make `hall` the one the engine works with: its size, node positions and path loss model."""
        self.hall = hall
        self.settings.update(rssi_at_1m=hall["rssi_at_1m"], path_loss_n=hall["path_loss_n"])
        self.nodes = {n["id"]: n for n in self.db.nodes_in_hall(hall["id"])}
        self.fingerprints = self.db.fingerprints(hall["id"])
        for d in self.devices.values():
            d.zone_tracker = None  # the grid may have changed
            d.last_pos, d.p_inside, d.zones, d.near_node = None, None, None, None

    def _start_session(self, name: str) -> dict:
        return self.db.start_session(name, self.hall["name"], self.hall["id"])

    @property
    def room(self) -> dict:
        rows, cols = zone_grid(self.hall["width"], self.hall["height"], self.hall["zone_rows"], self.hall["zone_cols"])
        return {"name": self.hall["name"], "width": self.hall["width"], "height": self.hall["height"],
                "zone_rows": rows, "zone_cols": cols, "method": self.hall["method"]}

    @property
    def model(self) -> PathLossModel:
        return PathLossModel(self.hall["rssi_at_1m"], self.hall["path_loss_n"])

    # ------------------------------------------------------------------ halls
    def hall_list(self) -> list[dict]:
        return self.db.list_halls()

    def create_hall(self, name, width, height, rssi_at_1m, path_loss_n, **params) -> dict:
        return self.db.save_hall(clean_hall(name, width, height, rssi_at_1m, path_loss_n, **params))

    def update_hall_params(self, hall_id: int, **params) -> dict:
        """Change only the localization parameters of a hall (see db.HALL_PARAMS)."""
        h = self.db.get_hall(hall_id)
        if not h:
            raise ValueError("Hall not found")
        return self.update_hall(hall_id, h["name"], h["width"], h["height"], h["rssi_at_1m"],
                                h["path_loss_n"], **params)

    def update_hall(self, hall_id: int, name, width, height, rssi_at_1m, path_loss_n, **params) -> dict:
        fields = clean_hall(name, width, height, rssi_at_1m, path_loss_n, **params)
        with self.lock:
            if not self.db.get_hall(hall_id):
                raise ValueError("Hall not found")
            hall = self.db.save_hall(fields, hall_id)
            is_active = hall_id == self.hall["id"]
            if is_active:
                self._apply_hall(hall)
        if is_active:
            self.emit("snapshot", self.snapshot())
        return hall

    def delete_hall(self, hall_id: int) -> None:
        with self.lock:
            self.db.delete_hall(hall_id)

    def set_active_hall(self, hall_id: int, end_session: bool = False) -> dict:
        """Switch the hall now: node positions and path loss model reload, no restart.

        A session that already has data blocks the switch unless `end_session` is set; then it is
        ended and a new session starts in the new hall. An empty session just moves to the new hall.
        """
        with self.lock:
            hall = self.db.get_hall(hall_id)
            if not hall:
                raise ValueError("Hall not found")
            if hall_id == self.hall["id"]:
                return hall
            sid = self.session["id"]
            used = self.db.one("SELECT (SELECT COUNT(*) FROM readings WHERE session_id = ?) + "
                               "(SELECT COUNT(*) FROM devices WHERE session_id = ?) AS n", (sid, sid))["n"]
            if used and not end_session:
                raise SessionRunning(
                    f"Exam session '{self.session['name']}' is running. End it first to switch halls")
            with self.db.write_lock:
                self.db.conn.execute("UPDATE halls SET active = 0 WHERE active = 1")
                self.db.conn.execute("UPDATE halls SET active = 1 WHERE id = ?", (hall_id,))
                self.db.conn.commit()
            self._apply_hall(self.db.get_hall(hall_id))
            if used:
                self.session = self._start_session(time.strftime("Exam %Y-%m-%d %H:%M"))
            else:
                self.db.execute("UPDATE sessions SET hall_id = ?, room = ? WHERE id = ?",
                                (hall_id, hall["name"], sid))
                self.session = self.db.one("SELECT * FROM sessions WHERE id = ?", (sid,))
            self.devices.clear()
            self.alerted.clear()
            self.beacons.clear()
            self._last_position_log.clear()
        self.emit("snapshot", self.snapshot())
        return self.hall

    def update_settings(self, values: dict) -> dict:
        with self.lock:
            clean = {}
            for k, v in values.items():
                if k not in self.config["settings"] or k in HALL_KEYS:
                    continue  # calibration belongs to the active hall (Admin > Halls)
                default = self.config["settings"][k]
                if isinstance(default, bool):
                    clean[k] = v in (True, "true", "on", "1", 1)
                elif isinstance(default, int):
                    clean[k] = int(float(v))
                else:
                    clean[k] = float(v)
            self.db.set_settings(clean)
            self.settings.update(clean)
            # Kalman parameters apply to all existing filters.
            for d in self.devices.values():
                for link in d.links.values():
                    link.kalman.q = self.settings["kalman_q"]
                    link.kalman.r = self.settings["kalman_r"]
        if self.on_settings_changed:
            self.on_settings_changed(self.settings)
        return self.settings

    def new_session(self, name: str) -> dict:
        with self.lock:
            self.session = self._start_session(name)
            self.devices.clear()
            self.alerted.clear()
        self.emit("snapshot", self.snapshot())
        return self.session

    # --------------------------------------------------------------- ingest
    def handle_status(self, node_id: str, payload: dict) -> None:
        """Heartbeat / LWT message from a node."""
        now = time.time()
        online = payload.get("status", "online") != "offline"
        with self.lock:
            self._ensure_node(node_id)
            if isinstance(payload.get("ble_mac"), str):
                self.node_macs[node_id] = norm_mac(payload["ble_mac"])
            self.db.execute(
                "UPDATE nodes SET online=?, last_seen=?, ip=COALESCE(?, ip), wifi_rssi=COALESCE(?, wifi_rssi), "
                "uptime_s=COALESCE(?, uptime_s), firmware=COALESCE(?, firmware) WHERE id=?",
                (int(online), now if online else self.nodes[node_id].get("last_seen"),
                 payload.get("ip"), payload.get("wifi_rssi"), payload.get("uptime"),
                 payload.get("fw"), node_id),
            )
            self.nodes[node_id] = self.db.nodes_in_hall(self.hall["id"], node_id)[0]
        self.emit("nodes", self.node_list())

    def _ensure_node(self, node_id: str) -> None:
        if node_id not in self.nodes:
            # Unknown node: register it at (0,0) disabled so the admin can place it.
            log.warning("New node %s registered; set its position in Admin > Nodes", node_id)
            self.db.execute("INSERT OR IGNORE INTO nodes(id, label) VALUES (?, ?)", (node_id, node_id))
            self.nodes[node_id] = self.db.nodes_in_hall(self.hall["id"], node_id)[0]

    def handle_scan(self, node_id: str, payload: dict, ts: float | None = None) -> int:
        """Process one scan batch from a node. Returns the number of readings stored."""
        now = ts or time.time()
        seq = payload.get("seq", int(now))
        rows = []
        with self.lock:
            self._ensure_node(node_id)
            node = self.nodes[node_id]
            node.update(online=1, last_seen=now)
            self.node_scans[node_id] = now
            sid = self.session["id"]
            for item in payload.get("devices", []):
                try:
                    mac = norm_mac(item["mac"])
                    raw = int(item["rssi"])
                except (KeyError, ValueError, TypeError):
                    continue
                if mac in self.node_macs.values():
                    continue  # one of our own nodes (its beacon), not a student's device
                dev = self.devices.get(mac)
                if dev is None:
                    dev = DeviceState(mac=mac, first_seen=now, last_seen=now, track=mac)
                    self.devices[mac] = dev
                dev.last_seen = now
                if item.get("name"):
                    dev.name = str(item["name"])[:64]
                if item.get("addr_type"):
                    dev.addr_type = str(item["addr_type"])
                for key in ("company_id", "mfg_type", "appearance"):
                    if isinstance(item.get(key), int):
                        setattr(dev, key, item[key])
                is_audio, reason = profiles.classify(
                    dev.name, item.get("uuids"), item.get("appearance"),
                    item.get("company_id"), item.get("mfg_type"))
                if is_audio and not dev.is_audio:
                    dev.is_audio, dev.audio_reason = True, reason
                link = dev.links.get(node_id)
                if link is None:
                    link = LinkState(Kalman1D(self.settings["kalman_q"], self.settings["kalman_r"]))
                    dev.links[node_id] = link
                link.raw = raw
                link.filtered = link.kalman.update(raw)
                link.distance = self.model.distance(link.filtered)
                link.last_ts = now
                link.count = max(1, int(item["n"])) if isinstance(item.get("n"), int) else 1
                link.history.append((now, raw, round(link.filtered, 2)))
                dev.cycles[node_id].append((now, seq))
                rows.append((sid, now, node_id, mac, raw, link.filtered, link.distance))
            for b in payload.get("beacons", []):
                try:
                    # Trust a beacon only if it came from that node's own address: anyone can send the payload.
                    if self.node_macs.get(str(b["id"])) != norm_mac(str(b["mac"])):
                        continue
                    self.beacons.setdefault((node_id, str(b["id"])), deque(maxlen=BEACON_KEEP)).append(
                        (now, float(b["rssi"]), max(1, int(b.get("n", 1)))))
                except (KeyError, ValueError, TypeError):
                    continue
            self.db.execute("UPDATE nodes SET online=1, last_seen=? WHERE id=?", (now, node_id))
        if rows:
            self.db.executemany(
                "INSERT INTO readings(session_id, ts, node_id, mac, rssi, filtered, distance) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
        return len(rows)

    # ----------------------------------------------------------------- tick
    def tick(self, now: float | None = None) -> None:
        now = now or time.time()
        s = self.settings
        room = self.room
        new_alerts = []
        device_rows, position_rows = [], []
        with self.lock:
            coverage = self._coverage_radius()
            # Nodes that stopped sending heartbeats or scans go offline.
            for nid, n in self.nodes.items():
                if n.get("online") and n.get("last_seen") and now - n["last_seen"] > max(30, 4 * s["scan_seconds"]):
                    n["online"] = 0
                    self.db.execute("UPDATE nodes SET online=0 WHERE id=?", (nid,))
            for mac, dev in list(self.devices.items()):
                if mac not in self.devices:
                    continue  # merged into another track earlier in this tick
                # Forget devices not heard for a while (they stay in the DB).
                if now - dev.last_seen > 5 * s["stale_s"]:
                    del self.devices[mac]
                    continue
                anchors = []
                for nid, link in dev.links.items():
                    node = self.nodes.get(nid)
                    if not node or not node.get("enabled") or now - link.last_ts > s["stale_s"]:
                        continue
                    anchors.append(Anchor(nid, node["x"], node["y"], link.distance, link.filtered, link.count))
                # Readings close to the nodes' sensitivity floor are biased (only the lucky,
                # stronger-than-real packets get through), so they under-estimate distance.
                # Leave them out of the position fix when 3 or more better ones exist.
                floor = s["node_min_rssi"] + FLOOR_MARGIN_DB
                # Only for WLS: the survey vectors and the probability map use weak readings as they are.
                strong = [a for a in anchors if a.rssi >= floor]
                if len(strong) >= 3 and self._method() == "wls":
                    anchors = strong
                pos = self._position(dev, anchors, now)
                dev.position = {**pos.__dict__, "zone": dev.zone, "p_inside": dev.p_inside,
                                "zones": dev.zones} if pos else None
                if pos and dev.addr_type == "random" and not dev.stitch_done:
                    self._stitch(dev, now)

                # Persistence: number of distinct scan cycles (per node) in the window.
                window_start = now - s["persistence_window_s"]
                dev.persistence = max(
                    (len({seq for t, seq in c if t >= window_start}) for c in dev.cycles.values()),
                    default=0)

                reasons = []
                near = False
                if pos:
                    m = s["inside_margin_m"]
                    # Inside = at least `m` metres inside the walls (positive margin is stricter).
                    inside = (len(anchors) >= 3 and m <= pos.raw_x <= room["width"] - m
                              and m <= pos.raw_y <= room["height"] - m
                              and pos.nearest_distance <= COVERAGE_SLACK * coverage)
                    close = pos.nearest_distance <= s["proximity_m"]
                    if dev.p_inside is not None:  # the map answers "inside?" itself, for any number of nodes
                        inside, close = dev.p_inside >= self.inside_threshold, False
                    near_now = close or inside
                    dev.near_hist.append(near_now)
                    # "Near" must hold for most of the recent ticks, not just one.
                    near = sum(dev.near_hist) >= NEAR_MAJORITY * len(dev.near_hist) and len(dev.near_hist) >= 5
                else:
                    dev.near_hist.append(False)
                if pos:
                    if close:
                        reasons.append(f"{pos.nearest_distance:.1f} m from {pos.nearest_node}")
                    elif inside:
                        reasons.append("located inside the hall"
                                       + (f" ({dev.p_inside:.0%})" if dev.p_inside is not None else ""))
                    if dev.zone:
                        reasons.append(f"zone {dev.zone}" + (" (approximate)" if pos.approximate else ""))
                    if dev.zones and dev.p_inside >= 0.5:
                        reasons.append("most likely " + ", ".join(f"{z} {p:.0%}" for z, p in dev.zones))
                persistent = dev.persistence >= s["persistence_cycles"]
                if persistent:
                    reasons.append(f"seen in {dev.persistence} scan cycles")
                if dev.is_audio:
                    reasons.append(f"audio device ({dev.audio_reason})")
                whitelisted = mac in self.whitelist  # the real MAC only: a rotated MAC is not trusted
                dev.suspicious = (near and persistent and not whitelisted
                                  and (dev.is_audio or not s["audio_only"]))
                dev.reasons = reasons

                if dev.suspicious and dev.track not in self.alerted:
                    self.alerted.add(dev.track)
                    best = min(dev.links.values(), key=lambda link: link.distance)
                    new_alerts.append((dev, pos, best.filtered, "; ".join(reasons)))

                if pos:
                    device_rows.append((dev.name, dev.addr_type, int(dev.is_audio), dev.audio_reason,
                                        dev.last_seen, pos.x, pos.y, pos.error, pos.method,
                                        pos.nearest_node, pos.nearest_distance, int(dev.suspicious), dev.zone,
                                        self.session["id"], mac, dev.first_seen))
                    if now - self._last_position_log.get(mac, 0) >= 5:
                        self._last_position_log[mac] = now
                        position_rows.append((self.session["id"], now, mac, pos.x, pos.y, pos.error, pos.method))

        if device_rows:
            self.db.executemany(
                "INSERT INTO devices(name, addr_type, is_audio, audio_reason, last_seen, x, y, error, method, "
                "nearest_node, nearest_distance, suspicious, zone, session_id, mac, first_seen) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(session_id, mac) DO UPDATE SET name=COALESCE(excluded.name, name), "
                "addr_type=excluded.addr_type, is_audio=MAX(is_audio, excluded.is_audio), "
                "audio_reason=COALESCE(excluded.audio_reason, audio_reason), last_seen=excluded.last_seen, "
                "x=excluded.x, y=excluded.y, error=excluded.error, method=excluded.method, "
                "nearest_node=excluded.nearest_node, nearest_distance=excluded.nearest_distance, "
                "suspicious=MAX(suspicious, excluded.suspicious), zone=excluded.zone",
                device_rows)
        if position_rows:
            self.db.executemany(
                "INSERT INTO positions(session_id, ts, mac, x, y, error, method) VALUES (?,?,?,?,?,?,?)",
                position_rows)
        for dev, pos, rssi, reason in new_alerts:
            alert = self._create_alert(dev, pos, rssi, reason, now)
            self.emit("alert", alert)
        self.emit("devices", self.device_list(now))
        self.emit("nodes", self.node_list())

    @property
    def inside_threshold(self) -> float:
        """P(inside) that raises an alert with the probability method: the hall's value, or from the node layout."""
        return self.hall["min_p_inside"] or probmap.inside_threshold(
            [(n["x"], n["y"]) for n in self.nodes.values() if n.get("enabled")], self.hall["width"], self.hall["height"])

    def _method(self) -> str:
        """Method in use: a hall set to fingerprint but without survey points falls back to WLS."""
        m = self.hall["method"]
        return "wls" if m == "fingerprint" and not self.fingerprints else m

    def _position(self, dev: DeviceState, anchors: list[Anchor], now: float) -> Position | None:
        """Update the position once per scan cycle, not once per tick.

        Ticks run every second and scans arrive every `scan_seconds`: updating on each tick would feed the same
        readings to the position Kalman and the zone counter several times. A node that joins updates at once.
        """
        if not anchors:
            dev.last_pos, dev.zone, dev.fix_nodes, dev.p_inside, dev.zones = None, None, 0, None, None
        elif (dev.last_pos is None or len(anchors) > dev.fix_nodes
              or now - dev.fix_ts >= self.settings["scan_seconds"] - 0.5):
            dev.last_pos = self._locate(dev, anchors, now)
            dev.fix_ts, dev.fix_nodes = now, len(anchors)
        return dev.last_pos

    def _silent_nodes(self, dev: DeviceState, heard: set[str], now: float) -> list[str]:
        """Enabled nodes that are scanning right now but did not hear this device since it is active."""
        alive = max(10.0, 3.0 * self.settings["scan_seconds"])
        return [nid for nid, n in self.nodes.items()
                if n.get("enabled") and nid not in heard and now - self.node_scans.get(nid, 0.0) <= alive
                and self.node_scans[nid] >= dev.first_seen
                and (nid not in dev.links or dev.last_seen - dev.links[nid].last_ts > self.settings["stale_s"])]

    def _locate(self, dev: DeviceState, anchors: list[Anchor], now: float) -> Position | None:
        """Position of one device by the hall's method, smoothed by its Kalman filter, plus its zone."""
        h, s = self.hall, self.settings
        pos, noise = None, None
        method = self._method()
        if method == "probability":
            pos, noise = self._locate_map(dev, anchors, now)
        elif method == "combined":
            pos, noise = self._locate_map(dev, anchors, now, pull=True)
            if dev.p_inside >= 0.5:
                self._smooth_combined(dev, pos, noise, now)
                return pos
        elif method == "nearest":
            pos, noise = self._locate_map(dev, anchors, now)  # only for "inside the hall?"
            if dev.p_inside >= 0.5:
                if dev.kf:
                    dev.kf.reset()
                pos = self._locate_nearest(dev, anchors)
                dev.zone = self.nodes[dev.near_node].get("label") or dev.near_node
                return pos
        elif method == "fingerprint":
            est = fingerprint.knn_locate({a.node_id: a.rssi for a in anchors}, self.fingerprints, h["knn_k"])
            near = min(anchors, key=lambda a: a.distance)
            pos = Position(x=min(max(est[0], 0.0), h["width"]), y=min(max(est[1], 0.0), h["height"]),
                           raw_x=est[0], raw_y=est[1], error=FINGERPRINT_ERROR_M, method="fingerprint",
                           nearest_node=near.node_id, nearest_distance=float(near.distance), rms=1.0,
                           used=tuple(a.node_id for a in anchors))
        else:
            pos = locate(anchors, h["width"], h["height"], h["outlier_ratio"])
        if pos is None:
            dev.zone = None
            return None
        if dev.zone_tracker is None:
            dev.zone_tracker = ZoneTracker()
        tr = dev.zone_tracker
        tr.margin_m, tr.confirm = h["zone_margin_m"], h["zone_confirm"]
        room = self.room
        rows, cols = room["zone_rows"], room["zone_cols"]
        if pos.approximate:
            # Fewer than 3 nodes: only the zone of the strongest node, no x,y smoothing.
            if dev.kf:
                dev.kf.reset()
            tr.set_cell(zone_cell(pos.raw_x, pos.raw_y, h["width"], h["height"], rows, cols))
        else:
            if dev.kf is None:
                dev.kf = PositionKalman()
            dev.kf.sigma_a, dev.kf.sigma_m, dev.kf.reset_after_s = h["pos_q"], h["pos_r"], 3 * s["stale_s"]
            pos.raw_x, pos.raw_y = dev.kf.update(now, pos.raw_x, pos.raw_y, pos.rms if noise is None else noise)
            pos.x = min(max(pos.raw_x, 0.0), h["width"])
            pos.y = min(max(pos.raw_y, 0.0), h["height"])
            tr.update(pos.raw_x, pos.raw_y, h["width"], h["height"], rows, cols)
        dev.zone = tr.name
        return pos

    def _smooth_combined(self, dev: DeviceState, pos: Position, noise: float, now: float) -> None:
        """Calm while the device lies still, quick when it moves; the table name changes only for a clear reason."""
        h = self.hall
        if dev.kf is None:
            dev.kf = PositionKalman()
        kf = dev.kf
        kf.sigma_a, kf.sigma_m, kf.reset_after_s = h["pos_q"], h["pos_r"], 3 * self.settings["stale_s"]
        far = kf.s is not None and math.hypot(pos.raw_x - kf.s[0], pos.raw_y - kf.s[1]) > JUMP_M
        dev.moved = dev.moved + 1 if far else 0
        if dev.moved >= 2:
            kf.reset()
            dev.moved = 0
        pos.raw_x, pos.raw_y = kf.update(now, pos.raw_x, pos.raw_y, noise)
        pos.x, pos.y = min(max(pos.raw_x, 0.0), h["width"]), min(max(pos.raw_y, 0.0), h["height"])
        pos.method = "combined"
        best = max(dev.shares, key=dev.shares.get)
        if dev.near_node not in dev.shares:
            dev.near_node, dev.near_count = best, 0
        elif dev.shares[best] - dev.shares[dev.near_node] >= SHARE_LEAD:
            dev.near_count += 1
            if dev.near_count >= 2:
                dev.near_node, dev.near_count = best, 0
        else:
            dev.near_count = 0
        label = lambda nid: self.nodes[nid].get("label") or nid  # noqa: E731
        dev.zone = label(dev.near_node)
        node = self.nodes[dev.near_node]
        pos.nearest_node = dev.near_node
        pos.nearest_distance = math.hypot(pos.raw_x - node["x"], pos.raw_y - node["y"])
        dev.zones = [(label(i), round(dev.shares[i], 3))
                     for i in sorted(dev.shares, key=dev.shares.get, reverse=True)[:3]]

    def _locate_nearest(self, dev: DeviceState, anchors: list[Anchor]) -> Position:
        """The device is at the node that hears it best (one node per table).

        It moves to another node only when that one is NEAREST_SWITCH_DB stronger for `zone_confirm` updates in a row.
        """
        by_id = {a.node_id: a for a in anchors}
        best = max(anchors, key=lambda a: a.rssi)
        cur = by_id.get(dev.near_node)
        if cur is None:
            dev.near_node, dev.near_count = best.node_id, 0
        elif best.rssi - cur.rssi >= NEAREST_SWITCH_DB:
            dev.near_count += 1
            if dev.near_count >= self.hall["zone_confirm"]:
                dev.near_node, dev.near_count = best.node_id, 0
        else:
            dev.near_count = 0
        at = by_id[dev.near_node]
        # How sure: a 5 dB error per link makes a close second almost as likely.
        weight = {a.node_id: math.exp((a.rssi - best.rssi) / 3.0) for a in anchors}
        total = sum(weight.values())
        dev.zones = [(self.nodes[i].get("label") or i, round(weight[i] / total, 3))
                     for i in sorted(weight, key=weight.get, reverse=True)[:3]]
        gap = min((math.hypot(a.x - at.x, a.y - at.y) for a in anchors if a is not at), default=2.0)
        return Position(x=at.x, y=at.y, raw_x=at.x, raw_y=at.y, error=max(1.0, gap / 2), method="nearest",
                        nearest_node=at.node_id, nearest_distance=float(at.distance), used=(at.node_id,))

    def _locate_map(self, dev: DeviceState, anchors: list[Anchor], now: float,
                    pull: bool = False) -> tuple[Position, float]:
        """Probability map fix; returns the position and its spread (m)."""
        h = self.hall
        heard = {a.node_id: a.rssi for a in anchors}
        silent = self._silent_nodes(dev, set(heard), now)
        nodes = {nid: (float(self.nodes[nid]["x"]), float(self.nodes[nid]["y"])) for nid in [*heard, *silent]}
        room = self.room
        args = (heard, silent, nodes, self.model, h["width"], h["height"], self.settings["node_min_rssi"],
                (room["zone_rows"], room["zone_cols"]))
        fix = probmap.locate_map(*args, pull=pull)
        old = dev.p_inside
        dev.p_inside = fix.p_inside if old is None else old + P_INSIDE_GAIN * (fix.p_inside - old)
        side = dev.p_inside >= 0.5
        if side != (fix.p_inside >= 0.5):  # one odd fix must not throw the device over the wall
            fix = probmap.locate_map(*args, inside_hint=side, pull=pull)
        if old is not None and side != (old >= 0.5) and dev.kf:
            dev.kf.reset()  # it really changed sides: do not drag the old position along
        dev.zones, dev.shares = fix.zones, fix.shares
        return fix.pos, fix.spread

    def _stitch(self, dev: DeviceState, now: float) -> None:
        """Join a new random MAC to a track that went silent a few seconds ago in the same zone."""
        if now - dev.first_seen > STITCH_NEW_S:
            dev.stitch_done = True
            return
        feats = {"name": dev.name, "company_id": dev.company_id, "mfg_type": dev.mfg_type,
                 "appearance": dev.appearance}
        for old in self.devices.values():
            gap = now - old.last_seen
            if (old is dev or old.zone != dev.zone or not 1.0 <= gap <= STITCH_WINDOW_S
                    or old.last_seen > dev.first_seen + 2.0):
                continue
            if not same_device({"name": old.name, "company_id": old.company_id, "mfg_type": old.mfg_type,
                                "appearance": old.appearance}, feats):
                continue
            dev.track = old.track
            dev.first_seen = min(dev.first_seen, old.first_seen)
            dev.is_audio, dev.audio_reason = (old.is_audio or dev.is_audio), old.audio_reason or dev.audio_reason
            for nid, c in old.cycles.items():  # persistence continues across the MAC change
                dev.cycles[nid] = deque(sorted(set(c) | set(dev.cycles[nid])), maxlen=64) if nid in dev.cycles else c
            # Same device, same seat: go on from the old position instead of starting again.
            dev.kf, dev.zone_tracker, dev.p_inside = old.kf, old.zone_tracker, old.p_inside
            dev.near_hist, dev.near_node = old.near_hist, old.near_node
            dev.stitch_done = True
            del self.devices[old.mac]
            log.info("MAC %s continues track %s (was %s)", dev.mac, old.track, old.mac)
            return

    def _coverage_radius(self) -> float:
        """Largest distance from any point of the hall to its nearest enabled node.

        A device whose nearest node is clearly farther than this cannot be inside the hall.
        """
        room = self.room
        nodes = [n for n in self.nodes.values() if n.get("enabled")]
        if not nodes:
            return 0.0
        best = 0.0
        steps = 24
        for i in range(steps + 1):
            for j in range(steps + 1):
                x, y = room["width"] * i / steps, room["height"] * j / steps
                best = max(best, min(((n["x"] - x) ** 2 + (n["y"] - y) ** 2) ** 0.5 for n in nodes))
        return best

    def _create_alert(self, dev: DeviceState, pos, rssi: float, reason: str, now: float) -> dict:
        severity = "high" if dev.is_audio else "medium"
        cur = self.db.execute(
            "INSERT INTO alerts(session_id, mac, name, created_at, reason, severity, x, y, nearest_node, "
            "nearest_distance, rssi, zone) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (self.session["id"], dev.mac, dev.name, now, reason, severity,
             pos.x if pos else None, pos.y if pos else None,
             pos.nearest_node if pos else None, pos.nearest_distance if pos else None, rssi, dev.zone))
        log.info("ALERT %s %s: %s", severity, dev.mac, reason)
        return self.db.one("SELECT * FROM alerts WHERE id=?", (cur.lastrowid,))

    # ----------------------------------------------------- proctor actions
    def verify_alert(self, alert_id: int, verdict: str, user: str, note: str = "",
                     whitelist: bool = False) -> dict | None:
        if verdict not in ("confirmed", "false_alarm"):
            raise ValueError("verdict must be 'confirmed' or 'false_alarm'")
        self.db.execute(
            "UPDATE alerts SET status=?, verified_by=?, verified_at=?, note=? WHERE id=?",
            (verdict, user, time.time(), note, alert_id))
        alert = self.db.one("SELECT * FROM alerts WHERE id=?", (alert_id,))
        if alert and whitelist and verdict == "false_alarm":
            self.add_whitelist(alert["mac"], note or alert.get("name") or "verified safe")
        if alert:
            self.emit("alert_update", alert)
        return alert

    def add_whitelist(self, mac: str, label: str) -> None:
        mac = norm_mac(mac)
        self.db.execute("INSERT OR REPLACE INTO whitelist(mac, label, added_at) VALUES (?,?,?)",
                        (mac, label, time.time()))
        with self.lock:
            self.whitelist[mac] = label

    def remove_whitelist(self, mac: str) -> None:
        mac = norm_mac(mac)
        self.db.execute("DELETE FROM whitelist WHERE mac=?", (mac,))
        with self.lock:
            self.whitelist.pop(mac, None)

    def upsert_node(self, node_id: str, label: str, x: float, y: float, enabled: bool) -> None:
        """Save a board's label and where it stands in the active hall."""
        with self.lock:
            self.db.execute("INSERT INTO nodes(id, label) VALUES (?, ?) "
                            "ON CONFLICT(id) DO UPDATE SET label=excluded.label", (node_id, label))
            self.db.execute(
                "INSERT INTO hall_nodes(hall_id, node_id, x, y, enabled) VALUES (?,?,?,?,?) "
                "ON CONFLICT(hall_id, node_id) DO UPDATE SET x=excluded.x, y=excluded.y, "
                "enabled=excluded.enabled", (self.hall["id"], node_id, x, y, int(enabled)))
            self.nodes[node_id] = self.db.nodes_in_hall(self.hall["id"], node_id)[0]
        self.emit("nodes", self.node_list())

    def delete_node(self, node_id: str) -> None:
        """Remove a board from every hall."""
        with self.lock:
            self.db.execute("DELETE FROM hall_nodes WHERE node_id=?", (node_id,))
            self.db.execute("DELETE FROM nodes WHERE id=?", (node_id,))
            self.nodes.pop(node_id, None)
            for d in self.devices.values():
                d.links.pop(node_id, None)
        self.emit("nodes", self.node_list())

    def clear_data(self, session_id: int | None = None) -> None:
        with self.lock:
            self.db.clear_session_data(session_id)
            if session_id is None or session_id == self.session["id"]:
                self.devices.clear()
                self.alerted.clear()
                self.session = self.db.active_session() or self._start_session(
                    time.strftime("Exam %Y-%m-%d %H:%M"))
        self.emit("snapshot", self.snapshot())

    # ------------------------------------------------------------ calibration
    def calibration_sample(self, node_id: str, mac: str, distance: float, seconds: float = 10) -> dict:
        """Average the raw RSSI of `mac` at `node_id` over the last `seconds` and store it."""
        mac = norm_mac(mac)
        rows = self.db.query(
            "SELECT rssi FROM readings WHERE node_id=? AND mac=? AND ts>=?",
            (node_id, mac, time.time() - seconds))
        if not rows:
            raise ValueError(f"No readings from {mac} at {node_id} in the last {seconds:.0f} s")
        mean = sum(r["rssi"] for r in rows) / len(rows)
        self.db.execute(
            "INSERT INTO calibration_points(created_at, node_id, mac, distance, mean_rssi, samples, hall_id) "
            "VALUES (?,?,?,?,?,?,?)", (time.time(), node_id, mac, distance, mean, len(rows), self.hall["id"]))
        return {"node_id": node_id, "mac": mac, "distance": distance, "mean_rssi": mean, "samples": len(rows)}

    def calibration_points(self) -> list[dict]:
        return self.db.query("SELECT * FROM calibration_points WHERE hall_id=? ORDER BY created_at DESC",
                             (self.hall["id"],))

    def set_hall_model(self, rssi_at_1m: float, path_loss_n: float) -> None:
        """Save a fitted path loss model to the active hall; it applies from the next reading."""
        with self.lock:
            h = self.hall
            self._apply_hall(self.db.save_hall(clean_hall(
                h["name"], h["width"], h["height"], rssi_at_1m, path_loss_n), h["id"]))
        self.emit("snapshot", self.snapshot())

    # ------------------------------------------------- beacons: automatic n
    def auto_calibrate_n(self, now: float | None = None) -> dict:
        """Fit the path loss exponent n of the active hall from node-to-node beacon RSSI (design section 8).

        Saves n (not P0) to the hall if 1 <= n <= 6 and R^2 >= 0.5; otherwise raises ValueError
        with the numbers. Returns {"n", "r2", "pairs"}.
        """
        now = now or time.time()
        with self.lock:
            pairs = []
            for (rx, tx), reports in self.beacons.items():
                a, b = self.nodes.get(rx), self.nodes.get(tx)
                recent = [(r, k) for t, r, k in reports if now - t <= AUTO_N_WINDOW_S]
                if not (a and b and a["enabled"] and b["enabled"] and recent) or rx == tx:
                    continue
                mean = sum(r * k for r, k in recent) / sum(k for _, k in recent)
                if mean < self.settings["node_min_rssi"] + FLOOR_MARGIN_DB:
                    continue  # near the receive floor only the lucky packets arrive: biased, like for devices
                pairs.append((((a["x"] - b["x"]) ** 2 + (a["y"] - b["y"]) ** 2) ** 0.5, mean))
            n, _, r2 = fit_exponent(pairs)
            result = {"n": round(n, 3), "r2": round(r2, 3), "pairs": len(pairs)}
            if not 1.0 <= n <= 6.0 or r2 < AUTO_N_MIN_R2:
                raise ValueError(f"Not saved: n = {n:.2f}, R² = {r2:.2f}, {len(pairs)} pairs "
                                 f"(needs 1 ≤ n ≤ 6 and R² ≥ {AUTO_N_MIN_R2}). Check node positions and wait for more beacons")
            self.set_hall_model(self.hall["rssi_at_1m"], result["n"])
        return result

    # ------------------------------------------------- fingerprint survey
    def record_fingerprint(self, mac: str, x: float, y: float, seconds: float = 15) -> dict:
        """Store the mean RSSI of `mac` at every enabled node of this hall (missing = -100 dBm) at (x, y)."""
        h = self.hall
        if not (0 <= x <= h["width"] and 0 <= y <= h["height"]):
            raise ValueError(f"The point must be inside the hall (0..{h['width']:g} m, 0..{h['height']:g} m)")
        mac = norm_mac(mac)
        rows = self.db.query("SELECT node_id, AVG(rssi) AS m FROM readings WHERE mac=? AND ts>=? GROUP BY node_id",
                             (mac, time.time() - seconds))
        heard = {r["node_id"]: round(r["m"], 1) for r in rows if self.nodes.get(r["node_id"], {}).get("enabled")}
        if not heard:
            raise ValueError(f"No readings from {mac} at the enabled nodes in the last {seconds:.0f} s")
        vector = {nid: heard.get(nid, fingerprint.MISSING_DBM) for nid, n in self.nodes.items() if n["enabled"]}
        self.db.execute("INSERT INTO fingerprints(hall_id, x, y, vector, created_at) VALUES (?,?,?,?,?)",
                        (h["id"], x, y, json.dumps(vector), time.time()))
        self.fingerprints = self.db.fingerprints(h["id"])
        return {"vector": vector, "points": len(self.fingerprints)}

    def delete_fingerprints(self, fingerprint_id: int | None = None) -> None:
        """One point, or all points of the active hall."""
        sql, args = "DELETE FROM fingerprints WHERE hall_id=?", [self.hall["id"]]
        if fingerprint_id is not None:
            sql, args = sql + " AND id=?", args + [fingerprint_id]
        self.db.execute(sql, args)
        self.fingerprints = self.db.fingerprints(self.hall["id"])

    def evaluate_methods(self) -> dict:
        """Comparison of the three methods (fingerprinting: leave-one-out) on the survey points of the active hall."""
        h, room = self.hall, self.room
        nodes = {nid: (n["x"], n["y"]) for nid, n in self.nodes.items() if n["enabled"]}
        return fingerprint.evaluate(self.fingerprints, nodes, self.model, h["width"], h["height"],
                                    room["zone_rows"], room["zone_cols"], h["knn_k"], h["outlier_ratio"],
                                    self.settings["node_min_rssi"])

    # ------------------------------------------------------------ views
    def device_list(self, now: float | None = None) -> list[dict]:
        now = now or time.time()
        out = []
        with self.lock:
            for dev in self.devices.values():
                links = {nid: {"raw": link.raw, "filtered": round(link.filtered, 1),
                               "distance": round(link.distance, 2), "age": round(now - link.last_ts, 1),
                               "band": proximity_band(link.filtered)}
                         for nid, link in dev.links.items()}
                out.append({
                    "mac": dev.mac, "name": dev.name, "addr_type": dev.addr_type,
                    "is_audio": dev.is_audio, "audio_reason": dev.audio_reason,
                    "first_seen": dev.first_seen, "last_seen": dev.last_seen,
                    "active": now - dev.last_seen <= self.settings["stale_s"],
                    "position": dev.position, "suspicious": dev.suspicious,
                    "whitelisted": dev.mac in self.whitelist,
                    "whitelist_label": self.whitelist.get(dev.mac),
                    "zone": dev.zone, "track": dev.track,
                    "persistence": dev.persistence, "reasons": dev.reasons, "links": links,
                })
        out.sort(key=lambda d: (not d["suspicious"], not d["is_audio"],
                                (d["position"] or {}).get("nearest_distance", 99.0)))
        return out

    def device_history(self, mac: str) -> dict:
        mac = norm_mac(mac)
        with self.lock:
            dev = self.devices.get(mac)
            if dev:
                return {nid: list(link.history) for nid, link in dev.links.items()}
        rows = self.db.query(
            "SELECT ts, node_id, rssi, filtered FROM readings WHERE session_id=? AND mac=? "
            "ORDER BY ts DESC LIMIT 600", (self.session["id"], mac))
        hist: dict[str, list] = defaultdict(list)
        for r in reversed(rows):
            hist[r["node_id"]].append((r["ts"], r["rssi"], round(r["filtered"], 2)))
        return dict(hist)

    def node_list(self) -> list[dict]:
        with self.lock:
            return [dict(n) for n in sorted(self.nodes.values(), key=lambda n: n["id"])]

    def open_alerts(self) -> list[dict]:
        return self.db.query(
            "SELECT * FROM alerts WHERE session_id=? ORDER BY created_at DESC LIMIT 200",
            (self.session["id"],))

    def snapshot(self) -> dict:
        return {
            "room": self.room,
            "hall_id": self.hall["id"],
            "session": self.session,
            "settings": self.settings,
            "nodes": self.node_list(),
            "devices": self.device_list(),
            "alerts": self.open_alerts(),
        }

    def heatmap(self, cell: float = 0.5, minutes: float = 30) -> dict:
        room = self.room
        cols = max(1, int(room["width"] / cell + 0.999))
        rows = max(1, int(room["height"] / cell + 0.999))
        grid = [[0] * cols for _ in range(rows)]
        pts = self.db.query(
            "SELECT p.x, p.y FROM positions p JOIN devices d ON d.session_id=p.session_id AND d.mac=p.mac "
            "WHERE p.session_id=? AND p.ts>=? AND d.mac NOT IN (SELECT mac FROM whitelist)",
            (self.session["id"], time.time() - minutes * 60))
        for p in pts:
            c = min(cols - 1, max(0, int(p["x"] / cell)))
            r = min(rows - 1, max(0, int(p["y"] / cell)))
            grid[r][c] += 1
        return {"cell": cell, "cols": cols, "rows": rows, "grid": grid}

    # ------------------------------------------------------------ loop
    def start(self, interval: float = 1.0) -> None:
        def run():
            last_purge = 0.0
            while not self._stop.wait(interval):
                try:
                    self.tick()
                    if time.time() - last_purge > 3600:
                        last_purge = time.time()
                        n = self.db.purge_older_than(self.settings["retention_days"])
                        if n:
                            log.info("Retention: purged %d old sessions", n)
                except Exception:  # keep the loop alive no matter what
                    log.exception("engine tick failed")

        self._thread = threading.Thread(target=run, name="engine-tick", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
