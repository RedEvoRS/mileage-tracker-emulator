#!/usr/bin/env python3
"""Throwaway mileage-viewer helpers, validators and scenario check logic.

Stdlib only; the tracker's server/mileage-viewer runs read-only in a subprocess
under the server venv with MAP_TILE_URL=none and state under state/<board>/viewer/.
"""

import csv
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
import io
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
START_UTC_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z")
ISO_OFFSET_RE = re.compile(r"[+-]\d{2}:\d{2}")
DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
EXPORT_TIME_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})")
NEW_YEAR_HEADING_RE = re.compile(r'<h2\s+id="new-year-heading">\s*Drives crossing New Year \((\d+)\)\s*</h2>')
REQUIRED_CSV_COLUMNS = frozenset({"trip_id", "distance_miles", "row_type", "trip_distance_miles", "gpx_file"})

_VIEWER_SETUP = """
import json, os, sys
from pathlib import Path
c = json.load(sys.stdin)
from werkzeug.security import generate_password_hash
settings_path = Path(c['settings'])
settings_path.parent.mkdir(parents=True, exist_ok=True)
os.environ.update(
    INGEST_DATA_ROOT=c['data'], VIEWER_DB_PATH=c['db'], DISPLAY_TZ=c['display_tz'],
    VIEWER_USERNAME=c['username'], VIEWER_PASSWORD_HASH=generate_password_hash(c['password']),
    VIEWER_SECRET_KEY=c['secret_key'], MAP_TILE_URL='none', MAP_TILE_ATTRIBUTION='',
    VIEWER_GEOCODER_URL='', VIEWER_GEOCODER_AUTO_LOOKUP='false',
    VIEWER_COOKIE_SECURE='', VIEWER_TRUSTED_PROXIES='',
)
for p in (c['server_root'], c['viewer_dir']):
    if p not in sys.path: sys.path.insert(0, p)
import common.retention
common.retention.SETTINGS_PATH = settings_path
"""

VIEWER_SERVER = _VIEWER_SETUP + """
import app
app.app.run(host='127.0.0.1', port=c['port'], debug=False, threaded=True, use_reloader=False)
"""

VIEWER_CHECK = """
import sys
_out, sys.stdout = sys.stdout, sys.stderr
""" + _VIEWER_SETUP + """
sys.path.insert(0, c['emu_dir'])
import viewer_sim, app
client = app.app.test_client()
def _must(ok, msg):
    if not ok: raise RuntimeError(msg)
_must(client.get('/health').status_code == 200, '/health failed')
lp = client.get('/login')
_must(lp.status_code == 200, f'GET /login -> {lp.status_code}')
csrf = viewer_sim.extract_csrf_token(lp.get_data(as_text=True))
resp = client.post('/login', data={'csrf_token': csrf, 'username': c['username'], 'password': c['password']})
_must(resp.status_code == 302 and '/login' not in (resp.headers.get('Location') or ''), f'POST /login -> {resp.status_code}')
_must(client.get('/').status_code == 200, 'GET / failed after login')
years = {}
for year in c['years']:
    ec, rv = client.get(f'/export.csv?year={year}'), client.get(f'/admin/year/{year}')
    _must(ec.status_code == 200, f'/export.csv?year={year} -> {ec.status_code}')
    _must(rv.status_code == 200, f'/admin/year/{year} -> {rv.status_code}')
    years[str(year)] = {'csv': ec.get_data(as_text=True), 'review_html': rv.get_data(as_text=True)}
_out.write(json.dumps({'display_tz': app.DISPLAY_TZ_NAME, 'years': years}) + '\\n')
_out.flush()
"""


def parse_start_utc(value: str) -> int:
    """Parse an ISO-8601 UTC timestamp ending in 'Z' to exact integer nanoseconds."""
    if not isinstance(value, str) or not START_UTC_RE.fullmatch(value):
        raise ValueError(f"invalid UTC timestamp {value!r}: use ISO-8601 with trailing Z, e.g. 2025-12-31T23:45:00Z")
    try:
        dt = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as exc:
        raise ValueError(f"invalid UTC timestamp {value!r}: {exc}") from None
    if not (2000 <= dt.year <= 2099):
        raise ValueError(f"UTC timestamp {value!r} must be in years 2000..2099")
    delta = dt - EPOCH
    return ((delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds) * 1_000


def validate_display_tz(value: str) -> str:
    """Validate an IANA timezone name using zoneinfo."""
    if (not isinstance(value, str) or not value or value != value.strip()
            or "\\" in value or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)):
        raise ValueError(f"invalid IANA timezone {value!r}")
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        raise ValueError(f"invalid IANA timezone {value!r}") from None
    return value


