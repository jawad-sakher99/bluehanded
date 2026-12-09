# Audit: code vs. GP1 report and the new architecture

Date: 2026-12-09. Compared: `docs/GP REPORT.pdf` (GP1) against the actual code of both branches.

- **main** at `5f1001d`: original design (ESP32 → Wi-Fi → MQTT/Mosquitto → Raspberry Pi).
- **espnow-architecture** at the head of PR #1: ESP32 nodes → ESP-NOW (HMAC-signed, team key) → central ESP32 → USB serial → Raspberry Pi. The Pi's own Wi-Fi is only for SSH and the dashboard.

Status: **done** = in the code and working as the report says; **partly** = in the code with gaps; **missing** = not in the code; **different** = done another way (the note says if it is on purpose).

How it was checked: every row was traced to the code (file/function), not to the docs. Server tests and firmware builds were run on both branches (see "Tests and builds"). The report's use case diagram, flow charts and sequence diagram (6.1, 6.2, 6.3) are images and could not be viewed; see "Limits of this audit".

## Report checklist

| # | Requirement | Report |
|---|---|---|
| R1 | Several ESP32 nodes (3–6) in the hall, passive BLE scan, MAC + RSSI, no pairing | 2, 4.2, 5.1.1, Phase 2 |
| R2 | Node-side RSSI threshold (ignore weak devices) | 6.1.1, 6.2.1 |
| R3 | Nodes send scan data to the Pi in real time (MQTT over Wi-Fi in the report) | 4.7, 5.1.3, 5.2.5, Phase 2 |
| R4 | JSON message format | Phase 2 |
| R5 | 1D Kalman filter on RSSI (A = H = 1) | 4.4, Phase 3 |
| R6 | Log-distance path loss `RSSI = RSSI₀ − 10 n log10(d)` | 4.3 |
| R7 | Environment calibration of RSSI₀ and n | Objective 2, Phase 3 |
| R8 | Weighted least squares multilateration (3+ nodes), stronger nodes weigh more | 4.5, 3, Phase 3 |
| R9 | Suspicious rule: proximity (e.g. within 3 m of a node inside the hall) | 4.6 |
| R10 | Suspicious rule: BLE audio profile (earphones) | 4.6 |
| R11 | Suspicious rule: persistence over several scan cycles | 4.6 |
| R12 | Whitelist of invigilator devices | 4.6, 5.2.3 |
| R13 | MAC randomisation handled | 4.2, Phase 5 |
| R14 | Real-time push to the dashboard over WebSocket (Flask-SocketIO) | 4.7, 5.1.3, 5.2.2 |
| R15 | Dashboard: device table, alert panel, floor plan map, suspicious vs. normal styling | 5.2.2 |
| R16 | Chart.js real-time RSSI graph per device | 5.2.2 |
| R17 | SQLite: MACs, raw + filtered RSSI with time, positions, alerts, whitelist | 5.2.3 |
| R18 | Proctor: login | 6.1.1 |
| R19 | Proctor: monitor dashboard, node status | 6.1.1 |
| R20 | Proctor: visual + audible alert with location | 6.1.1 |
| R21 | Proctor: device details (MAC, name, exact RSSI, distance to nearest node) | 6.1.1 |
| R22 | Proctor: log physical verification (true positive / false alarm) | 6.1.1 |
| R23 | Admin: login with elevated rights | 6.1.2 |
| R24 | Admin: configure nodes | 6.1.2 |
| R25 | Admin: set detection thresholds | 6.1.2 |
| R26 | Admin: export exam logs (MACs, alert times, verification comments) | 6.1.2 |
| R27 | Admin: clear system data | 6.1.2 |
| R28 | Privacy: data minimisation (MAC, name, RSSI only) | 7.1 |
| R29 | Privacy: no payload/audio interception | 7.1 |
| R30 | Privacy: retention only for the exam + review period, then erased | 7.1 |
| R31 | Security: node → Pi link secured; TLS/SSL if on Wi-Fi | 7.2, Phase 5 |
| R32 | Security: anti-spoofing; alerts are warnings, confirmed by a proctor | 7.2 |
| R33 | Security: nodes physically out of reach | 7.2 |
| R34 | Safety: receive-only, no interference (hearing aids, pacemakers) | 7.3 |
| R35 | Heatmap | 9 (roles) |
| R36 | Software stack: Python, Flask, Flask-SocketIO, NumPy, sqlite3, paho-mqtt, eventlet, RPi.GPIO; ESP32: BLEDevice, PubSubClient, WiFi, ArduinoJson | 5.2.4, 5.2.5, 5.2.8 |
| R37 | Raspberry Pi OS 64-bit, VS Code + PlatformIO, GitHub | 5.2.6, 5.2.7 |
| R38 | Power: nodes on battery packs, Pi on 5 V / 3 A | 5.1.1, 5.1.2 |
| R39 | Field testing, threshold tuning, final report and demo | Phases 5–6 |

