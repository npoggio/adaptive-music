"""Personal fitness board: workouts, durations, heart rate zones and routes.

Separate from the music project: its own database (fitness/data/fitness.db)
and no imports from the music scripts. It only READS the music project's
files (data/health_inbox/ and the heart_rate view in data/listening.db);
it never writes to them.

Run (from the repo folder or the fitness folder, any Python 3.10+, no pip
packages needed):

  python fitness/fitness.py                 import new files, then open the board
  python fitness/fitness.py import FILE...  import specific files
  python fitness/fitness.py status          print what has been imported
  python fitness/fitness.py demo            open the board with made-up demo data

Where data comes from (any mix; re-importing is always safe):

  1. Health Auto Export "Workouts" automation (REST API, JSON, with route
     data). Its uploads land in data/health_inbox/ via heart_import.py's
     receiver, and this script reads them from there.
  2. Health app > profile picture > Export All Health Data > export.zip.
     Put it in fitness/inbox/. Workouts, heart rate and the GPX routes in
     workout-routes/ are read straight from the zip.
  3. Any .json (Health Auto Export), .gpx or export.xml file dropped into
     fitness/inbox/.

The board is served on http://127.0.0.1:8780 only (this computer). Nothing
is uploaded anywhere. The map shows routes on a blank background unless
you switch on the street map, which loads map tiles from OpenStreetMap.
"""
import argparse
import json
import math
import os
import random
import re
import sqlite3
import sys
import threading
import time
import webbrowser
import zipfile
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

HERE = Path(__file__).resolve().parent          # .../adaptive-music/fitness
REPO = HERE.parent
DATA = HERE / "data"
DB_PATH = DATA / "fitness.db"
INBOX = HERE / "inbox"
HEALTH_INBOX = REPO / "data" / "health_inbox"   # Health Auto Export uploads (read only)
MUSIC_DB = REPO / "data" / "listening.db"       # heart_rate view (read only)
PORT = int(os.environ.get("FITNESS_PORT", "8780"))

MAX_ROUTE_POINTS = 400   # per workout sent to the page (the database keeps all)
HR_BUCKET_S = 30         # heart rate is averaged into 30 s buckets for the page

