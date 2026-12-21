"""Check-ins as phone notifications (iPhone + Apple Watch) via ntfy.

  python phone_checkin.py          run: random check-ins + record the answers
  python phone_checkin.py --now    send one check-in right now
  python phone_checkin.py --test   send a plain test notification

How a check-in works
  The notification has two ways to answer:
  - Tap it: a one-screen page opens (docs/checkin.html, hosted on GitHub
    Pages) with all nine GEMS feelings, mood, energy and a word or two.
    Press Save and the page confirms once this script has stored it.
  - Quick answer (long-press on iPhone, or on the Apple Watch): three
    buttons, one per GEMS higher-order factor: Sublime, Vital, Uneasy.
    You get a "Saved" notification back; tap it to add details.

  Answers travel through ntfy (<topic>-reply), so no port forwarding is
  needed. If this script is not running (laptop asleep), ntfy keeps answers
  for 12 hours and they are stored when it starts again.

  Ignore a check-in and it times out. iPhone Focus modes silence it.
  Pausing from the phone: send "pause 3" (hours), "resume" or "now" to the
  reply topic, e.g. with an iPhone Shortcut (see README).

Settings come from .env: NTFY_TOPIC (required, keep it unguessable),
optionally NTFY_SERVER (default https://ntfy.sh) and CHECKIN_PAGE.
"""
import argparse
import json
import os
import queue
import random
import threading
import time
from datetime import datetime, timedelta, timezone

from urllib.parse import quote, urlencode

import requests
from dotenv import load_dotenv

from checkin import (MAX_GAP_MIN, MIN_GAP_MIN, PAUSE_FILE, ensure_schema, insert_checkin,
                     now_playing, ready_to_prompt, set_pause, track_context)
from common import ROOT, connect_db, setup_logging, single_instance, utc_now

ANSWER_WINDOW_MIN = 20  # unanswered after this long = timeout
LOCK_PORT = 47233

# GEMS higher-order factors (Zentner, Grandjean & Scherer, 2008):
# button label -> (factor stored in the "coarse" column, its feelings)
FACTORS = {
    "Sublime": ("sublimity", ["wonder", "transcendence", "tenderness", "nostalgia", "peacefulness"]),
    "Vital": ("vitality", ["power", "joyful activation"]),
    "Uneasy": ("unease", ["tension", "sadness"]),
}
ANSWER_FIELDS = ("emotion", "valence", "arousal", "words")

load_dotenv(ROOT / ".env")
SERVER = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
TOPIC = os.environ.get("NTFY_TOPIC", "")
REPLY_TOPIC = f"{TOPIC}-reply"
ACK_TOPIC = f"{TOPIC}-ack"
PAGE = os.environ.get("CHECKIN_PAGE", "https://npoggio.github.io/adaptive-music/checkin.html")
LAST_ID_FILE = ROOT / "data" / "ntfy_last_reply_id.txt"

log = setup_logging("phone_checkin")


# --- Talking to ntfy -----------------------------------------------------------

def publish(title, message, buttons=(), tags=("musical_note",), click=None,
            topic=None, priority=3):
    payload = {"topic": topic or TOPIC, "title": title, "message": message,
               "tags": list(tags), "actions": list(buttons), "priority": priority}
    if click:
        payload["click"] = click
    r = requests.post(SERVER, json=payload, timeout=15)
    r.raise_for_status()


def page_link(cid, song):
    """Link that opens the check-in page for this check-in.

    Everything is in the #fragment, which browsers never send to the web
    server, so GitHub never sees your topic or songs.
    """
    params = {"t": TOPIC, "c": cid, "s": song}
    if SERVER != "https://ntfy.sh":
        params["n"] = SERVER
    return f"{PAGE}#{urlencode(params, quote_via=quote)}"


def button(label, body):
    """A notification button that posts `body` to the reply topic when tapped."""
    return {"action": "http", "label": label, "url": f"{SERVER}/{REPLY_TOPIC}",
            "method": "POST", "body": body, "clear": True}