## Branch: espnow-architecture

| # | Requirement | Report | Status | File / function | Notes |
|---|---|---|---|---|---|
| R1 | Passive BLE scan, MAC + RSSI | 4.2, 5.1.1 | done | `esp32-node/src/node.cpp` `ScanCallbacks::onResult`, `setActiveScan(false)` | Mean, max, count per MAC per window; plus name, address type, appearance, UUIDs, manufacturer id |
| R2 | Node-side RSSI threshold | 6.2.1 | done | `node.cpp` `minRssi`; set from Admin > Thresholds via `serial_ingest.push_node_config` → central beacon → `applyConfig` | Saved in NVS |
| R3 | Nodes → Pi in real time | 4.7, 5.1.3 | **different (on purpose)** | `node.cpp` `sendDoc` → `central.cpp` `forward` → `serial_ingest.SerialIngest._run` | ESP-NOW + USB serial instead of MQTT over Wi-Fi. New architecture decision |
| R4 | JSON format | Phase 2 | done | node `startBatch`/`addDevice`/`sendStatus`; server `engine.handle_scan`/`handle_status` | Agrees with `docs/steps/00-overview.md` (see "Message format check") |
| R5 | Kalman A = H = 1 | 4.4 | done | `server/bluehanded/rssi.py` `Kalman1D` | One filter per (device, node); Q/R editable in Admin |
| R6 | Path loss model | 4.3 | done | `rssi.py` `PathLossModel.distance` | |
| R7 | Calibration | Obj. 2 | done | `rssi.py` `fit_path_loss`; `web.py` `admin_calibration`; CLI `fit-pathloss` | Values checked to be in 1–6 for n |
| R8 | WLS multilateration | 4.5 | done | `localization.py` `_wls` (weights 1/d²) + `_gauss_newton`, `locate` | 2 nodes and 1 node fall back to simpler estimates |
| R9 | Proximity rule | 4.6 | done | `engine.tick` (`proximity_m` = 3 m, `inside_margin_m`) | Must hold in 60 % of the last 10 ticks |
| R10 | Audio profile | 4.6 | **partly / different** | `profiles.classify`; `engine.tick` | Profile sets severity (high/medium). It is a required condition only if `audio_only` is on (default **off**): phones also alert. See decision D2 |
| R11 | Persistence | 4.6 | done | `engine.tick` (`persistence_cycles` = 3 in `persistence_window_s` = 30 s) | |
| R12 | Whitelist | 4.6 | done | `engine.add_whitelist`, `web.admin_whitelist`, "add to whitelist" on false alarm | |
| R13 | MAC randomisation | 4.2 | **partly** | `engine` keys devices by MAC | Detection works again after a MAC change (~9 s), but it is a new device: second alert, whitelist entry lost. Report claims detection "regardless of address randomisation". See D4 |
| R14 | WebSocket push | 4.7 | done | `web.py` `socketio`, `engine.emit` (`devices`, `nodes`, `alert`, `alert_update`) | Threading mode, not eventlet (R36) |
| R15 | Dashboard | 5.2.2 | done | `templates/dashboard.html`, `static/js/dashboard.js` | |
| R16 | Chart.js RSSI graph | 5.2.2 | done | `static/js/common.js` `rssiChart`; device page and detail panel | Raw vs. filtered |
| R17 | SQLite contents | 5.2.3 | done | `db.py` schema: `readings`, `positions`, `devices`, `alerts`, `whitelist`, ... | `nodes.wifi_rssi` now holds the ESP-NOW link RSSI (column name kept); `nodes.ip` is never filled any more |
| R18 | Proctor login | 6.1.1 | done | `web.login`, Werkzeug password hashes | |
| R19 | Monitor dashboard + nodes | 6.1.1 | done | Nodes panel; offline after 30 s silence (`engine.tick`) | |
| R20 | Visual + audible alert with location | 6.1.1 | done | `dashboard.js` (`BH.beep`, red card, map dot) | Browser needs one click before sound is allowed |
| R21 | Device details | 6.1.1 | done | `/device/<mac>`, `/api/device/<mac>/history` | |
| R22 | Physical verification | 6.1.1 | done | `POST /api/alerts/<id>/verify`, `engine.verify_alert` | "Confirmed" / "False alarm" + note |
| R23 | Admin login | 6.1.2 | done | `login_required("admin")` | |
| R24 | Configure nodes | 6.1.2 | done | Admin > Nodes (`web.admin_nodes`); unknown ids auto-registered disabled | Pairing is automatic (beacon); the team key is set at flash time |
| R25 | Thresholds | 6.1.2 | done | Admin > Thresholds (`web.admin_settings`, `engine.update_settings`) | |
| R26 | Export logs | 6.1.2 | done | `web.export` (CSV, JSON) | **Fixed in this audit:** CSV formula injection via device names (P2) |
| R27 | Clear data | 6.1.2 | done | `db.clear_session_data` (per session / all) | Whitelist and users are kept |
| R28 | Data minimisation | 7.1 | done | Only advertisement metadata stored | |
| R29 | No payload interception | 7.1 | done | Passive scan, never connects | |
| R30 | Retention | 7.1 | done | `db.purge_older_than` called from `engine.start` loop; `retention_days` = 7 | Automatic after 7 days, or manually right away. See D6 |
| R31 | Secured node → Pi link | 7.2 | **different (on purpose) / partly** | `include/espnow_link.h` (`linkSign`, `linkVerify`), `central.cpp` `forward`, `node.cpp` `handleBeacon` | No Wi-Fi, so no TLS. Packets are **signed** (HMAC-SHA256, sender MAC, boot number + counter, duplicate filter) but **not encrypted**. See D1. Dashboard is plain HTTP unless Step 9.2 is done (D3) |
| R32 | Anti-spoofing | 7.2 | done | Alerts need a proctor verdict; signed ESP-NOW | |
| R33 | Physical security | 7.2 | docs only | `docs/steps/09-security-hardening.md` 9.5 | Not a code item |
| R34 | Receive-only, no interference | 7.3 | done | Passive BLE; hearing aids excluded in `profiles.classify` | Nodes transmit ESP-NOW now (low-power 2.4 GHz, like any Wi-Fi device); report says "they do not transmit". Update the GP2 text |
| R35 | Heatmap | 9 | done | `engine.heatmap`, `/api/heatmap`, dashboard toggle | |
| R36 | Software stack | 5.2.4–5.2.8 | **different** | `requirements.txt`, `platformio.ini` | On purpose: pyserial instead of paho-mqtt, no Mosquitto, no PubSubClient/WiFi client, ESP-NOW + mbedtls. Threading instead of eventlet (eventlet is unmaintained). RPi.GPIO unused (no GPIO needed). Step 04 and 10 say so |
| R37 | OS and tools | 5.2.6–5.2.7 | done | `deploy/install_pi.sh`, PlatformIO, Arduino core 3.x / IDF 5.5 | |
| R38 | Power | 5.1.1–5.1.2 | done | — | Extra: the central is powered by the Pi's USB |
| R39 | Field test, tuning, report, demo | Phases 5–6 | docs only | `docs/steps/08`, `10` | Planned work, nothing to check in code |

