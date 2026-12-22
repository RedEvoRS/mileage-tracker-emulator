#!/usr/bin/env python3
"""Drive emulated trackers through a year's worth of awkward days.

Where tools/year_sim.py drives ordinary days, this one picks the days that go wrong:
drives across midnight, month ends and clock changes, tunnels, garages and city
streets with poor GPS reception, server outages, and the ten-minute idle power-off
with the car coming back at the worst moment.

Each group of days below runs on its own board, `<board>-<group>`, and the groups
run at the same time. Every drive has its own ignition window, and the firmware's
own idle power-off ends each one. Poor reception is written into the generated
routes as `sky` lines; the ignition and the server are switched by timed console
commands. Results go to `work/year/<board>-<group>/` and `state/<board>-<group>/`
(both gitignored). tools/fault_review.py then compares every drive with what the
board, the server and the viewer recorded.

Run from WSL or Linux, like the runner:

    python3 tools/fault_year.py --plan-only                  # print the drives, no emulator
    python3 tools/fault_year.py --fresh                      # every group
    python3 tools/fault_year.py --group gps-a --group idle   # only these
    python3 tools/fault_review.py                            # what was recorded
"""

import argparse
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
import os
from pathlib import Path
import random
import re
import subprocess
import sys
import time
from zoneinfo import ZoneInfo

import year_sim
from year_sim import LEAD_S, MI, ROOT, TAIL_S, SessionError, Stop

import gps_sim  # esp-emu/, which year_sim puts on the path

OFF, ON, WEAK, WORST, URBAN = "sky off", "sky on", "sky weak", "sky worst", "sky urban"
DOWN, UP = "server down", "server up"
IGNITION_OFF, IGNITION_ON = "usb off", "usb on"
POWER_ON = '"event":"power_on"'  # the board line that boots the chip again
IDLE_LIMIT_S = 1500  # wall seconds for the ten-minute idle power-off
POLL_DIVISOR = 20    # wait 1/20 of the emulated time left: safe up to 20x real time
MARKS = ("Idle on battery", "Preparing PMU power-off", "VBUS off for 10 s", "VBUS returned", "VBUS dipped", "RTC: ")


@dataclass
class Drive:
    """One ignition window. Each event is (when, seconds or fraction, what).

    "when" is "boot", "dep" (pulls away), "arr" (arrives) or "off" (ignition off) plus seconds,
    "frac" for a fraction of the drive, or "mid" for the park between two drives.
    "what" is a sky mode for the route or a console command for the runner.
    """
    minutes: float                    # rough driving time; 0 is ignition on without driving
    events: tuple = ()
    note: str = ""
    stop_min: int = 25                # ignition-off stop before the next window
    park_s: int = 0                   # split into two drives with a park of this length between them
    cold: bool = False                # the GPS lost its backup supply before this boot


def drive(minutes, *events, **options):
    return Drive(minutes, events, **options)


@dataclass
class FaultPlan(year_sim.DayPlan):
    skies: list = field(default_factory=list)      # [(leg index, mode)], in force from the start of that leg
    drives: list = field(default_factory=list)     # [{dep_s, arr_s, mi}], the true drives
    notes: list = field(default_factory=list)      # one per ignition window
    commands: list = field(default_factory=list)   # per window: [(route seconds, console command)]
    cold: list = field(default_factory=list)       # per window: the GPS starts without its backup

    def route_text(self, origin):
        header, *lines = super().route_text(origin).splitlines()
        first = 1  # the origin line comes before the legs
        for index, mode in reversed(self.skies):
            lines.insert(first + index, mode)
        return "\n".join([header, *lines]) + "\n"


