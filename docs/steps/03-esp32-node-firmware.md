# Step 3: ESP32 node and central firmware

**Goal:** every scanner node runs the node firmware with its own id, the central runs the central firmware on the Pi's USB port, and every node shows up online on the dashboard.
**Report:** Phase 2 (September 2026), flow chart 6.2.1 ESP32, sections 4.2, 5.2.5.

## How the boards talk

```
 node-1 ─┐
 node-2 ─┼──ESP-NOW (2.4 GHz, channel 1)──►  central ──USB cable──► Raspberry Pi
 node-3 ─┤                                    ◄── config broadcast every 2 s
 node-4 ─┘
```

- **ESP-NOW** is a direct radio link between ESP32 boards, built into the chip. There is no Wi-Fi network to join, no router, no SSID and no network password.
- Every board must use the same radio channel: `ESPNOW_CHANNEL` in `esp32-node/include/espnow_link.h` (default 1). Change it there if you change it, then reflash **all** boards.
- Nobody types a MAC address either. The central broadcasts the dashboard settings every 2 s. A node learns the central's address from that broadcast (the "beacon") and from then on sends to it directly, which the radio acknowledges and retries. A node sends nothing until it has heard a valid beacon.
- **Every packet is signed** with a shared **team key** (HMAC-SHA256), in both directions. The key lives in `esp32-node/include/link_key.h`, which Git ignores, and must be the same on the central and every node (3.2). Packets without a valid signature are dropped, so a board without the key cannot send fake scans or fake settings. Details in Step 9.1.

The project needs the **Arduino core 3.x (ESP-IDF 5.5)**, which `platform = espressif32@8.0.0` in `platformio.ini` installs. ESP-NOW v2 in IDF 5.4+ carries up to 1470 bytes per packet; older cores (2.x, IDF 4.4) have a different ESP-NOW API and only 250 bytes, and will not build this code.

## What the node firmware does

`esp32-node/src/node.cpp`, PlatformIO environments **`node-1`, `node-2`, `node-3`, `node-4`**:

1. Starts the BLE stack in **passive** mode (it never transmits scan requests, it only listens to advertisements on channels 37/38/39).
2. Starts the Wi-Fi radio without joining any network, sets the ESP-NOW channel, and starts ESP-NOW.
3. Loop:
   - Scans for `scan_seconds` (default 3 s). Every advertisement with RSSI ≥ `min_rssi` is collected per MAC: mean and max RSSI, packet count, name, address type, appearance, service UUIDs, manufacturer id.
   - Sends the batch as JSON (`{"t":"scan",...}`, format in Step 0) to the central, splitting it into several packets of up to 1400 bytes when many devices are around.
   - Every 10 s sends a heartbeat (`{"t":"status",...}`).
   - Checks the signature of the central's beacon and that it is newer than the last one, then applies its settings. When an admin changes the threshold or scan time in the dashboard, every node gets it within 2 s and saves it in flash.

BLE and the Wi-Fi radio together are too big for the default partition, so the node environments use `huge_app.csv` (3 MB app, no over-the-air updates).

## What the central firmware does

`esp32-node/src/central.cpp`, environment **`central`**. Its only setting is the team key; it has no BLE:

- It checks every ESP-NOW packet: valid signature, and it must echo one of the central's last 5 beacons (~10 s), and it must not be a copy of a packet it already forwarded, so recorded packets cannot be replayed. Bad packets are counted, and every 10 s it prints `{"central":"rejected","bad_tag":3,"too_old":0,...}` if there were any.
- Every valid packet is printed on the USB serial port (115200 baud) as one JSON line: `{"rssi":-48,"from":"<node MAC>","msg":<the node's JSON>}`.
- Every line the Pi writes to it (the settings) is broadcast to the nodes at once, then every 2 s.
- At boot it prints `{"central":"ready",...}` so the server re-sends the settings.

## 3.1 Set up PlatformIO (once per laptop)

1. Install Visual Studio Code and the **PlatformIO IDE** extension.
2. Open the **`esp32-node`** folder (File > Open Folder...), not the repository root.
3. Wait for PlatformIO to download the ESP32 platform the first time (several minutes).

Each board's id comes from the environment you flash, not from a file you edit. The environments are listed in `platformio.ini`:

| Environment | Flash it on | Source |
|---|---|---|
| `central` | the board plugged into the Pi (label `C`) | `src/central.cpp` |
| `node-1` … `node-4` | scanner board `N1` … `N4` | `src/node.cpp` with `NODE_ID` = `"node-1"` … `"node-4"` |
| `esp32dev` | any board, bench test only (Step 1) | `src/main.cpp` |

More than four nodes: copy the `[env:node-4]` block in `platformio.ini`, rename it `node-5` and change the id. Add the node to `config.toml` or place it in Admin > Nodes.

## 3.2 Set the team key (once per team)

One person makes the key and shares it privately with the team (not in Git, not in a group chat with students):

1. Make a random key; this prints 32 bytes ready to paste:

```bash
python -c "import secrets; print(', '.join(f'0x{b:02x}' for b in secrets.token_bytes(32)))"
```

2. Copy `esp32-node/include/link_key.example.h` to `esp32-node/include/link_key.h`.
3. In `link_key.h`, replace the 32 `0x00` values with your key.
4. Everyone who flashes boards puts the **same** `link_key.h` in their own copy of the repository.

`link_key.h` is in `.gitignore`, so it is never committed. Without it the build stops with `Missing include/link_key.h`; with the all-zero example key the firmware refuses to start and prints `LINK_KEY is still the example key`.

