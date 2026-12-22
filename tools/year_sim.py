#!/usr/bin/env python3
"""Drive one emulated tracker through a year of work days.

Each working day becomes one route file that starts and ends at home: a fixed
commute to work, a park for the working day, sometimes a lunch run, then the
commute home, sometimes with an errand stop on the way. The short day (by
default Saturday) is a chain of errands from home instead. The rest day (by
default Sunday) has no driving.

The car's ignition is the board's USB power, as in the real install: ignition
on boots the board, ignition off ends the trip ten seconds later, the firmware
uploads it and then powers itself off after its ten-minute battery idle. The
long parks between drives (the working day, errand stops, overnight) are not
emulated minute by minute. Once the board has powered off, the runner quits and
the next drive starts with `run.py --advance-to`, which moves the GPS world
clock and the board's clock forward as if the board had sat powered off.

Every day's plan comes from the seed and the date alone, so a stopped run picks
up where it left off: run the same command again. Results go to
`work/year/<board>/` (gitignored): `days.jsonl` holds one line per day and
`summary.json` the totals, with the warnings the board reported to the local
server's diagnostics database.

Run from WSL or Linux, like the runner:

    python3 tools/year_sim.py --board year-01 --start 2025-01-01 --end 2025-12-31
    python3 tools/year_sim.py --board year-01 --plan-only     # print the plan, no emulator
    python3 tools/year_sim.py --board year-01 --report        # totals so far
"""

import argparse
from contextlib import closing
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import random
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "esp-emu") not in sys.path:
    sys.path.insert(0, str(ROOT / "esp-emu"))
from web_ui import RouteSchedule  # noqa: E402

MI = 1609.344
LEAD_S = 60           # board boots this long before the car pulls away (it is ready in ~15 emulated s)
OFF_DELAY_S = 20      # ignition off this long after the car stops
MIN_STOP_S = 18 * 60  # long enough for finalize, upload and the 10-minute idle power-off
TAIL_S = 30
DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")

TRIP_STARTED = re.compile(r"Trip started: (/trips/t\d+\.gpx)")
TRIP_FINALIZED = re.compile(r"Trip finalized: (/trips/t\d+\.gpx) \(([\d.]+) mi\)")
UPLOAD_OK = re.compile(r"Upload (/trips/t\d+\.gpx) .*-> HTTP 200")
UPLOAD_FAIL = re.compile(r"Upload (/trips/t\d+\.gpx) .*-> HTTP (?!200)")
# "E (1234) tag: text" is how ESP-IDF, the layer under the Arduino core, logs its own errors.
FIRMWARE_ERROR = re.compile(r"ERROR:|Guru Meditation|Backtrace:|abort\(\)|assert failed|\bE \(\d+\) [\w.-]+:")
# A new board's flash is erased, so the first mount fails, and the firmware then says it will format it.
MOUNT_ERROR = re.compile(r"\bE \(\d+\) esp_littlefs: (?:\S*lfs\.c:\d+:error: Corrupted dir pair|mount failed,"
                         r"|Failed to initialize LittleFS)")
FLASH_ERASED = "LittleFS partition is fully erased; provisioning trip storage."
ERROR_EXAMPLES = 20
EVENT_CODE = re.compile(r"\bE([1-9]\d{3})\b")
SETUP_DONE = re.compile(r"Setup complete\. Logging trips\.")
CHIP_STOPPED = "Chip stopped (PMU power-off)."
# What the ingest accepts (tracker repo: server/common/diagnostics/protocol.py and catalog.json).
TRANSITIONS = ("raise", "repeat", "clear", "notice")
# "unknown" is ours, for a code the ingest doesn't know. Mildest first.
SEVERITIES = ("info", "unknown", "warning", "error", "critical")

# Home to work, as (kind, ...) items. "light" may become a red-light stop and
# "highway" gets the day's highway speed and sometimes a slow stretch.
COMMUTE = (
    ("drive", 0, 0.30 * MI, 25),
    ("turn", 90, 20, 15),
    ("drive", 90, 1.20 * MI, 35),
    ("light",),
    ("drive", 90, 0.80 * MI, 40),
    ("turn", -90, 25, 20),
    ("drive", 0, 2.50 * MI, 45),
    ("light",),
    ("turn", 45, 300, 45),
    ("highway", 45),
    ("turn", 45, 250, 40),
    ("drive", 90, 0.40 * MI, 35),
    ("light",),
    ("turn", -90, 25, 20),
    ("drive", 0, 1.80 * MI, 35),
    ("light",),
    ("turn", 90, 20, 15),
    ("drive", 90, 0.25 * MI, 15),
)
# In the commute home, the errand spur leaves from the red light between the
# two eastern drives, where the next leg is a straight drive: coming back out
# of the spur, the car stops and turns onto it without any sideways offset.
ERRAND_LIGHT = 3
ERRAND_TAG = "errand-junction"


@dataclass
class Stop:
    """An ignition-off park: until the car leaves at `until` (seconds after route start), or for `seconds`."""
    label: str
    until: float | None = None
    seconds: float | None = None


@dataclass
class DayPlan:
    day: date
    kind: str                       # "work" or "short"
    start_utc: datetime             # route start (LEAD_S before the car pulls away)
    legs: list = field(default_factory=list)
    windows: list = field(default_factory=list)   # [(on_s, off_s)] ignition windows in route seconds
    planned_mi: float = 0.0
    trips: int = 0
    route_s: float = 0.0

    def route_text(self, origin):
        lines = [f"# year_sim {self.day.isoformat()} ({self.kind} day); generated, not committed",
                 f"origin {origin}"]
        for leg in self.legs:
            if leg[0] == "park":
                lines.append(f"park {leg[1]:.0f}" + (f"  # {leg[2]}" if len(leg) > 2 else ""))
            elif leg[0] == "drive":
                lines.append(f"drive {leg[1] % 360:.0f} {leg[2]:.0f}m {leg[3]:.0f}")
            elif leg[0] == "turn":
                lines.append(f"turn {leg[1]:.0f} {leg[2]:.0f} {leg[3]:.0f}")
        return "\n".join(lines) + "\n"


