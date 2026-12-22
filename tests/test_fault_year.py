"""Unit tests for tools/fault_year.py and tools/fault_review.py (no emulator required)."""

from argparse import Namespace
import contextlib
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
for folder in ("tools", "esp-emu"):
    if str(ROOT / folder) not in sys.path:
        sys.path.insert(0, str(ROOT / folder))

import fault_review  # noqa: E402
import fault_year  # noqa: E402
from fault_year import OFF, ON, URBAN, WEAK, drive  # noqa: E402
from web_ui import RouteSchedule  # noqa: E402
import year_sim  # noqa: E402

TZ = ZoneInfo("America/Chicago")
ORIGIN = "45 -93 260"


def sky_times(text):
    """(route seconds, mode) of each sky line, from the generated route file itself."""
    legs, skies = [], []
    for line in text.splitlines()[2:]:
        (skies.append((len(legs), line)) if line.startswith("sky ") else legs.append(line))
    schedule = RouteSchedule.parse("t", "\n".join(legs))
    return [(schedule.legs[index][1] / 1000, mode) for index, mode in skies]


class PlanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.groups = {name: fault_year.plan_group(name, TZ) for name in fault_year.GROUPS}

    def test_a_plan_is_the_same_every_time(self):
        again = fault_year.plan_group("mix-2", TZ)
        self.assertEqual([p.route_text(ORIGIN) for p in again], [p.route_text(ORIGIN) for p in self.groups["mix-2"]])

    def test_days_run_forwards_and_lie_in_the_past(self):
        for name, plans in self.groups.items():
            for a, b in zip(plans, plans[1:], strict=False):
                self.assertLess(a.start_utc + timedelta(seconds=a.route_s + 900), b.start_utc, name)
            self.assertLess(plans[-1].day.isoformat(), "2026-12")

    def test_the_route_file_holds_the_planned_drives(self):
        for plans in self.groups.values():
            for plan in plans:
                schedule = RouteSchedule.parse("t", plan.route_text(ORIGIN))
                self.assertAlmostEqual(schedule.total_dist_m, sum(d["mi"] for d in plan.drives) * year_sim.MI, delta=0.01)
                self.assertAlmostEqual(schedule.total_ms / 1000, plan.route_s, delta=0.05)
                self.assertEqual(sum(bool(on <= d["dep_s"] < off) for on, off in plan.windows for d in plan.drives),
                                 len(plan.drives))

    def test_midnight_drives_cross_midnight_and_the_clock_changes(self):
        def local(plan, d, key):
            return (plan.start_utc + timedelta(seconds=d[key])).astimezone(TZ)
        plans = {p.day.isoformat(): p for p in self.groups["midnight"]}
        for day in ("2025-12-31", "2026-01-31", "2026-06-30", "2026-11-03"):
            first = plans[day].drives[0]
            self.assertNotEqual(local(plans[day], first, "dep_s").date(), local(plans[day], first, "arr_s").date(), day)
        for day in ("2026-03-08", "2026-11-01"):
            first = plans[day].drives[0]
            self.assertNotEqual(local(plans[day], first, "dep_s").utcoffset(),
                                local(plans[day], first, "arr_s").utcoffset(), day)

    def test_sky_changes_reach_the_route_at_the_planned_time(self):
        plan = fault_year.plan_day("2026-04-07T08:00", [
            drive(20, ("dep", 300, OFF), ("dep", 540, ON)), drive(15, ("boot", 0, WEAK), ("arr", -90, URBAN))], TZ)
        first, second = plan.drives
        on = plan.windows[1][0]
        expected = [(first["dep_s"] + 300, OFF), (first["dep_s"] + 540, ON), (on, WEAK), (second["arr_s"] - 90, URBAN)]
        got = sky_times(plan.route_text(ORIGIN))
        self.assertEqual([mode for _, mode in got], [mode for _, mode in expected])
        for (at, _), (want, mode) in zip(got, expected, strict=True):
            self.assertAlmostEqual(at, want, delta=4 if mode in (OFF, ON) else 1.5)  # a turn may shift it a little

    def test_the_next_ignition_starts_under_a_clear_sky(self):
        plan = fault_year.plan_day("2026-04-07T08:00", [drive(10, ("arr", -60, WEAK)), drive(10)], TZ)
        self.assertEqual(sky_times(plan.route_text(ORIGIN))[-1], (plan.windows[1][0], ON))

    def test_splitting_a_leg_does_not_change_the_drive(self):
        legs = [("park", 60, "boot"), ("drive", 0, 1500, 40), ("turn", 90, 20, 15), ("drive", 90, 900, 30),
                ("park", 30), ("drive", 90, 700, 45), ("park", 30, "home")]
        before = year_sim.schedule_of(legs)
        for at in range(0, int(before.total_ms / 1000), 3):
            after = year_sim.schedule_of(fault_year.place_skies(legs, [(at, OFF)])[0])
            self.assertAlmostEqual(after.total_ms, before.total_ms, delta=2)
            for ms in range(0, before.total_ms, 7000):
                self.assertAlmostEqual(after.progress(ms)["distance_m"], before.progress(ms)["distance_m"], delta=0.2)

    def test_a_split_park_still_separates_the_drives(self):
        plan = fault_year.plan_day("2026-04-07T08:00", [drive(10), drive(10, ("boot", 0, OFF))], TZ)
        self.assertEqual(len(plan.drives), 2)


