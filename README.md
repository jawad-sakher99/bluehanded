# Blue-Handed

Detection and Localization of Unauthorized Wireless Devices.

## About

Blue-Handed is an anti-cheat system for exam halls. ESP32 nodes passively scan Bluetooth Low Energy (BLE) signals and send them over ESP-NOW to a central ESP32 plugged into a Raspberry Pi by USB. The Pi estimates the location of suspicious devices and alerts the proctor on a web dashboard.


## Team

- Yanal Al-Qudah
- Rashida Khraise
- Yazan Nayfeh
- Jawad Bani Amer

## Structure

- `docs/`: project report and documents
  - `docs/steps/`: **step-by-step build guide**, start with [Step 0: Overview](docs/steps/00-overview.md)
- `esp32-node/`: ESP32 firmware (PlatformIO project, Arduino core 3.x / ESP-IDF 5.5)
  - `src/node.cpp`: scanner node firmware (envs `node-1` … `node-4`, one per board)
  - `src/central.cpp`: central firmware, ESP-NOW ⇄ USB serial bridge (env `central`)
  - `src/main.cpp`: BLE scan bench test (env `esp32dev`)
- `server/`: Raspberry Pi application (Python): serial ingest, Kalman filter, multilateration, detection rules, SQLite, Flask + Socket.IO dashboard

## Architecture

```
scanner nodes ──ESP-NOW──► central ESP32 ──USB cable──► Raspberry Pi ──Wi-Fi (hotspot / home)──► dashboard
```

The ESP32 boards join no Wi-Fi network; they share one team key that signs every ESP-NOW packet. The Pi's Wi-Fi is only used for SSH and the dashboard. Details in [Step 0](docs/steps/00-overview.md).

## Quick start (no hardware needed)

```bash
cd server
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
python -m bluehanded create-user admin --role admin
python -m bluehanded serve --simulate      # open http://localhost:5000
python -m pytest                           # run the tests
```

`--simulate` runs four fake nodes and five fake devices (hidden earbuds, a phone, an invigilator's watch, a phone in the corridor) so you can see alerts, the live map and the admin pages.

## The build guide

| Step | Guide |
|---|---|
| 0 | [Overview, architecture, message format](docs/steps/00-overview.md) |
| 1 | [Hardware and bench testing](docs/steps/01-hardware-and-bench-testing.md) |
| 2 | [Raspberry Pi server](docs/steps/02-raspberry-pi-server.md) |
| 3 | [ESP32 node and central firmware](docs/steps/03-esp32-node-firmware.md) |
| 4 | [Server and dashboard](docs/steps/04-server-and-dashboard.md) |
| 5 | [Node placement and calibration](docs/steps/05-node-placement-and-calibration.md) |
| 6 | [Localization and detection](docs/steps/06-localization-and-detection.md) |
| 7 | [Running an exam](docs/steps/07-running-an-exam.md) |
| 8 | [Field testing](docs/steps/08-field-testing.md) |
| 9 | [Security hardening](docs/steps/09-security-hardening.md) |
| 10 | [Final report and jury demo](docs/steps/10-final-report-and-demo.md) |

## Bench test programs

The sections below describe the BLE test program used to check each board (Step 1). The final firmware is `src/node.cpp` (environments `node-1` … `node-4`) and `src/central.cpp` (environment `central`), see [Step 3](docs/steps/03-esp32-node-firmware.md).

## Running the test code

Requirements:
- An ESP32 board (ESP32 Dev Module / WROOM-32) and a USB data cable
- Visual Studio Code with the **PlatformIO IDE** extension
- Git

Steps:
1. Clone the repository and open the **`esp32-node`** folder in VS Code (File > Open Folder...). Open this subfolder, not the repository root, because PlatformIO needs the folder that contains `platformio.ini` to show Project Tasks (Build / Upload / Monitor).
2. Wait for PlatformIO to finish setting up (the first time it downloads the ESP32 tools and takes a few minutes).
3. Connect the ESP32 to the computer with the USB cable.
4. Click **Build** to check that the code compiles (PlatformIO icon > Project Tasks > esp32dev > General > Build).
5. Click **Upload** to flash the board. If it hangs on `Connecting......`, see the next section.
6. Click **Monitor** to open the Serial Monitor (115200 baud).

Expected output (the scan repeats about every 7 seconds: 5 seconds of scanning plus a short pause):

```
Scanning...
MAC: aa:bb:cc:dd:ee:ff | Name: (no name) | RSSI: -62 dBm | ~2.1 m
Scan done. Devices seen: 1
```

Notes:
- Keep a Bluetooth device nearby (phone or smartwatch with Bluetooth on), otherwise nothing is listed.
- BLE devices do not have an IP address. The test prints MAC, name (if advertised), RSSI and an approximate distance.
- The distance uses the log-distance path loss model with `RSSI_AT_1M = -60` (measured at 1 m with a phone) and `PATH_LOSS_N = 2.5` (default, not calibrated yet). It is approximate and needs calibration in the real environment. Signals weaker than `MIN_RSSI = -90` dBm are ignored.
- Many modern phones randomize their MAC address, so the same device may appear with different addresses.
- The BLE library uses about 90% of the default flash. The node firmware (BLE + ESP-NOW) therefore uses the bigger `huge_app.csv` partition table.

## Uploading code to the ESP32

If the upload hangs on `Connecting......`, the board is not in download mode. Do this:

1. Click Upload (the arrow icon in PlatformIO's bottom status bar, or the right-arrow button in Arduino IDE).
2. When `Connecting......` appears, press and hold the `BOOT` button on the ESP32.
3. While holding `BOOT`, press and release the `EN` (reset) button.
4. Release `BOOT` once the upload starts (you will see `Writing at 0x...`).

Notes:
- Use a USB cable that supports data, not a charge-only cable.
- If no COM port appears when the board is connected, install the USB-to-serial driver for your board (CP210x or CH340, depending on the board).
- Close the Serial Monitor before uploading, because it can block the port.

## ESP-NOW link test

There is no separate Wi-Fi or MQTT test any more: the real firmware is the test. Flash one board with env `central` and another with env `node-1`, then open the Serial Monitor on the central. Within a few seconds it prints one line per packet from the node:

```
{"central":"ready","mac":"24:6F:28:AA:BB:00","channel":1,"espnow_version":2}
{"rssi":-41,"from":"24:6f:28:aa:bb:01","msg":{"t":"scan","node":"node-1","seq":3,"uptime":12,"devices":[...]}}
```

No network name or password. The only setup is the **team key** that signs every ESP-NOW packet: copy `esp32-node/include/link_key.example.h` to `link_key.h` and put your key in it (same file on every board, never committed). Full instructions in [Step 3](docs/steps/03-esp32-node-firmware.md), security details in [Step 9.1](docs/steps/09-security-hardening.md).
