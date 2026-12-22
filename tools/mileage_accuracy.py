#!/usr/bin/env python3
"""Reconcile completed year-simulation drives without touching a running board."""

import argparse
from collections import defaultdict
import csv
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "esp-emu"))
import scenario  # noqa: E402
import viewer_sim  # noqa: E402
from web_ui import MILES_TO_M, RouteSchedule  # noqa: E402

ROUTE = re.compile(r"\[gps\] C\+\+ GPS: route=(\d{4}-\d\d-\d\d)\.route,")
CLOCK = re.compile(r'\[control\] ok (\{"elapsed_ms":[^\n]+\})')
FINAL = re.compile(r"\[serial\] Trip finalized: /trips/(t\d+\.gpx) \(([\d.]+) mi\)")
BOARD = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
SOURCES = ("firmware", "server", "export")


@dataclass
class Drive:
    start_ms: int
    end_ms: int
    miles: float


def drives(path, expected):
    """Use the rounded distances sent to the GPS, including arcs and traffic stops."""
    text = path.read_text(encoding="utf-8")
    commands = [s.strip() for s in text.splitlines()
                if s.split("#", 1)[0].strip() and s.split()[0].lower() not in ("origin", "sky")]
    schedule = RouteSchedule.parse(path.name, text)
    # The year driver labels ignition parks. Unlabelled parks are red lights.
    stops = [i for i, (cmd, leg) in enumerate(zip(commands, schedule.legs, strict=True))
             if leg[0] == "park" and "#" in cmd]
    if expected < 1 or len(stops) != expected + 1 or stops[0] != 0 or stops[-1] != len(commands) - 1:
        raise ValueError(f"{path.name}: ignition parks disagree with day record")
    result = []
    for left, right in zip(stops[:-1], stops[1:], strict=True):
        first, last = schedule.legs[left + 1], schedule.legs[right]
        miles = (last[2] - first[2]) / MILES_TO_M
        if not math.isfinite(miles) or miles <= 0:
            raise ValueError(f"{path.name}: invalid drive length")
        result.append(Drive(first[1], last[1], miles))
    return result


def sessions(state, plans):
    """A boot log contains both the route clock and that boot's finalizations."""
    by_day = defaultdict(list)
    for path in sorted((state / "logs").glob("*.log")):
        text = path.read_text(encoding="utf-8", errors="replace")
        route = ROUTE.search(text)
        if not route or route[1] not in plans:
            continue
        sample = CLOCK.search(text)
        if not sample:
            continue
        tick = json.loads(sample[1])
        # GPS status rounds the day's distance to the nearest tenth of a meter.
        meters = sum(d.miles for d in plans[route[1]]) * MILES_TO_M
        if not math.isclose(tick["distance_m"], meters, abs_tol=0.051):
            raise ValueError(f"{route[1]}: saved route disagrees with GPS log")
        elapsed = tick["elapsed_ms"]
        origin = datetime.fromisoformat(tick["world_utc"]) - timedelta(milliseconds=elapsed)
        by_day[route[1]].append((origin, elapsed, FINAL.findall(text)))
    return by_day


def snapshot(state, days, tz, dest):
    """Copy only completed days into a private throwaway viewer state."""
    trips = defaultdict(list)
    data = state / "data"
    (dest / "data").mkdir(parents=True)
    if not data.is_dir():
        return trips
    for folder in sorted(data.iterdir()):
        if not folder.is_dir() or not scenario.MONTH_RE.fullmatch(folder.name):
            continue
        for gpx in folder.glob("*.gpx"):
            if not gpx.with_suffix(".json").exists():
                # A running ingest can be between writing a GPX and its summary.
                stamp = datetime.strptime(gpx.stem[:19], "%Y-%m-%dT%H-%M-%S").replace(tzinfo=timezone.utc)
                if stamp.astimezone(tz).date().isoformat() in days:
                    raise ValueError("GPX on a completed day has no ingest summary")
        for path in sorted(folder.glob("*.json")):
            info = json.loads(path.read_text(encoding="utf-8"))
            start = datetime.fromisoformat(info["start_time"].replace("Z", "+00:00"))
            if start.tzinfo is None:
                raise ValueError("ingest start time has no timezone")
            day = start.astimezone(tz).date().isoformat()
            if day not in days:
                continue
            mi = float(info["distance_miles"])
            if (not math.isfinite(mi) or mi < 0 or info["trip_id"] != path.stem
                    or not re.fullmatch(r"\d[\w.-]+", path.stem)):
                raise ValueError(f"{day}: inconsistent ingest summary")
            target = dest / "data" / folder.name / path.name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
            gpx = target.with_suffix(".gpx")
            if path.with_suffix(".gpx").is_file():
                shutil.copyfile(path.with_suffix(".gpx"), gpx)
            trips[day].append((start, mi, gpx))
    return trips


