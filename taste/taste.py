"""Music taste board: how what you listen to shifts over the day and over time.

Every play counts here, not only the songs you checked in on. The check-ins
are an extra layer (the mood clock).

Run from the repo folder (any Python 3.10+, no pip packages needed):

  python taste/taste.py              open the animated board on http://127.0.0.1:8790
                                     (the charts are at http://127.0.0.1:8790/stats)
  python taste/taste.py demo         try it with made-up listening data
  python taste/taste.py status       print what the board can see
  python taste/taste.py covers       download album covers / artist pictures now
                                     (the server also does this in the background)

Where the plays come from (all read only; this script never writes to them):

  1. The logger: data/listening.db, table `snapshots`. Plays are derived in
     memory with events.derive(), the same logic events.py uses.
  2. Spotify's Extended Streaming History. Either import it once with
     `python pairs.py --history FOLDER` (table `history_plays`), or drop the
     Streaming_History_Audio_*.json files (or the zip Spotify sends) into
     taste/inbox/. Both work; duplicates are removed.
  3. Check-ins: table `checkins` (mood clock).

Where history and the logger both saw a play (same song, start within 3
minutes) it is counted once. All times are stored in UTC; the page shows
them in your computer's time zone.
"""
import argparse
import hmac
import json
import os
import time
import random
import sqlite3
import sys
import threading
import webbrowser
import zipfile
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import covers

HERE = Path(__file__).resolve().parent          # .../adaptive-music/taste
REPO = HERE.parent
INBOX = HERE / "inbox"
MUSIC_DB = REPO / "data" / "listening.db"


def setting(name, default=None):
    """From the environment, else from the repo's .env file (no packages needed)."""
    if os.environ.get(name):
        return os.environ[name]
    try:
        for line in (REPO / ".env").read_text(encoding="utf-8").splitlines():
            key, _, value = line.partition("=")
            if key.strip() == name:
                return value.strip().strip('"').strip("'")
    except OSError:
        pass
    return default


PORT = int(setting("TASTE_PORT", "8790"))
# 127.0.0.1 = this computer only (the default). On the Pi it is 0.0.0.0, so phones on
# the home Wi-Fi can open it; then every request needs TASTE_KEY (in the link or a cookie).
HOST = setting("TASTE_HOST", "127.0.0.1")
KEY = setting("TASTE_KEY")
CACHE_S = 60             # re-read the database at most once a minute

MIN_PLAY_S = 30          # shorter plays are kept for skip stats but not counted as "listened"
SAME_PLAY_S = 180        # history and logger starts this close = the same play

# Flags packed into each play (bit field keeps the payload small).
SKIPPED, FROM_HISTORY, CHOSEN = 1, 2, 4


# ------------------------------------------------------------------ reading