class FakeDriver:
    """Replies like the runner, with the route clock moving on at each question."""
    step = 40.0

    def __init__(self, *_args, **_kwargs):
        self.events, self.sent, self.at, self.off_at = [("serial", "Setup complete. Logging trips.")], [], 0.0, None
        type(self).last = self

    def start(self): pass
    def stop(self): pass
    def pump(self, timeout=0.0): pass
    def wait_ready(self, *_args): pass
    def _exited(self): return False

    def send_command(self, command, _expect, _match, _timeout, _deadline, _label, *, is_quit=False):
        if command == "gps status":
            self.at += self.step
            if self.off_at is not None and self.at - self.off_at > 600:
                self.events.append(("runner", year_sim.CHIP_STOPPED))
                self.off_at = None
            return "ok " + json.dumps({"elapsed_ms": self.at * 1000})
        self.sent.append(command)
        if command.startswith("usb "):
            self.off_at = self.at if command == "usb off" else None
        return f"ok {command}"


class LateStop(FakeDriver):
    """The chip stops just before "usb on" arrives, and the runner reports that after its reply."""
    late = ()

    def send_command(self, command, *args, **kwargs):
        self.events += self.late
        self.late = ()
        if command == "usb on":
            self.late = [("board", '{"event":"power_off","reason":"pmu_shutdown"}'),
                         ("runner", year_sim.CHIP_STOPPED), ("board", '{"event":"power_on","reason":"usb"}')]
        return super().send_command(command, *args, **kwargs)


