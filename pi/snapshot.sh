#!/usr/bin/env bash
# Run on the Pi by pull_data.ps1: save a complete copy of the live database
# as data/snapshot.db (safe while the logger keeps writing).
set -euo pipefail
cd "$(dirname "$0")/.."
rm -f data/snapshot.db
python3 - <<'PY'
import sqlite3
a = sqlite3.connect("data/listening.db", timeout=30)
b = sqlite3.connect("data/snapshot.db")
a.backup(b)
b.close()
a.close()
PY