def reverse_legs(legs, rng):
    """The same path driven backwards; red-light stops get new durations."""
    out = []
    for leg in reversed(legs):
        if leg[0] == "drive":
            out.append(("drive", (leg[1] + 180) % 360, leg[2], leg[3]))
        elif leg[0] == "turn":
            out.append(("turn", -leg[1], leg[2], leg[3]))
        elif leg[0] == "park":
            out.append(("park", rng.randint(10, 75)))
        elif leg[0] == "tag":
            out.append(leg)
    return out


def expand_commute(rng):
    highway_mph = min(74, max(58, round(rng.gauss(66, 3))))
    legs = []
    for index, item in enumerate(COMMUTE):
        if item[0] == "drive":
            legs.append(("drive", item[1], item[2], max(15, item[3] + rng.randint(-3, 3))))
        elif item[0] == "turn":
            legs.append(item)
        elif item[0] == "light":
            if index == ERRAND_LIGHT:
                legs.append(("tag", ERRAND_TAG))
            if rng.random() < 0.55:
                legs.append(("park", rng.randint(10, 75)))
        elif item[0] == "highway":
            total = 14.0 * MI
            if rng.random() < 0.15:
                slow = rng.uniform(1.0, 3.0) * MI
                before = rng.uniform(0.2, 0.7) * (total - slow)
                legs += [("drive", item[1], before, highway_mph),
                         ("drive", item[1], slow, rng.randint(25, 40)),
                         ("drive", item[1], total - slow - before, highway_mph)]
            else:
                legs.append(("drive", item[1], total, highway_mph))
    return legs


def spur(rng, distance_m, heading=None):
    """A one-way side trip of about distance_m: a few straight streets with right-angle turns."""
    segments = rng.randint(2, 4)
    turn_r = 20.0
    arcs = (segments if heading is not None else segments - 1) * turn_r * math.pi / 2
    straight = max(200.0 * segments, distance_m - arcs)
    weights = [rng.uniform(0.5, 1.5) for _ in range(segments)]
    legs = []
    for i, weight in enumerate(weights):
        length = straight * weight / sum(weights)
        if heading is None:
            heading = rng.choice((0, 90, 180, 270))
        else:
            delta = rng.choice((90, -90))
            legs.append(("turn", delta, turn_r, 15))
            heading = (heading + delta) % 360
        mph = rng.randint(50, 55) if length > 3 * MI else rng.randint(28, 45)
        legs.append(("drive", heading, length, mph))
        if i < segments - 1 and rng.random() < 0.5:
            legs.append(("park", rng.randint(10, 60)))
    return legs, heading


def local_utc(day, clock, tz):
    return datetime.combine(day, clock, tzinfo=tz).astimezone(timezone.utc)


def minutes(rng, low, high):
    return timedelta(seconds=rng.uniform(low * 60, high * 60))


def plan_day(day, *, seed, tz, workday_mi, short_mi, short_day, rest_day):
    weekday = DAYS[day.weekday()]
    if weekday == rest_day:
        return None
    rng = random.Random(f"{seed}:{day.isoformat()}")
    items = [("park", LEAD_S, "ignition on, board boots")]
    if weekday == short_day:
        kind = "short"
        depart = local_utc(day, dtime(9, 30), tz) + minutes(rng, 0, 90)
        total = min(short_mi * 1.35, max(short_mi * 0.7, rng.gauss(short_mi, short_mi * 0.15))) * MI
        stops = 1 if rng.random() < 0.4 else 2
        shares = [rng.uniform(0.6, 1.4) for _ in range(stops)]
        outs, heading = [], None
        for share in shares:
            legs, heading = spur(rng, total / 2 * share / sum(shares), heading)
            outs.append(legs)
        # Out to each errand in turn, stopping at each; then straight home the same way.
        for legs in outs:
            items += legs
            items.append(Stop("errand", seconds=rng.uniform(20 * 60, 60 * 60)))
        for legs in reversed(outs):
            items += reverse_legs(legs, rng)
    else:
        kind = "work"
        depart = local_utc(day, dtime(7, 0), tz) + minutes(rng, 0, 40)
        home_depart = local_utc(day, dtime(16, 30), tz) + minutes(rng, 0, 60)
        start = depart - timedelta(seconds=LEAD_S)
        commute = expand_commute(rng)
        one_way = sum(leg[2] for leg in commute if leg[0] == "drive") + sum(
            abs(leg[1]) * math.pi / 180 * leg[2] for leg in commute if leg[0] == "turn")
        extra_mean = max(0.0, workday_mi * MI - 2 * one_way)
        extra = 0.0 if rng.random() < 0.25 else rng.uniform(0.5, 1.5) * extra_mean / 0.75
        lunch = 0.0
        if extra > 0 and rng.random() < 0.35:
            lunch = min(extra, rng.uniform(2.5, 6.0) * MI)
        errand = extra - lunch
        if 0 < errand < 1.5 * MI:
            lunch, errand = lunch + errand, 0.0
        items += [leg for leg in commute if leg[0] != "tag"]
        if lunch:
            lunch_depart = local_utc(day, dtime(11, 45), tz) + minutes(rng, 0, 30)
            items.append(Stop("work", until=(lunch_depart - start).total_seconds()))
            out, _ = spur(rng, lunch / 2, heading=90)
            items += out
            items.append(Stop("lunch", seconds=rng.uniform(30 * 60, 55 * 60)))
            items += reverse_legs(out, rng)
        items.append(Stop("work", until=(home_depart - start).total_seconds()))
        back = reverse_legs(commute, rng)
        at = next(i for i, leg in enumerate(back) if leg[0] == "tag")
        back.pop(at)
        if errand:
            out, _ = spur(rng, errand / 2, heading=270)
            back[at:at] = out + [Stop("errand", seconds=rng.uniform(18 * 60, 40 * 60))] + reverse_legs(out, rng)
        items += back
    items.append(("park", TAIL_S, "home"))
    return finish_plan(day, kind, depart - timedelta(seconds=LEAD_S), items)


