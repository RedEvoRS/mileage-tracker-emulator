"""Synthetic saved-run tests. No emulator, credentials or live viewer required."""

from contextlib import redirect_stdout
import csv
from datetime import datetime, timedelta, timezone
import io
import json
import math
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import mileage_accuracy as ma  # noqa: E402

DAY = "2025-01-01"
# Late in the local day, already the next UTC day.
ORIGIN = datetime(2025, 1, 2, 1, tzinfo=timezone.utc)
ROUTE = """park 60 # ignition
drive 0 800m 30
park 40
turn 90 20 10
drive 90 800m 30
park 1800 # errand
drive 270 1mi 30
park 30 # home
"""


class AccuracyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.work = self.root / "work/year/unit"
        self.state = self.root / "state/unit"
        (self.work / "routes").mkdir(parents=True)
        (self.state / "logs").mkdir(parents=True)
        self.route = self.work / "routes" / f"{DAY}.route"
        self.route.write_text(ROUTE, encoding="utf-8")
        self.plan = ma.drives(self.route, 2)
        self.logs = [(ORIGIN, d.start_ms - 5000, [(f"t{i}.gpx", "1.00")]) for i, d in enumerate(self.plan)]
        self.trips = [self.record(d.start_ms + 2000) for d in self.plan]

    def record(self, ms, miles=1.0):
        start = ORIGIN + timedelta(milliseconds=ms)
        tid = start.strftime("%Y-%m-%dT%H-%M-%SZ")
        gpx = self.state / "data/2025-01" / f"{tid}.gpx"
        gpx.parent.mkdir(parents=True, exist_ok=True)
        points = "".join(f"<trkpt><time>{(start + timedelta(seconds=s)).isoformat()}</time></trkpt>"
                         for s in (0, 1, 5))
        gpx.write_text(f'<gpx xmlns="urn:gpx"><trk>{points}</trk></gpx>', encoding="utf-8")
        info = dict(start_time=start.isoformat(), distance_miles=miles, trip_id=tid)
        gpx.with_suffix(".json").write_text(json.dumps(info), encoding="utf-8")
        return start, miles, gpx

    def rows(self, trips, exports=None):
        return list(ma.day_rows("unit", DAY, self.plan, self.logs, trips, exports))

    def test_route_uses_saved_distances_and_arcs_and_keeps_red_light(self):
        self.assertAlmostEqual(self.plan[0].miles, (1600 + 10 * math.pi) / ma.MILES_TO_M)
        self.assertAlmostEqual(self.plan[1].miles, 1)
        with self.assertRaisesRegex(ValueError, "ignition parks"):
            ma.drives(self.route, 3)

    def test_sky_lines_do_not_count_as_legs(self):
        self.route.write_text(ROUTE.replace("park 40\n", "sky off # tunnel\npark 40\nsky on\n"), encoding="utf-8")
        self.assertEqual(ma.drives(self.route, 2), self.plan)

    def test_missing_first_upload_does_not_shift_later_trip(self):
        rows = self.rows(self.trips[1:])
        self.assertEqual([r["status"] for r in rows], ["missing", "matched"])
        self.assertIsNone(rows[0]["server_error_mi"])
        self.assertEqual(rows[1]["server_error_mi"], 0)
        self.assertEqual(rows[1]["max_gap_s"], 4)
        result = ma.summarize(rows)
        self.assertEqual(result["missing"], 1)
        self.assertEqual(result["server"]["count"], 1)
        self.assertEqual(result["firmware"]["count"], 2)
        self.assertEqual(result["export"]["count"], 0)

    def test_split_and_parked_recording_are_not_guessed(self):
        rows = self.rows(self.trips + [self.record(85000), self.record(600000)])
        summary = ma.summarize(rows)
        self.assertEqual([r["status"] for r in rows], ["ambiguous", "candidate", "candidate", "matched", "extra"])
        self.assertEqual(summary["extra"], 2)
        self.assertEqual(summary["ambiguous"], 1)
        self.assertEqual([r["drive"] for r in rows], [1, 1, 1, 2, None])
        self.assertEqual(summary["server"]["count"], 1)

    def test_missing_firmware_multiple_finalizations_and_bad_track(self):
        self.logs[0][2].clear()
        self.logs[1][2].append(("t2.gpx", "0.50"))
        path = self.trips[0][2]
        path.write_text("<gpx/>", encoding="utf-8")
        self.trips[1][2].unlink()
        rows = self.rows(self.trips)
        self.assertEqual(rows[0]["issues"], "missing_firmware invalid_track")
        self.assertEqual(rows[1]["issues"], "multiple_finalizations invalid_track")
        self.assertIsNone(ma.summarize(rows)["max_gap_s"])

    def test_export_is_checked_per_trip(self):
        rows = self.rows(self.trips, {self.trips[1][2].stem: 1.01})
        self.assertEqual(rows[0]["issues"], "missing_export")
        self.assertEqual(rows[1]["issues"], "export_mismatch")
        self.assertAlmostEqual(rows[1]["export_error_pct"], 1)

    def test_clock_evidence_required(self):
        self.logs[1] = (ORIGIN + timedelta(seconds=1), 100, [])
        with self.assertRaisesRegex(ValueError, "conflicting"):
            self.rows(self.trips)
        self.logs.clear()
        with self.assertRaisesRegex(ValueError, "no route clock"):
            self.rows(self.trips)

    def test_cancelling_errors_and_nearest_rank(self):
        base = self.rows(self.trips)[1]
        rows = [dict(base, drive=i, server_mi=1 + e, server_error_mi=e)
                for i, e in enumerate([0.2, -0.1, -0.1] + [0] * 17, 1)]
        stats = ma.summarize(rows)["server"]
        self.assertEqual(stats["bias_mi"], 0)
        self.assertEqual(stats["mean_abs_mi"], 0.02)
        self.assertEqual(stats["p95_abs_mi"], 0.1)
        self.assertEqual(stats["max_abs_mi"], 0.2)
        self.assertEqual(stats["worst"]["drive"], 1)

    def saved_run(self):
        (self.work / "settings.json").write_text('{"display_tz":"America/Chicago"}', encoding="utf-8")
        day = json.dumps(dict(date=DAY, planned_trips=2))
        (self.work / "days.jsonl").write_text(day + '\n{"date":', encoding="utf-8")
        for i, (_, elapsed, _) in enumerate(self.logs):
            clock = dict(elapsed_ms=elapsed, world_utc=(ORIGIN + timedelta(milliseconds=elapsed)).isoformat(),
                         distance_m=round(1600 + 10 * math.pi + ma.MILES_TO_M, 1))
            (self.state / f"logs/{i}.log").write_text(
                f"[gps] C++ GPS: route={DAY}.route, moving=0\n[control] ok {json.dumps(clock)}\n"
                f"[serial] Trip finalized: /trips/t{i}.gpx (1.00 mi)\n", encoding="utf-8")
        # This one belongs to a day that hasn't been committed to days.jsonl yet.
        self.record(86400000)

    def test_edited_route_is_not_used_as_reference(self):
        self.saved_run()
        self.route.write_text(ROUTE.replace("800m", "810m"), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "disagrees with GPS"):
            ma.sessions(self.state, {DAY: ma.drives(self.route, 2)})

    def test_parallel_report_uses_isolated_viewer_and_completed_local_days(self):
        self.saved_run()
        parent = self.work.parent / "batch"
        parent.mkdir()
        (parent / "parallel.json").write_text('{"boards":[{"board":"unit"}]}', encoding="utf-8")

        def viewer(dest, tracker, python, years, tz, **kwargs):
            self.assertEqual(years, ["2025"])
            self.assertEqual(tz, "America/Chicago")
            self.assertNotEqual(dest, self.state)
            self.assertEqual(len(list(dest.rglob("*.gpx"))), 2)
            text = "trip_id,distance_miles,row_type,trip_distance_miles,gpx_file,category\n"
            for _, _, gpx in reversed(self.trips):
                text += f"{gpx.stem},1,trip,,{gpx.name},\n"
            return {"years": {"2025": {"csv": text + ",2,total,,,all\n"}}}

        with patch.object(ma, "ROOT", self.root), patch.object(ma.viewer_sim, "run_viewer_query", viewer), \
                redirect_stdout(io.StringIO()):
            self.assertEqual(ma.main(["--board", "batch"]), 0)
            self.trips[0][2].with_suffix(".json").unlink()
            with self.assertRaisesRegex(ValueError, "no ingest summary"):
                ma.snapshot(self.state, {DAY}, ma.ZoneInfo("America/Chicago"), self.root / "scratch")
        out = self.root / "work/accuracy/batch"
        summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(summary["export"]["count"], 2)
        self.assertFalse((self.state / "viewer").exists())
        with (out / "trips.csv").open(encoding="utf-8") as file:
            rows = list(csv.DictReader(file))
        self.assertEqual([r["trip_id"] for r in rows], [t[2].stem for t in self.trips])

    def test_no_viewer_exit_code_for_missing_trip(self):
        self.saved_run()
        gpx = self.trips[0][2]
        gpx.unlink()
        gpx.with_suffix(".json").unlink()
        with patch.object(ma, "ROOT", self.root), redirect_stdout(io.StringIO()):
            self.assertEqual(ma.main(["--board", "unit", "--no-viewer"]), 1)
        summary = json.loads((self.root / "work/accuracy/unit/summary.json").read_text(encoding="utf-8"))
        self.assertFalse(summary["viewer_checked"])
        self.assertEqual(summary["missing"], 1)