def viewer_miles(dest, args, days, tz):
    years = sorted({d[:4] for d in days})
    try:
        report = viewer_sim.run_viewer_query(dest, args.tracker_dir, args.server_python, years, str(tz),
                                             timeout=180)
    except (RuntimeError, subprocess.TimeoutExpired):
        raise ValueError("viewer query failed, check --tracker-dir and --server-python") from None
    result = {}
    for year in years:
        parsed = viewer_sim.parse_year_csv(report["years"][year]["csv"])
        if parsed["unreadable"] or sum(t["distance_miles"] for t in parsed["trips"]) != parsed["total_all"]:
            raise ValueError(f"{year}: unreadable viewer rows or inconsistent CSV total")
        for trip in parsed["trips"]:
            tid = trip["trip_id"]
            if not tid or tid in result:
                raise ValueError(f"{year}: missing or duplicate viewer trip ID")
            result[tid] = float(trip["distance_miles"])
    return result


def gap_seconds(path):
    try:
        times = scenario._gpx_trackpoint_times(path)
    except (OSError, ValueError, ET.ParseError):
        return None
    gaps = [(b - a).total_seconds() for a, b in zip(times[:-1], times[1:], strict=True)]
    return max(gaps) if gaps and min(gaps) > 0 else None


def day_rows(board, day, plan, logs, trips, exports):
    if not logs:
        raise ValueError(f"{board} {day}: no route clock in saved logs")
    origin = logs[0][0]
    firmware = defaultdict(list)
    for anchor, elapsed, final in logs:
        if abs((anchor - origin).total_seconds()) > 0.01:
            raise ValueError(f"{board} {day}: conflicting route clocks")
        # Setup occurs in the lead-in park or just after departure.
        index = next((i for i, d in enumerate(plan) if elapsed <= d.end_ms), None)
        if index is None:
            raise ValueError(f"{board} {day}: session outside route")
        firmware[index].extend(final)

    found = defaultdict(list)
    for start, mi, gpx in trips:
        ms = (start - origin).total_seconds() * 1000
        # Allow the whole-second precision of the GPS timestamp.
        index = next((i for i, d in enumerate(plan) if d.start_ms - 1000 <= ms <= d.end_ms + 1000), None)
        found[index].append((mi, gpx))

    def row(index, status, trip=None):
        issues = []
        drive = plan[index] if index is not None else None
        fw = firmware[index] if drive else []
        if drive and len(fw) != 1:
            issues.append("missing_firmware" if not fw else "multiple_finalizations")
        fw_mi = float(fw[0][1]) if len(fw) == 1 else None
        server_mi = export_mi = gap = None
        tid = ""
        if trip:
            server_mi, gpx = trip
            tid = gpx.stem
            gap = gap_seconds(gpx)
            if gap is None:
                issues.append("invalid_track")
            if exports is not None:
                export_mi = exports.pop(tid, None)
                if export_mi is None:
                    issues.append("missing_export")
                elif export_mi != server_mi:
                    issues.append("export_mismatch")
        values = dict(board=board, date=day, drive=index + 1 if drive else None, status=status,
                      firmware_file=fw[0][0] if len(fw) == 1 else "", trip_id=tid,
                      route_mi=round(drive.miles, 9) if drive else None, firmware_mi=fw_mi,
                      server_mi=server_mi, export_mi=export_mi, max_gap_s=gap, issues=" ".join(issues))
        for source in SOURCES:
            value = values[source + "_mi"]
            diff = value - drive.miles if drive and value is not None else None
            values[source + "_error_mi"] = round(diff, 9) if diff is not None else None
            values[source + "_error_pct"] = round(100 * diff / drive.miles, 6) if diff is not None else None
        return values

    for i in range(len(plan)):
        matches = found[i]
        if len(matches) == 1:
            yield row(i, "matched", matches[0])
        elif not matches:
            yield row(i, "missing")
        else:
            # No defensible way to pick the "right" recording in a split window.
            yield row(i, "ambiguous")
            for trip in matches:
                candidate = row(None, "candidate", trip)
                candidate["drive"] = i + 1
                yield candidate
    for trip in found[None]:
        yield row(None, "extra", trip)


