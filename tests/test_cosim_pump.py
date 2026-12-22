"""The compiled co-simulation pump against the plain model; Linux or macOS."""
import argparse
import contextlib
import ctypes as ct
import io
import os
import random
from pathlib import Path
import signal
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "esp-emu"))
import board_sim  # noqa: E402
import cosim_pump  # noqa: E402
import gps_sim as gps  # noqa: E402

try:
    LIBRARY, NO_LIBRARY = os.environ.get("GPS_LIBRARY") or str(gps.build_library()), ""
except RuntimeError as exc:
    LIBRARY, NO_LIBRARY = "", str(exc)
MS = 1_000_000
BASE = 1_800_000_000_000 * MS + 345_678  # so the emulated and world clocks round differently
FOREVER = 2**62


def ubx(cls, identity, payload=b""):
    body = struct.pack("<BBH", cls, identity, len(payload)) + payload
    a = b = 0
    for byte in body:
        a = (a + byte) & 255
        b = (b + a) & 255
    return b"\xb5\x62" + body + bytes((a, b))


def frame(payload, topic=b"SIM/EVENT"):
    body = struct.pack("<H", len(topic)) + topic + payload
    return struct.pack("<I", len(body)) + body


def at(ns):
    return gps._field(1, gps._varint(ns)) if ns else b""  # ESP-EMU leaves out a zero time


def clock(ns):
    return frame(at(ns), b"SIM/CLOCK")


def waiting(ns):
    return frame(at(ns) + gps._ld(41, b""))


MARK = frame(gps._field(2, gps._varint(7)))  # not a time, so the pump hands it over
NAV_PVT_ON = ubx(6, 0x8A, b"\x00\x01\x00\x00" + struct.pack("<IB", 0x20910007, 1))
MON_RF_POLL = ubx(10, 0x38)


@unittest.skipIf(os.name == "nt", "ESP-EMU and the pump are POSIX only")
@unittest.skipUnless(LIBRARY, NO_LIBRARY)
class PumpCase(unittest.TestCase):
    def pair(self):
        ends = socket.socketpair()
        for end in ends:
            self.addCleanup(end.close)
            end.settimeout(5)  # so a full buffer is an error, not a hang
        return ends

    def pump(self):
        pump = cosim_pump.Pump(LIBRARY)
        self.addCleanup(pump.close)
        return pump