### Old-design leftovers (item 3)

Searched code, deploy, config, tests, README and every `docs/steps/` file for: MQTT, Mosquitto, paho, PubSubClient, secrets.h, SSID, Wi-Fi password, access point, hostapd, isolated, 1883/8883, TLS CA, make_certs, wifi_test, topic, broker, last will/LWT, router, fixed/static IP, DHCP.

- Found and **fixed**: `engine.handle_status` docstring said "LWT".
- Remaining hits are on purpose: README and Steps 00/02/03/10 say "no MQTT / no broker / no router" when they explain the change.
- Kept on purpose: DB column `nodes.wifi_rssi` (now the ESP-NOW link RSSI, documented in Step 04) and `nodes.ip` (always empty now; old databases may still show an old IP in Admin > Nodes). Renaming needs a DB migration; not worth it.

### Message format check (item 4)

| Message | Firmware | Server | Step 00 | Result |
|---|---|---|---|---|
| Scan `{"t":"scan","node","seq","uptime","devices":[{mac,rssi,max,n,addr_type,name,appearance,company_id,mfg_type,uuids}]}` | `node.cpp` `startBatch`, `addDevice` | `serial_ingest.handle_line` → `engine.handle_scan` uses mac, rssi, name, addr_type, uuids, appearance, company_id, mfg_type, seq | matches | OK. `max` and `n` are sent but not used by the server (harmless) |
| Status `{"t":"status","node","status","uptime","fw","min_rssi","free_heap","tx_fail"}` | `node.cpp` `sendStatus` | keeps only `status`, `uptime` (int), `fw` (str ≤ 16) + central `rssi` → `wifi_rssi` | matches | OK. `min_rssi`, `free_heap`, `tx_fail` are only visible in the raw serial lines (Step 03 now says so) |
| Wrapper `{"rssi","from","msg"}` | `central.cpp` `forward` | `handle_line` | matches | OK |
| `{"central":"ready",...,"boot":N}` / `{"central":"rejected","bad_tag","too_old","queue_full"}` | `central.cpp` `setup`, `report` | `handle_line`: ready → re-send config; rejected → warning | matches | OK |
| Config `{"min_rssi","scan_seconds"}` Pi → central | `central.cpp` `readConfigFromPi` | `push_node_config` | matches | OK |
| Beacon `{"cfg":{...}}` + signature | `central.cpp` `broadcastConfig` | — | matches | OK |
| Signature: `JSON | boot u32 | counter u32 | tag[16]`, tag = HMAC-SHA256(key, sender MAC ‖ JSON ‖ boot ‖ counter) | `espnow_link.h` | not needed on the Pi (central strips it) | matches | OK. Both ends are ESP32 (little-endian), no byte-order issue |
| Field types from the radio | — | node id regex; status fields typed; JSON parse guarded | — | OK (XSS fixed earlier in this PR) |

