"""Does a song change your heart rate during a workout?

During an Apple Watch workout the watch measures heart rate every few
seconds. This script looks at every song that starts during a workout and
compares heart rate in the half minute before the song with the minute
after it.

Exercise is the big confounder: heart rate climbs during a warm-up, jumps
on a hill and falls in a recovery block, whatever is playing. So the raw
before/after change is not the song's effect. Instead each song is compared
with the workout itself:

  1. song change   = mean HR from +10 s to +60 s after the start
                     minus mean HR over the 30 s before the start
  2. normal change = the same before/after difference measured at moments of
                     the same workout when NO song started (every 10 s, within
                     4 minutes of the song, or up to 10 if there are too few). The median of these is how much
                     HR was drifting anyway at that point of the workout.
  3. effect        = song change - normal change            (bpm)
     z             = effect / typical spread of the normal changes

An effect of +4 bpm with z 2.0 means "heart rate rose 4 bpm more than it
usually drifts in a minute at that point of the workout, which is unusual".
One song start proves nothing; a song that does it across several workouts
is interesting. Starts in the first 5 minutes (warm-up) and the last 2
minutes of a workout are shown but left out of the per-song averages.

Everything is labelled as workout time, so these numbers are never mixed up
with listening at rest (Phase 2 can use the saved tables for that).

Run from the repo folder (no pip packages needed):

  python workout_songs.py            print workouts, song effects and data quality
  python workout_songs.py --save     also write the results to data/listening.db
                                     (tables workout_windows and workout_song_hr,
                                     rebuilt from scratch each run, like events.py)

The taste board (python taste/taste.py) shows the same results in its
"Songs during workouts" panel.

Where the data comes from (all read only unless --save):

  Workouts   1. Health Auto Export "Workouts" REST automation: uploads saved in
                data/health_inbox/ by heart_import.py
             2. fitness/data/fitness.db (the fitness board's import), if present
             3. context.py events "start workout" / "start run" / "start bike"
                from the Apple Watch workout Shortcut
  Heart rate the heart_rate view in data/listening.db (heart_import.py), plus
             the per-workout heart rate inside the workout uploads
  Songs      the logger (song starts to the second) and Spotify's extended
             streaming history where the logger wasn't running (start =
             end - ms played, less exact)
"""
import argparse
import json
import sqlite3
import statistics
import sys
from bisect import bisect_left, bisect_right
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
MUSIC_DB = DATA / "listening.db"
HEALTH_INBOX = DATA / "health_inbox"
FITNESS_DB = ROOT / "fitness" / "data" / "fitness.db"

# --- Windows (seconds, relative to the song start) ----------------------------
PRE = (-30, 0)          # "before": the last 30 s of the previous song
POST = (10, 60)         # "after": skip the first 10 s (HR needs a moment to react)
MIN_SAMPLES = 3         # samples needed in each window; fewer = HR too sparse here
MAX_GAP_S = 20          # never interpolate heart rate across a longer gap
CONTROL_STEP_S = 10     # a "no song" comparison point every 10 s
CONTROL_NEAR_S = (240, 600)  # use comparison points within 4 min of the song, else 10 min
MIN_CONTROLS = 6        # fewer than this nearby -> look further out, finally the whole workout
WARMUP_S = 300          # first 5 min of a workout = warm-up
COOLDOWN_S = 120        # last 2 min = cool-down
CURVE = (-60, 240, 5)   # heart rate curve around each start: from, to, step (s)
SAME_PLAY_S = 180       # logger and history starts this close = the same play
WORKOUT_ACTIVITIES = {"workout": "Workout", "running": "Running", "biking": "Cycling"}
MAX_ACTIVITY_H = 4      # a Shortcut "start" without "stop" lasts at most this long


# ------------------------------------------------------------------ helpers

def to_dt(text):
    """ISO or Apple date text ('2026-12-20 18:01:02 -0500') -> aware UTC datetime."""
    if text in (None, ""):
        return None
    if isinstance(text, (int, float)):
        return datetime.fromtimestamp(float(text), timezone.utc)
    text = str(text).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S %z", "%Y-%m-%d %H:%M:%S.%f %z"):
        try:
            return datetime.strptime(text, fmt).astimezone(timezone.utc)
        except ValueError:
            pass
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.astimezone()
    return dt.astimezone(timezone.utc)


