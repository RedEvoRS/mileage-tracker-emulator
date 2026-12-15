#!/usr/bin/env python3
"""Compare two tracker checkouts over a synthetic 30-day month, on the host.

The month has 98 sessions: weekday commutes, business and personal drives,
Saturday errands and parked sessions. Some drives get a traffic jam, a long
red-light wait, a garage, a drive-through queue, or a stretch of urban or weak
sky. Every session is replayed through the same host harness as
`traffic_campaign.py` (`tools/traffic_host.cpp`) for both checkouts, and the
GPX files each build writes are measured with the base checkout's ingest rules.

How the car is switched off decides whether parked GPS noise can be logged:

- `--power car` (default): USB goes off 20 s after each arrival, as in the real
  install.
- `--power running --running-minutes N`: the engine is left running for N
  minutes after arrival, then USB goes off.

Each departure can also be shifted by 250, 500 or 750 ms against the GPS
receiver's 1 Hz sampling (`--offsets`). Results go to `work/mixed_month/`
(gitignored): `plan.json`, one `drives_<offset>.csv` per offset with full
precision per session, then `totals.csv` (per category) and `conditions.csv`
(per case). Sums are rounded only after grouping.

Run from WSL or Linux, like the traffic campaign:

    python3 tools/mixed_month.py --candidate ../tracker-candidate
    python3 tools/mixed_month.py --candidate ../tracker-candidate --offsets 0 --power running
    python3 tools/mixed_month.py --plan-only
"""

import argparse
from collections import Counter
import csv
from datetime import date, datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
import json
import os
from pathlib import Path
import random
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import traffic_campaign as traffic  # noqa: E402
import year_sim  # noqa: E402
from traffic_campaign import RouteSchedule  # noqa: E402

ROOT = traffic.ROOT
MI = 1609.344
MONTH = (2025, 4)
OFFSETS = (0, 250, 500, 750)
CATEGORIES = ("business", "commuting", "personal", "parked")
CAR_OFF_S = 20

# (day, hour) -> special case. Everything else is a normal drive.
EVENTS = {
    (1, 17): "traffic", (3, 8): "urban", (4, 17): "traffic", (7, 8): "wait_175", (8, 17): "urban",
    (10, 8): "traffic", (11, 17): "traffic", (14, 8): "wait_250", (15, 17): "weak",
    (17, 8): "urban", (18, 17): "traffic", (21, 8): "traffic", (23, 17): "wait_360",
    (24, 8): "weak", (25, 17): "traffic", (28, 8): "urban", (30, 17): "traffic",
    (2, 11): "garage", (9, 11): "urban", (16, 11): "traffic", (22, 11): "garage",
    (29, 11): "weak", (5, 10): "drive_through", (12, 10): "garage", (19, 10): "drive_through",
    (26, 10): "urban", (8, 13): "drive_through", (24, 13): "drive_through",
}
BUSINESS_DAYS = (2, 4, 9, 11, 16, 18, 22, 29)
PERSONAL_DAYS = (3, 8, 10, 15, 21, 24, 30)
PARKED_DAYS = (5, 6, 12, 13, 19, 20, 26, 27)


def _day_sessions(day):
    """The day's (hour -> (category, legs)), drawing from the day's own random stream."""
    when = date(*MONTH, day)
    rng = random.Random(f"mixed/{when}")
    hours = {}

    def pair(out_hour, back_hour, miles, category):
        out, _ = year_sim.spur(rng, miles * MI)
        hours[out_hour] = (category, out)
        hours[back_hour] = (category, year_sim.reverse_legs(out, rng))

    if when.weekday() < 5:
        out = [leg for leg in year_sim.expand_commute(rng) if leg[0] != "tag"]
        hours[8] = ("commuting", out)
        hours[17] = ("commuting", year_sim.reverse_legs(out, rng))
        if day in BUSINESS_DAYS:
            pair(11, 12, rng.uniform(3.2, 11), "business")
        elif day in PERSONAL_DAYS:
            pair(13, 14, rng.uniform(0.65, 2.8), "personal")
    elif when.weekday() == 5:
        pair(10, 11, rng.uniform(4.5, 10), "personal")
        pair(15, 16, rng.uniform(0.35, 2.2), "personal")
    if day in PARKED_DAYS:
        hours[19] = ("parked", [])
    return when, rng, hours