class FrameTests(PumpCase):
    def setUp(self):
        self.cosim, self.emu = self.pair()
        self.p = self.pump()

    def test_clock_is_skipped_and_other_frames_are_handed_over(self):
        self.emu.sendall(clock(0) + clock(5 * MS) + clock(300 * MS) + waiting(301 * MS) + MARK + clock(302 * MS))
        self.assertEqual(self.p.wait(self.cosim, [], 1000), cosim_pump.FRAME)
        self.assertEqual(self.p.view.sim_ns, 300 * MS)
        self.assertEqual(gps._decode_pb(self.p.message()), {1: 301 * MS, 41: b""})
        self.assertEqual(self.p.wait(self.cosim, [], 1000), cosim_pump.FRAME)
        self.assertEqual(gps._decode_pb(self.p.message()), {2: 7})
        self.assertEqual(self.p.wait(self.cosim, [], 10), cosim_pump.IDLE)
        self.assertEqual(self.p.view.sim_ns, 302 * MS)

    def test_frames_split_anywhere_and_larger_than_the_buffer(self):
        large = frame(gps._ld(7, bytes(200_000)))
        stream = clock(MS) + MARK + large + clock(2 * MS)
        sender = threading.Thread(target=lambda: [self.emu.sendall(stream[i:i + 7]) for i in range(0, 70, 7)]
                                  + [self.emu.sendall(stream[70:])])
        sender.start()
        self.assertEqual(self.p.wait(self.cosim, [], 5000), cosim_pump.FRAME)
        self.assertEqual(self.p.view.sim_ns, MS)
        self.assertEqual(self.p.wait(self.cosim, [], 5000), cosim_pump.FRAME)
        self.assertEqual(len(gps._decode_pb(self.p.message())[7]), 200_000)
        sender.join()
        self.assertEqual(self.p.wait(self.cosim, [], 20), cosim_pump.IDLE)
        self.assertEqual(self.p.view.sim_ns, 2 * MS)

    def test_caller_sockets_are_served_before_later_time(self):
        mine, other = self.pair()
        other.sendall(b"x")
        self.emu.sendall(clock(9 * MS))
        self.assertEqual(self.p.wait(self.cosim, [mine], 1000), cosim_pump.OTHER)
        self.assertEqual(self.p.view.sim_ns, 0)
        mine.recv(1)
        self.assertEqual(self.p.wait(self.cosim, [mine], 10), cosim_pump.IDLE)
        self.assertEqual(self.p.view.sim_ns, 9 * MS)

    def test_close_after_the_last_frames(self):
        self.emu.sendall(clock(4 * MS))
        self.emu.close()
        self.assertEqual(self.p.wait(self.cosim, [], 1000), cosim_pump.CLOSED)
        self.assertEqual(self.p.view.sim_ns, 4 * MS)

    def test_only_a_reset_rewinds_the_time(self):
        self.emu.sendall(clock(700 * MS) + clock(600 * MS))
        self.assertEqual(self.p.wait(self.cosim, [], 10), cosim_pump.IDLE)
        self.assertEqual(self.p.view.sim_ns, 700 * MS)

    def test_an_aborted_connection_is_an_error_not_an_orderly_close(self):
        with socket.create_server(("127.0.0.1", 0)) as server:
            mine = socket.create_connection(server.getsockname())
            other = server.accept()[0]
        self.addCleanup(mine.close)
        other.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        other.close()  # with linger 0 this sends a reset
        with self.assertRaises(ConnectionResetError):
            self.p.wait(mine, [], 1000)

    def test_bad_frames_are_errors(self):
        for bad, message in ((struct.pack("<I", 1) + b"x", "frame size"),
                             (struct.pack("<I", 262145), "frame size"),
                             (struct.pack("<IH", 2, 9), "topic length"),
                             (frame(b"\x08\xff", b"SIM/CLOCK"), "truncated protobuf")):
            cosim, emu = self.pair()
            emu.sendall(bad)
            with self.assertRaisesRegex(RuntimeError, message):
                self.pump().wait(cosim, [], 100)

    def test_signal_returns_to_python_at_once(self):
        old = signal.signal(signal.SIGALRM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt))
        self.addCleanup(signal.signal, signal.SIGALRM, old)
        signal.setitimer(signal.ITIMER_REAL, 0.05)
        started = time.monotonic()
        with self.assertRaises(KeyboardInterrupt):
            self.p.wait(self.cosim, [], 5000)
        self.assertLess(time.monotonic() - started, 2.5)


