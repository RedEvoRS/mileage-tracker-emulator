"""ctypes/clock checks on Windows and Linux; builds the native library if the sources changed."""
import importlib.util
import os
from pathlib import Path
import signal
import socket
import re
import struct
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("gps_sim", ROOT / "esp-emu/gps_sim.py")
gps = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gps)


def current_library():
    """The library for the current C++ sources: (path, "") or ("", why there is none)."""
    if path := os.environ.get("GPS_LIBRARY"):
        return path, "" if Path(path).is_file() else f"GPS_LIBRARY is not a file: {path}"
    try:
        return str(gps.build_library()), ""  # named after the sources' hash, so it only compiles after a change
    except RuntimeError as exc:
        return "", str(exc)


LIBRARY, NO_LIBRARY = current_library()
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

    def clock(self, **options):
        return gps.WorldClock(self.path, self.route, lambda: self.wall, **options)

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

    def test_time_before_the_startup_reset_is_left_out(self):
        for attached_ns, before_reset_ns in ((0, 38_000_000), (2_000_000, 10_000_000), (7_000_000, 1_050_000_000)):
            with self.subTest(before_reset_ns=before_reset_ns):
                self.path.unlink(missing_ok=True)
                clock = self.clock(board_sim=True)
                clock.tick(attached_ns)
                clock.tick(before_reset_ns)
                self.assertTrue(clock.tick(0, reset=True))
                self.assertEqual(clock.now(), (0, BASE))
                clock.tick(500_000_000)
                clock.tick(3_000_000, reset=True)  # a second early reset is the firmware's own
                self.assertEqual(clock.now(), (3, BASE + 503))

    def test_a_startup_reset_before_any_time_has_passed_counts_too(self):
        clock = self.clock(board_sim=True)
        clock.tick(0, reset=True)
        clock.tick(500_000_000)
        clock.tick(0, reset=True)  # the firmware's own
        self.assertEqual(clock.now(), (0, BASE + 500))

    def test_a_startup_reset_seen_in_two_steps_leaves_out_both(self):
        clock = self.clock(board_sim=True)
        clock.tick(2_000_000)
        self.assertFalse(clock.tick(38_000_000, held=True))
        clock.tick(50_000_000)
        self.assertTrue(clock.tick(0, reset=True))
        self.assertEqual(clock.now(), (0, BASE))

    def test_a_board_that_starts_powered_off_leaves_out_only_the_time_before_it_is_held(self):
        clock = self.clock(board_sim=True)
        clock.starts_off = True
        clock.tick(2_000_000)
        self.assertTrue(clock.tick(38_000_000, held=True))
        self.assertEqual(clock.now(), (38, BASE))
        clock.tick(60_038_000_000)
        self.assertTrue(clock.tick(0, reset=True))  # powered on a minute later
        self.assertEqual(clock.now(), (0, BASE + 60_000))
        self.assertFalse(clock.tick(500_000_000, held=True))  # a later power-off is just time

    def test_without_the_board_simulator_an_early_reset_is_the_firmwares(self):
        clock = self.clock()
        clock.tick(0)
        clock.tick(500_000_000)
        self.assertTrue(clock.tick(0, reset=True))
        self.assertEqual(clock.now(), (0, BASE + 500))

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

    def test_fresh_and_changed_routes_start_on_a_whole_second(self):
        # Fixes come on whole UTC seconds, so any other start would move them along the road (#67).
        self.wall += 637_123_456
        clock = self.clock()
        self.assertEqual((clock.utc_ns, clock.route_start_ns), (BASE * 1_000_000, BASE * 1_000_000))
        clock.tick(5_250_000_000)
        clock.save()
        self.route.write_text("origin 0 0\npark 2\n")
        changed = self.clock()
        self.assertEqual(changed.utc_ns, clock.utc_ns)
        self.assertEqual(changed.route_start_ns, (BASE + 5000) * 1_000_000)

    def test_start_utc_initializes_fresh_clock_and_refuses_existing_state(self):
        target = 1_767_225_447_000_000_000  # 2025-12-31T23:57:27Z
        clock = gps.WorldClock(self.path, self.route, lambda: self.wall, start_utc_ns=target)
        self.assertEqual((clock.utc_ns, clock.route_start_ns), (target, target))
        clock.tick(4_000_000_000)
        clock.save()
        with self.assertRaisesRegex(ValueError, "already exists"):
            gps.WorldClock(self.path, self.route, lambda: self.wall, start_utc_ns=target)
        self.wall += 2_000_000_000
        resumed = self.clock()
        self.assertEqual(resumed.utc_ns, target + 6_000_000_000)
        self.assertEqual(resumed.route_start_ns, target)

    def test_clock_claim_is_optional_for_normal_speed(self):
        sock = Mock()
        gps.CosimClock(sock, False)
        frame = sock.sendall.call_args.args[0][4:]
        self.assertNotIn(3, gps._decode_pb(gps._decode_pb(frame)[4]))
        gps.CosimClock(sock, True)
        frame = sock.sendall.call_args.args[0][4:]
        claim = gps._decode_pb(gps._decode_pb(frame)[4])[3]
        self.assertIn(23, gps._decode_pb(claim))

    def test_apply_command_updates_settings_and_rejects_invalid_input(self):
        model = Mock(settings=dict(powered=True, antenna=True, sky=True, ack=0, fix_ms=2000, cold_fix_ms=33000))
        gps.apply_command(model, "sky off", (100, BASE))
        self.assertFalse(model.settings["sky"])
        gps.apply_command(model, "antenna off", (200, BASE))
        self.assertFalse(model.settings["antenna"])
        gps.apply_command(model, "ack off", (300, BASE))
        self.assertEqual(model.settings["ack"], 2)
        gps.apply_command(model, "ack on", (400, BASE))
        self.assertEqual(model.settings["ack"], 0)
        gps.apply_command(model, "SKY ON", (500, BASE))
        self.assertTrue(model.settings["sky"])
        gps.apply_command(model, "sky weak", (520, BASE))
        self.assertEqual(model.settings["sky"], 2)
        gps.apply_command(model, "SKY WORST", (540, BASE))
        self.assertEqual(model.settings["sky"], 3)
        gps.apply_command(model, "sky urban", (540, BASE))
        self.assertEqual(model.settings["sky"], 4)
        gps.apply_command(model, "sky route", (560, BASE))
        self.assertEqual(model.settings["sky"], 5)
        self.assertEqual(model.apply.call_count, 9)
        for bad in ("", "sky", "sky maybe", "power off", "ack nak", "sky on extra", "antenna weak"):
            with self.assertRaises(ValueError):
                gps.apply_command(model, bad, (600, BASE))

    def test_control_socket_replies_and_applies_to_model(self):
        model = Mock(settings=dict(powered=True, antenna=True, sky=True, ack=0, fix_ms=2000, cold_fix_ms=33000))
        world = Mock()
        world.now.return_value = (1000, BASE)
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.setblocking(False)
        self.addCleanup(listener.close)
        port = listener.getsockname()[1]
        peers = {}
        replies = []

        def client():
            with socket.create_connection(("127.0.0.1", port), timeout=2) as sock:
                sock.sendall(b"antenna off\nbad cmd\nack off\n")
                reader = sock.makefile()
                for _ in range(3):
                    replies.append(reader.readline().strip())

        thread = threading.Thread(target=client)
        thread.start()
        for _ in range(50):
            gps.service_control(listener, peers, model, world, timeout=0.05)
            if len(replies) == 3:
                break
        thread.join(timeout=2)
        for peer in list(peers):
            peer.close()
        self.assertEqual(replies[0], "ok")
        self.assertTrue(replies[1].startswith("error "))
        self.assertEqual(replies[2], "ok")
        self.assertFalse(model.settings["antenna"])
        self.assertEqual(model.settings["ack"], 2)