def schedule_of(legs):
    text = "".join(f"park {leg[1]}\n" if leg[0] == "park" else
                   f"drive {leg[1] % 360} {leg[2]}m {leg[3]}\n" if leg[0] == "drive" else
                   f"turn {leg[1]} {leg[2]} {leg[3]}\n" for leg in legs)
    return RouteSchedule.parse("plan", text)


def finish_plan(day, kind, start_utc, items):
    """Turn Stop items into parks whose lengths hit their target times, then list ignition windows."""
    legs = [("park", 1, "stop") if isinstance(item, Stop) else item for item in items]
    stops = [i for i, item in enumerate(items) if isinstance(item, Stop)]
    for i in stops:
        stop = items[i]
        begins = schedule_of(legs).legs[i][1] / 1000.0
        length = stop.until - begins if stop.until is not None else stop.seconds
        legs[i] = ("park", round(max(MIN_STOP_S, length)), stop.label)
    sched = schedule_of(legs)
    windows, on = [], 0.0
    for i in stops:
        begins = sched.legs[i][1] / 1000.0
        ends = sched.legs[i + 1][1] / 1000.0
        windows.append((on, begins + OFF_DELAY_S))
        on = ends - LEAD_S
    windows.append((on, sched.total_ms / 1000.0 + OFF_DELAY_S))
    return DayPlan(day=day, kind=kind, start_utc=start_utc, legs=legs, windows=windows,
                   planned_mi=sched.total_dist_m / MI, trips=len(windows), route_s=sched.total_ms / 1000.0)


def plan_year(args):
    tz = ZoneInfo(args.display_tz)
    day, plans = args.start, []
    while day <= args.end:
        plan = plan_day(day, seed=args.seed, tz=tz, workday_mi=args.workday_miles, short_mi=args.short_day_miles,
                        short_day=args.short_day, rest_day=args.rest_day)
        if plan:
            plans.append(plan)
        day += timedelta(days=1)
    return plans


# --- Running the emulator ----------------------------------------------------

def iso_z(moment):
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def ns_to_dt(ns):
    return datetime.fromtimestamp(ns / 1e9, timezone.utc)


def set_saved_usb(state, on):
    """Ignition on before the board starts: the restored PMU sees VBUS from its first register read."""
    path = state / "board.json"
    if path.exists():
        board = json.loads(path.read_text(encoding="utf-8"))
        board["pmu"]["usb"] = bool(on)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(board) + "\n", encoding="utf-8")
        tmp.replace(path)


