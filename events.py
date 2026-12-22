"""Derive listening events from the raw snapshots.

Run: python events.py          rebuild the events table and print today's summary

The events table is rebuilt from scratch each run. It is just a view of the
snapshots, so tweaking a threshold below and re-running is always safe.

Event types
  song_start     a track started (or we first saw it after a gap)
  song_end       a track played to (near) its end
  skip           a track changed well before its end
  replay         the same track started again from the beginning
  seek           progress jumped (scrubbing) without a track change
  pause/resume   playback paused or resumed
  stop           the Spotify device went inactive while a track was loaded
  volume_change  device volume changed
  device_change  playback moved to another device
  gap            the logger was not running (or the PC slept) for a while,
                 or (detail board=true) the taste board's "Play along" was playing

Songs the taste board started itself ("Play along", logged in the board_playback
table) are left out: they are not your own choices, and the board switching to
the next one is not a skip. The raw snapshots keep them.
"""
import json
from datetime import datetime, timezone

from common import connect_db, parse_utc

GAP_SECONDS = 60          # longer than this between polls = logger was down
END_TOLERANCE_MS = 10_000 # "finished" if last seen within 10s of the end
SEEK_TOLERANCE_MS = 6_000 # allowed difference between expected and seen progress
RESTART_MS = 10_000       # progress below this counts as "from the beginning"

SCHEMA = """
DROP TABLE IF EXISTS events;
CREATE TABLE events (
    id          INTEGER PRIMARY KEY,
    at_utc      TEXT NOT NULL,
    type        TEXT NOT NULL,
    track_id    TEXT,
    track_name  TEXT,
    artists     TEXT,
    detail      TEXT              -- JSON with numbers specific to the event
);
CREATE INDEX idx_events_time ON events(at_utc);
"""


