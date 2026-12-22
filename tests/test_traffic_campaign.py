"""Traffic campaign tests with temporary synthetic firmware and GPX stand-ins."""
import math
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import traffic_campaign as campaign  # noqa: E402


class TrafficTests(unittest.TestCase):
    def test_reference_lengths_and_timing(self):
        for phase in (0, 250, 500, 750):
            routes = dict(campaign.routes(phase))
            self.assertEqual(len(routes), 24)
            for name, text in routes.items():
                route = campaign.RouteSchedule.parse(name, text)
                self.assertEqual(route.legs[1][1], 20000 + phase)
                self.assertEqual(route.legs[2][0], "park")
                self.assertLess(route.legs[2][1], 90000)
                self.assertGreater(route.legs[3][1], 90000)
                if name.startswith("crossing_"):
                    stop = int(name.split("_")[1][:-1])
                    self.assertEqual(route.legs[3][1] - route.legs[2][1], 1000 * stop)
            for name, distance in (("queue", 2300), ("garage_loop", 800 + math.tau * 20),
                                   ("drive_through", 890), ("control", 1600)):
                self.assertAlmostEqual(campaign.RouteSchedule.parse(name, routes[name]).total_dist_m, distance)

    def test_board_repros_match_host_routes(self):
        routes = dict(campaign.routes())
        for case in ("drive_through", "garage_loop", "crossing_295s"):
            path = campaign.ROOT / "routes" / f"traffic_{case}.route"
            board = campaign.RouteSchedule.from_file(path)
            host = campaign.RouteSchedule.parse(case, routes[case])
            # The board's route may cut a leg in two to place a `sky` line. The drive must stay the same.
            self.assertEqual((board.total_ms, board.total_dist_m), (host.total_ms, host.total_dist_m), case)
            for ms in range(0, host.total_ms + 1000, 1000):
                self.assertEqual(board.progress(ms)["distance_m"], host.progress(ms)["distance_m"], (case, ms))

    def test_signed_delta_and_absolute_change_are_distinct(self):
        before = dict(server_m=102, error_m=2)
        after = dict(server_m=99, error_m=-1)
        row = campaign.compare("control", "clear", 250, 100, before, after)
        self.assertEqual(row["server_delta_m"], -3)
        self.assertEqual(row["absolute_error_change_m"], -1)

    def test_split_trips_use_separate_gap_measurements_and_summed_miles(self):
        class Summary:
            METERS_PER_MILE = 1609.344

            @staticmethod
            def parse_gpx(data):
                from datetime import datetime, timedelta
                first = datetime(2025, 1, 1) + timedelta(hours=int(data))
                return {"segments": [[{"time": first}, {"time": first + timedelta(seconds=2)}]]}

            @staticmethod
            def summarize(parsed):
                return {"distance_miles": 0.5}

        def fake_run(command, **kwargs):
            for i in range(2):
                (Path(command[-1]) / f"{i}.gpx").write_text(str(i), encoding="utf-8")
            return campaign.subprocess.CompletedProcess(command, 0, stdout="1600 1580 2 0")

        with patch.object(campaign.subprocess, "run", fake_run):
            result = campaign.measure("unused", campaign.ROOT / "routes/traffic_crossing_295s.route",
                                      "urban", Summary)
        self.assertEqual(result, dict(trips=2, resumes=0, firmware_m=1580, server_m=1609.344,
                                      error_m=9.344, max_gap_s=2))

    def test_build_isolation_and_cached_version_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            firmware = root / "firmware"
            host, sketch = firmware / "host_test", firmware / "04_trip_logger"
            for folder in (sketch, host / "stubs", host / "display_stubs"):
                folder.mkdir(parents=True)
            for path in (host / "test_gps.cpp", host / "assertions_enabled.h", sketch / "04_trip_logger.ino",
                         sketch / "event_log.cpp", host / "stubs/TinyGPSPlus.h"):
                path.touch()
            (sketch / "secrets.h").write_text("dummy", encoding="utf-8")
            (firmware / "secrets.h.example").write_text("example", encoding="utf-8")
            dest = root / "temp"
            with patch.object(campaign, "compiler", return_value=["c++"]), \
                    patch.object(campaign.subprocess, "run") as run, \
                    patch.object(campaign.subprocess, "check_output", return_value="v1.14\n"), \
                    self.assertRaisesRegex(RuntimeError, "version disagrees"):
                campaign.build(root, root, dest, "v1.15")
            self.assertIn(str(dest / "04_trip_logger"), run.call_args.args[0])
            self.assertFalse((dest / "04_trip_logger/secrets.h").exists())
            self.assertEqual((dest / "secrets.h").read_text(encoding="utf-8"), "example")
            self.assertFalse((dest / "stubs/TinyGPSPlus.h").exists())
