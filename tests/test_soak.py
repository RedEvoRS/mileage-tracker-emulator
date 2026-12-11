"""Unit tests for tools/power_cut_soak.py helpers (no emulator required)."""

from contextlib import closing
from datetime import datetime
from pathlib import Path
import json
import shlex
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

import power_cut_soak as soak  # noqa: E402
from reset_campaign import ResetWorker, reset_findings  # noqa: E402


class SoakHelperTests(unittest.TestCase):
    def test_shutdown_long_press_waits_for_usb_irq_batch_in_emulated_time(self):
        for actual_scale in (2, 7, 20):
            with self.subTest(actual_scale=actual_scale):
                clock = {"seconds": 0.0}
                worker = soak.SoakWorker.__new__(soak.SoakWorker)
                worker.args = SimpleNamespace(fast_scale=7)
                worker._boot_from_stopped = lambda *a: None
                worker._drain_findings = lambda *a: []
                worker._gps_elapsed = lambda *a, clock=clock: clock["seconds"]

                def delay(driver, seconds, clock=clock, actual_scale=actual_scale):
                    clock["seconds"] += seconds * actual_scale

                def command(driver, text, clock=clock, **kwargs):
                    if text == "usb off":
                        clock["seconds"] = 0.0
                    if text == "power long":
                        self.assertGreaterEqual(clock["seconds"], 2 - 1e-9)
                    return "ok"

                worker._sleep, worker._cmd = delay, command
                spec = soak.plan_cycle(3712333466, {"f": 1})
                with patch.object(soak, "wait_any", return_value=("ready", "synthetic")):
                    stopped, findings = worker._run_cycle(object(), spec, "cut_hold")
                self.assertEqual((stopped, findings), ("cut_hold", []))

    def test_seed_sequence_continues_without_repeating_after_rollover(self):
        for seed, offset in ((782100, 121), (782101, 138), (782102, 126)):
            uninterrupted = soak.resumed_rng(seed, 0)
            all_seeds = [uninterrupted.randrange(0, 2**32) for _ in range(offset + 20)]
            continued = soak.resumed_rng(seed, offset)
            tail = [continued.randrange(0, 2**32) for _ in range(20)]
            self.assertEqual(tail, all_seeds[offset:])
            self.assertNotEqual(tail[0], all_seeds[0])
        with self.assertRaises(ValueError):
            soak.resumed_rng(1, -1)

    def test_failure_replay_keeps_late_trip_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spec = soak.plan_cycle(4, {"h": 1})
            rec = soak.CycleRecord("c782a-test-01", 1, 1, 4, "h", spec.submode,
                                   spec.offset_s, spec.emu_offset_s, "ok")
            report = soak.fatcheck.FatCheckReport("synthetic.img")
            bundle = soak.preserve_failure(root / "state", rec.board, rec, report, [], None,
                                           failure_root=root / "failures", weights={"h": 1})
            payload = json.loads((bundle / "report.json").read_text())
            replay = shlex.split(payload["replay_single_cycle"])
            kind = replay[replay.index("--only-type") + 1]
            seed = int(replay[replay.index("--cycle-seed") + 1])
            self.assertEqual(soak.plan_cycle(seed, {kind: 1}), spec)
            history = shlex.split(payload["replay_full_history"])
            self.assertEqual(soak.parse_weights(history[history.index("--weights") + 1])["h"], 1)
            self.assertTrue(replay[replay.index("--board") + 1].startswith("c782a-"))

    def test_late_trip_samples_full_range_and_flush_phases(self):
        specs = [soak.plan_cycle(seed, {"h": 1}) for seed in range(1000)]
        self.assertEqual({s.submode for s in specs}, {"late_random", "flush_before", "flush_after"})
        self.assertTrue(all(60 <= s.emu_offset_s <= 1800 for s in specs))
        self.assertGreater(max(s.emu_offset_s for s in specs), 1790)
        self.assertLess(min(s.emu_offset_s for s in specs), 61)
        self.assertLess(sum(s.emu_offset_s for s in specs) / len(specs), 600)

    def test_parse_weights_and_plan_cycle_are_deterministic(self):
        weights = soak.parse_weights("a=10, c=20, g=5")
        self.assertEqual(weights["a"], 10.0)
        self.assertEqual(weights["b"], 0.0)
        self.assertEqual(weights["c"], 20.0)
        self.assertEqual(soak.plan_cycle(42, weights), soak.plan_cycle(42, weights))
        spec_c = soak.plan_cycle(7, {"c": 1.0})
        self.assertEqual(spec_c.cycle_type, "c")
        self.assertIsNotNone(spec_c.emu_offset_s)
        self.assertGreaterEqual(spec_c.emu_offset_s, 0.0)
        self.assertLessEqual(spec_c.emu_offset_s, 2.0)
        with self.assertRaises(ValueError):
            soak.parse_weights("z=1")
        with self.assertRaises(ValueError):
            soak.parse_weights("a=0,b=0")

    def test_watchdog_panic_does_not_hide_a_later_crash(self):
        lines = ["Task watchdog got triggered", "Backtrace: expected", "Rebooting...",
                 "Backtrace: unrelated", "ERROR: could not create trip file"]
        hits = reset_findings(lines, True)
        self.assertEqual([f["kind"] for f in hits], ["crash", "E4006"])
        self.assertEqual(hits[0]["line"], "Backtrace: unrelated")
        self.assertEqual(len(reset_findings(lines, False)), 3)

    def test_shutdown_can_win_after_runner_acknowledged_reset(self):
        worker = Mock(spec=ResetWorker)
        worker.evidence = {}
        worker.wait_for.return_value = "Preparing PMU power-off (battery critical / idle)."
        worker.command.side_effect = lambda cmd, *args: "ok soft reset" if cmd == "reset" else "ok"
        worker.hold.return_value = False
        worker.observe_reboot.return_value = "setup"
        spec = soak.CycleSpec(17, "f", "shutdown", 0)
        self.assertEqual(ResetWorker.phase_reset(worker, spec), "reset_ack_then_pmu_off")
        worker.hold.assert_called_once_with(allow_off=True)
        worker.check_at_event.assert_called_once()
        worker.release.assert_not_called()
        self.assertEqual(worker.evidence["control"], "ok soft reset")

    def test_queued_post_records_real_offset_and_skips_elapsed_delay(self):
        worker = Mock(spec=ResetWorker)
        worker.evidence = {}
        stamp = "2026-01-01 03:45:12,500"
        posted = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S,%f").timestamp()
        worker.wait_for.return_value = stamp + ' [INFO] "POST /v1/device-events HTTP/1.1" 200'
        worker.command.return_value = "ok soft reset"
        worker.hold.return_value = True
        worker.observe_reboot.return_value = "setup"
        spec = soak.CycleSpec(22, "c", "post_events_200", 0.1)
        with patch("reset_campaign.time.time", return_value=posted + 0.5):
            self.assertEqual(ResetWorker.phase_reset(worker, spec), "soft_reset")
        worker.delay.assert_called_once_with(0.0)
        self.assertEqual(worker.evidence["post_to_reset_request_wall_s"], 0.5)

    def test_snapshot_image_matches_source_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            src, dst = Path(tmp) / "src.img", Path(tmp) / "dst.img"
            raw = bytearray(2 * 1024 * 1024 + 4096)
            raw[0:16] = b"FAT32-HEADER-123"
            raw[2 * 1024 * 1024 + 100:2 * 1024 * 1024 + 108] = b"TAILBYTE"
            src.write_bytes(raw)
            soak.snapshot_image(src, dst)
            self.assertEqual(dst.read_bytes(), bytes(raw))

    def test_serial_and_events_db_watchers_classify_errors(self):
        serial = [
            "Setup complete. Logging trips.",
            "WARNING: microSD filesystem check failed (fat_reserved) -- card not used.",
            "Guru Meditation Error: Core 0 panic'ed",
            "ERROR: write to /trips/t000001.gpx failed -- ending trip.",
            "fsck: could not repair /trips/t000002.gpx (write failed)",
        ]
        found = soak.scan_serial_errors(serial)
        self.assertEqual([(f["kind"], f["stop"]) for f in found], [
            ("E4011", True), ("crash", True), ("E4006", False), ("E4007", False),
        ])

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "events.db"
            with closing(sqlite3.connect(db_path)) as db, db:
                db.execute("CREATE TABLE events (code INTEGER, canonical_json TEXT)")
                db.executemany("INSERT INTO events VALUES (?, ?)", [
                    (1000, '{"code":1000}'),
                    (4008, '{"code":4008,"operation":"ack"}'),
                    (4011, '{"code":4011,"reason":"fat_reserved"}'),
                ])
            last, evs = soak.poll_events_db(db_path, 0)
            self.assertEqual(last, 3)
            self.assertEqual([(e["kind"], e["stop"]) for e in evs], [("E4008", False), ("E4011", True)])
            last2, evs2 = soak.poll_events_db(db_path, last)
            self.assertEqual((last2, evs2), (3, []))

    def test_summarize_records_aggregates_per_type_and_benign_kinds(self):
        recs = [
            soak.CycleRecord("soak-01", 1, 1, 10, "a", "driving", 0.5, None, "ok"),
            soak.CycleRecord("soak-01", 1, 2, 11, "c", "post_events_200", 0.1, 0.7, "benign",
                             benign_kinds=["lost_clusters"]),
        ]
        summary = soak.summarize_records(recs, 120.0)
        self.assertEqual(summary["total_cycles"], 2)
        self.assertEqual(summary["ok"], 1)
        self.assertEqual(summary["benign"], 1)
        self.assertEqual(summary["benign_kinds"], {"lost_clusters": 1})
        self.assertIn("Soak summary: 2 cycles", soak.format_summary(summary))


if __name__ == "__main__":
    unittest.main()
