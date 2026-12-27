"""Read the listening history that Spotify lets you download, in both formats.

  extended  Streaming_History_Audio_*.json: every play ever, exact end times,
            song ids, and why each play started and ended.
  account   StreamingHistory_music_*.json (the quicker "Account data" package):
            the last year only, end times to the minute, names but no song ids,
            and no word on whether you picked or skipped a song.

Put the zip Spotify sends (or the .json files from it) in taste/inbox/, which git
ignores. pairs.py, boost.py and the taste board all read it from there. Nothing
is written to the database, so pulling the Pi's data over it loses nothing.

  python history.py          show what is there

The same play is never counted twice:
  - where the extended history covers a period, the account data is ignored
  - in the account data, songs get the id the logger knows them by, or the one in
    your playlists and library (Playlist1.json, YourLibrary.json) if those files
    are there too. The rest stay without an id and are recognised by name.
"""
import json
import zipfile
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path

INBOX = Path(__file__).resolve().parent / "taste" / "inbox"
SHORT_MS = 30_000       # account data doesn't say "skipped": call plays under 30 s skips
SAME_PLAY = timedelta(minutes=3)   # how far apart two records of one play may be

EXTENDED, ACCOUNT = "Streaming_History_Audio", "StreamingHistory_music"
ID_FILES = ("Playlist1.json", "YourLibrary.json")


def song_key(artist, name):
    """How a song is recognised without an id."""
    return ((artist or "").casefold().strip(), (name or "").casefold().strip())


# --- Reading the files ----------------------------------------------------------

def _wanted(filename):
    return filename.endswith(".json") and (filename.startswith((EXTENDED, ACCOUNT)) or filename in ID_FILES)


@lru_cache(maxsize=4)
def _read(files):
    """files: ((path, mtime, size), ...), so a changed file is read again."""
    docs = []
    for path, _, _ in files:
        path = Path(path)
        if path.suffix.lower() == ".zip":
            with zipfile.ZipFile(path) as z:
                docs += [(str(path), Path(n).name, json.loads(z.read(n).decode("utf-8")))
                         for n in sorted(z.namelist()) if _wanted(Path(n).name)]
        else:
            docs.append((str(path.parent), path.name, json.loads(path.read_text(encoding="utf-8"))))
    return docs


def read_folder(folder):
    """[(zip or folder it came from, file name, parsed json)] for the history files in a folder, loose or zipped."""
    folder = Path(folder)
    if not folder.is_dir():
        return []
    paths = [p for p in sorted(folder.rglob("*"))
             if p.is_file() and (_wanted(p.name) or p.suffix.lower() == ".zip")]
    return _read(tuple((str(p), p.stat().st_mtime, p.stat().st_size) for p in paths))


def extended_rows(docs):
    """Extended history as rows with the columns of the history_plays table."""
    for _, filename, doc in docs:
        if not filename.startswith(EXTENDED):
            continue
        for e in doc:
            uri = e.get("spotify_track_uri") or ""
            if not uri.startswith("spotify:track:"):
                continue  # podcasts, audiobooks
            yield {
                "ended_at_utc": e["ts"].replace("Z", "+00:00"), "ms_played": e.get("ms_played"),
                "track_id": uri.split(":")[-1], "track_name": e.get("master_metadata_track_name"),
                "artists": e.get("master_metadata_album_artist_name"),
                "album_name": e.get("master_metadata_album_album_name"),
                "reason_start": e.get("reason_start"), "reason_end": e.get("reason_end"),
                "shuffle": int(bool(e.get("shuffle"))), "skipped": int(bool(e.get("skipped"))),
                "platform": e.get("platform"),
            }


def library_ids(docs):
    """song key -> track id, from your playlists and saved songs."""
    ids = {}
    for _, filename, doc in docs:
        if filename == "Playlist1.json":
            tracks = [i.get("track") or {} for p in doc.get("playlists", []) for i in p.get("items", [])]
            found = [(t.get("artistName"), t.get("trackName"), t.get("trackUri")) for t in tracks]
        elif filename == "YourLibrary.json":
            found = [(t.get("artist"), t.get("track"), t.get("uri")) for t in doc.get("tracks", [])]
        else:
            continue
        for artist, name, uri in found:
            if (uri or "").startswith("spotify:track:"):
                ids.setdefault(song_key(artist, name), uri.split(":")[-1])
    return ids


