# Step 0: Overview and roadmap

This folder turns the GP1 report (`docs/GP REPORT.pdf`) into a build plan. Each file is one step you take, in order. Every step says what you need, what to do, and how you know it worked.

## What we are building

```
 ESP32 scanner node x3-6  ──ESP-NOW──►  central ESP32  ──USB cable──►  Raspberry Pi 4
   node.cpp                              central.cpp     (serial)        ├─ serial_ingest.py  read scans, send node config
   BLE passive scan                      ESP-NOW ⇄ serial bridge         ├─ engine.py         Kalman → distance → position → rules → alerts
                                                                          ├─ db.py             SQLite (readings, devices, alerts, whitelist)
                                                                          └─ web.py            Flask + Socket.IO dashboard
                                                                                     │  (Pi's own Wi-Fi: phone hotspot or home Wi-Fi)
                                                               Proctor's browser ◄───┘  live map, alerts + sound, verify, export
```

- The **scanner nodes** listen to BLE advertisements and send what they heard to the central with **ESP-NOW**, Espressif's direct radio link between ESP32s. No Wi-Fi network, no router, no passwords on the boards.
- The **central** is one more ESP32, plugged into the Pi with a USB cable. It forwards every ESP-NOW packet to the Pi as one line of JSON on the serial port, and broadcasts the dashboard settings back to the nodes.
- The **Raspberry Pi's Wi-Fi is free**: join it to a phone hotspot or your home Wi-Fi, then SSH into it and open the dashboard from any laptop or phone on that network.

| Report requirement | Where it is implemented |
|---|---|
| Passive BLE scanning, MAC + RSSI extraction (2, 4.2, 5.1.1) | `esp32-node/src/node.cpp` |
| RSSI threshold on the node (flow chart 6.2.1) | `node.cpp` `minRssi`, set from the dashboard |
| Node → server transport (5.1.3, Phase 2) | ESP-NOW (`node.cpp`) → central ESP32 (`central.cpp`) → USB serial → `server/bluehanded/serial_ingest.py` |
| 1D Kalman filter (4.4) | `server/bluehanded/rssi.py` `Kalman1D` |
| Log-distance path loss + calibration (4.3, objective 2) | `rssi.py` `PathLossModel`, `fit_path_loss`; Admin > Calibration |
| Weighted least squares multilateration (4.5, Phase 3) | `server/bluehanded/localization.py` (WLS + Gauss-Newton) |
| Suspicious device rules: proximity, audio profile, persistence, whitelist (4.6) | `engine.py` `tick()`, `profiles.py` |
| SQLite storage (5.2.3) | `server/bluehanded/db.py` |
| Flask + Flask-SocketIO dashboard, map, Chart.js graphs (5.2.2) | `web.py`, `templates/`, `static/js/` |
| Login, monitor, alert (visual + audible), device details, verification (6.1.1) | Dashboard + Alert log |
| Configure nodes, thresholds, export logs, clear data (6.1.2) | Admin page |
| Heatmap (Chapter 9, Yazan) | Dashboard "Heatmap" toggle |
| Security: dashboard login, no network for the nodes, input checks (7.2, Phase 5) | Step 9 |
| Data retention / clearing (7.1) | Admin > Exam sessions, `retention_days` |

## The steps

| Step | File | Report phase | Owner (Chapter 9) |
|---|---|---|---|
| 1 | [Hardware and bench testing](01-hardware-and-bench-testing.md) | Phase 1, Jul 2026 | Yanal |
| 2 | [Raspberry Pi server](02-raspberry-pi-server.md) | Phase 1–2 | Rashida |
| 3 | [ESP32 node and central firmware](03-esp32-node-firmware.md) | Phase 2, Sep 2026 | Yanal |
| 4 | [Server and dashboard](04-server-and-dashboard.md) | Phase 3–4 | Rashida, Jawad |
| 5 | [Node placement and calibration](05-node-placement-and-calibration.md) | Phase 3, Nov 2026 | Yazan |
| 6 | [Localization and detection tuning](06-localization-and-detection.md) | Phase 3 | Yazan |
| 7 | [Running an exam](07-running-an-exam.md) | Phase 4, Dec 2026 | Jawad |
| 8 | [Field testing](08-field-testing.md) | Phase 5, Jan 2027 | all |
| 9 | [Security hardening](09-security-hardening.md) | Phase 5 | Rashida, Yanal |
| 10 | [Final report and jury demo](10-final-report-and-demo.md) | Phase 6, Feb 2027 | Jawad |