def listen(out_queue, stop):
    """Background thread: stream replies from ntfy into out_queue. Reconnects forever."""
    # Resume after the last answer we processed, so answers sent while this
    # script was off (ntfy keeps them 12 hours) are not lost.
    try:
        since = LAST_ID_FILE.read_text().strip() or "12h"
    except FileNotFoundError:
        since = str(int(time.time()))
    while not stop.is_set():
        try:
            url = f"{SERVER}/{REPLY_TOPIC}/json"
            with requests.get(url, params={"since": since}, stream=True, timeout=(10, 120)) as r:
                r.raise_for_status()
                # chunk_size=1: hand over each line as soon as it arrives
                for line in r.iter_lines(chunk_size=1):
                    if stop.is_set():
                        return
                    if not line:
                        continue
                    event = json.loads(line)
                    if event.get("event") == "message":
                        out_queue.put((event["id"], event.get("message", "")))
                        since = event["id"]  # resume from here after a reconnect
        except Exception as e:
            log.warning("Reply stream dropped (%s). Reconnecting in 15s.", e)
            stop.wait(15)


# --- Check-in steps ------------------------------------------------------------

def song_text(track):
    return f"{track['track_name']} by {track['artists']}" if track else "the music right now"


def start_checkin(conn, track, source):
    cid = insert_checkin(conn, prompted_at_utc=utc_now(), source=source, outcome="pending",
                         **track_context(track))
    song = song_text(track)
    publish("How does this music feel?", f"{song}\nTap to answer, or hold for quick buttons.",
            [button(label, f"cid={cid} coarse={factor}") for label, (factor, _) in FACTORS.items()],
            click=page_link(cid, song))
    log.info("Check-in %s sent (%s).", cid, source)
    return cid


def parse(body):
    """'cid=12 emotion=joyful_activation' -> {'cid': '12', 'emotion': 'joyful activation'}"""
    values = {}
    for part in body.split():
        if "=" in part:
            k, v = part.split("=", 1)
            values[k] = v.replace("_", " ")
    return values


def handle_reply(conn, body):
    """Process one tapped button (or a typed command). Returns 'now' to request a check-in."""
    text = body.strip().lower()
    if text.startswith("pause"):
        try:
            hours = float(text.split()[1])
        except (IndexError, ValueError):
            hours = 3
        until = set_pause(hours)
        publish("Check-ins paused", f"Until {until.astimezone():%a %H:%M}.", tags=("zzz",))
        return None
    if text == "resume":
        PAUSE_FILE.unlink(missing_ok=True)
        publish("Check-ins resumed", "You'll get the next one at a random time.", tags=("bell",))
        return None
    if text == "now":
        return "now"

    if text.startswith("{"):
        return handle_page_answer(conn, json.loads(body))

    v = parse(body)
    if "cid" not in v or "coarse" not in v:
        log.info("Ignoring unknown reply: %r", body)
        return None
    cid = int(v["cid"])
    row = conn.execute("SELECT * FROM checkins WHERE id=?", (cid,)).fetchone()
    if row is None:
        return None
    now = utc_now()
    # A quick-button answer counts as answered: the factor is the label.
    conn.execute("UPDATE checkins SET coarse=?, coarse_at_utc=?, outcome='answered',"
                 " answered_at_utc=COALESCE(answered_at_utc, ?) WHERE id=?",
                 (v["coarse"], now, now, cid))
    conn.commit()
    song = song_text(dict(row))
    publish(f"Saved: {v['coarse'].capitalize()} ✓", "Tap to add the exact feeling, mood and energy.",
            tags=("white_check_mark",), click=page_link(cid, song), priority=2)
    log.info("Check-in %s: %s", cid, body)
    return None