def world_state(state):
    try:
        return json.loads((state / "world.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def trip_summaries(data):
    out = {}
    for path in data.rglob("*.json"):
        if path.parent.name == "diagnostics":
            continue
        try:
            summary = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(summary, dict) and "distance_miles" in summary:
            out[path.name] = summary
    return out


class SessionError(RuntimeError):
    pass


class ErrorLines:
    """Count the firmware errors in one session's serial output and keep the first few as examples.

    On a new board's first boot, the mount errors before the firmware reports erased flash are expected.
    They are held back until that line arrives, and counted if it never does.
    """

    def __init__(self, first_boot):
        self.examples, self.count = [], 0
        self._held = [] if first_boot else None

    def scan(self, text):
        if self._held is not None and FLASH_ERASED in text:
            self._held = None
        elif FIRMWARE_ERROR.search(text):
            if self._held is not None and MOUNT_ERROR.search(text):
                self._held.append(text)
            else:
                self._add(text)

    def close(self):
        for text in self._held or ():
            self._add(text)
        self._held = None

    def _add(self, text):
        self.count += 1
        if len(self.examples) < ERROR_EXAMPLES:
            self.examples.append(text[:200])


class YearRunner:
    def __init__(self, args):
        self.args = args
        self.state = ROOT / "state" / args.board
        self.work = ROOT / "work" / "year" / args.board
        self.routes = self.work / "routes"
        import scenario  # esp-emu/scenario.py: the runner driver used by the scenarios
        self.scenario = scenario

    def log(self, message):
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        line = f"{stamp} {message}"
        print(line, flush=True)
        with (self.work / "year_sim.log").open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")

    def runner_command(self, route, *, fresh_start=None, advance_to=None):
        cmd = [sys.executable, "-u", str(ROOT / "esp-emu/run.py"), "--board", self.args.board,
               "--board-sim", "--fast", "--route", str(route)]
        if fresh_start:
            cmd += ["--fresh", "--yes", "--start-utc", fresh_start, "--display-tz", self.args.display_tz]
        if advance_to:
            cmd += ["--advance-to", advance_to]
        if self.args.tracker_dir:
            cmd += ["--tracker-dir", str(self.args.tracker_dir)]
        return cmd

    def gps_elapsed_s(self, driver, deadline, label):
        reply = driver.send_command("gps status", "ok", None, 10, deadline, label)
        return json.loads(reply[3:])["elapsed_ms"] / 1000.0

    def run_session(self, plan, index, route, record, *, fresh_start=None, advance_to=None):
        on_s, off_s = plan.windows[index]
        label = f"{plan.day} drive {index + 1}/{len(plan.windows)}"
        if not fresh_start:
            set_saved_usb(self.state, True)
        driver = self.scenario.RunnerDriver(self.runner_command(route, fresh_start=fresh_start, advance_to=advance_to),
                                            ROOT, quit_timeout=60)
        seen = 0
        stats = record["sessions"]
        errors = ErrorLines(first_boot=bool(fresh_start))
        session = {"drive": index + 1, "started": [], "finalized": [], "uploaded": [], "upload_failed": 0,
                   "errors": errors.examples, "error_count": 0, "codes": {}, "powered_off": False}
        stats.append(session)

        def scan():
            nonlocal seen
            while seen < len(driver.events):
                stream, text = driver.events[seen]
                seen += 1
                if stream == "serial":
                    if m := TRIP_STARTED.search(text):
                        session["started"].append(m.group(1))
                    elif m := TRIP_FINALIZED.search(text):
                        session["finalized"].append([m.group(1), float(m.group(2))])
                    elif m := UPLOAD_OK.search(text):
                        session["uploaded"].append(m.group(1))
                    elif UPLOAD_FAIL.search(text):
                        session["upload_failed"] += 1
                    errors.scan(text)
                    for code in EVENT_CODE.findall(text):
                        session["codes"][code] = session["codes"].get(code, 0) + 1
                elif stream == "runner" and CHIP_STOPPED in text:
                    session["powered_off"] = True

        def wait_until(predicate, wall_s, what):
            end = time.monotonic() + wall_s
            while not predicate():
                driver.pump(timeout=0.2)
                scan()
                if driver._exited():
                    raise SessionError(f"{label}: runner exited while waiting for {what}")
                if time.monotonic() > end:
                    raise SessionError(f"{label}: no {what} within {wall_s:.0f} wall seconds")

        try:
            driver.start()
            driver.wait_ready(self.args.build_timeout, label)
            wait_until(lambda: any(SETUP_DONE.search(t) for s, t in driver.events if s == "serial"),
                       self.args.build_timeout, "firmware setup")
            deadline = time.monotonic() + 24 * 3600
            # Drive until the ignition goes off, checking route time every couple of wall seconds.
            while True:
                elapsed = self.gps_elapsed_s(driver, deadline, label)
                if elapsed >= off_s:
                    break
                wait_s = min(5.0, max(0.5, (off_s - elapsed) / 8.0))
                stall_end = time.monotonic() + wait_s
                while time.monotonic() < stall_end:
                    driver.pump(timeout=0.2)
                    scan()
                    if driver._exited():
                        raise SessionError(f"{label}: runner exited while driving")
            driver.send_command("usb off", "ok", None, 10, deadline, label)
            wait_until(lambda: len(session["uploaded"]) >= len(session["started"]) and session["started"]
                       or session["powered_off"], 600, "trip upload")
            if self.args.park_off == "button" and not session["powered_off"]:
                # Skip the ten-minute battery idle: a POWER long press takes the same shutdown path.
                driver.send_command("power long", "ok", None, 10, deadline, label)
            wait_until(lambda: session["powered_off"], 900, "power-off")
            driver.send_command("quit", "ok", None, 30, deadline, label, is_quit=True)
        finally:
            scan()
            driver.stop()
            scan()
            errors.close()
            session["error_count"] = errors.count
        return session

    def run_day(self, plan, first_ever):
        route = self.routes / f"{plan.day.isoformat()}.route"
        route.write_text(plan.route_text(self.args.origin), encoding="utf-8")
        before = trip_summaries(self.state / "data") if (self.state / "data").exists() else {}
        wall_start = time.monotonic()
        record = {"date": plan.day.isoformat(), "weekday": DAYS[plan.day.weekday()], "kind": plan.kind,
                  "planned_mi": round(plan.planned_mi, 3), "planned_trips": plan.trips, "sessions": [],
                  "anomalies": []}
        for index, (on_s, _off) in enumerate(plan.windows):
            if stop_requested:  # Python drops a KeyboardInterrupt that lands while it frees an object
                raise KeyboardInterrupt
            world = world_state(self.state)
            fresh_start = advance_to = None
            if first_ever and index == 0:
                fresh_start = iso_z(plan.start_utc)
            else:
                if index == 0:
                    target = plan.start_utc
                else:
                    target = ns_to_dt(world["route_start_ns"]) + timedelta(seconds=on_s)
                now_ns = world["utc_ns"] + max(0, time.time_ns() - world["saved_wall_ns"])
                if target < ns_to_dt(now_ns):
                    record["anomalies"].append(f"drive {index + 1}: world clock already past its start; "
                                               f"starting {(ns_to_dt(now_ns) - target).total_seconds():.0f} s late")
                    target = ns_to_dt(now_ns) + timedelta(seconds=1)
                advance_to = iso_z(target)
            try:
                self.run_session(plan, index, route, record, fresh_start=fresh_start, advance_to=advance_to)
            except (SessionError, self.scenario.StepFailure) as error:
                record["anomalies"].append(str(error))
                self.log(f"  {error}")
                if first_ever and index == 0 and not (self.state / "world.json").exists():
                    raise
        after = trip_summaries(self.state / "data")
        new = [after[name] for name in sorted(set(after) - set(before))]
        sessions = record["sessions"]
        record.update(
            trips_started=sum(len(s["started"]) for s in sessions),
            trips_finalized=sum(len(s["finalized"]) for s in sessions),
            uploads_ok=sum(len(s["uploaded"]) for s in sessions),
            firmware_mi=round(sum(mi for s in sessions for _p, mi in s["finalized"]), 3),
            server_trips=len(new),
            server_mi=round(sum(t["distance_miles"] for t in new), 3),
            errors=sum(s["error_count"] for s in sessions),
            codes=merge_codes(s["codes"] for s in sessions),
            wall_s=round(time.monotonic() - wall_start, 1),
        )
        for s in sessions:
            s["finalized"] = len(s["finalized"])
            s["started"] = len(s["started"])
            s["uploaded"] = len(s["uploaded"])
        if record["server_trips"] != plan.trips:
            record["anomalies"].append(f"expected {plan.trips} uploaded trips, server has {record['server_trips']}")
        return record

    def run(self, plans, limit=0):
        self.work.mkdir(parents=True, exist_ok=True)
        self.routes.mkdir(exist_ok=True)
        settings = {k: (str(v) if isinstance(v, (date, Path)) else v) for k, v in vars(self.args).items()
                    if k in ("start", "end", "seed", "display_tz", "workday_miles", "short_day_miles",
                             "short_day", "rest_day", "origin")}
        # The plan for a date never changes; a board's date range and park-off mode may.
        settings.pop("end")
        plan_file = self.work / "settings.json"
        if plan_file.exists():
            saved = json.loads(plan_file.read_text(encoding="utf-8"))
            if saved != settings:
                raise SystemExit(f"{plan_file} was made with other settings; use them, or --fresh to start over")
        else:
            plan_file.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
        done = {r["date"] for r in load_records(self.work, repair=True)}
        first_ever = not (self.state / "world.json").exists()
        if first_ever and done:
            raise SystemExit(f"{self.work} has results but state/{self.args.board} has no world clock; use --fresh")
        remaining = [p for p in plans if p.day.isoformat() not in done]
        if limit:
            remaining = remaining[:limit]
        self.log(f"{len(plans)} driving days planned, {len(remaining)} to go on board {self.args.board}")
        for n, plan in enumerate(remaining, 1):
            if (self.work / "stop").exists() or (self.args.stop_file and Path(self.args.stop_file).exists()):
                self.log("Stop file found; stopping between days. "
                         "Remove it and run again without --fresh to continue.")
                break
            world = world_state(self.state)
            if world:
                now = ns_to_dt(world["utc_ns"] + max(0, time.time_ns() - world["saved_wall_ns"]))
                if plan.start_utc < now:
                    rec = {"date": plan.day.isoformat(), "weekday": DAYS[plan.day.weekday()], "kind": plan.kind,
                           "skipped": f"world clock {iso_z(now)} is already past this day's start"}
                    append_record(self.work, rec)
                    self.log(f"{plan.day} skipped: {rec['skipped']}")
                    continue
            self.log(f"{plan.day} {DAYS[plan.day.weekday()]:<9} {plan.planned_mi:5.1f} mi in {plan.trips} trips "
                     f"({n}/{len(remaining)})")
            record = self.run_day(plan, first_ever)
            first_ever = False
            append_record(self.work, record)
            self.log(f"  done in {record['wall_s'] / 60:.1f} min: firmware {record['firmware_mi']:.1f} mi, "
                     f"server {record['server_mi']:.1f} mi in {record['server_trips']} trips"
                     + (f"; {len(record['anomalies'])} anomalies" if record["anomalies"] else ""))
        write_summary(self.work, plans, self.state)


def merge_codes(dicts):
    total = {}
    for codes in dicts:
        for code, count in codes.items():
            total[code] = total.get(code, 0) + count
    return dict(sorted(total.items()))


def load_records(work, repair=False):
    """The saved days. A last line cut off part-way (a power loss, a full disk) is left out.

    "repair" also takes it out of the file, so the next day can be added after it.
    """
    path = work / "days.jsonl"
    if not path.exists():
        return []
    data = path.read_bytes()
    *lines, last = data.split(b"\n")
    records = []
    for number, line in enumerate(lines, 1):
        try:
            if line.strip():
                records.append(json.loads(line))
        except ValueError as exc:
            raise SystemExit(f"{path} line {number} is damaged ({exc}). Delete that line and run the command again; "
                             "the other days are kept.") from None
    if last.strip():
        try:
            records.append(json.loads(last))
        except ValueError:
            print(f"The last day in {path} isn't completely saved, so it's left out. "
                  "Its trips are still in the board's server data.", flush=True)
            if repair:
                os.truncate(path, len(data) - len(last))
        else:  # only the line break is missing
            if repair:
                with path.open("ab") as handle:
                    handle.write(b"\n")
    return records


def append_record(work, record):
    with (work / "days.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")


def worst(*severities):
    return max(severities, key=SEVERITIES.index)


def read_diagnostics(state):
    """What the ingest's diagnostics database holds for one board.

    The board journals its faults and notices and sends them to the server; it prints
    almost none of the codes on the serial port, so this database is the place to look.
    A "problem" says why the result may be incomplete; whatever could be read is kept with it.
    """
    found = {"boots": 0, "codes": {}, "active": [], "unknown": []}
    path = state / "data/diagnostics/events.db"
    if not path.is_file():
        return found | {"problem": "no diagnostics database"}
    failures = []

    def read(sql):
        try:
            return db.execute(sql).fetchall()
        except sqlite3.Error as exc:
            failures.append(str(exc))
            return []

    try:
        with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5)) as db:
            db.execute("BEGIN")  # one view for all the reads: the board may be uploading meanwhile
            boots = sum(n for n, in read("SELECT COUNT(*) FROM boots"))
            rows = read("SELECT code, severity, CASE WHEN json_valid(canonical_json) THEN "
                        "json_extract(canonical_json, '$.transition') END, COUNT(*) FROM events GROUP BY 1, 2, 3")
            code_boots = read("SELECT code, COUNT(DISTINCT boot_id) FROM events GROUP BY code")
            damaged = bool(read("SELECT 1 FROM events e WHERE NOT EXISTS (SELECT 1 FROM boots b WHERE "
                                "b.device_id = e.device_id AND b.boot_id = e.boot_id) LIMIT 1"))
            states = read("SELECT code, state FROM device_conditions")
    except sqlite3.Error as exc:
        return found | {"problem": f"can't read the diagnostics database: {exc}"}
    codes = found["codes"]
    for code, severity, transition, count in rows:
        if transition not in TRANSITIONS:
            transition, damaged = "unreadable", True
        if severity not in SEVERITIES:
            damaged = damaged or severity is not None  # the ingest stores no severity for a code it doesn't know
            severity = "unknown"
        damaged = damaged or not isinstance(code, int)
        entry = codes.setdefault(str(code), {"severity": severity, "boots": 0, "transitions": {}})
        entry["severity"] = worst(entry["severity"], severity)
        entry["transitions"][transition] = entry["transitions"].get(transition, 0) + count
    for code, count in code_boots:
        if str(code) in codes:  # not there if the first events query failed
            codes[str(code)]["boots"] = count
    damaged = damaged or any(s not in ("active", "clear", "unknown") for _, s in states)
    found.update(boots=boots, active=sorted({str(c) for c, s in states if s == "active"}),
                 unknown=sorted({str(c) for c, s in states if s not in ("active", "clear")}))
    if failures:
        found["problem"] = f"can't read all of the diagnostics database: {'; '.join(dict.fromkeys(failures))}"
    elif damaged:
        found["problem"] = "some records are damaged, so warnings may be missing or miscounted"
    elif not rows:
        found["problem"] = "the server received no diagnostic events"
    return found


