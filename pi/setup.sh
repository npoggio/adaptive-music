#!/usr/bin/env bash
# One-time setup on the Raspberry Pi. Run from the project folder:
#     bash pi/setup.sh
# Safe to run again (e.g. after copying new code): it updates and restarts.
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT="$(pwd)"
USER_NAME="$(whoami)"

for f in .env .cache; do
  if [ ! -f "$f" ]; then
    echo "Missing $ROOT/$f. Copy it from your PC first (pi/copy_to_pi.ps1 does this)."
    exit 1
  fi
done

echo "== Installing Python packages"
sudo apt-get update -qq
sudo apt-get install -y -qq python3-venv
[ -d .venv ] || python3 -m venv .venv
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -r requirements.txt

echo "== Phone notification topic"
if ! grep -q '^NTFY_TOPIC=' .env; then
  # Random name: anyone who knows a ntfy topic name can read it, so make it unguessable.
  TOPIC="adaptive-music-$(tr -dc 'a-z0-9' < /dev/urandom | head -c 20)"
  printf '\nNTFY_TOPIC=%s\n' "$TOPIC" >> .env
fi
TOPIC="$(grep '^NTFY_TOPIC=' .env | cut -d= -f2)"

echo "== Background services"
make_service() {  # name, script, description
  sudo tee "/etc/systemd/system/$1.service" > /dev/null <<UNIT
[Unit]
Description=$3
Wants=network-online.target
After=network-online.target

[Service]
User=$USER_NAME
WorkingDirectory=$ROOT
ExecStart=$ROOT/.venv/bin/python $ROOT/$2
Restart=always
RestartSec=30

[Install]
WantedBy=multi-user.target
UNIT
}
make_service adaptive-music-logger logger.py "Adaptive Music: Spotify logger"
make_service adaptive-music-checkin phone_checkin.py "Adaptive Music: phone check-ins"
sudo systemctl daemon-reload
sudo systemctl enable -q adaptive-music-logger adaptive-music-checkin
sudo systemctl restart adaptive-music-logger adaptive-music-checkin

sleep 8
echo
systemctl --no-pager --lines=0 status adaptive-music-logger adaptive-music-checkin | grep -E 'service -|Active:'
echo
echo "Pi time zone: $(timedatectl show -p Timezone --value)  (check-ins use it for 09:00-23:00)"
echo "  wrong? sudo timedatectl set-timezone Europe/Amsterdam   (your zone), then run this again"
echo
echo "In the ntfy iPhone app, subscribe to this topic:"
echo
echo "    $TOPIC"
echo
echo "Then test:  .venv/bin/python phone_checkin.py --test"
echo "Logs:       tail -f data/logger.log data/phone_checkin.log"
