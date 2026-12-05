#!/usr/bin/env bash
# One-shot setup of the Blue-Handed server on Raspberry Pi OS (64-bit).
# Run from the server/ folder:  ./deploy/install_pi.sh
set -euo pipefail
cd "$(dirname "$0")/.."
DIR="$(pwd)"
USER_NAME="$(id -un)"

echo "== 1/4 System packages"
sudo apt update
sudo apt install -y python3-venv python3-pip sqlite3 openssl

echo "== 2/4 Python environment"
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r requirements.txt

echo "== 3/4 Config"
if [ ! -f config.toml ]; then
  cp config.example.toml config.toml
  SECRET="$(openssl rand -hex 32)"
  sed -i "s/^secret_key = \"\"/secret_key = \"${SECRET}\"/" config.toml
  echo "   created config.toml (edit room size, node positions, serial port)"
fi

echo "== 4/4 Serial port access and service"
# The central ESP32 shows up as /dev/ttyUSB0 (or ttyACM0), owned by the dialout group.
sudo usermod -aG dialout "${USER_NAME}"
sed -e "s#__DIR__#${DIR}#g" -e "s#__USER__#${USER_NAME}#g" deploy/bluehanded.service \
  | sudo tee /etc/systemd/system/bluehanded.service > /dev/null
sudo systemctl daemon-reload
sudo systemctl enable bluehanded

echo
echo "Next:"
echo "  1. Edit config.toml (room size, nodes, [serial] port: ls /dev/serial/by-id/)"
echo "  2. .venv/bin/python -m bluehanded -c config.toml create-user admin --role admin"
echo "  3. sudo systemctl start bluehanded && journalctl -u bluehanded -f"
echo "  4. Open http://$(hostname -I | awk '{print $1}'):5000"