def merge_diagnostics(by_board):
    """Add up the boards' diagnostics. A board whose data is missing or incomplete is named under "problems"."""
    merged = {"boots": 0, "codes": {}, "active": {}, "unknown": {}, "problems": {}, "boards_checked": 0}
    for board, found in by_board.items():
        if "problem" in found:
            merged["problems"][board] = found["problem"]
        else:
            merged["boards_checked"] += 1
        merged["boots"] += found["boots"]
        for code, entry in found["codes"].items():
            total = merged["codes"].setdefault(code, {"severity": entry["severity"], "boots": 0, "transitions": {}})
            total["severity"] = worst(total["severity"], entry["severity"])
            total["boots"] += entry["boots"]
            total["transitions"] = merge_codes((total["transitions"], entry["transitions"]))
        for state in ("active", "unknown"):
            for code in found[state]:
                merged[state].setdefault(code, []).append(board)
    merged["codes"] = dict(sorted(merged["codes"].items()))
    return merged


def format_diagnostics(d, drives):
    """Report lines for the merged diagnostics; "none" only for boards whose whole database was read."""
    lines = [f"Diagnostic warnings NOT CHECKED for {board}: {why}" for board, why in d["problems"].items()]
    warnings = sorted({c for c, e in d["codes"].items() if e["severity"] != "info"} | set(d["active"]))
    reported = f"{d['boots']} boots reported to the server, {drives} drives"
    if warnings:
        lines.append(f"Diagnostic warnings ({reported}):")
        for code in warnings:
            entry = d["codes"].get(code)
            if entry:
                counts = ", ".join(f"{name} x{entry['transitions'][name]}" for name in (*TRANSITIONS, "unreadable")
                                   if name in entry["transitions"])
                text = f"  E{code} {entry['severity']}: {counts}, in {entry['boots']} boots"
            else:
                text = f"  E{code}: no event record"
            if code in d["active"]:
                text += f"; still active on {', '.join(d['active'][code])}"
            if code in d["unknown"]:
                text += f"; not known if still active on {', '.join(d['unknown'][code])}"
            lines.append(text)
    elif not d["problems"]:
        lines.append(f"Diagnostic warnings: none ({reported})")
    elif d["boards_checked"]:
        lines.append(f"Diagnostic warnings on the other boards ({d['boards_checked']}): none")
    # Normal for a board stopped soon after it started: the firmware hadn't checked these yet. So not a warning.
    unchecked = {}
    for code in sorted(set(d["unknown"]) - set(d["codes"]) - set(warnings)):
        for board in d["unknown"][code]:
            unchecked.setdefault(board, []).append(f"E{code}")
    for board, codes in sorted(unchecked.items()):
        lines.append(f"Not yet checked by {board} when it last reported, with no event on record: {', '.join(codes)}")
    info = [f"E{c} x{sum(e['transitions'].values())}" for c, e in d["codes"].items() if c not in warnings]
    if info:
        lines.append("Info-level events: " + ", ".join(info))
    return lines