def num(x):
    if isinstance(x, dict):
        x = x.get("qty", x.get("value", x.get("Avg")))
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def first(d, *keys):
    for k in keys:
        if isinstance(d, dict) and d.get(k) not in (None, "", []):
            return d[k]
    return None


def open_ro(path):
    if not path.exists():
        return None
    conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def has_table(conn, name):
    return conn is not None and conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name = ?", (name,)).fetchone() is not None


# ------------------------------------------------------------------ workouts

def inbox_workouts():
    """Workouts (+ their own heart rate) from Health Auto Export uploads."""
    found = []
    if not HEALTH_INBOX.is_dir():
        return found
    for path in sorted(HEALTH_INBOX.glob("*.json")):
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        data = doc.get("data", doc) if isinstance(doc, dict) else {}
        for wo in (data.get("workouts") or []) if isinstance(data, dict) else []:
            if not isinstance(wo, dict):
                continue
            start = to_dt(first(wo, "start", "startDate", "start_date"))
            end = to_dt(first(wo, "end", "endDate", "end_date"))
            dur = num(first(wo, "duration"))
            if start and not end and dur:
                end = start + timedelta(seconds=dur)
            if not start or not end:
                continue
            hr = []
            for s in first(wo, "heartRateData", "heart_rate_data") or []:
                if isinstance(s, dict):
                    t, b = to_dt(first(s, "date", "timestamp", "start")), num(first(s, "Avg", "avg", "qty", "value"))
                    if t and b:
                        hr.append((t.timestamp(), b))
            found.append({"type": str(first(wo, "name", "workoutActivityType", "type") or "Workout"),
                          "start": start, "end": end, "source": "Health Auto Export", "hr": hr})
    return found


def fitness_workouts():
    """Workouts the fitness board already imported (it also reads export.zip)."""
    conn = open_ro(FITNESS_DB)
    if not has_table(conn, "workouts"):
        return []
    try:
        found = []
        for r in conn.execute("SELECT * FROM workouts WHERE end_utc IS NOT NULL"):
            hr = [(to_dt(t).timestamp(), b) for t, b in conn.execute(
                "SELECT t_utc, bpm FROM workout_hr WHERE workout_id = ?", (r["id"],)) if b and to_dt(t)]
            found.append({"type": r["type"], "start": to_dt(r["start_utc"]), "end": to_dt(r["end_utc"]),
                          "source": "fitness board", "hr": hr})
        return [w for w in found if w["start"] and w["end"]]
    finally:
        conn.close()


def shortcut_workouts(conn):
    """'start workout' ... 'stop workout' messages from context.py."""
    if not has_table(conn, "context_events"):
        return []
    found, open_ = [], {}
    for r in conn.execute("SELECT at_utc, kind, value FROM context_events "
                          "WHERE kind IN ('start','stop') ORDER BY at_utc"):
        if r["value"] not in WORKOUT_ACTIVITIES:
            continue
        at = to_dt(r["at_utc"])
        if r["kind"] == "start":
            open_.setdefault(r["value"], at)
        elif r["value"] in open_:
            start = open_.pop(r["value"])
            found.append({"type": WORKOUT_ACTIVITIES[r["value"]], "start": start,
                          "end": min(at, start + timedelta(hours=MAX_ACTIVITY_H)),
                          "source": "Shortcut", "hr": []})
    now = datetime.now(timezone.utc)
    for value, start in open_.items():  # still running, or the stop never arrived
        found.append({"type": WORKOUT_ACTIVITIES[value], "start": start,
                      "end": min(now, start + timedelta(hours=MAX_ACTIVITY_H)), "source": "Shortcut", "hr": []})
    return found


def merge_workouts(candidates):
    """Overlapping workouts become one. The watch's own record wins (type, start
    and end); the Shortcut's times are only a fallback, because a forgotten
    'stop' would otherwise stretch the workout."""
    rank = {"Health Auto Export": 0, "fitness board": 1, "Shortcut": 2}
    out = []
    for w in sorted(candidates, key=lambda w: w["start"]):
        if out and w["start"] <= out[-1]["end"]:
            m = out[-1]
            if rank[w["source"]] < rank[m["source"]]:
                m.update(type=w["type"], source=w["source"], start=w["start"], end=w["end"])
            elif rank[w["source"]] == rank[m["source"]]:
                m["end"] = max(m["end"], w["end"])
            m["hr"] += w["hr"]
        else:
            out.append(dict(w, hr=list(w["hr"])))
    return [w for w in out if (w["end"] - w["start"]).total_seconds() >= 300]  # ignore < 5 min


