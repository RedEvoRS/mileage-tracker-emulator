#!/usr/bin/env python3
"""Compare every drive of tools/fault_year.py with what the board, the server and the viewer recorded.

Reads `work/year/<board>-<group>/` and `state/<board>-<group>/` and changes nothing there: the viewer
opens a temporary copy of the trips. A drive is flagged when it has no trip or more than one, when its
miles are off by 0.05 or more, or when the viewer shows other miles than the server stored. For each
drive it also lists the miles driven before the recording started and after it ended, and every gap in
the track with the road miles driven during it. Planned days and groups that have no result are flagged too.

    python3 tools/fault_review.py                  # every group of the default board name
    python3 tools/fault_review.py --group gps-a    # one group

Exit status: 0 when nothing is flagged, 1 when something is, 2 when the results can't be read.
"""

import argparse
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo

from fault_year import GROUPS, IGNITION_OFF
import year_sim
from year_sim import MI, ROOT

import scenario  # esp-emu/, which year_sim puts on the path
import viewer_sim
from web_ui import RouteSchedule

EDGE_S = 60           # a trip belongs to a drive it overlaps, give or take this much
DISTANCE_MI = 0.05    # flag a drive whose recorded miles are off by this much
GAP_S = 5             # list track gaps longer than this
FEET = 5280
EARTH_M = 6371000


def seconds(stamp):
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()


def load_trips(data):
    trips = []
    for folder in sorted(data.iterdir()) if data.is_dir() else ():
        if not (folder.is_dir() and scenario.MONTH_RE.fullmatch(folder.name)):
            continue
        for path in folder.glob("*.json"):
            info = json.loads(path.read_text(encoding="utf-8"))
            if not (info["start_time"] and info["end_time"]):  # the server found a track point without a time
                raise ValueError(f"trip {path.name} has no start or end time")
            trips.append({"id": info["trip_id"], "start": seconds(info["start_time"]), "end": seconds(info["end_time"]),
                          "mi": float(info["distance_miles"]), "sha": info.get("gpx_sha256"),
                          "gpx": path.with_name(info["gpx_file"])})
    return sorted(trips, key=lambda t: t["start"])


def viewer_miles(state, trips, tz, tracker_dir, server_python):
    """Miles by trip id in the viewer's CSV exports. A trip across New Year is split between two years."""
    zone = ZoneInfo(tz)
    years = sorted({str(datetime.fromtimestamp(t[k], zone).year) for t in trips for k in ("start", "end")})
    if not years:
        return {}
    with tempfile.TemporaryDirectory() as temp:
        copy = Path(temp)
        for folder in (state / "data").iterdir():
            if folder.is_dir() and scenario.MONTH_RE.fullmatch(folder.name):
                shutil.copytree(folder, copy / "data" / folder.name)
        report = viewer_sim.run_viewer_query(copy, tracker_dir, server_python, years, tz, timeout=180)
    miles = defaultdict(float)
    for year in years:
        parsed = viewer_sim.parse_year_csv(report["years"][year]["csv"])
        if parsed["unreadable"]:
            raise ValueError(f"the viewer can't read {parsed['unreadable']} item(s) in {year}")
        for row in parsed["trips"]:
            miles[row["trip_id"]] += float(row["distance_miles"])
    return miles


def track_points(path):
    """(time, latitude, longitude) of each timed point."""
    points = []
    for element in ET.parse(path).getroot().iter():
        if element.tag.endswith("trkpt"):
            stamp = next((child.text for child in element if child.tag.endswith("time")), None)
            if stamp:
                points.append((seconds(stamp.strip()), float(element.get("lat")), float(element.get("lon"))))
    return points


def straight_mi(a, b):
    lat1, lat2 = math.radians(a[1]), math.radians(b[1])
    h = (math.sin((lat2 - lat1) / 2) ** 2
         + math.cos(lat1) * math.cos(lat2) * math.sin(math.radians(b[2] - a[2]) / 2) ** 2)
    return 2 * EARTH_M * math.asin(math.sqrt(h)) / MI


def idle_seconds(session):
    """Emulated seconds from the last ignition-off to the power-off, or None if either is missing."""
    offs = [c[1] for c in session["commands"] if c[2] == IGNITION_OFF and c[1] is not None]
    return session["off_at"] - offs[-1] if offs and session.get("off_at") is not None else None


