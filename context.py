"""Coarse place and activity context from iPhone Shortcuts, stored in data/listening.db.

Run:
  python context.py                  show the current context and the last events
  python context.py --watch          collect events from ntfy every minute (context_autostart.ps1)
  python context.py --setup          send the Shortcut URL and salt to your phone (ntfy app)
  python context.py --test "arrive home"   send a test event, as a Shortcut would

How it works
------------
iPhone Shortcuts "personal automations" (arrive/leave a place, Driving Focus,
Apple Watch workouts, opening Spotify) open a URL like

    https://ntfy.sh/<NTFY_TOPIC>-ctx/publish?message=arrive+home

ntfy keeps each message for 12 hours, so this works anywhere (no home Wi-Fi
needed), and the laptop picks the messages up whenever it is awake. Nothing
shows up on the phone: you are not subscribed to the -ctx topic.

Messages (one short line each):
  arrive <place>   leave <place>     place is one word you choose: home, gym, work...
  start <activity> stop <activity>   drive, bike, walk, run, workout
  cell <hash>      a fingerprint of roughly where you are (about 100 m), used
                   only to tell familiar places from new ones

Privacy: no GPS coordinates ever leave the phone. The "Where am I" Shortcut
rounds your position to about 100 m, adds a secret salt (CONTEXT_SALT) and
sends only a SHA-256 hash of that. The laptop can count how often you've been
in the same spot, but can't tell where it is.

Check-ins are skipped while you're driving, biking or running
(see moving_now(), used by checkin.ready_to_prompt).
"""
import argparse
import json
import os
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import requests
from dotenv import load_dotenv

from common import DATA, ROOT, connect_db, parse_utc, setup_logging, utc_now

ENV_FILE = ROOT / ".env"
load_dotenv(ENV_FILE)
SERVER = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
TOPIC = os.environ.get("NTFY_TOPIC", "")
CONTEXT_TOPIC = os.environ.get("CONTEXT_TOPIC", f"{TOPIC}-ctx" if TOPIC else "")
LAST_ID_FILE = DATA / "ntfy_last_context_id.txt"
POLL_SECONDS = 60

# Words the Shortcuts may send -> the activity name we store.
ACTIVITIES = {
    "drive": "driving", "driving": "driving", "car": "driving",
    "bike": "biking", "biking": "biking", "cycle": "biking", "cycling": "biking",
    "walk": "walking", "walking": "walking",
    "run": "running", "running": "running",
    "workout": "workout",
}
MOVING = {"driving", "biking", "running"}   # no check-ins during these
MAX_ACTIVITY_H = 4    # a "start" without a "stop" counts for at most this long
MAX_PLACE_H = 24      # same for "arrive" without "leave"
CELL_FRESH_MIN = 60   # a location fingerprint describes the next hour

SCHEMA = """
CREATE TABLE IF NOT EXISTS context_events (
    id              INTEGER PRIMARY KEY,
    at_utc          TEXT NOT NULL,   -- when ntfy received it, capped at this PC's clock (UTC)
    kind            TEXT NOT NULL,   -- arrive, leave, start, stop, cell, unknown
    value           TEXT,            -- place label, activity, or location fingerprint
    familiarity     TEXT,            -- cell only: new / occasional / familiar
    days_seen       INTEGER,         -- cell only: earlier days with the same fingerprint
    raw             TEXT,            -- the message as sent, for debugging
    ntfy_id         TEXT UNIQUE,     -- stops double imports
    received_at_utc TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_context_time ON context_events(at_utc);
"""


def ensure_schema(conn):
    conn.executescript(SCHEMA)


# --- Parsing and storing ------------------------------------------------------

def parse_message(text):
    """'arrive home' -> ('arrive', 'home'). Unknown text -> ('unknown', None)."""
    words = re.split(r"[\s+_]+", (text or "").strip().lower())
    words = [w for w in words if w]
    if len(words) < 2:
        return "unknown", None
    a, b = words[0], words[1]
    if a in ("start", "stop", "end") or b in ("start", "stop", "end"):
        verb, thing = (a, b) if a in ("start", "stop", "end") else (b, a)
        if thing in ACTIVITIES:
            return ("stop" if verb == "end" else verb), ACTIVITIES[thing]
    if a in ("arrive", "leave"):
        return a, b
    if a == "cell" and re.fullmatch(r"[0-9a-f]{12,}", b):
        return "cell", b[:16]  # 64 bits is plenty to tell places apart
    return "unknown", None


