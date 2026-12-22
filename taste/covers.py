"""Album covers and artist pictures for the animated board, cached on disk.

Spotify's public oEmbed endpoint gives a cover picture for any track or artist
link without signing in:
    https://open.spotify.com/oembed?url=https://open.spotify.com/track/<id>
If that fails and you are signed in (the logger's .cache file), the Web API's
single-track lookup is tried instead.

Pictures are saved in taste/data/covers/ (git-ignored) and served by the board
from there, so each one is downloaded once. Lookups that found nothing are
retried after a week.

  python taste/taste.py covers     fetch now and print progress
"""
import json
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
COVER_DIR = HERE / "data" / "covers"
INDEX = COVER_DIR / "index.json"
USER_AGENT = "adaptive-music-board/1.0"
PAUSE_S = 0.3              # between requests, to be polite
RETRY_MISSING_S = 7 * 86400
MAX_TRACKS = 400           # most-played songs to fetch covers for
MAX_ARTISTS = 60
BIG_COVERS = 80            # the first ones (recent + most played) are fetched at 640px, the rest at 300px

_lock = threading.Lock()
_index = None
progress = {"running": False, "done": 0, "todo": 0}


def _load():
    global _index
    if _index is None:
        try:
            _index = json.loads(INDEX.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _index = {}
    return _index


def _save():
    COVER_DIR.mkdir(parents=True, exist_ok=True)
    tmp = INDEX.with_suffix(".tmp")
    tmp.write_text(json.dumps(_index), encoding="utf-8")
    tmp.replace(INDEX)


def available():
    """{"t": {track_id: "/covers/file.jpg"}, "a": {artist_name: "/covers/file.jpg"}}"""
    with _lock:
        idx = _load()
        out = {"t": {}, "a": {}}
        for key, entry in idx.items():
            if entry.get("file"):
                kind, _, ident = key.partition(":")
                out["t" if kind == "t" else "a"][entry.get("name") or ident] = "/covers/" + entry["file"]
        return out


def _get(url, timeout=15):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _oembed_thumb(kind, spotify_id):
    link = f"https://open.spotify.com/{kind}/{spotify_id}"
    doc = json.loads(_get("https://open.spotify.com/oembed?url=" + urllib.parse.quote(link, safe="")))
    return doc.get("thumbnail_url")


_sp = None


def _api_thumb(kind, spotify_id):
    """Fallback through the Web API (needs the logger's sign-in)."""
    global _sp
    if _sp is False:
        return None
    try:
        if _sp is None:
            import sys
            sys.path.insert(0, str(HERE.parent))
            from common import get_spotify
            _sp = get_spotify()
        item = _sp.track(spotify_id) if kind == "track" else _sp.artist(spotify_id)
        images = (item.get("album") or {}).get("images") if kind == "track" else item.get("images")
        images = sorted(images or [], key=lambda i: abs((i.get("width") or 300) - 300))
        return images[0]["url"] if images else None
    except Exception:
        _sp = False  # not signed in, or the endpoint is not available: stop trying
        return None


def _fetch_one(kind, spotify_id, name, log, big=False):
    key = f"{kind[0]}:{spotify_id}"
    with _lock:
        entry = _load().get(key)
    if entry and (entry.get("file") or time.time() - entry.get("at", 0) < RETRY_MISSING_S):
        return False
    thumb = None
    try:
        thumb = _oembed_thumb(kind, spotify_id)
    except (urllib.error.URLError, ValueError, OSError) as e:
        log(f"oEmbed failed for {kind} {name}: {e}")
    if not thumb:
        thumb = _api_thumb(kind, spotify_id)
    result = {"at": time.time(), "name": name if kind == "artist" else None}
    if thumb:
        # Spotify cover links differ only in a size code: ...00001e02... is 300px, ...0000b273... is 640px.
        urls = [thumb.replace("00001e02", "0000b273"), thumb] if big and "00001e02" in thumb else [thumb]
        data = None
        for url in urls:
            try:
                data = _get(url)
                break
            except (urllib.error.URLError, OSError) as e:
                err = e
        if data is None:
            log(f"Download failed for {name}: {err}")
            return True   # not saved: try again next time (network trouble is usually short)
        fname = f"{kind[0]}_{spotify_id}.jpg"
        COVER_DIR.mkdir(parents=True, exist_ok=True)
        (COVER_DIR / fname).write_bytes(data)
        result["file"] = fname
    with _lock:
        _load()[key] = result
        _save()
    return True


def wanted(payload, music_db):
    """Which tracks and artists to fetch: the most-played ones plus the latest few."""
    secs = {}
    for start, played, ti, _ in payload["plays"]:
        secs[ti] = secs.get(ti, 0) + played
    top = sorted(secs, key=secs.get, reverse=True)[:MAX_TRACKS]
    recent = [p[2] for p in payload["plays"][-40:]][::-1]
    order, seen = [], set()
    for ti in recent + top + [c[4] for c in payload["checkins"] if c[4] >= 0]:
        tid = payload["tracks"][ti][2] if len(payload["tracks"][ti]) > 2 else None
        if tid and not tid.startswith("demo") and ti not in seen:
            seen.add(ti)
            order.append(("track", tid, payload["tracks"][ti][0]))
    # Artist ids are only known from the logger (history files have names only).
    artist_ids = {}
    if music_db.exists():
        try:
            conn = sqlite3.connect(f"file:{music_db.as_posix()}?mode=ro", uri=True, timeout=30)
            for artists, ids in conn.execute(
                    "SELECT DISTINCT artists, artist_ids FROM snapshots WHERE artist_ids IS NOT NULL"):
                name, aid = (artists or "").split(", ")[0], (ids or "").split(",")[0]
                if name and aid:
                    artist_ids[name] = aid
            conn.close()
        except sqlite3.Error:
            pass
    a_secs = {}
    for ti, s in secs.items():
        a = payload["artists"][payload["tracks"][ti][1]]
        a_secs[a] = a_secs.get(a, 0) + s
    for a in sorted(a_secs, key=a_secs.get, reverse=True)[:MAX_ARTISTS]:
        if a in artist_ids:
            order.append(("artist", artist_ids[a], a))
    return order


def fetch(items, log=print):
    progress.update(running=True, done=0, todo=len(items))
    try:
        for n, (kind, sid, name) in enumerate(items):
            if _fetch_one(kind, sid, name, log, big=n < BIG_COVERS):
                time.sleep(PAUSE_S)
            progress["done"] += 1
    finally:
        progress["running"] = False


def fetch_in_background(items, log=print):
    if progress["running"] or not items:
        return
    threading.Thread(target=fetch, args=(items, log), daemon=True).start()


def file_path(name):
    """Safe path for /covers/<name>, or None."""
    target = (COVER_DIR / name).resolve()
    return target if target.parent == COVER_DIR.resolve() and target.is_file() else None