def open_music_db():
    """Open listening.db read only, or None if it doesn't exist yet."""
    if not MUSIC_DB.exists():
        return None
    conn = sqlite3.connect(f"file:{MUSIC_DB.as_posix()}?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def has_table(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (name,)).fetchone() is not None


def first_artist(artists):
    """'A, B' -> 'A'. History only knows the main artist, so use that everywhere."""
    return (artists or "Unknown").split(", ")[0]


def logger_plays(conn):
    """Plays from the logger's raw snapshots, derived in memory (nothing is written)."""
    if conn is None or not has_table(conn, "snapshots"):
        return []
    sys.path.insert(0, str(REPO))
    try:
        import events
    except ImportError:
        return []
    snaps = [dict(r) for r in conn.execute("SELECT * FROM snapshots ORDER BY id")]
    plays, current = [], None

    def close(at, ms=None, skipped=False):
        nonlocal current
        if current:
            if ms is None:  # stopped / logger gap: assume it played until then
                ms = (at - current["start"]).total_seconds() * 1000
            current["ms"] = max(0, min(ms, current["duration_ms"] or ms))
            current["skipped"] = skipped
            plays.append(current)
        current = None

    derived = events.derive(snaps)
    if hasattr(events, "drop_board_plays"):   # leave out songs the board itself started
        derived = events.drop_board_plays(derived, events.board_intervals(conn))
    for e in derived:
        at = datetime.fromisoformat(e["at_utc"])
        detail = json.loads(e["detail"] or "{}")
        kind = e["type"]
        if kind in ("song_start", "replay"):
            if current:  # replay of an unfinished song
                close(at, detail.get("from_ms"))
            current = {"start": at - timedelta(milliseconds=detail.get("progress_ms") or 0),
                       "track_id": e["track_id"], "name": e["track_name"],
                       "artist": first_artist(e["artists"]),
                       "duration_ms": detail.get("duration_ms"), "history": False, "chosen": None}
        elif kind in ("song_end", "skip") and current and e["track_id"] == current["track_id"]:
            close(at, detail.get("progress_ms"), skipped=kind == "skip")
        elif kind in ("stop", "gap"):
            close(at)
    if current:
        close(datetime.now(timezone.utc))
    return plays


def history_rows_from_json(entries):
    for e in entries:
        uri = e.get("spotify_track_uri") or ""
        if not uri.startswith("spotify:track:"):
            continue  # podcasts, audiobooks
        yield {
            "ended_at_utc": e["ts"].replace("Z", "+00:00"), "ms_played": e.get("ms_played"),
            "track_id": uri.split(":")[-1], "track_name": e.get("master_metadata_track_name"),
            "artists": e.get("master_metadata_album_artist_name"),
            "reason_start": e.get("reason_start"), "reason_end": e.get("reason_end"),
            "skipped": e.get("skipped"),
        }


def inbox_history():
    """Streaming_History_Audio_*.json files (loose or zipped) from taste/inbox/."""
    rows = []
    if not INBOX.is_dir():
        return rows
    for path in sorted(INBOX.rglob("*")):
        if path.suffix.lower() == ".json" and path.name.startswith("Streaming_History_Audio"):
            rows += history_rows_from_json(json.loads(path.read_text(encoding="utf-8")))
        elif path.suffix.lower() == ".zip":
            with zipfile.ZipFile(path) as z:
                for name in z.namelist():
                    if Path(name).name.startswith("Streaming_History_Audio") and name.endswith(".json"):
                        rows += history_rows_from_json(json.loads(z.read(name).decode("utf-8")))
    return rows


def history_plays(conn):
    """Extended-history plays, minus the ones the board started (see not_board)."""
    return not_board(_history_plays(conn), board_intervals(conn))


def _history_plays(conn):
    rows = []
    if conn is not None and has_table(conn, "history_plays"):
        rows = [dict(r) for r in conn.execute("SELECT * FROM history_plays")]
    rows += inbox_history()
    seen, plays = set(), []
    for r in rows:
        key = (r["ended_at_utc"], r["track_id"])
        if key in seen:
            continue
        seen.add(key)
        end = datetime.fromisoformat(r["ended_at_utc"])
        ms = r["ms_played"] or 0
        reason = r.get("reason_start")
        plays.append({
            "start": end - timedelta(milliseconds=ms), "ms": ms, "track_id": r["track_id"],
            "name": r["track_name"], "artist": first_artist(r["artists"]), "history": True,
            # fwdbtn = you pressed next. Spotify's own 'skipped' flag is often empty.
            "skipped": bool(r.get("skipped")) or r.get("reason_end") == "fwdbtn",
            "chosen": None if reason is None else reason not in ("trackdone", "appload"),
        })
    return plays


def board_intervals(conn):
    """{track_id: [(start, end), ...]} for songs the board itself started ("Play along")."""
    out = {}
    if conn is None or not has_table(conn, "board_playback"):
        return out
    for r in conn.execute("SELECT track_id, started_at_utc, stopped_at_utc FROM board_playback"):
        start = datetime.fromisoformat(r["started_at_utc"]).timestamp()
        end = datetime.fromisoformat(r["stopped_at_utc"]).timestamp() if r["stopped_at_utc"] else start + 900
        out.setdefault(r["track_id"], []).append((start, end))
    return out


def not_board(plays, board):
    """Drop plays the board started: same song, overlapping a board_playback row.
    (A play's start is back-dated by where in the song it began, hence the 10 min margin.)"""
    return [p for p in plays
            if not any(s - 600 <= p["start"].timestamp() <= e for s, e in board.get(p["track_id"], ()))]


def merge(history, logged):
    """History wins where both saw the same play; the logger fills the rest."""
    by_track = {}
    for h in history:
        by_track.setdefault(h["track_id"], []).append(h["start"].timestamp())
    kept = [p for p in logged
            if not any(abs(t - p["start"].timestamp()) < SAME_PLAY_S for t in by_track.get(p["track_id"], ()))]
    return sorted(history + kept, key=lambda p: p["start"])


def read_checkins(conn):
    if conn is None or not has_table(conn, "checkins"):
        return []
    cols = {r[1] for r in conn.execute("PRAGMA table_info(checkins)")}
    memory = "has_memory" if "has_memory" in cols else "NULL"
    return [dict(r) for r in conn.execute(
        f"SELECT COALESCE(answered_at_utc, prompted_at_utc) AS at_utc, emotion, valence, arousal, "
        f"words, track_id, track_name, artists, {memory} AS has_memory "
        f"FROM checkins WHERE outcome = 'answered' ORDER BY at_utc")]


# ------------------------------------------------------------------ payload

def pack(plays, checkins, demo=False):
    """Compact JSON: plays as [start_epoch_s, seconds_played, track_index, flags]."""
    artists, artist_ix, tracks, track_ix = [], {}, [], {}

    def track(tid, name, artist):
        key = tid or f"{name}|{artist}"
        if key not in track_ix:
            if artist not in artist_ix:
                artist_ix[artist] = len(artists)
                artists.append(artist)
            track_ix[key] = len(tracks)
            tracks.append([name or "Unknown", artist_ix[artist], tid])
        return track_ix[key]

    packed = []
    for p in plays:
        flags = (SKIPPED if p["skipped"] else 0) | (FROM_HISTORY if p["history"] else 0) | \
                (CHOSEN if p.get("chosen") else 0)
        packed.append([int(p["start"].timestamp()), round(p["ms"] / 1000),
                       track(p["track_id"], p["name"], p["artist"]), flags])
    moods = []
    for c in checkins:
        ti = track(c["track_id"], c["track_name"], first_artist(c["artists"])) if c["track_name"] else -1
        moods.append([int(datetime.fromisoformat(c["at_utc"]).timestamp()), c["emotion"],
                      c["valence"], c["arousal"], ti, c["words"], c["has_memory"]])
    return {"demo": demo, "artists": artists, "tracks": tracks, "plays": packed,
            "checkins": moods, "min_play_s": MIN_PLAY_S}


def build_payload():
    conn = open_music_db()
    try:
        logged, history = logger_plays(conn), history_plays(conn)   # both leave out board plays
        plays = merge(history, logged)
        payload = pack(plays, read_checkins(conn))
    finally:
        if conn is not None:
            conn.close()
    payload["status"] = {"logged": len(logged), "history": len(history), "plays": len(plays),
                         "inbox_path": str(INBOX), "db_found": MUSIC_DB.exists()}
    return payload


# ------------------------------------------------------------------ play along
# The board can play the song each scene is about on your Spotify (Premium; uses
# the user-modify-playback-state permission the logger already signed in with).
# Every song it starts is written to board_playback in listening.db, so these
# plays can be told apart from your own choices: the board leaves them out, and
# later analysis must too. Check-ins are paused while it plays.

BOARD_SCHEMA = """
CREATE TABLE IF NOT EXISTS board_playback (
    id              INTEGER PRIMARY KEY,
    started_at_utc  TEXT NOT NULL,
    stopped_at_utc  TEXT,            -- next song or "stop"; NULL = still playing (or the board died)
    track_id        TEXT NOT NULL,
    track_name      TEXT,
    scene           TEXT,            -- which part of the show picked it
    device_name     TEXT,
    position_ms     INTEGER          -- where in the song it started
);
"""
PAUSE_FILE = REPO / "data" / "checkin_pause_until.txt"   # the check-in scripts' own pause
CHECKIN_PAUSE_S = 20 * 60


class PlayAlong:
    def __init__(self):
        self.sp = None
        self.lock = threading.Lock()

    def _spotify(self):
        if self.sp is None:
            sys.path.insert(0, str(REPO))
            from common import get_spotify   # needs spotipy + the logger's sign-in (.cache)
            self.sp = get_spotify()
        return self.sp

    @staticmethod
    def _db():
        conn = sqlite3.connect(MUSIC_DB, timeout=30)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(BOARD_SCHEMA)
        return conn

    @staticmethod
    def _pause_checkins():
        """Extend (never shorten) the check-in pause, so the board's songs don't get prompts."""
        until = datetime.now(timezone.utc) + timedelta(seconds=CHECKIN_PAUSE_S)
        try:
            current = datetime.fromisoformat(PAUSE_FILE.read_text().strip())
            if current > until:
                return
        except (OSError, ValueError):
            pass
        PAUSE_FILE.parent.mkdir(exist_ok=True)
        PAUSE_FILE.write_text(until.isoformat())

    def _device(self, sp):
        devices = (sp.devices() or {}).get("devices") or []
        active = [d for d in devices if d.get("is_active")]
        if active:
            return active[0]
        phones = [d for d in devices if d.get("type") == "Smartphone"]
        return (phones or devices or [None])[0]

    def play(self, track_id, name=None, scene=None):
        try:
            import spotipy
        except ImportError:
            return {"ok": False, "error": "spotipy isn't installed here (pip install -r requirements.txt)."}
        with self.lock:
            try:
                sp = self._spotify()
                device = self._device(sp)
                if device is None:
                    return {"ok": False, "error": "No Spotify device found. Open Spotify on your phone, then try again."}
                position = 45_000
                conn = self._db()
                row = conn.execute("SELECT duration_ms FROM snapshots WHERE track_id = ? AND duration_ms > 0 LIMIT 1",
                                   (track_id,)).fetchone() if has_table(conn, "snapshots") else None
                if row:
                    position = int(row[0] * 0.3)   # about where the chorus usually is
                sp.start_playback(device_id=device["id"], uris=[f"spotify:track:{track_id}"], position_ms=position)
                now = utc_iso()
                conn.execute("UPDATE board_playback SET stopped_at_utc = ? WHERE stopped_at_utc IS NULL", (now,))
                conn.execute("INSERT INTO board_playback (started_at_utc, track_id, track_name, scene, device_name, position_ms) "
                             "VALUES (?, ?, ?, ?, ?, ?)", (now, track_id, name, scene, device.get("name"), position))
                conn.commit()
                conn.close()
                self._pause_checkins()
                return {"ok": True, "device": device.get("name")}
            except spotipy.SpotifyException as e:
                return {"ok": False, "error": explain_spotify_error(e)}
            except Exception as e:  # network down, no sign-in file, ...
                return {"ok": False, "error": f"Couldn't reach Spotify: {e}"}

    def stop(self):
        with self.lock:
            try:
                conn = self._db()
                conn.execute("UPDATE board_playback SET stopped_at_utc = ? WHERE stopped_at_utc IS NULL", (utc_iso(),))
                conn.commit()
                conn.close()
                self._spotify().pause_playback()
            except Exception:
                pass  # already paused, or no device: nothing to stop
            return {"ok": True}


def utc_iso():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def explain_spotify_error(e):
    msg = str(getattr(e, "msg", e))
    if e.http_status == 404:
        return "Spotify has no active device. Open Spotify on your phone and play anything for a second, then try again."
    if e.http_status == 403 and "premium" in msg.lower():
        return "Spotify says this needs Premium."
    if e.http_status in (401, 403):
        return f"Spotify refused ({msg}). The sign-in may lack playback control: run check_auth.py again."
    return f"Spotify error {e.http_status}: {msg}"


play_along = PlayAlong()

_cache = {"at": 0, "payload": None}


def cached_payload():
    """build_payload() reads every snapshot; on the Pi, do that at most once a minute."""
    if _cache["payload"] is None or time.time() - _cache["at"] > CACHE_S:
        _cache["payload"], _cache["at"] = build_payload(), time.time()
    return _cache["payload"]


def now_playing(demo=False):
    """The logger's latest snapshot: what is playing now (or was last)."""
    if demo:
        return {"demo": True}
    conn = open_music_db()
    if conn is None or not has_table(conn, "snapshots"):
        return {}
    try:
        last = conn.execute("SELECT polled_at_utc, is_playing, track_id, track_name, artists, progress_ms, "
                            "duration_ms FROM snapshots WHERE track_id IS NOT NULL ORDER BY id DESC LIMIT 1").fetchone()
        newest = conn.execute("SELECT polled_at_utc FROM snapshots ORDER BY id DESC LIMIT 1").fetchone()
    finally:
        conn.close()
    if not last:
        return {}
    out = dict(last)
    out["artist"] = first_artist(out.pop("artists"))
    out["at"] = int(datetime.fromisoformat(out.pop("polled_at_utc")).timestamp())
    out["logger_seen"] = int(datetime.fromisoformat(newest[0]).timestamp())
    return out


def workout_payload(demo_only=False):
    """'Songs during workouts' panel: the analysis lives in ../workout_songs.py."""
    sys.path.insert(0, str(REPO))
    import workout_songs
    if demo_only:
        return workout_songs.board_payload(*workout_songs.demo_results(), demo=True)
    results, tracks = workout_songs.analyze()
    payload = workout_songs.board_payload(results, tracks)
    if not results:  # nothing real yet: show made-up workouts, with the note on what to switch on
        demo = workout_songs.board_payload(*workout_songs.demo_results(), demo=True)
        demo["notes"] = payload["notes"]
        payload = demo
    return payload


# ------------------------------------------------------------------ demo data
# A made-up listener: calm music in the morning, upbeat in the afternoon,
# moodier at night, and songs that become obsessions and then fade.

DEMO_ARTISTS = {
    "morning": ["Paper Lanterns", "Slow Tide", "Juniper Hall"],
    "day": ["Neon Harbor", "The Quick Foxes", "Saltwater Radio", "Velvet Arcade"],
    "night": ["Lowlight", "Midnight Orchard", "Glass Animals Club"],
    "anytime": ["Marigold", "Echo Park Ensemble", "Tin Roof", "Hollow Pines", "Satellite Sun",
                "Coastal Drive", "Amber Room", "Northern Static"],
}
WORDS = ["Golden", "Hours", "Paper", "Moon", "River", "Glow", "Static", "Fever", "Summer", "Signal",
         "Drift", "Echo", "Velvet", "Waves", "Ghost", "Satellite", "Honey", "Neon", "Quiet", "Run",
         "Afterglow", "Lights", "Ocean", "Tides", "Home", "Blue", "Wild", "Slow", "Heart", "Fire"]
GEMS_BY_PERIOD = {
    "morning": ["peacefulness", "tenderness", "nostalgia", "wonder"],
    "day": ["joyful activation", "power", "joyful activation", "wonder"],
    "night": ["nostalgia", "sadness", "tension", "transcendence", "tenderness"],
}


def demo_payload(days=540, seed=11):
    rng = random.Random(seed)
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    start_day = now - timedelta(days=days)
    songs = {}  # artist -> list of (track_id, name, born_day, lifetime_days, peak weight)
    for group in DEMO_ARTISTS.values():
        for a in group:
            songs[a] = []
            for i in range(rng.randint(6, 14)):
                name = f"{rng.choice(WORDS)} {rng.choice(WORDS)}"
                born = rng.uniform(-200, days)
                life = rng.uniform(20, 160)
                songs[a].append((f"demo-{a}-{i}", name, born, life, rng.uniform(0.3, 3)))
    # Taste drifts: each artist has a "season" when it is favoured.
    season = {a: (rng.uniform(0, days), rng.uniform(60, 260)) for a in songs}

    def period(hour):
        return "morning" if 6 <= hour < 11 else "day" if 11 <= hour < 19 else "night"

    plays, checkins = [], []
    for d in range(days):
        day = start_day + timedelta(days=d)
        weekend = day.weekday() >= 5
        sessions = rng.choice([1, 2, 2, 3, 3, 4]) + (1 if weekend else 0)
        for _ in range(sessions):
            local_hour = rng.choice([7, 8, 8, 9, 12, 13, 15, 16, 17, 18, 20, 21, 22, 23, 23, 0, 1])
            t = day.replace(hour=0) + timedelta(hours=local_hour + 5, minutes=rng.randint(0, 59))
            per = period(local_hour)
            pool = DEMO_ARTISTS[per] + DEMO_ARTISTS["anytime"]
            weights = []
            for a in pool:
                mid, width = season[a]
                w = (2.6 if a in DEMO_ARTISTS[per] else 1.0) * (0.25 + 1.5 * max(0, 1 - abs(d - mid) / width))
                weights.append(w)
            for _ in range(rng.randint(4, 18)):
                artist = rng.choices(pool, weights)[0]
                # A song can't be played before it "comes out" (so discovery shows up).
                alive = [(s, 0 if d < s[2] else max(0.02, s[4] * (1 - abs(d - s[2] - s[3] / 3) / s[3])))
                         for s in songs[artist]]
                if not any(w for _, w in alive):
                    alive = [(s, 1) for s, _ in alive]
                tid, name, *_ = rng.choices([s for s, _ in alive], [w for _, w in alive])[0]
                length = rng.randint(150, 280)
                skipped = rng.random() < (0.12 if per != "day" else 0.22)
                ms = rng.randint(3, 60) * 1000 if skipped else length * 1000
                plays.append({"start": t, "ms": ms, "track_id": tid, "name": name, "artist": artist,
                              "history": d < days - 20, "skipped": skipped,
                              "chosen": rng.random() < 0.3})
                t += timedelta(milliseconds=ms + rng.randint(0, 4000))
            if d > days - 40 and rng.random() < 0.6:
                emo = rng.choice(GEMS_BY_PERIOD[per])
                val = {"sadness": -1, "tension": -1}.get(emo, rng.choice([0, 1, 2]))
                aro = {"morning": rng.choice([-2, -1, 0]), "day": rng.choice([0, 1, 2]),
                       "night": rng.choice([-1, 0, 1])}[per]
                p = plays[-1]
                checkins.append({"at_utc": t.isoformat(), "emotion": emo, "valence": val, "arousal": aro,
                                 "words": None, "track_id": p["track_id"], "track_name": p["name"],
                                 "artists": p["artist"], "has_memory": 1 if rng.random() < 0.15 else None})
    payload = pack(sorted(plays, key=lambda p: p["start"]), checkins, demo=True)
    payload["status"] = {"inbox_path": str(INBOX)}
    return payload


# ------------------------------------------------------------------ web server

class Handler(BaseHTTPRequestHandler):
    demo_only = False
    lock = threading.Lock()

    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _allowed(self):
        """On the home network, only someone with the key gets in."""
        if self.client_address[0] in ("127.0.0.1", "::1") or HOST in ("127.0.0.1", "localhost"):
            return True
        url = urlparse(self.path)
        given = (parse_qs(url.query).get("key") or [""])[0]
        if KEY and given and hmac.compare_digest(given, KEY):
            # Remember it in a cookie so the address bar no longer needs it.
            self.send_response(303)
            self.send_header("Location", url.path or "/")
            self.send_header("Set-Cookie", f"taste_key={KEY}; Max-Age=31536000; Path=/; HttpOnly; SameSite=Lax")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return None
        for part in (self.headers.get("Cookie") or "").split(";"):
            name, _, value = part.strip().partition("=")
            if KEY and name == "taste_key" and hmac.compare_digest(value, KEY):
                return True
        self._send(403, b"Open the board with the link that has ?key= in it "
                        b"(run: bash pi/taste_service.sh on the Pi to see it).", "text/plain; charset=utf-8")
        return False

    def do_GET(self):
        ok = self._allowed()
        if not ok:
            return
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            return self._send(200, (HERE / "live.html").read_bytes(), "text/html; charset=utf-8")
        if path == "/stats":
            return self._send(200, (HERE / "board.html").read_bytes(), "text/html; charset=utf-8")
        if path == "/api/covers":
            body = {"demo": self.demo_only, "progress": covers.progress,
                    **({"t": {}, "a": {}} if self.demo_only else covers.available())}
            return self._send(200, json.dumps(body).encode(), "application/json")
        if path == "/api/now":
            return self._send(200, json.dumps(now_playing(self.demo_only)).encode(), "application/json")
        if path.startswith("/covers/"):
            f = covers.file_path(unquote(path[len("/covers/"):]))
            if f:
                self.send_response(200)
                body = f.read_bytes()
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "max-age=604800")
                self.end_headers()
                return self.wfile.write(body)
        if path == "/api/data":
            with self.lock:
                payload = demo_payload() if self.demo_only else cached_payload()
            if not self.demo_only and not payload["plays"]:
                demo = demo_payload()
                demo["status"] = payload["status"]
                demo["empty_real"] = True
                payload = demo
            elif not self.demo_only:
                covers.fetch_in_background(covers.wanted(payload, MUSIC_DB), log=lambda m: None)
            body = json.dumps(payload, separators=(",", ":")).encode()
            return self._send(200, body, "application/json")
        if path == "/api/workouts":
            with self.lock:
                payload = workout_payload(self.demo_only)
            return self._send(200, json.dumps(payload, separators=(",", ":"), default=str).encode(),
                              "application/json")
        self._send(404, b"not found", "text/plain")

    def do_POST(self):
        if not self._allowed():
            return
        path = urlparse(self.path).path
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        except ValueError:
            body = {}
        if self.demo_only:
            return self._send(200, json.dumps({"ok": False, "error": "Play along only works with your real data."}).encode(),
                              "application/json")
        if path == "/api/play" and str(body.get("track_id") or "").isalnum():
            result = play_along.play(body["track_id"], body.get("name"), body.get("scene"))
            return self._send(200, json.dumps(result).encode(), "application/json")
        if path == "/api/stop":
            return self._send(200, json.dumps(play_along.stop()).encode(), "application/json")
        self._send(404, b"not found", "text/plain")

    def log_message(self, fmt, *args):
        pass  # keep the console quiet