class SessionTests(unittest.TestCase):
    def run_first(self, *drives, driver=FakeDriver):
        plan = fault_year.plan_day("2026-07-08T08:00", list(drives), TZ)
        with tempfile.TemporaryDirectory() as temp:
            runner = fault_year.FaultRunner(Namespace(board="b", tracker_dir=None, server_python=None,
                                                      display_tz="UTC", build_timeout=5))
            runner.state = Path(temp)
            runner.scenario = Namespace(RunnerDriver=driver, StepFailure=RuntimeError)
            with mock.patch.object(fault_year.time, "monotonic", side_effect=iter(n / 50 for n in range(10**6))):
                session = runner.run_session(plan, 0, Path("r.route"), {"sessions": []}, fresh_start="x")
            cold = (Path(temp) / "gps_backup.json").exists()
        return plan, session, cold

    def test_commands_go_out_in_order_and_the_idle_power_off_ends_the_session(self):
        plan, session, cold = self.run_first(
            drive(10, ("boot", 0, "server down"), ("off", 300, "server up"), ("off", 900, "server down")))
        self.assertEqual(FakeDriver.last.sent[:3], ["server down", "usb off", "server up"])
        self.assertEqual(session["commands"][-1][1:], [None, "server down"])  # the board was already off
        self.assertEqual(session["power_offs"], 1)
        self.assertAlmostEqual(fault_review.idle_seconds(session), 600, delta=2 * FakeDriver.step + 1)
        self.assertFalse(cold)

    def test_a_car_that_returns_after_the_power_off_boots_the_board_again(self):
        _plan, session, _cold = self.run_first(*fault_year.car_returns(700))
        self.assertEqual(FakeDriver.last.sent, ["usb off", "usb on", "usb off", "quit"])
        self.assertEqual(session["power_offs"], 2)

    def test_a_power_off_just_before_the_car_returns_does_not_end_the_session(self):
        class LateLine(FakeDriver):
            """The chip stops while "usb on" is on its way, so its line is read after the command."""
            def send_command(self, command, *args, **kwargs):
                if command == "usb on":
                    self.events.append(("runner", year_sim.CHIP_STOPPED))
                return super().send_command(command, *args, **kwargs)

        _plan, session, _cold = self.run_first(*fault_year.car_returns(595), driver=LateLine)
        self.assertEqual(session["power_offs"], 2)
        self.assertEqual([c[2] for c in session["commands"] if c[1] is not None], ["usb off", "usb on", "usb off"])

    def test_a_power_off_reported_after_the_reply_does_not_end_the_session(self):
        _plan, session, _cold = self.run_first(*fault_year.car_returns(595), driver=LateStop)
        self.assertEqual(session["power_offs"], 2)
        self.assertEqual([c[2] for c in session["commands"] if c[1] is not None], ["usb off", "usb on", "usb off"])

    def test_a_cold_drive_loses_the_gps_backup_before_the_boot(self):
        self.assertTrue(self.run_first(drive(10, cold=True))[2])