def account_plays(docs, ids):
    """Plays from the account data, oldest first."""
    entries = {}   # (download, minute) -> its plays, in order
    for package, filename, doc in docs:
        if filename.startswith(ACCOUNT):
            for e in doc:
                entries.setdefault((package, e["endTime"]), []).append(e)
    # Two downloads may cover the same minute: use the fuller one, not both.
    by_minute = {}
    for (_, minute), rows in entries.items():
        if len(rows) > len(by_minute.get(minute, [])):
            by_minute[minute] = rows
    plays, previous = [], None
    for minute in sorted(by_minute):
        first = datetime.strptime(minute, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
        last = first + timedelta(seconds=59)
        for e in by_minute[minute]:
            length = timedelta(milliseconds=e["msPlayed"])
            # The end is only known to the minute. The plays are in order, so this one
            # can't have ended before the previous one's end plus its own length.
            end = first if previous is None else min(max(first, previous + length), last)
            previous = end
            if not e["msPlayed"] or e["trackName"] == "Unknown Track":
                continue  # nothing played, or Spotify doesn't say what
            key = song_key(e["artistName"], e["trackName"])
            plays.append({"start": end - length, "end": end, "ms": e["msPlayed"],
                          "track_id": ids.get(key), "name": e["trackName"], "artists": e["artistName"],
                          "reason_start": None, "reason_end": None,
                          "skipped": e["msPlayed"] < SHORT_MS, "source": "account"})
    return plays


# --- Putting it together --------------------------------------------------------

def _has_table(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (name,)).fetchone() is not None


def logged_ids(conn):
    """song key -> track id, for every song the logger has seen."""
    if conn is None or not _has_table(conn, "snapshots"):
        return {}
    return {song_key((r[1] or "").split(", ")[0], r[0]): r[2] for r in conn.execute(
        "SELECT track_name, artists, track_id FROM snapshots WHERE track_id IS NOT NULL"
        " GROUP BY track_id ORDER BY COUNT(*)")}   # several ids for one song: the most used wins


def load(conn, inbox=INBOX):
    """Every play in the downloaded history, oldest first, each counted once.

    conn may be None. Extended plays imported with `pairs.py --history` are included.
    """
    docs = read_folder(inbox)
    rows = list(extended_rows(docs))
    if conn is not None and _has_table(conn, "history_plays"):
        rows += [dict(r) for r in conn.execute("SELECT * FROM history_plays")]
    plays, seen = [], set()
    for r in rows:
        key = (r["ended_at_utc"], r["track_id"])
        if key in seen:
            continue
        seen.add(key)
        end, ms = datetime.fromisoformat(r["ended_at_utc"]), r["ms_played"] or 0
        plays.append({"start": end - timedelta(milliseconds=ms), "end": end, "ms": ms,
                      "track_id": r["track_id"], "name": r["track_name"], "artists": r["artists"],
                      "reason_start": r["reason_start"], "reason_end": r["reason_end"],
                      # fwdbtn = you pressed next. Spotify's own 'skipped' flag is often empty.
                      "skipped": bool(r["skipped"]) or r["reason_end"] == "fwdbtn",
                      "source": "extended"})
    ids = library_ids(docs)
    ids.update({song_key(p["artists"], p["name"]): p["track_id"] for p in plays})
    ids.update(logged_ids(conn))
    account = account_plays(docs, ids)
    if plays:
        # The extended history is complete for the time it covers.
        first, last = min(p["end"] for p in plays), max(p["end"] for p in plays)
        account = [p for p in account if not first - SAME_PLAY <= p["end"] <= last + SAME_PLAY]
    return sorted(plays + account, key=lambda p: p["start"])


def without_logged(history, logged):
    """Drop account-data plays the logger also saw: same song at the same time.

    The logger is the better record (to the second). One logged play can be several
    rows in the account data, for example when you paused. `logged` plays need
    start, ms, name and artist (or artists).
    """
    spans = {}
    for p in logged:
        artist = p.get("artist") or (p.get("artists") or "").split(", ")[0]
        end = p.get("end") or p["start"] + timedelta(milliseconds=p["ms"])
        spans.setdefault(song_key(artist, p["name"]), []).append((p["start"] - SAME_PLAY, end + SAME_PLAY))
    return [h for h in history if h["source"] != "account" or not any(
        a <= h["start"] and h["end"] <= b
        for a, b in spans.get(song_key(h.get("artist") or h["artists"], h["name"]), ()))]


def main():
    import sqlite3
    db = INBOX.parent.parent / "data" / "listening.db"
    conn = None
    if db.exists():
        conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=30)
        conn.row_factory = sqlite3.Row
    plays = load(conn)
    if not plays:
        return print(f"No history found. Put Spotify's zip in {INBOX}")
    for source in ("extended", "account"):
        some = [p for p in plays if p["source"] == source]
        if some:
            print(f"{source}: {len(some)} plays, {some[0]['start']:%Y-%m-%d} to {some[-1]['start']:%Y-%m-%d}, "
                  f"{sum(p['ms'] for p in some) / 3_600_000:.0f} hours, "
                  f"{sum(p['track_id'] is not None for p in some) / len(some):.0%} with a song id")


if __name__ == "__main__":
    main()
