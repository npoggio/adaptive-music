"""Quick emotion check-ins (experience sampling) while music plays.

  python checkin.py            run the scheduler: 3-5 random prompts a day
  python checkin.py --now      show one check-in right now
  python checkin.py --pause 3  no prompts for the next 3 hours
  python checkin.py --resume   cancel a pause

The scheduler only prompts when all of these are true:
  - a song is playing (according to the logger) and has played for 30s+,
  - you used the PC in the last 2 minutes (so you're there to see it),
  - it's within ACTIVE_HOURS (your computer's local time), not paused, and
    under MAX_PER_DAY today,
  - at least MIN_GAP minutes since the last prompt. The exact wait is random,
    so prompts don't land at predictable times.

Answering: pick any of feeling (nine GEMS labels), mood, energy and a word or
two, in any order, then press Save or Enter. Tap a choice again to clear it.
If the popup times out, whatever you picked is still saved. No predictions or
charts are shown, on purpose.
"""
import argparse
import random
import sys
import time
from datetime import datetime, timedelta, timezone

from common import DATA, connect_db, parse_utc, setup_logging, single_instance, utc_now

# --- Settings you may want to tweak ---------------------------------------
ACTIVE_HOURS = (9, 23)        # local time, prompts only between 09:00 and 23:00
MAX_PER_DAY = 8
MIN_GAP_MIN, MAX_GAP_MIN = 40, 110   # random wait between prompts (about 6-8 a day)
MIN_SONG_PROGRESS_MS = 30_000        # let the song play a bit first
IDLE_LIMIT_S = 120                   # you must have used the PC this recently
TIMEOUT_S = 90                       # popup closes itself after this
LOCK_PORT = 47232
# ----------------------------------------------------------------------------

GEMS = [
    "wonder", "transcendence", "tenderness",
    "nostalgia", "peacefulness", "power",
    "joyful activation", "tension", "sadness",
]
PAUSE_FILE = DATA / "checkin_pause_until.txt"

SCHEMA = """
CREATE TABLE IF NOT EXISTS checkins (
    id               INTEGER PRIMARY KEY,
    prompted_at_utc  TEXT NOT NULL,
    answered_at_utc  TEXT,
    source           TEXT NOT NULL,   -- 'random', 'manual', 'phone-...', 'review' or 'tag'
    outcome          TEXT NOT NULL,   -- answered / dismissed / timeout / paused / pending / tagged
    emotion          TEXT,            -- one of the GEMS labels
    words            TEXT,            -- free text instead of (or with) a label
    valence          INTEGER,         -- -2 (very negative) .. +2 (very positive)
    arousal          INTEGER,         -- -2 (very calm) .. +2 (very energetic)
    coarse           TEXT,            -- phone check-ins: first-tap group
    track_id         TEXT,
    track_name       TEXT,
    artists          TEXT,
    progress_ms      INTEGER
);
"""


# Extra context stored with every check-in, copied from the logger's latest
# snapshot, plus per-step tap times for phone check-ins.
CONTEXT_COLUMNS = {
    "coarse": "TEXT",
    "artist_ids": "TEXT", "album_id": "TEXT", "album_name": "TEXT",
    "duration_ms": "INTEGER", "is_playing": "INTEGER",
    "device_name": "TEXT", "device_type": "TEXT", "volume_percent": "INTEGER",
    "shuffle": "INTEGER", "repeat_state": "TEXT", "context_uri": "TEXT",
    "snapshot_at_utc": "TEXT",      # when the song info was read
    "utc_offset_min": "INTEGER",    # your time zone at that moment, for local-time analysis
    "coarse_at_utc": "TEXT", "emotion_at_utc": "TEXT", "valence_at_utc": "TEXT",
    "has_memory": "INTEGER",        # 1 = "this song has a memory for me"
    "memory_note": "TEXT",          # optional, e.g. "summer 2019"
    "played_at_utc": "TEXT",        # evening review: when the song was played
    "wanted": "TEXT",               # how you want to feel (see wanted.py)
    "song_gives": "TEXT",           # on-demand tag: the mood this song gives you
}
# Snapshot columns copied into the check-in row.
TRACK_FIELDS = ["track_id", "track_name", "artists", "progress_ms", "artist_ids", "album_id",
                "album_name", "duration_ms", "is_playing", "device_name", "device_type",
                "volume_percent", "shuffle", "repeat_state", "context_uri"]


