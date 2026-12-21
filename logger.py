"""Poll Spotify every few seconds and store raw snapshots in SQLite.

Run: python logger.py   (stop with Ctrl+C)
In the background it is started by autostart.ps1 with pythonw (no window)
and writes its log to data/logger.log.

Design: we only store what Spotify tells us, one row per poll. Events like
song start, skip, replay and pause are derived from these rows by events.py,
so we can change how we detect them without losing data.
"""
import sys
import time

from common import connect_db, get_spotify, setup_logging, single_instance, utc_now

POLL_SECONDS = 5
LOCK_PORT = 47231  # any free local port; used so only one logger runs

SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
    id              INTEGER PRIMARY KEY,
    polled_at_utc   TEXT NOT NULL,    -- when we asked, ISO 8601 UTC
    active          INTEGER NOT NULL, -- 0 = no active Spotify device
    is_playing      INTEGER,
    item_type       TEXT,             -- 'track', 'episode', 'ad', ...
    track_id        TEXT,
    track_name      TEXT,
    artists         TEXT,
    duration_ms     INTEGER,
    progress_ms     INTEGER,
    device_name     TEXT,
    device_type     TEXT,
    volume_percent  INTEGER,
    shuffle         INTEGER,
    repeat_state    TEXT,
    context_uri     TEXT,             -- playlist/album it is playing from
    artist_ids      TEXT,             -- comma-separated Spotify artist IDs
    album_id        TEXT,
    album_name      TEXT
);
CREATE INDEX IF NOT EXISTS idx_snapshots_time ON snapshots(polled_at_utc);
"""

# Columns added after the first version; added to older databases on start.
NEW_COLUMNS = {"artist_ids": "TEXT", "album_id": "TEXT", "album_name": "TEXT"}


def ensure_schema(conn):
    conn.executescript(SCHEMA)
    existing = {r[1] for r in conn.execute("PRAGMA table_info(snapshots)")}
    for name, kind in NEW_COLUMNS.items():
        if name not in existing:
            conn.execute(f"ALTER TABLE snapshots ADD COLUMN {name} {kind}")
    conn.commit()


def to_row(polled_at, playback):
    """Turn Spotify's playback JSON into a flat dict (column -> value)."""
    if playback is None:
        return {"polled_at_utc": polled_at, "active": 0}
    item = playback.get("item") or {}
    device = playback.get("device") or {}
    context = playback.get("context") or {}
    album = item.get("album") or {}
    artists = item.get("artists") or []
    return {
        "polled_at_utc": polled_at,
        "active": 1,
        "is_playing": int(bool(playback.get("is_playing"))),
        "item_type": playback.get("currently_playing_type"),
        "track_id": item.get("id"),
        "track_name": item.get("name"),
        "artists": ", ".join(a["name"] for a in artists) or None,
        "artist_ids": ",".join(a["id"] for a in artists if a.get("id")) or None,
        "album_id": album.get("id"),
        "album_name": album.get("name"),
        "duration_ms": item.get("duration_ms"),
        "progress_ms": playback.get("progress_ms"),
        "device_name": device.get("name"),
        "device_type": device.get("type"),
        "volume_percent": device.get("volume_percent"),
        "shuffle": int(bool(playback.get("shuffle_state"))),
        "repeat_state": playback.get("repeat_state"),
        "context_uri": context.get("uri"),
    }


def insert_snapshot(conn, row):
    cols = ", ".join(row)
    marks = ", ".join(f":{c}" for c in row)
    conn.execute(f"INSERT INTO snapshots ({cols}) VALUES ({marks})", row)


def main():
    log = setup_logging("logger")
    lock = single_instance(LOCK_PORT)
    if lock is None:
        log.info("Another logger is already running. Exiting.")
        sys.exit(0)

    sp = get_spotify()
    conn = connect_db()
    ensure_schema(conn)
    log.info("Logging every %ss.", POLL_SECONDS)

    errors_in_a_row = 0
    while True:
        polled_at = utc_now()
        try:
            playback = sp.current_playback()
        except Exception as e:  # network down, Spotify 5xx, token trouble...
            errors_in_a_row += 1
            # Back off: 10s, 20s, 40s ... up to 5 minutes, then keep trying.
            wait = min(10 * 2 ** (errors_in_a_row - 1), 300)
            log.warning("Poll failed (%s). Retrying in %ss.", e, wait)
            time.sleep(wait)
            continue

        if errors_in_a_row:
            log.info("Recovered after %s failed polls.", errors_in_a_row)
            errors_in_a_row = 0
        insert_snapshot(conn, to_row(polled_at, playback))
        conn.commit()
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("Stopped.")