You can do Step 4 first with no hardware at all: `python -m bluehanded serve --simulate` runs the full system with four fake nodes and five fake devices.

## Repository layout

```
docs/steps/          these guides
esp32-node/          PlatformIO project (Arduino core 3.x / ESP-IDF 5.5)
  src/node.cpp       scanner node firmware  (envs: node-1, node-2, node-3, node-4)
  src/central.cpp    central firmware       (env: central)
  src/main.cpp       BLE scan test          (env: esp32dev)
  include/espnow_link.h   ESP-NOW channel and setup shared by node and central
server/              Raspberry Pi application (Python)
  bluehanded/        the package (engine, web, db, serial ingest, ...)
  tests/             pytest suite
  deploy/            install script, systemd unit
  config.example.toml
```

## Message format (contract between firmware and server)

All messages are JSON. Over the radio, each packet also carries a signature after the JSON (24 bytes: the central's power-up number, its beacon counter, and an HMAC-SHA256 tag made with the team key over the sender's MAC, the JSON and both numbers, see Step 9.1); the central checks it and strips it, so the Pi only ever sees the JSON. ESP-NOW v2 (ESP-IDF 5.4+) carries up to 1470 bytes per packet; a node fills each packet up to 1400 bytes and sends several packets when it hears many devices.

**Node → central (ESP-NOW)**, one scan batch per scan cycle:

```json
{"t": "scan", "node": "node-1", "seq": 42, "uptime": 360,
 "devices": [
   {"mac": "d4:3a:2c:11:22:01", "rssi": -67, "max": -63, "n": 9, "addr_type": "random",
    "name": "Galaxy Buds2", "appearance": 2369, "uuids": ["0000184e-0000-1000-8000-00805f9b34fb"],
    "company_id": 117, "mfg_type": 1}
 ]}
```

`rssi` is the mean over the scan window. Only `mac` and `rssi` are required.

Heartbeat every 10 s: `{"t":"status","node":"node-1","status":"online","uptime":360,"fw":"2.1.0","min_rssi":-90,"free_heap":180000,"tx_fail":0}`. There is no "last will": the server marks a node offline when it has heard nothing from it for 30 s.

**Central → Pi (USB serial, 115200 baud)**, one line per valid ESP-NOW packet. The central does not parse the node's JSON, it wraps it and adds the radio signal strength of the link (`rssi`, shown as "link" on the dashboard) and the sender's MAC:

```
{"rssi":-48,"from":"24:6f:28:aa:bb:01","msg":{"t":"scan","node":"node-1",...}}
{"central":"ready","mac":"24:6F:28:AA:BB:00","channel":1,"espnow_version":2,"boot":7}    ← at boot
{"central":"rejected","bad_tag":3,"too_old":0,"queue_full":0}                   ← every 10 s, only if it dropped packets
```

**Pi → central → nodes**: the server writes `{"min_rssi": -90, "scan_seconds": 3}` + newline to the serial port when it connects, when the central reboots and when an admin changes the settings. The central broadcasts the last config it received every 2 s, wrapped as `{"cfg":{"min_rssi": -90, "scan_seconds": 3}}`. That broadcast is also the **beacon** (the `cfg` key tells it apart from node packets, which are signed with the same key): a node learns the central's MAC address from it, then sends to the central directly (unicast is acknowledged and retried by the radio). A node sends nothing before it has a valid beacon.