# ------------------------------------------------------------------ heart rate

def heart_series(conn, start, end, extra=()):
    """Sorted [(epoch_s, bpm)] for a time span; samples in the same second are averaged."""
    by_sec = {}
    if has_table(conn, "heart_rate"):
        lo = (start - timedelta(minutes=2)).isoformat(timespec="milliseconds")
        hi = (end + timedelta(minutes=2)).isoformat(timespec="milliseconds")
        for t, b in conn.execute("SELECT at_utc, bpm FROM heart_rate WHERE at_utc >= ? AND at_utc <= ?", (lo, hi)):
            dt = to_dt(t)
            if dt and b:
                by_sec.setdefault(round(dt.timestamp()), []).append(b)
    for t, b in extra:
        by_sec.setdefault(round(t), []).append(b)
    return [(t, sum(v) / len(v)) for t, v in sorted(by_sec.items())]


class Series:
    """Heart rate with quick window means and gap-aware interpolation."""

    def __init__(self, samples):
        self.t = [s[0] for s in samples]
        self.b = [s[1] for s in samples]

    def window(self, a, b):
        """Mean bpm of samples with a <= t < b, or None if fewer than MIN_SAMPLES."""
        i, j = bisect_left(self.t, a), bisect_left(self.t, b)
        if j - i < MIN_SAMPLES:
            return None
        return sum(self.b[i:j]) / (j - i)

    def at(self, t):
        """Interpolated bpm at time t, or None across a gap longer than MAX_GAP_S."""
        j = bisect_right(self.t, t)
        if j == 0 or j == len(self.t):
            return None
        t0, t1 = self.t[j - 1], self.t[j]
        if t1 - t0 > MAX_GAP_S:
            return None
        b0, b1 = self.b[j - 1], self.b[j]
        return b0 + (b1 - b0) * (t - t0) / (t1 - t0) if t1 > t0 else b0

    def change(self, t):
        """(after - before) around t, plus the 'before' level."""
        pre = self.window(t + PRE[0], t + PRE[1])
        post = self.window(t + POST[0], t + POST[1])
        if pre is None or post is None:
            return None, pre
        return post - pre, pre

    def median_gap(self):
        gaps = [b - a for a, b in zip(self.t, self.t[1:])]
        return statistics.median(gaps) if gaps else None


# ------------------------------------------------------------------ songs

def song_plays(conn):
    """Plays with exact-ish starts: the logger first, history where it was off."""
    sys.path.insert(0, str(ROOT / "taste"))
    import taste  # the taste board's play readers (logger via events.derive + history)
    logged = taste.logger_plays(conn)
    # The account data only knows end times to the minute: too coarse to line up with heart rate.
    history = [h for h in taste.history_plays(conn) if h["source"] != "account"]
    plays = [dict(p, exact=True) for p in logged]
    starts = {}
    for p in logged:
        starts.setdefault(p["track_id"], []).append(p["start"].timestamp())
    for h in history:
        near = starts.get(h["track_id"], [])
        if not any(abs(h["start"].timestamp() - s) < SAME_PLAY_S for s in near):
            plays.append(dict(h, exact=False))
    plays.sort(key=lambda p: p["start"])
    return plays


# ------------------------------------------------------------------ analysis

def robust_spread(values):
    """Standard deviation estimated from the median absolute deviation (ignores spikes)."""
    if len(values) < 3:
        return None
    med = statistics.median(values)
    mad = statistics.median(abs(v - med) for v in values)
    return max(1.4826 * mad, 0.5)  # floor: Apple Watch reports whole bpm