def _with_stops(legs, case, rng):
    """Split the longest drive around a traffic jam or one long red-light wait."""
    index = max((i for i, leg in enumerate(legs) if leg[0] == "drive"), key=lambda i: legs[i][2])
    _, heading, meters, mph = legs[index]
    middle = []
    if case == "traffic":
        for _ in range(rng.randint(8, 22)):
            middle += [("park", rng.randint(4, 16)), ("drive", heading, rng.randint(8, 48), rng.randint(5, 12))]
        middle.append(("park", 8))
    else:
        middle.append(("park", int(case[5:])))
    left = (meters - sum(leg[2] for leg in middle if leg[0] == "drive")) / 2
    if left <= 150:
        raise ValueError("traffic case leaves too little of the drive")
    half = ("drive", heading, left, mph)
    return legs[:index] + [half] + middle + [half] + legs[index + 1:]


def plan_month():
    """Every session of the month, in order, from fixed per-day seeds."""
    sessions = []
    for day in range(1, 31):
        when, rng, hours = _day_sessions(day)
        for hour, (category, legs) in sorted(hours.items()):
            case = EVENTS.get((day, hour), "normal")
            lead = round(rng.uniform(23, 63), 3)
            sky, begin, end, expected = "clear", 0, 0, 1
            if category == "parked":
                case, expected = "parked", 0
                sky = "weak" if day % 2 else "worst"
                legs, begin, end = [("park", 600)], 75000, 500000
            elif case == "traffic" or case.startswith("wait_"):
                legs = _with_stops(legs, case, rng)
                if case.startswith("wait_") and int(case[5:]) > 300:
                    expected = 2  # longer than the firmware's stop timeout
            elif case == "garage":
                last = legs[-1][1] if legs[-1][0] == "drive" else 0
                legs = legs + [("park", 18), ("turn", 360, 11, 6), ("park", 12), ("drive", last, 14, 5)]
                sky = "weak"
            elif case == "drive_through":
                heading = legs[-1][1]
                legs = legs + [("park", 28)] + [("drive", heading, 8, 5), ("park", 18)] * 6 \
                    + [("drive", heading, 90, 12)]
            text = f"origin 45 -93\npark {lead}\n"
            for leg in legs:
                if leg[0] == "drive":
                    text += f"drive {leg[1]} {round(leg[2])}m {leg[3]}\n"
                else:
                    text += " ".join(map(str, leg)) + "\n"
            route = RouteSchedule.parse("day", text)
            if case in ("urban", "weak"):
                # Degrade the sky from just before the first stop after the trip has started.
                sky = case
                start = int(lead * 1000) + 25000
                begin = next((leg[1] - 6000 for leg in route.legs if leg[0] == "park" and leg[1] > start), start)
                end = min(route.total_ms, begin + (95000 if sky == "urban" else 35000))
            if case == "garage":
                begin, end = route.legs[-4][1] + 2000, route.total_ms + 38000
            epoch = int(datetime(*MONTH, day, hour, tzinfo=timezone.utc).timestamp() * 1000)
            sessions.append(dict(day=str(when), hour=hour, category=category, case=case, sky=sky,
                                 begin=begin, end=end, epoch=epoch, expected=expected,
                                 route_mi=route.total_dist_m / MI, seconds=route.total_ms / 1000, text=text))
    used = {(int(s["day"][-2:]), s["hour"]) for s in sessions if s["case"] not in ("normal", "parked")}
    if used != set(EVENTS):
        raise ValueError(f"events without a session: {sorted(set(EVENTS) - used)}")
    return sessions


def shift(sessions, offset_ms):
    """The same month with each departure (and its sky window) offset_ms later."""
    out = []
    for session in sessions:
        session = dict(session)
        lines = session["text"].splitlines()
        lines[1] = f"park {round(float(lines[1].split()[1]) + offset_ms / 1000, 3)}"
        session["text"] = "\n".join(lines) + "\n"
        session["seconds"] += offset_ms / 1000
        if session["sky"] != "clear":
            session["begin"] += offset_ms
            session["end"] += offset_ms
        out.append(session)
    return out


def power_off_s(power, running_minutes):
    """Seconds after arrival when USB power goes off."""
    return CAR_OFF_S if power == "car" else running_minutes * 60