def generate_credentials(*, display_tz: str = "UTC", url: str = "") -> dict[str, str]:
    creds = {"username": "emu-admin", "password": secrets.token_urlsafe(18),
             "secret_key": secrets.token_hex(32), "display_tz": display_tz}
    if url:
        creds["url"] = url
    return creds


def load_or_create_credentials(state_dir: Path, *, url: str = "", display_tz: str = "UTC") -> tuple[dict[str, str], Path]:
    """Load or create throwaway viewer credentials under state/<board>/viewer/login.json."""
    path = Path(state_dir) / "viewer/login.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    creds = None
    if path.is_file():
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
            if (isinstance(saved, dict) and isinstance(saved.get("username"), str) and saved["username"].strip()
                    and isinstance(saved.get("password"), str) and len(saved["password"]) >= 8
                    and isinstance(saved.get("secret_key"), str) and len(saved["secret_key"]) >= 32):
                creds = {k: saved[k] for k in ("username", "password", "secret_key")} | {"display_tz": display_tz}
        except (OSError, ValueError):
            creds = None
    creds = creds or generate_credentials(display_tz=display_tz)
    if url:
        creds["url"] = url
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(creds, indent=2) + "\n", encoding="utf-8")
    if os.name != "nt":
        os.chmod(tmp, 0o600)
    tmp.replace(path)
    return creds, path


def viewer_payload(tracker_dir: Path, data_dir: Path, state_dir: Path, display_tz: str,
                   creds: dict[str, str], *, port: int = 0, years: list[str] | None = None) -> dict[str, object]:
    """Build stdin JSON config for the throwaway viewer subprocess."""
    tracker_dir = Path(tracker_dir)
    viewer_dir = tracker_dir / "server/mileage-viewer"
    if not (viewer_dir / "app.py").is_file():
        raise RuntimeError(f"Tracker viewer not found at {viewer_dir / 'app.py'}")
    viewer_state = Path(state_dir) / "viewer"
    payload: dict[str, object] = {
        "emu_dir": str(Path(__file__).resolve().parent), "server_root": str(tracker_dir / "server"),
        "viewer_dir": str(viewer_dir), "data": str(data_dir),
        "db": str(viewer_state / "annotations.db"), "settings": str(viewer_state / "settings/diagnostics.json"),
        "display_tz": validate_display_tz(display_tz), "username": creds["username"],
        "password": creds["password"], "secret_key": creds["secret_key"], "port": int(port),
    }
    if years is not None:
        payload["years"] = [str(y) for y in years]
    return payload


def extract_csrf_token(html_text: str) -> str:
    """Extract the hidden csrf_token input value from a viewer HTML form."""
    token = ""

    class _Parser(HTMLParser):
        def handle_starttag(self, tag, attrs):
            nonlocal token
            if tag == "input" and not token:
                data = dict(attrs)
                if data.get("name") == "csrf_token" and data.get("value"):
                    token = data["value"]

    _Parser().feed(html_text)
    if not token:
        raise ValueError("CSRF token not found in viewer HTML")
    return token


def _decimal(value: str, label: str) -> Decimal:
    try:
        dec = Decimal(str(value).strip())
    except InvalidOperation:
        raise ValueError(f"invalid decimal for {label}: {value!r}") from None
    if not dec.is_finite():
        raise ValueError(f"non-finite decimal for {label}: {value!r}")
    return dec


