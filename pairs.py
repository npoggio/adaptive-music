"""Find song pairs: "after X, you usually play Y".

  python pairs.py                      from your own logs (events table)
  python pairs.py --history FOLDER     also import Spotify's Extended Streaming
                                       History (the Streaming_History_Audio_*.json
                                       files) and use all those years of plays
  python pairs.py --min-count 2        show rarer pairs too

A pair counts when Y starts within a few minutes of X ending, in the same
listening session. Each pair shows how often Y followed X, and how much of
that was just playlist/album order (if we know it): a pair that only ever
happens in album order says less about you than one you chose yourself.
"""
import argparse
import json
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

from common import connect_db, parse_utc

SESSION_GAP = timedelta(minutes=10)   # longer silence = new session
MIN_PLAY_MS = 30_000                  # ignore plays shorter than 30s as "X"

HISTORY_SCHEMA = """
CREATE TABLE IF NOT EXISTS history_plays (
    ended_at_utc   TEXT NOT NULL,     -- Spotify's 'ts': when the play stopped
    ms_played      INTEGER,
    track_id       TEXT,
    track_name     TEXT,
    artists        TEXT,
    album_name     TEXT,
    reason_start   TEXT,              -- e.g. trackdone, clickrow, fwdbtn
    reason_end     TEXT,              -- e.g. trackdone, fwdbtn, endplay
    shuffle        INTEGER,
    skipped        INTEGER,
    platform       TEXT,
    UNIQUE (ended_at_utc, track_id)
);
"""


# --- Plays: (start, end, track_id, name, artists, chosen) -----------------------
# chosen = True if you picked the next song yourself, False if it just came next
# in the playlist/album, None if unknown.

def plays_from_events(conn):
    """Rebuild plays from the logger's events table."""
    import events
    events.rebuild(conn)
    rows = conn.execute("SELECT at_utc, type, track_id, track_name, artists, detail "
                        "FROM events ORDER BY id").fetchall()
    plays, current = [], None
    for r in rows:
        at = parse_utc(r["at_utc"])
        if r["type"] in ("song_start", "replay"):
            if current:
                plays.append(current)
            current = {"start": at, "end": None, "track_id": r["track_id"],
                       "name": r["track_name"], "artists": r["artists"], "ms": 0, "chosen": None}
        elif r["type"] in ("song_end", "skip") and current and r["track_id"] == current["track_id"]:
            detail = json.loads(r["detail"] or "{}")
            current["end"] = at
            current["ms"] = detail.get("progress_ms") or 0
        elif r["type"] in ("stop", "gap") and current:
            if r["type"] == "gap":  # `at` is when logging resumed; the play ended before the gap
                at -= timedelta(seconds=json.loads(r["detail"])["seconds"])
            current["end"] = current["end"] or at
            plays.append(current)
            current = None
    if current:
        plays.append(current)
    for p in plays:
        if p["end"] is None:  # still playing or unknown: assume it ran a little
            p["end"] = p["start"]
    return plays


def import_history(conn, folder):
    conn.executescript(HISTORY_SCHEMA)
    files = sorted(Path(folder).glob("Streaming_History_Audio_*.json"))
    if not files:
        raise SystemExit(f"No Streaming_History_Audio_*.json files in {folder}")
    added = 0
    for f in files:
        for e in json.loads(f.read_text(encoding="utf-8")):
            uri = e.get("spotify_track_uri") or ""
            if not uri.startswith("spotify:track:"):
                continue  # podcasts, audiobooks
            cur = conn.execute(
                "INSERT OR IGNORE INTO history_plays VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (e["ts"].replace("Z", "+00:00"), e.get("ms_played"), uri.split(":")[-1],
                 e.get("master_metadata_track_name"), e.get("master_metadata_album_artist_name"),
                 e.get("master_metadata_album_album_name"), e.get("reason_start"),
                 e.get("reason_end"), int(bool(e.get("shuffle"))),
                 int(bool(e.get("skipped"))), e.get("platform")))
            added += cur.rowcount
    conn.commit()
    print(f"Imported {added} new plays from {len(files)} history files.")