def true_drives(legs):
    """The moving stretches between labelled parks. Red lights have no label and stay inside a drive."""
    schedule, out, current = year_sim.schedule_of(legs), [], None
    for leg, timed in zip(legs, schedule.legs, strict=True):
        if leg[0] == "park" and len(leg) > 2:
            if current is not None:
                out.append({"dep_s": current[0], "arr_s": timed[1] / 1000, "mi": (timed[2] - current[1]) / MI})
                current = None
        elif current is None:
            current = (timed[1] / 1000, timed[2])
    return out


def place_skies(legs, changes):
    """Split legs so each (route seconds, mode) change starts one. Returns the new legs and [(leg index, mode)].

    The two halves of a drive keep its heading and speed, so the car moves exactly as before.
    A change inside a turn moves to the nearer end of the turn, a few seconds away.
    """
    legs, skies = list(legs), []
    for at, mode in changes:
        schedule = year_sim.schedule_of(legs)
        starts = [timed[1] / 1000 for timed in schedule.legs] + [schedule.total_ms / 1000]
        index = max(i for i in range(len(legs)) if starts[i] <= at or i == 0)
        leg, into = legs[index], at - starts[index]
        if leg[0] == "turn":
            index += into > starts[index + 1] - at
        else:
            if leg[0] == "park":
                size, before = 1, round(into)
            else:
                size = 2
                before = round(schedule.progress(round(at * 1000))["distance_m"] - schedule.legs[index][2])
            if before >= leg[size]:
                index += 1
            elif before > 0:
                legs[index:index + 1] = [(*leg[:size], before, *leg[size + 1:]),
                                         (*leg[:size], leg[size] - before, *leg[size + 1:])]
                index += 1
        skies.append((index, mode))
    return legs, skies


def one_way(rng, minutes):
    """About `minutes` of driving away from home, in whole meters so the route file holds it exactly."""
    legs, _heading = year_sim.spur(rng, minutes * 0.62 * MI)
    return [(leg[0], leg[1], round(leg[2]), leg[3]) if leg[0] == "drive" else leg for leg in legs]


def plan_day(local, drives, tz, seed=""):
    """One route: the drives alternate out and back, and the first pulls away at `local` time."""
    rng = random.Random(f"2026:{local}:{seed}")
    items, out = [("park", LEAD_S, "boot")], None
    for i, item in enumerate(drives):
        if i:
            items.append(Stop("stop", seconds=drives[i - 1].stop_min * 60))
        if not item.minutes:
            items.append(("park", 180, "no drive"))
            continue
        if out is None:
            legs = out = one_way(rng, item.minutes)
        else:
            legs, out = year_sim.reverse_legs(out, rng), None
        items += legs
        if item.park_s:
            items += [("park", item.park_s, f"mid{i}"), *year_sim.reverse_legs(legs, rng)]
            out = None if out is not None else legs
    items.append(("park", TAIL_S, "home"))
    begin = datetime.fromisoformat(local).replace(tzinfo=tz).astimezone(timezone.utc) - timedelta(seconds=LEAD_S)
    base = year_sim.finish_plan(date.fromisoformat(local[:10]), "fault", begin, items)
    truth, schedule = true_drives(base.legs), year_sim.schedule_of(base.legs)
    changes, commands = {}, []
    for i, (item, (on, off)) in enumerate(zip(drives, base.windows, strict=True)):
        mine = [d for d in truth if on <= d["dep_s"] < off]
        marks = {"boot": on, "off": off, "dep": mine[0]["dep_s"] if mine else on,
                 "arr": mine[-1]["arr_s"] if mine else off}
        for leg, timed in zip(base.legs, schedule.legs, strict=True):
            if leg[0] == "park" and leg[2:] == (f"mid{i}",):
                marks["mid"] = timed[1] / 1000
        changes[on] = ON  # every window starts under a clear sky unless it says otherwise
        timed_commands = [(off, IGNITION_OFF)]
        for when, value, what in item.events:
            at = marks["dep"] + value * (marks["arr"] - marks["dep"]) if when == "frac" else marks[when] + value
            if what.startswith("sky "):
                changes[at] = what
            else:
                timed_commands.append((round(at, 1), what))
        commands.append(sorted(timed_commands, key=lambda c: c[0]))
    wanted, mode = [], ON
    for at in sorted(changes):
        if changes[at] != mode:
            mode = changes[at]
            wanted.append((at, mode))
    legs, skies = place_skies(base.legs, wanted)
    truth = true_drives(legs)
    return FaultPlan(day=base.day, kind=base.kind, start_utc=base.start_utc, legs=legs, windows=base.windows,
                     planned_mi=base.planned_mi, trips=len(truth), route_s=base.route_s, skies=skies, drives=truth,
                     notes=[d.note for d in drives], commands=commands, cold=[d.cold for d in drives])