def ensure_schema(conn):
    """Create the checkins table, and add columns that newer versions use."""
    conn.executescript(SCHEMA)
    columns = {r[1] for r in conn.execute("PRAGMA table_info(checkins)")}
    for name, kind in CONTEXT_COLUMNS.items():
        if name not in columns:
            conn.execute(f"ALTER TABLE checkins ADD COLUMN {name} {kind}")
    conn.commit()


def track_context(track):
    """Song and playback context for a check-in row, from a logger snapshot."""
    track = track or {}
    ctx = {f: track.get(f) for f in TRACK_FIELDS}
    ctx["snapshot_at_utc"] = track.get("polled_at_utc")
    offset = datetime.now().astimezone().utcoffset()
    ctx["utc_offset_min"] = int(offset.total_seconds() // 60)
    return ctx


def insert_checkin(conn, **values):
    cols = ", ".join(values)
    marks = ", ".join(f":{c}" for c in values)
    cur = conn.execute(f"INSERT INTO checkins ({cols}) VALUES ({marks})", values)
    conn.commit()
    return cur.lastrowid


# --- Context: what's playing, is the user here, is it paused --------------

def now_playing(conn, max_age_s=30):
    """Latest logger snapshot if it is recent and a track is playing."""
    try:
        row = conn.execute("SELECT * FROM snapshots ORDER BY id DESC LIMIT 1").fetchone()
    except Exception:
        return None  # logger hasn't created its table yet
    if row is None or not row["is_playing"] or not row["track_id"]:
        return None
    age = (datetime.now(timezone.utc) - parse_utc(row["polled_at_utc"])).total_seconds()
    return dict(row) if age <= max_age_s else None


def seconds_since_input():
    """Seconds since the last keyboard/mouse input (Windows). 0 elsewhere."""
    if sys.platform != "win32":
        return 0
    import ctypes

    class LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

    info = LASTINPUTINFO(ctypes.sizeof(LASTINPUTINFO), 0)
    ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info))
    millis = (ctypes.windll.kernel32.GetTickCount() - info.dwTime) & 0xFFFFFFFF
    return millis / 1000


def paused_until():
    try:
        until = parse_utc(PAUSE_FILE.read_text().strip())
    except (FileNotFoundError, ValueError):
        return None
    return until if until > datetime.now(timezone.utc) else None


def set_pause(hours):
    DATA.mkdir(exist_ok=True)
    until = datetime.now(timezone.utc) + timedelta(hours=hours)
    PAUSE_FILE.write_text(until.isoformat())
    return until


def prompts_today(conn):
    midnight = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    since = midnight.astimezone(timezone.utc).isoformat()
    return conn.execute(
        "SELECT COUNT(*) FROM checkins WHERE source LIKE '%random' AND prompted_at_utc >= ?",
        (since,),
    ).fetchone()[0]


# --- The popup ---------------------------------------------------------------

