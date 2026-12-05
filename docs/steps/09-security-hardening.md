# Step 9: Security hardening

**Goal:** the deployed system meets the security and privacy constraints of Chapter 7.
**Report:** Phase 5 (January 2027), sections 7.1 and 7.2.

## Already in place after Steps 2–4

| Constraint | How |
|---|---|
| Nodes are not on any network | Nodes and central use ESP-NOW only; they join no Wi-Fi, so there is no network password to leak and nothing for a student to connect to |
| Malformed or hostile radio packets cannot break the server | The central turns every packet into exactly one line; `serial_ingest.py` drops anything that is not valid JSON or has a bad node id (letters, digits, `-`, `_`, max 32) |
| Unknown nodes cannot move positions | A node id the server does not know is registered **disabled** and is not used for positioning until an admin places it |
| Dashboard login | Hashed passwords (Werkzeug PBKDF2), two roles, admin-only configuration |
| CSRF | Every POST needs the per-session token |
| Socket.IO only for logged-in users | Connection is refused otherwise |
| Data minimisation (7.1) | Only MAC, name, RSSI and advertisement hints are stored. No connection, no payload, no audio |
| Retention (7.1) | Per-session clear, "clear all", automatic purge after `retention_days` |
| Anti-spoofing (7.2) | Alerts are warnings that a proctor must confirm physically |

## 9.1 Known limit: ESP-NOW packets are not authenticated

Anyone with an ESP32 near the hall can send ESP-NOW packets on the same channel. Someone who knows the protocol and the node ids could inject fake scans for `node-1`, or broadcast a fake beacon that makes the nodes send to their board instead of the central. The effects are wrong positions, missed or false alerts, or nodes showing offline; never access to the Pi or the data.

What protects you today:

- Alerts are always checked physically by a proctor (report 7.2).
- A node that stops reaching the central shows **offline** on the dashboard within 30 s: treat it as an incident.
- Every line from the central carries the sender's `from` MAC: watch it with miniterm (Step 3.4) to investigate. The server log names the `from` MAC of every packet it rejects.

Future work for the final report: ESP-NOW encryption (a PMK on every board and an LMK per node–central pair; encrypted unicast only, so the beacon would stay broadcast), or a signature over each message with a key flashed per board.

## 9.2 HTTPS for the dashboard (recommended)

The dashboard is plain HTTP on port 5000, so anyone on the same hotspot or Wi-Fi could read it. Put it behind nginx with a self-signed certificate:

```bash
sudo apt install -y nginx
sudo openssl req -x509 -newkey rsa:2048 -nodes -days 825 -subj "/CN=bluehanded.local"   -addext "subjectAltName=DNS:bluehanded.local"   -keyout /etc/nginx/bluehanded.key -out /etc/nginx/bluehanded.crt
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
- Everyone on the team knows the ESP-NOW limit (9.1) and what an offline node during an exam means.
- Pi firewall on, default passwords changed.
