"""Unit tests for esp-emu/scenario.py (no ESP-EMU, compiler or network required)."""

from contextlib import closing
import importlib.util
import io
import json
from pathlib import Path
import sqlite3
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch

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
                   events: list[tuple[int, str]] = (), conditions: list[tuple[int, str]] = ()) -> None:
    db_path = state_dir / "data/diagnostics/events.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute("CREATE TABLE devices (device_id TEXT PRIMARY KEY, status_sequence INTEGER)")
        db.execute("CREATE TABLE events (device_id TEXT, boot_id TEXT, sequence INTEGER, code INTEGER, canonical_json TEXT)")
        db.execute("CREATE TABLE device_conditions (device_id TEXT, code INTEGER, state TEXT)")
        db.execute("INSERT INTO devices VALUES ('emu-01', ?)", (status_seq,))
        for seq, (code, trans) in enumerate(events, 1):
            db.execute("INSERT INTO events VALUES ('emu-01', 'b1', ?, ?, ?)", (seq, code, json.dumps({"code": code, "transition": trans})))
        for code, state in conditions:
            db.execute("INSERT INTO device_conditions VALUES ('emu-01', ?, ?)", (code, state))


def write_trip_pair(state_dir: Path, month: str, name: str, *, distance_miles: float, gpx_bytes: bytes = b"<gpx/>") -> None:
    folder = state_dir / "data" / month
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{name}.gpx").write_bytes(gpx_bytes)
    (folder / f"{name}.json").write_text(json.dumps({"trip_id": name, "distance_miles": distance_miles}), encoding="utf-8")


FAKE_RUNNER = """
import os, signal, sys, time
from pathlib import Path
mode = os.environ.get("FAKE_MODE", "normal")
board = sys.argv[sys.argv.index("--board") + 1]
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

    def test_validation_rejects_bad_keys_regex_missing_fields_and_post_quit(self):
        cases = [
            ("unknown_top", 'name="a"\ndescription="d"\nbogus=1\n[[step]]\nsleep=1\n', "unknown key"),
            ("missing_desc", 'name="a"\n[[step]]\nsleep=1\n', "missing required key 'description'"),
            ("bad_name", 'name="Bad Name"\ndescription="d"\n[[step]]\nsleep=1\n', "must match"),
            ("missing_route", 'name="a"\ndescription="d"\nroute="routes/none.route"\n[[step]]\nsleep=1\n', "route file not found"),
            ("bad_regex", 'name="a"\ndescription="d"\n[[step]]\nwait="[unclosed"\n', "invalid regex"),
            ("bad_stream", 'name="a"\ndescription="d"\n[[step]]\nwait="hi"\nstream="bogus"\n', "must be one of"),
            ("two_actions", 'name="a"\ndescription="d"\n[[step]]\ndo="quit"\nsleep=1\n', "exactly one"),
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
        make_events_db(self.state, status_seq=4, events=[(5003, "raise"), (5003, "clear"), (3004, "notice"), (4001, "raise")],
                       conditions=[(5003, "clear"), (4001, "active")])
        scenario.check_events(self.state, {"snapshot_accepted": True, "raised": [5003, 3004, 4001], "cleared": [5003], "active": [4001], "absent": [5004]}, "ok")
        for step, msg in [({"no_active": True}, "no active"), ({"absent": [5003]}, "E5003 absent"), ({"cleared": [4001]}, "E4001 cleared")]:
            with self.assertRaisesRegex(scenario.StepFailure, msg):
                scenario.check_events(self.state, step, "fail")

    def test_check_trips_fixtures(self):
        write_trip_pair(self.state, "2026-12", "2026-12-10T10-00-00Z", distance_miles=1.25, gpx_bytes=b"x" * 500)
        write_trip_pair(self.state, "2026-12", "2026-12-10T11-00-00Z", distance_miles=0.75, gpx_bytes=b"y" * 700)
        scenario.check_trips(self.state, {"count": 2, "min_count": 2, "min_distance_miles": 0.5, "max_distance_miles": 2.0,
                                          "min_total_distance_miles": 1.9, "max_gpx_bytes": 1000}, "ok")
        with self.assertRaisesRegex(scenario.StepFailure, "exceeds max"):
            scenario.check_trips(self.state, {"max_gpx_bytes": 600}, "big")
        with self.assertRaisesRegex(scenario.StepFailure, "expected 1"):
            scenario.check_trips(self.state, {"count": 1}, "cnt")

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