def parse_year_csv(csv_text: str) -> dict[str, object]:
    """Parse one year's /export.csv output into trip rows, totals and unreadable count."""
    reader = csv.DictReader(io.StringIO(csv_text))
    missing = sorted(REQUIRED_CSV_COLUMNS - set(reader.fieldnames or ()))
    if missing:
        raise ValueError(f"viewer CSV missing column(s): {', '.join(missing)}")
    trips, total_all, unreadable = [], None, 0
    for row in reader:
        kind = (row.get("row_type") or "").strip()
        if kind == "trip":
            raw_total = (row.get("trip_distance_miles") or "").strip()
            raw_dur = (row.get("duration_minutes") or "").strip()
            trips.append({
                "trip_id": (row.get("trip_id") or "").strip(),
                "gpx_file": (row.get("gpx_file") or "").strip(),
                "distance_miles": _decimal(row.get("distance_miles", ""), "distance_miles"),
                "trip_distance_miles": _decimal(raw_total, "trip_distance_miles") if raw_total else None,
                "date": (row.get("date") or "").strip(),
                "start_time": (row.get("start_time") or "").strip(),
                "end_time": (row.get("end_time") or "").strip(),
                "duration_minutes": _decimal(raw_dur, "duration_minutes") if raw_dur else None,
                "timing_status": (row.get("timing_status") or "").strip(),
            })
        elif kind == "total" and (row.get("category") or "").strip() == "all":
            total_all = _decimal(row.get("distance_miles", ""), "total all distance_miles")
        elif kind in ("unreadable", "folder_warning", "folder_error"):
            unreadable += 1
    if total_all is None:
        raise ValueError("viewer CSV missing row_type=total, category=all row")
    return {"trips": trips, "total_all": total_all, "unreadable": unreadable}


def parse_year_review_splits(html_text: str) -> int:
    """Parse 'Drives crossing New Year (N)' count from /admin/year/<YYYY>."""
    if match := NEW_YEAR_HEADING_RE.search(html_text):
        return int(match.group(1))
    if 'id="new-year-heading"' in html_text:
        raise ValueError("unexpected format for new-year-heading on year review page")
    return 0


def run_viewer_query(state_dir: Path, tracker_dir: Path, server_python: Path,
                     years: list[str], display_tz: str, *, timeout: float = 30.0) -> dict[str, object]:
    """Drive the real viewer app in a subprocess (Flask test client + login/CSRF)."""
    payload = viewer_payload(tracker_dir, Path(state_dir) / "data", state_dir, display_tz,
                             generate_credentials(display_tz=display_tz), years=years)
    proc = subprocess.run([str(server_python), "-B", "-c", VIEWER_CHECK], input=json.dumps(payload),
                          text=True, capture_output=True, timeout=timeout, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"viewer check subprocess failed: {(proc.stderr or proc.stdout or proc.returncode)}")
    try:
        return json.loads(proc.stdout)
    except ValueError as exc:
        raise RuntimeError(f"viewer check returned invalid JSON: {exc}") from None


def parse_export_time(raw: object) -> datetime | None:
    """A complete, offset-carrying export timestamp (viewer `start_time`/`end_time`), else None."""
    text = str(raw or "").strip()
    if not EXPORT_TIME_RE.fullmatch(text):
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.utcoffset() is not None else None


