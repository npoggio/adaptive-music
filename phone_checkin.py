"""Check-ins as phone notifications (iPhone + Apple Watch) via ntfy.

  python phone_checkin.py          run: random check-ins + record the answers
  python phone_checkin.py --now    send one check-in right now
  python phone_checkin.py --test   send a plain test notification
  python phone_checkin.py --review send today's evening review now

How a check-in works
  Tap the notification: a one-screen page opens (docs/checkin.html, served by this
    script on your home network, port 8770) with all nine GEMS feelings,
    mood, energy and a word or two. Save confirms once it is stored.
    Works when the phone is on the same Wi-Fi as this computer (or anywhere
    with Tailscale: set CHECKIN_HOST in .env to the computer's Tailscale name).
  (The quick buttons per GEMS factor were removed at Nico's request; the
  code that handles them is kept for old notifications.)

  The page sends answers straight to this script. The ntfy reply topic
  (<topic>-reply) is only used for commands like "pause 3"; ntfy keeps those
  for 12 hours if this script is not running.

  Evening review: at 21:30 a notification lists up to 3 songs from today
  (replayed or finished ones, not already checked in); tap it to rate them
  one after another.

  Each answer can also mark "this song has a memory", with an optional note.

  Tags: "song unstoppable" or "want wallow" sent to the reply topic at any
  moment (Siri or a Shortcut) label the current song or your wanted mood.
  See wanted.py.

  Ignore a check-in and it times out. iPhone Focus modes silence it.
  Pausing from the phone: send "pause 3" (hours), "resume" or "now" to the
  reply topic, e.g. with an iPhone Shortcut (see README).

Settings come from .env: NTFY_TOPIC (required, keep it unguessable),
optionally NTFY_SERVER (default https://ntfy.sh), CHECKIN_HOST and CHECKIN_PORT.
"""
import argparse
import json
import os
import queue
import socket
import random
import threading
import time
from datetime import datetime, timedelta, timezone

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlencode

import requests
from dotenv import load_dotenv

from checkin import (MAX_GAP_MIN, MIN_GAP_MIN, PAUSE_FILE, ensure_schema, insert_checkin,
                     now_playing, paused_until, ready_to_prompt, set_pause, track_context)
from common import ROOT, connect_db, setup_logging, single_instance, utc_now
from wanted import fill_missing_songs, parse_tag, store_tag

ANSWER_WINDOW_MIN = 20  # unanswered after this long = timeout
LOCK_PORT = 47233

# GEMS higher-order factors (Zentner, Grandjean & Scherer, 2008):
# button label -> (factor stored in the "coarse" column, its feelings)
FACTORS = {
    "Sublime": ("sublimity", ["wonder", "transcendence", "tenderness", "nostalgia", "peacefulness"]),
    "Vital": ("vitality", ["power", "joyful activation"]),
    "Uneasy": ("unease", ["tension", "sadness"]),
}
ANSWER_FIELDS = ("emotion", "valence", "arousal", "words", "has_memory", "memory_note",
                 "wanted")

# Evening review: a few songs from today, rated one after another.
REVIEW_AT = (21, 30)      # local time
REVIEW_SONGS = 3
REVIEW_WINDOW_H = 3       # review songs can be answered for this long
REVIEW_FILE = ROOT / "data" / "review_last_date.txt"

load_dotenv(ROOT / ".env")
SERVER = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
TOPIC = os.environ.get("NTFY_TOPIC", "")
REPLY_TOPIC = f"{TOPIC}-reply"
ACK_TOPIC = f"{TOPIC}-ack"
# The check-in page is served by this script on your home network.
# (ntfy.sh refuses messages sent from web pages, so the page can't answer
# through ntfy; it talks to this script directly instead.)
PAGE_PORT = int(os.environ.get("CHECKIN_PORT", "8770"))
PAGE_HOST = os.environ.get("CHECKIN_HOST", "")  # e.g. a Tailscale name; default: this PC's LAN IP
PAGE_FILE = ROOT / "docs" / "checkin.html"
LAST_ID_FILE = ROOT / "data" / "ntfy_last_reply_id.txt"

log = setup_logging("phone_checkin")


# --- Talking to ntfy -----------------------------------------------------------

def publish(title, message, buttons=(), tags=("musical_note",), click=None,
            topic=None, priority=3):
    # ntfy priorities on iPhone: 1-2 arrive silently (no banner), 3 is a normal
    # notification, 4 is "Time Sensitive" (shows even with a notification summary).
    payload = {"topic": topic or TOPIC, "title": title, "message": message,
               "tags": list(tags), "actions": list(buttons), "priority": priority}
    if click:
        payload["click"] = click
    r = requests.post(SERVER, json=payload, timeout=15)
    r.raise_for_status()


