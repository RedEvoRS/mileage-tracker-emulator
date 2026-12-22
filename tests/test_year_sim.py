"""Unit tests for tools/year_sim.py planning and run.py --advance-to (no emulator required)."""

from argparse import Namespace
import contextlib
from contextlib import closing
from datetime import date, datetime, timezone
import io
import json
import math
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for folder in ("tools", "esp-emu"):
    if str(ROOT / folder) not in sys.path:
        sys.path.insert(0, str(ROOT / folder))

import run as runner  # noqa: E402
from web_ui import RouteSchedule  # noqa: E402
import year_sim  # noqa: E402

ARGS = Namespace(start=date(2025, 1, 1), end=date(2025, 12, 31), seed=1, display_tz="America/Chicago",
                 workday_miles=50.0, short_day_miles=20.0, short_day="saturday", rest_day="sunday")


def end_point(legs):
    """Flat-earth position after the legs, in metres east and north of the start."""
    east = north = heading = 0.0
    for leg in legs:
        if leg[0] == "drive":
            heading = math.radians(leg[1])
            east += leg[2] * math.sin(heading)
            north += leg[2] * math.cos(heading)
        elif leg[0] == "turn":
            steps = max(1, int(abs(leg[1])))
            step = math.radians(leg[1]) / steps
            for _ in range(steps):
                mid = heading + step / 2
                east += leg[2] * abs(step) * math.sin(mid)
                north += leg[2] * abs(step) * math.cos(mid)
                heading += step
    return east, north


class PlanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.plans = year_sim.plan_year(ARGS)

    def test_six_days_a_week_with_the_short_day_on_saturday(self):
        self.assertEqual(len(self.plans), 313)  # 2025: 365 days less 52 Sundays
        self.assertFalse(any(p.day.weekday() == 6 for p in self.plans))
        self.assertTrue(all((p.kind == "short") == (p.day.weekday() == 5) for p in self.plans))

    def test_average_miles_hit_the_targets(self):
        work = [p.planned_mi for p in self.plans if p.kind == "work"]
        short = [p.planned_mi for p in self.plans if p.kind == "short"]
        self.assertAlmostEqual(sum(work) / len(work), 50.0, delta=1.0)
        self.assertAlmostEqual(sum(short) / len(short), 20.0, delta=1.5)
        self.assertGreater(max(work) - min(work), 10)  # days vary

    def test_every_day_ends_back_home(self):
        for plan in self.plans:
            east, north = end_point(plan.legs)
            self.assertLess(math.hypot(east, north), 1.0, plan.day)

    def test_ignition_windows_leave_room_for_upload_and_idle_power_off(self):
        for plan in self.plans:
            self.assertEqual(plan.windows[0][0], 0.0)
            for (on, off), (next_on, _) in zip(plan.windows, plan.windows[1:], strict=False):
                self.assertLess(on, off)
                self.assertGreaterEqual(next_on - off, 14 * 60, plan.day)

    def test_work_day_drives_leave_at_the_planned_local_times(self):
        plan = next(p for p in self.plans if p.kind == "work")
        sched = year_sim.schedule_of(plan.legs)
        stops = [i for i, leg in enumerate(plan.legs) if leg[0] == "park" and len(leg) > 2 and leg[2] == "work"]
        leave = plan.start_utc.timestamp() + sched.legs[stops[-1] + 1][1] / 1000
        local = year_sim.datetime.fromtimestamp(leave, year_sim.ZoneInfo("America/Chicago"))
        self.assertTrue(16 * 60 + 30 <= local.hour * 60 + local.minute <= 17 * 60 + 31, local)

    def test_route_text_parses_to_the_planned_distance(self):
        plan = self.plans[0]
        text = plan.route_text("45 -93 260")
        self.assertIn("origin 45 -93 260", text)
        parsed = RouteSchedule.parse("day", text)
        self.assertAlmostEqual(parsed.total_dist_m / year_sim.MI, plan.planned_mi, delta=0.05)

    def test_parallel_ranges_cover_every_driving_day_once(self):
        ranges = year_sim.split_ranges(self.plans, 12)
        self.assertEqual(len(ranges), 12)
        covered = [p for first, last in ranges for p in self.plans if first <= p.day <= last]
        self.assertEqual([p.day for p in covered], [p.day for p in self.plans])
        sizes = [sum(1 for p in self.plans if first <= p.day <= last) for first, last in ranges]
        self.assertLessEqual(max(sizes) - min(sizes), 1)

    def test_plans_depend_only_on_seed_and_date(self):
        again = year_sim.plan_day(date(2025, 6, 3), seed=1, tz=year_sim.ZoneInfo("America/Chicago"),
                                  workday_mi=50, short_mi=20, short_day="saturday", rest_day="sunday")
        same = next(p for p in self.plans if p.day == date(2025, 6, 3))
        self.assertEqual(again.route_text("45 -93"), same.route_text("45 -93"))


class AdvanceClockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name)
        (self.state / "world.json").write_text(json.dumps(dict(
            version=1, utc_ns=1_000 * 10**9, saved_wall_ns=50 * 10**9, route_start_ns=900 * 10**9, route_key="k")))
        regs = [0] * 16
        (self.state / "board.json").write_text(json.dumps(dict(
            version=1, saved_wall=50.0, rtc=dict(utc_ns=1_003 * 10**9, vl=False, registers=regs),
            pmu=dict(usb=False, percent=80, battery_mv=4000, die_c=30.0), air_c=20.0)))

    def tearDown(self):
        self.tmp.cleanup()

    def test_moves_both_clocks_by_the_same_amount(self):
        runner.advance_clocks(self.state, 5_000 * 10**9, wall_ns=lambda: 60 * 10**9)
        world = json.loads((self.state / "world.json").read_text())
        board = json.loads((self.state / "board.json").read_text())
        self.assertEqual(world["utc_ns"], 5_000 * 10**9)
        self.assertEqual(world["saved_wall_ns"], 60 * 10**9)
        self.assertEqual(world["route_start_ns"], 900 * 10**9)
        self.assertEqual(board["rtc"]["utc_ns"], 5_003 * 10**9)  # keeps its 3 s offset
        self.assertEqual(board["saved_wall"], 60.0)

    def test_refuses_to_move_backwards(self):
        # 10 s of host time since the save puts the world at 1010 s.
        with self.assertRaises(ValueError):
            runner.advance_clocks(self.state, 1_005 * 10**9, wall_ns=lambda: 60 * 10**9)


def write_events_db(state, events, active=(), boots=None, unknown=()):
    """A diagnostics database with the ingest's columns; events are (boot, code, severity, transition).

    A transition given as bytes is stored as the whole record, to make a damaged one.
    """
    path = state / "data/diagnostics/events.db"
    path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE boots (device_id TEXT, boot_id TEXT)")
        db.execute("CREATE TABLE events (device_id TEXT, boot_id TEXT, sequence INTEGER, code INTEGER, "
                   "severity TEXT, canonical_json TEXT)")
        db.execute("CREATE TABLE device_conditions (device_id TEXT, code INTEGER, state TEXT)")
        for boot in sorted({e[0] for e in events}) if boots is None else boots:
            db.execute("INSERT INTO boots VALUES ('emu-01', ?)", (boot,))
        for i, (boot, code, severity, transition) in enumerate(events):
            db.execute("INSERT INTO events VALUES ('emu-01', ?, ?, ?, ?, ?)",
                       (boot, i, code, severity, transition.decode() if isinstance(transition, bytes)
                        else json.dumps({"code": code, "transition": transition})))
        db.executemany("INSERT INTO device_conditions VALUES ('emu-01', ?, ?)",
                       [(c, "active") for c in active] + [(c, "unknown") for c in unknown] + [(5003, "clear")])
        db.commit()
    return path


def day_record(day, trips=1):
    """A days.jsonl line from before the report read the database: it has no diagnostics key."""
    return {"date": day, "kind": "work", "planned_mi": 1.0, "planned_trips": trips, "server_mi": 1.0,
            "server_trips": trips, "firmware_mi": 1.0, "anomalies": [], "errors": 0, "codes": {}, "wall_s": 1.0}