SCHEMA = """
CREATE TABLE IF NOT EXISTS workouts (
    id           TEXT PRIMARY KEY,   -- start time in UTC to the minute: same workout from two sources merges
    type         TEXT NOT NULL,      -- Running, Walking, Cycling, Strength Training, ...
    start_utc    TEXT NOT NULL,
    end_utc      TEXT,
    duration_s   REAL,
    distance_km  REAL,
    energy_kcal  REAL,
    avg_hr       REAL,
    max_hr       REAL,
    elevation_m  REAL,
    indoor       INTEGER,
    source       TEXT,
    origin       TEXT                -- auto_export, health_export, gpx
);
CREATE INDEX IF NOT EXISTS idx_workouts_start ON workouts(start_utc);
CREATE TABLE IF NOT EXISTS workout_hr (
    workout_id TEXT, t_utc TEXT, bpm REAL,
    PRIMARY KEY (workout_id, t_utc)
);
CREATE TABLE IF NOT EXISTS route_points (
    workout_id TEXT, seq INTEGER, t_utc TEXT, lat REAL, lon REAL, ele REAL,
    PRIMARY KEY (workout_id, seq)
);
-- All-day heart rate from export.xml, used for workouts that carry no heart rate of their own.
CREATE TABLE IF NOT EXISTS hr_samples (t_utc TEXT PRIMARY KEY, bpm REAL);
CREATE TABLE IF NOT EXISTS files (path TEXT PRIMARY KEY, size INTEGER, mtime REAL,
                                  workouts INTEGER, routes INTEGER, imported_at TEXT);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""


# ------------------------------------------------------------------ helpers

def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


DATE_FORMATS = ("%Y-%m-%d %H:%M:%S %z", "%Y-%m-%d %H:%M:%S.%f %z",
                "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S.%f%z")


def to_dt(text):
    """Apple / Health Auto Export / GPX date text -> aware UTC datetime (or None)."""
    if text is None:
        return None
    if isinstance(text, (int, float)):  # unix seconds
        return datetime.fromtimestamp(float(text), timezone.utc)
    text = str(text).strip()
    if not text:
        return None
    for fmt in DATE_FORMATS:
        try:
            dt = datetime.strptime(text, fmt)
            break
        except ValueError:
            continue
    else:
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.astimezone()  # no offset: assume this computer's zone
    return dt.astimezone(timezone.utc)


def iso(dt):
    return dt.isoformat(timespec="seconds") if dt else None


def num(x):
    if isinstance(x, dict):  # {"qty": 5.2, "units": "km"}
        x = x.get("qty", x.get("value"))
    try:
        v = float(x)
        return v if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def unit_of(x):
    return str(x.get("units", x.get("unit", ""))).lower() if isinstance(x, dict) else ""


def to_km(value, unit):
    if value is None:
        return None
    unit = (unit or "km").lower()
    if unit in ("mi", "mile", "miles"):
        return value * 1.609344
    if unit in ("m", "meter", "meters"):
        return value / 1000
    if unit in ("yd", "yard", "yards"):
        return value * 0.0009144
    if unit in ("ft", "feet"):
        return value * 0.0003048
    return value


def to_kcal(value, unit):
    if value is None:
        return None
    return value / 4.184 if (unit or "").lower() == "kj" else value


def to_m(value, unit):
    if value is None:
        return None
    return value * 0.3048 if (unit or "").lower() in ("ft", "feet") else value


def workout_id(start):
    return start.strftime("%Y-%m-%dT%H:%M")


TYPE_WORDS = {"Run": "Running", "Walk": "Walking", "Cycle": "Cycling", "Hike": "Hiking",
              "Swim": "Swimming", "Pool Swim": "Swimming", "Open Water Swim": "Swimming",
              "Row": "Rowing", "Functional Strength Training": "Strength Training",
              "Traditional Strength Training": "Strength Training",
              "High Intensity Interval Training": "HIIT", "Elliptical": "Elliptical"}


def norm_type(raw):
    """Map Apple's and Health Auto Export's names to one friendly name.

    HKWorkoutActivityTypeRunning -> Running; "Outdoor Run" -> Running (indoor
    flag kept separately), "Traditional Strength Training" -> Strength Training.
    Returns (name, indoor or None).
    """
    raw = (raw or "Workout").strip()
    raw = raw.replace("HKWorkoutActivityType", "")
    raw = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", raw)  # CamelCase -> words
    indoor = None
    m = re.match(r"(?i)(indoor|outdoor)\s+(.*)", raw)
    if m:
        indoor = m.group(1).lower() == "indoor"
        raw = m.group(2)
    raw = raw.strip().title().replace("Hiit", "HIIT")
    return TYPE_WORDS.get(raw, raw), indoor


# ------------------------------------------------------------------ database

def connect():
    DATA.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    return conn


UPSERT = """
INSERT INTO workouts (id, type, start_utc, end_utc, duration_s, distance_km, energy_kcal,
                      avg_hr, max_hr, elevation_m, indoor, source, origin)
VALUES (:id, :type, :start_utc, :end_utc, :duration_s, :distance_km, :energy_kcal,
        :avg_hr, :max_hr, :elevation_m, :indoor, :source, :origin)
ON CONFLICT(id) DO UPDATE SET
    type        = CASE WHEN workouts.origin = 'gpx' THEN excluded.type ELSE workouts.type END,
    end_utc     = COALESCE(excluded.end_utc, workouts.end_utc),
    duration_s  = COALESCE(excluded.duration_s, workouts.duration_s),
    distance_km = COALESCE(excluded.distance_km, workouts.distance_km),
    energy_kcal = COALESCE(excluded.energy_kcal, workouts.energy_kcal),
    avg_hr      = COALESCE(excluded.avg_hr, workouts.avg_hr),
    max_hr      = COALESCE(excluded.max_hr, workouts.max_hr),
    elevation_m = COALESCE(excluded.elevation_m, workouts.elevation_m),
    indoor      = COALESCE(excluded.indoor, workouts.indoor),
    source      = COALESCE(workouts.source, excluded.source),
    origin      = CASE WHEN workouts.origin = 'gpx' THEN excluded.origin ELSE workouts.origin END