def ask(track):
    """Show the popup and return a dict with the answer (outcome etc.)."""
    import tkinter as tk

    result = {"outcome": "timeout", "emotion": None, "valence": None, "arousal": None,
              "has_memory": None}
    root = tk.Tk()
    root.title("Check-in")
    root.attributes("-topmost", True)
    root.resizable(False, False)
    root.configure(padx=12, pady=10)

    def has_answer():
        return any(result[k] is not None for k in ("emotion", "valence", "arousal", "has_memory")) \
            or bool(entry.get().strip()) or bool(memory_entry.get().strip())

    def finish(outcome):
        if outcome == "answered" and not has_answer():
            return  # nothing picked yet; keep the window open
        words = entry.get().strip() or None
        note = memory_entry.get().strip() or None
        result.update(outcome=outcome, answered_at_utc=utc_now(), words=words,
                      memory_note=note, has_memory=1 if (result["has_memory"] or note) else None)
        root.destroy()

    def toggle_group(buttons, key):
        """Make a set of buttons behave as one choice: tap to select, tap again to clear."""
        default_bg = next(iter(buttons.values())).cget("bg")

        def pick(value):
            result[key] = None if result[key] == value else value
            for val, b in buttons.items():
                chosen = result[key] == val
                b.configure(relief="sunken" if chosen else "raised",
                            bg="#bcd8f0" if chosen else default_bg)
            save.configure(state="normal" if has_answer() else "disabled")
        for val, b in buttons.items():
            b.configure(command=lambda v=val: pick(v))

    song = f"{track['track_name']} by {track['artists']}" if track else "the music"
    tk.Label(root, text="What does this music make you feel?",
             font=("Segoe UI", 12, "bold")).pack(anchor="w")
    tk.Label(root, text=song, fg="#555", wraplength=330, justify="left").pack(anchor="w", pady=(0, 8))

    grid = tk.Frame(root)
    grid.pack(pady=(0, 6))
    emotion_buttons = {}
    for i, label in enumerate(GEMS):
        b = tk.Button(grid, text=label, width=15, height=2)
        b.grid(row=i // 3, column=i % 3, padx=2, pady=2)
        emotion_buttons[label] = b

    def scale_row(label, ends):
        frame = tk.Frame(root)
        frame.pack(anchor="w", pady=1)
        tk.Label(frame, text=label, width=7, anchor="w").pack(side="left")
        tk.Label(frame, text=ends[0], fg="#777", width=5, anchor="e").pack(side="left")
        buttons = {}
        for v in (-2, -1, 0, 1, 2):
            buttons[v] = tk.Button(frame, text=f"{v:+d}" if v else "0", width=3)
            buttons[v].pack(side="left", padx=1)
        tk.Label(frame, text=ends[1], fg="#777", width=5, anchor="w").pack(side="left")
        return buttons

    mood_buttons = scale_row("Mood", ("neg", "pos"))
    energy_buttons = scale_row("Energy", ("calm", "wired"))

    entry_row = tk.Frame(root)
    entry_row.pack(fill="x", pady=(6, 0))
    tk.Label(entry_row, text="Words:").pack(side="left")
    entry = tk.Entry(entry_row)
    entry.pack(side="left", fill="x", expand=True, padx=4)

    memory_row = tk.Frame(root)
    memory_row.pack(fill="x", pady=(6, 0))
    memory_button = tk.Button(memory_row, text="This song has a memory")
    memory_button.pack(side="left")
    tk.Label(memory_row, text="note:").pack(side="left", padx=(6, 0))
    memory_entry = tk.Entry(memory_row)
    memory_entry.pack(side="left", fill="x", expand=True, padx=4)

    bottom = tk.Frame(root)
    bottom.pack(fill="x", pady=(8, 0))
    tk.Button(bottom, text="Not now", command=lambda: finish("dismissed")).pack(side="left")
    tk.Button(bottom, text="Pause 3h",
              command=lambda: (set_pause(3), finish("paused"))).pack(side="left", padx=6)
    save = tk.Button(bottom, text="Save", width=10, font=("Segoe UI", 10, "bold"),
                     state="disabled", command=lambda: finish("answered"))
    save.pack(side="right")

    toggle_group(emotion_buttons, "emotion")
    toggle_group(mood_buttons, "valence")
    toggle_group(energy_buttons, "arousal")
    toggle_group({1: memory_button}, "has_memory")
    for e in (entry, memory_entry):
        e.bind("<KeyRelease>", lambda _: save.configure(state="normal" if has_answer() else "disabled"))
    root.bind("<Return>", lambda e: finish("answered"))
    root.protocol("WM_DELETE_WINDOW", lambda: finish("dismissed"))

    # Bottom-right corner, above the taskbar.
    root.update_idletasks()
    x = root.winfo_screenwidth() - root.winfo_reqwidth() - 20
    y = root.winfo_screenheight() - root.winfo_reqheight() - 80
    root.geometry(f"+{x}+{y}")
    # On timeout, keep whatever was already picked instead of throwing it away.
    root.after(TIMEOUT_S * 1000,
               lambda: finish("answered" if has_answer() else "timeout"))
    root.bell()
    root.mainloop()
    return result


def run_checkin(conn, track, source):
    prompted_at = utc_now()
    context = track_context(track)  # read before the popup, while the song is current
    answer = ask(track)
    answered = answer["outcome"] == "answered"
    insert_checkin(
        conn, prompted_at_utc=prompted_at,
        answered_at_utc=answer.get("answered_at_utc") if answered else None,
        source=source, outcome=answer["outcome"], emotion=answer.get("emotion"),
        words=answer.get("words"), valence=answer.get("valence"),
        arousal=answer.get("arousal"), has_memory=answer.get("has_memory"),
        memory_note=answer.get("memory_note"), **context,
    )
    return answer


# --- Scheduler ------------------------------------------------------------

def ready_to_prompt(conn, need_pc=True):
    """Return (track, None) if we may prompt now, else (None, reason).

    need_pc=False skips the "are you at the PC" check (used on the Pi,
    where the prompt goes to your phone instead).
    """
    hour = datetime.now().hour
    if not ACTIVE_HOURS[0] <= hour < ACTIVE_HOURS[1]:
        return None, "outside active hours"
    if paused_until():
        return None, "paused"
    try:  # context.py: no check-ins while driving, biking or running
        from context import moving_now
        moving = moving_now(conn)
    except Exception:
        moving = None  # no context data yet: never block check-ins because of it
    if moving:
        return None, f"you're {moving}"
    if prompts_today(conn) >= MAX_PER_DAY:
        return None, "daily limit reached"
    track = now_playing(conn)
    if track is None:
        return None, "nothing playing"
    if (track["progress_ms"] or 0) < MIN_SONG_PROGRESS_MS:
        return None, "song just started"
    if need_pc and seconds_since_input() > IDLE_LIMIT_S:
        return None, "you're away from the PC"
    return track, None


def random_gap():
    return timedelta(minutes=random.uniform(MIN_GAP_MIN, MAX_GAP_MIN))


def scheduler():
    log = setup_logging("checkin")
    lock = single_instance(LOCK_PORT)
    if lock is None:
        log.info("Another check-in scheduler is already running. Exiting.")
        return
    conn = connect_db()
    ensure_schema(conn)
    # First prompt can come fairly soon after start-up, but not immediately.
    next_at = datetime.now(timezone.utc) + timedelta(minutes=random.uniform(10, 60))
    log.info("Scheduler started. First prompt possible after %s.", next_at.astimezone())
    while True:
        time.sleep(30)
        if datetime.now(timezone.utc) < next_at:
            continue
        track, reason = ready_to_prompt(conn)
        if track is None:
            continue
        answer = run_checkin(conn, track, "random")
        log.info("Check-in: %s %s", answer["outcome"], answer.get("emotion") or answer.get("words") or "")
        next_at = datetime.now(timezone.utc) + random_gap()
        log.info("Next prompt possible after %s.", next_at.astimezone())


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--now", action="store_true", help="show one check-in right now")
    parser.add_argument("--pause", type=float, metavar="HOURS", help="pause prompts")
    parser.add_argument("--resume", action="store_true", help="cancel a pause")
    args = parser.parse_args()

    if args.pause:
        print("Paused until", set_pause(args.pause).astimezone().strftime("%a %H:%M"))
    elif args.resume:
        PAUSE_FILE.unlink(missing_ok=True)
        print("Prompts resumed.")
    elif args.now:
        conn = connect_db()
        ensure_schema(conn)
        track = now_playing(conn)
        if track is None:
            # Logger not running? Ask Spotify directly.
            from common import get_spotify
            from logger import to_row
            pb = get_spotify().current_playback()
            if pb and pb.get("item"):
                track = to_row(utc_now(), pb)
        answer = run_checkin(conn, track, "manual")
        print("Saved:", answer["outcome"], answer.get("emotion") or answer.get("words") or "")
    else:
        scheduler()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("Stopped.")