def board_rows(args, board):
    if not BOARD.fullmatch(board):
        raise ValueError("invalid board name")
    work = args.root / "work/year" / board
    state = args.root / "state" / board
    tz = ZoneInfo(json.loads((work / "settings.json").read_text(encoding="utf-8"))["display_tz"])
    days = {}
    if not (work / "days.jsonl").exists():  # the first day may still be underway
        return
    with (work / "days.jsonl").open(encoding="utf-8") as records:
        for line in records:
            if not line.endswith("\n"):  # appending a day right now
                break
            record = json.loads(line)
            day = date.fromisoformat(record["date"]).isoformat()
            if "skipped" not in record:
                if day in days:
                    raise ValueError(f"{board}: duplicate day {day}")
                days[day] = record["planned_trips"]
    if not days:
        return
    plans = {day: drives(work / "routes" / f"{day}.route", count) for day, count in days.items()}
    logs = sessions(state, plans)
    with tempfile.TemporaryDirectory() as temp:
        dest = Path(temp)
        trips = snapshot(state, days, tz, dest)
        exports = None if args.no_viewer else viewer_miles(dest, args, days, tz)
        for day, plan in plans.items():
            yield from day_rows(board, day, plan, logs[day], trips[day], exports)
        if exports:
            raise ValueError(f"{board}: unexpected viewer trips")


def summarize(rows):
    counts = {s: sum(r["status"] == s for r in rows)
              for s in ("matched", "missing", "ambiguous", "candidate", "extra")}
    result = dict(days=len({(r["board"], r["date"]) for r in rows}),
                  planned=counts["matched"] + counts["missing"] + counts["ambiguous"],
                  missing=counts["missing"], matched=counts["matched"], ambiguous=counts["ambiguous"],
                  extra=counts["extra"] + counts["candidate"] - counts["ambiguous"],
                  rows_with_issues=sum(bool(r["issues"]) for r in rows),
                  max_gap_s=max((r["max_gap_s"] for r in rows if r["max_gap_s"] is not None), default=None))
    for source in SOURCES:
        field = source + "_error_mi"
        sample = [r for r in rows if r[field] is not None]
        if not sample:
            result[source] = {"count": 0}
            continue
        errors = sorted(abs(r[field]) for r in sample)
        worst = max(sample, key=lambda r: abs(r[field]))
        route = math.fsum(r["route_mi"] for r in sample)
        total = math.fsum(r[source + "_mi"] for r in sample)
        result[source] = dict(count=len(sample), route_mi=round(route, 6), measured_mi=round(total, 6),
                              bias_mi=round(total - route, 6), bias_pct=round(100 * (total - route) / route, 6),
                              mean_abs_mi=round(statistics.mean(errors), 6),
                              median_abs_mi=round(statistics.median(errors), 6),
                              p95_abs_mi=round(errors[math.ceil(0.95 * len(errors)) - 1], 6),
                              max_abs_mi=round(errors[-1], 6),
                              worst={k: worst[k] for k in ("board", "date", "drive", field)})
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--board", default="year", help="A single board or parallel run name")
    parser.add_argument("--root", type=Path, default=ROOT, help="Checkout containing work/year and state")
    parser.add_argument("--tracker-dir", type=Path, default=os.environ.get("TRACKER_DIR", ROOT.parent / "esp32-gps-mileage-tracker"))
    parser.add_argument("--server-python", type=Path, default=os.environ.get("SERVER_PYTHON", Path.home() / "venv-mileage/bin/python"))
    parser.add_argument("--no-viewer", action="store_true", help="Skip the CSV export check")
    args = parser.parse_args(argv)
    try:
        if not BOARD.fullmatch(args.board):
            raise ValueError("invalid board name")
        manifest = args.root / "work/year" / args.board / "parallel.json"
        boards = [args.board]
        if manifest.exists():
            boards = [entry["board"] for entry in json.loads(manifest.read_text(encoding="utf-8"))["boards"]]
            if len(set(boards)) != len(boards):
                raise ValueError("duplicate board in parallel run")
        rows = [row for name in boards for row in board_rows(args, name)]
        if not rows:
            raise ValueError("no completed drives")
        summary = summarize(rows)
        summary["viewer_checked"] = not args.no_viewer
        output = ROOT / "work/accuracy" / args.board
        output.mkdir(parents=True, exist_ok=True)
        with (output / "trips.csv").open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
        text = json.dumps(summary, indent=2, allow_nan=False)
        (output / "summary.json").write_text(text + "\n", encoding="utf-8")
        print(text)
        print(f"Reports in work/accuracy/{args.board}/")
        return int(bool(summary["missing"] or summary["extra"] or summary["rows_with_issues"]))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    sys.exit(main())