def analyze_workout(w, hr, plays):
    """Effect of every song start inside one workout."""
    s = Series(hr)
    w0, w1 = w["start"].timestamp(), w["end"].timestamp()
    inside = [p for p in plays if w0 <= p["start"].timestamp() < w1]
    starts = [p["start"].timestamp() for p in inside]

    # Comparison points: moments with no song start from 30 s before to 60 s after.
    controls = []
    t = w0 + WARMUP_S
    while t < w1 - COOLDOWN_S:
        if not any(t + PRE[0] - 5 <= st <= t + POST[1] for st in starts):
            d, _ = s.change(t)
            if d is not None:
                controls.append((t, d))
        t += CONTROL_STEP_S

    songs = []
    for p in inside:
        t = p["start"].timestamp()
        off = t - w0
        phase = "warm-up" if off < WARMUP_S else "cool-down" if t > w1 - COOLDOWN_S else "main"
        change, pre = s.change(t)
        for reach in CONTROL_NEAR_S:
            near = [d for ct, d in controls if abs(ct - t) <= reach]
            if len(near) >= MIN_CONTROLS:
                break
        else:
            near = [d for _, d in controls]
        drift = statistics.median(near) if len(near) >= 3 else None
        spread = robust_spread(near)
        effect = z = None
        if change is not None and drift is not None:
            effect = change - drift
            z = effect / spread if spread else None
        # Curve: HR relative to the 'before' level, with the usual drift taken out.
        rate = (drift or 0) / ((POST[0] + POST[1]) / 2 - (PRE[0] + PRE[1]) / 2)
        curve = []
        if pre is not None:
            for k in range(CURVE[0], CURVE[1] + 1, CURVE[2]):
                if t + k > w1:
                    break
                v = s.at(t + k)
                curve.append(None if v is None else round(v - pre - rate * k, 1))
        quality = "ok" if effect is not None else ("no heart rate" if pre is None and change is None
                                                   else "sparse heart rate")
        played = round(p["ms"] / 1000)
        songs.append({
            "at": p["start"], "offset_s": round(off), "phase": phase, "track_id": p["track_id"],
            "name": p["name"], "artist": p["artist"], "played_s": played,
            "skipped_early": played < POST[1], "exact_start": p["exact"],
            "before_bpm": None if pre is None else round(pre, 1),
            "change_bpm": None if change is None else round(change, 1),
            "drift_bpm": None if drift is None else round(drift, 1),
            "effect_bpm": None if effect is None else round(effect, 1),
            "z": None if z is None else round(z, 2), "controls": len(near),
            "quality": quality, "curve": curve,
        })
    return {"type": w["type"], "start": w["start"], "end": w["end"], "source": w["source"],
            "hr": hr, "hr_gap_s": s.median_gap(), "controls": len(controls), "songs": songs}


def counts_for_song(song):
    """Starts that go into the per-song averages."""
    return (song["effect_bpm"] is not None and song["phase"] == "main"
            and not song["skipped_early"] and song["exact_start"])


def per_track(results):
    tracks = {}
    for w in results:
        for s in w["songs"]:
            if counts_for_song(s):
                tracks.setdefault(s["track_id"] or f"{s['name']}|{s['artist']}", []).append(s)
    rows = []
    for key, ss in tracks.items():
        effects = [s["effect_bpm"] for s in ss]
        zs = [s["z"] for s in ss if s["z"] is not None]
        rows.append({"track_id": ss[0]["track_id"], "name": ss[0]["name"], "artist": ss[0]["artist"],
                     "starts": len(ss), "workouts": len({s["workout_ix"] for s in ss}),
                     "effect_bpm": round(statistics.mean(effects), 1),
                     "z": round(statistics.mean(zs), 2) if zs else None,
                     "rose_share": round(sum(e > 0 for e in effects) / len(effects), 2)})
    rows.sort(key=lambda r: (-(r["starts"] >= 2), -abs(r["effect_bpm"])))
    return rows


def analyze(conn=None):
    """Everything: workouts, their heart rate and each song start's effect."""
    own = conn is None
    conn = conn or open_ro(MUSIC_DB)
    try:
        workouts = merge_workouts(inbox_workouts() + fitness_workouts() + shortcut_workouts(conn))
        plays = song_plays(conn) if conn is not None else []
        results = []
        for i, w in enumerate(workouts):
            hr = heart_series(conn, w["start"], w["end"], w["hr"]) if conn is not None else \
                sorted({round(t): b for t, b in w["hr"]}.items())
            r = analyze_workout(w, hr, plays)
            for s in r["songs"]:
                s["workout_ix"] = i
            results.append(r)
        return results, per_track(results)
    finally:
        if own and conn is not None:
            conn.close()