def lan_ip():
    """This computer's address on the local network (e.g. 192.168.1.23)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        try:
            sock.connect(("192.0.2.1", 80))  # no packet is sent; just picks the route
            return sock.getsockname()[0]
        except OSError:
            return "127.0.0.1"


def page_link(cid, song, next_ids=()):
    """Link that opens the check-in page for this check-in.

    The key (your topic name) lives in the #fragment: it is never sent over
    the network when the page loads, only with your answer, so other devices
    on the Wi-Fi can't fake answers.
    """
    host = PAGE_HOST or lan_ip()
    params = {"c": cid, "s": song, "k": TOPIC, "api": "/answer"}
    if next_ids:
        params["next"] = ",".join(str(i) for i in next_ids)
    return f"http://{host}:{PAGE_PORT}/checkin.html#{urlencode(params, quote_via=quote)}"


class PageHandler(BaseHTTPRequestHandler):
    """Serves the check-in page and receives its answers."""

    def log_message(self, fmt, *args):
        pass  # keep the log for answers, not every page load

    def _send(self, code, body, ctype="application/json"):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path, _, query = self.path.partition("?")
        if path in ("/", "/checkin.html"):
            self._send(200, PAGE_FILE.read_bytes(), "text/html; charset=utf-8")
        elif path == "/info":
            # Song text for a check-in, used when stepping through the evening review.
            q = parse_qs(query)
            if q.get("k", [""])[0] != TOPIC:
                return self._send(403, '{"error": "wrong key"}')
            conn = connect_db()
            try:
                row = conn.execute("SELECT * FROM checkins WHERE id=?",
                                   (int(q.get("c", ["0"])[0]),)).fetchone()
            finally:
                conn.close()
            if row is None:
                return self._send(404, '{"error": "unknown check-in"}')
            info = {"song": song_text(dict(row)), "source": row["source"],
                    "played_at_utc": row["played_at_utc"]}
            self._send(200, json.dumps(info))
        else:
            self._send(404, '{"error": "not found"}')

    def do_POST(self):
        if self.path != "/answer":
            return self._send(404, '{"error": "not found"}')
        try:
            data = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
        except ValueError:
            return self._send(400, '{"error": "bad json"}')
        if data.get("key") != TOPIC:
            return self._send(403, '{"error": "wrong key"}')
        conn = connect_db()
        try:
            ok = handle_page_answer(conn, data, ack=False)
        finally:
            conn.close()
        self._send(200 if ok else 404, json.dumps({"saved": ok}))


def serve_page():
    server = ThreadingHTTPServer(("0.0.0.0", PAGE_PORT), PageHandler)
    log.info("Check-in page at http://%s:%s/checkin.html", PAGE_HOST or lan_ip(), PAGE_PORT)
    server.serve_forever()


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
                        out_queue.put((event["id"], event.get("message", ""), event["time"]))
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
    publish("How does this music feel?", f"{song}\nTap to answer.",
            click=page_link(cid, song), priority=4)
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


def handle_reply(conn, body, sent_at=None):
    """Process one tapped button (or a typed command). Returns 'now' to request a check-in.

    sent_at: when ntfy received it (Unix seconds), which can be hours ago.
    """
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

    tag = parse_tag(text)
    if tag:
        now = datetime.now(timezone.utc)
        # Never later than this PC's clock, which the song snapshots use too.
        at = min(datetime.fromtimestamp(sent_at, timezone.utc), now) if sent_at else now
        song = store_tag(conn, *tag, at)
        log.info("Tag: %s = %s (%s)", *tag, song_text(song) if song else "song not known yet")
        return None

    if text.startswith("{"):
        handle_page_answer(conn, json.loads(body))
        return None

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


def handle_page_answer(conn, data, ack=True):
    """Store an answer from the check-in page. Returns True if stored."""
    cid = int(data["cid"])
    if conn.execute("SELECT 1 FROM checkins WHERE id=?", (cid,)).fetchone() is None:
        log.info("Answer for unknown check-in %s ignored.", cid)
        return False
    now = utc_now()
    outcome = "dismissed" if data.get("outcome") == "dismissed" else "answered"
    values = {k: data.get(k) for k in ANSWER_FIELDS if data.get(k) not in (None, "")}
    if values.get("memory_note"):
        values["has_memory"] = 1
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
    if ack:
        publish("ack", f"saved {cid}", topic=ACK_TOPIC, tags=())
    log.info("Check-in %s from page: %s %s", cid, outcome, values)
    return True


def pick_review_songs(conn, n=REVIEW_SONGS):
    """Choose today's songs worth a second look.

    Order of preference: songs you replayed, then songs you played to the
    end more than once, then other songs you finished. Songs that already
    got a check-in today are left out.
    """
    import events
    events.rebuild(conn)
    midnight = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    since = midnight.astimezone(timezone.utc).isoformat()
    rows = conn.execute(
        """
        SELECT track_id, MAX(track_name) AS track_name, MAX(artists) AS artists,
               SUM(type = 'replay') AS replays, SUM(type = 'song_end') AS finished,
               MAX(CASE WHEN type = 'song_start' THEN at_utc END) AS last_played
        FROM events
        WHERE at_utc >= ? AND track_id IS NOT NULL
          AND track_id NOT IN (SELECT track_id FROM checkins
                               WHERE prompted_at_utc >= ? AND track_id IS NOT NULL
                                 AND source != 'tag')
        GROUP BY track_id
        HAVING finished > 0 OR replays > 0
        ORDER BY replays DESC, finished DESC, RANDOM()
        LIMIT ?
        """, (since, since, n)).fetchall()
    return [dict(r) for r in rows]


def maybe_start_review(conn):
    """Once a day after REVIEW_AT: send the evening review, if there's anything to review."""
    now = datetime.now()
    today = now.date().isoformat()
    if (now.hour, now.minute) < REVIEW_AT or paused_until():
        return
    try:
        if REVIEW_FILE.read_text().strip() == today:
            return
    except FileNotFoundError:
        pass
    REVIEW_FILE.write_text(today)
    songs = pick_review_songs(conn)
    if not songs:
        log.info("Evening review: no songs to review today.")
        return
    ids = [insert_checkin(conn, prompted_at_utc=utc_now(), source="review", outcome="pending",
                          track_id=s["track_id"], track_name=s["track_name"],
                          artists=s["artists"], played_at_utc=s["last_played"],
                          utc_offset_min=track_context(None)["utc_offset_min"])
           for s in songs]
    first = songs[0]
    names = ", ".join(s["track_name"] for s in songs)
    publish(f"Evening review: {len(songs)} song{'s' if len(songs) > 1 else ''}",
            f"{names}\nTap to rate them (home Wi-Fi). Takes under a minute.",
            tags=("crescent_moon",), click=page_link(ids[0], song_text(first), ids[1:]),
            priority=4)
    log.info("Evening review sent: %s", ids)