def car_returns(*seconds):
    """The ignition comes back this long after it went off, close to the ten-minute idle power-off."""
    return [drive(5, ("mid", 20, IGNITION_OFF), ("mid", 20 + s, IGNITION_ON), park_s=760,
                  note=f"car back {s} s after ignition off") for s in seconds]


def noisy_garage(count):
    return [drive(6, ("arr", -60, WORST), stop_min=120, note="noisy garage at arrival, worst sky")] * count


def mixed_days(number):
    """Every drive draws a time of day, a GPS problem and a server problem."""
    gps = {
        "good GPS": (),
        "tunnel": (("frac", 0.4, OFF), ("frac", 0.55, ON)),
        "weak sky at arrival": (("arr", -100, WEAK),),
        "no sky for the first minute": (("boot", 0, OFF), ("dep", 60, ON)),
        "city streets": (("frac", 0.2, URBAN), ("frac", 0.8, ON)),
        "weak sky at the start": (("boot", 0, WEAK), ("dep", 100, ON)),
        "worst sky at arrival": (("arr", -80, WORST),),
    }
    server = {
        "server up": (),
        "server down": (("boot", 0, DOWN),),
        "503 until 200 s after ignition off": (("boot", 0, "server error on"), ("off", 200, "server error off")),
        "server down at arrival, back 7 min after ignition off": (("arr", -60, DOWN), ("off", 420, UP)),
    }
    rng = random.Random(f"mix{number}")
    days = []
    for k in range(5):
        clock = rng.choice(("23:45", "23:50", "18:50", "07:30", "12:15"))
        drives = []
        for _ in range(1 + k % 2):
            sky, net = rng.choice(["good GPS", *gps]), rng.choice(["server up", *server])  # good ones twice as often
            drives.append(drive(rng.randint(10, 20), *gps[sky], *server[net], note=f"{sky}; {net}"))
        days.append((f"2026-{number + 7:02d}-{5 + 2 * k:02d}T{clock}", drives))
    return days


