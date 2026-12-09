# Step 1: Hardware and bench testing

**Goal:** every board works on its own before anything is connected together.
**Report:** Phase 1 (July 2026), sections 5.1.1, 5.1.2, 5.1.4.

## Shopping list

| Item | Qty | Notes |
|---|---|---|
| ESP32 DevKit (WROOM-32, "ESP32 Dev Module") | 5 (+1 spare) | 4 scanner nodes (4 is the minimum for good trilateration in a rectangular hall; the report allows 3–6) + 1 central plugged into the Pi |
| USB data cables (micro-USB or USB-C, match your boards) | 6 | charge-only cables will not flash, and the central needs a data cable to the Pi |
| Power banks, 5 V, 5000 mAh or more | 4 | pick ones that do not auto-switch-off at low current (or use "always on" mode) |
| Raspberry Pi 4 Model B, 4 GB | 1 | |
| Official Pi USB-C power supply 5 V / 3 A | 1 | |
| microSD card, 32 GB, class A1 | 1 | |
| A phone hotspot or any Wi-Fi network | 1 | only for the Pi (SSH and the dashboard); the ESP32 boards do not use Wi-Fi |
| Test BLE devices: a pair of BLE earbuds, a smartwatch, phones | several | for calibration and testing |
| Tape measure (10 m), masking tape, labels | 1 | node positions and calibration distances |
| Optional: USB power meter | 1 | measure node current draw |

## 1.1 Check each ESP32

Do this for every board. Label each one right away: `N1`, `N2`, `N3`, `N4` for the scanner nodes and `C` for the central.

1. Follow the README "Running the test code" section with the `esp32dev` environment.
2. With a phone nearby, the Serial Monitor must show lines like `MAC: ... | RSSI: -62 dBm`.
3. Radio link test: set the team key (Step 3.2), then flash one board with env `central` and another with `node-1` (Step 3). Open the Serial Monitor on the central: within a few seconds it prints `{"rssi":...,"msg":{"t":"scan","node":"node-1",...}}` lines. Swap the roles to test the other boards.

Write the results in a table:

| Board | BLE scan OK | ESP-NOW OK | Notes |
|---|---|---|---|
| N1 | | | |

## 1.2 Measure power and battery life

A node runs BLE scanning and the radio for ESP-NOW all the time (roughly 100–150 mA at 5 V). The central is powered by the Pi's USB port.

1. Flash the final firmware (Step 3) on one board.
2. Put a USB power meter between the power bank and the board, or measure on the bench supply. Note the average current.
3. Battery life ≈ (bank capacity in mAh × 0.8 × 3.7 V / 5 V) / current in mA. A 5000 mAh bank at 130 mA gives about 22 h, much more than an exam.
4. Run a real test: full charge, run until it dies, note the time. Also note whether the power bank cuts off on its own at low current. If it does, use a different model.

## 1.3 Prepare the Raspberry Pi

1. Flash **Raspberry Pi OS (64-bit) Lite** with Raspberry Pi Imager. In the Imager settings set hostname `bluehanded`, a username and password, enable SSH, and enter the Wi-Fi you will use for SSH: your **phone hotspot** (2.4 or 5 GHz, both work for the Pi) or your home Wi-Fi.
2. Boot, connect your laptop to the same hotspot or Wi-Fi, then: `ssh <user>@bluehanded.local`. If `.local` names do not work on your laptop, find the Pi's IP address in the hotspot's "connected devices" list.
3. `sudo apt update && sudo apt full-upgrade -y && sudo reboot`.
4. To add another network later (e.g. the hotspot of a second phone, or the university Wi-Fi): `sudo nmcli device wifi connect "<name>" password "<password>"`. The Pi remembers every network and joins whichever is available.

The Pi does not need a fixed IP address: the ESP32 boards never talk to it over the network, only through the central's USB cable.

## Done when

- Every ESP32 passes the BLE and ESP-NOW tests and is labelled.
- You know each node's current draw and battery life.
- The Pi boots, joins your hotspot or Wi-Fi, and you can SSH into it.