def expire_pending(conn):
    """Close check-ins nobody finished. A first tap alone still counts as an answer."""
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(minutes=ANSWER_WINDOW_MIN)).isoformat()
    review_cutoff = (now - timedelta(hours=REVIEW_WINDOW_H)).isoformat()
    conn.execute("UPDATE checkins SET outcome='answered' WHERE outcome='pending'"
                 " AND coarse IS NOT NULL AND prompted_at_utc < ?", (cutoff,))
    conn.execute("UPDATE checkins SET outcome='timeout' WHERE outcome='pending' AND"
                 " ((source != 'review' AND prompted_at_utc < ?) OR prompted_at_utc < ?)",
                 (cutoff, review_cutoff))
    conn.commit()


def has_pending(conn):
    return conn.execute("SELECT 1 FROM checkins WHERE outcome='pending'"
                        " AND source != 'review' LIMIT 1").fetchone()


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
    threading.Thread(target=serve_page, daemon=True).start()

    next_at = datetime.now(timezone.utc) + timedelta(minutes=10)
    next_lookup = datetime.now(timezone.utc)
    log.info("Phone check-ins running. First one possible after %s.", next_at.astimezone())
    while True:
        try:
            msg_id, body, sent_at = replies.get(timeout=30)
        except queue.Empty:
            msg_id, body, sent_at = None, None, None
        try:
            if body is not None:
                if handle_reply(conn, body, sent_at) == "now":
                    start_checkin(conn, now_playing(conn), "phone-manual")
                LAST_ID_FILE.write_text(msg_id)
            expire_pending(conn)
            maybe_start_review(conn)
            if datetime.now(timezone.utc) >= next_at and not has_pending(conn):
                track, _reason = ready_to_prompt(conn, need_pc=False)
                if track is not None:
                    start_checkin(conn, track, "phone-random")
                    gap = timedelta(minutes=random.uniform(MIN_GAP_MIN, MAX_GAP_MIN))
                    next_at = datetime.now(timezone.utc) + gap
                    log.info("Next one possible after %s.", next_at.astimezone())
            # Last, so a Spotify hiccup can't hold up the check-ins above.
            if datetime.now(timezone.utc) >= next_lookup:
                next_lookup = datetime.now(timezone.utc) + timedelta(minutes=5)
                fill_missing_songs(conn, log)
        except requests.RequestException as e:
            log.warning("Could not reach ntfy (%s). Will try again.", e)
        except Exception:
            log.exception("Unexpected error; carrying on.")


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--now", action="store_true", help="send one check-in right now")
    parser.add_argument("--test", action="store_true", help="send a plain test notification")
    parser.add_argument("--review", action="store_true", help="send today's evening review now")
    args = parser.parse_args()
    if not TOPIC:
        raise SystemExit("NTFY_TOPIC is missing from .env (run pi/setup.sh to create one).")
    if args.test:
        publish("Adaptive Music", "Test notification. If you see this, ntfy works.")
        print("Sent. Check your phone.")
    elif args.review:
        conn = connect_db()
        ensure_schema(conn)
        REVIEW_FILE.unlink(missing_ok=True)
        global REVIEW_AT
        REVIEW_AT = (0, 0)
        maybe_start_review(conn)
        print("Sent (if you played anything today). Answer it on your phone.")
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