To change the key (e.g. if it leaked): make a new one and reflash **all** boards, central included. A board with an old key is ignored: the central counts its packets as `bad_tag`, and a node with an old key never prints `Central found`.

## 3.3 Flash the central

1. Plug the board labelled `C` into your laptop.
2. PlatformIO Project Tasks → **central** → General → **Upload** (hold `BOOT` if it hangs on `Connecting...`, see README).
3. **Monitor**. Press `EN` to reset; expected:

```
{"central":"ready","mac":"24:6F:28:AA:BB:00","channel":1,"espnow_version":2}
```

`espnow_version` must be 2. Nothing else prints until a node is running.

4. Unplug it from the laptop and plug it into the Pi (Step 2.3). It is powered by the Pi's USB port.

Command line: `cd esp32-node && pio run -e central -t upload && pio device monitor`.

## 3.4 Flash each node

For board `N1`:

1. Plug it into your laptop.
2. Project Tasks → **node-1** → General → **Upload**.
3. **Monitor**. Expected (the central must be powered somewhere, by the Pi or another USB port):

```
=== Blue-Handed node node-1 (fw 2.1.0) ===
MAC 24:6F:28:AA:BB:01, ESP-NOW channel 1, waiting for the central's beacon
Central found: 24:6f:28:aa:bb:00
Scan #1: 7 devices >= -90 dBm, sent to central, 0 failed sends
Scan #2: 8 devices >= -90 dBm, sent to central, 0 failed sends
```

4. Repeat for `N2` with **node-2**, `N3` with **node-3**, `N4` with **node-4**. Flashing the wrong environment gives two boards the same id, and the server mixes their readings: double-check the label.

Command line: `pio run -e node-1 -t upload && pio device monitor` (then `node-2`, ...). `pio run` alone builds every environment.

5. On the dashboard (Nodes panel) each node appears **online**, with `link -50 dBm` (how strongly the central hears it). If you used an id that is not in `config.toml`, it appears as a new node, disabled, at (0, 0): place it in Admin > Nodes (Step 5).

## 3.5 Check the data on the Pi

```bash
sudo systemctl stop bluehanded
cd ~/bluehanded/server && .venv/bin/python -m serial.tools.miniterm /dev/ttyUSB0 115200
```

You should see one `"t":"scan"` line per node every ~3 seconds and a `"t":"status"` line per node every 10 s. Quit with Ctrl+], then `sudo systemctl start bluehanded`.

## 3.6 Robustness checks

| Test | Expected |
|---|---|
| Unplug the central from the Pi for 30 s, plug it back | Server log: `Central not available`, then `Central connected`; nodes keep scanning and their data flows again |
| Reset the central (`EN`) | Server log shows `Central: {'central': 'ready', ...}` and re-sends the settings |
| Power off a node | Dashboard shows it offline within ~30 s |
| Change "Node minimum RSSI" to -80 in Admin > Thresholds | Each node's Serial Monitor prints `Config updated: min_rssi=-80` within 2 s |
| 30+ BLE devices nearby | Several packets per scan cycle, no crash; `free_heap` in the node's `"t":"status"` lines stays stable (watch them with miniterm, 3.5; the dashboard does not show it) |
| Node at the far end of the hall | `tx_fail` in the node log stays 0 or grows slowly; `link` on the dashboard above about -85 dBm |

## Troubleshooting

| Symptom | Fix |
|---|---|
| `NODE_ID is set by the PlatformIO environment` build error | You built `node.cpp` from an environment without an id. Use `node-1` … `node-4` |
| `Sketch too big` / partition error | The node environments set `huge_app.csv`; check your `[env:node-N]` block has `extends = node` |
| Errors about `esp_now_recv_info_t` / `esp_now_send_info_t` | Old Arduino core 2.x. Keep `platform = espressif32@8.0.0` (core 3.x / IDF 5.5) |
| Node prints `NOT sent, no valid beacon yet` | Central not powered, a different `ESPNOW_CHANNEL`, or a **different team key**: reflash all boards from the same code and `link_key.h` |
| `Missing include/link_key.h` build error | Do 3.2 |
| `LINK_KEY is still the example key` on the serial monitor | Put the real key in `link_key.h` (3.2) and reflash |
| Server log: `Central: {'central': 'rejected', 'bad_tag': ...}` | A board with another key (or a foreign ESP-NOW device) is sending. Reflash your boards with the team key; if all are right, see Step 9.1 |
| Server log: `'too_old'` grows | A node missed the central's beacons for over 10 s (e.g. too far away; it recovers by itself), or someone replays recorded packets |
| Spare central board flashed, nodes ignore it for a minute | Normal: a new board starts its power-up number from 1, and nodes take a lower number only after the old central has been silent for 60 s (Step 9.1) |
| `failed sends` keeps growing | Node too far from the central or behind metal; move the central (it can sit on a long USB cable) or the node |
| Central prints nothing | Normal until a node runs; check `espnow_version` is 2 on the `ready` line |
| Server log: `Central not available ... Permission denied` | Your user is not in `dialout` yet: log out and in, or reboot (Step 2.2) |
| Server log: `Central not available ... No such file` | Wrong `[serial] port` in `config.toml`, see `ls /dev/serial/by-id/` |
| Node online but no devices | `min_rssi` too high, or nothing advertising nearby |

## Done when

The central is on the Pi's USB port, all nodes are flashed with unique ids, every node shows online on the dashboard, and the robustness checks pass.