class BackupStateFileTests(unittest.TestCase):
    def test_round_trip_missing_and_bad_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "board" / "gps_backup.json"
            self.assertFalse(gps.load_backup_lost(path))  # no file: the backup kept its time
            gps.save_backup_lost(path, True)
            self.assertTrue(gps.load_backup_lost(path))
            gps.save_backup_lost(path, False)
            self.assertFalse(gps.load_backup_lost(path))
            self.assertEqual(sorted(p.name for p in path.parent.iterdir()), ["gps_backup.json"])
            for bad in ('{"version": 2, "lost": true}', '{"version": 1, "lost": "yes"}', '{"version": 1}', "[]"):
                path.write_text(bad, encoding="utf-8")
                with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "Unsupported GPS backup state"):
                    gps.load_backup_lost(path)

    def test_backup_lose_command_reaches_the_model(self):
        model = Mock(settings=dict(powered=True, antenna=True, sky=True, ack=0, fix_ms=2000, cold_fix_ms=33000))
        gps.apply_command(model, "backup lose", (1000, BASE))
        model.lose_backup.assert_called_once_with()
        model.apply.assert_not_called()  # takes effect at the next receiver power-on
        for bad in ("backup keep", "backup", "backup lose now"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "backup lose"):
                gps.apply_command(model, bad, (1000, BASE))


