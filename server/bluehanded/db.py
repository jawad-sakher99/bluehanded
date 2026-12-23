"""SQLite storage (report 5.2.3).

Stores nodes, detected devices, raw and filtered readings, estimated positions,
alerts with proctor verification, the invigilator whitelist, settings, users and
exam sessions. One connection per thread, WAL mode for concurrent reads.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time

# Per-hall localization parameters (design: docs/localization-design.md section 11):
# name -> (SQL type, default, min, max). Text parameters list their allowed values instead of a range.
HALL_PARAMS = {
    "method": ("TEXT", "wls", ("wls", "fingerprint", "probability", "nearest", "combined"), None),
    "outlier_ratio": ("REAL", 3.0, 1.5, 10.0),
    "pos_q": ("REAL", 0.3, 0.01, 5.0),
    "pos_r": ("REAL", 1.0, 0.1, 10.0),
    "zone_rows": ("INTEGER", 0, 0, 50),  # 0 = automatic cells of about 3 m
    "zone_cols": ("INTEGER", 0, 0, 50),
    "zone_margin_m": ("REAL", 0.5, 0.0, 3.0),
    "zone_confirm": ("INTEGER", 3, 1, 20),
    "knn_k": ("INTEGER", 3, 1, 10),
    "min_p_inside": ("REAL", 0.0, 0.0, 0.95),  # method probability; 0 = automatic from the node layout
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    username TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('proctor', 'admin')),
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    room TEXT,
    hall_id INTEGER,
    started_at REAL NOT NULL,
    ended_at REAL
);
CREATE TABLE IF NOT EXISTS nodes (
    id TEXT PRIMARY KEY,
    label TEXT,
    x REAL NOT NULL DEFAULT 0,
    y REAL NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    last_seen REAL,
    ip TEXT,
    wifi_rssi INTEGER,
    uptime_s INTEGER,
    firmware TEXT,
    online INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS whitelist (
    mac TEXT PRIMARY KEY,
    label TEXT,
    added_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS devices (
    session_id INTEGER NOT NULL,
    mac TEXT NOT NULL,
    name TEXT,
    addr_type TEXT,
    is_audio INTEGER NOT NULL DEFAULT 0,
    audio_reason TEXT,
    first_seen REAL NOT NULL,
    last_seen REAL NOT NULL,
    x REAL, y REAL, error REAL, method TEXT,
    nearest_node TEXT, nearest_distance REAL,
    suspicious INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (session_id, mac)
);
CREATE TABLE IF NOT EXISTS readings (
    id INTEGER PRIMARY KEY,
    session_id INTEGER NOT NULL,
    ts REAL NOT NULL,
    node_id TEXT NOT NULL,
    mac TEXT NOT NULL,
    rssi INTEGER NOT NULL,
    filtered REAL NOT NULL,
    distance REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_readings_mac ON readings (session_id, mac, ts);
CREATE INDEX IF NOT EXISTS idx_readings_ts ON readings (ts);
CREATE TABLE IF NOT EXISTS positions (
    id INTEGER PRIMARY KEY,
    session_id INTEGER NOT NULL,
    ts REAL NOT NULL,
    mac TEXT NOT NULL,
    x REAL NOT NULL, y REAL NOT NULL, error REAL, method TEXT
);
CREATE INDEX IF NOT EXISTS idx_positions ON positions (session_id, ts);
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY,
    session_id INTEGER NOT NULL,
    mac TEXT NOT NULL,
    name TEXT,
    created_at REAL NOT NULL,
    reason TEXT,
    severity TEXT NOT NULL,
    x REAL, y REAL,
    nearest_node TEXT, nearest_distance REAL, rssi REAL,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'confirmed', 'false_alarm')),
    verified_by TEXT,
    verified_at REAL,
    note TEXT
);
CREATE INDEX IF NOT EXISTS idx_alerts ON alerts (session_id, status);
CREATE TABLE IF NOT EXISTS calibration_points (
    id INTEGER PRIMARY KEY,
    created_at REAL NOT NULL,
    node_id TEXT NOT NULL,
    mac TEXT NOT NULL,
    distance REAL NOT NULL,
    mean_rssi REAL NOT NULL,
    samples INTEGER NOT NULL,
    hall_id INTEGER
);
CREATE TABLE IF NOT EXISTS fingerprints (
    id INTEGER PRIMARY KEY,
    hall_id INTEGER NOT NULL REFERENCES halls(id) ON DELETE CASCADE,
    x REAL NOT NULL,
    y REAL NOT NULL,
    vector TEXT NOT NULL,  -- JSON {node_id: rssi_dbm}
    created_at REAL NOT NULL
);
-- Halls: exactly one is active. Node boards live in `nodes`; where they stand in each hall is hall_nodes.
CREATE TABLE IF NOT EXISTS halls (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    width REAL NOT NULL,
    height REAL NOT NULL,
    rssi_at_1m REAL NOT NULL,
    path_loss_n REAL NOT NULL,
    active INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_hall ON halls (active) WHERE active = 1;
CREATE TABLE IF NOT EXISTS hall_nodes (
    hall_id INTEGER NOT NULL REFERENCES halls(id) ON DELETE CASCADE,
    node_id TEXT NOT NULL,
    x REAL NOT NULL DEFAULT 0,
    y REAL NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (hall_id, node_id)
);
"""

