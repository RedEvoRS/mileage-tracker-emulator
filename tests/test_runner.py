"""Local safety/persistence checks; no compiler, firmware or network required."""

import importlib.util
import argparse
import os
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location("emu_runner", Path(__file__).resolve().parents[1] / "esp-emu/run.py")
runner = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(runner)


class RunnerTests(unittest.TestCase):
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
                output = root / "build/emu-01/binaries"
                output.mkdir(parents=True, exist_ok=True)
                for suffix in ("merged.bin", "elf"):
                    (output / f"04_trip_logger.ino.{suffix}").write_bytes(b"fixture")

            with patch.object(runner, "ROOT", root), \
                    patch.object(runner.subprocess, "check_output", return_value=b"{}"), \
                    patch.object(runner.subprocess, "run", side_effect=compile_fixture) as compile_call:
                runner.build(args, config)
                runner.build(args, config)
                self.assertEqual(compile_call.call_count, 1)
                (source / "04_trip_logger.ino").write_text("// changed fixture")
                runner.build(args, config)
                config["enrolled"] = True
                runner.build(args, config)
                self.assertEqual(compile_call.call_count, 3)


if __name__ == "__main__":
    unittest.main()