def format_offset(dt: datetime) -> str:
    minutes = int(dt.utcoffset().total_seconds() // 60)
    sign = "-" if minutes < 0 else "+"
    return f"{sign}{abs(minutes) // 60:02d}:{abs(minutes) % 60:02d}"


def trip_order_key(row: dict[str, object]) -> tuple:
    """Ascending start instant in UTC (not the local text); untimed rows last; trip_id breaks ties."""
    start = parse_export_time(row.get("start_time"))
    if start is None:
        return (1, EPOCH, str(row.get("trip_id") or ""))
    return (0, start.astimezone(timezone.utc), str(row.get("trip_id") or ""))


def evaluate_viewer_report(report: dict[str, object], step: dict[str, object]) -> None:
    """Validate a viewer query report against a scenario viewer check step."""
    raw_years = report.get("years")
    if not isinstance(raw_years, dict):
        raise ValueError("viewer report missing 'years' mapping")
    year_miles = step.get("year_miles") or {}
    splits_by_year, trips_by_year = {}, {}
    for year_str, (lo, hi) in sorted(year_miles.items()):
        if year_str not in raw_years:
            raise ValueError(f"viewer report missing year {year_str}")
        entry = raw_years[year_str]
        csv_data = parse_year_csv(str(entry.get("csv", "")))
        if csv_data["unreadable"]:
            raise ValueError(f"year {year_str} CSV reported {csv_data['unreadable']} unreadable/warning row(s)")
        by_id = {}
        for trip in csv_data["trips"]:
            tid = str(trip["trip_id"])
            if not tid or tid in by_id:
                raise ValueError(f"year {year_str} CSV has missing or duplicate trip_id {tid!r}")
            by_id[tid] = trip
        sum_miles = sum((t["distance_miles"] for t in csv_data["trips"]), Decimal("0"))
        if sum_miles != csv_data["total_all"]:
            raise ValueError(f"year {year_str} CSV trip sum {sum_miles} != total(all) {csv_data['total_all']}")
        if not (Decimal(str(lo)) <= sum_miles <= Decimal(str(hi))):
            raise ValueError(f"year {year_str} miles {sum_miles} outside [{lo}, {hi}]")
        trips_by_year[year_str] = by_id
        splits_by_year[year_str] = parse_year_review_splits(str(entry.get("review_html", "")))

    ordered = sorted(year_miles)
    common = set.intersection(*(set(trips_by_year[y]) for y in ordered)) if len(ordered) >= 2 else set()
    if "shared_trips" in step and len(common) != int(step["shared_trips"]):
        raise ValueError(f"expected {step['shared_trips']} shared trip(s) across {ordered}, found {len(common)}")
    if step.get("shares_match_total"):
        if not common:
            raise ValueError(f"shares_match_total requires at least one shared trip across {ordered}")
        for tid in sorted(common):
            rows = [trips_by_year[y][tid] for y in ordered]
            if len({r["gpx_file"] for r in rows}) != 1:
                raise ValueError(f"trip {tid!r} has mismatched gpx_file across years")
            totals = [r["trip_distance_miles"] for r in rows]
            if any(t is None for t in totals) or len(set(totals)) != 1:
                raise ValueError(f"trip {tid!r} missing or disagreeing trip_distance_miles: {totals}")
            share_sum = sum((r["distance_miles"] for r in rows), Decimal("0"))
            if share_sum != totals[0]:
                raise ValueError(f"trip {tid!r} shares sum to {share_sum}, expected trip_distance_miles={totals[0]}")
    if "new_year_splits" in step:
        want = step["new_year_splits"]
        targets = {str(y): int(n) for y, n in want.items()} if isinstance(want, dict) else {y: int(want) for y in ordered}
        for year_str, expected in sorted(targets.items()):
            if splits_by_year.get(year_str) != expected:
                raise ValueError(f"year {year_str} review shows {splits_by_year.get(year_str)} New Year split(s), expected {expected}")
    for rule in step.get("trip_rows") or ():
        year_str = str(rule["year"])
        if year_str not in trips_by_year:
            raise ValueError(f"trip_rows year {year_str} not present in viewer report")
        rows = sorted(trips_by_year[year_str].values(), key=trip_order_key)
        idx = int(rule.get("index", 0))
        if not 0 <= idx < len(rows):
            raise ValueError(f"year {year_str} trip_rows index {idx} out of range (found {len(rows)} trip(s))")
        row = rows[idx]
        for field, date_key, off_key in (("start_time", "start_date", "start_offset"),
                                         ("end_time", "end_date", "end_offset")):
            if date_key not in rule and off_key not in rule:
                continue
            raw_ts = str(row.get(field) or "")
            local = parse_export_time(raw_ts)
            if local is None:
                raise ValueError(f"year {year_str} trip[{idx}] {field} {raw_ts!r} is not a complete timestamp with a UTC offset")
            if date_key in rule and local.date().isoformat() != rule[date_key]:
                raise ValueError(f"year {year_str} trip[{idx}] {field} date {local.date().isoformat()!r} != {rule[date_key]!r} ({raw_ts!r})")
            if off_key in rule and format_offset(local) != rule[off_key]:
                raise ValueError(f"year {year_str} trip[{idx}] {field} offset {format_offset(local)!r} != {rule[off_key]!r} ({raw_ts!r})")
        if "duration_minutes" in rule:
            lo, hi = rule["duration_minutes"]
            got_dur = row.get("duration_minutes")
            if got_dur is None or not (Decimal(str(lo)) <= got_dur <= Decimal(str(hi))):
                raise ValueError(f"year {year_str} trip[{idx}] duration_minutes {got_dur!r} outside [{lo}, {hi}]")
        if "timing_status" in rule and row.get("timing_status") != rule["timing_status"]:
            raise ValueError(f"year {year_str} trip[{idx}] timing_status {row.get('timing_status')!r} != {rule['timing_status']!r}")
        if "date_contains" in rule and rule["date_contains"] not in str(row.get("date") or ""):
            raise ValueError(f"year {year_str} trip[{idx}] date {row.get('date')!r} does not contain {rule['date_contains']!r}")