def measure(binary, session, summary, off_after_s, work):
    """Replay one session and measure what the ingest would log from its GPX files."""
    route = Path(work) / "session.route"
    route.write_text(session["text"], encoding="utf-8")
    with tempfile.TemporaryDirectory(dir=work) as folder:
        run = subprocess.run([str(binary), str(route), session["sky"], folder,
                              "--sky-from", str(session["begin"]), "--sky-until", str(session["end"]),
                              "--power-off-after", str(round(off_after_s * 1000)),
                              "--epoch", str(session["epoch"])],
                             check=True, capture_output=True, text=True, timeout=300,
                             env=dict(os.environ, HOST_DEBUG="0"))
        reference, firmware, count, resumes = map(float, run.stdout.split())
        if abs(reference - session["route_mi"] * MI) > 0.001:
            raise ValueError("GPS and route parser disagree")
        total, gaps, starts, ends = 0.0, [], [], []
        for i in range(int(count)):
            parsed = summary.parse_gpx((Path(folder) / f"{i}.gpx").read_bytes())
            times = [p["time"] for seg in parsed["segments"] for p in seg]
            if len(times) < 2 or None in times:
                raise ValueError("Incomplete GPX timing")
            gaps += [(b - a).total_seconds() for a, b in zip(times[:-1], times[1:], strict=True)]
            starts.append(times[0].timestamp() - session["epoch"] / 1000)
            ends.append(times[-1].timestamp() - session["epoch"] / 1000)
            total += summary.summarize(parsed)["distance_miles"]
    if gaps and min(gaps) <= 0:
        raise ValueError("Non-increasing GPX timing")
    if any(end >= start for end, start in zip(ends[:-1], starts[1:], strict=True)):
        raise ValueError("Overlapping trips")
    lead = float(session["text"].splitlines()[1].split()[1])
    return dict(trips=int(count), resumes=int(resumes), server_mi=total, error_mi=total - session["route_mi"],
                firmware_mi=firmware / MI, gap_s=max(gaps, default=None),
                late_start_s=round(starts[0] - lead, 2) if starts else None,
                early_end_s=round(max(0, session["seconds"] - ends[-1]), 2) if ends else None)