### Docs consistency (item 5)

Checked all `Step N.M` cross-references (every target exists and is the right section), commands (`serve`, `serve --simulate`, `create-user`, `fit-pathloss`; the removed `simulate` command is not mentioned), PlatformIO envs (`esp32dev`, `central`, `node-1`…`node-4`), config keys (`[serial] port/baud`, all `[settings]` keys match `config.DEFAULTS`), firmware version strings, file names (`02-raspberry-pi-server.md`, `link_key.h`, `link_key.example.h`, `espnow_link.h`).

- **Fixed**: Step 04 said 42 tests (now 45); Step 03 told you to watch `free_heap` without saying where.
- No other inconsistency found.

## Branch: main

Same server algorithms and web app as espnow-architecture (only the ingest differs), so R5–R30 and R32–R35 have the same status, file and notes as above, including the two pre-existing issues P2 and P5. Rows that differ:

| # | Requirement | Report | Status | File / function | Notes |
|---|---|---|---|---|---|
| R1–R2 | Passive scan, node threshold | 4.2, 6.2.1 | done | `esp32-node/src/node.cpp` | Threshold pushed over retained MQTT `config/all` |
| R3 | Nodes → Pi over MQTT/Wi-Fi | 4.7, 5.1.3 | done | `node.cpp` (PubSubClient), `server/bluehanded/mqtt_ingest.py` | As in the report |
| R4 | JSON over MQTT topics | Phase 2 | done | topics `blue-handed/scan|status|config/...` | Status has a last will (offline) |
| R13 | MAC randomisation | 4.2 | partly | same as above | |
| R17 | SQLite | 5.2.3 | done | same | `nodes.ip`, `wifi_rssi` filled from the node |
| R24 | Configure nodes | 6.1.2 | done | Admin > Nodes; `secrets.h` per board (SSID, password, broker, NODE_ID) | |
| R26 | Export | 6.1.2 | done, **with P2** | `web.export` | CSV formula injection not fixed on main (instructions: do not change main) |
| R31 | Secured link, TLS | 7.2 | **partly** | `deploy/mosquitto-bluehanded.conf`, `.acl`, `make_certs.sh`; `node.cpp` `MQTT_USE_TLS` | Passwords + ACL on by default; **TLS is optional and commented out by default** (Step 9.1). Report says TLS is required on Wi-Fi |
| R36 | Software stack | 5.2.4 | mostly as report | paho-mqtt, Mosquitto, PubSubClient, ArduinoJson | eventlet → threading, RPi.GPIO unused (documented) |
| — | Dashboard escaping of node fields | — | pre-existing issue | `dashboard.js` `n.wifi_rssi` in `innerHTML` | Lower risk on main (needs the node MQTT password); fixed on espnow-architecture only |

## Tests and builds

| Branch | Server tests | Firmware |
|---|---|---|
| espnow-architecture | **45 passed** (`python -m pytest`) | PlatformIO available; all 6 envs build (`esp32dev`, `central`, `node-1`…`node-4`) on Arduino core 3.3.12 / ESP-IDF 5.5.5, no warnings. Needs a local `include/link_key.h` (gitignored) |
| main | **33 passed** | All 4 envs build (`esp32dev`, `wifi_test`, `mqtt_test`, `node`), no warnings. They need a `secrets.h`; for the build a copy of `secrets.example.h` was put in a temporary worktree, main itself was not changed |

