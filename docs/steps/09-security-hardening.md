# Step 9: Security hardening

**Goal:** the deployed system meets the security and privacy constraints of Chapter 7.
**Report:** Phase 5 (January 2027), sections 7.1 and 7.2.

## Already in place after Steps 2–4

| Constraint | How |
|---|---|
| Nodes are not on any network | Nodes and central use ESP-NOW only; they join no Wi-Fi, so there is no network password to leak and nothing for a student to connect to |
| Forged or replayed radio packets are dropped | Every ESP-NOW packet is signed with the team key (HMAC-SHA256) and must be recent (9.1) |
| Malformed or hostile radio packets cannot break the server | The central turns every packet into exactly one line; `serial_ingest.py` drops anything that is not valid JSON or has a bad node id (letters, digits, `-`, `_`, max 32) |
| Unknown nodes cannot move positions | A node id the server does not know is registered **disabled** and is not used for positioning until an admin places it |
| Dashboard login | Hashed passwords (Werkzeug PBKDF2), two roles, admin-only configuration |
| CSRF | Every POST needs the per-session token |
| Socket.IO only for logged-in users | Connection is refused otherwise |
| Data minimisation (7.1) | Only MAC, name, RSSI and advertisement hints are stored. No connection, no payload, no audio |
| Retention (7.1) | Per-session clear, "clear all", automatic purge after `retention_days` |
| Anti-spoofing (7.2) | Alerts are warnings that a proctor must confirm physically |

## 9.1 Signed ESP-NOW packets (team key)

ESP-NOW itself has no authentication: anyone with an ESP32 near the hall can send packets on the same channel. Without protection they could inject fake scans for `node-1`, or broadcast a fake beacon that changes the nodes' threshold or makes them send to their board instead of the central.

So every packet is signed with a **team key**, in both directions:

| Packet | Signed by | Checked by | Also checked |
|---|---|---|---|
| Beacon (settings), central → nodes | central | every node | newer than the last beacon (power-up number, then counter), so an old beacon cannot be replayed |
| Scan / heartbeat, node → central | node | central, before anything reaches the Pi | echoes one of the central's last 5 beacons (~10 s) and is not a copy of a packet already forwarded, so recorded packets cannot be replayed |

How it works (`esp32-node/include/espnow_link.h`): after the JSON, each packet carries the central's power-up number (4 bytes), a beacon counter (4 bytes) and the first 16 bytes of HMAC-SHA256(key, sender MAC + JSON + number + counter). A wrong or missing signature is dropped. Because the sender's MAC is signed, a valid packet re-sent from another board fails the check, so nobody can redirect the nodes to a relay. The JSON itself is not encrypted: the scan data is not secret, it only must not be forged.

**Set the key:** Step 3.2. In short: make 32 random bytes, put them in `esp32-node/include/link_key.h` (copied from `link_key.example.h`), use the same file for the central and every node. `link_key.h` is in `.gitignore`.

**Keep the key secret:**

- Share it only with the team, by a private channel. Never commit it, never paste it in an issue, a screenshot or the report.
- Anyone with the key can sign fake packets. Anyone with physical access to a board can read the key out of its flash. Mount the nodes out of reach (9.5).
- If the key leaks or a board is lost: make a new key and reflash **all** boards.

**What it does not stop:**

- **Radio jamming** or flooding channel 1: nodes then show **offline** on the dashboard within 30 s. Treat it as an incident.
- **Replacing the central board:** the central keeps a power-up number in its flash that goes up on every restart, and nodes follow only a higher number, so recordings of old beacons never beat the live central and a restart is picked up at once. A **new** board starts again from 1: nodes accept it after the old central has been silent for 60 s. Someone replaying old beacons during such a minute of silence can only keep nodes waiting until the real central comes back.
- **Duplicate check limit:** the central remembers the last 128 packets; a replay older than that is still rejected by the 10 s beacon window.
- Students' own BLE devices are still only *detected*: alerts are warnings that a proctor checks physically (report 7.2).

**Watching for attacks:** the central prints `{"central":"rejected","bad_tag":N,"too_old":M,...}` every 10 s when it dropped packets, and the server logs it as a warning (`journalctl -u bluehanded`). `bad_tag` means a board with another key or a forged packet; `too_old` means a node far from the central or a replay. To find the sender, stop the service and watch the raw lines with miniterm (Step 3.5).

Future work for the final report: one key per board instead of one team key (a stolen board then only exposes its own key), and ESP-NOW encryption (PMK/LMK) to hide the scan data too.

## 9.2 HTTPS for the dashboard (recommended)

The dashboard is plain HTTP on port 5000, so anyone on the same hotspot or Wi-Fi could read it. Put it behind nginx with a self-signed certificate:

```bash
sudo apt install -y nginx
sudo openssl req -x509 -newkey rsa:2048 -nodes -days 825 -subj "/CN=bluehanded.local" \
  -addext "subjectAltName=DNS:bluehanded.local" \
  -keyout /etc/nginx/bluehanded.key -out /etc/nginx/bluehanded.crt
```

`/etc/nginx/sites-available/bluehanded`:

```nginx
server {
    listen 443 ssl;
    ssl_certificate     /etc/nginx/bluehanded.crt;
    ssl_certificate_key /etc/nginx/bluehanded.key;
    location / {
        proxy_pass http://127.0.0.1:5000;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header Host $host;
    }
}
```

Enable it (`sudo ln -s /etc/nginx/sites-available/bluehanded /etc/nginx/sites-enabled/ && sudo systemctl reload nginx`), set `[web] host = "127.0.0.1"` in `config.toml` so Flask is only reachable through nginx, and import `bluehanded.crt` as a trusted certificate on the proctors' laptops.

## 9.3 Network (the Pi's Wi-Fi only)

- Only the Pi uses Wi-Fi, and only for SSH and the dashboard. Use a phone hotspot with WPA2/WPA3 and a strong password that students do not know, or a staff Wi-Fi.
- Do not use an open or student Wi-Fi during an exam.
- The system keeps working if the Pi loses Wi-Fi: scanning, detection and logging go on through the central's USB cable; only the dashboard is unreachable until the Pi is back on the network.

## 9.4 Raspberry Pi

```bash
sudo passwd <user>                         # strong password
sudo apt install -y unattended-upgrades ufw
sudo ufw allow 22/tcp; sudo ufw allow 443/tcp   # add 5000/tcp only if you do not use nginx
sudo ufw enable
```

Prefer SSH keys and disable password login in `/etc/ssh/sshd_config` (`PasswordAuthentication no`).

## 9.5 Physical

- Mount nodes high or inside small enclosures, cable-tied, out of students' reach (report 7.2).
- Keep the Pi and the central in the invigilator area or a locked cabinet. A long USB cable lets you place the central higher or nearer the middle of the hall for a better radio link.
- A node going offline during an exam shows on the dashboard: treat it as an incident and check it.

## Done when

- Dashboard over HTTPS (or at least on a closed, password-protected hotspot or Wi-Fi).
- All boards run with your own team key (not the example), the key is not in Git, and everyone knows what an offline node or a `rejected` warning during an exam means (9.1).
- Pi firewall on, default passwords changed.