GROUPS = {
    # The clock changes are the ones in the United States.
    "midnight": [
        ("2025-12-31T23:50", [drive(20, note="New Year's Eve into 2026"), drive(15, note="home after midnight")]),
        ("2026-01-31T23:52", [drive(16, note="local month end")]),
        ("2026-02-28T17:52", [drive(16, note="UTC month end")]),
        ("2026-03-08T01:50", [drive(20, note="clocks go forward at 2 am")]),
        ("2026-06-30T23:56", [drive(12, note="quarter end; leaves 4 min before midnight")]),
        ("2026-11-01T01:48", [drive(20, note="clocks go back at 2 am"),
                              drive(12, note="second pass through the 1 am hour")]),
        ("2026-11-03T23:20", [drive(75, note="long drive across midnight")]),
        ("2026-11-10T08:00", noisy_garage(3)),
    ],
    "gps-a": [
        ("2026-04-06T08:00", [
            drive(15, ("boot", 0, OFF), ("dep", 45, ON), note="garage start: no sky until 45 s into the drive"),
            drive(15, ("dep", 360, OFF), ("dep", 420, ON), note="1-minute tunnel")]),
        ("2026-04-07T08:00", [
            drive(20, ("dep", 300, OFF), ("dep", 540, ON), note="4-minute tunnel"),
            drive(24, ("dep", 240, OFF), ("dep", 660, ON), note="7 min without sky: over the 5-minute limit")]),
        ("2026-04-08T08:00", [
            drive(18, ("dep", 240, URBAN), ("dep", 720, ON), note="8 min of city streets"),
            drive(18, ("dep", 300, WEAK), ("dep", 510, ON), note="3.5 min of weak sky mid-drive")]),
        ("2026-04-20T08:00", car_returns(606, 607)),
    ],
    "gps-b": [
        ("2026-04-13T08:00", [
            drive(15, ("arr", -120, WEAK), note="weak sky for the last 2 min and parked"),
            drive(15, ("arr", -90, WORST), note="worst sky for the last 90 s and parked")]),
        ("2026-04-14T08:00", [
            drive(15, ("boot", 0, OFF), ("dep", 60, ON), cold=True,
                  note="GPS lost its backup supply, no sky for the first minute"),
            drive(15, ("boot", 0, WEAK), ("dep", 120, ON), note="weak sky for the first 2 min")]),
        ("2026-04-15T08:00", [
            drive(15, ("arr", -100, OFF), note="into a garage: no sky for the last 100 s"),
            drive(15, ("boot", 0, URBAN), note="city streets for the whole drive")]),
        ("2026-04-16T08:00", [drive(15, ("boot", 0, WEAK), note="weak sky for the whole drive")]),
        ("2026-04-20T08:00", noisy_garage(3)),
    ],
    "server": [
        ("2026-05-04T08:00", [drive(12, ("boot", 0, DOWN), note="server down"),
                              drive(12, ("boot", 0, DOWN), note="server down")]),
        ("2026-05-05T08:00", [drive(12, ("boot", 0, DOWN), note="server down, third drive"),
                              drive(12, note="server back at this boot: 4 to send")]),
        ("2026-05-06T08:00", [
            drive(12, ("boot", 0, "server error on"), ("off", 240, "server error off"),
                  note="503 until 4 min into the idle wait"),
            drive(12, ("boot", 0, "server token wrong"), note="401 until power-off")]),
        ("2026-05-07T08:00", [
            drive(12, ("boot", 0, "server delay 8"), ("off", 300, "server delay off"),
                  note="replies later than the timeout"),
            drive(12, ("arr", -120, DOWN), ("off", 480, UP),
                  note="down at arrival, back 2 min before the idle power-off")]),
        ("2026-05-08T08:00", [drive(6, note="next boot after the outage: 2 to send")]),
        ("2026-05-09T08:00", noisy_garage(2)),
    ],
    "idle": [
        ("2026-07-06T08:00", [drive(10, note="plain idle power-off"),
                              drive(0, note="ignition on 3 min, no driving")]),
        ("2026-07-07T08:00", [
            drive(8, ("mid", 20, IGNITION_OFF), ("mid", 260, IGNITION_ON), park_s=330, note="4-minute fuel stop"),
            drive(8, ("mid", 20, IGNITION_OFF), ("mid", 600, IGNITION_ON), park_s=760,
                  note="car back 20 s before the idle power-off")]),
        ("2026-07-08T08:00", car_returns(609, 612)),
        ("2026-07-09T08:00", [
            drive(12, ("boot", 20, IGNITION_OFF), ("boot", 24, IGNITION_ON), ("frac", 0.5, IGNITION_OFF),
                  ("frac", 0.505, IGNITION_ON), note="4 s power dips at cranking and mid-drive"),
            drive(10, note="plain idle power-off")]),
        ("2026-07-20T08:00", car_returns(612, 614)),
        ("2026-07-21T08:00", car_returns(612, 614)),
    ],
    "mix-1": [*mixed_days(1), ("2026-08-20T08:00", car_returns(608, 609)), ("2026-08-21T08:00", car_returns(609, 610))],
    "mix-2": [*mixed_days(2), ("2026-09-20T08:00", car_returns(610, 611)), ("2026-09-21T08:00", car_returns(611, 613))],
    "mix-3": [*mixed_days(3), ("2026-10-20T08:00", noisy_garage(3))],
}