# Columns added after the first release: (table, column, definition). Applied to old databases.
ADDED_COLUMNS = [
    ("sessions", "hall_id", "INTEGER"),
    ("calibration_points", "hall_id", "INTEGER"),
    ("alerts", "zone", "TEXT"),
    ("devices", "zone", "TEXT"),
    *[("halls", name, f"{ctype} NOT NULL DEFAULT {default!r}")
      for name, (ctype, default, _lo, _hi) in HALL_PARAMS.items()],
]


HALL_COLUMNS = {"name", "width", "height", "rssi_at_1m", "path_loss_n", *HALL_PARAMS}


def _num(value, label: str, lo: float, hi: float) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        v = float("nan")
    if not lo <= v <= hi:  # also rejects NaN
        raise ValueError(f"{label} must be a number between {lo:g} and {hi:g}")
    return v


def clean_hall(name, width, height, rssi_at_1m, path_loss_n, **params) -> dict:
    """Validate hall fields from a form; raises ValueError with a message for the admin.

    `params` are optional HALL_PARAMS values; empty ones are skipped (the stored value is kept).
    """
    name = " ".join(str(name or "").split())
    if not 1 <= len(name) <= 64:
        raise ValueError("Hall name must be 1 to 64 characters")
    out = {"name": name,
           "width": _num(width, "Width (m)", 1, 200), "height": _num(height, "Height (m)", 1, 200),
           "rssi_at_1m": _num(rssi_at_1m, "RSSI at 1 m (dBm)", -100, -10),
           "path_loss_n": _num(path_loss_n, "Path loss exponent n", 1, 6)}
    for key, value in params.items():
        if key not in HALL_PARAMS:
            raise ValueError(f"Unknown hall setting '{key}'")
        if value is None or value == "":
            continue
        ctype, _default, lo, hi = HALL_PARAMS[key]
        if ctype == "TEXT":
            if value not in lo:
                raise ValueError(f"{key} must be one of: {', '.join(lo)}")
            out[key] = value
        else:
            v = _num(value, key, lo, hi)
            out[key] = int(v) if ctype == "INTEGER" else v
    return out