"""


def save_workout(conn, w, hr=(), route=()):
    """Store one workout dict plus optional [(dt, bpm)] and [(dt, lat, lon, ele)]."""
    conn.execute(UPSERT, w)
    if hr:
        conn.executemany("INSERT OR REPLACE INTO workout_hr VALUES (?, ?, ?)",
                         [(w["id"], iso(t), b) for t, b in hr if t and b])
    if route:
        save_route(conn, w["id"], route)


def save_route(conn, wid, route):
    conn.execute("DELETE FROM route_points WHERE workout_id = ?", (wid,))
    conn.executemany("INSERT INTO route_points VALUES (?, ?, ?, ?, ?, ?)",
                     [(wid, i, iso(t), lat, lon, ele) for i, (t, lat, lon, ele) in enumerate(route)])


def new_workout(raw_type, start, end, origin, source=None, indoor=None):
    name, indoor_from_name = norm_type(raw_type)
    return {
        "id": workout_id(start), "type": name, "start_utc": iso(start), "end_utc": iso(end),
        "duration_s": (end - start).total_seconds() if end else None,
        "distance_km": None, "energy_kcal": None, "avg_hr": None, "max_hr": None,
        "elevation_m": None,
        "indoor": indoor if indoor is not None else (None if indoor_from_name is None else int(indoor_from_name)),
        "source": source, "origin": origin,
    }


# ------------------------------------------------------------------ Health Auto Export JSON

def first(d, *keys):
    for k in keys:
        if isinstance(d, dict) and d.get(k) not in (None, "", []):
            return d[k]
    return None


def read_auto_export(conn, doc):
    """Workouts from a Health Auto Export JSON upload. Returns (workouts, routes).

    Expected shape (v2): {"data": {"workouts": [{"name": "Outdoor Run",
    "start": "...", "end": "...", "duration": 1800, "distance": {"qty": 5,
    "units": "km"}, "activeEnergyBurned": {...}, "heartRateData": [{"date":
    "...", "Min": .., "Avg": .., "Max": ..}], "route": [{"latitude": ..,
    "longitude": .., "altitude": .., "timestamp": "..."}], ...}]}}. Field
    names from older app versions (lat/lon, qty, totalDistance, ...) are
    accepted too, because the exact format couldn't be checked against a
    real file yet.
    """
    data = doc.get("data", doc) if isinstance(doc, dict) else {}
    workouts = data.get("workouts", []) if isinstance(data, dict) else []
    n_w = n_r = 0
    for wo in workouts:
        if not isinstance(wo, dict):
            continue
        start = to_dt(first(wo, "start", "startDate", "start_date"))
        end = to_dt(first(wo, "end", "endDate", "end_date"))
        if not start:
            continue
        dur = num(first(wo, "duration"))
        if not end and dur:
            end = start + timedelta(seconds=dur)
        indoor = first(wo, "isIndoor")
        w = new_workout(first(wo, "name", "workoutActivityType", "type"), start, end,
                        "auto_export", first(wo, "source", "sourceName"),
                        None if indoor is None else int(bool(indoor)))
        if w["duration_s"] is None:
            w["duration_s"] = dur
        dist = first(wo, "distance", "totalDistance")
        w["distance_km"] = to_km(num(dist), unit_of(dist) or wo.get("distanceUnits"))
        energy = first(wo, "activeEnergyBurned", "totalEnergyBurned", "activeEnergy")
        if isinstance(energy, list):  # per-minute list: sum it
            vals = [num(e) for e in energy]
            w["energy_kcal"] = to_kcal(sum(v for v in vals if v), unit_of(energy[0]) if energy else "")
        else:
            w["energy_kcal"] = to_kcal(num(energy), unit_of(energy))
        elev = first(wo, "elevationUp", "elevation")
        w["elevation_m"] = to_m(num(elev.get("ascent") if isinstance(elev, dict) and "ascent" in elev else elev),
                                unit_of(elev))
        hr_summary = first(wo, "heartRate")
        w["avg_hr"] = num(first(wo, "avgHeartRate", "averageHeartRate")) or \
            (num(hr_summary.get("avg")) if isinstance(hr_summary, dict) else None)
        w["max_hr"] = num(first(wo, "maxHeartRate")) or \
            (num(hr_summary.get("max")) if isinstance(hr_summary, dict) else None)

        hr = []
        for s in first(wo, "heartRateData", "heart_rate_data") or []:
            if isinstance(s, dict):
                bpm = num(first(s, "Avg", "avg", "qty", "value"))
                hr.append((to_dt(first(s, "date", "timestamp", "start")), bpm))
        hr = [(t, b) for t, b in hr if t and b]
        if hr and w["avg_hr"] is None:
            w["avg_hr"] = sum(b for _, b in hr) / len(hr)
        if hr and w["max_hr"] is None:
            w["max_hr"] = max(b for _, b in hr)

        route = []
        raw_route = first(wo, "route", "routeData", "locations") or []
        for p in raw_route if isinstance(raw_route, list) else []:
            if not isinstance(p, dict):
                continue
            lat, lon = num(first(p, "latitude", "lat")), num(first(p, "longitude", "lon", "lng"))
            if lat is None or lon is None:
                continue
            route.append((to_dt(first(p, "timestamp", "date", "time")), lat, lon,
                          num(first(p, "altitude", "elevation", "ele"))))
        save_workout(conn, w, hr, route)
        n_w += 1
        n_r += bool(route)
    return n_w, n_r


# ------------------------------------------------------------------ GPX

def parse_gpx(fp):
    """Return (activity type or None, [(dt, lat, lon, ele)]) from a GPX file."""
    points, kind = [], None
    for _, el in ET.iterparse(fp, events=("end",)):
        tag = el.tag.rsplit("}", 1)[-1]
        if tag == "type" and kind is None and el.text:
            kind = el.text.strip()
        elif tag in ("trkpt", "rtept"):
            t = ele = None
            for child in el:
                ctag = child.tag.rsplit("}", 1)[-1]
                if ctag == "time":
                    t = to_dt(child.text)
                elif ctag == "ele":
                    ele = num(child.text)
            lat, lon = num(el.get("lat")), num(el.get("lon"))
            if lat is not None and lon is not None:
                points.append((t, lat, lon, ele))
            el.clear()
    return kind, points


def attach_gpx(conn, kind, points, label):
    """Attach a stand-alone GPX track to the workout it overlaps, or make one."""
    times = [p[0] for p in points if p[0]]
    if not points:
        return 0, 0
    if times:
        start, end = min(times), max(times)
        row = conn.execute(
            "SELECT id FROM workouts WHERE start_utc <= ? AND COALESCE(end_utc, start_utc) >= ? "
            "ORDER BY ABS(julianday(start_utc) - julianday(?)) LIMIT 1",
            (iso(end), iso(start), iso(start))).fetchone()
        if row:
            save_route(conn, row["id"], points)
            return 0, 1
    else:  # no timestamps: nothing to match on, use the file time
        start = end = datetime.fromtimestamp(time.time(), timezone.utc)
    w = new_workout(kind or "Route", start, end, "gpx", label)
    w["distance_km"] = track_km(points)
    save_workout(conn, w, route=points)
    return 1, 1


def track_km(points):
    total = 0.0
    for (_, a, b, _), (_, c, d, _) in zip(points, points[1:]):
        total += haversine_km(a, b, c, d)
    return total


def haversine_km(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 6371.0088 * 2 * math.asin(math.sqrt(min(1.0, h)))


# ------------------------------------------------------------------ Health app export.xml / export.zip

HK_HR = "HKQuantityTypeIdentifierHeartRate"
HK_DISTANCE = ("HKQuantityTypeIdentifierDistanceWalkingRunning", "HKQuantityTypeIdentifierDistanceCycling",
               "HKQuantityTypeIdentifierDistanceSwimming", "HKQuantityTypeIdentifierDistanceDownhillSnowSports")


def read_health_xml(conn, fp, open_route=None, log=print):
    """Stream the Health app's export.xml (can be several GB). Returns (workouts, routes)."""
    n_w = n_r = 0
    hr_rows = []
    context = ET.iterparse(fp, events=("start", "end"))
    _, root = next(context)
    for event, el in context:
        if event != "end":
            continue
        tag = el.tag
        if tag == "Record":
            if el.get("type") == HK_HR:
                t, b = to_dt(el.get("startDate")), num(el.get("value"))
                if t and b:
                    hr_rows.append((iso(t), b))
                    if len(hr_rows) >= 20000:
                        conn.executemany("INSERT OR IGNORE INTO hr_samples VALUES (?, ?)", hr_rows)
                        hr_rows.clear()
            root.clear()
        elif tag == "Me":
            dob = el.get("HKCharacteristicTypeIdentifierDateOfBirth")
            if dob:
                conn.execute("INSERT OR REPLACE INTO meta VALUES ('birth_date', ?)", (dob,))
        elif tag == "Workout":
            start, end = to_dt(el.get("startDate")), to_dt(el.get("endDate"))
            if start:
                w = new_workout(el.get("workoutActivityType"), start, end, "health_export", el.get("sourceName"))
                dur = num(el.get("duration"))
                if dur is not None:
                    unit = (el.get("durationUnit") or "min").lower()
                    w["duration_s"] = dur * (60 if unit == "min" else 3600 if unit in ("hr", "h") else 1)
                w["distance_km"] = to_km(num(el.get("totalDistance")), el.get("totalDistanceUnit"))
                w["energy_kcal"] = to_kcal(num(el.get("totalEnergyBurned")), el.get("totalEnergyBurnedUnit"))
                route_files = []
                for child in el:
                    if child.tag == "MetadataEntry":
                        key, val = child.get("key"), child.get("value")
                        if key == "HKIndoorWorkout":
                            w["indoor"] = int(val in ("1", "true", "YES"))
                        elif key == "HKElevationAscended":
                            m = re.match(r"([\d.]+)\s*(\w+)", val or "")
                            if m:
                                w["elevation_m"] = float(m.group(1)) / (100 if m.group(2) == "cm" else 1)
                    elif child.tag == "WorkoutStatistics":
                        st = child.get("type")
                        if st == HK_HR:
                            w["avg_hr"] = num(child.get("average"))
                            w["max_hr"] = num(child.get("maximum"))
                        elif st in HK_DISTANCE and w["distance_km"] is None:
                            w["distance_km"] = to_km(num(child.get("sum")), child.get("unit"))
                        elif st == "HKQuantityTypeIdentifierActiveEnergyBurned" and w["energy_kcal"] is None:
                            w["energy_kcal"] = to_kcal(num(child.get("sum")), child.get("unit"))
                    elif child.tag == "WorkoutRoute":
                        for ref in child.iter("FileReference"):
                            if ref.get("path"):
                                route_files.append(ref.get("path"))
                route = []
                for path in route_files:
                    if open_route:
                        try:
                            with open_route(path) as gfp:
                                route.extend(parse_gpx(gfp)[1])
                        except (KeyError, FileNotFoundError, ET.ParseError) as e:
                            log(f"  route {path} not readable: {e}")
                save_workout(conn, w, route=route)
                n_w += 1
                n_r += bool(route)
            root.clear()
        elif tag in ("Correlation", "ActivitySummary", "ClinicalRecord", "Audiogram", "VisionPrescription"):
            root.clear()
    if hr_rows:
        conn.executemany("INSERT OR IGNORE INTO hr_samples VALUES (?, ?)", hr_rows)
    return n_w, n_r