def plan_group(name, tz):
    return [plan_day(local, drives, tz, seed=name) for local, drives in GROUPS[name]]


class FaultRunner(year_sim.YearRunner):
    """The year runner with timed console commands, waiting out the real idle power-off."""

    def runner_command(self, route, **options):
        command = super().runner_command(route, **options)
        if self.args.server_python:
            command += ["--server-python", str(self.args.server_python)]
        return command

    def run_session(self, plan, index, route, record, *, fresh_start=None, advance_to=None):
        label = f"{plan.day} drive {index + 1}/{len(plan.windows)}"
        if not fresh_start:
            year_sim.set_saved_usb(self.state, True)
        if plan.cold[index]:
            gps_sim.save_backup_lost(self.state / "gps_backup.json", True)
        driver = self.scenario.RunnerDriver(self.runner_command(route, fresh_start=fresh_start, advance_to=advance_to),
                                            ROOT, quit_timeout=60)
        errors = year_sim.ErrorLines(first_boot=bool(fresh_start))
        session = {"drive": index + 1, "note": plan.notes[index], "started": [], "finalized": [], "uploaded": [],
                   "firmware": [], "upload_failed": 0, "failures": {}, "errors": errors.examples, "error_count": 0,
                   "codes": {}, "powered_off": False, "power_offs": 0, "commands": [], "marks": []}
        record["sessions"].append(session)
        seen, ready, elapsed = 0, False, None

        def scan():
            nonlocal seen, ready
            while seen < len(driver.events):
                stream, text = driver.events[seen]
                seen += 1
                if stream == "serial":
                    ready = ready or bool(year_sim.SETUP_DONE.search(text))
                    if m := year_sim.TRIP_STARTED.search(text):
                        session["started"].append(m.group(1))
                    elif m := year_sim.TRIP_FINALIZED.search(text):
                        session["finalized"].append([m.group(1), float(m.group(2))])
                        session["firmware"].append(float(m.group(2)))
                    elif m := year_sim.UPLOAD_OK.search(text):
                        session["uploaded"].append(m.group(1))
                    elif year_sim.UPLOAD_FAIL.search(text):
                        session["upload_failed"] += 1
                        status = text.split("-> HTTP ")[1].split()[0]
                        session["failures"][status] = session["failures"].get(status, 0) + 1
                    errors.scan(text)
                    for code in year_sim.EVENT_CODE.findall(text):
                        session["codes"][code] = session["codes"].get(code, 0) + 1
                    if any(mark in text for mark in MARKS):
                        session["marks"].append([elapsed, text[:120]])
                elif stream == "runner" and year_sim.CHIP_STOPPED in text:
                    session["powered_off"] = True
                    session["power_offs"] += 1
                    session["marks"].append([elapsed, "chip stopped"])
                elif stream == "board" and POWER_ON in text:
                    # The chip can stop just before "usb on" arrives, and the runner reports that after its reply.
                    session["powered_off"] = False

        def spend(seconds):
            end = time.monotonic() + seconds
            while (left := end - time.monotonic()) > 0:
                driver.pump(timeout=min(0.1, left))
                scan()
                if driver._exited():
                    raise SessionError(f"{label}: runner exited")

        def now():
            """The route time. The GPS simulator doesn't answer while it starts or while the chip is off."""
            nonlocal elapsed
            give_up = time.monotonic() + (self.args.build_timeout if elapsed is None else 60)
            while True:
                try:
                    elapsed = round(self.gps_elapsed_s(driver, deadline, label), 1)
                    return elapsed
                except self.scenario.StepFailure:
                    spend(0.5)
                    if elapsed is not None and session["powered_off"]:
                        return elapsed
                    if time.monotonic() > give_up:
                        raise

        try:
            driver.start()
            driver.wait_ready(self.args.build_timeout, label)
            deadline = time.monotonic() + 24 * 3600
            now()
            begun = time.monotonic()
            for at, command in plan.commands[index]:
                stalled = time.monotonic() + 3600
                while (current := now()) < at and not session["powered_off"]:
                    if not ready and time.monotonic() - begun > 300:
                        raise SessionError(f"{label}: no firmware setup")
                    if time.monotonic() > stalled:
                        raise SessionError(f"{label}: stuck before {command!r}")
                    spend(min(4.0, max(0.05, (at - current) / POLL_DIVISOR)))
                if session["powered_off"] and command != IGNITION_ON:
                    session["commands"].append([at, None, command])  # the board was already off
                    continue
                reply = driver.send_command(command, "ok", None, 30, deadline, label)
                session["commands"].append([at, current, command, reply[:60]])
                if command == IGNITION_ON:
                    scan()  # a power-off just before this belongs to the boot that has ended
                    session["powered_off"] = False
            end = time.monotonic() + IDLE_LIMIT_S
            while not session["powered_off"]:
                now()
                spend(0.5)
                if time.monotonic() > end:
                    raise SessionError(f"{label}: no idle power-off")
            session["off_at"] = elapsed
            driver.send_command("quit", "ok", None, 30, deadline, label, is_quit=True)
        finally:
            scan()
            driver.stop()
            scan()
            errors.close()
            session["error_count"] = errors.count
            session["route_start_ns"] = (year_sim.world_state(self.state) or {}).get("route_start_ns")
        return session

    def run_day(self, plan, first_ever):
        record = super().run_day(plan, first_ever)
        # Late uploads are part of the plan here, so the day's trip count says nothing; the review checks each drive.
        record["anomalies"] = [a for a in record["anomalies"] if not a.startswith("expected ")]
        return record | {"drives": plan.drives, "windows": plan.windows}


