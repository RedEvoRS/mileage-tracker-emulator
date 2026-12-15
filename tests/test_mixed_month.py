"""Mixed-month comparison tests: the fixed plan, offsets, harness options and rounding."""
from collections import Counter
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import mixed_month as month  # noqa: E402


class PlanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.plan = month.plan_month()

    def test_plan_is_fixed(self):
        self.assertEqual(self.plan, month.plan_month())
        self.assertEqual(len(self.plan), 98)
        self.assertEqual(len({s["day"] for s in self.plan}), 30)
        self.assertEqual(Counter(s["category"] for s in self.plan),
                         dict(commuting=44, personal=30, business=16, parked=8))
        self.assertEqual(Counter(s["case"] for s in self.plan),
                         dict(normal=62, traffic=9, parked=8, urban=6, drive_through=4, garage=3, weak=3,
                              wait_175=1, wait_250=1, wait_360=1))
        # A wait longer than the stop timeout splits the drive into two trips; parked sessions log none.
        self.assertEqual(sum(s["expected"] for s in self.plan), 91)

    def test_route_lengths(self):
        miles = {c: round(sum(s["route_mi"] for s in self.plan if s["category"] == c), 3)
                 for c in month.CATEGORIES}
        self.assertEqual(miles, dict(business=112.842, commuting=950.656, personal=94.283, parked=0.0))
        first = self.plan[0]
        self.assertEqual((first["day"], first["hour"], round(first["route_mi"], 3)), ("2025-04-01", 8, 21.606))
        for session in self.plan:
            route = month.RouteSchedule.parse("check", session["text"])
            self.assertAlmostEqual(route.total_dist_m / month.MI, session["route_mi"])
            self.assertEqual(session["text"].splitlines()[0], "origin 45 -93")
            start = datetime.fromtimestamp(session["epoch"] / 1000, timezone.utc)
            self.assertEqual(start.strftime("%Y-%m-%d %H"), f"{session['day']} {session['hour']:02d}")
            if session["sky"] == "clear":
                self.assertEqual((session["begin"], session["end"]), (0, 0))
            else:
                self.assertLess(session["begin"], session["end"])

    def test_offset_moves_departure_and_sky_window(self):
        for session, moved in zip(self.plan, month.shift(self.plan, 250), strict=True):
            before = month.RouteSchedule.parse("a", session["text"])
            after = month.RouteSchedule.parse("b", moved["text"])
            self.assertAlmostEqual(after.total_dist_m, before.total_dist_m)
            self.assertAlmostEqual(moved["seconds"], session["seconds"] + 0.25)
            shift = 250 if session["sky"] != "clear" else 0
            self.assertEqual((moved["begin"], moved["end"]), (session["begin"] + shift, session["end"] + shift))
        self.assertEqual(month.shift(self.plan, 0), self.plan)


class MeasureTests(unittest.TestCase):
    def _measure(self, off_after_s):
        session = dict(month.plan_month()[0])

        class Summary:
            @staticmethod
            def parse_gpx(data):
                start = datetime.fromtimestamp(session["epoch"] / 1000, timezone.utc) + timedelta(seconds=30)
                return {"segments": [[{"time": start}, {"time": start + timedelta(seconds=1)}]]}

            @staticmethod
            def summarize(parsed):
                return {"distance_miles": 21.5}

        calls = []

        def fake_run(command, **kwargs):
            calls.append(command)
            (Path(command[3]) / "0.gpx").write_text("x", encoding="utf-8")
            meters = session["route_mi"] * month.MI
            return month.subprocess.CompletedProcess(command, 0, stdout=f"{meters} {meters - 50} 1 0")

        with tempfile.TemporaryDirectory() as work, patch.object(month.subprocess, "run", fake_run):
            result = month.measure("traffic", session, Summary, off_after_s, work)
        return calls[0], result, session

    def test_car_mode_cuts_usb_20_s_after_arrival(self):
        command, result, session = self._measure(month.power_off_s("car", 10))
        self.assertEqual(command[2], "clear")
        self.assertEqual(command[4:], ["--sky-from", "0", "--sky-until", "0", "--power-off-after", "20000",
                                       "--epoch", str(session["epoch"])])
        self.assertEqual(result["trips"], 1)
        self.assertEqual(result["server_mi"], 21.5)
        self.assertAlmostEqual(result["error_mi"], 21.5 - session["route_mi"])
        self.assertEqual(result["late_start_s"], round(30 - 27.144, 2))

    def test_running_mode_cuts_usb_later(self):
        command, _, _ = self._measure(month.power_off_s("running", 10))
        self.assertEqual(command[command.index("--power-off-after") + 1], "600000")


class AggregateTests(unittest.TestCase):
    @staticmethod
    def row(route, base, candidate, expected=1, base_trips=1, candidate_trips=1, category="personal"):
        return dict(day="2025-04-01", hour="8", category=category, case="normal", expected=str(expected),
                    route_mi=str(route), base_server_mi=str(base), candidate_server_mi=str(candidate),
                    base_trips=str(base_trips), candidate_trips=str(candidate_trips))

    def test_rounds_only_after_grouping(self):
        rows = [self.row(0.4, 0.4, 0.4), self.row(0.4, 0.4, 0.45)]
        line = month.aggregate(0, rows, "personal")
        self.assertEqual(line["route_whole"], 1)
        self.assertEqual(line["base_whole"], 1)
        self.assertEqual(line["candidate_logged_mi"], Decimal("0.85"))
        self.assertEqual(line["candidate_signed_error_mi"], Decimal("0.05"))
        self.assertEqual(line["candidate_worst_abs_error_mi"], Decimal("0.05"))

    def test_counts_missing_and_extra_trips(self):
        rows = [self.row(1, 0, 1, base_trips=0), self.row(0, 0.02, 0, expected=0, base_trips=1, candidate_trips=0, category="parked")]
        line = month.aggregate(0, rows, "total")
        self.assertEqual((line["base_trips"], line["base_missing"], line["base_extra"]), (1, 1, 1))
        self.assertEqual((line["candidate_missing"], line["candidate_extra"]), (0, 0))

    def test_summary_groups_and_plan_check(self):
        rows = [self.row(1, 1, 1), self.row(2, 2, 2, category="business")]
        totals, conditions = month.summarize_runs({0: rows, 250: rows})
        self.assertEqual([t["group"] for t in totals[:5]], ["total", "business", "commuting", "personal", "parked"])
        self.assertEqual(totals[0]["route_mi"], Decimal(3))
        self.assertEqual(len(conditions), 2)
        other = [rows[1], rows[0]]
        with self.assertRaisesRegex(ValueError, "different plans"):
            month.summarize_runs({0: rows, 250: other})


if __name__ == "__main__":
    unittest.main()
