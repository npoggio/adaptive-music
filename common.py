"""Shared helpers: paths, database, Spotify client, logging.

All paths are relative to this file, so the scripts work no matter which
folder they are started from (important when Windows starts them at logon).
"""
import logging
import logging.handlers
import socket
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
DB_PATH = DATA / "listening.db"

SCOPES = [
    "user-read-playback-state",
    "user-read-currently-playing",
    "user-read-recently-played",
    "user-modify-playback-state",
]


def utc_now():
    """Current time as an ISO 8601 UTC string, e.g. 2026-12-20T23:40:01.123+00:00."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def parse_utc(text):
    return datetime.fromisoformat(text)


def connect_db():
    """Open the shared SQLite database.

    WAL mode lets the logger keep writing while the check-in popup or
    events.py read the same file at the same time.
    """
    DATA.mkdir(exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def get_spotify():
    # Imported here so scripts that don't need Spotify (events.py) start fast
    # and work without network.
    from dotenv import load_dotenv
    import spotipy
    from spotipy.oauth2 import SpotifyOAuth

    load_dotenv(ROOT / ".env")
    auth = SpotifyOAuth(scope=" ".join(SCOPES), cache_path=str(ROOT / ".cache"))
    return spotipy.Spotify(auth_manager=auth, requests_timeout=15, retries=3)


def setup_logging(name):
    """Log to data/<name>.log and to the console (if there is one)."""
    DATA.mkdir(exist_ok=True)
    # Rotating: at most 3 files of 1 MB each, so the Pi's SD card never fills up.
    handlers = [logging.handlers.RotatingFileHandler(
        DATA / f"{name}.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8")]
    handlers.append(logging.StreamHandler())
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=handlers,
    )
    return logging.getLogger(name)


def single_instance(port):
    """Return a socket that holds a local port, or None if another copy runs.

    Keep the returned socket alive for the lifetime of the program. Windows
    releases the port automatically when the process exits, even on a crash.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):  # Windows: really exclusive
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    try:
        sock.bind(("127.0.0.1", port))
    except OSError:
        return None
    return sock