class GpsPumpTests(PumpCase):
    def model(self, sky, route=ROOT / "routes/short_hop.route"):
        model = gps.GpsModel(LIBRARY, route, BASE // MS)
        self.addCleanup(model.close)
        model.settings["sky"] = gps.SKY_MODES[sky]
        model.apply(0, BASE // MS)
        return model

    def test_uart_bytes_and_their_times_match_the_model_called_every_millisecond(self):
        for sky in gps.SKY_MODES:
            with self.subTest(sky=sky):
                plain, pumped, pump = self.model(sky), self.model(sky), self.pump()
                (cosim, emu), (uart, chip) = self.pair(), self.pair()
                utc, sent, total = ct.c_int64(BASE), ct.c_uint64(0), 0
                for ms in range(1, 12_001):
                    ns = ms * MS + ms * 137 % MS  # ESP-EMU's broadcasts aren't on exact milliseconds
                    now = (ns // MS, (BASE + ns) // MS)
                    sends = {700: NAV_PVT_ON, 3000: MON_RF_POLL, 3001: MON_RF_POLL[:5], 4009: MON_RF_POLL[5:],
                             7995: MON_RF_POLL}.get(ms)
                    if sends:
                        chip.sendall(sends)
                        plain.from_firmware(sends, *now)
                    if ms == 6000:  # a command between two pump calls
                        for model in (plain, pumped):
                            model.settings["antenna"] = False
                            model.apply(ns // MS, (BASE + ns) // MS)
                    emu.sendall(clock(ns) + MARK)
                    stop = pump.gps(pumped.handle, cosim, uart, [], 1000, None, FOREVER, utc, sent)
                    self.assertEqual((stop, pump.view.sim_ns, utc.value), (cosim_pump.FRAME, ns, BASE + ns))
                    expected = b""
                    while chunk := plain.to_firmware(*now):
                        expected += chunk
                    total += len(expected)
                    self.assertEqual(sent.value, total, f"at {ms} ms")
                    if expected:
                        self.assertEqual(chip.recv(65536), expected, f"at {ms} ms")
                self.assertGreater(total, 1000)

    def test_many_uneven_broadcasts_in_one_call_match_the_model_called_at_each(self):
        for seed in range(12):
            with self.subTest(seed=seed):
                rng = random.Random(seed)
                plain, pumped, pump = self.model("weak"), self.model("weak"), self.pump()
                (cosim, emu), (uart, chip) = self.pair(), self.pair()
                offset = rng.randrange(MS)  # UTC and the chip's clock pass a millisecond at different moments
                utc, sent = ct.c_int64(BASE + offset), ct.c_uint64(0)
                expected = received = b""
                for start in range(1, 5000, 25):
                    times = [ms * MS + rng.randrange(MS) for ms in range(start, start + 25)]
                    for ns in times:
                        while chunk := plain.to_firmware(ns // MS, (BASE + offset + ns) // MS):
                            expected += chunk
                    emu.sendall(b"".join(map(clock, times)) + MARK)
                    self.assertEqual(pump.gps(pumped.handle, cosim, uart, [], 1000, None, FOREVER, utc, sent),
                                     cosim_pump.FRAME)
                    while len(received) < sent.value:
                        received += chip.recv(65536)
                    self.assertEqual(received, expected, f"at {start + 24} ms")
                self.assertGreater(len(expected), 500)

    def test_a_reset_keeps_the_receivers_time_to_fix(self):
        plain, pumped, pump = self.model("on"), self.model("on"), self.pump()
        (cosim, emu), (uart, chip) = self.pair(), self.pair()
        utc, sent, total = ct.c_int64(BASE), ct.c_uint64(0), 0
        for ms in range(1, 501):  # nothing is due yet for most of this
            plain.to_firmware(ms, (BASE + ms * MS) // MS)
        emu.sendall(b"".join(clock(ms * MS) for ms in range(1, 501)))
        self.assertEqual(pump.gps(pumped.handle, cosim, uart, [], 10, None, FOREVER, utc, sent), cosim_pump.IDLE)
        total = sent.value
        for model in (plain, pumped):
            model.rebase(0, utc.value // MS)
        pump.view.sim_ns = 0
        expected = received = b""
        for ms in range(1, 3001):
            while chunk := plain.to_firmware(ms, (BASE + (500 + ms) * MS) // MS):
                expected += chunk
            if ms % 100 == 0:
                emu.sendall(b"".join(clock(t * MS) for t in range(ms - 99, ms + 1)))
                pump.gps(pumped.handle, cosim, uart, [], 5, None, FOREVER, utc, sent)
                while len(received) < sent.value:
                    received += chip.recv(65536)
        self.assertIn(b",A,", expected)
        self.assertEqual(received[total:], expected)

    def test_input_that_has_arrived_is_used_before_buffered_time(self):
        model, pump = self.model("on"), self.pump()
        (cosim, emu), (uart, chip), (mine, other) = self.pair(), self.pair(), self.pair()
        utc, sent, grant = ct.c_int64(BASE), ct.c_uint64(0), gps.grant_frame(25 * MS)
        emu.sendall(b"".join(clock(ms * MS) for ms in range(501, 525)) + waiting(525 * MS))
        self.assertEqual(pump.gps(model.handle, cosim, uart, [mine], 1000, grant, BASE + MS, utc, sent), cosim_pump.DUE)
        self.assertEqual(pump.view.sim_ns, 501 * MS)
        before = sent.value
        chip.sendall(MON_RF_POLL)
        other.sendall(b"x")
        self.assertEqual(pump.gps(model.handle, cosim, uart, [mine], 1000, grant, FOREVER, utc, sent), cosim_pump.OTHER)
        self.assertEqual(pump.view.sim_ns, 501 * MS)
        mine.recv(1)
        self.assertEqual(pump.gps(model.handle, cosim, uart, [mine], 10, grant, FOREVER, utc, sent), cosim_pump.IDLE)
        self.assertGreater(sent.value, before + 20)  # most of the reply is out before the chip runs on
        self.assertEqual(emu.recv(65536), grant)

    def test_a_sky_change_on_the_route_stops_the_pump_on_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            route = Path(tmp) / "r.route"
            route.write_text("origin 0 0\npark 2\nsky worst\npark 1\nsky off\npark 1\nsky on\n")
            model, pump = self.model("route", route), self.pump()
        (cosim, emu), (uart, chip) = self.pair(), self.pair()
        utc, sent, changes, read = ct.c_int64(BASE), ct.c_uint64(0), [], 0
        for start in range(1, 5000, 100):
            emu.sendall(b"".join(clock(ms * MS) for ms in range(start, start + 100)) + MARK)
            while pump.gps(model.handle, cosim, uart, [], 1000, None, FOREVER, utc, sent) == cosim_pump.DUE:
                changes.append((pump.view.sim_ns // MS, model.sky_now(utc.value // MS)))
            while read < sent.value:
                read += len(chip.recv(65536))
        self.assertEqual(changes, [(2000, "worst"), (3000, "off"), (4000, "on")])

    def test_grants_and_due_time(self):
        model, pump = self.model("on"), self.pump()
        (cosim, emu), (uart, _chip) = self.pair(), self.pair()
        utc, sent, grant = ct.c_int64(BASE), ct.c_uint64(0), gps.grant_frame(25 * MS)
        emu.sendall(waiting(0) + clock(24 * MS) + waiting(25 * MS) + clock(26 * MS))
        due = BASE + 25 * MS
        self.assertEqual(pump.gps(model.handle, cosim, uart, [], 1000, grant, due, utc, sent), cosim_pump.DUE)
        self.assertEqual(utc.value, due)
        self.assertEqual(emu.recv(65536), grant * 2)
        self.assertEqual(gps._decode_pb(gps._decode_pb(grant[4:])[40]), {1: 25 * MS})
        self.assertEqual(pump.gps(model.handle, cosim, uart, [], 10, None, FOREVER, utc, sent), cosim_pump.IDLE)
        emu.sendall(waiting(27 * MS))  # at normal speed someone else holds the clock
        self.assertEqual(pump.gps(model.handle, cosim, uart, [], 10, None, FOREVER, utc, sent), cosim_pump.IDLE)
        emu.setblocking(False)
        with self.assertRaises(BlockingIOError):
            emu.recv(1)

    def test_time_running_backwards_goes_to_the_caller_untouched(self):
        model, pump = self.model("on"), self.pump()
        (cosim, emu), (uart, _chip) = self.pair(), self.pair()
        utc, sent = ct.c_int64(BASE), ct.c_uint64(0)
        emu.sendall(clock(50 * MS) + clock(2 * MS))
        self.assertEqual(pump.gps(model.handle, cosim, uart, [], 1000, None, FOREVER, utc, sent), cosim_pump.FRAME)
        self.assertEqual((pump.view.sim_ns, utc.value), (50 * MS, BASE + 50 * MS))
        self.assertEqual(gps._decode_pb(pump.message()), {1: 2 * MS})

    def test_uart_closed(self):
        model, pump = self.model("on"), self.pump()
        (cosim, emu), (uart, chip) = self.pair(), self.pair()
        chip.close()
        emu.sendall(clock(MS))
        utc, sent = ct.c_int64(BASE), ct.c_uint64(0)
        self.assertEqual(pump.gps(model.handle, cosim, uart, [], 1000, None, FOREVER, utc, sent), cosim_pump.CLOSED)


class ServeTests(PumpCase):
    def test_reset_reports_control_and_world_time_over_a_whole_run(self):
        """gps_sim.serve() against a stand-in for ESP-EMU's two sockets."""
        old = signal.getsignal(signal.SIGINT)  # serve()'s shutdown ignores SIGINT
        self.addCleanup(signal.signal, signal.SIGINT, old)
        servers = [socket.create_server(("127.0.0.1", 0)) for _ in range(3)]
        for server in servers:
            self.addCleanup(server.close)
        ports = [server.getsockname()[1] for server in servers]
        servers.pop().close()  # a free port for the control socket
        grant, seen = gps.grant_frame(25 * MS), {}

        def emulator():
            uart, cosim = servers[0].accept()[0], servers[1].accept()[0]
            with uart, cosim:
                uart.settimeout(10)
                cosim.settimeout(10)
                seen["registration"] = cosim.recv(4096)

                def run(start_ms, end_ms):
                    for ms in range(start_ms, end_ms, 25):
                        cosim.sendall(b"".join(clock(t * MS) for t in range(ms, ms + 25)) + waiting((ms + 25) * MS))
                        got = b""
                        while len(got) < len(grant):
                            got += cosim.recv(len(grant) - len(got))
                        self.assertEqual(got, grant)

                run(0, 4000)
                with socket.create_connection(("127.0.0.1", ports[2]), timeout=5) as control:
                    control.sendall(b"status\n")
                    seen["status"] = control.recv(4096)
                    control.sendall(b"attached on\n")
                    seen["attached"] = [control.recv(4096)]
                uart.setblocking(False)
                before_ack = b""
                with contextlib.suppress(BlockingIOError):
                    while True:
                        before_ack += uart.recv(1 << 20)
                uart.settimeout(10)
                # A time in any other frame moves the UART on too: 50 ms at 960 bytes a second.
                cosim.sendall(frame(at(4050 * MS) + gps._ld(5, b"")))
                seen["after_ack"] = uart.recv(4096)
                with socket.create_connection(("127.0.0.1", ports[2]), timeout=5) as control:
                    control.sendall(b"attached on\n")
                    seen["attached"].append(control.recv(4096))
                cosim.sendall(frame(at(0) + gps._ld(9, b"")))
                run(0, 2000)
                uart.setblocking(False)
                seen["uart"] = before_ack + seen["after_ack"] + uart.recv(1 << 20)

        with tempfile.TemporaryDirectory() as tmp:
            route = Path(tmp) / "r.route"
            route.write_text("origin 0 0\npark 3\n")
            args = argparse.Namespace(world_state=Path(tmp) / "world.json", route=route, library=LIBRARY,
                                      host="127.0.0.1", port=ports[0], cosim=f"127.0.0.1:{ports[1]}",
                                      control=f"127.0.0.1:{ports[2]}", connect_timeout=5, fast=True, quantum_ms=25, board_sim=False,
                                      start_utc="2025-06-01T00:00:00Z")
            thread, output = threading.Thread(target=emulator), io.StringIO()
            thread.start()
            with contextlib.redirect_stdout(output):
                gps.serve(args)
            thread.join()
            world = gps.json.loads(args.world_state.read_text())
        self.assertIn(b"gps-clock", seen["registration"])
        self.assertIn(b'"elapsed_ms":4000', seen["status"])
        self.assertEqual(seen["attached"], [b"ok no\n", b"ok yes\n"])  # from the answer to its registration on
        self.assertIn(b"$GNRMC", seen["uart"])
        self.assertIn(len(seen["after_ack"]), range(47, 50))
        self.assertEqual(world["utc_ns"] - world["route_start_ns"], 6050 * MS)
        text = output.getvalue()
        self.assertIn("Parked GPS continues: sim=3.0s,", text)  # exactly when the route ends
        self.assertIn("GPS timeline rebased; world UTC=2025-06-01T00:00:04.050+00:00", text)
        self.assertRegex(text, r"GPS stopped: sent=[1-9]\d+ B; world UTC=2025-06-01T00:00:06\.050\+00:00")


class BoardTests(PumpCase):
    def test_a_failed_registration_leaves_no_pump_behind(self):
        sock = Mock()
        sock.sendall.side_effect = BrokenPipeError
        with patch.object(cosim_pump, "Pump") as pump, self.assertRaises(BrokenPipeError):
            board_sim.Cosim(sock, Mock(), library=LIBRARY)
        pump.assert_not_called()

    def test_a_bad_library_stops_the_board_at_once(self):
        with self.assertRaises(OSError):
            board_sim.run(argparse.Namespace(library="/nonexistent.so"))

    def test_the_board_connects_only_once_the_gps_is_attached(self):
        with tempfile.TemporaryDirectory() as tmp, socket.create_server(("127.0.0.1", 0)) as emulator, \
                socket.create_server(("127.0.0.1", 0)) as gps_control, contextlib.redirect_stdout(io.StringIO()):
            with socket.create_server(("127.0.0.1", 0)) as spare:
                own = spare.getsockname()
            args = argparse.Namespace(state=str(Path(tmp) / "board.json"), control=f"127.0.0.1:{own[1]}",
                                      cosim=f"127.0.0.1:{emulator.getsockname()[1]}", library=None, start_utc=None,
                                      gps=f"127.0.0.1:{gps_control.getsockname()[1]}", clock_quantum_ms=0)
            emulator.settimeout(0.3)
            gps_control.settimeout(5)
            stop = threading.Event()
            tick = board_sim.Board.publish

            def publish(board):
                if stop.is_set():
                    raise KeyboardInterrupt
                return tick(board)

            def board():
                with contextlib.suppress(KeyboardInterrupt):
                    board_sim.run(args)

            with patch.object(board_sim.Board, "publish", publish):
                thread = threading.Thread(target=board)
                thread.start()
                try:
                    for answer in (b"ok no\n", b"ok yes\n"):
                        with self.assertRaises(TimeoutError):
                            emulator.accept()  # not yet
                        with gps_control.accept()[0] as peer:
                            self.assertEqual(peer.recv(64), b"attached on\n")
                            peer.sendall(answer)
                    emulator.settimeout(5)
                    emulator.accept()[0].close()
                finally:
                    stop.set()
                    thread.join()

    def test_pump_and_python_reader_leave_the_board_in_the_same_state(self):
        def request(ns, seq, address, data, count=0):
            transaction = board_sim.uint(1, 1) + board_sim.uint(2, address) + board_sim.blob(3, data) + board_sim.uint(4, count)
            return frame(at(ns) + board_sim.blob(7, board_sim.uint(1, seq) + board_sim.blob(2, transaction)))

        ack = frame(at(800 * MS) + board_sim.blob(5, board_sim.uint(1, 1) + board_sim.uint(5, 1)))
        stream = [clock(700 * MS), clock(600 * MS), ack, *(clock(t * MS) for t in range(801, 2900)),
                  request(2900 * MS, 1, 0x34, b"\x95\x1c"), request(2901 * MS, 2, 0x51, b"\x02", 7),
                  clock(3000 * MS), frame(at(0) + board_sim.blob(9, b"")), clock(0), clock(1500 * MS),
                  request(1501 * MS, 3, 0x34, b"\x95", 1), clock(1600 * MS)]
        results = []
        for library in (None, LIBRARY):
            cosim, emu = self.pair()
            cosim.settimeout(1)
            board = board_sim.Board(wall_time=lambda: 0, start_utc_ns=BASE)
            client = board_sim.Cosim(cosim, board, library=library)
            for part in stream:
                emu.sendall(part)
                if library:
                    client.wait([], 1)
                else:
                    client.receive()
            emu.settimeout(0.05)
            replies = b""
            with contextlib.suppress(TimeoutError):
                while True:
                    replies += emu.recv(65536)
            results.append((board.rtc.utc_ns, board.last_ns, board.pmu.transact(b"\x95", 1), replies))
            emu.close()
            with self.assertRaises(ConnectionError):
                if library:
                    client.wait([], 1000)
                else:
                    client.receive()
            client.close()
        self.assertEqual(results[0], results[1])
        # 700 ms before the connection is accepted at 800 ms, then up to the reset, then after it.
        self.assertEqual(results[0][0], BASE + (700 + (3000 - 800) + 1600) * MS)
        self.assertEqual(results[0][2], b"\x1c")


if __name__ == "__main__":
    unittest.main()