def print_plan(name, plans, tz):
    print(f"\n{name}")
    for plan in plans:
        print(f"  {plan.day}: {plan.planned_mi:.1f} mi, route {plan.route_s / 60:.0f} min")
        for (on, off), note, commands in zip(plan.windows, plan.notes, plan.commands, strict=True):
            print(f"    {note}")
            for d in plan.drives:
                if on <= d["dep_s"] < off:
                    leave, arrive = (plan.start_utc + timedelta(seconds=d[k]) for k in ("dep_s", "arr_s"))
                    print(f"      {leave.astimezone(tz):%m-%d %H:%M:%S %Z} to {arrive.astimezone(tz):%m-%d %H:%M:%S %Z}, "
                          f"{d['mi']:.2f} mi")
            print("      " + ", ".join(f"{at:.0f} s {command}" for at, command in commands))


def run_group(args, name, tz):
    plans = plan_group(name, tz)
    args.board = f"{args.board}-{name}"
    args.start, args.end, args.seed, args.rest_day, args.park_off = plans[0].day, plans[-1].day, 2026, "none", "idle"
    try:
        if args.fresh:
            year_sim.delete_board(args.board)
        FaultRunner(args).run(plans)
    except KeyboardInterrupt:
        year_sim.print_stopped(args)
        return 130
    return 0


def stop_files(board, names):
    """The file that stops every group, then each group's own."""
    return [ROOT / "work/year" / folder / "stop" for folder in (board, *(f"{board}-{name}" for name in names))]