def plays_from_history(conn):
    conn.executescript(HISTORY_SCHEMA)
    plays = []
    for r in conn.execute("SELECT * FROM history_plays ORDER BY ended_at_utc"):
        end = datetime.fromisoformat(r["ended_at_utc"])
        ms = r["ms_played"] or 0
        # reason_start tells us whether you picked it ("clickrow", "playbtn", ...)
        # or it simply came next ("trackdone").
        reason = r["reason_start"]
        chosen = None if reason is None else reason != "trackdone"
        plays.append({"start": end - timedelta(milliseconds=ms), "end": end, "ms": ms,
                      "track_id": r["track_id"], "name": r["track_name"],
                      "artists": r["artists"], "chosen": chosen})
    return plays


# --- Pairs -------------------------------------------------------------------

def find_pairs(plays):
    """Count X -> Y transitions inside listening sessions."""
    follows = Counter()            # (x, y) -> times y followed x
    chosen = Counter()             # (x, y) -> times you picked y yourself
    known = Counter()              # (x, y) -> times we know whether you picked it
    outgoing = Counter()           # x -> times x was followed by anything
    names = {}
    plays = sorted(plays, key=lambda p: p["start"])
    for a, b in zip(plays, plays[1:]):
        names[a["track_id"]] = (a["name"], a["artists"])
        names[b["track_id"]] = (b["name"], b["artists"])
        if b["start"] - max(a["end"], a["start"]) > SESSION_GAP:
            continue  # different session
        if a["ms"] and a["ms"] < MIN_PLAY_MS:
            continue  # X was skipped almost immediately
        if a["track_id"] == b["track_id"]:
            continue  # replays are counted elsewhere
        pair = (a["track_id"], b["track_id"])
        follows[pair] += 1
        outgoing[a["track_id"]] += 1
        if b["chosen"] is not None:
            known[pair] += 1
            chosen[pair] += int(b["chosen"])
    result = []
    for (x, y), n in follows.items():
        result.append({
            "x": names[x], "y": names[y], "count": n,
            "share": n / outgoing[x],                      # P(Y next | X)
            "chosen_share": chosen[(x, y)] / known[(x, y)] if known[(x, y)] else None,
        })
    result.sort(key=lambda r: (r["share"], r["count"]), reverse=True)
    return result


def show(pairs, min_count, limit):
    shown = [p for p in pairs if p["count"] >= min_count][:limit]
    if not shown:
        print(f"No pairs seen {min_count}+ times yet. Give it a few days of listening.")
        return
    print(f"{'after':<40} {'you play':<40} {'times':>5} {'of X':>6} {'picked':>7}")
    for p in shown:
        x = f"{p['x'][0]} - {p['x'][1]}"[:39]
        y = f"{p['y'][0]} - {p['y'][1]}"[:39]
        picked = "?" if p["chosen_share"] is None else f"{p['chosen_share']:.0%}"
        print(f"{x:<40} {y:<40} {p['count']:>5} {p['share']:>6.0%} {picked:>7}")
    print("\n'of X' = how often X was followed by this song. "
          "'picked' = share of times you chose it yourself (vs. it just came next).")


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--history", metavar="FOLDER", help="import Spotify extended history first")
    parser.add_argument("--min-count", type=int, default=3)
    parser.add_argument("--limit", type=int, default=30)
    args = parser.parse_args()
    conn = connect_db()
    plays = plays_from_events(conn)
    if args.history:
        import_history(conn, args.history)
    history = plays_from_history(conn)
    print(f"Using {len(plays)} logged plays and {len(history)} history plays.\n")
    # History and live logs overlap in time only from now on; analyse them together.
    cutoff = min((p["start"] for p in plays), default=None)
    if cutoff:
        history = [h for h in history if h["start"] < cutoff]  # avoid double counting
    show(find_pairs(history + plays), args.min_count, args.limit)


if __name__ == "__main__":
    main()