@unittest.skipIf(NO_LIBRARY, NO_LIBRARY)
class ColdStartTests(unittest.TestCase):
    def seconds_to_fix(self, backup_path, **settings):
        """Start a model the way gps_sim does after a power cut, and count to the fix that restores the backup."""
        model = gps.GpsModel(LIBRARY, ROOT / "routes/short_hop.route", BASE, backup_path)
        try:
            model.settings.update(settings)
            model.apply(0, BASE)
            for second in range(1, 61):
                while model.to_firmware(second * 1000, BASE + second * 1000):
                    pass
                if not model.backup_lost():
                    model.sync_backup()
                    return second
            return None
        finally:
            model.close()

    def test_a_lost_backup_makes_the_next_power_on_a_cold_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "gps_backup.json"
            gps.save_backup_lost(path, True)
            self.assertIsNone(self.seconds_to_fix(path, sky=gps.SKY_MODES["off"]))
            self.assertEqual(self.seconds_to_fix(path), 33)  # still cold: there was no fix
            self.assertFalse(gps.load_backup_lost(path))
            gps.save_backup_lost(path, True)
            self.assertEqual(self.seconds_to_fix(path, cold_fix_ms=5000), 5)

    def first_fix(self, model, start_ms, utc_offset, end=60000):
        """Whole seconds from BASE to the first valid RMC, by the time in it."""
        stream = b""
        for ms in range(start_ms, end + 1, 25):
            while chunk := model.to_firmware(ms, utc_offset + ms):
                stream += chunk
            if found := re.search(rb"RMC,(\d\d)(\d\d)(\d\d)\.\d+,A,", stream):
                hours, minutes, seconds = map(int, found.groups())
                return hours * 3600 + minutes * 60 + seconds - BASE // 1000 % 86400
        return None

    def test_only_time_with_reception_counts_toward_the_first_fix(self):
        with tempfile.TemporaryDirectory() as tmp:
            for lost, expected in ((False, 12), (True, 43)):
                path = Path(tmp) / f"{lost}.json"
                gps.save_backup_lost(path, lost)
                for text, seconds in (("sky off\npark 10\nsky on\npark 80\n", expected),
                                      # Half a second at a time, between the fixes' whole seconds.
                                      ("sky off\npark 9.5\nsky on\npark 0.5\nsky off\npark 0.5\nsky on\npark 80\n", expected)):
                    route = Path(tmp) / "sky.route"
                    route.write_text("origin 45 -93 260\n" + text, encoding="utf-8")
                    model = gps.GpsModel(LIBRARY, route, BASE, path)
                    try:
                        model.settings["sky"] = gps.SKY_MODES["route"]
                        model.apply(0, BASE)
                        with self.subTest(lost=lost, route=text):
                            self.assertEqual(self.first_fix(model, 0, BASE), seconds)
                    finally:
                        model.close()

    def test_an_antenna_connected_between_fixes_counts_from_then(self):
        model = gps.GpsModel(LIBRARY, ROOT / "routes/short_hop.route", BASE)
        self.addCleanup(model.close)
        model.settings["antenna"] = False
        model.apply(0, BASE)
        self.assertIsNone(self.first_fix(model, 0, BASE, end=5400))
        model.settings["antenna"] = True
        model.apply(5400, BASE + 5400)
        self.assertEqual(self.first_fix(model, 5401, BASE), 8)  # 7.4 s, so the next whole second

    def test_the_startup_reset_does_not_move_the_first_fix(self):
        with tempfile.TemporaryDirectory() as tmp:
            for lost, expected in ((False, 3), (True, 34)):
                path = Path(tmp) / f"{lost}.json"
                for fraction in (20, 990):  # the second start has a fix due before the later reset
                    for reset_ms in (0, 2, 38):
                        gps.save_backup_lost(path, lost)
                        start = BASE + fraction
                        model = gps.GpsModel(LIBRARY, ROOT / "routes/short_hop.route", start, path)
                        try:
                            model.apply(0, start)
                            model.to_firmware(reset_ms, start + reset_ms)
                            model.rebase(0, start)
                            with self.subTest(lost=lost, fraction=fraction, reset_ms=reset_ms):
                                self.assertEqual(self.first_fix(model, 0, start), expected)
                        finally:
                            model.close()

    def test_a_fix_before_the_startup_reset_does_not_restore_the_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "gps_backup.json"
            gps.save_backup_lost(path, True)
            start = BASE + 990
            model = gps.GpsModel(LIBRARY, ROOT / "routes/short_hop.route", start, path)
            self.addCleanup(model.close)
            model.settings["cold_fix_ms"] = 0
            model.apply(0, start)
            model.to_firmware(38, start + 38)
            self.assertFalse(model.backup_lost())  # a fix came 10 ms in
            model.rebase(0, start)
            self.assertTrue(model.backup_lost())


