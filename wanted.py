"""Wanted moods: how you want to feel, and which songs get you there.

Two ways in:
  - the optional "How do you want to feel?" question on the check-in page
  - tags you send whenever you like with an iPhone Shortcut or Siri, also away
    from home: "song unstoppable" (this song makes me feel that) or
    "want wallow" (that's how I want to feel now)

Tags go through the ntfy reply topic, like "pause 3". ntfy keeps them for
12 hours, and phone_checkin.py stores them when the laptop is awake.
Each tag is a row in the checkins table with source='tag', outcome='tagged'
and either `wanted` or `song_gives` filled in.

  python wanted.py          show your latest tags
  python wanted.py --setup  send the Shortcut URLs to your phone (ntfy app)
"""
import argparse
import statistics
import time
from datetime import datetime, timedelta, timezone

from checkin import TRACK_FIELDS, ensure_schema, insert_checkin, track_context
from common import connect_db, get_spotify, parse_utc

# The moods, and other words you may say for them. The check-in page
# (docs/checkin.html) lists the same five.
MOODS = {
    "unstoppable": {"boost", "confidence", "confident", "prize", "power"},
    "wallow": {"sad", "sadness"},
    "peaceful": {"calm", "relaxed"},
    "uplifted": {"uplifting", "happy", "joy"},
    "same": {"stay"},              # "keep me as I am"; only makes sense for `want`
}
SONG_FRESH_S = 60       # music must have played this recently before the tap
NEXT_POLL_S = 8         # the logger polls every 5 s, so its next look comes within this
LOOKUP_MAX_H = 24       # after this, stop looking for a tag's song


def parse_tag(text):
    """'song prize' -> ('song_gives', 'unstoppable'). Not a tag -> None."""
    words = text.lower().replace("+", " ").replace("_", " ").split()
    if len(words) != 2 or words[0] not in ("song", "want"):
        return None
    for mood, aliases in MOODS.items():
        if words[1] == mood or words[1] in aliases:
            if words[0] == "song":
                return None if mood == "same" else ("song_gives", mood)
            return "wanted", mood
    return None


def song_from_snapshots(conn, at):
    """The song that was on at the moment of the tap, or None if nothing was playing.

    Siri pauses the music while it listens, so the last snapshot often says
    "paused": that still is the right song, as long as something was playing in
    the last minute. If you skipped to a new song just before the tap, the
    logger only sees it on its next poll, so we look at that one first.
    """
    def snapshots(start, end, order):
        rows = conn.execute(
            "SELECT * FROM snapshots WHERE polled_at_utc > ? AND polled_at_utc <= ?"
            f" AND track_id IS NOT NULL ORDER BY polled_at_utc {order}",
            (start.isoformat(timespec="milliseconds"), end.isoformat(timespec="milliseconds")))
        return [dict(r) for r in rows]

    before = snapshots(at - timedelta(seconds=SONG_FRESH_S), at, "DESC")
    if not any(s["is_playing"] for s in before):
        return None
    for snap in snapshots(at, at + timedelta(seconds=NEXT_POLL_S), "ASC")[:1]:
        started = parse_utc(snap["polled_at_utc"]) - timedelta(milliseconds=snap["progress_ms"] or 0)
        if started <= at:
            return snap
    return before[0]


