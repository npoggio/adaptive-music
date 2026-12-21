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
  TOPIC="adaptive-music-$(python3 -c 'import secrets; print(secrets.token_hex(10))')"
  printf '\nNTFY_TOPIC=%s\n' "$TOPIC" >> .env
fi
TOPIC="$(grep '^NTFY_TOPIC=' .env | cut -d= -f2 | tr -d '\r')"

echo "== Heart rate token"
if ! grep -q '^HEALTH_TOKEN=' .env; then
  printf '\nHEALTH_TOKEN=%s\n' "$(python3 -c 'import secrets; print(secrets.token_hex(12))')" >> .env
fi
HEALTH_TOKEN="$(grep '^HEALTH_TOKEN=' .env | cut -d= -f2 | tr -d '\r')"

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
SERVICES="adaptive-music-logger adaptive-music-checkin adaptive-music-heart adaptive-music-context"
make_service adaptive-music-logger logger.py "Adaptive Music: Spotify logger"
make_service adaptive-music-checkin phone_checkin.py "Adaptive Music: phone check-ins"
make_service adaptive-music-heart "heart_import.py --watch" "Adaptive Music: heart rate receiver"
make_service adaptive-music-context "context.py --watch" "Adaptive Music: place and activity"
sudo systemctl daemon-reload
sudo systemctl enable -q $SERVICES
sudo systemctl restart $SERVICES

sleep 8
echo
for s in $SERVICES; do echo "$s: $(systemctl is-active "$s" || true)"; done
echo
echo "Pi time zone: $(timedatectl show -p Timezone --value)  (check-ins use it for 09:00-23:00)"
echo "  wrong? sudo timedatectl set-timezone Europe/Amsterdam   (your zone), then run this again"
echo
echo "ntfy topic (same as before if you came from the laptop, then nothing to do):"
echo "    $TOPIC"
echo
echo "In Health Auto Export, replace the URL in every automation with:"
echo "    http://$(hostname).local:8771/health?token=$HEALTH_TOKEN"
echo "  (this name keeps working if the Pi's IP address changes)"
echo
echo "Test:  cd ~/adaptive-music && .venv/bin/python phone_checkin.py --now"
echo "Logs:  tail -f ~/adaptive-music/data/*.log"
