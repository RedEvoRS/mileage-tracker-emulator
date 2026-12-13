"""Board register and transport regression tests; no emulator required."""

import importlib.util
import json
from pathlib import Path
import socket
import struct
import sys
import tempfile
import unittest


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "esp-emu"))
SPEC = importlib.util.spec_from_file_location(
    "board_sim", Path(__file__).resolve().parents[1] / "esp-emu" / "board_sim.py")
sim = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sim)


def read(device, reg, count=1):
    return device.transact(bytes((reg,)), count)


def write(device, reg, *values):
    return device.transact(bytes((reg, *values)))


class PowerTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.pmu = sim.AXP2101(self.events.append)

    def test_settings_and_measurements(self):
        for reg, value in ((0x90, 0x19), (0x95, 28), (0x64, 3), (0x18, 2), (0x30, 29)):
            write(self.pmu, reg, value)
            self.assertEqual(read(self.pmu, reg), bytes((value,)))
        self.assertEqual(read(self.pmu, 3), b"\x4a")
        self.assertEqual(int.from_bytes(read(self.pmu, 0x34, 2), "big"), 4050)
        self.pmu.die_c = 50
        raw = int.from_bytes(read(self.pmu, 0x3C, 2), "big")
        self.assertAlmostEqual(22 + (7274 - raw) / 20, 50)
        self.assertEqual(read(self.pmu, 0xA4), bytes((85,)))
        self.assertEqual(read(self.pmu, 1)[0] >> 5, 1)
        self.assertIn({"event": "charging", "on": True}, self.events)

    def test_irq_mask_w1c_and_vbus(self):
        self.pmu.set_usb(False)
        self.assertTrue(self.pmu.irq_level)  # latched but masked
        self.assertEqual(read(self.pmu, 0)[0] & 0x20, 0)
        self.assertEqual(read(self.pmu, 1)[0] & 8, 8)
        write(self.pmu, 0x41, 0xCC)
        self.assertFalse(self.pmu.irq_level)
        self.pmu.irq(1 << 11)
        write(self.pmu, 0x49, 0x40)
        self.assertEqual(read(self.pmu, 0x49), b"\x08")
        self.assertFalse(self.pmu.irq_level)
        write(self.pmu, 0x49, 8)
        self.assertTrue(self.pmu.irq_level)
        self.pmu.set_usb(True)
        self.assertEqual(read(self.pmu, 0)[0] & 0x28, 0x28)
        self.assertEqual(read(self.pmu, 1)[0] & 8, 0)
        self.assertEqual(read(self.pmu, 0x49), b"\x80")

    def test_shutdown_and_button_wake(self):
        board = sim.Board(emit=self.events.append)
        board.command("power short")
        self.assertEqual(read(board.pmu, 0x49)[0] & 8, 8)
        board.command("power long")
        self.assertEqual(read(board.pmu, 0x49)[0] & 4, 4)
        write(board.pmu, 0x10, 1)
        write(board.pmu, 0x10, 1)
        self.assertEqual(sum(e["event"] == "power_off" for e in self.events), 1)
        self.assertFalse(board.pmu.powered)
        board.command("power short")
        self.assertTrue(board.pmu.powered)
        self.assertIn({"event": "power_on", "reason": "power"}, self.events)
        self.assertEqual(read(board.pmu, 0x49), b"\0")
        self.assertEqual(read(board.pmu, 0x21), b"\2")  # software power-off source

    def test_power_off_source_survives_a_restart(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "board.json"
            board = sim.Board(state_path=path, emit=self.events.append)
            self.assertEqual(read(board.pmu, 0x21), b"\0")  # fresh board
            write(board.pmu, 0x10, 1)
            board.save()
            restored = sim.Board(state_path=path, emit=self.events.append)
            self.assertEqual(read(restored.pmu, 0x21), b"\2")
            write(restored.pmu, 0x21, 0)  # read-only on the real chip
            self.assertEqual(read(restored.pmu, 0x21), b"\2")

    def test_battery_threshold_irq(self):
        write(self.pmu, 0x40, 0xC0)
        self.pmu.set_percent(4)
        self.assertEqual(read(self.pmu, 0x48), b"\xc0")
        self.assertFalse(self.pmu.irq_level)


class RtcTests(unittest.TestCase):
    def test_calendar_set_tick_stop_and_reset(self):
        events = []
        board = sim.Board(emit=events.append)
        rtc = board.rtc
        self.assertEqual(read(rtc, 2)[0] & 0x80, 0x80)
        write(rtc, 2, 0x59, 0x59, 0x23, 0x28, 6, 0x02, 0x32)
        self.assertFalse(rtc.vl)
        self.assertEqual(events[-1]["event"], "rtc_set")
        board.tick(2 * sim.NS)
        self.assertEqual(read(rtc, 2, 7), bytes((1, 0, 0, 0x29, 0, 2, 0x32)))
        before = rtc.utc_ns
        board.tick(0, reset=True)
        board.tick(sim.NS)
        self.assertEqual(rtc.utc_ns, before + sim.NS)
        write(rtc, 0, 0x20)
        board.tick(9 * sim.NS)
        self.assertEqual(rtc.utc_ns, before + sim.NS)
        board.command("rtc lose-backup")
        self.assertEqual(read(rtc, 2)[0] & 0x80, 0x80)

    def test_older_event_does_not_double_count_time(self):
        board = sim.Board()
        before = board.rtc.utc_ns
        board.tick(20 * sim.NS)
        board.tick(10 * sim.NS)  # a GPIO event can describe an earlier transition
        board.tick(30 * sim.NS)
        self.assertEqual(board.rtc.utc_ns, before + 30 * sim.NS)

    def test_persistence_and_offline_elapsed(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "board.json"
            wall = [1000.0]
            board = sim.Board(path, wall_time=lambda: wall[0])
            write(board.rtc, 2, 0, 0, 0, 1, 4, 1, 0x26)
            board.connected()
            board.tick(5 * sim.NS)
            board.save()
            self.assertEqual(json.loads(path.read_text())["version"], 1)
            before = board.rtc.utc_ns
            wall[0] += 10
            restored = sim.Board(path, wall_time=lambda: wall[0])
            self.assertEqual(restored.rtc.utc_ns, before + 10 * sim.NS)
            self.assertFalse(restored.rtc.vl)
            restored.command("rtc lose-backup")
            self.assertTrue(sim.Board(path, wall_time=lambda: wall[0]).rtc.vl)

    def test_fresh_board_start_utc_sets_rtc_while_keeping_vl_flag(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "board.json"
            target = 1_767_225_447 * sim.NS  # 2025-12-31T23:57:27Z
            board = sim.Board(path, wall_time=lambda: 1000.0, start_utc_ns=target)
            self.assertEqual(board.rtc.utc_ns, target)
            self.assertTrue(board.rtc.vl)
            self.assertEqual(read(board.rtc, 2)[0] & 0x80, 0x80)  # VL bit still set
            self.assertEqual(read(board.rtc, 8)[0], 0x25)  # year 2025 in BCD
            board.save()
            # Existing state ignores start_utc_ns and keeps saved RTC time.
            restored = sim.Board(path, wall_time=lambda: 1005.0, start_utc_ns=target + 86400 * sim.NS)
            self.assertEqual(restored.rtc.utc_ns, target + 5 * sim.NS)


class SensorTests(unittest.TestCase):
    def test_real_bosch_compensation(self):
        sensor = sim.BME280()
        t1, t2, t3 = struct.unpack("<Hhh", read(sensor, 0x88, 6))
        self.assertEqual(read(sensor, 0xD0), b"\x60")
        for air_c in (-40, -10, 0, 25, 50, 85):
            sensor.air_c = air_c
            write(sensor, 0xF4, 0x21)
            raw = int.from_bytes(read(sensor, 0xFA, 3), "big") >> 4
            # Independent floating-point Bosch datasheet formula.
            v1 = (raw / 16384.0 - t1 / 1024.0) * t2
            v2 = (raw / 131072.0 - t1 / 8192.0) ** 2 * t3
            self.assertAlmostEqual((v1 + v2) / 5120.0, air_c, delta=0.5)
            self.assertNotEqual(raw, 0x80000)
        board = sim.Board()
        board.command("air fail")
        self.assertTrue(board.air.fail)
        board.command("air ok")
        self.assertFalse(board.air.fail)

    def test_die_fail_reads_raw_zero_and_survives_a_power_cut(self):
        board = sim.Board()
        board.command("die 12")
        board.command("die fail")
        self.assertEqual(read(board.pmu, 0x3C, 2), b"\x00\x00")  # 22 + 7274 / 20 = 385.7 C: implausible
        board.command("power cut")
        self.assertEqual(read(board.pmu, 0x3C, 2), b"\x00\x00")
        board.command("die ok")
        raw = int.from_bytes(read(board.pmu, 0x3C, 2), "big")
        self.assertAlmostEqual(22 + (7274 - raw) / 20, 12)


class TransportTests(unittest.TestCase):
    def test_fragmentation_bus_reply_nack_and_reset_retention(self):
        host, peer = socket.socketpair()
        self.addCleanup(host.close)
        self.addCleanup(peer.close)
        peer.settimeout(1)
        board = sim.Board()
        client = sim.Cosim(host, board)
        peer.recv(4096)  # registration
        client.accepted = True

        def deliver(payload, split=False):
            body = b"\x01\x00@" + payload
            frame = struct.pack("<I", len(body)) + body
            if split:
                peer.sendall(frame[:3])
                client.receive()
                peer.sendall(frame[3:])
            else:
                peer.sendall(frame)
            client.receive()

        request = sim.uint(1, 12) + sim.blob(2, sim.uint(1, 1) + sim.uint(2, 0x34) +
                                         sim.blob(3, b"\x03") + sim.uint(4, 1))
        deliver(sim.blob(7, request), split=True)
        response = peer.recv(4096)
        size = struct.unpack_from("<I", response)[0]
        reply = sim.decode(sim.decode(response[4:4 + size])[8])
        self.assertEqual((reply[1], reply[2], reply[3], reply[4]), (12, 1, b"\x4a", 1))
        write(board.pmu, 0x95, 28)
        deliver(sim.blob(9, b""))
        self.assertEqual(read(board.pmu, 0x95), bytes((28,)))
        board.air.fail = True
        request = sim.uint(1, 13) + sim.blob(2, sim.uint(2, 0x77) + sim.uint(4, 1))
        peer.recv(4096)  # IRQ re-drive after reset
        deliver(sim.blob(7, request))
        response = peer.recv(4096)
        reply = sim.decode(sim.decode(response[4:])[8])
        self.assertEqual(reply[2], 0)

    def test_bad_commands_and_protobuf(self):
        board = sim.Board()
        for command in ("air nan", "battery 101", "die inf", "usb maybe", "power", "air 25 extra"):
            with self.assertRaises(ValueError):
                board.command(command)
        for payload in (b"\x80", b"\x0a\x02\x01", b"\x00"):
            with self.assertRaises(ValueError):
                sim.decode(payload)

    def test_attach_bootstrap_and_shutdown_hold_en(self):
        class CaptureSocket:
            def __init__(self):
                self.messages = []

            def sendall(self, frame):
                self.messages.append(sim.decode(frame[4:]))

        sock = CaptureSocket()
        board = sim.Board(wall_time=lambda: 0)
        before = board.rtc.utc_ns
        client = sim.Cosim(sock, board)
        client.message({1: 800_000_000, 5: sim.uint(1, 1) + sim.uint(5, 1)})
        levels = [sim.decode(msg[34]).get(1, 0) for msg in sock.messages if 34 in msg]
        self.assertEqual(levels, [0, 1])
        # Attachment time before registration was already accounted as offline.
        self.assertEqual(board.rtc.utc_ns, before)
        request = sim.uint(1, 90) + sim.blob(2, sim.uint(1, 1) + sim.uint(2, 0x34) +
                                         sim.blob(3, b"\x10\x01"))
        client.message({1: sim.NS, 7: request})
        kinds = [next(field for field in msg if field != 1) for msg in sock.messages]
        self.assertEqual(kinds[-2:], [34, 8])  # hold EN before replying to shutdown
        self.assertTrue(client.en_held)

    def test_attach_while_powered_off_keeps_en_low(self):
        class CaptureSocket:
            def __init__(self):
                self.messages = []

            def sendall(self, frame):
                self.messages.append(sim.decode(frame[4:]))

        board = sim.Board(wall_time=lambda: 0)
        write(board.pmu, 0x10, 1)
        self.assertFalse(board.pmu.powered)
        sock = CaptureSocket()
        client = sim.Cosim(sock, board)
        client.message({1: 0, 5: sim.uint(1, 1) + sim.uint(5, 1)})
        levels = [sim.decode(msg[34]).get(1, 0) for msg in sock.messages if 34 in msg]
        self.assertEqual(levels, [0])
        self.assertTrue(client.en_held)

    def test_usb_left_in_does_not_wake_a_powered_off_board(self):
        events = []
        board = sim.Board(emit=events.append)
        self.assertTrue(board.pmu.usb)
        write(board.pmu, 0x10, 1)
        board.command("usb on")
        self.assertFalse(board.pmu.powered)
        board.command("usb off")
        board.command("usb on")
        self.assertTrue(board.pmu.powered)
        self.assertIn({"event": "power_on", "reason": "usb"}, events)

    def test_boot_released_before_en_and_on_reset(self):
        class CaptureSocket:
            def __init__(self):
                self.messages = []

            def sendall(self, frame):
                self.messages.append(sim.decode(frame[4:]))

        board, sock = sim.Board(), CaptureSocket()
        board.command("boot hold")
        client = sim.Cosim(sock, board)
        client.message({5: sim.uint(1, 1) + sim.uint(5, 1)})
        self.assertFalse(board.boot_held)
        first_en = next(i for i, msg in enumerate(sock.messages) if 34 in msg)
        drives = [sim.decode(msg[6]) for msg in sock.messages[:first_en] if 6 in msg]
        self.assertIn({1: 0, 2: 1}, drives)
        for reset in ({9: b""}, {35: sim.uint(1, 0)}):
            board.command("boot hold")
            client.drive_irq()
            self.assertFalse(client.boot_level)
            client.message(reset)
            self.assertFalse(board.boot_held)
            self.assertTrue(client.boot_level)
        board.command("boot hold")
        write(board.pmu, 0x10, 1)
        self.assertFalse(board.boot_held)
        with self.assertRaises(ValueError):
            board.command("boot hold")

    def test_shutdown_blanks_the_published_panel(self):
        with tempfile.TemporaryDirectory() as directory:
            board = sim.Board(Path(directory) / "board.json")
            board.oled.transact(bytes.fromhex("00a1c8af"))
            board.oled.transact(bytes.fromhex("00b01002"))
            board.oled.transact(bytes.fromhex("40ff"))
            board.publish()
            self.assertTrue(any(board.oled.pixels()))
            write(board.pmu, 0x10, 1)
            self.assertFalse(any(board.oled.pixels()))
            text = (Path(directory) / "oled.txt").read_text(encoding="utf-8")
            self.assertFalse(text.strip())

    def test_power_cut_resets_pmu_and_oled_while_keeping_rtc_and_environment(self):
        events = []
        with tempfile.TemporaryDirectory() as directory:
            board = sim.Board(Path(directory) / "board.json", emit=events.append, wall_time=lambda: 1000.0)
            board.command("battery 42")
            board.command("air 19")
            board.command("boot hold")
            write(board.rtc, 2, 0, 0, 12, 1, 4, 1, 0x26)
            rtc_before = board.rtc.utc_ns
            write(board.pmu, 0x95, 28)
            write(board.pmu, 0x10, 1)  # sets off_source = 2 and powered = False
            board.oled.transact(bytes.fromhex("00a1c8af"))
            board.oled.transact(bytes.fromhex("00b01002"))
            board.oled.transact(bytes.fromhex("40ff"))
            events.clear()

            board.command("power cut")

            self.assertTrue(board.pmu.powered)
            self.assertFalse(board.boot_held)
            self.assertEqual(read(board.pmu, 0x21), b"\0")
            self.assertEqual(read(board.pmu, 0x95), b"\0")
            self.assertEqual(board.pmu.percent, 42)
            self.assertEqual(board.air.air_c, 19)
            self.assertEqual(board.rtc.utc_ns, rtc_before)
            self.assertFalse(any(board.oled.pixels()))
            self.assertEqual(events, [])


if __name__ == "__main__":
    unittest.main()