def song_from_recent(items, at):
    """Find the song that was playing at `at` in Spotify's recently played list.

    Needed when the laptop was asleep. Spotify doesn't document whether
    played_at is the start or the end of a play, so we check which of the two
    fits the gaps between songs. Unclear or no match -> None, never a guess.
    """
    plays = sorted(((parse_utc(i["played_at"].replace("Z", "+00:00")), i["track"]) for i in items),
                   key=lambda p: p[0])
    if len(plays) < 3:
        return None
    if_start, if_end = [], []
    for (t1, a), (t2, b) in zip(plays, plays[1:]):
        gap = (t2 - t1).total_seconds()
        if_start.append(abs(gap - a["duration_ms"] / 1000))
        if_end.append(abs(gap - b["duration_ms"] / 1000))
    start_error, end_error = statistics.median(if_start), statistics.median(if_end)
    if min(start_error, end_error) > 15 or abs(start_error - end_error) < 5:
        return None
    if start_error < end_error:
        before = [p for p in plays if p[0] <= at]
        played, track = before[-1] if before else (None, None)
    else:
        after = [p for p in plays if p[0] >= at]
        played, track = after[0] if after else (None, None)
    if track is None or abs((at - played).total_seconds()) > track["duration_ms"] / 1000:
        return None
    artists = track.get("artists") or []
    album = track.get("album") or {}
    return {"track_id": track["id"], "track_name": track["name"],
            "artists": ", ".join(a["name"] for a in artists) or None,
            "artist_ids": ",".join(a["id"] for a in artists if a.get("id")) or None,
            "album_id": album.get("id"), "album_name": album.get("name"),
            "duration_ms": track["duration_ms"]}


def store_tag(conn, field, mood, at):
    """Save one tag made at `at` (UTC datetime). Returns the song, or None if not known yet."""
    # Give the logger time for one more look (see song_from_snapshots).
    age = (datetime.now(timezone.utc) - at).total_seconds()
    time.sleep(max(0, NEXT_POLL_S - age))
    song = song_from_snapshots(conn, at)
    when = at.isoformat(timespec="milliseconds")
    insert_checkin(conn, prompted_at_utc=when, answered_at_utc=when, source="tag",
                   outcome="tagged", **{field: mood}, **track_context(song))
    return song


def fill_missing_songs(conn, log, spotify=get_spotify):
    """Look up songs for tags made while the laptop was asleep."""
    since = (datetime.now(timezone.utc) - timedelta(hours=LOOKUP_MAX_H)).isoformat()
    rows = conn.execute("SELECT id, prompted_at_utc FROM checkins WHERE source='tag'"
                        " AND track_id IS NULL AND prompted_at_utc > ?", (since,)).fetchall()
    if not rows:
        return
    items = spotify().current_user_recently_played(limit=50)["items"]
    for row in rows:
        song = song_from_recent(items, parse_utc(row["prompted_at_utc"]))
        if song:
            known = {k: v for k, v in song.items() if k in TRACK_FIELDS}
            sets = ", ".join(f"{k}=:{k}" for k in known)
            conn.execute(f"UPDATE checkins SET {sets} WHERE id=:id", {**known, "id": row["id"]})
            log.info("Tag %s: song found afterwards: %s", row["id"], song["track_name"])
    conn.commit()


def send_setup():
    """Send ready-made Shortcut URLs to the phone (they contain your private topic)."""
    from phone_checkin import REPLY_TOPIC, SERVER, TOPIC, publish
    if not TOPIC:
        raise SystemExit("NTFY_TOPIC is missing from .env (run autostart.ps1 first).")
    for name, message in (("Tag pump up", "song+unstoppable"), ("Tag uplifting", "song+uplifted"),
                          ("Tag peaceful", "song+peaceful"), ("Tag wallow", "song+wallow")):
        publish(f'Shortcut "{name}" (copy)', f"{SERVER}/{REPLY_TOPIC}/publish?message={message}",
                tags=("label",))
    print("Sent four Shortcut URLs to your phone (ntfy app).")


def show(conn):
    rows = conn.execute("SELECT * FROM checkins WHERE wanted IS NOT NULL OR song_gives IS NOT NULL"
                        " ORDER BY prompted_at_utc DESC LIMIT 20").fetchall()
    if not rows:
        print("No wanted moods or song tags yet.")
    for r in rows:
        when = parse_utc(r["prompted_at_utc"]).astimezone().strftime("%a %d %b %H:%M")
        what = f"song gives {r['song_gives']}" if r["song_gives"] else f"wanted {r['wanted']}"
        song = f"{r['track_name']} by {r['artists']}" if r["track_name"] else "(song not known)"
        print(f"  {when}  {what:<24} {song}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--setup", action="store_true", help="send the Shortcut URLs to the phone")
    if parser.parse_args().setup:
        send_setup()
    else:
        db = connect_db()
        ensure_schema(db)
        show(db)
