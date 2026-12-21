#!/usr/bin/env bash
# Run on the Pi by copy_to_pi.ps1: put the unpacked files in place.
# Code is always updated. Settings and data are only written the first time,
# or with "replace-data" (after saving a backup of what the Pi had).
set -euo pipefail
STAGE="$HOME/.am-stage"
DEST="$HOME/adaptive-music"
trap 'rm -rf "$STAGE"' EXIT

mkdir -p "$DEST/data"
cp -r "$STAGE/code/." "$DEST/"
echo "Code updated."

if [ -d "$STAGE/first" ]; then
  if [ ! -e "$DEST/data/listening.db" ] || [ "${1:-}" = "replace-data" ]; then
    if [ -e "$DEST/data/listening.db" ]; then
      sudo systemctl stop 'adaptive-music-*'
      BACKUP="$DEST/data-backup-$(date -u +%Y%m%dT%H%M%SZ)"
      mv "$DEST/data" "$BACKUP"
      mkdir -p "$DEST/data"
      echo "The Pi's old data is in $BACKUP"
    fi
    cp -r "$STAGE/first/data/." "$DEST/data/"
    echo "Data copied."
  fi
  for f in .env .cache; do
    [ -e "$DEST/$f" ] || { cp "$STAGE/first/$f" "$DEST/$f"; echo "Copied $f."; }
  done
  chmod 600 "$DEST/.env" "$DEST/.cache"
fi