def _whole(value):
    return int(value.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def aggregate(offset, rows, group):
    """Totals for one group of sessions. Sessions are summed exactly, then rounded."""
    route = sum((Decimal(r["route_mi"]) for r in rows), Decimal(0))
    line = dict(offset_ms=offset, group=group, sessions=len(rows),
                expected_trips=sum(int(r["expected"]) for r in rows),
                route_mi=round(route, 6), route_whole=_whole(route))
    for name in ("base", "candidate"):
        logged = sum((Decimal(r[f"{name}_server_mi"]) for r in rows), Decimal(0))
        error = logged - route
        extra = [int(r[f"{name}_trips"]) - int(r["expected"]) for r in rows]
        abs_error = [abs(Decimal(r[f"{name}_server_mi"]) - Decimal(r["route_mi"])) for r in rows]
        line.update({
            f"{name}_logged_mi": round(logged, 6),
            f"{name}_whole": _whole(logged),
            f"{name}_signed_error_mi": round(error, 6),
            f"{name}_error_pct": round(error * 100 / route, 5) if route else "",
            f"{name}_trips": sum(int(r[f"{name}_trips"]) for r in rows),
            f"{name}_missing": sum(-x for x in extra if x < 0),
            f"{name}_extra": sum(x for x in extra if x > 0),
            f"{name}_worst_abs_error_mi": round(max(abs_error, default=Decimal(0)), 6),
            f"{name}_sum_abs_error_mi": round(sum(abs_error, Decimal(0)), 6),
        })
    return line


def summarize_runs(runs):
    """runs: {offset: rows as read back from CSV}. Returns (per category, per case) lines."""
    keys = None
    totals, conditions = [], []
    for offset, rows in sorted(runs.items()):
        plan_keys = [(r["day"], r["hour"], r["category"], r["case"], r["expected"]) for r in rows]
        if keys is not None and plan_keys != keys:
            raise ValueError("offsets were run on different plans")
        keys = plan_keys
        for group in ("total",) + CATEGORIES:
            totals.append(aggregate(offset, [r for r in rows if group in ("total", r["category"])], group))
        for case in sorted({r["case"] for r in rows}):
            conditions.append(aggregate(offset, [r for r in rows if r["case"] == case], case))
    return totals, conditions


def write_csv(path, rows):
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def read_csv(path):
    with path.open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--base", type=Path, default=ROOT.parent / "esp32-gps-mileage-tracker",
                        help="tracker checkout to compare against (its ingest rules measure both)")
    parser.add_argument("--candidate", type=Path, help="tracker checkout under test")
    parser.add_argument("--tinygps-dir", type=Path, default=os.environ.get(
        "TINYGPS_DIR", Path.home() / "Documents/Arduino/libraries/TinyGPSPlus/src"))
    parser.add_argument("--offsets", type=int, nargs="+", default=list(OFFSETS), choices=OFFSETS,
                        help="departure offsets in ms against the 1 Hz GPS sampling (default: all four)")
    parser.add_argument("--power", choices=("car", "running"), default="car",
                        help="car: USB off 20 s after arrival; running: engine left on, see --running-minutes")
    parser.add_argument("--running-minutes", type=float, default=10,
                        help="with --power running, minutes the engine runs after arrival (default 10)")
    parser.add_argument("--out", type=Path, default=ROOT / "work/mixed_month")
    parser.add_argument("--plan-only", action="store_true", help="write plan.json and print the plan counts")
    args = parser.parse_args(argv)

    sys.dont_write_bytecode = True
    args.out.mkdir(parents=True, exist_ok=True)
    plan = plan_month()
    (args.out / "plan.json").write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")
    print(f"{len(plan)} sessions over 30 days; {Counter(s['case'] for s in plan)}", flush=True)
    if args.plan_only:
        return
    if args.candidate is None:
        parser.error("--candidate is required unless --plan-only")

    summary = traffic.load_summary(args.base)
    builds = (args.base, args.candidate)
    versions = [(p / "firmware/VERSION").read_text(encoding="utf-8").strip() for p in builds]
    same_ingest = all((p / "server/common/trip_summary.py").read_bytes()
                      == (args.base / "server/common/trip_summary.py").read_bytes() for p in builds)
    if not same_ingest:
        print("Note: the checkouts' ingest rules differ; both are measured with the base's.", flush=True)
    off_after_s = power_off_s(args.power, args.running_minutes)
    print(f"Base {versions[0]}, candidate {versions[1]}; USB off {off_after_s:g} s after arrival", flush=True)
    runs = {}
    with tempfile.TemporaryDirectory(prefix="mixed-month-") as work:
        binaries = [traffic.build(p, args.tinygps_dir, Path(work) / name, versions[i])
                    for i, (p, name) in enumerate(zip(builds, ("base", "candidate"), strict=True))]
        for offset in args.offsets:
            rows = []
            for i, session in enumerate(shift(plan, offset)):
                row = {k: v for k, v in session.items() if k != "text"}
                for name, binary in zip(("base", "candidate"), binaries, strict=True):
                    try:
                        result = measure(binary, session, summary, off_after_s, work)
                    except subprocess.CalledProcessError as error:
                        print(session["day"], session["hour"], name, "failed", error.returncode,
                              error.stderr[:200], flush=True)
                        raise
                    row.update({f"{name}_{k}": v for k, v in result.items()})
                rows.append(row)
                if (i + 1) % 10 == 0:
                    print(f"offset {offset} ms: {i + 1}/{len(plan)} sessions", flush=True)
            path = args.out / f"drives_{offset}.csv"
            write_csv(path, rows)
            runs[offset] = read_csv(path)
    totals, conditions = summarize_runs(runs)
    write_csv(args.out / "totals.csv", totals)
    write_csv(args.out / "conditions.csv", conditions)
    report = dict(base=versions[0], candidate=versions[1], power=args.power, usb_off_after_s=off_after_s,
                  offsets=sorted(runs), same_ingest_rules=same_ingest,
                  totals=[t for t in totals if t["group"] == "total"])
    (args.out / "summary.json").write_text(json.dumps(report, indent=2, default=str) + "\n", encoding="utf-8")
    for line in report["totals"]:
        print(f"offset {line['offset_ms']} ms: route {line['route_mi']} mi, "
              f"base {line['base_logged_mi']} mi ({line['base_missing']} missing, {line['base_extra']} extra trips), "
              f"candidate {line['candidate_logged_mi']} mi "
              f"({line['candidate_missing']} missing, {line['candidate_extra']} extra trips)")
    print(f"Results in {args.out}")


if __name__ == "__main__":
    main()