def import_zip(conn, path, log):
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        xmls = [n for n in names if n.lower().endswith("export.xml") and "cda" not in n.lower()]
        if xmls:
            def open_route(ref):  # FileReference path looks like /workout-routes/route_....gpx
                tail = ref.lstrip("/").lower()
                for n in names:
                    if n.lower().endswith(tail):
                        return z.open(n)
                raise KeyError(ref)
            with z.open(xmls[0]) as fp:
                return read_health_xml(conn, fp, open_route, log)
        # a zip of GPX or JSON files
        n_w = n_r = 0
        for n in names:
            low = n.lower()
            if low.endswith(".gpx"):
                with z.open(n) as fp:
                    kind, pts = parse_gpx(fp)
                a, b = attach_gpx(conn, kind, pts, Path(n).name)
            elif low.endswith(".json"):
                with z.open(n) as fp:
                    a, b = read_auto_export(conn, json.load(fp))
            else:
                continue
            n_w, n_r = n_w + a, n_r + b
        return n_w, n_r


def import_file(conn, path, log=print, force=False):
    """Import one file if new or changed. Returns (workouts, routes) or None if skipped."""
    path = Path(path)
    st = path.stat()
    key = str(path.resolve())
    if not force:
        row = conn.execute("SELECT size, mtime FROM files WHERE path = ?", (key,)).fetchone()
        if row and row["size"] == st.st_size and abs(row["mtime"] - st.st_mtime) < 1:
            return None
    suffix = path.suffix.lower()
    try:
        if suffix == ".json":
            with open(path, encoding="utf-8-sig") as fp:
                result = read_auto_export(conn, json.load(fp))
        elif suffix == ".gpx":
            with open(path, "rb") as fp:
                kind, pts = parse_gpx(fp)
            result = attach_gpx(conn, kind, pts, path.name)
        elif suffix == ".xml":
            gpx_dir = path.parent / "workout-routes"
            with open(path, "rb") as fp:
                result = read_health_xml(conn, fp, lambda ref: open(gpx_dir / Path(ref).name, "rb"), log)
        elif suffix == ".zip":
            log(f"Reading {path.name} (a full Health export can take a few minutes)...")
            result = import_zip(conn, path, log)
        else:
            return None
    except (ValueError, ET.ParseError, zipfile.BadZipFile, UnicodeDecodeError) as e:
        log(f"{path.name}: could not read ({e})")
        result = (0, 0)
    conn.execute("INSERT OR REPLACE INTO files VALUES (?, ?, ?, ?, ?, ?)",
                 (key, st.st_size, st.st_mtime, result[0], result[1], utc_now()))
    conn.commit()
    if result[0] or result[1] or suffix != ".json":
        log(f"{path.name}: {result[0]} workouts, {result[1]} routes")
    return result