@unittest.skipIf(NO_LIBRARY, NO_LIBRARY)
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

    def test_route_sky_applies_by_default_and_a_command_overrides_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sky.route"
            path.write_text("origin 45 -93\npark 10\nsky off\npark 10\nsky weak\npark 1\n")
            model = gps.GpsModel(LIBRARY, path, BASE)
            self.addCleanup(model.close)
            model.apply(0, BASE)
            at = {ms: model.sky_now(BASE + ms) for ms in (0, 9999, 10000, 20000, 90000)}
            self.assertEqual(at, {0: "on", 9999: "on", 10000: "off", 20000: "weak", 90000: "weak"})
            gps.apply_command(model, "sky urban", (100, BASE + 100))
            self.assertEqual(model.sky_now(BASE + 10000), "urban")
            gps.apply_command(model, "sky route", (200, BASE + 200))
            self.assertEqual(model.sky_now(BASE + 10000), "off")

    def test_seed_changes_the_noise_and_nothing_else(self):
        def stream(seed):
            model = gps.GpsModel(LIBRARY, ROOT / "routes/short_hop.route", BASE, seed=seed)
            self.addCleanup(model.close)
            model.settings["sky"] = gps.SKY_MODES["worst"]
            model.apply(0, BASE)
            out = bytearray()
            for ms in range(0, 20001, 25):
                while chunk := model.to_firmware(ms, BASE + ms):
                    out.extend(chunk)
            return bytes(out)
        first = stream(0)
        self.assertEqual(first, stream(0))
        self.assertNotEqual(first, stream(1))
        self.assertNotEqual(first, stream(gps.MAX_SEED))
        self.assertEqual(first.count(b"$GNRMC"), stream(1).count(b"$GNRMC"))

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

    def rmc_times(self, stream):
        # Whole sentences only: pacing can cut the last one off at the end of a drain.
        times = [line.split(b",")[1] for line in stream.split(b"\r\n")[:-1] if line.startswith(b"$GNRMC,")]
        self.assertTrue(times)
        return times

    def test_backup_loss_survives_a_new_process_until_a_fix(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "gps_backup.json"
            first = gps.GpsModel(LIBRARY, ROOT / "routes/short_hop.route", BASE, path)
            self.addCleanup(first.close)
            first.settings["sky"] = 0
            first.apply(0, BASE)
            self.assertTrue(all(self.rmc_times(self.drain_model(first, 0, 3000))))  # backup kept: UTC, no fix
            self.assertFalse(path.exists())
            gps.apply_command(first, "backup lose", (3000, BASE + 3000))
            self.assertTrue(gps.load_backup_lost(path))
            self.assertTrue(all(self.rmc_times(self.drain_model(first, 3025, 6000))))  # still powered: still UTC
            first.close()

            # The runner starts a new gps_sim after `power cut`: no UTC with no sky, however long.
            second = gps.GpsModel(LIBRARY, ROOT / "routes/short_hop.route", BASE, path)
            self.addCleanup(second.close)
            self.assertTrue(second.backup_lost())
            second.settings["sky"] = 0
            second.apply(0, BASE + 10000)
            times = self.rmc_times(self.drain_model(second, 0, 6000, BASE + 10000))
            self.assertGreaterEqual(len(times), 5)
            self.assertEqual(set(times), {b""})
            second.sync_backup()
            self.assertTrue(gps.load_backup_lost(path))
            second.settings["sky"] = 1
            second.apply(6000, BASE + 16000)
            stream = self.drain_model(second, 6025, 40000, BASE + 10000)  # a cold start takes 33 s
            self.assertIn(b",A,", stream)
            self.assertFalse(second.backup_lost())
            second.sync_backup()
            self.assertFalse(gps.load_backup_lost(path))
            second.close()

            third = gps.GpsModel(LIBRARY, ROOT / "routes/short_hop.route", BASE, path)
            self.addCleanup(third.close)
            third.settings["sky"] = 0
            third.apply(0, BASE + 20000)
            self.assertTrue(all(self.rmc_times(self.drain_model(third, 0, 3000, BASE + 20000))))

    def drain_model(self, model, start, end, utc_offset=BASE):
        stream = bytearray()
        for ms in range(start, end + 1, 25):
            while chunk := model.to_firmware(ms, utc_offset + ms):
                stream.extend(chunk)
        return bytes(stream)

    def test_route_parse_error_is_an_exception_not_a_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.route"
            bad.write_text("not a route\n")
            with self.assertRaises(RuntimeError):
                gps.GpsModel(LIBRARY, bad, BASE)

    def test_status_shows_the_override_before_the_emulator_connects(self):
        models, seen, real = [], [], gps.GpsModel

        def connect(*_):
            seen.append(models[0].sky_now(BASE))
            raise RuntimeError("not there yet")

        with tempfile.TemporaryDirectory() as tmp:
            args = Mock(world_state=Path(tmp) / "world.json", route=ROOT / "routes/quick_trip.route",
                        library=LIBRARY, cosim="127.0.0.1:2", sky="worst", seed=0)
            with patch.object(gps, "GpsModel", side_effect=lambda *a: models.append(real(*a)) or models[0]), \
                    patch.object(gps, "connect_with_retry", side_effect=connect), \
                    self.assertRaisesRegex(RuntimeError, "not there yet"):
                gps.serve(args)
        self.assertEqual(seen, ["worst"])

    def test_initial_fault_flags_apply_and_control_changes_live_output(self):
        self.model.settings.update(sky=False, antenna=False, ack=2)
        self.model.apply(0, BASE)
        self.model.from_firmware(ubx(6, 0x8A, b"\x00\x01\x00\x00" + struct.pack("<IB", 0x20910007, 1)), 100, BASE + 100)
        self.model.from_firmware(ubx(10, 0x38), 100, BASE + 100)
        stream = self.drain(125, 5000)
        self.assertNotIn(ubx(5, 1, b"\x06\x8a"), stream)
        self.assertIn(b",V,", stream)
        mon = stream[stream.index(b"\xb5\x62\x0a\x38"):]
        self.assertEqual(mon[6 + 4 + 2], 4)  # antStatus=OPEN
        gps.apply_command(self.model, "antenna on", (5000, BASE + 5000))
        gps.apply_command(self.model, "sky on", (5000, BASE + 5000))
        gps.apply_command(self.model, "ack on", (5000, BASE + 5000))
        self.model.from_firmware(ubx(6, 0x8A, b"\x00\x01\x00\x00" + struct.pack("<IB", 0x20910007, 1)), 5025, BASE + 5025)
        recovered = self.drain(5050, 9000)
        self.assertIn(ubx(5, 1, b"\x06\x8a"), recovered)
        self.assertIn(b",A,", recovered)
        t = 9000
        for mode in ("weak", "worst", "urban"):
            gps.apply_command(self.model, f"sky {mode}", (t, BASE + t))
            degraded = self.drain(t + 25, t + 4000)
            self.assertIn(b",A,", degraded)
            self.assertIn(b"\xb5\x62\x01\x07", degraded)
            t += 4000
        self.model.settings["sky"] = 99
        with self.assertRaisesRegex(RuntimeError, "Invalid GPS sky mode"):
            self.model.apply(t, BASE + t)


class ShutdownTests(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "delivers SIGINT to this process; POSIX only")
    def test_late_sigint_does_not_cut_short_shutdown(self):
        # The runner stops ESP-EMU, then sends the GPS helper SIGINT. If that
        # lands while the helper is already shutting down, the world clock
        # must still be saved and the final line (used to time power cuts)
        # must still print.
        self.addCleanup(signal.signal, signal.SIGINT, signal.getsignal(signal.SIGINT))
        world = Mock(utc_ns=BASE * 1_000_000)
        world.save.side_effect = lambda: os.kill(os.getpid(), signal.SIGINT)
        model, sock = Mock(), Mock()
        try:
            with patch("builtins.print") as fake_print:
                gps.shutdown(world, model, (sock, None), 123)
        except KeyboardInterrupt:
            self.fail("a late SIGINT interrupted the GPS helper's shutdown")
        world.save.assert_called_once_with()
        model.close.assert_called_once_with()
        sock.close.assert_called_once_with()
        self.assertTrue(fake_print.call_args.args[0].startswith("GPS stopped: sent=123 B; world UTC="))


if __name__ == "__main__":
    unittest.main()
