"""Unit tests for esp-emu/scenario.py (no ESP-EMU, compiler or network required)."""

import contextlib
from contextlib import closing, contextmanager
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import struct
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("emu_scenario", ROOT / "esp-emu/scenario.py")
scenario = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = scenario
SPEC.loader.exec_module(scenario)

MKFAT_SPEC = importlib.util.spec_from_file_location("mkfat32", ROOT / "esp-emu/mkfat32.py")
mkfat32 = importlib.util.module_from_spec(MKFAT_SPEC)
MKFAT_SPEC.loader.exec_module(mkfat32)


def write_fat32_trip(image_path: Path, filename_83: bytes, payload: bytes) -> None:
    """Place /TRIPS/<filename> inside a freshly created mkfat32.py image."""
    with image_path.open("r+b") as f:
        bpb = f.read(512)
        bps, spc, reserved, fats = struct.unpack_from("<H", bpb, 11)[0], bpb[13], struct.unpack_from("<H", bpb, 14)[0], bpb[16]
        fat_sz = struct.unpack_from("<I", bpb, 36)[0]
        fat_start, data_start, cluster_bytes = reserved * bps, (reserved + fats * fat_sz) * bps, spc * bps
        for fat_idx in range(fats):
            f.seek(fat_start + fat_idx * fat_sz * bps + 12)
            f.write(struct.pack("<II", 0x0FFFFFFF, 0x0FFFFFFF))

        def entry(name11: bytes, attr: int, cluster: int, size: int) -> bytes:
            e = bytearray(32)
            e[0:11], e[11] = name11, attr
            struct.pack_into("<H", e, 20, (cluster >> 16) & 0xFFFF)
            struct.pack_into("<H", e, 26, cluster & 0xFFFF)
            struct.pack_into("<I", e, 28, size)
            return bytes(e)

        f.seek(data_start)
        f.write(entry(b"TRIPS      ", 0x10, 3, 0))
        f.seek(data_start + cluster_bytes)
        f.write(entry(filename_83, 0x20, 4, len(payload)))
        f.seek(data_start + 2 * cluster_bytes)
        f.write(payload)


def make_events_db(state_dir: Path, *, status_seq: int = 1,
                   events: list[tuple] = (), conditions: list[tuple[int, str]] = (),
                   snapshot_boot: str | None = "b1") -> None:
    """events: (code, transition[, context[, boot_id]]); boot_id defaults to b1.

    snapshot_boot is the boot named by the newest accepted check-in (None: no check-in yet).
    """
    db_path = state_dir / "data/diagnostics/events.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute("CREATE TABLE devices (device_id TEXT PRIMARY KEY, status_sequence INTEGER, snapshot_json TEXT)")
        db.execute("CREATE TABLE events (device_id TEXT, boot_id TEXT, sequence INTEGER, code INTEGER, canonical_json TEXT)")
        db.execute("CREATE TABLE device_conditions (device_id TEXT, code INTEGER, state TEXT)")
        snapshot = json.dumps({"boot_id": snapshot_boot, "status_sequence": status_seq}) if snapshot_boot else None
        db.execute("INSERT INTO devices VALUES ('emu-01', ?, ?)", (status_seq, snapshot))
        for seq, item in enumerate(events, 1):
            code, trans = item[0], item[1]
            payload = {"code": code, "transition": trans}
            if len(item) > 2 and item[2] is not None:
                payload["context"] = item[2]
            boot = item[3] if len(item) > 3 else "b1"
            db.execute("INSERT INTO events VALUES ('emu-01', ?, ?, ?, ?)", (boot, seq, code, json.dumps(payload)))
        for code, state in conditions:
            db.execute("INSERT INTO device_conditions VALUES ('emu-01', ?, ?)", (code, state))


def write_trip_pair(state_dir: Path, month: str, name: str, *, distance_miles: float,
                    gpx_bytes: bytes = b"<gpx/>", start_time: str | None = None,
                    end_time: str | None = None, duration_seconds: float | None = None) -> None:
    folder = state_dir / "data" / month
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{name}.gpx").write_bytes(gpx_bytes)
    summary = {"trip_id": name, "distance_miles": distance_miles}
    if start_time is not None:
        summary["start_time"] = start_time
    if end_time is not None:
        summary["end_time"] = end_time
    if duration_seconds is not None:
        summary["duration_seconds"] = duration_seconds
    (folder / f"{name}.json").write_text(json.dumps(summary), encoding="utf-8")


FAKE_RUNNER = """
import os, signal, sys, time
from pathlib import Path
mode = os.environ.get("FAKE_MODE", "normal")
board = sys.argv[sys.argv.index("--board") + 1]
if mode == "build_fail":
    print("Building v1.00; diagnostics enrollment.", flush=True)
    print("Used platform Version Path", flush=True)
    print("Error during build: exit status 1", flush=True)
    print("Runner: Firmware build failed (compiler exit 1)", file=sys.stderr, flush=True)
    print("Build error: sketch.ino:42:5: error: 'gpsFix' was not declared in this scope", file=sys.stderr, flush=True)
    print("Build log: build/" + board + "/compile.log", file=sys.stderr, flush=True)
    sys.exit(1)
state = Path(os.getcwd()) / "state" / board
(state / "logs").mkdir(parents=True, exist_ok=True)
log = (state / "logs/20261210T000000.000000Z.log").open("w", encoding="utf-8")
def emit(stream, text):
    line = f"2026-12-10T00:00:00.000+00:00 [{stream}] {text}"
    print(line, flush=True); log.write(line + "\\n"); log.flush()
if mode == "ignore_quit":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    if hasattr(signal, "SIGINT"):
        signal.signal(signal.SIGINT, lambda *_: sys.exit(0))
print("Commands: server down|up, quit.", flush=True)
emit("serial", "Setup complete. Logging trips.")
emit("server", '127.0.0.1 - "POST /v1/device-events HTTP/1.1" 200 -')
if mode == "forbidden":
    emit("serial", "ERROR: unexpected boom")
if mode == "crash":
    log.close(); sys.exit(2)
for raw in sys.stdin:
    cmd = raw.strip()
    if cmd == "quit":
        if mode == "ignore_quit":
            time.sleep(5); continue
        emit("control", "ok quitting"); break
    elif cmd == "server down":
        emit("control", "ok server down"); emit("serial", "Upload /trips/t000001.gpx -> HTTP -1")
    elif cmd == "server up":
        emit("control", "ok server up"); emit("serial", "Upload /trips/t000001.gpx -> HTTP 200")
        emit("server", '127.0.0.1 - "POST /v1/device-events HTTP/1.1" 200 -')
    elif cmd == "bad cmd":
        emit("control", "error unknown command: bad")
    elif cmd == "slow cmd":
        time.sleep(2); emit("control", "ok late")
    elif cmd == "power cut":
        emit("gps", "GPS stopped: sent=100 B; world UTC=2026-12-10T10:01:02.000+00:00")
        emit("control", "ok power cut; rebooted")
    elif cmd == "gps status":
        emit("control", 'ok {"elapsed_ms":60000,"duration_ms":120000,"distance_m":500.0,"world_utc":"2026-12-10T10:00:30.000+00:00"}')
    elif cmd:
        emit("control", f"ok {cmd}")
log.close()
"""


class ValidationAndSelectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "routes").mkdir()
        (self.root / "routes/quick_trip.route").write_text("origin 45 -93\npark 1\n", encoding="utf-8")
        (self.root / "scenarios").mkdir()

    def write_toml(self, name: str, body: str) -> Path:
        path = self.root / "scenarios" / name
        path.write_text(body, encoding="utf-8")
        return path

    def test_valid_scenario_loads_defaults_and_codes(self):
        path = self.write_toml("ok.toml", (
            'name = "sample_one"\ndescription = "Sample"\nforbid_serial = ["PANIC"]\n'
            'defines = ["WATCHDOG_BENCH_STARTUP_HANG", "TEST_VAL=42"]\n'
            '[[step]]\nwait = "Setup complete"\n[[step]]\ndo = "server down"\n[[step]]\nsleep = 0.2\n'
            '[[step]]\ncheck = "events"\nraised = ["E5003", 4001]\ncleared = ["e5003"]\nsnapshot_accepted = true\n'
            '[[step]]\ndo = "quit"\n'
            '[[step]]\nrestart = true\n'
            '[[step]]\nwait = "Trip storage: microSD"\n'
            '[[step]]\ndo = "quit"\n'
            '[[step]]\nrestart = true\ndefines = ["SECOND_FLAG=7"]\n'
            '[[step]]\nwait = "Setup complete"\n'
        ))
        sc = scenario.load_scenario(path, root=self.root)
        self.assertEqual((sc.board, sc.fast, sc.board_sim, sc.slow), ("scn-sample_one", True, False, False))
        self.assertEqual(sc.defines, ["WATCHDOG_BENCH_STARTUP_HANG", "TEST_VAL=42"])
        self.assertEqual((sc.steps[3]["raised"], sc.steps[3]["cleared"]), ([5003, 4001], [5003]))
        self.assertEqual(sc.steps[5], {"action": "restart", "defines": []})
        self.assertEqual(sc.steps[8], {"action": "restart", "defines": ["SECOND_FLAG=7"]})

    def test_gps_seed_reaches_every_boot_and_the_command_line_wins(self):
        path = self.write_toml("seed.toml", 'name = "seed"\ndescription = "d"\ngps_seed = 3\n[[step]]\nsleep = 1\n')
        sc = scenario.load_scenario(path, root=self.root)
        for fresh in (True, False):
            cmd = scenario.build_runner_command(sc, root=self.root, fresh=fresh)
            self.assertEqual(cmd[cmd.index("--gps-seed") + 1], "3")
        sc.gps_seed = 0
        self.assertNotIn("--gps-seed", scenario.build_runner_command(sc, root=self.root))
        for bad in ("-1", '"3"', "1.5", "true", str(2**63)):
            path = self.write_toml("bad.toml", f'name = "seed"\ndescription = "d"\ngps_seed = {bad}\n[[step]]\nsleep = 1\n')
            with self.subTest(bad=bad), self.assertRaisesRegex(scenario.ValidationError, "gps_seed"):
                scenario.load_scenario(path, root=self.root)

        path = self.write_toml("seed.toml", 'name = "seed"\ndescription = "d"\ngps_seed = 3\n[[step]]\nsleep = 1\n')
        seen = []
        result = Mock(status="PASS")
        with patch.object(scenario, "ROOT", self.root), patch.object(scenario, "install_signal_handlers"), \
                patch.object(scenario, "format_result", return_value=""), \
                patch.object(scenario, "run_scenario", side_effect=lambda sc, **_: seen.append(sc.gps_seed) or result):
            self.assertEqual(scenario.main([str(path)]), 0)
            self.assertEqual(scenario.main([str(path), "--gps-seed", "9"]), 0)
            self.assertEqual(scenario.main([str(path), "--gps-seed", "0"]), 0)
        self.assertEqual(seen, [3, 9, 0])

    def test_nearly_full_card_and_gdb_wifi_options(self):
        body = 'name = "opt"\ndescription = "d"\n{}\n[[step]]\nsleep = 1\n'
        sc = scenario.load_scenario(self.write_toml("opt.toml", body.format("sd_free_kib = 100\ngdb_wifi = true")), root=self.root)
        first, later = (scenario.build_runner_command(sc, root=self.root, fresh=fresh) for fresh in (True, False))
        self.assertEqual(first[first.index("--sd-free-kib") + 1], "100")
        self.assertNotIn("--sd-free-kib", later)  # the card exists by then
        most = self.write_toml("opt.toml", body.format("sd_free_kib = 204800"))
        self.assertEqual(scenario.load_scenario(most, root=self.root).sd_free_kib, 204800)
        self.assertTrue("--gdb-wifi" in first and "--gdb-wifi" in later)
        for bad, field in (("sd_free_kib = -1", "sd_free_kib"), ("sd_free_kib = 204801", "at most 204800"), ("gdb_wifi = 1", "gdb_wifi")):
            with self.subTest(bad=bad), self.assertRaisesRegex(scenario.ValidationError, field):
                scenario.load_scenario(self.write_toml("opt.toml", body.format(bad)), root=self.root)

    def test_min_counters(self):
        check = '[[step]]\ncheck = "events"\nmin_counters = {{ {} }}\n'
        body = 'name = "count"\ndescription = "d"\n[[step]]\ndo = "quit"\n' + check
        step = scenario.load_scenario(self.write_toml("c.toml", body.format("E5001 = 2")), root=self.root).steps[1]
        for bad in ("", "5001 = 0", "nope = 1"):
            with self.subTest(bad=bad), self.assertRaisesRegex(scenario.ValidationError, "min_counters"):
                scenario.load_scenario(self.write_toml("c.toml", body.format(bad)), root=self.root)
        with self.assertRaisesRegex(scenario.StepFailure, "database missing"):
            scenario.check_events(self.root, step, "s")
        make_events_db(self.root)
        with self.assertRaisesRegex(scenario.StepFailure, r"E5001 counted at least 2 times .*got 0"):
            scenario.check_events(self.root, step, "s")
        for count, passes in ((1, False), (2, True)):
            with closing(sqlite3.connect(self.root / "data/diagnostics/events.db")) as db, db:
                db.execute("UPDATE devices SET snapshot_json = ?", (json.dumps({"counters": {"5001": count}}),))
            with self.subTest(count=count), contextlib.nullcontext() if passes else self.assertRaises(scenario.StepFailure):
                scenario.check_events(self.root, step, "s")

    def test_gps_fix_seconds_reaches_every_boot(self):
        body = 'name = "fix"\ndescription = "d"\n{}\n[[step]]\nsleep = 1\n'
        sc = scenario.load_scenario(self.write_toml("fix.toml", body.format("gps_fix_seconds = 0")), root=self.root)
        for fresh in (True, False):
            cmd = scenario.build_runner_command(sc, root=self.root, fresh=fresh)
            self.assertEqual(cmd[cmd.index("--gps-fix-seconds") + 1], "0")
        sc = scenario.load_scenario(self.write_toml("fix.toml", body.format("")), root=self.root)
        self.assertNotIn("--gps-fix-seconds", scenario.build_runner_command(sc, root=self.root))
        for bad in ("-1", "3601", "1.5", "true"):
            path = self.write_toml("fix.toml", body.format(f"gps_fix_seconds = {bad}"))
            with self.subTest(bad=bad), self.assertRaisesRegex(scenario.ValidationError, "gps_fix_seconds"):
                scenario.load_scenario(path, root=self.root)

    def test_start_utc_display_tz_and_viewer_check_validation_and_commands(self):
        path = self.write_toml("ny.toml", (
            'name = "ny_sample"\ndescription = "New Year"\n'
            'start_utc = "2026-01-01T04:57:27Z"\ndisplay_tz = "America/New_York"\n'
            '[[step]]\ndo = "quit"\n'
            '[[step]]\ncheck = "trips"\ncount = 1\ncrosses_utc = "2026-01-01T05:00:00Z"\n'
            '[[step]]\ncheck = "viewer"\nyear_miles = { "2025" = [0.85, 1.15], "2026" = [0.85, 1.15] }\n'
            'shared_trips = 1\nshares_match_total = true\nnew_year_splits = 1\n'
        ))
        sc = scenario.load_scenario(path, root=self.root)
        self.assertEqual((sc.start_utc, sc.display_tz), ("2026-01-01T04:57:27Z", "America/New_York"))
        fresh_cmd = scenario.build_runner_command(sc, root=self.root, fresh=True)
        self.assertEqual(fresh_cmd[fresh_cmd.index("--start-utc") + 1], "2026-01-01T04:57:27Z")
        self.assertEqual(fresh_cmd[fresh_cmd.index("--display-tz") + 1], "America/New_York")
        restart_cmd = scenario.build_runner_command(sc, root=self.root, fresh=False)
        self.assertNotIn("--start-utc", restart_cmd)
        self.assertNotIn("--display-tz", restart_cmd)

        bad_cases = [
            ("bad_start", 'name="a"\ndescription="d"\nstart_utc="2026-01-01"\n[[step]]\nsleep=1\n', "UTC timestamp"),
            ("bad_tz", 'name="a"\ndescription="d"\ndisplay_tz="Mars/Phobos"\n[[step]]\nsleep=1\n', "IANA timezone"),
            ("bad_cross", 'name="a"\ndescription="d"\n[[step]]\ncheck="trips"\ncrosses_utc="nope"\n', "UTC timestamp"),
            ("viewer_no_ym", 'name="a"\ndescription="d"\n[[step]]\ncheck="viewer"\nnew_year_splits=1\n', "year_miles"),
            ("viewer_one_year_shared", 'name="a"\ndescription="d"\n[[step]]\ncheck="viewer"\nyear_miles={"2025"=[0,1]}\nshared_trips=1\n', "at least two years"),
            ("viewer_bad_bounds", 'name="a"\ndescription="d"\n[[step]]\ncheck="viewer"\nyear_miles={"2025"=[2,1]}\n', "min .* <= max"),
            ("viewer_split_extra_yr", 'name="a"\ndescription="d"\n[[step]]\ncheck="viewer"\nyear_miles={"2025"=[0,1]}\nnew_year_splits={"2026"=1}\n', "listed in 'year_miles'"),
            ("viewer_row_extra_yr", 'name="a"\ndescription="d"\n[[step]]\ncheck="viewer"\nyear_miles={"2026"=[0,3]}\ntrip_rows=[{year="2025",start_offset="-05:00"}]\n', "listed in 'year_miles'"),
            ("viewer_row_bad_off", 'name="a"\ndescription="d"\n[[step]]\ncheck="viewer"\nyear_miles={"2026"=[0,3]}\ntrip_rows=[{year="2026",start_offset="EST"}]\n', "must match \\+-HH:MM"),
            ("viewer_row_empty", 'name="a"\ndescription="d"\n[[step]]\ncheck="viewer"\nyear_miles={"2026"=[0,3]}\ntrip_rows=[{year="2026"}]\n', "at least one row assertion"),
            ("trips_bad_month", 'name="a"\ndescription="d"\n[[step]]\ncheck="trips"\nmonth_folders=["2026-3"]\n', "YYYY-MM"),
            ("trips_bad_dur", 'name="a"\ndescription="d"\n[[step]]\ncheck="trips"\nduration_seconds=[300,200]\n', "min .* <= max"),
        ]
        trips = 'name="a"\ndescription="d"\n[[step]]\ncheck="trips"\n'
        viewer = 'name="a"\ndescription="d"\n[[step]]\ncheck="viewer"\nyear_miles={"2026"=[0,3]}\ntrip_rows=[{'
        bad_cases += [
            ("trips_month_13", trips + 'month_folders=["2026-13"]\n', "month 01-12"),
            ("trips_month_00", trips + 'month_folders=["2026-00"]\n', "month 01-12"),
            ("trips_year_0", trips + 'month_folders=["0000-05"]\n', "month 01-12"),
            ("trips_month_dup", trips + 'month_folders=["2026-03", "2026-04", "2026-03"]\n', "must not repeat"),
            ("trips_dur_bool", trips + 'duration_seconds=[true, 300]\n', "finite number"),
            ("trips_dur_len", trips + 'duration_seconds=[300]\n', "2-element"),
            ("trips_index_alone", trips + 'count=1\ntrip_index=0\n', "'trip_index' requires"),
            ("trips_index_neg", trips + 'trip_index=-1\nduration_seconds=[1,2]\n', "integer >= 0"),
            ("row_no_year", viewer + 'start_offset="-05:00"}]\n', "missing required key 'year'"),
            ("row_index_only", viewer + 'year="2026",index=1}]\n', "at least one row assertion"),
            ("row_neg_index", viewer + 'year="2026",index=-1,timing_status="complete"}]\n', "integer >= 0"),
            ("row_feb_30", viewer + 'year="2026",start_date="2026-02-30"}]\n', "real YYYY-MM-DD"),
            ("row_not_leap", viewer + 'year="2026",end_date="2026-02-29"}]\n', "real YYYY-MM-DD"),
            ("row_basic_date", viewer + 'year="2026",start_date="20260308"}]\n', "real YYYY-MM-DD"),
            ("row_month_13", viewer + 'year="2026",start_date="2026-13-01"}]\n', "real YYYY-MM-DD"),
            ("row_off_77_99", viewer + 'year="2026",start_offset="+77:99"}]\n', "within \\+-14:00"),
            ("row_off_15h", viewer + 'year="2026",end_offset="+15:00"}]\n', "within \\+-14:00"),
            ("row_off_60m", viewer + 'year="2026",start_offset="-05:60"}]\n', "minutes 00-59"),
            ("row_off_14_30", viewer + 'year="2026",start_offset="+14:30"}]\n', "within \\+-14:00"),
            ("row_dur_order", viewer + 'year="2026",duration_minutes=[5,1]}]\n', "min .* <= max"),
            ("row_dur_len", viewer + 'year="2026",duration_minutes=[5]}]\n', "2-element"),
            ("row_dur_neg", viewer + 'year="2026",duration_minutes=[-1,5]}]\n', ">= 0"),
            ("row_status", viewer + 'year="2026",timing_status="done"}]\n', "complete, partial or untimed"),
            ("row_contains_empty", viewer + 'year="2026",date_contains=""}]\n', "non-empty string"),
            ("row_unknown_key", viewer + 'year="2026",offset="-05:00"}]\n', "unknown key"),
            ("rows_empty", 'name="a"\ndescription="d"\n[[step]]\ncheck="viewer"\nyear_miles={"2026"=[0,3]}\ntrip_rows=[]\n', "non-empty list"),
        ]
        for label, body, err_re in bad_cases:
            with self.subTest(case=label):
                with self.assertRaisesRegex(scenario.ValidationError, err_re):
                    scenario.load_scenario(self.write_toml(f"{label}.toml", body), root=self.root)

        ok = self.write_toml("rows_ok.toml", (
            'name="rows_ok"\ndescription="d"\n[[step]]\ncheck="trips"\nmonth_folders=["2024-02", "2026-12"]\n'
            '[[step]]\ncheck="viewer"\nyear_miles={"2024"=[0,3]}\ntrip_rows=['
            '{year="2024",start_date="2024-02-29",start_offset="+14:00",end_offset="-12:00"},'
            '{year="2024",index=2,end_offset="+05:45",duration_minutes=[0,5]}]\n'
        ))
        rows_ok = scenario.load_scenario(ok, root=self.root)
        self.assertEqual(rows_ok.steps[0]["month_folders"], ["2024-02", "2026-12"])
        self.assertEqual(rows_ok.steps[1]["trip_rows"][1], {"year": "2024", "index": 2, "end_offset": "+05:45",
                                                           "duration_minutes": (0.0, 5.0)})

        # Every committed scenario in scenarios/ must validate cleanly.
        real = scenario.select_scenarios([], run_all=True, include_slow=True,
                                         scenarios_dir=ROOT / "scenarios", root=ROOT)
        names = {s.name for s in real}
        self.assertTrue({"new_year_utc", "new_year_west", "new_year_east", "new_year_parked"}.issubset(names))

    def test_validation_rejects_bad_keys_regex_missing_fields_and_post_quit(self):
        cases = [
            ("unknown_top", 'name="a"\ndescription="d"\nbogus=1\n[[step]]\nsleep=1\n', "unknown key"),
            ("missing_desc", 'name="a"\n[[step]]\nsleep=1\n', "missing required key 'description'"),
            ("bad_name", 'name="Bad Name"\ndescription="d"\n[[step]]\nsleep=1\n', "must match"),
            ("missing_route", 'name="a"\ndescription="d"\nroute="routes/none.route"\n[[step]]\nsleep=1\n', "route file not found"),
            ("bad_regex", 'name="a"\ndescription="d"\n[[step]]\nwait="[unclosed"\n', "invalid regex"),
            ("bad_stream", 'name="a"\ndescription="d"\n[[step]]\nwait="hi"\nstream="bogus"\n', "must be one of"),
            ("two_actions", 'name="a"\ndescription="d"\n[[step]]\ndo="quit"\nsleep=1\n', "exactly one"),
            ("previous_not_a_wait", 'name="a"\ndescription="d"\n[[step]]\ndo="reset"\n[[step]]\nwait="x"\nwith_previous=true\n', "right before it"),
            ("unknown_step_key", 'name="a"\ndescription="d"\n[[step]]\ndo="reset"\nextra=1\n', "unknown key"),
            ("empty_check", 'name="a"\ndescription="d"\n[[step]]\ncheck="trips"\n', "at least one assertion"),
            ("bad_code", 'name="a"\ndescription="d"\n[[step]]\ncheck="events"\nraised=[99]\n', "invalid diagnostic code"),
            ("bool_timeout", 'name="a"\ndescription="d"\ntimeout=true\n[[step]]\nsleep=1\n', "finite number"),
            ("sd_file_only", 'name="a"\ndescription="d"\n[[step]]\ncheck="sd"\nfile="/a"\n', "paired"),
            ("after_quit", 'name="a"\ndescription="d"\n[[step]]\ndo="quit"\n[[step]]\nwait="x"\n', "after 'do = \"quit\"'"),
            ("do_after_quit", 'name="a"\ndescription="d"\n[[step]]\ndo="quit"\n[[step]]\ndo="reset"\n', "after 'do = \"quit\"'"),
            ("after_second_quit", 'name="a"\ndescription="d"\n[[step]]\ndo="quit"\n[[step]]\nrestart=true\n[[step]]\ndo="quit"\n[[step]]\nwait="x"\n', "after 'do = \"quit\"'"),
            ("bad_define_not_list", 'name="a"\ndescription="d"\ndefines="FOO"\n[[step]]\nsleep=1\n', "must be a list of defines"),
            ("bad_define_lower", 'name="a"\ndescription="d"\ndefines=["lowercase"]\n[[step]]\nsleep=1\n', "invalid define"),
            ("bad_define_value", 'name="a"\ndescription="d"\ndefines=["FOO=bar"]\n[[step]]\nsleep=1\n', "invalid define"),
            ("bad_define_digits", 'name="a"\ndescription="d"\ndefines=["FOO=12345678901"]\n[[step]]\nsleep=1\n', "invalid define"),
            ("bad_define_space", 'name="a"\ndescription="d"\ndefines=["FOO -DBAR"]\n[[step]]\nsleep=1\n', "invalid define"),
            ("bad_define_int", 'name="a"\ndescription="d"\ndefines=[42]\n[[step]]\nsleep=1\n', "invalid define"),
            ("bad_restart_define", 'name="a"\ndescription="d"\n[[step]]\ndo="quit"\n[[step]]\nrestart=true\ndefines=["bad"]\n', "invalid define"),
            ("restart_false", 'name="a"\ndescription="d"\n[[step]]\ndo="quit"\n[[step]]\nrestart=false\n', "must be true"),
            ("restart_extra_key", 'name="a"\ndescription="d"\n[[step]]\ndo="quit"\n[[step]]\nrestart=true\ntimeout=5\n', "unknown key"),
            ("restart_first", 'name="a"\ndescription="d"\n[[step]]\nrestart=true\n', "must follow 'do = \"quit\"'"),
            ("restart_without_quit", 'name="a"\ndescription="d"\n[[step]]\nwait="Setup complete"\n[[step]]\nrestart=true\n', "must follow 'do = \"quit\"'"),
            ("double_restart", 'name="a"\ndescription="d"\n[[step]]\ndo="quit"\n[[step]]\nrestart=true\n[[step]]\nrestart=true\n', "must follow 'do = \"quit\"'"),
        ]
        for label, body, err_re in cases:
            with self.subTest(case=label):
                with self.assertRaisesRegex(scenario.ValidationError, err_re):
                    scenario.load_scenario(self.write_toml(f"{label}.toml", body), root=self.root)

    def test_sd_flag_event_context_match_and_capture_utc_validation(self):
        path = self.write_toml("shakedown.toml", (
            'name = "sd_cut"\ndescription = "Cut"\nsd = false\n'
            '[[step]]\nwait = "GPS stopped:.*world UTC="\nstream = "gps"\ncapture_utc = "cut"\n'
            '[[step]]\ndo = "quit"\n'
            '[[step]]\ncheck = "trips"\ncount = 1\nend_ref = "cut"\nend_max_lag_seconds = 5\nend_max_lead_seconds = 1\ntrip_index = 0\n'
            '[[step]]\ncheck = "events"\nmatch = [{ code = "E4010", transition = "notice", context = { backend = "littlefs" } }]\n'
        ))
        sc = scenario.load_scenario(path, root=self.root)
        self.assertFalse(sc.sd)
        self.assertIn("--no-sd", scenario.build_runner_command(sc, root=self.root, fresh=True))
        self.assertIn("--no-sd", scenario.build_runner_command(sc, root=self.root, fresh=False))
        self.assertEqual(sc.steps[0]["capture_utc"], "cut")
        self.assertEqual(sc.steps[3]["match"], [{"code": 4010, "transition": "notice", "context": {"backend": "littlefs"}}])

        bad_cases = [
            ("unknown_ref", 'name="a"\ndescription="d"\n[[step]]\ncheck="trips"\nend_ref="missing"\n', "not captured"),
            ("unknown_crosses_ref", 'name="a"\ndescription="d"\n[[step]]\ncheck="trips"\ncrosses_ref="missing"\n', "not captured"),
            ("lag_no_ref", 'name="a"\ndescription="d"\n[[step]]\ncheck="trips"\nend_max_lag_seconds=5\n', "require 'end_ref'"),
            ("trip_idx_only", 'name="a"\ndescription="d"\n[[step]]\ncheck="trips"\ntrip_index=1\n', "requires 'end_ref'"),
            ("bad_gap_zero", 'name="a"\ndescription="d"\n[[step]]\ncheck="trips"\nmax_point_gap_seconds=0\n', "must be > 0"),
            ("quit_capture", 'name="a"\ndescription="d"\n[[step]]\ndo="quit"\ncapture_utc="q"\n', "cannot be used"),
            ("bad_ref_name", 'name="a"\ndescription="d"\n[[step]]\nwait="x"\ncapture_utc="Bad Ref"\n', "ref name"),
            ("empty_match", 'name="a"\ndescription="d"\n[[step]]\ncheck="events"\nmatch=[]\n', "non-empty list"),
            ("match_no_crit", 'name="a"\ndescription="d"\n[[step]]\ncheck="events"\nmatch=[{code=4010}]\n', "transition.*context"),
            ("match_bad_trans", 'name="a"\ndescription="d"\n[[step]]\ncheck="events"\nmatch=[{code=4010,transition="bogus"}]\n', "must be one of"),
            ("match_bad_ctx_val", 'name="a"\ndescription="d"\n[[step]]\ncheck="events"\nmatch=[{code=4010,context={x=1.5}}]\n', "string, integer or boolean"),
        ]
        for label, body, err_re in bad_cases:
            with self.subTest(case=label):
                with self.assertRaisesRegex(scenario.ValidationError, err_re):
                    scenario.load_scenario(self.write_toml(f"{label}.toml", body), root=self.root)

    def test_events_within_validation(self):
        path = self.write_toml("poll.toml", (
            'name = "poll"\ndescription = "Poll"\n'
            '[[step]]\ncheck = "events"\nwithin = 90\ncleared = [3002]\nno_active = true\n'
            '[[step]]\ndo = "quit"\n'
            '[[step]]\ncheck = "events"\nno_active = true\n'
        ))
        sc = scenario.load_scenario(path, root=self.root)
        self.assertEqual(sc.steps[0]["within"], 90.0)
        self.assertNotIn("within", sc.steps[2])

        head = 'name="a"\ndescription="d"\n'
        bad_cases = [
            ("after_quit", head + '[[step]]\ndo="quit"\n[[step]]\ncheck="events"\nwithin=5\nno_active=true\n', 'before do = "quit"'),
            ("no_assertion", head + '[[step]]\ncheck="events"\nwithin=5\n', "at least one assertion"),
            ("zero", head + '[[step]]\ncheck="events"\nwithin=0\nno_active=true\n', "must be > 0"),
            ("not_a_number", head + '[[step]]\ncheck="events"\nwithin="soon"\nno_active=true\n', "finite number"),
            ("other_check", head + '[[step]]\ncheck="trips"\nwithin=5\ncount=1\n', "unknown key"),
            ("latest_boot_alone", head + '[[step]]\ncheck="events"\nlatest_boot=true\n', "'latest_boot' scopes"),
            ("latest_boot_state_only", head + '[[step]]\ncheck="events"\nlatest_boot=true\nactive=[3008]\nwithin=5\n',
             "'latest_boot' scopes"),
            ("latest_boot_not_bool", head + '[[step]]\ncheck="events"\nlatest_boot="yes"\nraised=[3008]\n', "boolean"),
        ]
        for label, body, err_re in bad_cases:
            with self.subTest(case=label):
                with self.assertRaisesRegex(scenario.ValidationError, err_re):
                    scenario.load_scenario(self.write_toml(f"{label}.toml", body), root=self.root)

    def test_all_and_slow_selection(self):
        fast_p = self.write_toml("a_fast.toml", 'name="fast_one"\ndescription="f"\n[[step]]\nsleep=0.1\n')
        slow_p = self.write_toml("b_slow.toml", 'name="slow_one"\ndescription="s"\nslow=true\n[[step]]\nsleep=0.1\n')
        sc_dir = self.root / "scenarios"
        self.assertEqual([s.name for s in scenario.select_scenarios([], run_all=True, include_slow=False, scenarios_dir=sc_dir, root=self.root)], ["fast_one"])
        self.assertEqual([s.name for s in scenario.select_scenarios([], run_all=True, include_slow=True, scenarios_dir=sc_dir, root=self.root)], ["fast_one", "slow_one"])
        self.assertEqual([s.name for s in scenario.select_scenarios([slow_p], run_all=False, include_slow=False, scenarios_dir=sc_dir, root=self.root)], ["slow_one"])
        with self.assertRaises(scenario.ValidationError):
            scenario.select_scenarios([fast_p], run_all=True, include_slow=False, scenarios_dir=sc_dir, root=self.root)


class CheckFixtureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "state/scn-fix"
        self.state.mkdir(parents=True)

    def test_check_events_fixtures(self):
        make_events_db(self.state, status_seq=4,
                       events=[(5003, "raise"), (5003, "clear"), (3004, "notice"), (4001, "raise"),
                               (4010, "notice", {"backend": "sd", "points": 25})],
                       conditions=[(5003, "clear"), (4001, "active")])
        scenario.check_events(self.state, {
            "snapshot_accepted": True, "raised": [5003, 3004, 4001, 4010], "cleared": [5003],
            "active": [4001], "absent": [5004, 4007],
            "match": [{"code": 4010, "transition": "notice", "context": {"backend": "sd", "points": 25}}],
        }, "ok")
        for step, msg in [
            ({"no_active": True}, "no active"),
            ({"absent": [5003]}, "E5003 absent"),
            ({"cleared": [4001]}, "E4001 cleared"),
            ({"match": [{"code": 4010, "context": {"backend": "littlefs"}}]}, "E4010 matching"),
            ({"match": [{"code": 4010, "context": {"points": True}}]}, "E4010 matching"),
        ]:
            with self.assertRaisesRegex(scenario.StepFailure, msg):
                scenario.check_events(self.state, step, "fail")

    def test_check_events_latest_boot_ignores_earlier_boots(self):
        # rtc_lost_recovery: a fresh simulated PCF8563 starts with VL set, so boot 1 already
        # raises and clears E3008 (stopped). Boot 2's own records must decide the checks.
        boot1 = [(3008, "raise", {"reason": "stopped"}, "b1"), (3008, "clear", None, "b1")]
        raised = {"raised": [3006, 3008], "active": [3006, 3008],
                  "match": [{"code": 3008, "transition": "raise", "context": {"reason": "stopped"}}]}
        cleared = {"cleared": [3006, 3008], "no_active": True}

        def state(name, events, conditions, boot="b2"):
            path = self.state.parent / f"scn-{name}"
            make_events_db(path, events=boot1 + events, conditions=conditions, snapshot_boot=boot)
            return path

        good = state("good", [(3008, "raise", {"reason": "stopped"}, "b2"), (3006, "raise", None, "b2")],
                     [(3006, "active"), (3008, "active")])
        scenario.check_events(good, {**raised, "latest_boot": True}, "good")

        wrong_reason = state("wrong-reason", [(3008, "raise", {"reason": "invalid_date"}, "b2"), (3006, "raise", None, "b2")],
                             [(3006, "active"), (3008, "active")])
        scenario.check_events(wrong_reason, raised, "pooled")  # the false pass: boot 1's record matches
        with self.assertRaisesRegex(scenario.StepFailure, r"E3008 matching .* in latest boot b2 .*invalid_date"):
            scenario.check_events(wrong_reason, {**raised, "latest_boot": True}, "scoped")

        not_raised = state("not-raised", [(3006, "raise", None, "b2")], [(3006, "active"), (3008, "active")])
        scenario.check_events(not_raised, {"raised": [3008]}, "pooled")
        with self.assertRaisesRegex(scenario.StepFailure, "E3008 raised/notice in latest boot b2"):
            scenario.check_events(not_raised, {"raised": [3008], "latest_boot": True}, "scoped")

        never_cleared = state("never-cleared", [(3008, "raise", {"reason": "stopped"}, "b2"), (3006, "raise", None, "b2"),
                                                (3006, "clear", None, "b2")], [(3006, "clear"), (3008, "clear")])
        scenario.check_events(never_cleared, cleared, "pooled")  # boot 1's clear stands in for boot 2's
        with self.assertRaisesRegex(scenario.StepFailure, "E3008 cleared in latest boot b2"):
            scenario.check_events(never_cleared, {**cleared, "latest_boot": True}, "scoped")

        recovered = state("recovered", [(3008, "raise", {"reason": "stopped"}, "b2"), (3006, "raise", None, "b2"),
                                        (3006, "clear", None, "b2"), (3008, "clear", None, "b2")],
                          [(3006, "clear"), (3008, "clear")])
        scenario.check_events(recovered, {**cleared, "latest_boot": True}, "scoped")

        # absent works both ways: boot 1's E3008 no longer counts against a quiet boot 2.
        quiet = state("quiet", [], [(3008, "clear")])
        with self.assertRaisesRegex(scenario.StepFailure, "E3008 absent"):
            scenario.check_events(quiet, {"absent": [3008]}, "pooled")
        scenario.check_events(quiet, {"absent": [3008], "latest_boot": True}, "scoped")

        # Until boot 2 has checked in, the newest check-in names boot 1.
        stale = state("stale", [(3008, "raise", {"reason": "stopped"}, "b2")], [(3008, "clear")], boot="b1")
        with self.assertRaisesRegex(scenario.StepFailure, "E3006 raised/notice in latest boot b1"):
            scenario.check_events(stale, {"raised": [3006, 3008], "latest_boot": True}, "stale")

        no_checkin = state("no-checkin", [], [], boot=None)
        with self.assertRaisesRegex(scenario.StepFailure, "accepted check-in naming the latest boot"):
            scenario.check_events(no_checkin, {"raised": [3008], "latest_boot": True}, "none")
        with self.assertRaisesRegex(scenario.StepFailure, "diagnostics database missing"):
            scenario.check_events(self.state.parent / "scn-no-db", {"absent": [3008], "latest_boot": True}, "no-db")

    def test_check_trips_duration_seconds(self):
        write_trip_pair(self.state, "2026-12", "2026-12-10T10-00-00Z", distance_miles=1.0, duration_seconds=240)
        write_trip_pair(self.state, "2026-12", "2026-12-10T11-00-00Z", distance_miles=1.0, duration_seconds=250)
        scenario.check_trips(self.state, {"duration_seconds": (230.0, 260.0)}, "all")
        with self.assertRaisesRegex(scenario.StepFailure, "2026-12-10T11-00-00Z.gpx duration_seconds 250 outside"):
            scenario.check_trips(self.state, {"duration_seconds": (230.0, 245.0)}, "all-second-fails")
        scenario.check_trips(self.state, {"trip_index": 0, "duration_seconds": (230.0, 245.0)}, "first-only")
        scenario.check_trips(self.state, {"trip_index": 1, "duration_seconds": (245.0, 255.0)}, "second-only")
        with self.assertRaisesRegex(scenario.StepFailure, "10-00-00Z.gpx duration_seconds 240 outside"):
            scenario.check_trips(self.state, {"trip_index": 0, "duration_seconds": (245.0, 255.0)}, "first-fails")
        with self.assertRaisesRegex(scenario.StepFailure, "trip_index 2 out of range \\(found 2 trip"):
            scenario.check_trips(self.state, {"trip_index": 2, "duration_seconds": (0.0, 999.0)}, "oob")
        with self.assertRaisesRegex(scenario.StepFailure, "trip_index -1 out of range"):
            scenario.check_trips(self.state, {"trip_index": -1, "duration_seconds": (0.0, 999.0)}, "negative")

        empty = self.state.parent / "scn-dur-empty"
        with self.assertRaisesRegex(scenario.StepFailure, "duration_seconds check, found none"):
            scenario.check_trips(empty, {"duration_seconds": (0.0, 999.0)}, "none")
        with self.assertRaisesRegex(scenario.StepFailure, "trip_index 0 out of range \\(found 0 trip"):
            scenario.check_trips(empty, {"trip_index": 0, "duration_seconds": (0.0, 999.0)}, "none-indexed")

        for label, value, shown in (("missing", None, "None"), ("bool", True, "True"), ("text", "240", "'240'")):
            folder = self.state.parent / f"scn-dur-{label}"
            write_trip_pair(folder, "2026-12", "2026-12-10T10-00-00Z", distance_miles=1.0, duration_seconds=value)
            with self.subTest(duration=value):
                with self.assertRaisesRegex(scenario.StepFailure, f"duration_seconds {shown} outside"):
                    scenario.check_trips(folder, {"duration_seconds": (0.0, 999.0)}, label)

    def test_check_trips_fixtures(self):
        write_trip_pair(self.state, "2026-12", "2026-12-10T10-00-00Z", distance_miles=1.25, gpx_bytes=b"x" * 500, duration_seconds=240)
        write_trip_pair(self.state, "2026-12", "2026-12-10T11-00-00Z", distance_miles=0.75, gpx_bytes=b"y" * 700, duration_seconds=250)
        scenario.check_trips(self.state, {"count": 2, "min_count": 2, "min_distance_miles": 0.5, "max_distance_miles": 2.0,
                                          "min_total_distance_miles": 1.9, "max_gpx_bytes": 1000,
                                          "month_folders": ["2026-12"], "duration_seconds": (200.0, 260.0)}, "ok")
        with self.assertRaisesRegex(scenario.StepFailure, "expected month_folders"):
            scenario.check_trips(self.state, {"month_folders": ["2026-11"]}, "bad-month")
        with self.assertRaisesRegex(scenario.StepFailure, "duration_seconds 250 outside"):
            scenario.check_trips(self.state, {"duration_seconds": (200.0, 245.0)}, "bad-dur")
        with self.assertRaisesRegex(scenario.StepFailure, "exceeds max"):
            scenario.check_trips(self.state, {"max_gpx_bytes": 600}, "big")
        with self.assertRaisesRegex(scenario.StepFailure, "expected 1"):
            scenario.check_trips(self.state, {"count": 1}, "cnt")

        gpx_cross = (b'<gpx xmlns="http://www.topografix.com/GPX/1/1"><trk><trkseg>'
                     b'<trkpt><time>2025-12-31T23:58:00Z</time></trkpt>'
                     b'<trkpt><time>2026-01-01T00:02:00Z</time></trkpt>'
                     b'</trkseg></trk></gpx>')
        ny_state = self.state.parent / "scn-ny"
        write_trip_pair(ny_state, "2026-01", "2025-12-31T23-58-00Z", distance_miles=2.0, gpx_bytes=gpx_cross)
        scenario.check_trips(ny_state, {"count": 1, "crosses_utc": "2026-01-01T00:00:00Z"}, "ok-cross")
        with self.assertRaisesRegex(scenario.StepFailure, "do not cross"):
            scenario.check_trips(ny_state, {"crosses_utc": "2026-01-01T05:00:00Z"}, "no-cross")

        cut_state = self.state.parent / "scn-cut"
        write_trip_pair(cut_state, "2026-12", "2026-12-10T10-00-00Z", distance_miles=0.3,
                        start_time="2026-12-10T10:00:00+00:00", end_time="2026-12-10T10:01:00+00:00")
        ref = {"cut": scenario._parse_iso_utc("2026-12-10T10:01:02.500+00:00")}
        scenario.check_trips(cut_state, {"count": 1, "end_ref": "cut", "end_max_lag_seconds": 5.0}, "ok-end", captured_utc=ref)
        with self.assertRaisesRegex(scenario.StepFailure, "differs from cut"):
            scenario.check_trips(cut_state, {"end_ref": "cut", "end_max_lag_seconds": 1.0}, "late-end", captured_utc=ref)
        with self.assertRaisesRegex(scenario.StepFailure, "differs from cut"):
            scenario.check_trips(cut_state, {"end_ref": "cut", "end_max_lead_seconds": 0.5}, "lead-end",
                                 captured_utc={"cut": scenario._parse_iso_utc("2026-12-10T10:00:58+00:00")})

        gap_state = self.state.parent / "scn-gap"
        gpx_big_gap = (b'<gpx xmlns="http://www.topografix.com/GPX/1/1"><trk><trkseg>'
                       b'<trkpt><time>2026-12-10T10:00:00Z</time></trkpt>'
                       b'<trkpt><time>2026-12-10T10:00:06Z</time></trkpt>'
                       b'</trkseg></trk></gpx>')
        gpx_tight = (b'<gpx xmlns="http://www.topografix.com/GPX/1/1"><trk><trkseg>'
                     b'<trkpt><time>2026-12-10T10:10:00Z</time></trkpt>'
                     b'<trkpt><time>2026-12-10T10:10:01Z</time></trkpt>'
                     b'<trkpt><time>2026-12-10T10:10:03Z</time></trkpt>'
                     b'</trkseg></trk></gpx>')
        write_trip_pair(gap_state, "2026-12", "2026-12-10T10-00-00Z", distance_miles=1.0,
                        gpx_bytes=gpx_big_gap, start_time="2026-12-10T10:00:00+00:00")
        write_trip_pair(gap_state, "2026-12", "2026-12-10T10-10-00Z", distance_miles=0.5,
                        gpx_bytes=gpx_tight, start_time="2026-12-10T10:10:00+00:00")
        mid_ref = {"up": scenario._parse_iso_utc("2026-12-10T10:10:01.500+00:00")}
        scenario.check_trips(gap_state, {"count": 2, "trip_index": 1, "max_point_gap_seconds": 2.0,
                                         "crosses_ref": "up"}, "ok-gap", captured_utc=mid_ref)
        with self.assertRaisesRegex(scenario.StepFailure, "trackpoint gap 2.00s exceeds max 1.5s"):
            scenario.check_trips(gap_state, {"trip_index": 1, "max_point_gap_seconds": 1.5}, "tight-gap")
        with self.assertRaisesRegex(scenario.StepFailure, "trackpoint gap 6.00s exceeds max 3s"):
            scenario.check_trips(gap_state, {"max_point_gap_seconds": 3.0}, "all-gap")
        with self.assertRaisesRegex(scenario.StepFailure, "trip_index 2 out of range"):
            scenario.check_trips(gap_state, {"trip_index": 2, "max_point_gap_seconds": 3.0}, "oob-gap")
        with self.assertRaisesRegex(scenario.StepFailure, "do not cross up"):
            scenario.check_trips(gap_state, {"trip_index": 0, "crosses_ref": "up"}, "wrong-trip-cross", captured_utc=mid_ref)
        one_pt_state = self.state.parent / "scn-onept"
        write_trip_pair(one_pt_state, "2026-12", "2026-12-10T10-00-00Z", distance_miles=0.0,
                        gpx_bytes=b'<gpx><trk><trkseg><trkpt><time>2026-12-10T10:00:00Z</time></trkpt></trkseg></trk></gpx>')
        with self.assertRaisesRegex(scenario.StepFailure, "fewer than 2 timed trackpoints"):
            scenario.check_trips(one_pt_state, {"max_point_gap_seconds": 5.0}, "one-pt")

    def test_point_gap_rejects_empty_malformed_and_nonincreasing_times(self):
        state = self.state.parent / "scn-gap-invalid"
        with self.assertRaisesRegex(scenario.StepFailure, "found none"):
            scenario.check_trips(state, {"max_point_gap_seconds": 3.0}, "empty")
        for stamps, expected in [
            (["2026-12-10T10:00:01Z", "2026-12-10T10:00:00Z"], "strictly increasing"),
            (["2026-12-10T10:00:00Z", "2026-12-10T10:00:00Z"], "strictly increasing"),
            (["invalid", "2026-12-10T10:00:00Z"], "cannot parse GPX times"),
        ]:
            with self.subTest(stamps=stamps):
                gpx = ("<gpx><trk><trkseg>" + "".join(
                    f"<trkpt><time>{stamp}</time></trkpt>" for stamp in stamps
                ) + "</trkseg></trk></gpx>").encode()
                write_trip_pair(state, "2026-12", "2026-12-10T10-00-00Z", distance_miles=0.1, gpx_bytes=gpx)
                with self.assertRaisesRegex(scenario.StepFailure, expected):
                    scenario.check_trips(state, {"max_point_gap_seconds": 3.0}, "invalid")

    def test_viewer_parsing_and_evaluation_fixtures(self):
        vsim = scenario.viewer_sim
        login_html = '<form><input type="hidden" name="csrf_token" value="tok-abc-123"></form>'
        self.assertEqual(vsim.extract_csrf_token(login_html), "tok-abc-123")
        with self.assertRaises(ValueError):
            vsim.extract_csrf_token("<form></form>")

        def make_csv(trip_id, share, total, total_all=None, extra_row=""):
            header = "date,trip_id,device_id,distance_miles,category,gpx_file,row_type,received_after_close,trip_distance_miles\n"
            t_all = share if total_all is None else total_all
            return (header
                    + f"2025-12-31,{trip_id},emu-01,{share},,2026-01/{trip_id}.gpx,trip,,{total}\n"
                    + extra_row
                    + f",,,{t_all},all,,total,,\n")

        review_one = '<section><h2 id="new-year-heading">Drives crossing New Year (1)</h2></section>'
        self.assertEqual(vsim.parse_year_review_splits(review_one), 1)
        self.assertEqual(vsim.parse_year_review_splits("<main><h1>2025</h1></main>"), 0)

        step = {
            "year_miles": {"2025": (0.85, 1.15), "2026": (0.85, 1.15)},
            "shared_trips": 1, "shares_match_total": True, "new_year_splits": 1,
        }
        good_report = {
            "display_tz": "UTC",
            "years": {
                "2025": {"csv": make_csv("t1", "0.994", "1.997"), "review_html": review_one},
                "2026": {"csv": make_csv("t1", "1.003", "1.997"), "review_html": review_one},
            },
        }
        vsim.evaluate_viewer_report(good_report, step)

        bad_cases = [
            ("out_of_range", make_csv("t1", "0.200", "2.000"), make_csv("t1", "1.800", "2.000"), review_one, "outside"),
            ("not_shared", make_csv("t1", "1.000", "1.000"), make_csv("t2", "1.000", "1.000"), review_one, "shared trip"),
            ("sum_mismatch", make_csv("t1", "1.000", "2.100"), make_csv("t1", "1.000", "2.100"), review_one, "sum to 2.000"),
            ("missing_total", make_csv("t1", "1.000", ""), make_csv("t1", "1.000", ""), review_one, "missing or disagreeing"),
            ("wrong_splits", make_csv("t1", "1.000", "2.000"), make_csv("t1", "1.000", "2.000"), "<main/>", "New Year split"),
            ("unreadable_row", make_csv("t1", "1.000", "2.000", extra_row=",bad,emu-01,,,2026-01/bad.gpx,unreadable,,\n"),
             make_csv("t1", "1.000", "2.000"), review_one, "unreadable"),
            ("csv_total_bad", make_csv("t1", "1.000", "2.000", total_all="1.500"),
             make_csv("t1", "1.000", "2.000"), review_one, "total\\(all\\)"),
        ]
        for label, csv_25, csv_26, rev_25, err_re in bad_cases:
            report = {"years": {"2025": {"csv": csv_25, "review_html": rev_25},
                                "2026": {"csv": csv_26, "review_html": review_one}}}
            with self.subTest(case=label):
                with self.assertRaisesRegex(ValueError, err_re):
                    vsim.evaluate_viewer_report(report, step)

        dst_csv = (
            "date,trip_id,device_id,distance_miles,duration_minutes,category,start_time,end_time,gpx_file,timing_status,row_type,received_after_close,trip_distance_miles\n"
            "2026-03-08 01:58 EST,t-dst,emu-01,2.00,4.1,,2026-03-08T01:58:00-05:00,2026-03-08T03:02:06-04:00,2026-03/t-dst.gpx,complete,trip,,\n"
            ",,,2.00,,all,,,,,total,,\n"
        )
        dst_report = {"display_tz": "America/New_York", "years": {"2026": {"csv": dst_csv, "review_html": "<main/>"}}}
        vsim.evaluate_viewer_report(dst_report, {
            "year_miles": {"2026": (1.8, 2.2)},
            "new_year_splits": 0,
            "trip_rows": [{
                "year": "2026", "start_date": "2026-03-08", "end_date": "2026-03-08",
                "start_offset": "-05:00", "end_offset": "-04:00",
                "duration_minutes": (3.5, 4.8), "timing_status": "complete", "date_contains": "EST",
            }],
        })
        for bad_rule, err_re in [
            ({"year": "2026", "start_offset": "-04:00"}, "start_time offset"),
            ({"year": "2026", "end_offset": "-05:00"}, "end_time offset"),
            ({"year": "2026", "end_date": "2026-03-09"}, "end_time date"),
            ({"year": "2026", "duration_minutes": (50.0, 70.0)}, "duration_minutes"),
            ({"year": "2026", "timing_status": "partial"}, "timing_status"),
            ({"year": "2026", "date_contains": "EDT"}, "does not contain"),
        ]:
            with self.subTest(bad_rule=bad_rule):
                with self.assertRaisesRegex(ValueError, err_re):
                    vsim.evaluate_viewer_report(dst_report, {"year_miles": {"2026": (1.8, 2.2)}, "trip_rows": [bad_rule]})

    def test_viewer_trip_rows_order_and_errors(self):
        vsim = scenario.viewer_sim
        header = ("date,trip_id,device_id,distance_miles,duration_minutes,category,start_time,end_time,"
                  "gpx_file,timing_status,row_type,received_after_close,trip_distance_miles\n")

        def report(year, rows, tz="America/New_York"):
            body = "".join(f"{date},{tid},emu-01,{miles},{dur},,{start},{end},{year}-11/{tid}.gpx,{status},trip,,\n"
                           for date, tid, miles, dur, start, end, status in rows)
            total = sum(float(r[2]) for r in rows)
            return {"display_tz": tz, "years": {year: {"csv": header + body + f",,,{total:.2f},,all,,,,,total,,\n",
                                                       "review_html": "<main/>"}}}

        def check(rep, *rules, year="2026"):
            vsim.evaluate_viewer_report(rep, {"year_miles": {year: (0.0, 10.0)}, "trip_rows": list(rules)})

        # US fall-back: 01:50 EDT (05:50Z) is earlier than 01:10 EST (06:10Z), although "01:10" sorts
        # first as text. The export lists newest first; an untimed row goes last whatever its id.
        ny = report("2026", [
            ("2026-11-01 01:10 EST", "t-a-est", "1.00", "4.0", "2026-11-01T01:10:00-05:00", "2026-11-01T01:14:00-05:00", "complete"),
            ("2026-11-01 01:50 EDT", "t-b-edt", "1.00", "4.0", "2026-11-01T01:50:00-04:00", "2026-11-01T01:54:00-04:00", "complete"),
            ("2026-11-01", "t-0-untimed", "0.50", "", "", "", "untimed"),
        ])
        check(ny, {"year": "2026", "start_offset": "-04:00", "date_contains": "EDT"},
              {"year": "2026", "index": 1, "start_offset": "-05:00", "end_offset": "-05:00", "date_contains": "EST"},
              {"year": "2026", "index": 2, "timing_status": "untimed", "date_contains": "2026-11-01"})
        with self.assertRaisesRegex(ValueError, "trip\\[0\\] start_time offset '-04:00' != '-05:00'"):
            check(ny, {"year": "2026", "index": 0, "start_offset": "-05:00"})

        # Berlin fall-back: the same 02:30 local reads +02:00 (00:30Z) then +01:00 (01:30Z).
        # As text the later "+01:00" trip would come first.
        berlin = report("2026", [
            ("2026-10-25 02:30 CET", "t-1", "1.00", "4.0", "2026-10-25T02:30:00+01:00", "2026-10-25T02:34:00+01:00", "complete"),
            ("2026-10-25 02:30 CEST", "t-2", "1.00", "4.0", "2026-10-25T02:30:00+02:00", "2026-10-25T02:34:00+02:00", "complete"),
        ], tz="Europe/Berlin")
        check(berlin, {"year": "2026", "index": 0, "start_offset": "+02:00", "date_contains": "CEST"},
              {"year": "2026", "index": 1, "end_offset": "+01:00", "date_contains": "CET"})

        # The same instant written in two offsets is one moment: trip_id breaks the tie.
        tie = report("2026", [
            ("2026-11-01", "t-z", "1.00", "4.0", "2026-11-01T01:00:00-05:00", "2026-11-01T01:04:00-05:00", "complete"),
            ("2026-11-01", "t-a", "1.00", "4.0", "2026-11-01T06:00:00Z", "2026-11-01T06:04:00Z", "complete"),
        ])
        check(tie, {"year": "2026", "index": 0, "start_offset": "+00:00"}, {"year": "2026", "index": 1, "start_offset": "-05:00"})

        for label, rule, err_re in [
            ("start_date", {"year": "2026", "index": 1, "start_date": "2026-10-31"}, "trip\\[1\\] start_time date '2026-11-01' != '2026-10-31'"),
            ("end_date", {"year": "2026", "end_date": "2026-11-02"}, "end_time date"),
            ("out_of_range", {"year": "2026", "index": 3, "timing_status": "complete"}, "index 3 out of range \\(found 3"),
            ("negative", {"year": "2026", "index": -1, "timing_status": "complete"}, "index -1 out of range"),
            ("no_duration", {"year": "2026", "index": 2, "duration_minutes": (0.0, 5.0)}, "duration_minutes None outside"),
            ("untimed_offset", {"year": "2026", "index": 2, "start_offset": "-05:00"}, "'' is not a complete timestamp"),
            ("status", {"year": "2026", "index": 1, "timing_status": "partial"}, "timing_status 'complete' != 'partial'"),
            ("year_absent", {"year": "2025", "timing_status": "complete"}, "trip_rows year 2025 not present"),
        ]:
            with self.subTest(case=label):
                with self.assertRaisesRegex(ValueError, err_re):
                    check(ny, rule)

        with self.assertRaisesRegex(ValueError, "viewer report missing year 2027"):
            check(ny, {"year": "2027", "timing_status": "complete"}, year="2027")

        # Date and offset come from the parsed timestamp, never from its prefix and suffix alone.
        for bad in ("2026-11-01Tgarbage-05:00", "2026-11-01 01:10:00-05:00", "2026-11-01T01:10:00", "2026-02-30T01:10:00-05:00",
                    "2026-11-01T01:10:00-05:00x"):
            rows = report("2026", [("2026-11-01", "t-bad", "1.00", "4.0", bad, "2026-11-01T01:14:00-05:00", "complete")])
            with self.subTest(timestamp=bad):
                with self.assertRaisesRegex(ValueError, "is not a complete timestamp with a UTC offset"):
                    check(rows, {"year": "2026", "start_date": "2026-11-01"})
                with self.assertRaisesRegex(ValueError, "is not a complete timestamp with a UTC offset"):
                    check(rows, {"year": "2026", "start_offset": "-05:00"})
                check(rows, {"year": "2026", "end_offset": "-05:00"})  # the end time is fine

        self.assertEqual(vsim.format_offset(vsim.parse_export_time("2026-11-01T01:10:00.250000+05:45")), "+05:45")
        self.assertEqual(vsim.format_offset(vsim.parse_export_time("2026-11-01T01:10:00Z")), "+00:00")
        self.assertIsNone(vsim.parse_export_time(None))

    def test_check_sd_fat32_fixture(self):
        sd_img = self.state / "sd.img"
        with patch("builtins.print"):
            mkfat32.create_fat32(str(sd_img), size_mib=36)
        write_fat32_trip(sd_img, b"T000001 GPX", b"<gpx><trkpt/></gpx>\n")
        scenario.check_sd(self.state, {"present": ["/trips/*.gpx"], "absent": ["/trips/*.bad"],
                                       "file": "/trips/t000001.gpx", "contains": "<trkpt/>", "regex": scenario.re.compile(r"<gpx>.*</gpx>")}, "ok")
        with self.assertRaisesRegex(scenario.StepFailure, "no SD file matching"):
            scenario.check_sd(self.state, {"absent": ["/trips/*.gpx"]}, "abs")
        with self.assertRaisesRegex(scenario.StepFailure, "not found"):
            scenario.check_sd(self.state, {"file": "/trips/missing.gpx", "contains": "x"}, "miss")

    def test_check_oled_fixture(self):
        scenario.check_oled(self.state, {"exists": False}, "none")
        oled = self.state / "oled.txt"
        oled.write_text(" " * 128 + "\n", encoding="utf-8")
        scenario.check_oled(self.state, {"exists": True, "blank": True}, "blank")
        oled.write_text("  ███ OK  \n", encoding="utf-8")
        scenario.check_oled(self.state, {"blank": False, "contains": "███", "not_contains": "ERR", "regex": scenario.re.compile(r"OK")}, "lit")
        with self.assertRaisesRegex(scenario.StepFailure, "blank=True"):
            scenario.check_oled(self.state, {"blank": True}, "not-blank")


class FakeRunnerEngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "routes").mkdir()
        (self.root / "routes/quick_trip.route").write_text("origin 45 -93\npark 1\n", encoding="utf-8")
        (self.root / "scenarios").mkdir()
        self.fake_runner = self.root / "fake_run.py"
        self.fake_runner.write_text(FAKE_RUNNER, encoding="utf-8")

    def write_sc(self, name: str, body: str) -> scenario.Scenario:
        path = self.root / "scenarios" / f"{name}.toml"
        path.write_text(body, encoding="utf-8")
        return scenario.load_scenario(path, root=self.root)

    def test_happy_path_commands_wait_cursor_and_clean_quit(self):
        sc = self.write_sc("happy", (
            'name="happy"\ndescription="Scripted"\ntimeout=10\n'
            '[[step]]\nwait="Setup complete"\ntimeout=5\n'
            '[[step]]\ndo="server down"\n[[step]]\nwait="HTTP -1"\ntimeout=5\n'
            '[[step]]\ndo="server up"\n[[step]]\nwait="HTTP 200"\ntimeout=5\n'
            '[[step]]\nwait=\'POST /v1/device-events.* 200\'\nstream="server"\ntimeout=5\n'
            '[[step]]\ndo="bad cmd"\nexpect="error"\nmatch="unknown command"\n'
            '[[step]]\ncheck="forbid"\npatterns=["PANIC"]\n[[step]]\ndo="quit"\n'
        ))
        res = scenario.run_scenario(sc, root=self.root, runner_script=self.fake_runner)
        self.assertEqual(res.status, "PASS", scenario.format_result(res))
        self.assertIsNotNone(res.log_path)

    def test_with_previous_accepts_two_streams_in_either_order(self):
        board, serial = ("board", '{"event":"charging","on":true}'), ("serial", "Charging resumed (die 30.0 C)")
        for events in ([board, serial], [serial, board]):
            driver = scenario.RunnerDriver([], self.root)
            driver.events = [("serial", "Charging resumed (before the command)"), *events, ("serial", "later")]
            driver.cursor = 1  # as after a command: older lines stay out of reach
            deadline = time.monotonic() + 5
            driver.wait_pattern("board", re.compile('"on":true'), 1, 1, deadline, "first")
            with self.subTest(first=events[0][0]):
                self.assertEqual(driver.wait_pattern("serial", re.compile("Charging resumed"), 1, 1, deadline, "second",
                                                     with_previous=True), [serial[1]])
                self.assertEqual(driver.cursor, 3)  # both lines are used up, whichever came last
                with self.assertRaises(scenario.StepFailure):
                    driver.wait_pattern("serial", re.compile("Charging resumed"), 1, 0.01, deadline, "third")

    def spy_on_drivers(self):
        """Replace RunnerDriver with one that counts builds and running boards."""
        lock, seen = threading.Lock(), {"building": 0, "running": 0, "most_building": 0, "most_running": 0, "drivers": []}

        def count(key, step):
            with lock:
                seen[key] += step
                seen["most_" + key] = max(seen["most_" + key], seen[key])

        class SpyDriver(scenario.RunnerDriver):
            up = False

            def start(self):
                count("building", 1)
                seen["drivers"].append(self)
                super().start()

            def wait_ready(self, *args, **kwargs):
                try:
                    super().wait_ready(*args, **kwargs)
                    time.sleep(0.1)
                finally:
                    count("building", -1)
                self.up = True
                count("running", 1)

            def stop(self):
                if self.up:
                    self.up = False
                    count("running", -1)
                super().stop()

        patcher = patch.object(scenario, "RunnerDriver", SpyDriver)
        patcher.start()
        self.addCleanup(patcher.stop)
        return seen

    def test_jobs_run_together_but_wait_for_a_build_slot(self):
        for cpus, slots in ((None, 1), (4, 1), (24, 3)):
            with patch.object(scenario.os, "cpu_count", return_value=cpus):
                self.assertEqual(scenario.build_slots(), slots)
        seen = self.spy_on_drivers()
        steps = {"a": '[[step]]\nsleep=3\n', "b": '[[step]]\ndo="quit"\n[[step]]\nrestart=true\n[[step]]\nsleep=1\n',
                 "c": '[[step]]\nwait="NEVER"\ntimeout=0.2\n'}
        paths = [str(self.write_sc(n, f'name="{n}"\ndescription="d"\ntimeout=30\n{body}').path) for n, body in steps.items()]
        buf = io.StringIO()
        with patch.object(scenario, "ROOT", self.root), patch.object(scenario, "install_signal_handlers"), \
                patch.object(scenario, "build_slots", return_value=1), patch("sys.stdout", buf):
            self.assertEqual(scenario.main([*paths, "--jobs", "3", "--runner", str(self.fake_runner)]), 1)
        self.assertEqual((seen["most_building"], len(seen["drivers"])), (1, 4))
        self.assertGreaterEqual(seen["most_running"], 2)
        lines = [line for line in buf.getvalue().splitlines() if not line.startswith("    ")]
        self.assertEqual([line.split()[:2] for line in lines if line.startswith(("PASS", "FAIL"))],
                         [["PASS", "a"], ["PASS", "b"], ["FAIL", "c"]])
        self.assertEqual(lines[-2:], ["Summary: 3 run, 2 PASS, 1 FAIL, 0 KNOWN-FAIL", "  FAIL c"])

    def test_interrupt_stops_running_scenarios_and_skips_queued_ones(self):
        seen = self.spy_on_drivers()
        body = 'name="{}"\ndescription="d"\ntimeout=60\n[[step]]\nsleep={}\n'
        selected = [self.write_sc(n, body.format(n, s)) for n, s in (("a", 0.5), ("b", 50), ("c", 50), ("d", 50))]
        started = time.monotonic()
        with patch.object(scenario, "format_result", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            scenario.run_selected(selected, 2, root=self.root, runner_script=self.fake_runner)
        self.assertLess(time.monotonic() - started, 30)
        self.assertLess(len(seen["drivers"]), 4)
        self.assertEqual([d.proc.returncode for d in seen["drivers"][:2]], [0, 0], "ready runners must quit cleanly")
        self.assertTrue(all(d.proc.returncode is not None for d in seen["drivers"]))

    def test_a_failed_start_is_stopped_before_its_build_slot_is_free(self):
        order = []

        class Driver(scenario.RunnerDriver):
            def start(self): order.append("start")
            def wait_ready(self, *_args): raise scenario.StepFailure("startup", "ready")
            def stop(self): order.append("stopped")

        @contextmanager
        def slot():
            time.sleep(0.5)  # another build
            try:
                yield
            finally:
                order.append("slot free")

        sc = self.write_sc("late", 'name="late"\ndescription="d"\n[[step]]\nsleep=1\n')
        result = scenario.run_scenario(sc, root=self.root, driver_factory=Driver, slot=slot)
        self.assertEqual(order[:3], ["start", "stopped", "slot free"])
        self.assertLess(result.elapsed, 0.4)  # the wait for the slot isn't part of this scenario's time

    def test_waits_for_a_build_slot_are_left_out_of_the_elapsed_time(self):
        class Driver(scenario.RunnerDriver):
            def start(self): pass
            def wait_ready(self, *_args): pass
            def send_command(self, *_args, **_kwargs): return "ok"
            def sleep(self, *_args): pass
            def stop(self): pass

        @contextmanager
        def slot():
            time.sleep(0.5)  # another build
            yield

        sc = self.write_sc("again", 'name="again"\ndescription="d"\n[[step]]\ndo="quit"\n[[step]]\nrestart=true\n[[step]]\nsleep=1\n')
        result = scenario.run_scenario(sc, root=self.root, driver_factory=Driver, slot=slot)
        self.assertEqual(result.status, "PASS")
        self.assertLess(result.elapsed, 0.4)

    def test_no_build_starts_after_an_interrupt(self):
        slots, interrupted = threading.Semaphore(1), threading.Event()
        interrupted.set()
        with self.assertRaises(scenario.StepFailure), scenario.build_slot(slots, interrupted):
            self.fail("got a slot after the interrupt")
        self.assertTrue(slots.acquire(blocking=False), "the slot must be free again")

    def test_jobs_validation(self):
        path = str(self.write_sc("one", 'name="one"\ndescription="d"\n[[step]]\nsleep=1\n').path)
        for argv, message in (([path, "--jobs", "0"], "1 or more"), ([path, path, "--jobs", "2"], "share a board")):
            err = io.StringIO()
            with self.subTest(argv=argv), patch.object(scenario, "ROOT", self.root), patch("sys.stderr", err):
                self.assertEqual(scenario.main(argv), 2)
                self.assertIn(message, err.getvalue())

    def test_wait_timeout_and_known_failure_cli_exit_zero(self):
        sc = self.write_sc("timeout_case", (
            'name="timeout_case"\ndescription="Timeout"\ntimeout=5\nknown_failure="simulated firmware bug"\n'
            '[[step]]\nwait="Setup complete"\ntimeout=3\n[[step]]\nwait="NEVER_APPEARS"\ntimeout=0.3\n'
        ))
        res = scenario.run_scenario(sc, root=self.root, runner_script=self.fake_runner)
        self.assertEqual(res.status, "KNOWN-FAIL")
        text = scenario.format_result(res)
        for needle in ("KNOWN-FAIL timeout_case", "simulated firmware bug", "NEVER_APPEARS", "run log:"):
            self.assertIn(needle, text)
        buf = io.StringIO()
        with patch.object(scenario, "ROOT", self.root), patch("sys.stdout", buf):
            self.assertEqual(scenario.main([str(sc.path), "--runner", str(self.fake_runner)]), 0)

    def test_forbid_serial_fails_and_early_crash_reports_exit_code(self):
        sc = self.write_sc("forbid_case", 'name="forbid_case"\ndescription="f"\nforbid_serial=["unexpected boom"]\ntimeout=5\n[[step]]\nwait="Setup complete"\ntimeout=3\n[[step]]\ndo="quit"\n')
        with patch.dict("os.environ", {"FAKE_MODE": "forbidden"}):
            res = scenario.run_scenario(sc, root=self.root, runner_script=self.fake_runner)
        self.assertEqual(res.status, "FAIL")
        self.assertIn("unexpected boom", scenario.format_result(res))

        sc2 = self.write_sc("crash_case", 'name="crash_case"\ndescription="c"\ntimeout=5\n[[step]]\nwait="Trip started"\ntimeout=5\n')
        with patch.dict("os.environ", {"FAKE_MODE": "crash"}):
            res2 = scenario.run_scenario(sc2, root=self.root, runner_script=self.fake_runner)
        self.assertEqual(res2.status, "FAIL")
        self.assertIn("runner exited 2", res2.failure.expected)

    def test_failed_build_reports_first_error_and_compile_log(self):
        sc = self.write_sc("build_case", 'name="build_case"\ndescription="b"\ntimeout=5\n[[step]]\nwait="Setup complete"\ntimeout=3\n')
        with patch.dict("os.environ", {"FAKE_MODE": "build_fail"}):
            res = scenario.run_scenario(sc, root=self.root, runner_script=self.fake_runner)
        self.assertEqual(res.status, "FAIL")
        self.assertEqual(res.failure.step_label, "startup")
        text = scenario.format_result(res)
        self.assertIn("  build error:  sketch.ino:42:5: error: 'gpsFix' was not declared in this scope", text)
        self.assertIn("  build log:    build/scn-build_case/compile.log", text)

    @unittest.skipIf(os.name == "nt", "POSIX signals")
    def test_a_stop_interrupted_part_way_still_ends_a_hung_runner(self):
        hung = ("import signal, time\n"
                "for number in (signal.SIGINT, signal.SIGTERM): signal.signal(number, signal.SIG_IGN)\n"
                "print('Commands: ', flush=True)\ntime.sleep(5)")
        driver = scenario.RunnerDriver([sys.executable, "-u", "-c", hung], self.root,
                                       quit_timeout=0.2, sigint_timeout=0.2, sigterm_timeout=0.2)
        driver.start()
        driver.wait_ready(10)
        wait, calls = driver._wait_proc, []

        def interrupted_once(timeout):
            calls.append(timeout)
            if len(calls) == 1:
                raise KeyboardInterrupt
            wait(timeout)
        with patch.object(driver, "_wait_proc", interrupted_once), self.assertRaises(KeyboardInterrupt):
            driver.stop()
        self.assertEqual(driver.proc.returncode, -9)  # killed, not left to end by itself

    def test_command_timeout_and_signal_fallback_stop(self):
        sc = self.write_sc("hang_quit", 'name="hang_quit"\ndescription="h"\ntimeout=5\n[[step]]\nwait="Setup complete"\ntimeout=3\n[[step]]\ndo="slow cmd"\ntimeout=0.2\n')
        fast_driver = lambda cmd, cwd: scenario.RunnerDriver(cmd, cwd, quit_timeout=0.2, sigint_timeout=1.0, sigterm_timeout=1.0)  # noqa: E731
        with patch.dict("os.environ", {"FAKE_MODE": "ignore_quit"}):
            res = scenario.run_scenario(sc, root=self.root, runner_script=self.fake_runner, driver_factory=fast_driver)
        self.assertEqual(res.status, "FAIL")
        self.assertIn("control reply", res.failure.expected)

    def test_restart_command_lines_and_normal_rebuild_without_fresh(self):
        sc = self.write_sc("bench_restart", (
            'name="bench_restart"\ndescription="Bench then normal"\n'
            'board_sim=true\nfast=true\ndefines=["WATCHDOG_BENCH_STARTUP_HANG", "EXTRA=1"]\ntimeout=10\n'
            '[[step]]\nwait="Setup complete"\ntimeout=5\n'
            '[[step]]\ndo="quit"\n'
            '[[step]]\nrestart=true\n'
            '[[step]]\nwait="Setup complete"\ntimeout=5\n'
            '[[step]]\ndo="server up"\n'
            '[[step]]\nwait=\'POST /v1/device-events.* 200\'\nstream="server"\ntimeout=5\n'
            '[[step]]\ndo="quit"\n'
        ))
        seen_cmds: list[list[str]] = []

        def spy_driver(cmd, cwd):
            seen_cmds.append(list(cmd))
            return scenario.RunnerDriver(cmd, cwd)

        res = scenario.run_scenario(sc, root=self.root, runner_script=self.fake_runner, driver_factory=spy_driver)
        self.assertEqual(res.status, "PASS", scenario.format_result(res))
        self.assertEqual(len(seen_cmds), 2)
        first, second = seen_cmds
        for flag in ("--board", "scn-bench_restart", "--fresh", "--yes", "--board-sim", "--fast",
                     "--define", "WATCHDOG_BENCH_STARTUP_HANG", "EXTRA=1"):
            self.assertIn(flag, first)
        self.assertEqual([first[i + 1] for i, a in enumerate(first) if a == "--define"],
                         ["WATCHDOG_BENCH_STARTUP_HANG", "EXTRA=1"])
        for flag in ("--board", "scn-bench_restart", "--board-sim", "--fast"):
            self.assertIn(flag, second)
        for absent in ("--fresh", "--yes", "--define", "WATCHDOG_BENCH_STARTUP_HANG", "EXTRA=1"):
            self.assertNotIn(absent, second)

    def test_restart_with_explicit_defines_and_default_stop(self):
        sc = self.write_sc("bench_two", (
            'name="bench_two"\ndescription="Restart with custom defines"\n'
            'board_sim=false\nfast=false\ndefines=["FIRST_FLAG"]\ntimeout=10\n'
            '[[step]]\nwait="Setup complete"\ntimeout=5\n'
            '[[step]]\ndo="quit"\n'
            '[[step]]\nrestart=true\ndefines=["SECOND_FLAG=2"]\n'
            '[[step]]\nwait="Setup complete"\ntimeout=5\n'
        ))
        seen_cmds: list[list[str]] = []

        def spy_driver(cmd, cwd):
            seen_cmds.append(list(cmd))
            return scenario.RunnerDriver(cmd, cwd)

        res = scenario.run_scenario(sc, root=self.root, runner_script=self.fake_runner, driver_factory=spy_driver)
        self.assertEqual(res.status, "PASS", scenario.format_result(res))
        self.assertEqual(len(seen_cmds), 2)
        first, second = seen_cmds
        self.assertIn("--fresh", first)
        self.assertEqual([first[i + 1] for i, a in enumerate(first) if a == "--define"], ["FIRST_FLAG"])
        self.assertNotIn("--fresh", second)
        self.assertNotIn("--yes", second)
        self.assertNotIn("--board-sim", second)
        self.assertNotIn("--fast", second)
        self.assertEqual([second[i + 1] for i, a in enumerate(second) if a == "--define"], ["SECOND_FLAG=2"])

    def test_capture_utc_flows_from_wait_to_trips_check(self):
        sc = self.write_sc("capture_case", (
            'name="capture_case"\ndescription="Capture UTC"\ntimeout=10\n'
            '[[step]]\nwait="Setup complete"\ntimeout=5\n'
            '[[step]]\ndo="power cut"\n'
            '[[step]]\nwait="GPS stopped:.*world UTC="\nstream="gps"\ncapture_utc="cut"\ntimeout=5\n'
            '[[step]]\ndo="quit"\n'
            '[[step]]\ncheck="trips"\ncount=1\nend_ref="cut"\nend_max_lag_seconds=5\n'
        ))
        write_trip_pair(self.root / "state/scn-capture_case", "2026-12", "2026-12-10T10-00-00Z",
                        distance_miles=0.2, start_time="2026-12-10T10:00:00+00:00",
                        end_time="2026-12-10T10:01:00+00:00")
        res = scenario.run_scenario(sc, root=self.root, runner_script=self.fake_runner)
        self.assertEqual(res.status, "PASS", scenario.format_result(res))

    def test_do_capture_utc_flows_to_crosses_ref_and_gap_check(self):
        sc = self.write_sc("do_capture_case", (
            'name="do_capture_case"\ndescription="Capture UTC from do"\ntimeout=10\n'
            '[[step]]\nwait="Setup complete"\ntimeout=5\n'
            '[[step]]\ndo="gps status"\ncapture_utc="up"\n'
            '[[step]]\ndo="quit"\n'
            '[[step]]\ncheck="trips"\ncount=1\ntrip_index=0\ncrosses_ref="up"\nmax_point_gap_seconds=2.0\n'
        ))
        gpx = (b'<gpx xmlns="http://www.topografix.com/GPX/1/1"><trk><trkseg>'
               b'<trkpt><time>2026-12-10T10:00:00Z</time></trkpt>'
               b'<trkpt><time>2026-12-10T10:00:02Z</time></trkpt>'
               b'<trkpt><time>2026-12-10T10:00:31Z</time></trkpt>'
               b'</trkseg></trk></gpx>')
        write_trip_pair(self.root / "state/scn-do_capture_case", "2026-12", "2026-12-10T10-00-00Z",
                        distance_miles=0.2, gpx_bytes=gpx, start_time="2026-12-10T10:00:00+00:00")
        res = scenario.run_scenario(sc, root=self.root, runner_script=self.fake_runner)
        self.assertEqual(res.status, "FAIL")
        self.assertIn("trackpoint gap 29.00s exceeds max 2s", res.failure.expected)

        gpx_ok = (b'<gpx xmlns="http://www.topografix.com/GPX/1/1"><trk><trkseg>'
                  + b''.join(f'<trkpt><time>2026-12-10T10:00:{s:02d}Z</time></trkpt>'.encode() for s in range(0, 45))
                  + b'</trkseg></trk></gpx>')
        write_trip_pair(self.root / "state/scn-do_capture_case", "2026-12", "2026-12-10T10-00-00Z",
                        distance_miles=0.2, gpx_bytes=gpx_ok, start_time="2026-12-10T10:00:00+00:00")
        res2 = scenario.run_scenario(sc, root=self.root, runner_script=self.fake_runner)
        self.assertEqual(res2.status, "PASS", scenario.format_result(res2))

    def test_do_capture_utc_requires_timestamp_in_reply(self):
        sc = self.write_sc("missing_do_utc", (
            'name="missing_do_utc"\ndescription="Missing control UTC"\ntimeout=10\n'
            '[[step]]\nwait="Setup complete"\ntimeout=5\n'
            '[[step]]\ndo="sd out"\ncapture_utc="cut"\n'
        ))
        res = scenario.run_scenario(sc, root=self.root, runner_script=self.fake_runner)
        self.assertEqual(res.status, "FAIL")
        self.assertIn("no ISO-8601 UTC timestamp in control reply", res.failure.expected)

    def test_events_within_polls_until_the_clear_is_uploaded(self):
        sc = self.write_sc("poll_case", (
            'name="poll_case"\ndescription="Poll events"\ntimeout=10\n'
            '[[step]]\nwait="Setup complete"\ntimeout=5\n'
            '[[step]]\ncheck="events"\nwithin=5\nsnapshot_accepted=true\nraised=[3002]\ncleared=[3002]\nno_active=true\n'
            '[[step]]\ndo="quit"\n'
        ))
        state = self.root / "state/scn-poll_case"
        make_events_db(state, events=[(3002, "raise")], conditions=[(3002, "active")])

        def upload_clear():
            with closing(sqlite3.connect(state / "data/diagnostics/events.db")) as db, db:
                db.execute("INSERT INTO events VALUES ('emu-01', 'b1', 2, 3002, ?)",
                           (json.dumps({"code": 3002, "transition": "clear"}),))
                db.execute("UPDATE device_conditions SET state='clear' WHERE code=3002")

        timer = threading.Timer(1.2, upload_clear)
        timer.start()
        self.addCleanup(timer.cancel)
        res = scenario.run_scenario(sc, root=self.root, runner_script=self.fake_runner)
        self.assertEqual(res.status, "PASS", scenario.format_result(res))
        self.assertFalse(timer.is_alive())

    def test_events_within_reports_the_last_failure_when_time_runs_out(self):
        sc = self.write_sc("poll_timeout", (
            'name="poll_timeout"\ndescription="Poll events"\ntimeout=10\n'
            '[[step]]\nwait="Setup complete"\ntimeout=5\n'
            '[[step]]\ncheck="events"\nwithin=0.5\nno_active=true\n'
            '[[step]]\ndo="quit"\n'
        ))
        make_events_db(self.root / "state/scn-poll_timeout", events=[(3002, "raise")], conditions=[(3002, "active")])
        res = scenario.run_scenario(sc, root=self.root, runner_script=self.fake_runner)
        self.assertEqual(res.status, "FAIL")
        self.assertEqual(res.failure.step_label, "step 2: check events")
        self.assertIn("found active: [3002]", res.failure.expected)
        self.assertIn("still failing after 0.5 s", res.failure.expected)

    def test_forbid_serial_checked_before_restart(self):
        sc = self.write_sc("forbid_before_restart", (
            'name="forbid_before_restart"\ndescription="Forbid checked on first run"\n'
            'forbid_serial=["unexpected boom"]\ntimeout=10\n'
            '[[step]]\nwait="Setup complete"\ntimeout=5\n'
            '[[step]]\ndo="quit"\n'
            '[[step]]\nrestart=true\n'
            '[[step]]\nwait="Setup complete"\ntimeout=5\n'
            '[[step]]\ndo="quit"\n'
        ))
        seen_cmds: list[list[str]] = []

        def spy_driver(cmd, cwd):
            seen_cmds.append(list(cmd))
            return scenario.RunnerDriver(cmd, cwd)

        with patch.dict("os.environ", {"FAKE_MODE": "forbidden"}):
            res = scenario.run_scenario(sc, root=self.root, runner_script=self.fake_runner, driver_factory=spy_driver)
        self.assertEqual(res.status, "FAIL")
        self.assertIn("unexpected boom", scenario.format_result(res))
        self.assertEqual(len(seen_cmds), 1)


if __name__ == "__main__":
    unittest.main()