def scan(conn, log=print):
    """Import new files from fitness/inbox/ and data/health_inbox/."""
    found = 0
    for folder in (INBOX, HEALTH_INBOX):
        if not folder.is_dir():
            continue
        for path in sorted(folder.iterdir()):
            if path.suffix.lower() in (".json", ".gpx", ".xml", ".zip") and path.is_file():
                if import_file(conn, path, log):
                    found += 1
    return found


# ------------------------------------------------------------------ data for the page

def bucket_hr(samples, start):
    """[(dt, bpm)] -> [[seconds from start, bpm]] averaged in HR_BUCKET_S buckets."""
    buckets = {}
    for t, b in samples:
        k = int((t - start).total_seconds() // HR_BUCKET_S)
        if k >= 0:
            buckets.setdefault(k, []).append(b)
    return [[k * HR_BUCKET_S, round(sum(v) / len(v))] for k, v in sorted(buckets.items())]


def thin(points, limit):
    if len(points) <= limit:
        return points
    step = len(points) / limit
    out = [points[int(i * step)] for i in range(limit)]
    out.append(points[-1])
    return out


def music_hr(start, end):
    """Heart rate from the music project's database, opened read only."""
    if not MUSIC_DB.exists():
        return []
    try:
        mconn = sqlite3.connect(f"file:{MUSIC_DB.as_posix()}?mode=ro", uri=True, timeout=5)
        try:
            rows = mconn.execute("SELECT at_utc, bpm FROM heart_rate WHERE at_utc >= ? AND at_utc <= ?",
                                 (start, end)).fetchall()
        finally:
            mconn.close()
    except sqlite3.Error:
        return []
    return [(to_dt(t), b) for t, b in rows if b]


def build_payload(conn):
    workouts = []
    rows = conn.execute("SELECT * FROM workouts ORDER BY start_utc").fetchall()
    for r in rows:
        start = to_dt(r["start_utc"])
        end = to_dt(r["end_utc"]) or (start + timedelta(seconds=r["duration_s"] or 0))
        hr = [(to_dt(t), b) for t, b in conn.execute(
            "SELECT t_utc, bpm FROM workout_hr WHERE workout_id = ? ORDER BY t_utc", (r["id"],))]
        hr_source = "workout"
        if not hr:
            hr = [(to_dt(t), b) for t, b in conn.execute(
                "SELECT t_utc, bpm FROM hr_samples WHERE t_utc >= ? AND t_utc <= ? ORDER BY t_utc",
                (iso(start), iso(end)))]
            hr_source = "health_export"
        if not hr:
            hr = music_hr(iso(start), iso(end))
            hr_source = "music_db"
        route = [[round(lat, 5), round(lon, 5)] for lat, lon in conn.execute(
            "SELECT lat, lon FROM route_points WHERE workout_id = ? ORDER BY seq", (r["id"],))]
        series = bucket_hr(hr, start)
        avg_hr = r["avg_hr"] or (sum(b for _, b in series) / len(series) if series else None)
        max_hr = r["max_hr"] or (max(b for _, b in series) if series else None)
        workouts.append({
            "id": r["id"], "type": r["type"], "start": r["start_utc"], "end": iso(end),
            "duration_s": r["duration_s"] or (end - start).total_seconds(),
            "distance_km": r["distance_km"], "energy_kcal": r["energy_kcal"],
            "avg_hr": avg_hr, "max_hr": max_hr, "elevation_m": r["elevation_m"],
            "indoor": r["indoor"], "source": r["source"], "origin": r["origin"],
            "hr": series, "hr_source": hr_source if series else None,
            "route": thin(route, MAX_ROUTE_POINTS),
        })
    meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
    files = conn.execute("SELECT path, workouts, routes, imported_at FROM files").fetchall()
    inbox_files = [f for f in files if Path(f["path"]).parent == HEALTH_INBOX.resolve()]
    status = {
        "health_inbox_exists": HEALTH_INBOX.is_dir(),
        "health_inbox_files": len(inbox_files),
        "health_inbox_with_workouts": sum(1 for f in inbox_files if f["workouts"]),
        "health_export_imported": any(Path(f["path"]).suffix.lower() in (".zip", ".xml") and f["workouts"]
                                      for f in files),
        "gpx_files": sum(1 for f in files if Path(f["path"]).suffix.lower() == ".gpx"),
        "music_db_exists": MUSIC_DB.exists(),
        "hr_samples": conn.execute("SELECT COUNT(*) FROM hr_samples").fetchone()[0],
        "last_import": max((f["imported_at"] for f in files), default=None),
        "inbox_path": str(INBOX),
    }
    return {"demo": False, "workouts": workouts, "birth_date": meta.get("birth_date"), "status": status}


# ------------------------------------------------------------------ demo data

def demo_payload(days=120, seed=7):
    """Made-up workouts so the board can be tried before any real data exists."""
    rnd = random.Random(seed)
    center = (40.7812, -73.9665)
    plans = [("Running", 0.30, (25, 55), 9.5, 150), ("Walking", 0.30, (20, 70), 5.2, 105),
             ("Cycling", 0.15, (35, 95), 20.0, 135), ("Strength Training", 0.20, (30, 60), None, 120),
             ("Yoga", 0.05, (20, 45), None, 95)]
    workouts = []
    today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    for d in range(days, -1, -1):
        if rnd.random() > 0.62:
            continue
        r, acc = rnd.random(), 0
        for name, share, (lo, hi), speed, base_hr in plans:
            acc += share
            if r <= acc:
                break
        hour = rnd.choice([7, 7, 8, 12, 17, 18, 19])
        start = today - timedelta(days=d) + timedelta(hours=hour + 5, minutes=rnd.randint(0, 50))
        dur = rnd.randint(lo, hi) * 60
        hr, t, bpm = [], 0, base_hr - 30
        while t <= dur:
            target = base_hr + 25 * math.sin(t / 400) + (12 if name == "Running" and t > dur * 0.7 else 0)
            bpm += (target - bpm) * 0.25 + rnd.uniform(-3, 3)
            hr.append([t, round(bpm)])
            t += HR_BUCKET_S
        route, dist = [], None
        if speed:
            dist = round(speed * dur / 3600 * rnd.uniform(0.85, 1.1), 2)
            radius = dist / (2 * math.pi) / 111.0
            phase, squash = rnd.uniform(0, 6.28), rnd.uniform(0.5, 1.0)
            ox, oy = rnd.uniform(-0.01, 0.01), rnd.uniform(-0.01, 0.01)
            n = 120
            for i in range(n + 1):
                a = phase + 2 * math.pi * i / n
                wob = 1 + 0.12 * math.sin(5 * a + phase)
                route.append([round(center[0] + oy + radius * wob * math.sin(a) * squash, 5),
                              round(center[1] + ox + radius * wob * math.cos(a) / math.cos(math.radians(40.78)), 5)])
        vals = [b for _, b in hr]
        workouts.append({
            "id": workout_id(start), "type": name, "start": iso(start), "end": iso(start + timedelta(seconds=dur)),
            "duration_s": dur, "distance_km": dist, "energy_kcal": round(dur / 60 * rnd.uniform(6, 11)),
            "avg_hr": sum(vals) / len(vals), "max_hr": max(vals), "elevation_m": None,
            "indoor": 0 if route else 1, "source": "Demo", "origin": "demo",
            "hr": hr, "hr_source": "demo", "route": route,
        })
    return {"demo": True, "workouts": workouts, "birth_date": None, "status": {"inbox_path": str(INBOX)}}


# ------------------------------------------------------------------ web server

class Handler(BaseHTTPRequestHandler):
    conn = None
    demo_only = False
    lock = threading.Lock()

    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, separators=(",", ":")).encode(), "application/json")

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            return self._send(200, (HERE / "dashboard.html").read_bytes(), "text/html; charset=utf-8")
        if path == "/api/data":
            with self.lock:
                payload = demo_payload() if self.demo_only else build_payload(self.conn)
            if not self.demo_only and not payload["workouts"]:
                demo = demo_payload()
                demo["status"] = payload["status"]
                demo["empty_real"] = True
                payload = demo
            return self._json(payload)
        if path.startswith("/vendor/"):
            target = (HERE / path.lstrip("/")).resolve()
            vendor = (HERE / "vendor").resolve()
            if vendor in target.parents and target.is_file():
                ctype = {".js": "text/javascript", ".css": "text/css", ".png": "image/png"}.get(
                    target.suffix, "application/octet-stream")
                return self._send(200, target.read_bytes(), ctype)
        self._send(404, b"not found", "text/plain")

    def do_POST(self):
        if urlparse(self.path).path == "/api/import" and not self.demo_only:
            messages = []
            with self.lock:
                found = scan(self.conn, messages.append)
            return self._json({"ok": True, "files": found, "messages": messages})
        self._send(404, b"not found", "text/plain")

    def log_message(self, fmt, *args):
        pass  # keep the console quiet