def review_drive(drive, session, route, trips, exports):
    """One true drive next to the trips recorded during it. `trips` have times in route seconds."""
    def road(at):
        return route.progress(at * 1000)["distance_m"] / MI

    row = {"note": session["note"], "dep_s": drive["dep_s"], "arr_s": drive["arr_s"], "route_mi": drive["mi"],
           "trips": [t["id"] for t in trips], "server_mi": sum(t["mi"] for t in trips),
           "firmware_mi": None if not trips or any(t["firmware"] is None for t in trips) else
           sum(t["firmware"] for t in trips),
           "viewer_mi": None if exports is None else sum(exports.get(t["id"], 0.0) for t in trips),
           "recorded_mi": 0.0, "missed_before_mi": 0.0, "missed_after_mi": 0.0, "gaps": [], "flags": []}
    if trips:
        row["recorded_mi"] = sum(road(t["end"]) - road(t["start"]) for t in trips)
        row["missed_before_mi"] = max(0.0, road(trips[0]["start"]) - road(drive["dep_s"]))
        row["missed_after_mi"] = max(0.0, road(drive["arr_s"]) - road(trips[-1]["end"]))
        for trip in trips:
            points = track_points(trip["gpx"])
            for a, b in zip(points, points[1:], strict=False):
                if b[0] - a[0] > GAP_S:
                    at = a[0] - trip["base"]
                    row["gaps"].append({"at_s": at, "seconds": b[0] - a[0], "straight_mi": straight_mi(a, b),
                                        "road_mi": road(at + b[0] - a[0]) - road(at)})
    if len(trips) != 1:
        row["flags"].append("no trip" if not trips else f"{len(trips)} trips")
    if trips and abs(row["server_mi"] - drive["mi"]) >= DISTANCE_MI:
        row["flags"].append("miles")
    if row["viewer_mi"] is not None and abs(row["viewer_mi"] - row["server_mi"]) > 0.0015:
        row["flags"].append("viewer")
    return row


def review_board(board, planned, *, root=ROOT, viewer=None):
    """Every saved drive of one board. `planned` has the dates it should have driven.

    `viewer` is (tracker_dir, server_python), or None to skip the viewer.
    """
    work, state = root / "work/year" / board, root / "state" / board
    tz = json.loads((work / "settings.json").read_text(encoding="utf-8"))["display_tz"]
    trips = load_trips(state / "data")
    exports = viewer_miles(state, trips, tz, *viewer) if viewer else None
    result = {"board": board, "tz": tz, "sessions": [], "problems": [], "trips": len(trips)}
    used = set()
    days = year_sim.load_records(work)
    done = {day["date"] for day in days}
    result["problems"] += [f"{date}: not driven yet" for date in planned if date not in done]
    for day in days:
        if "skipped" in day:
            result["problems"].append(f"{day['date']}: skipped, {day['skipped']}")
            continue
        route = RouteSchedule.from_file(work / "routes" / f"{day['date']}.route")
        result["problems"] += [f"{day['date']}: {a}" for a in day["anomalies"]]
        for session, (on, off) in zip(day["sessions"], day["windows"], strict=True):
            entry = {"date": day["date"], "window": session["drive"], "note": session["note"],
                     "uploads": session["uploaded"], "failures": session["failures"], "errors": session["errors"],
                     "power_offs": session["power_offs"], "idle_s": idle_seconds(session), "drives": [],
                     "base": None, "marks": session["marks"]}
            result["sessions"].append(entry)
            if not session.get("route_start_ns"):
                result["problems"].append(f"{day['date']} #{session['drive']}: no route clock, so not compared")
                continue
            base = entry["base"] = session["route_start_ns"] / 1e9
            true = [d for d in day["drives"] if on <= d["dep_s"] < off]
            matches = [[k for k, t in enumerate(trips)
                        if t["start"] - base < d["arr_s"] + EDGE_S and t["end"] - base > d["dep_s"] - EDGE_S]
                       for d in true]
            here = sorted({k for match in matches for k in match})
            used |= set(here)
            # The firmware prints no trip id, so its miles are matched in order, and only if the counts agree.
            known = session["firmware"] if len(session["firmware"]) == len(here) else [None] * len(here)
            firmware = dict(zip(here, known, strict=True))
            for d, match in zip(true, matches, strict=True):
                near = [trips[k] | {"start": trips[k]["start"] - base, "end": trips[k]["end"] - base,
                                    "base": base, "firmware": firmware[k]} for k in match]
                entry["drives"].append(review_drive(d, session, route, near, exports))
    result["extra"] = [t["id"] for k, t in enumerate(trips) if k not in used]
    result["duplicates"] = len(trips) - len({t["sha"] or t["id"] for t in trips})
    return result


def flagged(result):
    return bool(result["problems"] or result["extra"] or result["duplicates"]
                or any(s["errors"] or s["power_offs"] == 0 or any(d["flags"] for d in s["drives"])
                       for s in result["sessions"]))


def warning_events(state):
    """Each warning and error the server received, in order, with the boot's number and time since start."""
    path = state / "data/diagnostics/events.db"
    if not path.is_file():
        return []
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5)) as db:
        rows = db.execute("SELECT code, severity, boot_id, canonical_json FROM events "
                          "ORDER BY received_at, sequence").fetchall()
    events = [(code, severity, boot, json.loads(text)) for code, severity, boot, text in rows]
    order = {}
    for code, _severity, boot, event in events:
        if code == 1000:  # the boot event carries the board's boot count
            order[boot] = (event.get("context") or {}).get("boot_counter", event.get("boot_counter"))
    return [f"E{code} {severity} {event.get('transition')}, boot {order.get(boot) or '?'} at "
            f"{(event.get('uptime_ms') or 0) / 1000:.0f} s {json.dumps(event.get('context') or {})}"
            for code, severity, boot, event in events if severity != "info"]