def summarize(records, plans):
    driven = [r for r in records if "skipped" not in r]
    months = {}
    for r in driven:
        m = months.setdefault(r["date"][:7], {"days": 0, "planned_mi": 0.0, "server_mi": 0.0, "trips": 0})
        m["days"] += 1
        m["planned_mi"] += r["planned_mi"]
        m["server_mi"] += r["server_mi"]
        m["trips"] += r["server_trips"]
    by_kind = {}
    for kind in ("work", "short"):
        rows = [r for r in driven if r["kind"] == kind]
        if rows:
            by_kind[kind] = {"days": len(rows),
                             "avg_planned_mi": round(sum(r["planned_mi"] for r in rows) / len(rows), 2),
                             "avg_server_mi": round(sum(r["server_mi"] for r in rows) / len(rows), 2)}
    return {
        "days_planned": len(plans),
        "days_driven": len(driven),
        "days_skipped": len(records) - len(driven),
        "planned_mi": round(sum(r["planned_mi"] for r in driven), 1),
        "firmware_mi": round(sum(r["firmware_mi"] for r in driven), 1),
        "server_mi": round(sum(r["server_mi"] for r in driven), 1),
        "trips_planned": sum(r["planned_trips"] for r in driven),
        "trips_uploaded": sum(r["server_trips"] for r in driven),
        "days_with_anomalies": sum(1 for r in driven if r["anomalies"]),
        "error_lines": sum(r["errors"] for r in driven),
        "codes": merge_codes(r["codes"] for r in driven),
        "wall_hours": round(sum(r["wall_s"] for r in driven) / 3600, 1),
        "by_kind": by_kind,
        "months": {k: {kk: round(vv, 1) if isinstance(vv, float) else vv for kk, vv in v.items()}
                   for k, v in sorted(months.items())},
    }