def serve(conn, demo_only=False, open_browser=True):
    Handler.conn, Handler.demo_only = conn, demo_only
    try:
        server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)  # this computer only
    except OSError as e:
        print(f"Port {PORT} is busy ({e}). Is the board already open? Try http://127.0.0.1:{PORT}")
        return
    url = f"http://127.0.0.1:{PORT}/"
    print(f"Fitness board: {url}   (Ctrl+C to stop)")
    if open_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("Stopped.")


def print_status(conn):
    n = conn.execute("SELECT COUNT(*), MIN(start_utc), MAX(start_utc) FROM workouts").fetchone()
    r = conn.execute("SELECT COUNT(DISTINCT workout_id) FROM route_points").fetchone()[0]
    print(f"Database: {DB_PATH}")
    print(f"Workouts: {n[0]}" + (f" ({n[1][:10]} to {n[2][:10]})" if n[0] else ""))
    print(f"Workouts with a route: {r}")
    print(f"All-day heart rate samples from the Health export: "
          f"{conn.execute('SELECT COUNT(*) FROM hr_samples').fetchone()[0]}")
    for t, c in conn.execute("SELECT type, COUNT(*) FROM workouts GROUP BY type ORDER BY 2 DESC"):
        print(f"  {t}: {c}")
    print(f"Health Auto Export uploads folder: {HEALTH_INBOX} "
          f"({'found' if HEALTH_INBOX.is_dir() else 'not found'})")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", nargs="?", default="serve", choices=["serve", "import", "status", "demo"])
    ap.add_argument("files", nargs="*")
    ap.add_argument("--force", action="store_true", help="re-read files even if unchanged")
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()

    if args.command == "demo":
        return serve(None, demo_only=True, open_browser=not args.no_browser)
    conn = connect()
    if args.command == "import":
        if not args.files:
            scan(conn)
        for f in args.files:
            import_file(conn, f, force=args.force)
        print_status(conn)
    elif args.command == "status":
        print_status(conn)
    else:
        scan(conn)
        serve(conn, open_browser=not args.no_browser)


if __name__ == "__main__":
    sys.exit(main())
