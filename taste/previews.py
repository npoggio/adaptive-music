"""30-second song previews for the board's "Play along", played in the page itself.

Spotify can't play audio inside a page without taking over your account's one
playback device (and it would land in the logger as your own listening), so the
board uses Apple's free iTunes Search API instead: it gives a ~30 s preview clip
for most songs, without signing in.
    https://itunes.apple.com/search?term=<title artist>&entity=song

Matching is strict: the artist must match and the title must match after
removing extras like "(feat. ...)" or "- Remastered". No match means no preview
(the page stays quiet), never a different song.

Clips are saved in taste/data/previews/ (git-ignored) and served by the board,
so each is downloaded once and the page can blend them smoothly.
"""
import json
import re
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
DIR = HERE / "data" / "previews"
INDEX = DIR / "index.json"
COUNTRY = "US"                      # store to search; most songs have previews in every store
RETRY_MISSING_S = 30 * 86400
USER_AGENT = "adaptive-music-board/1.0"

SEARCH_GAP_S = 3.5                  # Apple allows roughly 20 searches a minute; stay under it
BACKOFF_S = 90                      # after Apple says "too many" (HTTP 403/429), wait this long

_lock = threading.Lock()
_search_lock = threading.Lock()
_index = None
_last_search = 0.0
_blocked_until = 0.0


def _load():
    global _index
    if _index is None:
        try:
            _index = json.loads(INDEX.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _index = {}
    return _index


def _save():
    DIR.mkdir(parents=True, exist_ok=True)
    tmp = INDEX.with_suffix(".tmp")
    tmp.write_text(json.dumps(_index), encoding="utf-8")
    tmp.replace(INDEX)


def norm(text, title=False):
    """'Señorita (feat. X) - 2011 Remaster' -> 'senorita'."""
    t = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()
    if title:
        t = re.sub(r"\s*[\(\[].*?[\)\]]", "", t)          # (feat. ...), [Live], (Radio Edit)
        t = re.split(r"\s+-\s+", t)[0]                    # " - Remastered 2011"
        t = re.split(r"\s+(feat|ft|with)\.?\s+", t)[0]
    t = re.sub(r"&", " and ", t)
    t = re.sub(r"[^a-z0-9 ]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def same_song(name, artist, result):
    """Strict: main artist and cleaned-up title both have to agree."""
    a, ra = norm(artist), norm(result.get("artistName"))
    if not a or not ra or not (a in ra or ra in a):
        return False
    t, rt = norm(name, title=True), norm(result.get("trackName"), title=True)
    if not t or not rt:
        return False
    return t == rt or (min(len(t), len(rt)) >= 6 and (t.startswith(rt) or rt.startswith(t)))


def _get(url, timeout=12):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


class Busy(Exception):
    """Apple is rate-limiting us: try this song again later."""


def search(name, artist):
    """The preview URL for this exact song, or None."""
    global _last_search, _blocked_until
    with _search_lock:   # one search at a time, spaced out
        if time.time() < _blocked_until:
            raise Busy()
        time.sleep(max(0.0, _last_search + SEARCH_GAP_S - time.time()))
        _last_search = time.time()
        try:
            return _search(name, artist)
        except urllib.error.HTTPError as e:
            if e.code in (403, 429):
                _blocked_until = time.time() + BACKOFF_S
                raise Busy() from e
            raise


def _search(name, artist):
    term = f"{norm(name, title=True)} {norm(artist)}"
    q = urllib.parse.urlencode({"term": term, "entity": "song", "limit": 15, "country": COUNTRY})
    results = json.loads(_get("https://itunes.apple.com/search?" + q)).get("results") or []
    ok = [r for r in results if r.get("previewUrl") and same_song(name, artist, r)]
    # Prefer the exact title (the studio version) over e.g. "Hello (Live at ...)".
    exact = [r for r in ok if norm(r.get("trackName"), title=True) == norm(name, title=True)
             and "live" not in (r.get("trackName") or "").lower()]
    return (exact or ok or [{}])[0].get("previewUrl")


def preview(key, name, artist, log=lambda m: None):
    """Path like '/previews/p_<key>.m4a' for this song, or None. key = Spotify track id."""
    safe = re.sub(r"[^A-Za-z0-9]", "", key)[:40] or norm(f"{name} {artist}").replace(" ", "")[:40]
    with _lock:
        entry = _load().get(safe)
    if entry:
        if entry.get("file") and (DIR / entry["file"]).is_file():
            return "/previews/" + entry["file"]
        if not entry.get("file") and time.time() - entry.get("at", 0) < RETRY_MISSING_S:
            return None
    result = {"at": time.time()}
    try:
        url = search(name, artist)
        if url:
            data = _get(url, timeout=20)
            DIR.mkdir(parents=True, exist_ok=True)
            fname = f"p_{safe}.m4a"
            (DIR / fname).write_bytes(data)
            result["file"] = fname
    except Exception as e:   # offline, rate-limited: don't remember, try again next time
        log(f"Preview lookup failed for {name}: {e}")
        return None
    with _lock:
        _load()[safe] = result
        _save()
    return "/previews/" + result["file"] if result.get("file") else None


def file_path(name):
    target = (DIR / name).resolve()
    return target if target.parent == DIR.resolve() and target.is_file() else None