class GroupTests(unittest.TestCase):
    deleting = None  # stands in for year_sim.delete_board

    def main(self, *options, stop=None, during=None):
        """The status and output of a run without boards, with `stop` left over or made `during` the run."""
        def run(*_args, **_kwargs):
            self.folder_made = (root / "work/year/faults").is_dir()
            if during:
                (root / during).parent.mkdir(parents=True, exist_ok=True)
                (root / during).touch()
            return mock.DEFAULT

        out = io.StringIO()
        with tempfile.TemporaryDirectory() as temp, mock.patch.object(fault_year, "ROOT", Path(temp)), \
                mock.patch.object(year_sim, "delete_board", side_effect=self.deleting) as self.delete, \
                mock.patch.object(fault_year, "FaultRunner", side_effect=run) as self.runner, \
                mock.patch.object(fault_year.subprocess, "Popen", side_effect=run) as self.popen, \
                contextlib.redirect_stdout(out):
            self.popen.return_value.wait.return_value = 0
            root = Path(temp)
            if stop:
                (root / stop).parent.mkdir(parents=True)
                (root / stop).touch()
            return fault_year.main(["--stagger", "0", *options]), out.getvalue()

    def assert_refused(self, *options, stop):
        with self.subTest(options=options, stop=stop):
            with self.assertRaisesRegex(SystemExit, "remove it"):
                self.main(*options, stop=stop)
            for started in (self.delete, self.runner, self.popen):
                started.assert_not_called()

    def test_a_leftover_stop_file_is_an_error_and_keeps_the_results(self):
        shared, own = "work/year/faults/stop", "work/year/faults-idle/stop"
        for groups in ((), ("--group", "idle")):
            self.assert_refused(*groups, stop=shared)
            self.assert_refused(*groups, "--fresh", stop=shared)
            self.assert_refused(*groups, stop=own)
            self.main(*groups, "--fresh", stop=own)  # deleted with the group's results
            self.assertTrue(self.delete.called)
        self.assertEqual(self.main("--group", "gps-a", stop=own)[0], 0)  # not a group of this run

    def test_a_stop_while_deleting_ends_cleanly_with_every_group_deleted(self):
        for stop_at, groups in ((1, ["idle"]), (2, ["idle", "server", "gps-a"])):
            deleted = []

            def delete(board, deleted=deleted, stop_at=stop_at):
                deleted.append(board)
                if len(deleted) == stop_at:
                    raise KeyboardInterrupt
            with self.subTest(groups=groups), mock.patch.object(self, "deleting", delete):
                status, text = self.main("--fresh", *[word for name in groups for word in ("--group", name)])
                self.assertEqual(status, 130)
                self.assertIn("Stopped", text)
                self.assertEqual(set(deleted), {f"faults-{name}" for name in groups})
                self.runner.assert_not_called()
                self.popen.assert_not_called()

    def test_one_group_watches_the_shared_stop_file(self):
        self.main("--group", "idle")
        self.assertTrue(self.folder_made)  # or the file couldn't be made there
        self.assertEqual(Path(self.runner.call_args.args[0].stop_file).parts[-4:], ("work", "year", "faults", "stop"))

    def test_the_stop_message_never_suggests_deleting_the_results(self):
        for fresh in (True, False):  # a group started with others isn't told about --fresh
            with tempfile.TemporaryDirectory() as temp, mock.patch.object(year_sim, "ROOT", Path(temp)), \
                    mock.patch.object(year_sim, "write_summary"), contextlib.redirect_stdout(io.StringIO()) as out:
                stop = Path(temp) / "stop"
                stop.touch()
                fault_year.FaultRunner(Namespace(board="b", end=None, fresh=fresh, stop_file=str(stop))).run(
                    [fault_year.plan_day("2026-07-08T08:00", [drive(10)], TZ)])
            self.assertIn("run again without --fresh to continue", out.getvalue())

    def test_a_group_started_with_others_stops_quietly(self):
        """A stop file made during the staggered start is a stop, not one left over from before."""
        self.assertEqual(self.main("--group", "idle", "--stop-file", "s", stop="work/year/faults/stop")[0], 0)
        self.assertEqual(self.runner.call_args.args[0].stop_file, "s")

    def test_a_group_stopped_by_its_own_file_is_named_at_the_end(self):
        _status, text = self.main("--group", "idle", "--group", "server", during="work/year/faults-idle/stop")
        self.assertRegex(text, r"Stopped between days\. Remove \S*faults-idle\Sstop")