## Problems, most important first

Fixed in this audit (each its own commit on espnow-architecture):

| # | Problem | Where | Fix |
|---|---|---|---|
| P1 | Serial lines cut in two: pyserial `readline()` returns a partial line when its 1 s timeout ends mid-line; a 1.4 KB packet takes ~120 ms at 115200 baud, so some scan packets were silently dropped | `serial_ingest.SerialIngest._run` | Buffer until newline (4 KB cap); regression test |
| P2 | CSV formula injection: a BLE device named `=HYPERLINK(...)` (chosen by a student) runs as a formula when the exam export is opened in Excel/LibreOffice | `web.export` (also on **main**, not fixed there) | Prefix `= + - @ tab CR` cells with `'`; test |
| P3 | ESP-NOW signing weaknesses from security review: relay/redirect, replay of old-central recordings, duplicates inside the 10 s window, 60 s escape accepting same-boot old counters | `espnow_link.h`, `node.cpp`, `central.cpp` | Sender MAC in the HMAC, monotonic boot number in NVS, duplicate-tag filter, escape only for a lower boot number |
| P4 | Leftovers: "LWT" docstring, misplaced comment, Step 04 test count, Step 03 `free_heap` hint | `engine.py`, Steps 03/04 | Fixed |

Open, need your decision (not changed):

| # | Topic | Report says | Code does | Options |
|---|---|---|---|---|
| D1 | Encryption of node → Pi data | 7.2: link must be encrypted (TLS/SSL) if on Wi-Fi | Not on Wi-Fi any more; ESP-NOW packets are signed, **not encrypted**: anyone nearby can read which MACs/RSSI the nodes see | (a) keep signing only, explain in GP2 that the data is not secret and the risk was forgery; (b) add ESP-NOW encryption (PMK/LMK, unicast only, needs per-peer keys and the central's MAC on nodes) |
| D2 | Audio profile as a rule | 4.6 lists it as a criterion for "suspicious" | `audio_only` off by default: any near + persistent device alerts (phones = medium, audio = high) | (a) keep (catches phones too, more false alarms); (b) default `audio_only = true` (matches the report, misses non-audio cheating devices) |
| D3 | Dashboard over HTTPS | 7.2 network security | Plain HTTP on the hotspot/Wi-Fi; HTTPS via nginx is an optional manual step (9.2) | (a) keep optional; (b) make the installer set up nginx + self-signed cert |
| D4 | MAC randomisation | 4.2: detection "regardless of address randomisation" | Works by location + persistence, but each new MAC is a new device (new alert, whitelist lost) | (a) document the limit in GP2 (already in Step 6.4); (b) build device "fingerprints" (name/manufacturer/position) to merge rotated MACs — real work |
| D5 | One shared team key | — | One key for all boards; a stolen board leaks it | (a) keep; (b) per-board keys (more provisioning) |
| D6 | Retention period | 7.1: erase "the minute cheating has been dealt with" | Auto purge 7 days after a session ends + manual clear | (a) keep 7 days; (b) shorter default; whitelist and user accounts are never purged |
| D7 | GP2 text vs. new architecture | 5.1.3, 5.1.4, 5.2.4, 5.2.5, 7.3, Phase 2 mention MQTT, Wi-Fi, "nodes do not transmit" | ESP-NOW + central + USB | Update these sections in the GP2 report (Step 10 lists it) |

Minor, no action needed now:

- `nodes.ip` column is unused on the new design; `wifi_rssi` holds the link RSSI (naming only).
- Node `max` and `n` fields are sent but unused by the server.
- The central's duplicate filter remembers 128 packets; enough for ~6 nodes (comment in `central.cpp` says when to raise it).

## Limits of this audit

- Real hardware was not available: ESP-NOW range and loss, BLE/ESP-NOW coexistence, and the central not resetting when the Pi opens the port are untested (Step 3.6 lists the checks).
- **Diagrams not checked:** the use case diagram (Figure 1), the flow charts (6.2.1 ESP32, 6.2.1 Raspberry Pi) and the sequence diagrams (6.3) are images in the PDF. No PDF renderer was available on this machine (poppler missing, installing PyMuPDF failed on the network), so only the text of the report was compared. The use cases were checked from their text (6.1.1, 6.1.2). The node loop matches the flow the original firmware cites as "report 6.2.1 ESP32" (init passive BLE → connect → scan → threshold → send), with "connect Wi-Fi/MQTT" replaced by "start ESP-NOW, wait for the central's beacon". Please compare the diagrams by eye.
- The firmware has no unit tests; the HMAC/replay logic was checked by reading and building, not by running it.
