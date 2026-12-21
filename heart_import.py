"""Import Apple Watch heart data into data/listening.db.

Run:
  python heart_import.py                 import new/changed files from the export folder, print today
  python heart_import.py FILE ...        import specific files (export.zip, export.xml or .json)
  python heart_import.py --watch         receive uploads + check the folder every 15 minutes
                                         (used by heart_autostart.ps1)
  python heart_import.py --summary       only print today's summary

Three ways the data gets here, none needs a Mac:

1. Direct over home Wi-Fi (recommended): the iPhone app "Health Auto Export"
   (Premium) has a "REST API" automation that POSTs JSON to
   http://<laptop IP>:8771/health?token=<HEALTH_TOKEN>. --watch runs a small
   web server that receives it. Each upload is saved in data/health_inbox/
   (raw, so it can be re-imported) and then imported.
2. Via iCloud Drive: the same app writes JSON files to iCloud Drive, iCloud
   for Windows syncs them, and this script picks them up from
   HEALTH_EXPORT_DIR in .env, or by default %USERPROFILE%\\iCloudDrive\\Health Auto Export.
3. Manual / history: Health app > profile picture > Export All Health Data
   gives export.zip. Copy it to the laptop and run: python heart_import.py export.zip

Design: one generic table, health_samples, one row per sample. Re-importing
the same file (or overlapping exports) is safe: a sample with the same metric,
start time and source is stored only once. Timestamps are UTC in the same
ISO format as the Spotify snapshots, so they compare directly as text.
"""
import argparse
import gzip
import json
import secrets
import socket
import threading
import os
import sys
import time
import zipfile
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
from pathlib import Path

from common import DATA, ROOT, connect_db, parse_utc, setup_logging, utc_now

WATCH_MINUTES = 15
INBOX = DATA / "health_inbox"
MAX_UPLOAD = 200 * 1024 * 1024  # refuse anything bigger than 200 MB