class Database:
    def __init__(self, path: str):
        self.path = path
        self._local = threading.local()
        self.write_lock = threading.RLock()
        with self.write_lock:
            self.conn.executescript(SCHEMA)
            have = {t: {r["name"] for r in self.conn.execute(f"PRAGMA table_info({t})")}
                    for t in {a[0] for a in ADDED_COLUMNS}}
            for table, col, ddl in ADDED_COLUMNS:
                if col not in have[table]:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
            self.conn.commit()

    @property
    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        if c is None:
            c = sqlite3.connect(self.path, timeout=30)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=NORMAL")
            c.execute("PRAGMA foreign_keys=ON")
            self._local.conn = c
        return c

    # --- helpers -----------------------------------------------------------
    def query(self, sql: str, params=()) -> list[dict]:
        return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    def one(self, sql: str, params=()) -> dict | None:
        r = self.conn.execute(sql, params).fetchone()
        return dict(r) if r else None

    def execute(self, sql: str, params=()) -> sqlite3.Cursor:
        with self.write_lock:
            cur = self.conn.execute(sql, params)
            self.conn.commit()
            return cur

    def executemany(self, sql: str, rows) -> None:
        with self.write_lock:
            self.conn.executemany(sql, rows)
            self.conn.commit()

    # --- settings ----------------------------------------------------------
    def get_settings(self, defaults: dict) -> dict:
        out = dict(defaults)
        for r in self.query("SELECT key, value FROM settings"):
            if r["key"] in out:
                out[r["key"]] = json.loads(r["value"])
        return out

    def set_settings(self, values: dict) -> None:
        self.executemany(
            "INSERT INTO settings(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            [(k, json.dumps(v)) for k, v in values.items()],
        )

    # --- sessions ----------------------------------------------------------
    def active_session(self) -> dict | None:
        return self.one("SELECT * FROM sessions WHERE ended_at IS NULL ORDER BY id DESC LIMIT 1")

    def start_session(self, name: str, room: str | None = None, hall_id: int | None = None) -> dict:
        now = time.time()
        with self.write_lock:
            self.conn.execute("UPDATE sessions SET ended_at = ? WHERE ended_at IS NULL", (now,))
            cur = self.conn.execute(
                "INSERT INTO sessions(name, room, hall_id, started_at) VALUES (?, ?, ?, ?)",
                (name, room, hall_id, now)
            )
            self.conn.commit()
        return self.one("SELECT * FROM sessions WHERE id = ?", (cur.lastrowid,))

    def end_session(self, session_id: int) -> None:
        self.execute("UPDATE sessions SET ended_at = ? WHERE id = ? AND ended_at IS NULL",
                     (time.time(), session_id))

    # --- halls -------------------------------------------------------------
    def migrate_halls(self, seed: dict, nodes: list[dict] = ()) -> dict:
        """Make sure a hall exists and is active; return it. Safe to run on every start.

        First run on an old database: `seed` (name, width, height, rssi_at_1m, path_loss_n) becomes the
        first hall; the node positions in `nodes` and the calibration points and sessions with no hall
        move into it. `nodes` (from config.toml) only add boards that are missing from that first hall.
        """
        with self.write_lock:
            c = self.conn
            created = c.execute("SELECT COUNT(*) FROM halls").fetchone()[0] == 0
            if created:
                c.execute(
                    "INSERT INTO halls(name, width, height, rssi_at_1m, path_loss_n, active, created_at) "
                    "VALUES (?,?,?,?,?,1,?)",
                    (seed["name"], seed["width"], seed["height"], seed["rssi_at_1m"],
                     seed["path_loss_n"], time.time()))
            elif not c.execute("SELECT 1 FROM halls WHERE active = 1").fetchone():
                c.execute("UPDATE halls SET active = 1 WHERE id = (SELECT MIN(id) FROM halls)")
            hid = c.execute("SELECT id FROM halls WHERE active = 1").fetchone()[0]
            if created:
                c.execute("INSERT OR IGNORE INTO hall_nodes(hall_id, node_id, x, y, enabled) "
                          "SELECT ?, id, x, y, enabled FROM nodes", (hid,))
                for n in nodes:
                    c.execute("INSERT OR IGNORE INTO nodes(id, label) VALUES (?, ?)",
                              (n["id"], n.get("label", n["id"])))
                    c.execute("INSERT OR IGNORE INTO hall_nodes(hall_id, node_id, x, y) VALUES (?,?,?,?)",
                              (hid, n["id"], float(n["x"]), float(n["y"])))
            # Rows written by an older server version after the upgrade still belong to the active hall.
            c.execute("UPDATE sessions SET hall_id = ? WHERE hall_id IS NULL", (hid,))
            c.execute("UPDATE calibration_points SET hall_id = ? WHERE hall_id IS NULL", (hid,))
            c.commit()
        return self.get_hall(hid)

    def get_hall(self, hall_id: int) -> dict | None:
        return self.one("SELECT * FROM halls WHERE id = ?", (hall_id,))

    def active_hall(self) -> dict:
        return self.one("SELECT * FROM halls WHERE active = 1")

    def list_halls(self) -> list[dict]:
        return self.query(
            "SELECT h.*, (SELECT COUNT(*) FROM sessions s WHERE s.hall_id = h.id) AS sessions, "
            "(SELECT COUNT(*) FROM hall_nodes n WHERE n.hall_id = h.id AND n.enabled = 1) AS nodes "
            "FROM halls h ORDER BY lower(h.name)")

    def save_hall(self, fields: dict, hall_id: int | None = None) -> dict:
        """Insert (hall_id None) or update a hall with validated `fields`; name must be unique."""
        try:
            with self.write_lock:
                cols = [c for c in fields if c in HALL_COLUMNS]  # names come from clean_hall; checked anyway
                if hall_id is None:
                    cur = self.conn.execute(
                        f"INSERT INTO halls({', '.join(cols)}, created_at) "
                        f"VALUES ({', '.join(':' + c for c in cols)}, :now)", {**fields, "now": time.time()})
                    hall_id = cur.lastrowid
                else:
                    self.conn.execute(
                        f"UPDATE halls SET {', '.join(f'{c}=:{c}' for c in cols)} WHERE id=:id",
                        {**fields, "id": hall_id})
                self.conn.commit()
        except sqlite3.IntegrityError:
            self.conn.rollback()
            raise ValueError(f"A hall named '{fields['name']}' already exists") from None
        return self.get_hall(hall_id)

    def delete_hall(self, hall_id: int) -> None:
        with self.write_lock:
            hall = self.get_hall(hall_id)
            if not hall:
                raise ValueError("Hall not found")
            if hall["active"]:
                raise ValueError("The active hall cannot be deleted. Activate another hall first")
            if self.conn.execute("SELECT 1 FROM sessions WHERE hall_id = ?", (hall_id,)).fetchone():
                raise ValueError("This hall has exam sessions and cannot be deleted")
            self.conn.execute("DELETE FROM calibration_points WHERE hall_id = ?", (hall_id,))
            self.conn.execute("DELETE FROM halls WHERE id = ?", (hall_id,))  # hall_nodes cascade
            self.conn.commit()

    def fingerprints(self, hall_id: int) -> list[dict]:
        return [{**r, "vector": json.loads(r["vector"])} for r in self.query(
            "SELECT * FROM fingerprints WHERE hall_id = ? ORDER BY id", (hall_id,))]

    def nodes_in_hall(self, hall_id: int, node_id: str | None = None) -> list[dict]:
        """Every known board with its position in this hall (unplaced boards: 0, 0, disabled)."""
        sql = ("SELECT n.id, n.label, n.last_seen, n.ip, n.wifi_rssi, n.uptime_s, n.firmware, n.online, "
               "COALESCE(h.x, 0) AS x, COALESCE(h.y, 0) AS y, COALESCE(h.enabled, 0) AS enabled "
               "FROM nodes n LEFT JOIN hall_nodes h ON h.node_id = n.id AND h.hall_id = ?")
        if node_id is not None:
            return self.query(sql + " WHERE n.id = ?", (hall_id, node_id))
        return self.query(sql + " ORDER BY n.id", (hall_id,))

    # --- data clearing (report 6.1.2 "Clear System Data", 7.1 retention) ----
    def clear_session_data(self, session_id: int | None = None) -> None:
        tables = ["readings", "positions", "alerts", "devices"]
        with self.write_lock:
            for t in tables:
                if session_id is None:
                    self.conn.execute(f"DELETE FROM {t}")
                else:
                    self.conn.execute(f"DELETE FROM {t} WHERE session_id = ?", (session_id,))
            if session_id is None:
                self.conn.execute("DELETE FROM sessions WHERE ended_at IS NOT NULL")
                self.conn.execute("DELETE FROM calibration_points")
            else:
                self.conn.execute("DELETE FROM sessions WHERE id = ? AND ended_at IS NOT NULL",
                                  (session_id,))
            self.conn.commit()
        with self.write_lock:
            self.conn.execute("VACUUM")

    def purge_older_than(self, days: float) -> int:
        cutoff = time.time() - days * 86400
        old = [r["id"] for r in self.query(
            "SELECT id FROM sessions WHERE ended_at IS NOT NULL AND ended_at < ?", (cutoff,))]
        for sid in old:
            self.clear_session_data(sid)
        return len(old)