class ReviewTests(unittest.TestCase):
    ROUTE = ("origin 45 -93 260\npark 60  # boot\ndrive 0 5000m 45\npark 1500  # stop\ndrive 180 5000m 45\n"
             "park 30  # home\n")

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.work = self.root / "work/year/faults-idle"
        self.data = self.root / "state/faults-idle/data/2026-04"
        (self.work / "routes").mkdir(parents=True)
        self.data.mkdir(parents=True)
        (self.work / "settings.json").write_text('{"display_tz": "UTC"}')
        (self.work / "routes/2026-04-06.route").write_text(self.ROUTE)
        self.route = RouteSchedule.parse("t", self.ROUTE)
        self.base = datetime(2026, 4, 6, 8, tzinfo=timezone.utc)
        starts = [leg[1] / 1000 for leg in self.route.legs]
        self.drives = [{"dep_s": starts[1], "arr_s": starts[2], "mi": 5000 / year_sim.MI},
                       {"dep_s": starts[3], "arr_s": starts[4], "mi": 5000 / year_sim.MI}]
        self.windows = [(0.0, starts[2] + 20), (starts[3] - 60, starts[4] + 50)]

    def trip(self, start, end, *, skip=(), miles=None):
        """A trip recorded once a second along the route, leaving out the times in `skip`."""
        first = self.base + timedelta(seconds=start)
        name = first.strftime("%Y-%m-%dT%H-%M-%SZ")
        points = []
        for second in range(int(start), int(end) + 1):
            if not any(a < second < b for a, b in skip):
                north = self.route.progress(second * 1000)["distance_m"]
                north = min(north, 10000 - north)
                stamp = (self.base + timedelta(seconds=second)).strftime("%Y-%m-%dT%H:%M:%SZ")
                points.append(f'<trkpt lat="{45 + north / 111194.93:.7f}" lon="-93"><time>{stamp}</time></trkpt>')
        (self.data / f"{name}.gpx").write_text(f"<gpx><trk><trkseg>{''.join(points)}</trkseg></trk></gpx>")
        road = [self.route.progress(t * 1000)["distance_m"] for t in (start, end)]
        (self.data / f"{name}.json").write_text(json.dumps({
            "trip_id": name, "gpx_file": f"{name}.gpx", "start_time": first.isoformat(), "gpx_sha256": name,
            "end_time": (self.base + timedelta(seconds=end)).isoformat(),
            "distance_miles": (road[1] - road[0]) / year_sim.MI if miles is None else miles}))
        return name

    def review(self, firmware=((3.11,), (3.11,)), viewer=None):
        sessions = [{"drive": i + 1, "note": "n", "uploaded": 1, "failures": {}, "errors": [], "power_offs": 1,
                     "off_at": off + 609.0, "commands": [[off, off, "usb off", "ok"]], "marks": [],
                     "firmware": list(firmware[i]), "route_start_ns": int(self.base.timestamp() * 1e9)}
                    for i, (_on, off) in enumerate(self.windows)]
        (self.work / "days.jsonl").write_text(json.dumps(
            {"date": "2026-04-06", "anomalies": [], "drives": self.drives, "windows": self.windows,
             "sessions": sessions}) + "\n")
        with mock.patch.object(fault_review, "viewer_miles", return_value=viewer):
            result = fault_review.review_board("faults-idle", ["2026-04-06"], root=self.root,
                                               viewer=None if viewer is None else ("a", "b"))
        fault_review.format_board(result, [])  # must not fail on any of these
        return result, [d for s in result["sessions"] for d in s["drives"]]

    def full(self, index, **options):
        return self.trip(round(self.drives[index]["dep_s"]), round(self.drives[index]["arr_s"]) + 1, **options)

    def test_two_good_drives_raise_no_flag(self):
        self.full(0), self.full(1)
        result, drives = self.review()
        self.assertFalse(fault_review.flagged(result))
        self.assertEqual([d["firmware_mi"] for d in drives], [3.11, 3.11])
        self.assertAlmostEqual(result["sessions"][0]["idle_s"], 609)

    def test_a_late_start_shows_the_miles_missed_before_it(self):
        self.trip(round(self.drives[0]["dep_s"]) + 100, round(self.drives[0]["arr_s"]) + 1)
        self.full(1)
        _result, (first, second) = self.review()
        self.assertEqual((first["flags"], second["flags"]), (["miles"], []))
        self.assertAlmostEqual(first["missed_before_mi"], first["route_mi"] - first["recorded_mi"], places=2)

    def test_a_gap_is_listed_with_the_road_miles_in_it(self):
        self.full(0, skip=[(120, 160)]), self.full(1)
        _result, (first, _second) = self.review()
        (gap,) = first["gaps"]
        self.assertEqual((gap["at_s"], gap["seconds"]), (120, 40))
        self.assertAlmostEqual(gap["road_mi"], gap["straight_mi"], places=2)
        self.assertGreater(gap["road_mi"], 0.3)

    def test_missing_split_and_extra_trips_are_flagged(self):
        middle = round((self.drives[0]["dep_s"] + self.drives[0]["arr_s"]) / 2)
        self.trip(round(self.drives[0]["dep_s"]), middle)
        self.trip(middle + 5, round(self.drives[0]["arr_s"]) + 1)
        parked = self.trip(round(self.drives[0]["arr_s"]) + 600, round(self.drives[0]["arr_s"]) + 700)
        result, (first, second) = self.review()
        self.assertEqual(first["flags"][0], "2 trips")
        self.assertIsNone(first["firmware_mi"])  # one finalization can't be matched to two trips
        self.assertEqual(second["flags"], ["no trip"])
        self.assertEqual(result["extra"], [parked])

    def test_viewer_miles_that_differ_are_flagged(self):
        names = [self.full(0), self.full(1)]
        miles = 5000 / year_sim.MI
        _result, drives = self.review(viewer={names[0]: miles, names[1]: miles - 0.01})
        self.assertEqual([d["flags"] for d in drives], [[], ["viewer"]])

    def report(self, *options, planned=("2026-04-06",)):
        groups = {"idle": [(f"{date}T08:00", []) for date in planned], "mix-1": [("2026-05-01T08:00", [])]}
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.object(fault_review, "GROUPS", groups):
            status = fault_review.main(["--root", str(self.root), "--no-viewer", *options])
        return status, out.getvalue()

    def test_days_and_groups_without_results_are_flagged(self):
        self.full(0), self.full(1)
        self.review()
        self.assertEqual(self.report("--group", "idle")[0], 0)
        status, text = self.report()
        self.assertEqual(status, 1)
        self.assertIn("no results for faults-mix-1", text)
        with (self.work / "days.jsonl").open("a") as log:
            log.write(json.dumps({"date": "2026-04-07", "skipped": "already past"}) + "\n")
        status, text = self.report("--group", "idle", planned=("2026-04-06", "2026-04-07", "2026-04-08"))
        self.assertEqual(status, 1)
        self.assertIn("PROBLEM 2026-04-07: skipped, already past", text)
        self.assertIn("PROBLEM 2026-04-08: not driven yet", text)

    def assert_unreadable(self, message):
        errors = io.StringIO()
        with self.assertRaises(SystemExit) as raised, contextlib.redirect_stderr(errors):
            self.report("--group", "idle")
        self.assertEqual(raised.exception.code, 2)
        self.assertIn(message, errors.getvalue())

    def test_results_that_cant_be_read_end_with_status_2(self):
        name = self.full(0)
        self.full(1)
        self.review()
        days, trip = self.work / "days.jsonl", self.data / f"{name}.json"
        events = self.root / "state/faults-idle/data/diagnostics/events.db"
        events.parent.mkdir()
        good = days.read_text(), trip.read_text()

        days.write_text('{"date":\n' + good[0])
        self.assert_unreadable("days.jsonl line 1 is damaged")
        days.write_text(good[0])

        trip.write_text(json.dumps(json.loads(good[1]) | {"end_time": None}))
        self.assert_unreadable(f"trip {name}.json has no start or end time")
        trip.write_text(good[1])

        self.assertEqual(self.report("--group", "idle")[0], 0)
        events.write_bytes(b"not a database")
        self.assert_unreadable("file is not a database")

        events.unlink()
        with contextlib.closing(sqlite3.connect(events)) as db:  # one table can't be read
            db.executescript("CREATE TABLE boots (device_id, boot_id); CREATE TABLE events (device_id, boot_id, "
                             "code, severity, canonical_json, received_at, sequence)")
        status, text = self.report("--group", "idle")
        self.assertEqual(status, 2)
        self.assertIn("can't read all of the diagnostics database", text)

    def test_the_report_ends_with_status_1_when_a_drive_is_flagged(self):
        self.full(0)
        self.review()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            status = fault_review.main(["--root", str(self.root), "--no-viewer"])
        self.assertEqual(status, 1)
        self.assertIn("1 drives flagged", out.getvalue())


if __name__ == "__main__":
    unittest.main()