# Health app export (export.xml) record type -> our metric name.
XML_TYPES = {
    "HKQuantityTypeIdentifierHeartRate": "heart_rate",
    "HKQuantityTypeIdentifierRestingHeartRate": "resting_heart_rate",
    "HKQuantityTypeIdentifierHeartRateVariabilitySDNN": "heart_rate_variability",
    "HKQuantityTypeIdentifierWalkingHeartRateAverage": "walking_heart_rate_average",
    "HKQuantityTypeIdentifierHeartRateRecoveryOneMinute": "heart_rate_recovery",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS health_samples (
    id              INTEGER PRIMARY KEY,
    metric          TEXT NOT NULL,   -- heart_rate, resting_heart_rate, heart_rate_variability, ...
    start_utc       TEXT NOT NULL,   -- ISO 8601 UTC
    end_utc         TEXT,
    value           REAL,            -- bpm for heart rate (average if aggregated), ms for HRV
    min             REAL,            -- only for aggregated heart rate
    max             REAL,
    unit            TEXT,
    source          TEXT,            -- e.g. "Nico's Apple Watch"
    origin          TEXT,            -- 'auto_export' (Health Auto Export) or 'health_xml'
    imported_at_utc TEXT NOT NULL,
    UNIQUE (metric, start_utc, source)
);
CREATE INDEX IF NOT EXISTS idx_health_time ON health_samples(metric, start_utc);

-- Shortcut for the most used metric.
CREATE VIEW IF NOT EXISTS heart_rate AS
    SELECT start_utc AS at_utc, value AS bpm, min AS bpm_min, max AS bpm_max, source
    FROM health_samples WHERE metric = 'heart_rate';

-- Which export files we already read, so unchanged files are skipped.
CREATE TABLE IF NOT EXISTS health_files (
    path            TEXT PRIMARY KEY,
    size            INTEGER,
    mtime           REAL,
    samples         INTEGER,
    imported_at_utc TEXT
);
"""

INSERT = """
INSERT OR IGNORE INTO health_samples
    (metric, start_utc, end_utc, value, min, max, unit, source, origin, imported_at_utc)
VALUES (:metric, :start_utc, :end_utc, :value, :min, :max, :unit, :source, :origin, :imported_at_utc)
"""


# ---------------------------------------------------------------- dates

DATE_FORMATS = (
    "%Y-%m-%d %H:%M:%S %z",     # Apple: 2026-12-20 23:40:01 +0100
    "%Y-%m-%d %H:%M:%S.%f %z",
    "%Y-%m-%dT%H:%M:%S%z",
    "%Y-%m-%dT%H:%M:%S.%f%z",
)


def to_utc(text):
    """Parse an Apple-style date with its UTC offset and return ISO UTC text.

    The phone writes local time plus offset (e.g. +0100). Converting to UTC
    here means summer time and travel can't shift the data.
    """
    if not text:
        return None
    text = text.strip()
    for fmt in DATE_FORMATS:
        try:
            dt = datetime.strptime(text, fmt)
            break
        except ValueError:
            continue
    else:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.astimezone()  # no offset given: assume this PC's time zone
    return dt.astimezone(timezone.utc).isoformat(timespec="milliseconds")


def number(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- readers

def read_auto_export_json(fp, now):
    """Yield samples from a Health Auto Export JSON file.

    Shape: {"data": {"metrics": [{"name": "heart_rate", "units": "count/min",
    "data": [{"date": "...", "Min": 58, "Avg": 64, "Max": 71, "source": "..."}]}]}}
    Non-aggregated metrics use "qty" instead of Min/Avg/Max.
    """
    doc = json.load(fp)
    data = doc.get("data", doc) if isinstance(doc, dict) else {}
    metrics = data.get("metrics", []) if isinstance(data, dict) else []
    for metric in metrics:
        name = str(metric.get("name", "")).lower()
        if "heart" not in name:
            continue  # this importer is about heart data; others can be added later
        unit = metric.get("units")
        for d in metric.get("data", []):
            start = to_utc(d.get("date") or d.get("startDate") or d.get("start"))
            if not start:
                continue
            avg = number(d.get("Avg", d.get("avg")))
            value = avg if avg is not None else number(d.get("qty", d.get("value")))
            if value is None:
                continue
            yield {
                "metric": name,
                "start_utc": start,
                "end_utc": to_utc(d.get("endDate") or d.get("end")),
                "value": value,
                "min": number(d.get("Min", d.get("min"))),
                "max": number(d.get("Max", d.get("max"))),
                "unit": unit,
                "source": d.get("source"),
                "origin": "auto_export",
                "imported_at_utc": now,
            }


def read_health_xml(fp, now):
    """Yield heart samples from the Health app's export.xml.

    The file can be several GB, so it is streamed record by record and each
    element is freed after use.
    """
    context = ET.iterparse(fp, events=("start", "end"))
    _, root = next(context)
    for event, elem in context:
        if event != "end" or elem.tag != "Record":
            continue
        metric = XML_TYPES.get(elem.get("type"))
        if metric:
            value = number(elem.get("value"))
            if value is not None:
                yield {
                    "metric": metric,
                    "start_utc": to_utc(elem.get("startDate")),
                    "end_utc": to_utc(elem.get("endDate")),
                    "value": value,
                    "min": None,
                    "max": None,
                    "unit": elem.get("unit"),
                    "source": elem.get("sourceName"),
                    "origin": "health_xml",
                    "imported_at_utc": now,
                }
        root.clear()  # drop finished records from memory


def samples_from_file(path, now):
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix == ".json":
        with open(path, encoding="utf-8-sig") as fp:
            yield from read_auto_export_json(fp, now)
    elif suffix == ".xml":
        with open(path, "rb") as fp:
            yield from read_health_xml(fp, now)
    elif suffix == ".zip":
        with zipfile.ZipFile(path) as z:
            names = [n for n in z.namelist() if n.lower().endswith(".xml") and "cda" not in n.lower()]
            # export.xml is the main file; export_cda.xml is a medical-records copy.
            main = [n for n in names if n.lower().endswith("export.xml")] or \
                sorted(names, key=lambda n: z.getinfo(n).file_size)[-1:]
            if not main:
                raise ValueError(f"No export.xml inside {path}")
            with z.open(main[0]) as fp:
                yield from read_health_xml(fp, now)
    else:
        raise ValueError(f"Don't know how to read {path.name} (expected .json, .xml or .zip)")


# ---------------------------------------------------------------- import

def ensure_schema(conn):
    conn.executescript(SCHEMA)
    conn.commit()


def import_file(conn, path, log, batch=5000):
    """Import one file. Returns (samples read, new samples stored)."""
    now = utc_now()
    before = conn.total_changes
    read = 0
    rows = []
    for s in samples_from_file(path, now):
        rows.append(s)
        read += 1
        if len(rows) >= batch:
            conn.executemany(INSERT, rows)
            rows.clear()
    if rows:
        conn.executemany(INSERT, rows)
    new = conn.total_changes - before
    st = Path(path).stat()
    conn.execute(
        "INSERT OR REPLACE INTO health_files VALUES (?, ?, ?, ?, ?)",
        (str(Path(path).resolve()), st.st_size, st.st_mtime, read, now),
    )
    conn.commit()
    log.info("%s: %d samples read, %d new", Path(path).name, read, new)
    return read, new


def load_env():
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")


def export_dir():
    load_env()
    configured = os.environ.get("HEALTH_EXPORT_DIR")
    if configured:
        return Path(os.path.expandvars(os.path.expanduser(configured)))
    return Path.home() / "iCloudDrive" / "Health Auto Export"


def scan_folder(conn, folder, log):
    """Import every new or changed .json/.zip/.xml file under folder."""
    if not folder.exists():
        if not getattr(scan_folder, "warned", False):  # say it once, not every 15 minutes
            log.info("Export folder not found: %s (fine if you use the Wi-Fi route)", folder)
            scan_folder.warned = True
        return 0
    known = {r["path"]: (r["size"], r["mtime"]) for r in conn.execute("SELECT * FROM health_files")}
    total_new = 0
    files = [p for p in folder.rglob("*") if p.suffix.lower() in (".json", ".zip", ".xml")]
    for path in sorted(files):
        st = path.stat()
        if known.get(str(path.resolve())) == (st.st_size, st.st_mtime):
            continue
        try:
            total_new += import_file(conn, path, log)[1]
        except Exception as e:  # one bad file (e.g. still syncing) must not stop the others
            log.warning("Could not import %s (%s); will retry next scan", path.name, e)
    return total_new


# ---------------------------------------------------------------- receiver

def lan_ip():
    """This computer's address on the local network (e.g. 192.168.1.23)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        try:
            sock.connect(("192.0.2.1", 80))  # no packet is sent; just picks the route
            return sock.getsockname()[0]
        except OSError:
            return "127.0.0.1"


def receive_port():
    load_env()
    return int(os.environ.get("HEALTH_PORT", "8771"))


class UploadHandler(BaseHTTPRequestHandler):
    """Accepts Health Auto Export's REST API uploads on /health.

    The token in the URL stops other devices on the network from adding
    data. Each upload is written to data/health_inbox/ first and then
    imported with the same code as the iCloud files.
    """
    log = None
    token = ""

    def _reply(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _allowed(self):
        url = urlparse(self.path)
        given = parse_qs(url.query).get("token", [""])[0] or self.headers.get("X-Token", "")
        return url.path.rstrip("/") == "/health" and (
            not self.token or secrets.compare_digest(given, self.token))

    def _read_body(self):
        if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
            parts, size = [], 0
            while True:
                n = int(self.rfile.readline().split(b";")[0].strip() or b"0", 16)
                if n == 0:
                    self.rfile.readline()
                    break
                size += n
                if size > MAX_UPLOAD:
                    raise ValueError("upload too big")
                parts.append(self.rfile.read(n))
                self.rfile.readline()
            body = b"".join(parts)
        else:
            n = int(self.headers.get("Content-Length", "0"))
            if n > MAX_UPLOAD:
                raise ValueError("upload too big")
            body = self.rfile.read(n)
        if self.headers.get("Content-Encoding", "").lower() == "gzip" or body[:2] == b"\x1f\x8b":
            body = gzip.decompress(body)
        return body

    def do_GET(self):  # open the URL in Safari to test the connection
        if not self._allowed():
            return self._reply(403, {"error": "wrong path or token"})
        self._reply(200, {"ok": True, "message": "Adaptive Music heart import is listening"})

    def do_POST(self):
        if not self._allowed():
            self.log.warning("Refused upload from %s (wrong path or token)", self.client_address[0])
            return self._reply(403, {"error": "wrong path or token"})
        try:
            body = self._read_body()
            json.loads(body)  # check it is JSON before saving
            INBOX.mkdir(parents=True, exist_ok=True)
            path = INBOX / (datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ") + ".json")
            path.write_bytes(body)
            conn = connect_db()  # one connection per request: sqlite objects stay in their thread
            try:
                read, new = import_file(conn, path, self.log)
            finally:
                conn.close()
            self._reply(200, {"ok": True, "samples": read, "new": new})
        except Exception as e:
            self.log.exception("Upload failed")
            self._reply(400, {"error": str(e)})

    def log_message(self, fmt, *args):  # route the default access log into our log file
        line = fmt % args
        if self.token:
            line = line.replace(self.token, "***")  # keep the token out of the log file
        self.log.info("%s %s", self.client_address[0], line)


def start_receiver(log):
    """Start the upload server in a background thread. Returns the URL or None."""
    load_env()
    UploadHandler.log = log
    UploadHandler.token = os.environ.get("HEALTH_TOKEN", "")
    if not UploadHandler.token:
        log.warning("HEALTH_TOKEN not set in .env: anyone on your network could upload data")
    port = receive_port()
    try:
        server = ThreadingHTTPServer(("0.0.0.0", port), UploadHandler)
    except OSError as e:
        log.error("Could not listen on port %s (%s); only the folder will be checked", port, e)
        return None
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://{lan_ip()}:{port}/health?token=..."
    log.info("Receiving Health Auto Export uploads at %s", url)
    return url


# ---------------------------------------------------------------- summary

def print_summary(conn):
    midnight = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    since = midnight.astimezone(timezone.utc).isoformat(timespec="milliseconds")
    r = conn.execute(
        "SELECT COUNT(*) n, MIN(bpm) lo, AVG(bpm) avg, MAX(bpm) hi FROM heart_rate WHERE at_utc >= ?",
        (since,),
    ).fetchone()
    last = conn.execute("SELECT MAX(at_utc) FROM heart_rate").fetchone()[0]
    total = conn.execute("SELECT COUNT(*) FROM heart_rate").fetchone()[0]
    if r["n"]:
        print(f"Heart rate today: {r['n']} samples, {r['lo']:.0f} to {r['hi']:.0f} bpm, average {r['avg']:.0f}")
    else:
        print("Heart rate today: no samples yet")
    if last:
        print(f"Latest sample: {parse_utc(last).astimezone():%Y-%m-%d %H:%M} local. {total} heart rate samples in total.")

    # How many of today's songs have heart rate while they played?
    has_events = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'").fetchone()
    if has_events:
        songs = conn.execute(
            "SELECT at_utc FROM events WHERE type='song_start' AND at_utc >= ?", (since,)).fetchall()
        covered = 0
        for s in songs:
            end = (parse_utc(s["at_utc"]) + timedelta(minutes=3)).isoformat(timespec="milliseconds")
            if conn.execute("SELECT 1 FROM heart_rate WHERE at_utc >= ? AND at_utc < ? LIMIT 1",
                            (s["at_utc"], end)).fetchone():
                covered += 1
        if songs:
            print(f"Songs started today with heart rate in their first 3 minutes: {covered} of {len(songs)}"
                  " (run events.py first for up-to-date songs)")


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("files", nargs="*", help="export.zip, export.xml or Health Auto Export .json files")
    ap.add_argument("--watch", action="store_true",
                    help=f"receive uploads and check the folder every {WATCH_MINUTES} minutes, forever")
    ap.add_argument("--url", action="store_true", help="print the URL to put in Health Auto Export")
    ap.add_argument("--summary", action="store_true", help="only print today's summary")
    args = ap.parse_args()

    log = setup_logging("heart_import")
    conn = connect_db()
    ensure_schema(conn)

    if args.url:
        load_env()
        token = os.environ.get("HEALTH_TOKEN", "")
        print(f"http://{lan_ip()}:{receive_port()}/health" + (f"?token={token}" if token else ""))
        return
    if args.summary:
        print_summary(conn)
        return
    if args.files:
        for f in args.files:
            import_file(conn, f, log)
        print_summary(conn)
        return

    folder = export_dir()
    if not args.watch:
        scan_folder(conn, folder, log)
        print_summary(conn)
        return

    start_receiver(log)
    log.info("Checking %s every %d minutes", folder, WATCH_MINUTES)
    while True:
        try:
            scan_folder(conn, folder, log)
        except Exception:
            log.exception("Scan failed; trying again next round")
        time.sleep(WATCH_MINUTES * 60)


if __name__ == "__main__":
    sys.exit(main())