def derive(snapshots):
    """Turn an ordered list of snapshot rows (dicts) into a list of events."""
    events = []

    def emit(at, kind, snap, **detail):
        events.append({
            "at_utc": at,
            "type": kind,
            "track_id": snap.get("track_id") if snap else None,
            "track_name": snap.get("track_name") if snap else None,
            "artists": snap.get("artists") if snap else None,
            "detail": json.dumps(detail) if detail else None,
        })

    def end_track(at, prev, elapsed_ms, restart=False):
        """Decide whether the previous track finished or was skipped.

        With restart=True (same song started over) only a finished song gets
        an event; restarting halfway is a replay, not a skip.
        """
        # Best guess of how far it got: last seen progress plus time since.
        # The change happened somewhere between the two polls, so add half
        # the time since the last poll.
        progress = prev["progress_ms"] or 0
        if prev["is_playing"]:
            progress = min(progress + elapsed_ms // 2, prev["duration_ms"] or progress)
        duration = prev["duration_ms"] or 0
        remaining = duration - progress
        info = dict(progress_ms=progress, duration_ms=duration,
                    fraction=round(progress / duration, 3) if duration else None)
        if remaining <= END_TOLERANCE_MS:
            emit(at, "song_end", prev, **info)
        elif not restart:
            emit(at, "skip", prev, **info)
        return progress

    prev = None  # last snapshot that had a track loaded and active device
    last_time = None
    for snap in snapshots:
        at = snap["polled_at_utc"]
        now = parse_utc(at)
        gap = last_time is not None and (now - last_time).total_seconds() > GAP_SECONDS
        elapsed_ms = int((now - last_time).total_seconds() * 1000) if last_time else 0
        last_time = now

        if gap:
            emit(at, "gap", None, seconds=round(elapsed_ms / 1000))
            prev = None  # don't guess what happened while we weren't looking

        has_track = snap["active"] and snap["track_id"]
        if not has_track:
            if prev is not None and not snap["active"]:
                emit(at, "stop", prev, progress_ms=prev["progress_ms"])
            if not snap["active"]:
                prev = None
            # Active but no track id: an ad or local file. Keep prev as is.
            continue

        if prev is None:
            emit(at, "song_start", snap, progress_ms=snap["progress_ms"],
                 duration_ms=snap["duration_ms"])
            prev = snap
            continue

        if snap["device_name"] != prev["device_name"]:
            emit(at, "device_change", snap, old=prev["device_name"], new=snap["device_name"])
        if (snap["volume_percent"] is not None and prev["volume_percent"] is not None
                and snap["volume_percent"] != prev["volume_percent"]):
            emit(at, "volume_change", snap, old=prev["volume_percent"], new=snap["volume_percent"])

        if snap["track_id"] != prev["track_id"]:
            end_track(at, prev, elapsed_ms)
            emit(at, "song_start", snap, progress_ms=snap["progress_ms"],
                 duration_ms=snap["duration_ms"])
        else:
            expected = prev["progress_ms"] + (elapsed_ms if prev["is_playing"] else 0)
            jumped_back = snap["progress_ms"] < expected - SEEK_TOLERANCE_MS
            if jumped_back and snap["progress_ms"] < RESTART_MS:
                # Back to the start of the same song: a replay (or repeat-one).
                reached = end_track(at, prev, elapsed_ms, restart=True)
                emit(at, "replay", snap, from_ms=reached, progress_ms=snap["progress_ms"],
                     duration_ms=snap["duration_ms"])
            elif abs(snap["progress_ms"] - expected) > SEEK_TOLERANCE_MS:
                emit(at, "seek", snap, old_ms=expected, new_ms=snap["progress_ms"])

        if snap["is_playing"] != prev["is_playing"]:
            emit(at, "resume" if snap["is_playing"] else "pause", snap,
                 progress_ms=snap["progress_ms"])
        prev = snap

    return events


BOARD_MARGIN_S = 10   # the logger sees a change up to one poll (plus a bit) late


def board_intervals(conn):
    """[(track_id, start, end)] for songs the taste board started, as UTC epoch seconds."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'board_playback'").fetchone():
        return []
    out = []
    for track_id, started, stopped in conn.execute(
            "SELECT track_id, started_at_utc, stopped_at_utc FROM board_playback"):
        start = parse_utc(started).timestamp()
        # No stop time: the board was closed while the song played; assume it ran to its end.
        end = parse_utc(stopped).timestamp() if stopped else start + 900
        out.append((track_id, start - BOARD_MARGIN_S, end + BOARD_MARGIN_S))
    return out


def drop_board_plays(events, board):
    """Remove the events of board-started songs; put one 'gap' (board=true) in their place,
    so nothing reads a pair or a skip across them."""
    if not board:
        return events
    out, in_board = [], False
    for e in events:
        t = parse_utc(e["at_utc"]).timestamp()
        hit = e["track_id"] is not None and any(
            e["track_id"] == tid and s <= t <= end for tid, s, end in board)
        if hit:
            if not in_board:
                out.append({"at_utc": e["at_utc"], "type": "gap", "track_id": None, "track_name": None,
                            "artists": None, "detail": json.dumps({"board": True, "seconds": 0})})
            in_board = True
            continue
        in_board = False
        out.append(e)
    return out


def rebuild(conn):
    rows = [dict(r) for r in conn.execute("SELECT * FROM snapshots ORDER BY id")]
    events = drop_board_plays(derive(rows), board_intervals(conn))
    conn.executescript(SCHEMA)
    conn.executemany(
        "INSERT INTO events (at_utc, type, track_id, track_name, artists, detail) "
        "VALUES (:at_utc, :type, :track_id, :track_name, :artists, :detail)",
        events,
    )
    conn.commit()
    return len(rows), len(events)


def print_summary(conn):
    # Local midnight, converted to UTC, so "today" means your today.
    midnight = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    since = midnight.astimezone(timezone.utc).isoformat()
    counts = conn.execute(
        "SELECT type, COUNT(*) AS n FROM events WHERE at_utc >= ? GROUP BY type ORDER BY n DESC",
        (since,),
    ).fetchall()
    print("Today:", ", ".join(f"{r['type']} {r['n']}" for r in counts) or "no events yet")
    recent = conn.execute(
        "SELECT at_utc, type, track_name, artists FROM events "
        "WHERE type IN ('song_start','song_end','skip','replay') ORDER BY id DESC LIMIT 10"
    ).fetchall()
    for r in reversed(recent):
        local = parse_utc(r["at_utc"]).astimezone().strftime("%H:%M:%S")
        print(f"  {local}  {r['type']:<10} {r['track_name']} by {r['artists']}")


if __name__ == "__main__":
    conn = connect_db()
    n_snap, n_events = rebuild(conn)
    print(f"Rebuilt {n_events} events from {n_snap} snapshots.")
    print_summary(conn)