def data_quality(results):
    """Plain-language problems, e.g. heart rate only once a minute."""
    notes = []
    if not results:
        notes.append("No workouts found yet. Switch on the Health Auto Export 'Workouts' automation "
                     "(or the Apple Watch workout Shortcut) and record a workout with music.")
        return notes
    gaps = [r["hr_gap_s"] for r in results if r["hr_gap_s"]]
    if not gaps:
        notes.append("No heart rate inside the workouts. Check that the heart rate automation "
                     "is uploading (python heart_import.py --summary).")
    elif statistics.median(gaps) > MAX_GAP_S:
        notes.append(f"Heart rate arrives only every {round(statistics.median(gaps))} s, too coarse for a "
                     "before/after comparison. In Health Auto Export set the heart rate automation's "
                     "Time Grouping to Default (with JSON) or Seconds, not Minutes.")
    if not any(r["songs"] for r in results):
        notes.append("No songs were logged during the workouts. Is the logger running on the laptop?")
    return notes


# ------------------------------------------------------------------ board + demo

def board_payload(results, tracks, demo=False):
    """Compact JSON for the taste board's workout panel (times as epoch seconds)."""
    workouts = []
    for w in results:
        t0 = w["start"].timestamp()
        hr, last = [], None
        for t, b in w["hr"]:  # thin to one point per 5 s for drawing
            if t0 - 60 <= t <= w["end"].timestamp() + 60 and (last is None or t - last >= 5):
                hr.append([round(t - t0), round(b, 1)])
                last = t
        workouts.append({
            "type": w["type"], "start": round(t0), "end": round(w["end"].timestamp()),
            "source": w["source"], "hr_gap_s": w["hr_gap_s"], "hr": hr,
            "songs": [{k: v for k, v in s.items() if k not in ("at", "workout_ix")} for s in w["songs"]],
        })
    return {"demo": demo, "workouts": workouts, "tracks": tracks, "notes": [] if demo else data_quality(results),
            "settings": {"pre": PRE, "post": POST, "curve": CURVE, "warmup_s": WARMUP_S,
                         "cooldown_s": COOLDOWN_S}}


def demo_results(seed=5):
    """Made-up workouts: HR follows effort (warm-up, intervals, cool-down) plus noise,
    and a few songs give a real push, so the panel and the maths can be checked."""
    import math
    import random
    rnd = random.Random(seed)
    songs = [("Fever Signal", "Night Arcade", 6), ("Golden Static", "Neon Hymns", 4),
             ("Paper Moon", "Slow Tide", -3), ("River Glow", "Juniper Hall", 0),
             ("Summer Hours", "Paper Lanterns", 1), ("Static Fever", "Velvet Engine", 3),
             ("Low Tide", "Slow Tide", -2), ("Signal Fire", "Night Arcade", 0),
             ("Moonlight Run", "Velvet Engine", 2), ("Hours Away", "Juniper Hall", 0)]
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    results = []
    for k in range(6):
        start = now - timedelta(days=2 * (6 - k), hours=rnd.choice([0, 2, 5]))
        mins = rnd.choice([32, 40, 45, 50])
        kind = rnd.choice(["Running", "Strength Training", "Cycling"])
        w0 = start.timestamp()
        plays, t, pushes = [], w0 - rnd.randint(20, 120), []
        while t < w0 + mins * 60:
            name, artist, push = rnd.choice(songs)
            length = rnd.randint(170, 260)
            played = length if rnd.random() > 0.1 else rnd.randint(15, 50)
            plays.append({"start": datetime.fromtimestamp(t, timezone.utc), "ms": played * 1000,
                          "track_id": name, "name": name, "artist": artist, "exact": True})
            pushes.append((t, push))
            t += played + rnd.randint(1, 3)
        hr = []
        for sec in range(0, mins * 60, 5):
            ts = w0 + sec
            cool = min(1, max(0, (sec - (mins * 60 - 240)) / 90))  # easing off over 90 s
            effort = min(1, sec / 400) * (0.75 + 0.15 * math.sin(sec / 240)) * (1 - 0.4 * cool)
            bpm = 95 + 70 * effort
            for st, push in pushes:  # a song's push builds over ~20 s and fades over ~2 min
                d = ts - st
                if 0 < d < 180:
                    bpm += push * min(1, d / 20) * max(0, 1 - max(0, d - 60) / 120)
            hr.append((ts, bpm + rnd.gauss(0, 1.5)))
        w = {"type": kind, "start": start, "end": start + timedelta(minutes=mins), "source": "demo"}
        r = analyze_workout(w, hr, plays)
        for s in r["songs"]:
            s["workout_ix"] = k
        results.append(r)
    return results, per_track(results)