def familiarity_of(days_seen):
    if days_seen == 0:
        return "new"
    return "occasional" if days_seen < 4 else "familiar"


def store_event(conn, ntfy_id, at_utc, text):
    kind, value = parse_message(text)
    familiarity = days_seen = None
    if kind == "cell":
        # Count earlier *days* (local time) in this spot, so sitting somewhere
        # for one long afternoon doesn't make it "familiar".
        today = parse_utc(at_utc).astimezone().date()
        rows = conn.execute(
            "SELECT at_utc FROM context_events WHERE kind='cell' AND value=? AND at_utc<?",
            (value, at_utc)).fetchall()
        days = {parse_utc(r["at_utc"]).astimezone().date() for r in rows}
        days.discard(today)
        days_seen = len(days)
        familiarity = familiarity_of(days_seen)
    cur = conn.execute(
        """INSERT OR IGNORE INTO context_events
           (at_utc, kind, value, familiarity, days_seen, raw, ntfy_id, received_at_utc)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (at_utc, kind, value, familiarity, days_seen, (text or "")[:200], ntfy_id, utc_now()))
    conn.commit()
    return cur.rowcount == 1, kind, value, familiarity


# --- What is the context at a given moment? -----------------------------------

def context_at(conn, at=None):
    """Return {'place', 'familiarity', 'activity'} at a moment (default: now).

    place:       a label (home, gym...), 'elsewhere' (left a known place and a
                 fingerprint arrived since), or None (don't know).
    familiarity: 'familiar' for labelled places, else from the fingerprint.
    activity:    driving / biking / walking / running / workout, or 'stationary'.
    Usable later in Phase 2 to tag every song with its context.
    """
    at = at or datetime.now(timezone.utc)
    at_s = at.isoformat(timespec="milliseconds")

    def since(hours):
        return (at - timedelta(hours=hours)).isoformat(timespec="milliseconds")

    # Activity: the most recent start/stop wins.
    activity = "stationary"
    row = conn.execute(
        "SELECT kind, value FROM context_events WHERE kind IN ('start','stop') "
        "AND at_utc<=? AND at_utc>=? ORDER BY at_utc DESC LIMIT 1",
        (at_s, since(MAX_ACTIVITY_H))).fetchone()
    if row and row["kind"] == "start":
        activity = row["value"]

    place, familiarity = None, None
    row = conn.execute(
        "SELECT kind, value, at_utc FROM context_events WHERE kind IN ('arrive','leave') "
        "AND at_utc<=? AND at_utc>=? ORDER BY at_utc DESC LIMIT 1",
        (at_s, since(MAX_PLACE_H))).fetchone()
    if row and row["kind"] == "arrive":
        place, familiarity = row["value"], "familiar"
    else:
        after = row["at_utc"] if row else since(MAX_PLACE_H)
        cell = conn.execute(
            "SELECT familiarity FROM context_events WHERE kind='cell' "
            "AND at_utc<=? AND at_utc>=? AND at_utc>? ORDER BY at_utc DESC LIMIT 1",
            (at_s, since(CELL_FRESH_MIN / 60), after)).fetchone()
        if cell:
            place, familiarity = "elsewhere", cell["familiarity"]
    return {"place": place, "familiarity": familiarity, "activity": activity}


def moving_now(conn):
    """Return 'driving'/'biking'/'running' if check-ins should wait, else None."""
    activity = context_at(conn)["activity"]
    return activity if activity in MOVING else None


# --- Talking to ntfy -------------------------------------------------------------

def fetch_new(since):
    """Messages on the context topic after `since` (an id or e.g. '12h')."""
    r = requests.get(f"{SERVER}/{CONTEXT_TOPIC}/json",
                     params={"poll": "1", "since": since}, timeout=30)
    r.raise_for_status()
    out = []
    for line in r.text.splitlines():
        if line.strip():
            event = json.loads(line)
            if event.get("event") == "message":
                out.append(event)
    return out


def collect_once(conn, log):
    try:
        since = LAST_ID_FILE.read_text().strip() or "12h"
    except FileNotFoundError:
        since = "12h"  # ntfy keeps messages 12 hours
    for event in fetch_new(since):
        # The earlier of ntfy's time and our clock: if this PC's clock runs a
        # little slow, a just-arrived event must not look like it's in the
        # future (and Spotify snapshots use this PC's clock too).
        at = min(datetime.fromtimestamp(event["time"], timezone.utc), datetime.now(timezone.utc))
        at = at.isoformat(timespec="milliseconds")
        new, kind, value, fam = store_event(conn, event["id"], at, event.get("message", ""))
        if new:
            log.info("%s %s%s", kind, value if kind != "cell" else "(fingerprint)",
                     f" -> {fam}" if fam else "")
        LAST_ID_FILE.write_text(event["id"])


def watch():
    log = setup_logging("context")
    if not CONTEXT_TOPIC:
        raise SystemExit("NTFY_TOPIC is missing from .env (run autostart.ps1 first).")
    conn = connect_db()
    ensure_schema(conn)
    log.info("Collecting context events every %ss.", POLL_SECONDS)
    while True:
        try:
            collect_once(conn, log)
        except requests.RequestException as e:
            log.warning("Could not reach ntfy (%s). Will try again.", e)
        except Exception:
            log.exception("Unexpected error; carrying on.")
        time.sleep(POLL_SECONDS)


def base_url():
    return f"{SERVER}/{CONTEXT_TOPIC}/publish?message="


def ensure_salt():
    salt = os.environ.get("CONTEXT_SALT", "")
    if not salt:
        salt = secrets.token_hex(12)
        with open(ENV_FILE, "a", encoding="utf-8") as f:
            f.write(f"\nCONTEXT_SALT={salt}\n")
        os.environ["CONTEXT_SALT"] = salt
    return salt


def send_setup():
    """Send the two values the Shortcuts need to the phone, so they can be
    copied there (long-press the notification > Copy). Keeps them out of chat."""
    salt = ensure_salt()
    for title, text in (("Shortcut URL (copy)", base_url()), ("Location salt (copy)", salt)):
        requests.post(SERVER, json={"topic": TOPIC, "title": title, "message": text,
                                    "tags": ["round_pushpin"], "priority": 2},
                      timeout=15).raise_for_status()
    print("Sent to your phone (ntfy app): the Shortcut URL and the location salt.")


# --- Command line ------------------------------------------------------------------

def show(conn):
    now = context_at(conn)
    print(f"Now: place={now['place'] or 'unknown'}  familiarity={now['familiarity'] or '-'}  "
          f"activity={now['activity']}")
    print("\nLast events (local time):")
    for r in conn.execute("SELECT * FROM context_events ORDER BY at_utc DESC LIMIT 15"):
        when = parse_utc(r["at_utc"]).astimezone().strftime("%a %H:%M")
        what = f"{r['kind']} {r['value'] or r['raw']}"
        if r["kind"] == "cell":
            what = f"cell ({r['familiarity']}, seen on {r['days_seen']} earlier days)"
        print(f"  {when}  {what}")


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--watch", action="store_true", help="collect events forever")
    p.add_argument("--setup", action="store_true", help="send Shortcut URL + salt to the phone")
    p.add_argument("--test", metavar="MESSAGE", help='send a test event, e.g. "start bike"')
    args = p.parse_args()
    if args.watch:
        return watch()
    if not CONTEXT_TOPIC:
        raise SystemExit("NTFY_TOPIC is missing from .env (run autostart.ps1 first).")
    if args.setup:
        return send_setup()
    conn = connect_db()
    ensure_schema(conn)
    if args.test:
        requests.get(base_url() + quote(args.test), timeout=15).raise_for_status()
        time.sleep(2)
        collect_once(conn, setup_logging("context"))
    show(conn)


if __name__ == "__main__":
    main()