def run_groups(args, names):
    """Run each group in its own process and wait for them all."""
    logs = ROOT / "work/year" / args.board
    options = ["--board", args.board, "--display-tz", args.display_tz, "--origin", args.origin,
               "--build-timeout", str(args.build_timeout), "--stop-file", args.stop_file]
    for flag, value in (("--tracker-dir", args.tracker_dir), ("--server-python", args.server_python)):
        if value:
            options += [flag, str(value)]
    children = []
    try:
        if args.fresh:  # all of them now: stopping during the staggered start must leave no old results
            for name in names:
                year_sim.delete_board(f"{args.board}-{name}")
        for i, name in enumerate(names):
            if i:
                time.sleep(args.stagger)  # keeps the firmware builds from all compiling at once
            with (logs / f"{name}.console.log").open("a", encoding="utf-8") as log:
                children.append((name, subprocess.Popen(
                    [sys.executable, "-u", str(Path(__file__).resolve()), "--group", name, *options],
                    cwd=str(ROOT), stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)))
            print(f"Started {name}", flush=True)
        failed = [name for name, process in children if process.wait()]
    except KeyboardInterrupt:
        for _name, process in children:
            process.terminate()  # not SIGINT, which may be ignored
        for _name, process in children:
            process.wait()
        if args.fresh:  # it may have stopped part-way through the deleting
            for name in names[len(children):]:
                year_sim.delete_board(f"{args.board}-{name}")
        year_sim.print_stopped(args)
        return 130
    if failed:
        print(f"Groups that stopped with an error: {', '.join(failed)} "
              f"(see work/year/{args.board}/<group>.console.log)")
    for stop in filter(Path.exists, stop_files(args.board, names)):
        print(f"Stopped between days. Remove {stop} and run without --fresh to continue.")
    print("Compare the drives with what was recorded: python3 tools/fault_review.py"
          + (f" --board {args.board}" if args.board != "faults" else "")
          + "".join(f" --group {name}" for name in names if len(names) < len(GROUPS)))
    return int(bool(failed))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--board", default="faults", help="Board name prefix (default: faults)")
    parser.add_argument("--group", action="append", choices=list(GROUPS), help="Run only this group; repeatable")
    parser.add_argument("--display-tz", default="America/Chicago",
                        help="Zone of the departure times. The clock-change days are US dates")
    parser.add_argument("--origin", default="45 -93 260", help="Whole-degree route origin: <lat> <lon> [alt_m]")
    parser.add_argument("--tracker-dir", type=Path, default=os.environ.get("TRACKER_DIR"))
    parser.add_argument("--server-python", type=Path, default=os.environ.get("SERVER_PYTHON"))
    parser.add_argument("--build-timeout", type=float, default=1800, help="Wall seconds for a runner start")
    parser.add_argument("--stagger", type=float, default=25, help="Wall seconds between board starts")
    parser.add_argument("--fresh", action="store_true", help="Delete these groups' state and results first")
    parser.add_argument("--stop-file", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--plan-only", action="store_true", help="Print the drives and exit")
    args = parser.parse_args(argv)
    if not re.fullmatch(r"-?\d{1,2} -?\d{1,3}( \d{1,5})?", args.origin):
        parser.error("--origin must be whole degrees: <lat> <lon> [alt_m]")
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,22}", args.board):
        parser.error("--board must be up to 23 lowercase letters, digits, - or _")
    names = list(dict.fromkeys(args.group or GROUPS))
    tz = ZoneInfo(args.display_tz)
    if args.plan_only:
        for name in names:
            print_plan(name, plan_group(name, tz), tz)
        return 0
    if not args.stop_file:  # a group started by run_groups has one, and was checked there
        shared, *own = stop_files(args.board, names)
        for stop in [shared] if args.fresh else [shared, *own]:  # --fresh deletes the groups' own folders
            if stop.exists():
                raise SystemExit(f"{stop} is still there from an earlier stop; remove it and run the command again")
        shared.parent.mkdir(parents=True, exist_ok=True)  # so the file can be made there
        args.stop_file = str(shared)
    year_sim.stop_on_signals()
    if len(names) == 1:
        return run_group(args, names[0], tz)
    return run_groups(args, names)


if __name__ == "__main__":
    raise SystemExit(main())
