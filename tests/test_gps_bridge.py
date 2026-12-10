"""ctypes/clock checks on Windows and Linux; build a native library first."""
import importlib.util
import os
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("gps_sim", ROOT / "esp-emu/gps_sim.py")
gps = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gps)
POINTER = ROOT / "build/gps_model" / f"library-path-{sys.platform}.txt"
LIBRARY = os.environ.get("GPS_LIBRARY") or (POINTER.read_text().strip() if POINTER.exists() else "")
BASE = 1_800_000_000_000


def ubx(cls, identity, payload=b""):
    body = struct.pack("<BBH", cls, identity, len(payload)) + payload
    a = b = 0
    for byte in body:
        a = (a + byte) & 255
        b = (b + a) & 255
    return b"\xb5\x62" + body + bytes((a, b))


class ClockTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "world.json"
        self.route = Path(self.temp.name) / "synthetic.route"
        self.route.write_text("origin 0 0\npark 1\n")
        self.wall = BASE * 1_000_000

    def clock(self):
        return gps.WorldClock(self.path, self.route, lambda: self.wall)

    def test_reset_reanchors_without_rewinding_world_or_route(self):
        clock = self.clock()
        clock.tick(0)
        clock.tick(20_000_000_000)
        before = clock.utc_ns
        self.assertTrue(clock.tick(0, reset=True))
        self.assertEqual(clock.utc_ns, before)
        clock.tick(2_000_000_000)
        self.assertEqual(clock.now(), (2000, BASE + 22000))
        self.assertEqual(clock.route_start_ns, BASE * 1_000_000)

    def test_reopen_advances_only_host_downtime(self):
        clock = self.clock()
        clock.tick(9_000_000_000)
        clock.save()
        self.wall += 3_000_000_000
        restored = self.clock()
        self.assertEqual(restored.utc_ns, clock.utc_ns + 3_000_000_000)
        self.assertEqual(restored.route_start_ns, clock.route_start_ns)
        self.wall -= 100_000_000_000
        self.assertEqual(self.clock().utc_ns, restored.utc_ns)

    def test_new_route_restarts_route_time_but_keeps_world_time(self):
        clock = self.clock()
        clock.tick(5_000_000_000)
        clock.save()
        self.route.write_text("origin 0 0\npark 2\n")
        changed = self.clock()
        self.assertEqual(changed.route_start_ns, changed.utc_ns)
        self.assertEqual(changed.utc_ns, clock.utc_ns)

    def test_clock_claim_is_optional_for_normal_speed(self):
        sock = Mock()
        gps.CosimClock(sock, False)
        frame = sock.sendall.call_args.args[0][4:]
        self.assertNotIn(3, gps._decode_pb(gps._decode_pb(frame)[4]))
        gps.CosimClock(sock, True)
        frame = sock.sendall.call_args.args[0][4:]
        claim = gps._decode_pb(gps._decode_pb(frame)[4])[3]
        self.assertIn(23, gps._decode_pb(claim))


@unittest.skipUnless(LIBRARY and Path(LIBRARY).is_file(), "Build the native GPS shared library first")
class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.model = gps.GpsModel(LIBRARY, ROOT / "routes/short_hop.route", BASE)
        self.addCleanup(self.model.close)
        self.model.apply(0, BASE)

    def drain(self, start, end, utc_offset=BASE):
        stream = bytearray()
        for ms in range(start, end + 1, 25):
            while chunk := self.model.to_firmware(ms, utc_offset + ms):
                stream.extend(chunk)
        return bytes(stream)

    def test_route_metrics_checksums_and_pacing(self):
        self.assertGreater(self.model.lib.gps_distance_m(self.model.handle), 1000)
        self.assertLess(self.model.lib.gps_duration_ms(self.model.handle), 160000)
        self.assertGreater(self.model.lib.gps_next_byte_ms(self.model.handle), 0)
        self.assertEqual(len(self.model.to_firmware(25, BASE + 25)), 24)
        data = self.drain(50, 5000)
        for sentence in data.split(b"\r\n")[1:-1]:
            body, checksum = sentence[1:].split(b"*")
            value = 0
            for byte in body:
                value ^= byte
            self.assertEqual(value, int(checksum, 16))

    def test_valset_and_mon_rf_use_real_cpp_parser(self):
        self.drain(0, 5000)
        self.model.from_firmware(ubx(6, 0x8A, b"\x00\x01\x00\x00" + struct.pack("<IB", 0x20910007, 1)), 5000, BASE + 5000)
        self.model.from_firmware(ubx(10, 0x38), 5000, BASE + 5000)
        stream = self.drain(5025, 10000)
        self.assertIn(ubx(5, 1, b"\x06\x8a"), stream)
        self.assertIn(b"\xb5\x62\x0a\x38", stream)
        self.assertIn(b"\xb5\x62\x01\x07", stream)

    def test_rebase_preserves_configuration_and_hot_fix(self):
        self.model.from_firmware(ubx(6, 0x8A, b"\x00\x01\x00\x00" + struct.pack("<IB", 0x20910007, 1)), 0, BASE)
        self.drain(0, 20000)
        self.model.rebase(0, BASE + 20000)
        stream = self.drain(0, 1500, BASE + 20000)
        self.assertNotIn(b"$GNTXT", stream)
        self.assertIn(b"\xb5\x62\x01\x07", stream)
        self.assertIn(b",A,", stream)

    def test_parked_fixes_continue_well_beyond_route_end(self):
        end = self.model.lib.gps_duration_ms(self.model.handle)
        self.drain(0, end + 2000)
        stream = self.drain(end + 2025, end + 330000)
        self.assertGreater(stream.count(b"$GNRMC"), 300)
        self.assertIn(b",A,", stream)

    def test_route_parse_error_is_an_exception_not_a_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.route"
            bad.write_text("not a route\n")
            with self.assertRaises(RuntimeError):
                gps.GpsModel(LIBRARY, bad, BASE)

    def test_zero_timestamp_waiting_frame_is_granted_and_bytes_keep_flowing(self):
        with tempfile.TemporaryDirectory() as tmp:
            args = Mock(world_state=Path(tmp) / "world.json", route=ROOT / "routes/quick_trip.route",
                        library=LIBRARY, host="127.0.0.1", port=1, cosim="127.0.0.1:2",
                        connect_timeout=1, fast=True, quantum_ms=25)
            clock, uart, cosim = Mock(), Mock(), Mock()
            clock.recv_frame.side_effect = [
                ("", gps._ld(41, b"")),
                ("", gps._field(1, gps._varint(25_000_000)) + gps._ld(41, b"")),
                (None, None),
            ]
            with patch.object(gps, "CosimClock", return_value=clock), \
                    patch.object(gps, "connect_with_retry", side_effect=[uart, cosim]), \
                    patch.object(gps.select, "select", return_value=([], [], [])):
                gps.serve(args)
            self.assertEqual(clock.grant.call_count, 2)
            self.assertGreater(len(uart.sendall.call_args.args[0]), 0)


if __name__ == "__main__":
    unittest.main()