class DiagnosticsReportTests(unittest.TestCase):
    ROUTINE = [("b1", 1000, "info", "notice"), ("b1", 2009, "info", "notice"), ("b2", 1000, "info", "notice")]
    CLOCK = [("b1", 3008, "warning", "raise"), ("b2", 3008, "warning", "raise"), ("b2", 3008, "warning", "repeat")]

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def report(self, drives=2, **boards):
        """Report lines for boards given as (events, active codes), or None for a board with no database."""
        found = {}
        for name, content in boards.items():
            if content is not None:
                write_events_db(self.root / name, *content)
            found[name] = year_sim.read_diagnostics(self.root / name)
        return year_sim.format_diagnostics(year_sim.merge_diagnostics(found), drives)

    def test_a_warning_only_the_server_saw_is_reported(self):
        lines = self.report(a=(self.ROUTINE + self.CLOCK, [3008]))
        self.assertEqual(lines, [
            "Diagnostic warnings (2 boots reported to the server, 2 drives):",
            "  E3008 warning: raise x2, repeat x1, in 2 boots; still active on a",
            "Info-level events: E1000 x2, E2009 x1"])

    def test_none_only_when_the_database_was_read_and_holds_no_warning(self):
        lines = self.report(a=(self.ROUTINE,))
        self.assertEqual(lines[0], "Diagnostic warnings: none (2 boots reported to the server, 2 drives)")

    def test_a_missing_empty_or_broken_database_is_not_none(self):
        broken = self.root / "broken/data/diagnostics/events.db"
        broken.parent.mkdir(parents=True)
        broken.write_bytes(b"not a database, but long enough to be read as one" * 4)
        found = {"missing": year_sim.read_diagnostics(self.root / "missing"),
                 "broken": year_sim.read_diagnostics(self.root / "broken")}
        write_events_db(self.root / "empty", [])
        found["empty"] = year_sim.read_diagnostics(self.root / "empty")
        lines = year_sim.format_diagnostics(year_sim.merge_diagnostics(found), 2)
        self.assertEqual(len(lines), 3)
        self.assertTrue(all("NOT CHECKED" in line for line in lines), lines)

    def test_parallel_boards_add_up_and_an_unread_board_is_named(self):
        lines = self.report(4, a=(self.ROUTINE + self.CLOCK, [3008]), b=(self.ROUTINE + self.CLOCK,), c=None)
        self.assertEqual(lines[:3], [
            "Diagnostic warnings NOT CHECKED for c: no diagnostics database",
            "Diagnostic warnings (4 boots reported to the server, 4 drives):",
            "  E3008 warning: raise x4, repeat x2, in 4 boots; still active on a"])
        self.assertIn("Diagnostic warnings on the other boards (1): none", self.report(4, d=(self.ROUTINE,), e=None))

    def test_an_active_condition_without_its_event_record_still_shows(self):
        lines = self.report(a=(self.ROUTINE, [4001]))
        self.assertEqual(lines[1], "  E4001: no event record; still active on a")

    def test_an_active_condition_shows_even_with_no_events_at_all(self):
        self.assertEqual(self.report(a=([], [3008], ["b1"])), [
            "Diagnostic warnings NOT CHECKED for a: the server received no diagnostic events",
            "Diagnostic warnings (1 boots reported to the server, 2 drives):",
            "  E3008: no event record; still active on a"])

    def test_a_condition_the_last_check_in_left_out_is_not_shown_as_cleared(self):
        write_events_db(self.root / "u", self.ROUTINE + self.CLOCK, unknown=[3008, 1000])
        lines = year_sim.format_diagnostics(year_sim.merge_diagnostics({"u": year_sim.read_diagnostics(self.root / "u")}), 2)
        self.assertEqual(lines[1:], [
            "  E3008 warning: raise x2, repeat x1, in 2 boots; not known if still active on u",
            "Info-level events: E1000 x2, E2009 x1"])

    def test_a_condition_the_board_has_not_checked_yet_is_listed_but_is_no_warning(self):
        write_events_db(self.root / "u", self.ROUTINE, unknown=[4006, 3009])
        write_events_db(self.root / "v", self.ROUTINE, unknown=[3009])
        found = year_sim.merge_diagnostics({b: year_sim.read_diagnostics(self.root / b) for b in "uv"})
        self.assertEqual(year_sim.format_diagnostics(found, 4), [
            "Diagnostic warnings: none (4 boots reported to the server, 4 drives)",
            "Not yet checked by u when it last reported, with no event on record: E3009, E4006",
            "Not yet checked by v when it last reported, with no event on record: E3009",
            "Info-level events: E1000 x4, E2009 x2"])

    def test_damaged_condition_states_and_codes_are_a_problem(self):
        for i, sql in enumerate(("UPDATE device_conditions SET state = 'ACTIVE'", "UPDATE device_conditions SET state = NULL",
                                 "UPDATE events SET code = NULL WHERE code = 2009", "UPDATE events SET boot_id = NULL")):
            with self.subTest(sql):
                path = write_events_db(self.root / str(i), self.ROUTINE)
                with closing(sqlite3.connect(path)) as db:
                    db.execute(sql)
                    db.commit()
                self.assertIn("damaged", year_sim.read_diagnostics(self.root / str(i)).get("problem", ""))

    def test_a_missing_column_keeps_the_active_conditions(self):
        path = write_events_db(self.root / "a", self.ROUTINE + self.CLOCK, [3008])
        with closing(sqlite3.connect(path)) as db:
            db.execute("ALTER TABLE events RENAME COLUMN severity TO gone")
        lines = year_sim.format_diagnostics(year_sim.merge_diagnostics({"a": year_sim.read_diagnostics(self.root / "a")}), 2)
        self.assertIn("NOT CHECKED for a: can't read all of the diagnostics database: no such column: severity", lines[0])
        self.assertIn("  E3008: no event record; still active on a", lines)

    def test_a_board_is_named_once_when_the_database_holds_two_devices(self):
        path = write_events_db(self.root / "a", self.ROUTINE + self.CLOCK, [3008])
        with closing(sqlite3.connect(path)) as db:
            db.execute("INSERT INTO device_conditions VALUES ('emu-02', 3008, 'active')")
            db.commit()
        self.assertEqual(year_sim.read_diagnostics(self.root / "a")["active"], ["3008"])

    def test_every_severity_above_info_is_a_warning(self):
        events = [("b1", 1000 + i, s, "raise") for i, s in enumerate(("info", "warning", "error", "critical", None))]
        lines = self.report(a=(events,))
        self.assertEqual([line.split(":")[0] for line in lines[1:]],
                         ["  E1001 warning", "  E1002 error", "  E1003 critical", "  E1004 unknown", "Info-level events"])

    def test_the_worst_severity_wins_within_a_board_and_between_boards(self):
        for kinds in (("critical", "warning"), ("warning", "critical"), ("error", None, "critical", "info")):
            with self.subTest(kinds):
                write_events_db(self.root / f"one-{kinds}", [("b1", 4006, s, "raise") for s in kinds])
                one = year_sim.merge_diagnostics({"a": year_sim.read_diagnostics(self.root / f"one-{kinds}")})
                boards = {}
                for i, s in enumerate(kinds):
                    write_events_db(self.root / f"{i}-{kinds}", [("b1", 4006, s, "raise")])
                    boards[str(i)] = year_sim.read_diagnostics(self.root / f"{i}-{kinds}")
                self.assertEqual(one["codes"]["4006"]["severity"], "critical")
                self.assertEqual(year_sim.merge_diagnostics(boards)["codes"]["4006"]["severity"], "critical")

    def test_counts_read_in_the_order_things_happen(self):
        events = [("b1", 5003, "warning", t) for t in ("clear", "raise", "repeat", "raise")]
        self.assertIn("raise x2, repeat x1, clear x1, in 1 boots", self.report(a=(events,))[1])

    def test_damaged_records_are_not_none_and_keep_the_warnings_that_can_be_read(self):
        damaged = {"no transition": ("b1", 1000, "info", b"{}"), "null": ("b1", 1000, "info", b"null"),
                   "not json": ("b1", 1000, "info", b"{"), "number": ("b1", 1000, "info", b'{"transition": 7}'),
                   "binary severity": ("b1", 1000, b"\x00", "notice")}
        for name, record in damaged.items():
            with self.subTest(name):
                write_events_db(self.root / name, [*self.CLOCK, *self.ROUTINE, record])
                found = year_sim.merge_diagnostics({"a": year_sim.read_diagnostics(self.root / name)})
                lines = year_sim.format_diagnostics(found, 2)
                self.assertIn("NOT CHECKED for a: some records are damaged", lines[0])
                self.assertIn("  E3008 warning: raise x2, repeat x1, in 2 boots", lines)
                json.dumps(found)
        for boots in ([], ["b1", "other"]):  # an event whose boot has no row, whatever the counts say
            write_events_db(self.root / f"boots-{len(boots)}", self.ROUTINE, boots=boots)
            self.assertIn("damaged", year_sim.read_diagnostics(self.root / f"boots-{len(boots)}")["problem"])

    def test_a_missing_table_keeps_what_the_others_say(self):
        for table, line in (("device_conditions", "  E3008 warning: raise x2, repeat x1, in 2 boots"),
                            ("events", "  E3008: no event record; still active on a"),
                            ("boots", "  E3008 warning: raise x2, repeat x1, in 2 boots; still active on a")):
            with self.subTest(table):
                path = write_events_db(self.root / table, self.ROUTINE + self.CLOCK, [3008])
                with closing(sqlite3.connect(path)) as db:
                    db.execute(f"DROP TABLE {table}")
                found = year_sim.merge_diagnostics({"a": year_sim.read_diagnostics(self.root / table)})
                lines = year_sim.format_diagnostics(found, 2)
                self.assertIn(f"NOT CHECKED for a: can't read all of the diagnostics database: no such table: {table}", lines[0])
                self.assertIn(line, lines)

    def test_an_upload_between_the_reads_does_not_mix_two_states(self):
        path = write_events_db(self.root / "live", self.ROUTINE)
        with closing(sqlite3.connect(path)) as writer:
            writer.execute("PRAGMA journal_mode=WAL")
            real, uploaded = sqlite3.connect, []

            class Uploading:
                """The report's connection, with a board uploading E3008 straight after each read."""
                def __init__(self, *args, **kwargs):
                    self.db = real(*args, **kwargs)

                def execute(self, sql):
                    result = self.db.execute(sql)
                    if sql.startswith("SELECT"):
                        rows = result.fetchall()
                        uploaded.append(1)
                        writer.execute("INSERT INTO events VALUES ('emu-01', 'b1', ?, 3008, 'warning', ?)",
                                       (100 + len(uploaded), '{"transition": "raise"}'))
                        writer.commit()
                        return mock.Mock(fetchall=lambda: rows, fetchone=lambda: rows[0])
                    return result

                def close(self):
                    self.db.close()

            with mock.patch.object(year_sim.sqlite3, "connect", Uploading):
                found = year_sim.read_diagnostics(self.root / "live")
        self.assertGreater(len(uploaded), 3)
        self.assertEqual(sorted(found["codes"]), ["1000", "2009"])
        self.assertIn("3008", year_sim.read_diagnostics(self.root / "live")["codes"])

    def printed(self, root, call):
        with mock.patch.object(year_sim, "ROOT", root), contextlib.redirect_stdout(io.StringIO()) as out:
            call()
        return out.getvalue()

    def test_saved_summary_and_later_report_both_read_the_database(self):
        for folder, call in (("written", lambda work, state: year_sim.write_summary(work, [], state)),
                             ("combined", lambda _work, _state: year_sim.write_combined(Namespace(board="b"), []))):
            root = self.root / folder
            work, state = root / "work/year/b", root / "state/b"
            work.mkdir(parents=True)
            write_events_db(state, self.ROUTINE + self.CLOCK, [3008])
            year_sim.append_record(work, day_record("2025-01-01", 2))
            text = self.printed(root, lambda call=call, work=work, state=state: call(work, state))
            self.assertIn("E3008 warning", text)
            self.assertNotIn("none", text)
            saved = json.loads((work / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["diagnostics"]["active"], {"3008": ["b"]})

    def parallel_run(self, solo_state=True, **manifest):
        """Board "y" drove one day alone with E3008, then two clean days on y-01 and y-02."""
        for name, day, events in (("y", "2025-01-01", self.ROUTINE + self.CLOCK),
                                  ("y-01", "2025-01-02", self.ROUTINE), ("y-02", "2025-01-03", self.ROUTINE)):
            work = self.root / "work/year" / name
            work.mkdir(parents=True)
            year_sim.append_record(work, day_record(day))
            if name != "y" or solo_state:
                write_events_db(self.root / "state" / name, events)
        (self.root / "work/year/y/parallel.json").write_text(
            json.dumps({"boards": [{"board": "y-01"}, {"board": "y-02"}]} | manifest), encoding="utf-8")
        return self.printed(self.root, lambda: year_sim.write_combined(Namespace(board="y"), []))

    def test_parallel_report_counts_days_the_name_drove_alone_before(self):
        text = self.parallel_run()
        self.assertIn("Days driven 3/0", text)
        self.assertIn("E3008 warning: raise x2, repeat x1, in 2 boots", text)

    def test_parallel_report_names_the_parent_when_its_database_is_gone(self):
        text = self.parallel_run(solo_state=False)
        self.assertIn("NOT CHECKED for y: no diagnostics database", text)
        self.assertIn("on the other boards (2): none", text)

    def test_fresh_parallel_run_leaves_the_old_solo_days_out(self):
        text = self.parallel_run(skip_days=1)
        self.assertIn("Days driven 2/0", text)
        self.assertIn("Diagnostic warnings: none (4 boots reported to the server, 2 drives)", text)

    def test_days_driven_alone_after_a_fresh_parallel_run_count(self):
        self.parallel_run(skip_days=1)
        year_sim.append_record(self.root / "work/year/y", day_record("2025-01-04"))
        text = self.printed(self.root, lambda: year_sim.write_combined(Namespace(board="y"), []))
        self.assertIn("Days driven 3/0", text)
        self.assertIn("E3008 warning", text)

    def test_a_damaged_parallel_file_stops_the_report_and_a_resume(self):
        self.parallel_run()
        good = '{"boards": [{"board": "y-01"}, {"board": "y-02"}]'
        for text in ('{"boards": [{"boa', "[]", "null", '{"boards": []}', '{"boards": [{"board": "y-01"}, {"board": "y-01"}]}',
                     good + ', "skip_days": null}', good + ', "skip_days": true}', good + ', "skip_days": -1}'):
            with self.subTest(text):
                path = self.root / "work/year/y/parallel.json"
                path.write_text(text, encoding="utf-8")
                for call in (lambda: year_sim.write_combined(Namespace(board="y"), []), self.start_parallel):
                    with self.assertRaisesRegex(SystemExit, "parallel.json is damaged"):
                        self.printed(self.root, call)
                self.assertEqual(path.read_text(encoding="utf-8"), text)

    def start_parallel(self, fresh=False, stagger=0):
        args = Namespace(board="y", parallel=2, stagger=stagger, days=0, tracker_dir=None, seed=1, display_tz="UTC",
                         origin="45 -93", workday_miles=50.0, short_day_miles=20.0, short_day="saturday",
                         rest_day="sunday", park_off="idle", build_timeout=1, fresh=fresh)
        plans = year_sim.plan_year(Namespace(**{**vars(ARGS), "end": date(2025, 1, 3)}))
        with mock.patch.object(year_sim.subprocess, "Popen", return_value=mock.Mock(wait=lambda: 0)):
            return year_sim.run_parallel(args, plans)

    def test_only_a_fresh_parallel_start_drops_the_solo_days(self):
        self.parallel_run()
        driven = []
        for fresh in (False, True, False):  # a later run without --fresh carries the fresh one on
            text = self.printed(self.root, lambda fresh=fresh: self.start_parallel(fresh))
            driven.append(text[text.index("Days driven"):].split()[2])
        self.assertEqual(driven, ["3/3", "0/3", "0/3"])

    def test_stopping_a_staggered_start_drops_old_results_only_if_fresh(self):
        self.parallel_run()

        def stop_after_the_first_board_saved_a_day(_seconds):
            work = self.root / "work/year/y-01"
            work.mkdir(exist_ok=True)
            year_sim.append_record(work, day_record("2025-01-02"))
            raise KeyboardInterrupt
        saved = {}
        for fresh in (False, True):
            with mock.patch.object(year_sim.time, "sleep", stop_after_the_first_board_saved_a_day):
                text = self.printed(self.root, lambda fresh=fresh: self.start_parallel(fresh, stagger=60))
            self.assertIn("Started y-01", text)
            self.assertNotIn("Started y-02", text)
            self.assertEqual("without --fresh to continue" in text, fresh)
            saved[fresh] = {n: len(year_sim.load_records(self.root / "work/year" / n)) for n in ("y", "y-01", "y-02")}
        self.assertEqual(saved, {False: {"y": 1, "y-01": 2, "y-02": 1}, True: {"y": 1, "y-01": 1, "y-02": 0}})
        self.assertEqual([p.name for p in (self.root / "state").iterdir()], ["y"])

    def test_a_stop_while_a_board_is_deleted_leaves_no_half_of_it(self):
        self.parallel_run()
        remove, calls = year_sim.shutil.rmtree, []

        def stopped_at_the_second(folder, **options):
            calls.append(folder)
            if len(calls) == 2:
                raise KeyboardInterrupt
            remove(folder, **options)
        folders = [self.root / "work/year/y-01", self.root / "state/y-01"]
        for folder in folders:
            folder.mkdir(parents=True, exist_ok=True)
        with mock.patch.object(year_sim, "ROOT", self.root), self.assertRaises(KeyboardInterrupt), \
                mock.patch.object(year_sim.shutil, "rmtree", stopped_at_the_second):
            year_sim.delete_board("y-01")
        self.assertEqual([folder.exists() for folder in folders], [False, False])

    def test_stopping_while_the_old_results_are_deleted_still_starts_over(self):
        self.parallel_run()
        delete, calls = year_sim.delete_board, []

        def stopped_at_the_second(board):
            calls.append(board)
            if len(calls) == 2:
                raise KeyboardInterrupt
            delete(board)
        with mock.patch.object(year_sim, "delete_board", stopped_at_the_second):
            text = self.printed(self.root, lambda: self.start_parallel(fresh=True))
        self.assertNotIn("Started", text)
        self.assertIn("without --fresh to continue", text)
        text = self.printed(self.root, lambda: year_sim.write_combined(Namespace(board="y"), []))
        self.assertIn("Days driven 0/0", text)  # neither the old boards' days nor the old solo day


class SavedDaysTests(unittest.TestCase):
    DAYS = [day_record(f"2025-01-0{n}") for n in (1, 2, 3)]

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.work = self.root / "work/year/b"
        self.work.mkdir(parents=True)
        self.path = self.work / "days.jsonl"
        self.full, self.last = (json.dumps(d).encode() for d in self.DAYS[:2])

    def load(self, data, **options):
        self.path.write_bytes(data)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            records = year_sim.load_records(self.work, **options)
        return [r["date"][-2:] for r in records], out.getvalue()

    def test_a_partly_saved_last_day_is_left_out_and_named(self):
        for cut in (1, 40, len(self.last) - 1):
            for newline in (b"\n", b"\r\n"):
                data = self.full + newline + self.last[:cut]
                with self.subTest(cut=cut, newline=newline):
                    days, text = self.load(data)
                    self.assertEqual(days, ["01"])
                    self.assertIn("isn't completely saved", text)
                    self.assertEqual(self.path.read_bytes(), data)  # a report changes nothing
                    self.load(data, repair=True)
                    self.assertEqual(self.path.read_bytes(), self.full + newline)

    def test_a_last_day_that_only_lacks_its_line_break_counts(self):
        data = self.full + b"\n" + self.last
        self.assertEqual(self.load(data), (["01", "02"], ""))
        self.assertEqual(self.path.read_bytes(), data)
        self.assertEqual(self.load(data, repair=True), (["01", "02"], ""))
        year_sim.append_record(self.work, self.DAYS[2])
        self.assertEqual(year_sim.load_records(self.work), self.DAYS)

    def test_a_damaged_line_before_the_end_stops_with_its_number(self):
        data = self.full + b"\n" + self.last[:40] + b"\n" + self.last + b"\n"
        for repair in (False, True):
            with self.assertRaisesRegex(SystemExit, r"days\.jsonl line 2 is damaged"):
                self.load(data, repair=repair)
            self.assertEqual(self.path.read_bytes(), data)

    def test_a_run_carries_on_after_a_partly_saved_day(self):
        self.path.write_bytes(self.full + b"\n" + self.last[:40])
        state = self.root / "state/b"
        state.mkdir(parents=True)
        after_day_2 = datetime(2025, 1, 3, 6, tzinfo=timezone.utc)  # midnight in Chicago
        (state / "world.json").write_text(json.dumps(
            {"utc_ns": int(after_day_2.timestamp()) * 10**9, "saved_wall_ns": time.time_ns()}), encoding="utf-8")
        args = Namespace(**{**vars(ARGS), "end": date(2025, 1, 3)}, board="b", origin="45 -93", stop_file=None)
        with mock.patch.object(year_sim, "ROOT", self.root), contextlib.redirect_stdout(io.StringIO()) as out, \
             mock.patch.object(year_sim.YearRunner, "run_day", return_value=self.DAYS[2]) as run_day:
            year_sim.YearRunner(args).run(year_sim.plan_year(args))
        self.assertEqual([c.args[0].day.day for c in run_day.call_args_list], [3])
        records = year_sim.load_records(self.work)
        self.assertEqual([(r["date"][-2:], "skipped" in r) for r in records], [("01", False), ("02", True), ("03", False)])
        self.assertIn("Days driven 2/3 (skipped 1)", out.getvalue())


class ErrorLineTests(unittest.TestCase):
    MOUNT = ["E (1665) esp_littlefs: ./lfs.c:1383:error: Corrupted dir pair at {0x0, 0x1}",
             "E (1665) esp_littlefs: mount failed,  (-84)", "E (1665) esp_littlefs: Failed to initialize LittleFS"]

    def count(self, lines, first_boot=True):
        errors = year_sim.ErrorLines(first_boot)
        for line in lines:
            errors.scan(line)
        errors.close()
        return errors.count

    def test_esp_idf_error_lines_count_and_ordinary_lines_do_not(self):
        for line in ("E (1234) sdmmc_common: init failed", "E (9) wifi:bcn_timeout", "ERROR: SD write failed"):
            self.assertTrue(year_sim.FIRMWARE_ERROR.search(line), line)
        for line in ("Trip finalized: /trips/t000001.gpx (1.20 mi)", "I (1234) wifi: ok", "[IDLE] sats=12 E (deg)"):
            self.assertFalse(year_sim.FIRMWARE_ERROR.search(line), line)

    def test_first_boot_formatting_is_not_an_error(self):
        self.assertEqual(self.count([*self.MOUNT, year_sim.FLASH_ERASED, "Setup complete. Logging trips."]), 0)

    def test_other_file_system_errors_count_even_on_a_first_boot(self):
        self.assertEqual(self.count(self.MOUNT), 3)  # the firmware never said the flash was erased
        self.assertEqual(self.count([*self.MOUNT, year_sim.FLASH_ERASED, "E (9000) esp_littlefs: Failed to write file"]), 1)
        self.assertEqual(self.count([*self.MOUNT, year_sim.FLASH_ERASED, *self.MOUNT]), 3)  # a later boot
        for line in ("E (9) sdmmc_common: init failed", "E (9) esp_littlefs: Failed to write file"):
            self.assertEqual(self.count([line, *self.MOUNT, year_sim.FLASH_ERASED]), 1)
        self.assertEqual(self.count([*self.MOUNT, year_sim.FLASH_ERASED], first_boot=False), 3)

    def test_the_count_goes_on_past_the_saved_examples(self):
        errors = year_sim.ErrorLines(False)
        for i in range(25):
            errors.scan(f"E ({i}) sdmmc_common: init failed")
        self.assertEqual((errors.count, len(errors.examples)), (25, year_sim.ERROR_EXAMPLES))

    def test_a_driven_session_records_the_count(self):
        lines = [*self.MOUNT, year_sim.FLASH_ERASED, "Setup complete. Logging trips.", "Trip started: /trips/t000001.gpx",
                 "Trip finalized: /trips/t000001.gpx (1.20 mi)", "Upload /trips/t000001.gpx (9 B) -> HTTP 200 (deleted)",
                 *[f"E ({i}) sdmmc_common: init failed" for i in range(25)]]

        class Driver:
            def __init__(self, *_args, **_kwargs):
                self.events = [("serial", line) for line in lines] + [("runner", year_sim.CHIP_STOPPED)]

            def send_command(self, *_args, **_kwargs):
                return 'ok {"elapsed_ms": 90000}'

            def start(self): pass
            def wait_ready(self, *_args): pass
            def pump(self, **_kwargs): pass
            def _exited(self): return False
            def stop(self): pass

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(year_sim, "ROOT", Path(tmp)):
            runner = year_sim.YearRunner(Namespace(board="b", tracker_dir=None, display_tz="UTC", build_timeout=1, park_off="idle"))
            runner.scenario = Namespace(RunnerDriver=Driver)
            record = {"sessions": []}
            plan = Namespace(day=date(2025, 1, 1), windows=[(0, 60)])
            fresh = "2025-01-01T00:00:00.000Z"
            for fresh_start, expected in ((fresh, 25), (None, 28), (fresh, 28)):
                if (fresh_start, expected) == (fresh, 28):
                    lines.remove(year_sim.FLASH_ERASED)
                session = runner.run_session(plan, 0, Path("r"), record, fresh_start=fresh_start)
                self.assertEqual((session["error_count"], len(session["errors"])), (expected, 20))
        self.assertTrue(session["powered_off"])


@unittest.skipIf(os.name == "nt", "POSIX signals")
class StopTests(unittest.TestCase):
    # A tool with the drive itself replaced by one that takes a moment to shut down
    STUB = """
import signal, sys, time
from pathlib import Path
for name in ("SIGINT", "SIGTERM", "SIGHUP"):
    signal.signal(getattr(signal, name), signal.SIG_IGN if name == {ignored!r} else signal.SIG_DFL)
import signal
sys.path[:0] = [{tools!r}]
import fault_year, year_sim
fault_year.ROOT = year_sim.ROOT = Path({root!r})
def run(self, plans, limit=0):
    try:
        print("driving", flush=True)
        time.sleep(30)
    finally:
        time.sleep(0.5)
        print("shut down", flush=True)
year_sim.YearRunner.run = run
sys.exit({tool}.main({options!r}))
"""

    def test_a_stop_that_python_dropped_ends_the_run_before_the_next_drive(self):
        plan = year_sim.plan_year(ARGS)[0]
        with tempfile.TemporaryDirectory() as temp, mock.patch.object(year_sim, "ROOT", Path(temp)), \
                mock.patch.object(year_sim, "stop_requested", False):
            board = year_sim.YearRunner(Namespace(board="b", origin="45 -93 260"))
            board.routes.mkdir(parents=True)

            for number in (signal.SIGINT, signal.SIGTERM, *([signal.SIGHUP] if hasattr(signal, "SIGHUP") else [])):
                self.addCleanup(signal.signal, number, signal.getsignal(number))
            year_sim.stop_on_signals()

            def dropped(*_args, **_kwargs):
                with contextlib.suppress(KeyboardInterrupt):
                    signal.raise_signal(signal.SIGTERM)
            with mock.patch.object(board, "run_session", side_effect=dropped) as session, \
                    mock.patch.object(year_sim, "world_state", return_value={
                        "utc_ns": 0, "saved_wall_ns": time.time_ns(), "route_start_ns": 0}), \
                    self.assertRaises(KeyboardInterrupt):
                board.run_day(plan, first_ever=True)
        self.assertGreater(len(plan.windows), 1)
        session.assert_called_once()

    def test_a_stop_while_one_board_is_deleted_ends_cleanly(self):
        with mock.patch.object(year_sim, "delete_board", side_effect=KeyboardInterrupt), \
                mock.patch.object(year_sim, "stop_on_signals"), mock.patch.object(year_sim, "YearRunner") as board, \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(year_sim.main(["--fresh"]), 130)
        self.assertIn("Stopped", out.getvalue())
        board.assert_not_called()

    OPTIONS = {"year_sim": ["--stop-file", "x"], "fault_year": ["--group", "idle", "--stop-file", "x"]}

    def stopped_by(self, tool, *signals, ignored=None):
        """A drive that gets these signals 0.2 s apart: its status, its output, and if it still ran before the last."""
        with tempfile.TemporaryDirectory() as temp:
            stub = self.STUB.format(tools=str(ROOT / "tools"), root=temp, tool=tool, options=self.OPTIONS[tool],
                                    ignored=ignored)
            with subprocess.Popen([sys.executable, "-c", stub], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  text=True) as process:
                self.assertEqual(process.stdout.readline(), "driving\n")
                for number in signals:
                    running = process.poll() is None
                    process.send_signal(number)
                    time.sleep(0.2)
                rest = process.stdout.read()
        return process.returncode, rest, running

    def test_every_stop_finishes_the_shutdown_even_when_it_is_repeated(self):
        for tool in self.OPTIONS:
            for first in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                with self.subTest(tool=tool, first=first.name):
                    status, rest, _running = self.stopped_by(tool, first, signal.SIGINT)
                    self.assertEqual(status, 130)
                    self.assertIn("shut down", rest)
                    self.assertIn("Stopped", rest)

    def test_a_signal_ignored_at_the_start_stays_ignored(self):
        for ignored in ("SIGHUP", "SIGINT"):  # nohup, and a script's background job
            with self.subTest(ignored=ignored):
                status, rest, running = self.stopped_by("year_sim", *[getattr(signal, ignored)] * 5, signal.SIGTERM,
                                                        ignored=ignored)
                self.assertTrue(running)  # a shutdown takes half a second, and the signals lasted a second
                self.assertEqual(status, 130)
                self.assertIn("shut down", rest)


if __name__ == "__main__":
    unittest.main()