# ------------------------------------------------------------------ saving / printing

SAVE_SCHEMA = """
DROP TABLE IF EXISTS workout_windows;
CREATE TABLE workout_windows (
    id         INTEGER PRIMARY KEY,
    start_utc  TEXT NOT NULL,
    end_utc    TEXT NOT NULL,
    type       TEXT,
    source     TEXT          -- Health Auto Export, fitness board, Shortcut
);
DROP TABLE IF EXISTS workout_song_hr;
CREATE TABLE workout_song_hr (
    workout_id   INTEGER REFERENCES workout_windows(id),
    start_utc    TEXT NOT NULL,  -- when the song started
    track_id     TEXT,
    track_name   TEXT,
    artists      TEXT,
    phase        TEXT,           -- warm-up / main / cool-down
    played_s     INTEGER,
    exact_start  INTEGER,        -- 1 = logger, 0 = estimated from streaming history
    before_bpm   REAL,           -- mean HR 30 s before the start
    change_bpm   REAL,           -- after minus before
    drift_bpm    REAL,           -- the workout's usual change at that point
    effect_bpm   REAL,           -- change minus drift
    z            REAL,
    quality      TEXT            -- ok / sparse heart rate / no heart rate
);
"""


def save(results):
    conn = sqlite3.connect(MUSIC_DB, timeout=30)
    try:
        conn.executescript(SAVE_SCHEMA)
        for i, w in enumerate(results, 1):
            conn.execute("INSERT INTO workout_windows VALUES (?,?,?,?,?)",
                         (i, w["start"].isoformat(timespec="milliseconds"),
                          w["end"].isoformat(timespec="milliseconds"), w["type"], w["source"]))
            conn.executemany(
                "INSERT INTO workout_song_hr VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [(i, s["at"].isoformat(timespec="milliseconds"), s["track_id"], s["name"], s["artist"],
                  s["phase"], s["played_s"], int(s["exact_start"]), s["before_bpm"], s["change_bpm"],
                  s["drift_bpm"], s["effect_bpm"], s["z"], s["quality"]) for s in w["songs"]])
        conn.commit()
    finally:
        conn.close()


def print_report(results, tracks):
    for note in data_quality(results):
        print("! " + note)
    for w in results:
        local = w["start"].astimezone()
        mins = round((w["end"] - w["start"]).total_seconds() / 60)
        gap = f"HR every ~{round(w['hr_gap_s'])} s" if w["hr_gap_s"] else "no HR"
        print(f"\n{local:%a %d %b %H:%M}  {w['type']}, {mins} min, {gap}, {len(w['songs'])} songs ({w['source']})")
        for s in w["songs"]:
            when = f"{s['offset_s'] // 60:>3}:{s['offset_s'] % 60:02d}"
            if s["effect_bpm"] is None:
                res = s["quality"]
            else:
                res = f"{s['effect_bpm']:+5.1f} bpm (z {s['z']:+.1f})" if s["z"] is not None else f"{s['effect_bpm']:+5.1f} bpm"
            tag = "" if s["phase"] == "main" else f" [{s['phase']}]"
            print(f"  {when}  {res:<22} {s['name']} - {s['artist']}{tag}")
    if tracks:
        print("\nPer song (main part of workouts only):")
        for t in tracks[:20]:
            z = f"z {t['z']:+.1f}" if t["z"] is not None else ""
            print(f"  {t['effect_bpm']:+5.1f} bpm {z:>8}  {t['starts']}x  {t['name']} - {t['artist']}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--save", action="store_true", help="write the results to data/listening.db")
    ap.add_argument("--demo", action="store_true", help="run on made-up workouts")
    args = ap.parse_args()
    results, tracks = demo_results() if args.demo else analyze()
    print_report(results, tracks)
    if args.save and not args.demo:
        save(results)
        print(f"\nSaved {len(results)} workouts to {MUSIC_DB}")


if __name__ == "__main__":
    main()
