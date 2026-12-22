"""Local safety/persistence checks; no compiler, firmware or network required."""

import importlib.util
import argparse
from contextlib import closing
import json
from io import StringIO
import os
from pathlib import Path
import signal
import sqlite3
import struct
import subprocess
import sys
from types import SimpleNamespace
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

SPEC = importlib.util.spec_from_file_location("emu_runner", Path(__file__).resolve().parents[1] / "esp-emu/run.py")
runner = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(runner)


# The close of an Arduino CLI compile that failed: the real error sits above the tables.
COMPILE_FAILURE = """\
/build/scn-unit/04_trip_logger/04_trip_logger.ino: In function 'void loop()':
/build/scn-unit/04_trip_logger/04_trip_logger.ino:42:5: error: 'gpsFix' was not declared in this scope
   42 |     gpsFix();
      |     ^~~~~~
exit status 1

Used library Version Path
Wire         3.0.7   ~/esp32/libraries/Wire

Used platform Version Path
esp32:esp32   3.0.7   ~/esp32

Error during build: exit status 1
"""


class RunnerTests(unittest.TestCase):
    def test_build_root_override_keeps_default_and_expands_home(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(runner.build_root(), runner.ROOT / "build")
        with patch.dict(os.environ, EMU_BUILD_ROOT="~/emu-build/unit"):
            self.assertEqual(runner.build_root(), Path.home() / "emu-build/unit")

    def test_secret_is_excluded_before_open_and_build_folder_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "secrets.h").write_text("private fixture")
            (root / "SECRETS.H").write_text("private fixture")
            (root / "part.h").write_text("public fixture")
            (root / "build").mkdir()
            (root / "build/old.bin").write_bytes(b"old")
            original = Path.read_bytes

            def guarded(path):
                self.assertNotEqual(path.name.lower(), "secrets.h")
                return original(path)

            with patch.object(Path, "read_bytes", guarded):
                self.assertEqual(dict(runner.firmware_sources(root)), {Path("part.h"): b"public fixture"})

    def test_enrollment_only_in_first_build_and_only_local_server(self):
        config = dict(port=12345, token="synthetic-token")
        first = runner.settings(config, True)
        normal = runner.settings(config, False)
        self.assertIn("DIAGNOSTICS_ENROLLMENT_ID 1ULL", first)
        self.assertIn("DIAGNOSTICS_STATUS_HIGH_WATER 0ULL", first)
        self.assertNotIn("DIAGNOSTICS_ENROLLMENT", normal)
        self.assertIn('SERVER_HOST "10.0.2.1"', normal)
        self.assertIn('DEVICE_ID "emu-01"', normal)

    def test_toolchain_reports_ignore_arbitrary_array_order(self):
        first = {"platforms": [{"boards": ["b", "a"], "version": "1"}, {"version": "2"}]}
        second = {"platforms": [{"version": "2"}, {"version": "1", "boards": ["a", "b"]}]}
        self.assertEqual(runner.stable_report(first), runner.stable_report(second))
        second["platforms"][0]["version"] = "3"
        self.assertNotEqual(runner.stable_report(first), runner.stable_report(second))

    @staticmethod
    def image():
        data = bytearray(b"\xff" * 0x40000)
        struct.pack_into("<HBBII", data, 0x8000, 0x50AA, 0, 0, 0x10000, 0x18000)
        return data

    def test_application_update_preserves_nvs_and_filesystem(self):
        with tempfile.TemporaryDirectory() as tmp:
            merged, flash = Path(tmp) / "merged.bin", Path(tmp) / "flash.bin"
            fresh, saved = self.image(), self.image()
            fresh[0x10000:0x10004] = b"APP2"
            saved[0x9000:0x9004] = b"NVS1"
            saved[0x30000:0x30004] = b"FS01"
            merged.write_bytes(fresh)
            flash.write_bytes(saved)
            runner.install_firmware(merged, flash)
            result = flash.read_bytes()
            self.assertEqual(result[0x10000:0x10004], b"APP2")
            self.assertEqual(result[0x9000:0x9004], b"NVS1")
            self.assertEqual(result[0x30000:0x30004], b"FS01")

    def test_incompatible_flash_is_refused_without_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            merged, flash = Path(tmp) / "merged.bin", Path(tmp) / "flash.bin"
            fresh, saved = self.image(), self.image()
            saved[0] = 0
            merged.write_bytes(fresh)
            flash.write_bytes(saved)
            with self.assertRaisesRegex(RuntimeError, "different bootloader/layout"):
                runner.install_firmware(merged, flash)
            self.assertEqual(flash.read_bytes(), saved)

    @unittest.skipIf(os.name == "nt", "run.py runs in WSL or Linux; its board lock uses fcntl")
    def test_fresh_requires_confirmation_before_deletion(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "state/emu-01"
            state.mkdir(parents=True)
            marker = state / "keep.txt"
            marker.write_text("retained")
            argv = ["run.py", "--fresh"]
            with patch.object(runner, "ROOT", root), patch("sys.argv", argv), \
                    patch("builtins.input", return_value="n"), patch.object(runner.shutil, "which", return_value="compiler"):
                self.assertEqual(runner.main(), 0)
            self.assertEqual(marker.read_text(), "retained")

    def test_cache_skips_compile_but_source_and_enrollment_changes_rebuild(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tracker = root / "tracker"
            source = tracker / "firmware/04_trip_logger"
            source.mkdir(parents=True)
            (source / "04_trip_logger.ino").write_text("// fixture")
            (tracker / "tools").mkdir()
            (tracker / "tools/stamp_firmware_version.py").write_text("def git_version(root): return 'v1.00'\n")
            args = argparse.Namespace(tracker_dir=tracker, arduino_cli="compiler", board="emu-01")
            config = dict(port=12345, token="fixture-token", enrolled=False)

            def compile_fixture(*args, **kwargs):
                output = root / "alternate-build/emu-01/binaries"
                output.mkdir(parents=True, exist_ok=True)
                for suffix in ("merged.bin", "elf"):
                    (output / f"04_trip_logger.ino.{suffix}").write_bytes(b"fixture")
                return 0

            with patch.object(runner, "ROOT", root), patch.object(runner, "build_root", return_value=root / "alternate-build"), \
                    patch.object(runner.subprocess, "check_output", return_value=b"{}"), \
                    patch.object(runner, "run_logged", side_effect=compile_fixture) as compile_call:
                runner.build(args, config)
                runner.build(args, config)
                self.assertEqual(compile_call.call_count, 1)
                (source / "04_trip_logger.ino").write_text("// changed fixture")
                runner.build(args, config)
                config["enrolled"] = True
                runner.build(args, config)
                self.assertEqual(compile_call.call_count, 3)
                self.assertNotIn("--build-property", compile_call.call_args.args[0])

                # A bench define rebuilds with the tracker's documented switch,
                # is cached like any other input, and dropping it rebuilds.
                args.define = ["WATCHDOG_BENCH_STARTUP_HANG"]
                runner.build(args, config)
                self.assertEqual(compile_call.call_count, 4)
                command = compile_call.call_args.args[0]
                index = command.index("--build-property")
                self.assertEqual(command[index + 1], "compiler.cpp.extra_flags=-DWATCHDOG_BENCH_STARTUP_HANG")
                runner.build(args, config)
                self.assertEqual(compile_call.call_count, 4)
                args.define = []
                runner.build(args, config)
                self.assertEqual(compile_call.call_count, 5)

    def test_failed_build_saves_output_and_names_first_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tracker = root / "tracker"
            source = tracker / "firmware/04_trip_logger"
            source.mkdir(parents=True)
            (source / "04_trip_logger.ino").write_text("// fixture")
            (tracker / "tools").mkdir()
            (tracker / "tools/stamp_firmware_version.py").write_text("def git_version(root): return 'v1.00'\n")
            args = argparse.Namespace(tracker_dir=tracker, arduino_cli="compiler", board="scn-unit")
            config = dict(port=12345, token="fixture-token", enrolled=False)

            def failing_compile(command, log):
                log.write_text(COMPILE_FAILURE, encoding="utf-8")
                return 1

            with patch.object(runner, "build_root", return_value=root / "build"), \
                    patch.object(runner.subprocess, "check_output", return_value=b"{}"), \
                    patch.object(runner, "run_logged", side_effect=failing_compile):
                with self.assertRaises(runner.BuildError) as caught:
                    runner.build(args, config)
            log = root / "build/scn-unit/compile.log"
            self.assertEqual(caught.exception.log, log)
            self.assertEqual(caught.exception.code, 1)
            self.assertIn("error: 'gpsFix' was not declared in this scope", caught.exception.first_error)
            message = str(caught.exception).splitlines()
            self.assertEqual(message[0], "Firmware build failed (compiler exit 1)")
            self.assertTrue(message[1].startswith("Build error: ") and "gpsFix" in message[1])
            self.assertEqual(message[2], f"Build log: {log}")
            self.assertFalse((root / "build/scn-unit/inputs.sha256").exists())

    def test_first_build_error_prefers_compiler_diagnostics(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "compile.log"
            log.write_text(COMPILE_FAILURE, encoding="utf-8")
            self.assertTrue(runner.first_build_error(log).endswith(":42:5: error: 'gpsFix' was not declared in this scope"))
            log.write_text("Used platform Version\nesp32 3.0.7\n\nError during build: exit status 1\n", encoding="utf-8")
            self.assertEqual(runner.first_build_error(log), "Error during build: exit status 1")
            log.write_text("Platform esp32:esp32 is not installed\nError during build: exit status 1\n"
                           "Error: could not lock cache directory\n", encoding="utf-8")
            self.assertEqual(runner.first_build_error(log), "Error: could not lock cache directory")
            log.write_text("", encoding="utf-8")
            self.assertEqual(runner.first_build_error(log), "the compiler printed nothing")
            self.assertEqual(runner.first_build_error(Path(tmp) / "missing.log"), "compiler output could not be read")

    def test_run_logged_echoes_and_saves_combined_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "sub/compile.log"
            script = "import sys; print('to stdout', flush=True); print('to stderr', file=sys.stderr, flush=True); sys.exit(3)"
            out = StringIO()
            with patch("sys.stdout", out):
                code = runner.run_logged([sys.executable, "-c", script], log)
            self.assertEqual(code, 3)
            saved = log.read_text(encoding="utf-8")
            for text in ("to stdout", "to stderr"):
                self.assertIn(text, saved)
                self.assertIn(text, out.getvalue())

    @unittest.skipIf(os.name == "nt", "process groups are POSIX only")
    def test_stopping_a_build_stops_the_compilers_too(self):
        script = ("import subprocess, sys, time\n"
                  "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                  "print(child.pid, flush=True)\ntime.sleep(60)\n")
        pids = []

        def interrupt(text):
            pids.append(int(text))
            raise KeyboardInterrupt

        with tempfile.TemporaryDirectory() as tmp, patch("sys.stdout", Mock(write=interrupt)):
            with self.assertRaises(KeyboardInterrupt):
                runner.run_logged([sys.executable, "-c", script], Path(tmp) / "compile.log")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                state = Path(f"/proc/{pids[0]}/stat").read_text().rsplit(")", 1)[1].split()[0]
            except OSError:
                return
            if state == "Z":  # dead, waiting for init to collect it
                return
            time.sleep(0.05)
        self.fail("the compiler outlived its runner")

    def test_cli_query_failure_reports_cli_output(self):
        error = runner.subprocess.CalledProcessError(1, ["arduino-cli", "core", "list"],
                                                     output=b"Error: could not lock cache directory\n")
        with patch.object(runner.subprocess, "check_output", side_effect=error):
            with self.assertRaises(RuntimeError) as caught:
                runner.cli_output(["/opt/arduino-cli", "core", "list"])
        self.assertEqual(str(caught.exception), "arduino-cli core list exited 1: Error: could not lock cache directory")

    def test_define_pattern_allows_names_and_numbers_only(self):
        for good in ("WATCHDOG_BENCH_HANG", "SD_BENCH_POWER_CUT=2", "A1"):
            self.assertIsNotNone(runner.DEFINE_PATTERN.fullmatch(good), good)
        for bad in ("lower", "X=abc", "X=1 -DY", "X;rm", "_X", "X=", "-DX", "X=\"1\""):
            self.assertIsNone(runner.DEFINE_PATTERN.fullmatch(bad), bad)


class PortTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for name, value in (("ROOT", self.root), ("claimed_ports", set()), ("PORTS", range(20000, 20004))):
            patcher = patch.object(runner, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_ports_are_free_and_not_picked_twice_or_saved_by_another_board(self):
        board = self.root / "state/other"
        board.mkdir(parents=True)
        (board / "run.json").write_text('{"port": 20001}')
        with runner.socket.socket() as busy, patch.object(runner, "claim_port", side_effect=lambda port: not runner.claimed_ports.add(port)):
            busy.bind(("127.0.0.1", 20002))
            self.assertEqual({runner.free_port(), runner.free_port()}, {20000, 20003})
            with self.assertRaisesRegex(RuntimeError, "no free port"):
                runner.free_port()
            self.assertEqual(runner.claimed_ports, {20000, 20003})  # not the busy one

    @unittest.skipIf(os.name == "nt", "run.py runs in WSL or Linux; its board lock uses fcntl")
    def test_a_chosen_web_or_viewer_port_is_claimed_before_the_build(self):
        route = self.root / "r.route"
        route.write_text("origin 45 -93\npark 1\n", encoding="utf-8")
        for flag in ("--web", "--viewer"):
            argv = ["run.py", "--board", "ports-01", "--route", str(route), flag, "26825"]
            with self.subTest(flag=flag), patch("sys.argv", argv), patch("sys.stderr", new_callable=StringIO) as err, \
                    patch.object(runner.shutil, "which", return_value="compiler"), \
                    patch.object(runner, "claim_port", return_value=False) as claim, self.assertRaises(SystemExit):
                runner.main()
            claim.assert_called_once_with(26825)
            self.assertIn(f"{flag} port 26825 belongs to another running board", err.getvalue())

    @unittest.skipIf(os.name == "nt", "port claims use fcntl")
    def test_another_runner_cannot_pick_a_port_until_the_first_one_ends(self):
        script = "import runpy, sys; m = runpy.run_path(sys.argv[1]); print(m['claim_port'](20000), flush=True); input()"
        with patch.dict(os.environ, TMPDIR=str(self.root)), patch.object(tempfile, "tempdir", None), \
                patch.object(runner, "port_claims", None):
            other = subprocess.Popen([sys.executable, "-c", script, runner.__file__],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            self.addCleanup(other.stdout.close)
            self.addCleanup(other.wait)
            self.addCleanup(other.kill)
            self.assertEqual(other.stdout.readline(), "True\n")
            self.assertFalse(runner.claim_port(20000))
            self.assertTrue(runner.claim_port(20001))
            other.communicate("\n")
            self.assertTrue(runner.claim_port(20000))
            runner.release_port(20000)
            again = subprocess.run([sys.executable, "-c", script, runner.__file__], input="\n", capture_output=True, text=True)
            self.assertEqual(again.stdout, "True\n")
            runner.port_claims.close()


class ShutdownSignalTests(unittest.TestCase):
    @unittest.skipUnless(hasattr(signal, "SIGHUP"), "POSIX signals")
    def test_sigterm_and_sighup_shut_down_like_ctrl_c(self):
        numbers = (signal.SIGTERM, signal.SIGHUP)
        saved = {number: signal.getsignal(number) for number in (*numbers, signal.SIGINT)}
        try:
            # Started as a background job, the runner inherits SIGINT ignored;
            # its helpers would then ignore the SIGINT that stop() sends them.
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            runner.stop_on_signals()
            self.assertIs(signal.getsignal(signal.SIGINT), signal.default_int_handler)
            for number in numbers:
                runner.stop_on_signals()
                with self.assertRaises(KeyboardInterrupt):
                    os.kill(os.getpid(), number)
                    time.sleep(2)  # The handler runs before this sleep returns.
                # A second signal must not interrupt the cleanup already under way.
                self.assertEqual([signal.getsignal(n) for n in numbers], [signal.SIG_IGN] * 2)
        finally:
            for number, handler in saved.items():
                signal.signal(number, handler)

    def test_session_keeps_logging_when_the_terminal_is_gone(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            (state / "logs").mkdir()
            session = runner.Session(state, "synthetic-token")
            with patch("builtins.print", side_effect=OSError(5, "Input/output error")):
                session.write("serial", "still logged synthetic-token")
            session.log.close()
            text = next((state / "logs").iterdir()).read_text(encoding="utf-8")
            self.assertIn("[serial] still logged [token]", text)

    def test_session_strips_terminal_colour_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            (state / "logs").mkdir()
            session = runner.Session(state, "synthetic-token")
            seen = []
            session.on_write = lambda ts, name, line: seen.append(line)
            with patch("builtins.print") as printed:
                session.write("server", '[INFO] "\x1b[35m\x1b[1mPOST /v1/device-events HTTP/1.1\x1b[0m" 503 -')
            session.log.close()
            plain = '[INFO] "POST /v1/device-events HTTP/1.1" 503 -'
            self.assertEqual(seen, [plain])
            self.assertTrue(printed.call_args.args[0].endswith(plain))
            text = next((state / "logs").iterdir()).read_text(encoding="utf-8")
            self.assertIn(f"[server] {plain}\n", text)
            self.assertNotIn("\x1b", text)


class FakeGuard:
    """Stands in for card_swap.BootSectorGuard and logs into the same call list as the fake ESP-EMU."""

    def __init__(self, calls):
        self.calls = calls
        self.events = []
        self.image = Path("sd.img")

    def arm(self):
        self.calls.append(("guard", "arm"))
        return True

    def stop(self):
        self.calls.append(("guard", "stop"))

    def wait(self):
        self.calls.append(("guard", "wait"))

    def drain(self):
        events, self.events = self.events, []
        return events


class FaultControlTests(unittest.TestCase):
    def make_controller(self, *, has_board=True, running=True, wifi_control=None, wifi_fallback_reason=None, **extra):
        self.running = running
        self.calls = []
        self.emu_replies = {}
        self.gps_replies = {}
        self.board_replies = {}
        self.notes = []
        self.guard = FakeGuard(self.calls)

        def emu_control(cmd):
            self.calls.append(("emu", cmd))
            return self.emu_replies.get(cmd, "ok")

        def gps_control(cmd):
            self.calls.append(("gps", cmd))
            return self.gps_replies.get(cmd, "ok")

        def board_control(cmd):
            self.calls.append(("board", cmd))
            return self.board_replies.get(cmd, "ok")

        def stop_server():
            self.calls.append(("server", "stop"))

        def start_server(token_ok, error_status, delay_seconds=0.0):
            if delay_seconds:
                self.calls.append(("server", "start", token_ok, error_status, delay_seconds))
            else:
                self.calls.append(("server", "start", token_ok, error_status))

        def power_cut():
            self.calls.append(("power_cut",))

        def power_cut_hold():
            self.calls.append(("power_cut_hold",))
            self.running = False

        def power_resume():
            self.calls.append(("power_resume",))
            self.running = True

        return runner.Controller(
            sd_path=Path("/tmp/with space/sd.img"),
            has_board=has_board,
            emu_running=lambda: self.running,
            emu_control=emu_control,
            gps_control=gps_control,
            board_control=board_control,
            stop_server=stop_server,
            start_server=start_server,
            power_cut=power_cut,
            power_cut_hold=power_cut_hold,
            power_resume=power_resume,
            wifi_control=wifi_control,
            wifi_fallback_reason=wifi_fallback_reason,
            card_guard=self.guard, notify=self.notes.append,
            sleep=lambda seconds: None, clock=lambda: 0.0, **extra,
        )

    def test_sd_out_and_in_track_state_and_honor_emu_errors(self):
        ctl = self.make_controller()
        self.assertEqual(ctl.execute("sd out"), "ok sd out")
        self.assertFalse(ctl.sd_inserted)
        self.assertEqual(self.calls[-1], ("emu", "sd eject"))
        self.assertEqual(ctl.execute("sd out"), "ok sd already out")
        self.assertEqual(len(self.calls), 1)
        reply = ctl.execute("sd in")
        self.assertTrue(reply.startswith("ok sd in"))
        self.assertTrue(ctl.sd_inserted)
        # Bare name: ESP-EMU runs in the state folder and splits commands on spaces (#22).
        self.assertEqual(self.calls[-1], ("emu", "sd insert sd.img,cs=47"))

        self.emu_replies["sd eject"] = "err: busy"
        self.assertEqual(ctl.execute("sd out"), "error err: busy")
        self.assertTrue(ctl.sd_inserted)

        self.running = False
        self.assertIn("next boot", ctl.execute("sd out"))
        self.assertFalse(ctl.sd_inserted)
        self.assertIn("next boot", ctl.execute("sd in"))
        self.assertTrue(ctl.sd_inserted)

    def test_wifi_modes_default_fallback_and_live_gdb(self):
        # Default next-boot mode (no --gdb-wifi).
        ctl = self.make_controller()
        reply = ctl.execute("wifi off")
        self.assertFalse(ctl.wifi_on)
        self.assertIn("--gdb-wifi", reply)
        self.assertIn("restart", reply)
        self.assertIn("soft reset", reply)
        reply = ctl.execute("wifi on")
        self.assertTrue(ctl.wifi_on)
        self.assertTrue(reply.startswith("ok wifi on"))

        # Fallback mode when ELF symbols are missing.
        fb = self.make_controller(wifi_fallback_reason="missing ELF symbol(s)")
        reply = fb.execute("wifi off")
        self.assertIn("next-boot fallback", reply)
        self.assertIn("missing ELF symbol(s)", reply)

        # Live GDB hook mode acts immediately, is idempotent, and preserves state on error.
        state = {"on": True}

        def wifi_control(want_on):
            self.calls.append(("wifi", want_on))
            if state["on"] == want_on:
                return False
            state["on"] = want_on
            return True

        live = self.make_controller(wifi_control=wifi_control)
        self.assertEqual(live.execute("wifi off"), "ok wifi off (active now via GDB hook)")
        self.assertFalse(live.wifi_on)
        self.assertEqual(live.execute("wifi off"), "ok wifi already off (live GDB hook)")
        self.assertEqual(live.execute("wifi on"), "ok wifi on (active now via GDB hook)")
        self.assertTrue(live.wifi_on)
        self.running = False
        self.assertIn("next boot", live.execute("wifi off"))
        self.assertFalse(live.wifi_on)

        def fail_wifi(_want):
            raise RuntimeError("stub disconnected")

        broken = self.make_controller(wifi_control=fail_wifi)
        self.assertEqual(broken.execute("wifi off"), "error stub disconnected")
        self.assertTrue(broken.wifi_on)

    def test_server_down_up_token_and_error_controls(self):
        ctl = self.make_controller()
        self.assertEqual(ctl.execute("server down"), "ok server down")
        self.assertFalse(ctl.server_up)
        self.assertEqual(ctl.execute("server down"), "ok server already down")
        self.assertIn("applies on server up", ctl.execute("server token wrong"))
        self.assertIn("applies on server up", ctl.execute("server error on"))
        self.assertEqual(ctl.execute("server up"), "ok server up (token=wrong, error=503)")
        self.assertTrue(ctl.server_up)
        self.assertEqual(self.calls[-1], ("server", "start", False, 503))

        self.assertIn("restarted", ctl.execute("server token right"))
        self.assertEqual(self.calls[-2:], [("server", "stop"), ("server", "start", True, 503)])
        self.assertIn("restarted", ctl.execute("server error off"))
        self.assertEqual(self.calls[-2:], [("server", "stop"), ("server", "start", True, 0)])

        self.assertIn("restarted", ctl.execute("server delay 1.5"))
        self.assertEqual(ctl.server_delay_s, 1.5)
        self.assertEqual(self.calls[-2:], [("server", "stop"), ("server", "start", True, 0, 1.5)])
        self.assertEqual(ctl.execute("server delay 1.5"), "ok server delay already 1.5s")
        self.assertEqual(ctl.execute("server down"), "ok server down")
        self.assertIn("applies on server up", ctl.execute("server delay 2"))
        self.assertEqual(ctl.execute("server up"), "ok server up (delay=2s)")
        self.assertEqual(self.calls[-1], ("server", "start", True, 0, 2.0))
        self.assertIn("restarted", ctl.execute("server delay off"))
        self.assertEqual(ctl.server_delay_s, 0.0)
        self.assertEqual(self.calls[-2:], [("server", "stop"), ("server", "start", True, 0)])
        for bad in ("server delay", "server delay -1", "server delay 31", "server delay nan", "server delay soon"):
            self.assertTrue(ctl.execute(bad).startswith("error "), bad)

    def test_gps_status_command_forwards_or_errors_when_off(self):
        ctl = self.make_controller()
        self.gps_replies["status"] = 'ok {"elapsed_ms":1000,"world_utc":"2026-12-10T10:00:01.000+00:00"}'
        self.assertEqual(ctl.execute("gps status"), self.gps_replies["status"])
        self.assertEqual(self.calls[-1], ("gps", "status"))
        self.running = False
        self.assertEqual(ctl.execute("gps status"), "error chip is powered off")

    def test_gps_controls_forward_live_and_persist_when_off(self):
        ctl = self.make_controller()
        self.assertEqual(ctl.execute("gps sky off"), "ok gps sky off")
        self.assertEqual(ctl.execute("gps sky weak"), "ok gps sky weak")
        self.assertEqual(ctl.execute("gps sky worst"), "ok gps sky worst")
        self.assertEqual(ctl.execute("gps sky urban"), "ok gps sky urban")
        self.assertEqual(ctl.execute("gps antenna off"), "ok gps antenna off")
        self.assertIn("next GPS configuration", ctl.execute("gps ack off"))
        self.assertEqual(ctl.gps_state, {"sky": "urban", "antenna": "off", "ack": "off"})
        self.assertEqual(self.calls, [("gps", "sky off"), ("gps", "sky weak"), ("gps", "sky worst"), ("gps", "sky urban"),
                                      ("gps", "antenna off"), ("gps", "ack off")])
        self.assertTrue(ctl.execute("gps antenna weak").startswith("error "))

        self.running = False
        self.assertIn("next boot", ctl.execute("gps sky on"))
        self.assertEqual(ctl.gps_state["sky"], "on")
        self.assertEqual(len(self.calls), 6)

    def test_gps_sky_follows_the_route_until_a_command_overrides_it(self):
        ctl = self.make_controller()
        self.assertEqual(ctl.gps_state["sky"], "route")
        self.assertEqual(ctl.snapshot()["gps_sky"], "on")
        ctl.route_sky = "worst"  # the runner reads this from `gps status`
        self.assertEqual(ctl.snapshot()["gps_sky"], "worst")
        ctl.execute("gps sky off")
        self.assertEqual(ctl.snapshot()["gps_sky"], "off")
        self.assertEqual(ctl.execute("gps sky route"), "ok gps sky route")
        self.assertEqual(self.calls[-1], ("gps", "sky route"))
        self.assertEqual(ctl.snapshot()["gps_sky"], "worst")

        no_sd = runner.Controller(
            sd_path=Path("/tmp/sd.img"), has_board=False, emu_running=lambda: True,
            emu_control=lambda c: "ok", gps_control=lambda c: "ok", board_control=lambda c: "ok",
            stop_server=lambda: None, start_server=lambda *_: None, power_cut=lambda: None,
            sd_inserted=False,
        )
        self.assertFalse(no_sd.sd_inserted)
        self.assertEqual(no_sd.execute("sd out"), "ok sd already out")

    def test_gps_backup_lose_forwards_live_or_saves_for_next_boot(self):
        with tempfile.TemporaryDirectory() as tmp:
            backup = Path(tmp) / runner.GPS_BACKUP_NAME
            ctl = self.make_controller(gps_backup_path=backup)
            self.assertIn("no UTC until a fix", ctl.execute("gps backup lose"))
            self.assertEqual(self.calls, [("gps", "backup lose")])
            self.assertFalse(backup.exists())  # the running gps_sim owns the file while it runs

            self.gps_replies["backup lose"] = "error GPS model failed"
            self.assertEqual(ctl.execute("gps backup lose"), "error error GPS model failed")

            self.running = False
            self.assertIn("saved for next boot", ctl.execute("gps backup lose"))
            self.assertEqual(len(self.calls), 2)
            self.assertTrue(runner.gps_sim.load_backup_lost(backup))
            self.assertEqual(json.loads(backup.read_text(encoding="utf-8")), {"version": 1, "lost": True})

            for bad in ("gps backup", "gps backup keep", "gps backup lose now"):
                self.assertTrue(ctl.execute(bad).startswith("error usage:"), bad)
        no_path = self.make_controller(running=False)
        self.assertEqual(no_path.execute("gps backup lose"), "error gps backup lose is unavailable")
        self.assertIn("gps backup lose", no_path.execute("help"))

    def test_inspection_and_firmware_selection(self):
        actions = []
        ctl = self.make_controller(inspect_chip=lambda value: actions.append(value) or "ok",
                                   select_firmware=lambda bank: actions.append(bank) or "ok")
        self.assertEqual(ctl.execute("inspect hold"), "ok")
        self.assertEqual(ctl.execute("inspect release"), "ok")
        self.assertTrue(ctl.execute("firmware startup").startswith("error"))
        self.assertEqual(actions, [True, False])
        ctl.execute("power cut hold")
        self.assertEqual(ctl.execute("firmware startup"), "ok")
        self.assertEqual(actions[-1], "startup")

    def test_gps_status_queries_only_while_running(self):
        ctl = self.make_controller()
        self.assertEqual(ctl.execute("gps status"), "ok")
        self.assertEqual(self.calls[-1], ("gps", "status"))
        self.running = False
        self.assertEqual(ctl.execute("gps status"), "error chip is powered off")

    def clock_script(self, ctl, *elapsed_ms):
        """Answer `gps status` from a list of emulated elapsed_ms values (the last one repeats)."""
        values = list(elapsed_ms)

        def gps(cmd):
            self.calls.append(("gps", cmd))
            return "ok " + json.dumps(dict(elapsed_ms=values.pop(0) if len(values) > 1 else values[0]))
        ctl._gps_control = gps

    def test_reseat_keeps_the_card_out_for_the_hold_then_reports_it(self):
        ctl = self.make_controller()
        # before eject, first reading after eject, two polls during the hold, after insert
        self.clock_script(ctl, 1000, 1002, 1010, 1023, 1031)
        reply = ctl.execute("sd reseat")
        info = json.loads(reply.split(" ", 3)[3])
        self.assertEqual(info, dict(upper_bound_emu_s=0.031, hold_ms=20, held_emu_ms=21, hold_met=True))
        self.assertEqual(self.calls, [
            ("gps", "status"), ("emu", "sd eject"), ("gps", "status"), ("gps", "status"), ("gps", "status"),
            ("guard", "arm"), ("emu", "sd insert sd.img,cs=47"), ("gps", "status")])
        self.assertTrue(ctl.sd_inserted)
        self.running = False
        self.assertEqual(ctl.execute("sd reseat"), "error chip is powered off")

    def test_reseat_hold_can_be_changed_or_switched_off(self):
        ctl = self.make_controller()
        self.clock_script(ctl, 1000, 1000, 1004, 1006, 1007)
        info = json.loads(ctl.execute("sd reseat 5").split(" ", 3)[3])
        self.assertEqual((info["hold_ms"], info["held_emu_ms"], info["hold_met"]), (5, 6, True))
        # Zero is the old back-to-back behaviour: no clock reads during the swap.
        self.calls.clear()
        self.clock_script(ctl, 2000, 2001)
        ctl.sd_inserted = True
        info = json.loads(ctl.execute("sd reseat 0").split(" ", 3)[3])
        self.assertEqual((info["hold_ms"], info["held_emu_ms"], info["hold_met"]), (0, 0, True))
        self.assertEqual(self.calls, [("gps", "status"), ("emu", "sd eject"), ("guard", "arm"),
                                      ("emu", "sd insert sd.img,cs=47"), ("gps", "status")])
        for bad in ("sd reseat -1", "sd reseat soon", "sd reseat 5001", "sd reseat 1 2"):
            self.assertTrue(ctl.execute(bad).startswith("error usage"), bad)

    def test_reseat_gives_up_waiting_when_the_emulated_clock_stalls(self):
        ctl = self.make_controller()
        self.clock_script(ctl, 1000)  # never advances
        ticks = iter(range(10_000))
        ctl._clock = lambda: next(ticks)  # wall time passes, so the 2 s deadline is reached
        info = json.loads(ctl.execute("sd reseat").split(" ", 3)[3])
        self.assertEqual((info["held_emu_ms"], info["hold_met"]), (0, False))
        self.assertTrue(ctl.sd_inserted)  # the card still goes back in

    def test_reseat_hold_default_comes_from_the_constructor(self):
        ctl = self.make_controller()
        self.assertEqual(ctl.reseat_hold_ms, runner.card_swap.RESEAT_HOLD_MS)
        ctl.reseat_hold_ms = 0
        self.clock_script(ctl, 1000, 1001)
        self.assertEqual(json.loads(ctl.execute("sd reseat").split(" ", 3)[3])["hold_ms"], 0)

    def test_sd_in_arms_the_guard_before_the_card_exists_and_drops_it_on_error(self):
        ctl = self.make_controller()
        ctl.execute("sd out")
        self.calls.clear()
        ctl.execute("sd in")
        self.assertEqual(self.calls, [("guard", "arm"), ("emu", "sd insert sd.img,cs=47")])
        ctl.execute("sd out")
        self.calls.clear()
        self.emu_replies["sd insert sd.img,cs=47"] = "err: no card"
        self.assertEqual(ctl.execute("sd in"), "error err: no card")
        self.assertEqual(self.calls[-1], ("guard", "stop"))
        self.assertFalse(ctl.sd_inserted)
        # While the chip is off nothing talks to ESP-EMU, so there is nothing to guard.
        self.running = False
        self.calls.clear()
        self.assertIn("next boot", ctl.execute("sd in"))
        self.assertEqual(self.calls, [])

    def test_sd_guard_reports_and_forgets_what_the_guard_found(self):
        ctl = self.make_controller()
        self.assertEqual(ctl.execute("sd guard"), 'ok sd guard {"events": []}')
        self.guard.events = [dict(kind="boot_sector_zeroed", after_insert_wall_ms=3.0, repaired=True)]
        reply = ctl.execute("sd guard")
        self.assertEqual(json.loads(reply.split(" ", 3)[3])["events"][0]["kind"], "boot_sector_zeroed")
        self.assertEqual(ctl.execute("sd guard"), 'ok sd guard {"events": []}')
        self.assertIn(("guard", "wait"), self.calls)

    def test_default_guard_watches_the_controllers_own_image(self):
        ctl = runner.Controller(
            sd_path="/tmp/with space/sd.img", has_board=False, emu_running=lambda: True,
            emu_control=lambda cmd: "ok", gps_control=lambda cmd: "ok", board_control=lambda cmd: "ok",
            stop_server=lambda: None, start_server=lambda ok, status: None, power_cut=lambda: None,
            notify=print)
        self.assertEqual(ctl.card_guard.image, Path("/tmp/with space/sd.img"))
        self.assertFalse(ctl.card_guard.arm())  # missing image: nothing to guard, and no crash

    def test_reset_power_cut_board_passthrough_and_errors(self):
        ctl = self.make_controller(has_board=True)
        self.assertEqual(ctl.execute("reset"), "ok soft reset")
        self.assertEqual(self.calls[-1], ("emu", "reset --soft"))
        self.assertEqual(ctl.execute("power cut"), "ok power cut; rebooted")
        self.assertEqual(self.calls[-1], ("power_cut",))
        self.assertEqual(ctl.execute("power short"), "ok power short")
        self.assertEqual(self.calls[-1], ("board", "power short"))
        self.assertEqual(ctl.execute("usb off"), "ok usb off")
        self.assertEqual(self.calls[-1], ("board", "usb off"))
        self.board_replies["rtc"] = "ok rtc 2026-01-01T00:00:00Z"
        self.assertEqual(ctl.execute("rtc"), "ok rtc 2026-01-01T00:00:00Z")
        self.board_replies["air 99"] = "error air out of range"
        self.assertEqual(ctl.execute("air 99"), "error air out of range")

        self.running = False
        self.assertEqual(ctl.execute("reset"), "error chip is powered off")
        self.assertEqual(ctl.execute("power cut"), "error chip is powered off")
        self.assertEqual(ctl.execute("power cut hold"), "error chip is powered off")
        self.assertEqual(ctl.execute("power resume"), "error chip is not held off from power cut")

        self.running = True
        self.assertEqual(ctl.execute("power resume"), "error chip is already running")
        self.assertEqual(ctl.execute("power cut hold"), "ok power cut; held off")
        self.assertFalse(self.running)
        self.assertTrue(ctl.cut_held)
        self.assertEqual(ctl.execute("power resume"), "ok power resumed")
        self.assertTrue(self.running)
        self.assertFalse(ctl.cut_held)

        no_board = self.make_controller(has_board=False)
        self.assertIn("--board-sim", no_board.execute("usb off"))
        self.assertIn("--board-sim", no_board.execute("power long"))

        for bad in ("sd", "sd toggle", "wifi maybe", "server", "server token", "server error 500",
                    "gps sky", "gps power off", "reset now", "power", "power maybe", "nonsense", "quit now"):
            self.assertTrue(ctl.execute(bad).startswith("error "), bad)
        self.assertEqual(ctl.execute("   "), "")
        self.assertEqual(ctl.execute("quit"), "ok quitting")
        self.assertTrue(ctl.quit_requested)

    def test_command_builders_and_server_payload_reflect_fault_state(self):
        args = argparse.Namespace(
            esp_emu=Path("/bin/esp-emu"), route=Path("/tmp/r.route"),
            gps_library=Path("/tmp/libgps.so"), fast=True, board_sim=True,
        )
        emu_off = runner.emu_command(args, Path("/tmp/st"), Path("/tmp/f.bin"), Path("/tmp/fw.elf"),
                                     Path("/tmp/sd.img"), 1, 2, 3, sd_inserted=False, wifi_on=False)
        self.assertNotIn("--sd", emu_off)
        self.assertNotIn("--gdb", emu_off)
        self.assertEqual(emu_off[emu_off.index("--wifi-ssid") + 1], runner.SSID_OFF)

        emu_gdb = runner.emu_command(args, Path("/tmp/st"), Path("/tmp/f.bin"), Path("/tmp/fw.elf"),
                                     Path("/tmp/sd.img"), 1, 2, 3, sd_inserted=True, wifi_on=False, gdb_port=3333)
        self.assertEqual(emu_gdb[emu_gdb.index("--gdb") + 1], "3333")
        self.assertEqual(emu_gdb[emu_gdb.index("--wifi-ssid") + 1], runner.SSID)

        emu_on = runner.emu_command(args, Path("/tmp/st"), Path("/tmp/f.bin"), Path("/tmp/fw.elf"),
                                    Path("/tmp/sd.img"), 1, 2, 3, sd_inserted=True, wifi_on=True)
        self.assertIn("--sd", emu_on)
        self.assertEqual(emu_on[emu_on.index("--wifi-ssid") + 1], runner.SSID)

        gps_cmd = runner.gps_command(args, Path("/tmp/st"), 1, 3, 5,
                                     {"sky": "off", "antenna": "off", "ack": "off"},
                                     start_utc="2025-12-31T23:57:27Z")
        self.assertIn("--control", gps_cmd)
        self.assertIn("--board-sim", gps_cmd)
        self.assertEqual(gps_cmd[gps_cmd.index("--control") + 1], "127.0.0.1:5")
        self.assertEqual(gps_cmd[gps_cmd.index("--sky") + 1], "off")
        self.assertEqual(gps_cmd[gps_cmd.index("--antenna") + 1], "off")
        self.assertEqual(gps_cmd[gps_cmd.index("--ack") + 1], "off")
        self.assertNotIn("--seed", gps_cmd)
        args.gps_seed = 7
        seeded = runner.gps_command(args, Path("/tmp/st"), 1, 3, 5, {"sky": "route", "antenna": "on", "ack": "on"})
        self.assertNotIn("--fix-seconds", seeded)
        args.gps_fix_seconds = 0
        timed = runner.gps_command(args, Path("/tmp/st"), 1, 3, 5, {"sky": "route", "antenna": "on", "ack": "on"})
        self.assertEqual(timed[timed.index("--fix-seconds") + 1], "0")
        self.assertEqual(seeded[seeded.index("--seed") + 1], "7")
        self.assertEqual(seeded[seeded.index("--sky") + 1], "route")
        self.assertEqual(gps_cmd[gps_cmd.index("--start-utc") + 1], "2025-12-31T23:57:27Z")
        self.assertEqual(Path(gps_cmd[gps_cmd.index("--backup-state") + 1]), Path("/tmp/st") / runner.GPS_BACKUP_NAME)

        board_cmd = runner.board_command(args, Path("/tmp/st"), 3, 4, 5, start_utc="2025-12-31T23:57:27Z")
        self.assertEqual(board_cmd[board_cmd.index("--start-utc") + 1], "2025-12-31T23:57:27Z")
        self.assertEqual(Path(board_cmd[board_cmd.index("--library") + 1]), args.gps_library)
        self.assertEqual(board_cmd[board_cmd.index("--gps") + 1], "127.0.0.1:5")
        self.assertNotIn("--start-utc", runner.board_command(args, Path("/tmp/st"), 3, 4, 5))

        cfg = dict(port=8123, token="secret-fixture")
        self.assertEqual(runner.server_payload(cfg, Path("/tmp/d"), Path("/tmp/a"), token_ok=False, error_status=503),
                         dict(token=runner.WRONG_TOKEN, data=str(Path("/tmp/d")), port=8123,
                              app=str(Path("/tmp/a")), display_tz="UTC", error_status=503))
        self.assertEqual(runner.server_payload(cfg, Path("/tmp/d"), Path("/tmp/a"), delay_seconds=1.25)["delay_seconds"], 1.25)
        cfg_tz = dict(port=8123, token="secret-fixture", display_tz="America/New_York")
        self.assertEqual(runner.server_payload(cfg_tz, Path("/tmp/d"), Path("/tmp/a"))["display_tz"], "America/New_York")
        self.assertIn("host='127.0.0.1'", runner.SERVER)
        self.assertIn("threaded=False", runner.SERVER)


class ServerDelayTests(unittest.TestCase):
    def test_delay_applies_after_upload_only_and_combines_with_error(self):
        hooks = {}
        def register(kind):
            def decorator(fn):
                hooks[kind] = fn
                return fn
            return decorator
        fake_app = SimpleNamespace(before_request=register("before"), after_request=register("after"),
                                   run=lambda **kwargs: None)
        request = SimpleNamespace(path="/upload", get_data=lambda **kwargs: None)
        config = dict(token="fixture", data="fixture", app="fixture", port=1234,
                      error_status=503, delay_seconds=1.25)
        with patch.dict(sys.modules, app=SimpleNamespace(app=fake_app),
                        flask=SimpleNamespace(request=request)), \
                patch.object(sys, "stdin", StringIO(json.dumps(config))), \
                patch.object(sys, "path", list(sys.path)), patch.dict(os.environ), \
                patch("time.sleep") as sleep:
            exec(runner.SERVER, {})
            self.assertEqual(hooks["before"](), ("simulated server error", 503))
            response = object()
            self.assertIs(hooks["after"](response), response)
            sleep.assert_called_once_with(1.25)
            sleep.reset_mock()
            for path in ("/health", "/v1/device-events"):
                request.path = path
                self.assertIs(hooks["after"](response), response)
            sleep.assert_not_called()
            request.path = "/health"
            self.assertIsNone(hooks["before"]())


class EnrollmentRecordTests(unittest.TestCase):
    @staticmethod
    def write_events(data, sequence):
        (data / "diagnostics").mkdir(parents=True)
        with closing(sqlite3.connect(data / "diagnostics/events.db")) as db, db:
            db.execute("CREATE TABLE devices (device_id TEXT PRIMARY KEY, status_sequence INTEGER)")
            db.execute("INSERT INTO devices VALUES ('emu-01', ?)", (sequence,))

    def test_saves_enrolled_once_the_server_holds_a_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            data = state / "data"
            config = dict(port=1, token="t", enrolled=False)
            self.assertFalse(runner.record_enrollment(config, state, data))
            self.assertFalse((state / "run.json").exists())
            self.write_events(data, 3)
            self.assertTrue(runner.record_enrollment(config, state, data))
            self.assertTrue(config["enrolled"])
            self.assertEqual(json.loads((state / "run.json").read_text()), config)
            # Already recorded: no second write.
            (state / "run.json").unlink()
            self.assertFalse(runner.record_enrollment(config, state, data))
            self.assertFalse((state / "run.json").exists())

    def test_zero_status_sequence_is_not_enrolled(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            self.write_events(state / "data", 0)
            config = dict(port=1, token="t", enrolled=False)
            self.assertFalse(runner.record_enrollment(config, state, state / "data"))
            self.assertFalse(config["enrolled"])


class CheckpointAndRecoveryTests(unittest.TestCase):
    @staticmethod
    def write_timed(path, data, mtime):
        path.write_bytes(data)
        os.utime(path, (mtime, mtime))

    def test_save_checkpoint_writes_temp_and_renames_without_touching_flash(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            flash = state / runner.FLASH_NAME
            flash.write_bytes(b"ORIG" * 16)
            snap = b"NEW!" * 16
            commands = []

            def fake_control(cmd):
                commands.append(cmd)
                parts = cmd.split()
                self.assertEqual(parts[:3], ["read-region", "0", str(len(snap))])
                (state / parts[3]).write_bytes(snap)
                return "ok"

            result = runner.save_checkpoint(state, flash, fake_control)
            self.assertEqual(result, state / runner.CHECKPOINT_NAME)
            self.assertEqual(commands, [f"read-region 0 {len(snap)} {runner.CHECKPOINT_TMP_NAME}"])
            self.assertEqual((state / runner.CHECKPOINT_NAME).read_bytes(), snap)
            self.assertEqual(flash.read_bytes(), b"ORIG" * 16)
            self.assertFalse((state / runner.CHECKPOINT_TMP_NAME).exists())

    def test_save_checkpoint_preserves_previous_on_error_or_truncation(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            flash = state / runner.FLASH_NAME
            ckpt = state / runner.CHECKPOINT_NAME
            flash.write_bytes(b"A" * 64)
            ckpt.write_bytes(b"GOOD" * 16)

            def fail_reply(cmd):
                (state / cmd.split()[3]).write_bytes(b"PART")
                return "err: busy"

            with self.assertRaisesRegex(RuntimeError, "err: busy"):
                runner.save_checkpoint(state, flash, fail_reply)
            self.assertEqual(ckpt.read_bytes(), b"GOOD" * 16)
            self.assertFalse((state / runner.CHECKPOINT_TMP_NAME).exists())

            def truncated(cmd):
                (state / cmd.split()[3]).write_bytes(b"SHORT")
                return "ok"

            with self.assertRaisesRegex(RuntimeError, "size did not match"):
                runner.save_checkpoint(state, flash, truncated)
            self.assertEqual(ckpt.read_bytes(), b"GOOD" * 16)
            self.assertFalse((state / runner.CHECKPOINT_TMP_NAME).exists())

    def test_recover_flash_does_nothing_after_clean_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            self.write_timed(state / runner.FLASH_NAME, b"CLEAN123", 1000)
            self.write_timed(state / runner.CHECKPOINT_NAME, b"CKPT9999", 2000)
            (state / runner.CHECKPOINT_TMP_NAME).write_bytes(b"partial")
            self.assertIsNone(runner.recover_flash(state, now=2005))
            self.assertEqual((state / runner.FLASH_NAME).read_bytes(), b"CLEAN123")
            self.assertFalse((state / runner.FLASH_BACKUP_NAME).exists())
            self.assertFalse((state / runner.CHECKPOINT_TMP_NAME).exists())

    def test_recover_flash_restores_newer_checkpoint_and_backs_up_old_flash(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            self.write_timed(state / runner.FLASH_NAME, b"OLDFLASH", 1000)
            self.write_timed(state / runner.CHECKPOINT_NAME, b"NEWCKPT!", 1050)
            (state / runner.RUNNING_MARKER_NAME).write_text("2026-01-01T00:00:00Z\n")
            note = runner.recover_flash(state, now=1054.2)
            self.assertIn("restored flash.bin from flash.ckpt", note)
            self.assertIn("4.2s old", note)
            self.assertIn("flash.bin.bak", note)
            self.assertEqual((state / runner.FLASH_NAME).read_bytes(), b"NEWCKPT!")
            self.assertEqual((state / runner.FLASH_BACKUP_NAME).read_bytes(), b"OLDFLASH")
            self.assertFalse((state / runner.RUNNING_MARKER_NAME).exists())

    def test_recover_flash_keeps_newer_flash_when_checkpoint_is_older(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            self.write_timed(state / runner.CHECKPOINT_NAME, b"OLDCKPT!", 1000)
            self.write_timed(state / runner.FLASH_NAME, b"NEWFLASH", 1010)
            (state / runner.RUNNING_MARKER_NAME).write_text("running\n")
            note = runner.recover_flash(state, now=1020)
            self.assertIn("newer than flash.ckpt", note)
            self.assertEqual((state / runner.FLASH_NAME).read_bytes(), b"NEWFLASH")
            self.assertFalse((state / runner.FLASH_BACKUP_NAME).exists())
            self.assertFalse((state / runner.RUNNING_MARKER_NAME).exists())

    def test_recover_flash_handles_missing_checkpoint_missing_flash_and_size_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            self.write_timed(state / runner.FLASH_NAME, b"ORIGDATA", 1000)
            (state / runner.RUNNING_MARKER_NAME).write_text("running\n")
            note = runner.recover_flash(state, now=1010)
            self.assertIn("no flash checkpoint", note)
            self.assertEqual((state / runner.FLASH_NAME).read_bytes(), b"ORIGDATA")
            self.assertFalse((state / runner.RUNNING_MARKER_NAME).exists())

            # Size mismatch: do not overwrite valid flash.bin.
            self.write_timed(state / runner.CHECKPOINT_NAME, b"BAD", 1020)
            (state / runner.RUNNING_MARKER_NAME).write_text("running\n")
            note = runner.recover_flash(state, now=1030)
            self.assertIn("size does not match", note)
            self.assertEqual((state / runner.FLASH_NAME).read_bytes(), b"ORIGDATA")
            self.assertFalse((state / runner.FLASH_BACKUP_NAME).exists())

            # Missing flash.bin with valid checkpoint: restore it without creating a backup.
            (state / runner.FLASH_NAME).unlink()
            self.write_timed(state / runner.CHECKPOINT_NAME, b"RECOVER!", 1040)
            (state / runner.RUNNING_MARKER_NAME).write_text("running\n")
            note = runner.recover_flash(state, now=1165)
            self.assertIn("restored missing flash.bin", note)
            self.assertIn("2m 5s old", note)
            self.assertEqual((state / runner.FLASH_NAME).read_bytes(), b"RECOVER!")
            self.assertFalse((state / runner.FLASH_BACKUP_NAME).exists())

    def test_pdeathsig_command_and_format_age(self):
        with patch.object(runner.sys, "platform", "linux"), \
                patch.object(runner.shutil, "which", return_value="/usr/bin/setpriv"):
            self.assertEqual(runner.pdeathsig_command(["esp-emu", "--chip", "esp32s3"]),
                             ["/usr/bin/setpriv", "--pdeathsig", "INT", "--", "esp-emu", "--chip", "esp32s3"])
        with patch.object(runner.sys, "platform", "linux"), \
                patch.object(runner.shutil, "which", return_value=None):
            self.assertEqual(runner.pdeathsig_command(["esp-emu"]), ["esp-emu"])
        with patch.object(runner.sys, "platform", "darwin"):
            self.assertEqual(runner.pdeathsig_command(["esp-emu"]), ["esp-emu"])
        self.assertEqual(runner.format_age(3.24), "3.2s")
        self.assertEqual(runner.format_age(125), "2m 5s")
        self.assertEqual(runner.format_age(3720), "1h 2m")


class TimeTzAndViewerTests(unittest.TestCase):
    def test_parse_start_utc_and_validate_display_tz(self):
        vsim = runner.viewer_sim
        self.assertEqual(vsim.parse_start_utc("2026-01-01T00:00:00Z"), 1_767_225_600_000_000_000)
        self.assertEqual(vsim.parse_start_utc("2025-12-31T23:57:27.500Z"), 1_767_225_447_500_000_000)
        for bad in ("", "2026-01-01", "2026-01-01T00:00:00+00:00", "2026-01-01 00:00:00Z",
                    "2025-02-30T00:00:00Z", "1999-12-31T23:59:59Z", "2100-01-01T00:00:00Z"):
            with self.assertRaises(ValueError, msg=bad):
                vsim.parse_start_utc(bad)
        for good_tz in ("UTC", "America/New_York", "Europe/Berlin"):
            self.assertEqual(vsim.validate_display_tz(good_tz), good_tz)
        for bad_tz in ("", " UTC", "Mars/Olympus", "../UTC", "America\\New_York"):
            with self.assertRaises(ValueError, msg=bad_tz):
                vsim.validate_display_tz(bad_tz)

    def test_viewer_credentials_and_payload_keep_state_local_and_offline(self):
        vsim = runner.viewer_sim
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tracker = root / "tracker"
            (tracker / "server/mileage-viewer").mkdir(parents=True)
            (tracker / "server/mileage-viewer/app.py").write_text("# stub\n", encoding="utf-8")
            state = root / "state/emu-01"
            creds1, path = vsim.load_or_create_credentials(state, url="http://127.0.0.1:9001", display_tz="America/New_York")
            self.assertEqual(path, state / "viewer/login.json")
            self.assertGreaterEqual(len(creds1["password"]), 8)
            self.assertGreaterEqual(len(creds1["secret_key"]), 32)
            # Reuses generated username/password/secret_key on next run while updating URL/TZ.
            creds2, _ = vsim.load_or_create_credentials(state, url="http://127.0.0.1:9002", display_tz="Europe/Berlin")
            self.assertEqual((creds2["username"], creds2["password"], creds2["secret_key"]),
                             (creds1["username"], creds1["password"], creds1["secret_key"]))
            self.assertEqual(creds2["url"], "http://127.0.0.1:9002")
            payload = vsim.viewer_payload(tracker, state / "data", state, "Europe/Berlin", creds2, port=9002)
            self.assertEqual(payload["db"], str(state / "viewer/annotations.db"))
            self.assertEqual(payload["settings"], str(state / "viewer/settings/diagnostics.json"))
            self.assertEqual(payload["display_tz"], "Europe/Berlin")
            self.assertIn("MAP_TILE_URL='none'", vsim.VIEWER_SERVER)
            self.assertIn("VIEWER_GEOCODER_URL=''", vsim.VIEWER_SERVER)
            self.assertIn("host='127.0.0.1'", vsim.VIEWER_SERVER)

    @unittest.skipIf(os.name == "nt", "run.py runs in WSL or Linux; its board lock uses fcntl")
    def test_options_for_a_new_board_are_refused_later_and_display_tz_persists(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "state/tz-01"
            state.mkdir(parents=True)
            (state / "world.json").write_text('{"version":1}\n', encoding="utf-8")
            route = root / "r.route"
            route.write_text("origin 45 -93\npark 1\n", encoding="utf-8")
            argv = ["run.py", "--board", "tz-01", "--route", str(route), "--start-utc", "2025-12-31T23:57:27Z"]
            with patch.object(runner, "ROOT", root), patch("sys.argv", argv), \
                    patch.object(runner.shutil, "which", return_value="compiler"), \
                    patch("sys.stderr", new_callable=lambda: __import__("io").StringIO()) as err:
                with self.assertRaises(SystemExit) as cm:
                    runner.main()
            self.assertEqual(cm.exception.code, 2)
            self.assertIn("world.json already exists", err.getvalue())

            (state / "sd.img").touch()
            argv[-2:] = ["--sd-free-kib", "84"]
            with patch.object(runner, "ROOT", root), patch("sys.argv", argv), \
                    patch.object(runner.shutil, "which", return_value="compiler"), \
                    patch("sys.stderr", new_callable=lambda: __import__("io").StringIO()) as err:
                with self.assertRaises(SystemExit) as cm:
                    runner.main()
            self.assertEqual(cm.exception.code, 2)
            self.assertIn("sd.img already exists", err.getvalue())
            (state / "sd.img").unlink()

            # Fresh board saves display_tz in run.json, and a later run keeps it until overridden.
            (state / "world.json").unlink()
            seen_configs = []

            def fake_run(args, _state, cfg, _m, _e, lock_fd=None):
                seen_configs.append(dict(cfg))
                if args.web is not None:
                    self.assertIn(args.web, runner.claimed_ports)  # a bare --web picks its port like the others

            for extra in (["--display-tz", "America/New_York"], ["--web"], ["--display-tz", "Europe/Berlin"]):
                argv = ["run.py", "--board", "tz-01", "--route", str(route), *extra]
                with patch.object(runner, "ROOT", root), patch("sys.argv", argv), \
                        patch.object(runner.shutil, "which", return_value="compiler"), \
                        patch.object(runner.runpy, "run_path", return_value={"build_library": lambda _: Path("/tmp/lib")}), \
                        patch.object(runner, "build", return_value=(Path("/tmp/m"), Path("/tmp/e"))), \
                        patch.object(runner, "run", side_effect=fake_run):
                    self.assertEqual(runner.main(), 0)
            self.assertEqual([c["display_tz"] for c in seen_configs],
                             ["America/New_York", "America/New_York", "Europe/Berlin"])


if __name__ == "__main__":
    unittest.main()