def handle_page_answer(conn, data):
    """Store an answer from the check-in page and confirm it on the ack topic."""
    cid = int(data["cid"])
    if conn.execute("SELECT 1 FROM checkins WHERE id=?", (cid,)).fetchone() is None:
        log.info("Answer for unknown check-in %s ignored.", cid)
        return None
    now = utc_now()
    outcome = "dismissed" if data.get("outcome") == "dismissed" else "answered"
    values = {k: data.get(k) for k in ANSWER_FIELDS if data.get(k) not in (None, "")}
    sets = ", ".join(f"{k}=:{k}" for k in values)
    conn.execute(
        f"UPDATE checkins SET {sets + ', ' if sets else ''}outcome=:outcome,"
        " answered_at_utc=COALESCE(answered_at_utc, :now),"
        " emotion_at_utc=CASE WHEN :has_emotion THEN :now ELSE emotion_at_utc END,"
        " valence_at_utc=CASE WHEN :has_valence THEN :now ELSE valence_at_utc END"
        " WHERE id=:cid",
        {**values, "outcome": outcome, "now": now, "cid": cid,
         "has_emotion": "emotion" in values, "has_valence": "valence" in values},
    )
    conn.commit()
    publish("ack", f"saved {cid}", topic=ACK_TOPIC, tags=())
    log.info("Check-in %s from page: %s %s", cid, outcome, values)
    return None


def expire_pending(conn):
    """Close check-ins nobody finished. A first tap alone still counts as an answer."""
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=ANSWER_WINDOW_MIN)).isoformat()
    conn.execute("UPDATE checkins SET outcome='answered' WHERE outcome='pending'"
                 " AND coarse IS NOT NULL AND prompted_at_utc < ?", (cutoff,))
    conn.execute("UPDATE checkins SET outcome='timeout' WHERE outcome='pending'"
                 " AND prompted_at_utc < ?", (cutoff,))
    conn.commit()


def has_pending(conn):
    return conn.execute("SELECT 1 FROM checkins WHERE outcome='pending' LIMIT 1").fetchone()


# --- Main loop ---------------------------------------------------------------

def run():
    lock = single_instance(LOCK_PORT)
    if lock is None:
        log.info("Already running. Exiting.")
        return
    conn = connect_db()
    ensure_schema(conn)
    replies, stop = queue.Queue(), threading.Event()
    threading.Thread(target=listen, args=(replies, stop), daemon=True).start()

    next_at = datetime.now(timezone.utc) + timedelta(minutes=10)
    log.info("Phone check-ins running. First one possible after %s.", next_at.astimezone())
    while True:
        try:
            msg_id, body = replies.get(timeout=30)
        except queue.Empty:
            msg_id, body = None, None
        try:
            if body is not None:
                if handle_reply(conn, body) == "now":
                    start_checkin(conn, now_playing(conn), "phone-manual")
                LAST_ID_FILE.write_text(msg_id)
            expire_pending(conn)
            if datetime.now(timezone.utc) >= next_at and not has_pending(conn):
                track, _reason = ready_to_prompt(conn, need_pc=False)
                if track is not None:
                    start_checkin(conn, track, "phone-random")
                    gap = timedelta(minutes=random.uniform(MIN_GAP_MIN, MAX_GAP_MIN))
                    next_at = datetime.now(timezone.utc) + gap
                    log.info("Next one possible after %s.", next_at.astimezone())
        except requests.RequestException as e:
            log.warning("Could not reach ntfy (%s). Will try again.", e)
        except Exception:
            log.exception("Unexpected error; carrying on.")


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--now", action="store_true", help="send one check-in right now")
    parser.add_argument("--test", action="store_true", help="send a plain test notification")
    args = parser.parse_args()
    if not TOPIC:
        raise SystemExit("NTFY_TOPIC is missing from .env (run pi/setup.sh to create one).")
    if args.test:
        publish("Adaptive Music", "Test notification. If you see this, ntfy works.")
        print("Sent. Check your phone.")
    elif args.now:
        conn = connect_db()
        ensure_schema(conn)
        start_checkin(conn, now_playing(conn), "phone-manual")
        print("Sent. Answer it on your phone; the running service records the taps.")
    else:
        run()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("Stopped.")
