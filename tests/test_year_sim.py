"""Unit tests for tools/year_sim.py planning and run.py --advance-to (no emulator required)."""

from argparse import Namespace
from datetime import date
import json
import math
from pathlib import Path
import sys
import tempfile
import unittest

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


if __name__ == "__main__":
    unittest.main()