def write_summary(work, plans, state):
    summary = summarize(load_records(work), plans)
    summary["diagnostics"] = merge_diagnostics({state.name: read_diagnostics(state)})
    (work / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(format_summary(summary), flush=True)
    return summary


def format_summary(s):
    lines = [f"Days driven {s['days_driven']}/{s['days_planned']} (skipped {s['days_skipped']}), "
             f"trips uploaded {s['trips_uploaded']}/{s['trips_planned']}",
             f"Miles: planned {s['planned_mi']:.1f}, firmware {s['firmware_mi']:.1f}, server {s['server_mi']:.1f}",
             f"Days with anomalies {s['days_with_anomalies']}, firmware error lines {s['error_lines']}, "
             f"wall time {s['wall_hours']} h",
             *format_diagnostics(s["diagnostics"], s["trips_planned"])]
    if s["codes"]:
        lines.append("Event codes printed on the serial port: "
                     + ", ".join(f"E{c} x{n}" for c, n in sorted(s["codes"].items())))
    for kind, k in s["by_kind"].items():
        lines.append(f"  {kind:<5} days {k['days']:3d}: avg planned {k['avg_planned_mi']:.1f} mi, "
                     f"server {k['avg_server_mi']:.1f} mi")
    lines.append("  month    days  planned   server  trips")
    for month, m in s["months"].items():
        lines.append(f"  {month}  {m['days']:4d}  {m['planned_mi']:7.1f}  {m['server_mi']:7.1f}  {m['trips']:5d}")
    return "\n".join(lines)


def split_ranges(plans, parts):
    """Contiguous date ranges with about the same number of driving days each."""
    parts = max(1, min(parts, len(plans)))
    ranges, begin = [], 0
    for i in range(parts):
        end = round(len(plans) * (i + 1) / parts)
        ranges.append((plans[begin].day, plans[end - 1].day))
        begin = end
    return ranges


def board_names(board, parts):
    return [f"{board}-{i + 1:02d}" for i in range(parts)]


def read_manifest(work):
    """The parallel run recorded for this board name, or None if it never ran in parallel.

    "skip_days" is how many of the name's own days were there when it last started with --fresh.
    """
    path = work / "parallel.json"
    if not path.exists():
        return None
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
        names = [b["board"] for b in manifest["boards"]]
        skip = manifest.get("skip_days", 0)
        if not names or len(set(names)) != len(names) or not all(isinstance(n, str) and n for n in names):
            raise ValueError("missing or repeated board names")
        if type(skip) is not int or skip < 0:
            raise ValueError("bad skip_days")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise SystemExit(f"Can't tell which boards belong to this parallel run: {path} is damaged ({exc!r}).\n"
                         "Delete it and run the same --parallel command again to carry on. The totals will then "
                         "include any days this board name ever drove alone.") from None
    return {"names": names, "skip_days": skip}


def delete_board(board):
    """Start over: --fresh deletes a board's results and state."""
    folders = ROOT / "work" / "year" / board, ROOT / "state" / board
    try:
        for folder in folders:
            shutil.rmtree(folder, ignore_errors=True)
    except KeyboardInterrupt:  # a board that has lost only one of them skips its days
        for folder in folders:
            shutil.rmtree(folder, ignore_errors=True)
        raise


stop_requested = False


def stop_on_signals():
    """Ctrl-C, `kill` and a closed terminal all stop a run, and only the first one counts.

    Ending at once would leave the emulator running, as it has its own session. In a parallel run each
    board's process is told twice: by the terminal and by the parent.
    """
    numbers = [getattr(signal, name) for name in ("SIGINT", "SIGTERM", "SIGHUP") if hasattr(signal, name)]
    # nohup ignores SIGHUP, and a script ignores SIGINT for what it starts with "&"; both mean to keep it running
    numbers = [number for number in numbers if signal.getsignal(number) != signal.SIG_IGN]

    def interrupt(_signum, _frame):
        global stop_requested
        stop_requested = True
        for number in numbers:
            signal.signal(number, signal.SIG_IGN)
        raise KeyboardInterrupt
    for number in numbers:
        signal.signal(number, interrupt)


def print_stopped(args):
    again = "again without --fresh" if args.fresh else "again"
    print(f"Stopped; run the same command {again} to continue.", flush=True)


def run_parallel(args, plans):
    """Run one child year_sim per date range, each on its own board, then merge the totals."""
    work = ROOT / "work" / "year" / args.board
    work.mkdir(parents=True, exist_ok=True)
    ranges = split_ranges(plans, args.parallel)
    names = board_names(args.board, len(ranges))
    # Days this name drove alone before count towards the totals, until --fresh starts over.
    skip = len(load_records(work)) if args.fresh else (read_manifest(work) or {}).get("skip_days", 0)
    manifest = work / "parallel.json"
    tmp = manifest.with_suffix(".tmp")
    tmp.write_text(json.dumps(
        {"skip_days": skip,
         "boards": [{"board": n, "start": str(a), "end": str(b)} for n, (a, b) in zip(names, ranges, strict=True)]},
        indent=2) + "\n", encoding="utf-8")
    tmp.replace(manifest)
    children = []
    try:
        if args.fresh:  # all of them now: stopping during the staggered start must leave no old results
            for name in names:
                delete_board(name)
        for i, (name, (first, last)) in enumerate(zip(names, ranges, strict=True)):
            if i and args.stagger > 0:
                time.sleep(args.stagger)  # keeps the firmware builds from all compiling at once
            cmd = [sys.executable, "-u", str(Path(__file__).resolve()), "--board", name,
                   "--start", str(first), "--end", str(last), "--seed", str(args.seed),
                   "--display-tz", args.display_tz, "--origin", args.origin,
                   "--workday-miles", str(args.workday_miles), "--short-day-miles", str(args.short_day_miles),
                   "--short-day", args.short_day, "--rest-day", args.rest_day, "--park-off", args.park_off,
                   "--build-timeout", str(args.build_timeout), "--stop-file", str(work / "stop")]
            if args.days:
                cmd += ["--days", str(args.days)]
            if args.tracker_dir:
                cmd += ["--tracker-dir", str(args.tracker_dir)]
            log = (work / f"{name}.console.log").open("a", encoding="utf-8")
            children.append((name, subprocess.Popen(cmd, cwd=str(ROOT), stdout=log, stderr=subprocess.STDOUT,
                                                    stdin=subprocess.DEVNULL), log))
            print(f"Started {name}: {first} to {last}", flush=True)
        failed = []
        for name, proc, log in children:
            if proc.wait() != 0:
                failed.append(name)
            log.close()
    except KeyboardInterrupt:
        for _name, proc, _log in children:
            proc.terminate()  # not SIGINT, which may be ignored
        for _name, proc, log in children:
            proc.wait()
            log.close()
        if args.fresh:  # it may have stopped part-way through the deleting
            for name in names[len(children):]:
                delete_board(name)
        print_stopped(args)
        return 130
    write_combined(args, plans)
    if failed:
        print(f"Boards that stopped with an error: {', '.join(failed)} (see work/year/{args.board}/<board>.console.log)")
        return 1
    return 0


def write_combined(args, plans):
    work = ROOT / "work" / "year" / args.board
    state = ROOT / "state"
    manifest = read_manifest(work)
    boards = manifest["names"] if manifest else []
    records = {name: load_records(ROOT / "work" / "year" / name) for name in boards}
    if not manifest:
        records[args.board] = load_records(work)
    elif own := load_records(work)[manifest["skip_days"]:]:
        records[args.board] = own
    summary = summarize(sorted((r for rows in records.values() for r in rows), key=lambda r: r["date"]), plans)
    summary["diagnostics"] = merge_diagnostics({name: read_diagnostics(state / name) for name in records})
    if boards:
        summary["boards"] = boards
    (work / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(format_summary(summary), flush=True)
    return summary


def print_plan(plans):
    work = [p for p in plans if p.kind == "work"]
    short = [p for p in plans if p.kind == "short"]
    for p in plans:
        local_depart = p.start_utc + timedelta(seconds=LEAD_S)
        print(f"{p.day} {DAYS[p.day.weekday()]:<9} {p.kind:<5} depart {iso_z(local_depart)} "
              f"{p.planned_mi:5.1f} mi, {p.trips} trips, route {p.route_s / 3600:4.1f} h")
    total = sum(p.planned_mi for p in plans)
    print(f"{len(plans)} days, {total:.0f} mi, {sum(p.trips for p in plans)} trips; "
          f"work days {len(work)} avg {sum(p.planned_mi for p in work) / max(1, len(work)):.1f} mi, "
          f"short days {len(short)} avg {sum(p.planned_mi for p in short) / max(1, len(short)):.1f} mi")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--board", default="year-01")
    parser.add_argument("--start", type=date.fromisoformat, default=date(2025, 1, 1))
    parser.add_argument("--end", type=date.fromisoformat, default=date(2025, 12, 31))
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--display-tz", default="America/Chicago")
    parser.add_argument("--origin", default="45 -93 260", help="Whole-degree route origin: <lat> <lon> [alt_m]")
    parser.add_argument("--workday-miles", type=float, default=50.0)
    parser.add_argument("--short-day-miles", type=float, default=20.0)
    parser.add_argument("--short-day", choices=DAYS, default="saturday")
    parser.add_argument("--rest-day", choices=DAYS, default="sunday")
    parser.add_argument("--days", type=int, default=0, help="Stop after this many driving days (0: all)")
    parser.add_argument("--build-timeout", type=float, default=1800, help="Wall seconds for a runner start")
    parser.add_argument("--tracker-dir", type=Path, default=None)
    parser.add_argument("--fresh", action="store_true", help="Delete this board's state and results first "
                        "(with --parallel, those of every <board>-NN)")
    parser.add_argument("--park-off", choices=("idle", "button"), default="idle",
                        help="After each drive, wait for the firmware's 10-minute battery idle power-off (idle), "
                             "or press POWER long once the trip has uploaded (button, faster)")
    parser.add_argument("--parallel", type=int, default=1, metavar="N",
                        help="Split the dates into N contiguous ranges, each on its own board <board>-NN, run at once")
    parser.add_argument("--stagger", type=float, default=60, help="Wall seconds between parallel board starts")
    parser.add_argument("--stop-file", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--plan-only", action="store_true", help="Print the plan and exit")
    parser.add_argument("--report", action="store_true", help="Print totals so far and exit")
    args = parser.parse_args(argv)
    if not re.fullmatch(r"-?\d{1,2} -?\d{1,3}( \d{1,5})?", args.origin):
        parser.error("--origin must be whole degrees: <lat> <lon> [alt_m]")
    if args.short_day == args.rest_day:
        parser.error("--short-day and --rest-day must differ")
    if not (datetime.now(timezone.utc).date() - args.end).days >= 1:
        parser.error("--end must be before yesterday: the local ingest rejects trips dated ahead of its clock")
    plans = plan_year(args)
    if args.plan_only:
        print_plan(plans)
        return 0
    if args.report:
        write_combined(args, plans)
        return 0
    stop_on_signals()
    if args.parallel > 1:
        return run_parallel(args, plans)
    try:
        if args.fresh:
            delete_board(args.board)
        YearRunner(args).run(plans, limit=args.days)
    except KeyboardInterrupt:
        print_stopped(args)
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