def format_board(result, events):
    zone = ZoneInfo(result["tz"])
    drives = [d for s in result["sessions"] for d in s["drives"]]
    lines = [f"\n===== {result['board']}: {len(drives)} drives, {result['trips']} trips on the server"]

    def feet(value, reference):
        return "?" if value is None else f"{(value - reference) * FEET:+.0f} ft"

    def clock(entry, at):
        return f"{datetime.fromtimestamp(entry['base'] + at, timezone.utc).astimezone(zone):%m-%d %H:%M:%S}"

    for s in result["sessions"]:
        idle = "?" if s["idle_s"] is None else f"{s['idle_s']:.0f} s"
        lines.append(f"  {s['date']} #{s['window']} {s['note']}")
        lines.append(f"     {s['uploads']} uploaded, failed tries {s['failures'] or 0}, powered off {s['power_offs']}x, "
                     f"the last {idle} after ignition off")
        lines += [f"     firmware error: {text}" for text in s["errors"]]
        for d in s["drives"]:
            lines.append(f"     {clock(s, d['dep_s'])} to {clock(s, d['arr_s'])} {d['route_mi']:.2f} mi | server "
                         f"{feet(d['server_mi'], d['route_mi'])}, firmware {feet(d['firmware_mi'], d['route_mi'])}"
                         + (f"   <<<< {', '.join(d['flags'])}" if d["flags"] else ""))
            if d["trips"]:
                lines.append(f"        {' '.join(d['trips'])}: {d['recorded_mi']:.2f} mi driven while recording, "
                             f"{d['missed_before_mi']:.2f} before, {d['missed_after_mi']:.2f} after")
            lines += [f"        gap at {g['at_s']:.0f} s for {g['seconds']:.0f} s: {g['road_mi']:.2f} mi of road, "
                      f"{g['straight_mi']:.2f} mi straight" for g in d["gaps"]]
    lines += [f"  PROBLEM {text}" for text in result["problems"]]
    lines.append(f"  trips outside every drive: {', '.join(result['extra']) or 'none'}; "
                 f"duplicate tracks: {result['duplicates']}")
    rtc = Counter(re.sub(r"\d{4}-\d\d-\d\dT[\d:]+Z|[\d.]+", "N", text)
                  for s in result["sessions"] for _at, text in s["marks"] if text.startswith("RTC: "))
    lines += [f"  {count}x {text}" for text, count in rtc.items()]
    lines += [f"  {text}" for text in events]
    return lines


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--board", default="faults", help="Board name prefix given to fault_year.py")
    parser.add_argument("--group", action="append", choices=list(GROUPS), help="Only this group; repeatable")
    parser.add_argument("--root", type=Path, default=ROOT, help="Checkout containing work/year and state")
    parser.add_argument("--tracker-dir", type=Path,
                        default=os.environ.get("TRACKER_DIR", ROOT.parent / "esp32-gps-mileage-tracker"))
    parser.add_argument("--server-python", type=Path,
                        default=os.environ.get("SERVER_PYTHON", Path.home() / "venv-mileage/bin/python"))
    parser.add_argument("--no-viewer", action="store_true", help="Skip the viewer check")
    args = parser.parse_args(argv)
    planned = {f"{args.board}-{name}": [local[:10] for local, _drives in GROUPS[name]]
               for name in dict.fromkeys(args.group or GROUPS)}
    boards = [b for b in planned if (args.root / "work/year" / b / "days.jsonl").exists()]
    if not boards:
        parser.error(f"no results for {args.board}: run tools/fault_year.py first")
    viewer = None if args.no_viewer else (args.tracker_dir, args.server_python)
    results = []
    try:
        for board in boards:
            result = review_board(board, planned[board], root=args.root, viewer=viewer)
            results.append(result)
            print("\n".join(format_board(result, warning_events(args.root / "state" / board))), flush=True)
    except SystemExit as exc:  # a damaged days.jsonl; the message names the line
        parser.error(str(exc))
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, ET.ParseError, sqlite3.Error,
            subprocess.TimeoutExpired) as exc:
        parser.error(f"{board}: {type(exc).__name__}: {exc}")
    sessions = [s for r in results for s in r["sessions"]]
    drives = [d for s in sessions for d in s["drives"]]
    found = year_sim.merge_diagnostics({b: year_sim.read_diagnostics(args.root / "state" / b) for b in boards})
    print("\n" + "\n".join(year_sim.format_diagnostics(found, len(sessions))))
    print(f"\n{len(drives)} drives, {sum(d['route_mi'] for d in drives):.2f} mi; server "
          f"{sum(d['server_mi'] for d in drives):.2f} mi; {sum(bool(d['flags']) for d in drives)} drives flagged")
    missing = [b for b in planned if b not in boards]
    if missing:
        print(f"PROBLEM no results for {', '.join(missing)}")
    if any(why.startswith("can't read") for why in found["problems"].values()):
        return 2  # part of a diagnostics database is damaged; the report above says so
    return int(bool(missing) or any(map(flagged, results)))


if __name__ == "__main__":
    raise SystemExit(main())