def serve(demo_only=False, open_browser=True):
    Handler.demo_only = demo_only
    try:
        if HOST not in ("127.0.0.1", "localhost") and not KEY:
            print("TASTE_HOST opens the board to the network, so TASTE_KEY must be set too.")
            return
        server = ThreadingHTTPServer((HOST, PORT), Handler)
    except OSError as e:
        print(f"Port {PORT} is busy ({e}). Is the board already open? Try http://127.0.0.1:{PORT}")
        return
    url = f"http://127.0.0.1:{PORT}/"
    print(f"Music taste board: {url}   charts: {url}stats   (Ctrl+C to stop)")
    if open_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("Stopped.")


def print_status():
    p = build_payload()
    s = p["status"]
    print(f"Database: {MUSIC_DB} ({'found' if s['db_found'] else 'not found'})")
    print(f"Plays from the logger: {s['logged']}")
    print(f"Plays from Spotify's extended history: {s['history']}  (inbox: {s['inbox_path']})")
    print(f"Plays on the board after removing duplicates: {s['plays']}")
    if p["plays"]:
        first = datetime.fromtimestamp(p["plays"][0][0]).strftime("%Y-%m-%d")
        last = datetime.fromtimestamp(p["plays"][-1][0]).strftime("%Y-%m-%d")
        print(f"From {first} to {last}, {len(p['artists'])} artists, {len(p['tracks'])} songs")
    print(f"Answered check-ins: {len(p['checkins'])}")
    c = covers.available()
    print(f"Cached covers: {len(c['t'])} songs, {len(c['a'])} artists ({covers.COVER_DIR})")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", nargs="?", default="serve", choices=["serve", "status", "demo", "covers"])
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()
    if args.command == "status":
        return print_status()
    if args.command == "covers":
        items = covers.wanted(build_payload(), MUSIC_DB)
        print(f"Looking up {len(items)} covers (already cached ones are skipped)...")
        covers.fetch(items)
        c = covers.available()
        return print(f"Done. Cached: {len(c['t'])} songs, {len(c['a'])} artists.")
    serve(demo_only=args.command == "demo", open_browser=not args.no_browser)


if __name__ == "__main__":
    main()
