# Step 2: Raspberry Pi server

**Goal:** the Pi runs the Blue-Handed server as a service and reads the central ESP32 on its USB port.
**Report:** Phase 1–2, sections 5.1.3, 5.2.7.

The Pi needs no broker and no access point. Its Wi-Fi is only for you: SSH and the dashboard, over a phone hotspot or home Wi-Fi (Step 1.3). The scan data comes in through the USB cable of the central ESP32 (Step 3).

## 2.1 Get the code on the Pi

```bash
sudo apt install -y git
git clone https://github.com/jawad-sakher99/bluehanded.git
cd bluehanded/server
```

## 2.2 Run the installer

```bash
./deploy/install_pi.sh
```

It does four things (you can read the script; it is short):

1. Installs `python3-venv`, `sqlite3`, `openssl`.
2. Creates a Python virtual environment in `server/.venv` and installs `requirements.txt` (Flask, Flask-SocketIO, pyserial, NumPy).
3. Creates `config.toml` from `config.example.toml` with a random `secret_key`.
4. Adds your user to the `dialout` group (needed to open the serial port), then installs and enables the `bluehanded` systemd service.

Log out and back in (or reboot) once so the new `dialout` group applies to your SSH session too.

## 2.3 Find the central's serial port

Flash the central first (Step 3.2), then plug it into any USB port of the Pi:

```bash
ls /dev/serial/by-id/
# usb-Silicon_Labs_CP2102_USB_to_UART_Bridge_Controller_0001-if00-port0
```

Boards with a CP2102 or CH340 chip appear as `/dev/ttyUSB0`, boards with native USB as `/dev/ttyACM0`. The `/dev/serial/by-id/...` name never changes, even if you plug other USB devices in, so prefer it.

Check that data arrives (stop the service first, only one program can open the port):

```bash
sudo systemctl stop bluehanded
.venv/bin/python -m serial.tools.miniterm /dev/ttyUSB0 115200      # Ctrl+] to quit
```

You see `{"rssi":...,"msg":{"t":"scan",...}}` lines once a node is running. Press the central's `EN` button to see the `{"central":"ready",...}` line.

## 2.4 Edit config.toml

```bash
nano config.toml
```

- `[serial] port` = the port from 2.3, e.g. `"/dev/serial/by-id/usb-Silicon_Labs_CP2102_..."`.
- `[room] width / height` = your hall size in metres. `x` goes left → right when you stand at the front facing the students, `y` goes front → back.
- `[[nodes]]`: you can leave the four corners for now and fix the positions in Step 5 from the dashboard.

## 2.5 Create the first account and start the service

```bash
.venv/bin/python -m bluehanded -c config.toml create-user admin --role admin
.venv/bin/python -m bluehanded -c config.toml create-user proctor1 --role proctor
sudo systemctl start bluehanded
journalctl -u bluehanded -f        # Ctrl+C to stop watching
```

You should see `Central connected on /dev/...` and `Dashboard on http://0.0.0.0:5000`. Without the central plugged in, the log says `Central not available ... retrying in 3 s` and the server keeps retrying: plug it in at any time.

Open `http://bluehanded.local:5000` (or `http://<pi-ip>:5000`) from a laptop or phone on the same hotspot or Wi-Fi, and log in.

## 2.6 Test the server without ESP32s

```bash
sudo systemctl stop bluehanded
.venv/bin/python -m bluehanded -c config.toml serve --simulate
```

`--simulate` does not open the serial port; it feeds four fake nodes and five fake devices straight into the engine. Within about 15 seconds the dashboard shows the nodes online, devices on the map and alerts. Stop it with Ctrl+C and `sudo systemctl start bluehanded` again.

## Useful commands

| Task | Command |
|---|---|
| Restart server | `sudo systemctl restart bluehanded` |
| Server logs | `journalctl -u bluehanded -f` |
| Watch the raw serial lines | `sudo systemctl stop bluehanded && .venv/bin/python -m serial.tools.miniterm /dev/ttyUSB0 115200` |
| Pi's IP address | `hostname -I` |
| Join another Wi-Fi | `sudo nmcli device wifi connect "<name>" password "<password>"` |
| Update code | `cd ~/bluehanded && git pull && sudo systemctl restart bluehanded` |
| Open the database | `sqlite3 server/bluehanded.db` |

## Done when

- `systemctl status bluehanded` is `active (running)` and survives a reboot.
- The log shows `Central connected` with the central plugged in.
- The simulator shows devices and alerts on the dashboard.
