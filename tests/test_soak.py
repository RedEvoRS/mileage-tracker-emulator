"""Unit tests for tools/power_cut_soak.py helpers (no emulator required)."""

from contextlib import closing
from pathlib import Path
import sqlite3
import struct
import json
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

import power_cut_soak as soak  # noqa: E402


class SoakHelperTests(unittest.TestCase):
    def test_slowly_advancing_clock_finishes_delay_but_stalled_clock_is_bounded(self):
        worker = soak.SoakWorker("unit", 1, 1, {"s": 1}, SimpleNamespace(),
                                 threading.Event(), threading.Lock())
        worker._sleep = lambda *a: None
        ticks = iter((0, 3, 6, 9, 12, 15))
        worker._emu_time = lambda driver: next(ticks)
        with patch.object(soak.time, "monotonic", side_effect=(0, 12, 24, 36, 48, 60)):
            self.assertEqual(worker._sleep_emu(None, 15), 15)
        worker._emu_time = lambda driver: 0
        with patch.object(soak.time, "monotonic", side_effect=(0, 91)):
            with self.assertRaises(soak.StepFailure):
                worker._sleep_emu(None, 15)

    def test_failure_replay_keeps_hotswap_type_firmware_checkout_and_prefix(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rec = soak.CycleRecord("unit", 3, 2, 42, "s", "ack_write", 0.1, None, "ok", arm="C")
            report = soak.fatcheck.FatCheckReport("fixture")
            bundle = soak.preserve_failure(root / "board", "unit", rec, report, [], None,
                                           root / "failures", Path("/synthetic/fw v107"))
            payload = json.loads((bundle / "report.json").read_text())
            for key in ("replay_full_history", "replay_single_cycle"):
                self.assertIn("--board c782c-replay", payload[key])
                self.assertIn("--only-type s", payload[key])
                self.assertIn("fw v107", payload[key])

    def test_boot_observation_separates_delayed_old_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "events.db"
            with closing(sqlite3.connect(db_path)) as db, db:
                db.execute("CREATE TABLE devices (device_id TEXT, snapshot_json TEXT)")
                db.execute("INSERT INTO devices VALUES (?, ?)", ("emu-01", json.dumps(
                    dict(boot_counter=20, active=[dict(code=4008)]))))
            findings = [dict(source="events.db", kind=f"E{code}", detail=json.dumps(dict(boot_counter=boot)))
                        for code, boot in ((4008, 19), (4006, 20))]
            observed = soak.boot_observation(db_path, findings)
            self.assertEqual(observed["active_codes"], ["E4008"])
            self.assertEqual(observed["historical_codes"], ["E4008"])
            self.assertEqual(observed["current_boot_codes"], ["E4006"])

    def test_shutdown_that_finished_before_pull_is_a_phase_miss(self):
        worker = soak.SoakWorker("unit", 1, 1, {"s": 1}, SimpleNamespace(),
                                 threading.Event(), threading.Lock())
        commands = []
        worker._cmd = lambda driver, text, **kw: commands.append(text) or (
            "ok sd out (card will stay out at next boot)" if text == "sd out" else "ok")
        worker._boot_from_stopped = lambda *a: None
        worker._sleep_emu = lambda driver, seconds: commands.append(f"delay {seconds}") or seconds
        worker._sleep = lambda *a: None
        worker._emu_time = lambda *a: self.fail("must not query GPS after PMU stopped")
        worker._drain_findings = lambda driver: []
        spec = soak.CycleSpec(4147441205, "s", "shutdown_seal", 1.208, variant="ii", absent_s=9.178)
        with patch.object(soak, "wait_any"):
            stopped, findings = worker._run_hotswap(SimpleNamespace(events=[]), spec, "cut_hold")
        self.assertEqual((stopped, findings), ("pmu_off", []))
        self.assertFalse(worker.injection["injected_while_running"])
        self.assertIn("phase_missed", worker.injection)
        self.assertEqual(commands[-1], "sd in")
        self.assertLess(commands.index("usb off"), commands.index("delay 2"))
        self.assertLess(commands.index("delay 2"), commands.index("power long"))

    def test_fat_diff_distinguishes_entry_updates_from_invalid_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            previous, current = Path(tmp) / "old.img", Path(tmp) / "new.img"
            raw = bytearray(1536)
            for base in (512, 1024):
                struct.pack_into("<III", raw, base, 0x0FFFFFF8, 0x0FFFFFFF, 0x0FFFFFFF)
            previous.write_bytes(raw)
            struct.pack_into("<I", raw, 512 + 3 * 4, 0x0FFFFFFF)
            current.write_bytes(raw)
            rep = soak.fatcheck.FatCheckReport(str(current), bpb=dict(
                start_lba=0, reserved=1, num_fats=2, fat_sz=1, clusters=100, media=0xF8))
            diff = soak.fat_write_diff(previous, current, rep)
            self.assertEqual(diff["changed_sectors"], [1])
            self.assertEqual(diff["invalid_updates"], [])
            struct.pack_into("<I", raw, 512, 0)
            current.write_bytes(raw)
            diff = soak.fat_write_diff(previous, current, rep)
            self.assertEqual(diff["invalid_updates"][0]["cluster"], 0)
            self.assertEqual(diff["invalid_sector_dumps"][0]["lba"], 1)

    def test_hotswap_planning_covers_all_variants_and_phases(self):
        specs = [soak.plan_cycle(seed, {"s": 1}) for seed in range(300)]
        self.assertEqual({s.variant for s in specs}, {"i", "ii", "iii", "iv", "v"})
        self.assertEqual({s.submode for s in specs},
                         {"gpx_append", "upload_delete", "ack_write", "boot_mount", "shutdown_seal"})
        self.assertTrue(all(0 <= s.absent_s <= (0.2 if s.variant == "v" else 30) for s in specs))
        self.assertEqual(specs[42], soak.plan_cycle(42, {"s": 1}))

    def test_hotswap_order_for_all_variants(self):
        for variant in ("i", "ii", "iii", "iv", "v"):
            with self.subTest(variant=variant):
                worker = soak.SoakWorker("unit", 1, 1, {"s": 1}, SimpleNamespace(),
                                         threading.Event(), threading.Lock())
                commands, delays = [], []
                worker._cmd = lambda driver, text, commands=commands, **kw: commands.append(text) or (
                    'ok sd reseat {"upper_bound_emu_s":0.1}' if text == "sd reseat" else "ok")
                worker._boot_from_stopped = lambda *a: None
                worker._sleep_emu = lambda driver, seconds, delays=delays: delays.append(seconds) or seconds
                worker._emu_time = lambda driver: 1.0
                worker._drain_findings = lambda driver: []
                spec = soak.CycleSpec(1, "s", "gpx_append", 0.2, variant=variant, absent_s=0.1)
                with patch.object(soak, "wait_any"):
                    stopped, _ = worker._run_hotswap(SimpleNamespace(events=[]), spec, "cut_hold")
                self.assertEqual(stopped, "cut_hold")
                if variant == "v":
                    self.assertIn("sd reseat", commands)
                    self.assertNotIn("sd out", commands)
                    self.assertEqual(worker.injection["reseat_upper_bound_emu_s"], 0.1)
                else:
                    self.assertIn("sd out", commands)
                    self.assertIn("sd in", commands)
                    self.assertLess(commands.index("sd out"), commands.index("sd in"))
                if variant == "iv":
                    self.assertLess(commands.index("power cut hold"), commands.index("sd in"))
                elif variant != "v":
                    self.assertGreater(commands.index("power cut hold"), commands.index("sd in"))
                self.assertEqual("reset" in commands, variant == "ii")
                self.assertEqual(15 in delays, variant in ("i", "v"))

    def test_jsonl_is_appended_per_completed_cycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            args = SimpleNamespace(arm="C", firmware="v1.07", run_id="unit",
                                   records_jsonl=Path(tmp) / "records.jsonl")
            worker = soak.SoakWorker("unit", 1, 1, {"s": 1}, args, threading.Event(), threading.Lock())
            rec = soak.CycleRecord("unit", 1, 1, 10, "s", "gpx_append", 0.2, None, "ok")
            worker._append_record(rec)
            worker._append_record(rec)
            rows = [json.loads(line) for line in args.records_jsonl.read_text().splitlines()]
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["event"], "sd_out_in")
            self.assertEqual(rows[0]["firmware"], "v1.07")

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

    def test_card_guard_findings_become_an_emulator_artifact_not_firmware_damage(self):
        worker = soak.SoakWorker("unit", 1, 1, {"s": 1}, SimpleNamespace(), threading.Event(), threading.Lock())
        events = [dict(kind="boot_sector_zeroed", after_insert_wall_ms=3.0, repaired=True)]
        asked = []
        worker._cmd = lambda driver, text, expect="ok", timeout=25.0: asked.append(text) or (
            "ok sd guard " + json.dumps(dict(events=events)))
        worker._log = lambda message: asked.append(message)
        worker._collect_card_artifacts(None)
        self.assertEqual(worker.injection["emulator_artifact"], events)
        self.assertEqual(asked[0], "sd guard")
        self.assertIn("not counted as firmware damage", asked[1])
        worker.injection.clear()
        events.clear()
        worker._collect_card_artifacts(None)
        self.assertNotIn("emulator_artifact", worker.injection)
        worker._cmd = lambda driver, text, expect="ok", timeout=25.0: "error unknown command"
        worker._collect_card_artifacts(None)
        self.assertEqual(worker.injection["card_guard_error"], "error unknown command")

    def test_only_the_explained_boot_sector_write_is_forgiven(self):
        zero0 = dict(dt=0.005, lba=0, sectors=1, zero=True)
        other = dict(dt=0.1, lba=2, sectors=1, zero=False)
        trace = dict(reserved_write_count=2, reserved_writes=[zero0, other])
        self.assertEqual(soak.reserved_writes_unexplained(dict(card_trace=trace)), 2)  # no guard report
        self.assertEqual(soak.reserved_writes_unexplained(
            dict(card_trace=trace, emulator_artifact=[dict(repaired=True)])), 1)  # sector 2 still counts
        self.assertEqual(soak.reserved_writes_unexplained(
            dict(card_trace=dict(reserved_write_count=1, reserved_writes=[zero0]),
                 emulator_artifact=[dict(repaired=True)])), 0)
        self.assertEqual(soak.reserved_writes_unexplained({}), 0)

    def test_summary_counts_emulator_artifacts_separately(self):
        clean = soak.CycleRecord("soak-01", 1, 1, 10, "s", "boot_mount", 0.0, None, "ok")
        hit = soak.CycleRecord("soak-01", 1, 2, 11, "s", "boot_mount", 0.0, None, "ok",
                               injection=dict(emulator_artifact=[dict(repaired=True)]))
        summary = soak.summarize_records([clean, hit], 60.0)
        self.assertEqual((summary["emulator_artifacts"], summary["damaged"]), (1, 0))
        self.assertIn("Emulator artifacts (card model; not firmware damage): 1", soak.format_summary(summary))

    def test_reseat_hold_option_reaches_the_runner_only_when_set(self):
        def command(**extra):
            args = SimpleNamespace(resume=True, start_utc="x", tracker_dir=None, server_python=None,
                                   esp_emu=None, arduino_cli=None, **extra)
            return soak.SoakWorker("unit", 1, 1, {"s": 1}, args, threading.Event(), threading.Lock())._build_cmd()
        self.assertNotIn("--reseat-hold-ms", command())
        self.assertNotIn("--reseat-hold-ms", command(reseat_hold_ms=None))
        cmd = command(reseat_hold_ms=0)
        self.assertEqual(cmd[cmd.index("--reseat-hold-ms") + 1], "0")


if __name__ == "__main__":
    unittest.main()
