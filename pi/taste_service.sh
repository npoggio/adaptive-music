#!/usr/bin/env bash
# Run on the Pi (taste_to_pi.ps1 does it for you): serve the music taste board
# to your home Wi-Fi as a background service, and print the link for your phone.
#     bash pi/taste_service.sh
# Safe to run again; it just restarts the board and shows the link again.
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT="$(pwd)"
[ -f .env ] || { echo "Missing $ROOT/.env (run pi/setup.sh first)."; exit 1; }
[ -x .venv/bin/python ] || { echo "Missing $ROOT/.venv (run pi/setup.sh first)."; exit 1; }

# A secret part of the link, so others on the same Wi-Fi can't open your board.
if ! grep -q '^TASTE_KEY=' .env; then
  printf '\nTASTE_KEY=%s\n' "$(python3 -c 'import secrets; print(secrets.token_urlsafe(12))')" >> .env
fi
KEY="$(grep '^TASTE_KEY=' .env | cut -d= -f2 | tr -d '\r')"

sudo tee /etc/systemd/system/adaptive-music-taste.service > /dev/null <<UNIT
[Unit]
Description=Adaptive Music: music taste board (port 8790)
Wants=network-online.target
After=network-online.target

[Service]
User=$(whoami)
WorkingDirectory=$ROOT
Environment=TASTE_HOST=0.0.0.0
ExecStart=$ROOT/.venv/bin/python $ROOT/taste/taste.py --no-browser
Restart=always
RestartSec=30

[Install]
WantedBy=multi-user.target
UNIT
sudo systemctl daemon-reload
sudo systemctl enable -q adaptive-music-taste
sudo systemctl restart adaptive-music-taste
# The check-in service keeps events.py loaded (evening review): reload it so it
# also leaves the board's songs out.
sudo systemctl try-restart adaptive-music-checkin
sleep 3
echo "adaptive-music-taste: $(systemctl is-active adaptive-music-taste || true)"
echo
echo "Open this on your phone or laptop (same Wi-Fi). Bookmark it or add it to your Home Screen:"
echo "    http://$(hostname).local:8790/?key=$KEY"
echo "Covers download in the background over the first few minutes."
