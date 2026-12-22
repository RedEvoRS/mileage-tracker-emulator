#!/usr/bin/env python3
"""Supreme board peripherals for ESP-EMU; Python stdlib only.

Register models are independent of TCP so tests need neither WSL nor ESP-EMU.
See BOARD_SIM.md for the runner interface and the deliberately limited scope.
"""

import argparse
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import selectors
import socket
import struct
import sys
import time

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import cosim_pump
from sh1106 import FrameOutput, SH1106
import viewer_sim


NS = 1_000_000_000


class Regfile:
    def __init__(self):
        self.regs = bytearray(256)
        self.pointer = 0

    def refresh(self):
        pass

    def write(self, reg, value):
        self.regs[reg] = value

    def transact(self, data=b"", count=0):
        self.refresh()
        if data:
            self.pointer = data[0]
            for value in data[1:]:
                self.write(self.pointer, value)
                self.pointer = (self.pointer + 1) & 255
        self.refresh()
        result = bytes(self.regs[(self.pointer + i) & 255] for i in range(count))
        self.pointer = (self.pointer + count) & 255
        return result


class AXP2101(Regfile):
    READ_ONLY = {0, 1, 3, 0x20, 0x21, 0xA4, *range(0x34, 0x3E)}

    def __init__(self, emit=lambda event: None):
        super().__init__()
        self.emit = emit
        self.usb = True
        self.percent = 85
        self.battery_mv = 4050
        self.die_c = 30.0
        # True reads the die temperature as raw 0 (385.7 C), what a cold-start ADC returns;
        # the firmware treats it as unreadable. Like `air fail`, it survives power cuts.
        self.die_fail = False
        self.off_source = 0  # register 0x21 after the next power-on; kept while off
        self.powered = True
        self.power_on()

    def power_on(self):
        self.regs[:] = bytes(256)
        for reg, value in {3: 0x4A, 0x1A: 0x55, 0x90: 0x14, 0x96: 13}.items():
            self.regs[reg] = value
        self.regs[0x20] = 4 if self.usb else 1
        self.regs[0x21] = self.off_source
        self.powered = True
        self.pointer = 0
        self.refresh()

    @property
    def charging(self):
        return self.powered and self.usb and self.percent < 100 and bool(self.regs[0x18] & 2)

    @property
    def irq_level(self):
        return not any(self.regs[0x40 + i] & self.regs[0x48 + i] for i in range(3))

    def irq(self, mask):
        for i in range(3):
            self.regs[0x48 + i] |= (mask >> (8 * i)) & 255

    def set_usb(self, present):
        before = self.charging
        if self.usb != present:
            self.usb = present
            self.irq(1 << (15 if present else 14))
        self.report_charging(before)

    def set_percent(self, percent):
        before = self.charging
        old = self.percent
        self.percent = percent
        for threshold, mask in ((5 + (self.regs[0x1A] >> 4), 1 << 6),
                                (self.regs[0x1A] & 15, 1 << 7)):
            if old > threshold >= percent:
                self.irq(mask)
        self.report_charging(before)

    def report_charging(self, before):
        if before != self.charging:
            self.emit({"event": "charging", "on": self.charging})

    def refresh(self):
        self.regs[0] = 8 | (0x20 if self.usb else 0)
        self.regs[1] = 0x20 if self.charging else (0 if self.usb else 0x48)
        self.regs[0xA4] = self.percent
        readings = {0x34: self.battery_mv, 0x38: 5000 if self.usb else 0,
                    0x3A: 5000 if self.usb else self.battery_mv,
                    0x3C: 0 if self.die_fail else round(7274 - (self.die_c - 22) * 20)}
        for reg, raw in readings.items():
            self.regs[reg:reg + 2] = int(raw).to_bytes(2, "big")

    def write(self, reg, value):
        before = self.charging
        if 0x48 <= reg <= 0x4A:
            self.regs[reg] &= ~value  # status is write-one-to-clear
        elif reg not in self.READ_ONLY:
            self.regs[reg] = value
        if reg == 0x10 and value & 1 and self.powered:
            self.powered = False
            self.off_source = 2  # bit 1: switched off by software
            self.regs[reg] &= ~1
            self.emit({"event": "power_off", "reason": "pmu_shutdown"})
        self.report_charging(before)


def bcd(number):
    return (number // 10) * 16 + number % 10


def unbcd(number):
    if (number & 15) > 9 or number >> 4 > 9:
        raise ValueError("invalid BCD")
    return (number >> 4) * 10 + (number & 15)


class PCF8563(Regfile):
    def __init__(self, emit=lambda event: None):
        super().__init__()
        self.emit = emit
        self.utc_ns = int(datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp()) * NS
        self.vl = True

    def advance(self, ns):
        if not self.regs[0] & 0x20:
            self.utc_ns += ns

    def refresh(self):
        d = datetime.fromtimestamp(self.utc_ns // NS, timezone.utc)
        self.regs[2:9] = bytes((bcd(d.second) | (0x80 if self.vl else 0),
                               bcd(d.minute), bcd(d.hour), bcd(d.day),
                               (d.weekday() + 1) % 7,
                               bcd(d.month) | (0x80 if d.year < 2000 else 0),
                               bcd(d.year % 100)))

    def transact(self, data=b"", count=0):
        self.refresh()
        if data:
            self.pointer = data[0] & 15
            for value in data[1:]:
                self.regs[self.pointer] = value
                self.pointer = (self.pointer + 1) & 15
            if any(2 <= ((data[0] + i) & 15) <= 8 for i in range(len(data) - 1)):
                self.vl = bool(self.regs[2] & 0x80)
                r = self.regs
                try:
                    d = datetime((1900 if r[7] & 0x80 else 2000) + unbcd(r[8]),
                                 unbcd(r[7] & 31), unbcd(r[5] & 63),
                                 unbcd(r[4] & 63), unbcd(r[3] & 127),
                                 unbcd(r[2] & 127), tzinfo=timezone.utc)
                except ValueError:
                    self.vl = True
                else:
                    self.utc_ns = int(d.timestamp()) * NS
                    self.emit({"event": "rtc_set", "utc": int(d.timestamp())})
        result = bytes(self.regs[(self.pointer + i) & 15] for i in range(count))
        self.pointer = (self.pointer + count) & 15
        return result

    def snapshot(self):
        return {"utc_ns": self.utc_ns, "vl": self.vl, "registers": list(self.regs[:16])}

    def restore(self, state):
        self.utc_ns = int(state["utc_ns"])
        self.vl = bool(state["vl"])
        self.regs[:16] = bytes(state["registers"])


class BME280(Regfile):
    CALIBRATION = (27504, 26435, -1000)

    def __init__(self):
        super().__init__()
        self.air_c = 25.0
        self.fail = False
        self.regs[0x88:0x8E] = struct.pack("<Hhh", *self.CALIBRATION)
        self.regs[0xD0] = 0x60

    @classmethod
    def compensate(cls, raw):
        t1, t2, t3 = cls.CALIBRATION
        v1 = (((raw >> 3) - t1 * 2) * t2) >> 11
        delta = (raw >> 4) - t1
        v2 = (((delta * delta) >> 12) * t3) >> 14
        return ((v1 + v2) * 5 + 128) >> 8

    def refresh(self):
        lo, hi = 0, (1 << 20) - 1
        target = round(self.air_c * 100)
        while lo < hi:
            mid = (lo + hi) // 2
            if self.compensate(mid) < target:
                lo = mid + 1
            else:
                hi = mid
        raw = min((lo, max(0, lo - 1)), key=lambda v: abs(self.compensate(v) - target))
        self.regs[0xFA:0xFD] = (raw << 4).to_bytes(3, "big")
        self.regs[0xF3] = 0  # conversions finish before firmware's 5 ms wait
        self.regs[0xF4] &= ~3  # forced conversion returns to sleep


class Board:
    def __init__(self, state_path=None, emit=lambda event: None, wall_time=time.time, start_utc_ns=None):
        self.emit = emit
        self.state_path = Path(state_path) if state_path else None
        self.wall_time = wall_time
        self.oled = SH1106()
        self.frames = FrameOutput(self.oled, self.state_path.parent) if self.state_path else None
        self.boot_held = False
        self.pmu = AXP2101(self.power_event)
        self.rtc = PCF8563(emit)
        self.air = BME280()
        self.devices = {(1, 0x34): self.pmu, (1, 0x51): self.rtc,
                        (0, 0x77): self.air, (0, 0x3C): self.oled}
        self.last_ns = 0
        self.offline_since = self.wall_time()
        if self.state_path and self.state_path.exists():
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
            if state.get("version") != 1:
                raise ValueError("unsupported board state version")
            self.rtc.restore(state["rtc"])
            self.rtc.advance(max(0, round((self.wall_time() - state["saved_wall"]) * NS)))
            for name in ("usb", "percent", "battery_mv", "die_c"):
                setattr(self.pmu, name, state["pmu"][name])
            self.pmu.off_source = state["pmu"].get("off_source", 0)
            self.pmu.power_on()
            self.air.air_c = state["air_c"]
        elif start_utc_ns is not None:
            self.rtc.utc_ns = int(start_utc_ns)

    def power_event(self, event):
        if event["event"] == "power_off":
            self.boot_held = False
            self.oled.power_off()
            self.publish()
        self.emit(event)

    def publish(self):
        if self.frames:
            self.frames.flush()

    def tick(self, at_ns, reset=False):
        if reset:
            self.last_ns = at_ns
        elif at_ns >= self.last_ns:
            self.rtc.advance(at_ns - self.last_ns)
            self.last_ns = at_ns

    def offline_tick(self):
        now = self.wall_time()
        if self.offline_since is not None:
            self.rtc.advance(max(0, round((now - self.offline_since) * NS)))
            self.offline_since = now

    def connected(self, at_ns=0):
        self.offline_tick()
        self.offline_since = None
        self.last_ns = at_ns

    def disconnected(self):
        self.offline_since = self.wall_time()
        self.save()

    def save(self):
        if not self.state_path:
            return
        self.offline_tick()
        state = {"version": 1, "saved_wall": self.wall_time(), "rtc": self.rtc.snapshot(),
                 "pmu": {k: getattr(self.pmu, k)
                         for k in ("usb", "percent", "battery_mv", "die_c", "off_source")},
                 "air_c": self.air.air_c}
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.state_path.with_name(self.state_path.name + ".tmp")
        temporary.write_text(json.dumps(state) + "\n", encoding="utf-8")
        temporary.replace(self.state_path)

    def command(self, line):
        words = line.split()
        if len(words) != 2:
            raise ValueError("expected a command and one value")
        command, value = words
        if command == "boot" and value in ("hold", "release"):
            if value == "hold" and not self.pmu.powered:
                raise ValueError("BOOT can only be held while powered on")
            self.boot_held = value == "hold"
        elif command == "usb" and value in ("on", "off"):
            inserted = value == "on" and not self.pmu.usb
            self.pmu.set_usb(value == "on")
            # Only a VBUS insert edge powers the PMU on; USB left in does not.
            if not self.pmu.powered and inserted:
                self.wake("usb")
        elif command == "power" and value == "cut":
            self.boot_held = False
            self.oled.power_off()
            self.oled.power_on()
            self.publish()
            self.pmu.off_source = 0
            self.pmu.power_on()
        elif command == "power" and value in ("short", "long"):
            if not self.pmu.powered and value == "short":
                self.wake("power")
            elif self.pmu.powered:
                self.pmu.irq(1 << (11 if value == "short" else 10))
        elif command == "rtc" and value == "lose-backup":
            self.rtc.vl = True
        elif command == "air" and value in ("fail", "ok"):
            self.air.fail = value == "fail"
        elif command == "die" and value in ("fail", "ok"):
            self.pmu.die_fail = value == "fail"
        elif command in ("battery", "battery-mv", "die", "air"):
            number = float(value)
            bounds = {"battery": (0, 100), "battery-mv": (2500, 4500),
                      "die": (-40, 125), "air": (-40, 85)}
            if not math.isfinite(number) or not bounds[command][0] <= number <= bounds[command][1]:
                raise ValueError("value outside supported range")
            if command == "battery":
                self.pmu.set_percent(round(number))
            elif command == "battery-mv":
                self.pmu.battery_mv = round(number)
            elif command == "die":
                self.pmu.die_c = number
            else:
                self.air.air_c = number
        else:
            raise ValueError("unknown command or value")
        self.save()

    def wake(self, reason):
        self.boot_held = False
        self.oled.power_on()
        self.pmu.power_on()
        self.emit({"event": "power_on", "reason": reason})


# The small protobuf subset used here follows upstream proto/esp_cosim.proto.
# Repeated claims must stay repeated; decoding into a dict is only for messages
# whose fields are singular (all inbound messages this client consumes).
def varint(value):
    result = bytearray()
    while value > 127:
        result.append((value & 127) | 128)
        value >>= 7
    result.append(value)
    return bytes(result)


def uint(field, value):
    return varint(field << 3) + varint(value)


def blob(field, data):
    return varint((field << 3) | 2) + varint(len(data)) + data


def decode(data):
    fields = {}
    pos = 0

    def take_varint():
        nonlocal pos
        result = 0
        for shift in range(0, 70, 7):
            if pos >= len(data):
                raise ValueError("truncated protobuf")
            byte = data[pos]
            pos += 1
            result |= (byte & 127) << shift
            if not byte & 128:
                return result
        raise ValueError("oversized varint")

    while pos < len(data):
        tag = take_varint()
        field, wire = tag >> 3, tag & 7
        if not field:
            raise ValueError("invalid protobuf field")
        if wire == 0:
            fields[field] = take_varint()
        elif wire in (1, 2, 5):
            length = take_varint() if wire == 2 else (8 if wire == 1 else 4)
            if pos + length > len(data):
                raise ValueError("truncated protobuf field")
            fields[field] = data[pos:pos + length]
            pos += length
        else:
            raise ValueError("unsupported protobuf wire type")
    return fields


def registration(hold_clock):
    claims = blob(3, blob(1, uint(1, (1 << 40) | 1)))
    claims += blob(3, blob(19, b""))  # EN: bootstrap reset and PMU power cut
    for addr, scl, sda in ((0x34, 41, 42), (0x51, 41, 42),
                           (0x77, 18, 17), (0x3C, 18, 17)):
        claims += blob(3, blob(2, uint(1, addr) + uint(2, scl) + uint(3, sda)))
    if hold_clock:
        claims += blob(3, blob(23, b""))
    return blob(4, uint(1, 1) + blob(2, b"supreme-board") + claims)


class Cosim:
    def __init__(self, sock, board, quantum_ns=0, library=None):
        self.sock, self.board, self.quantum_ns = sock, board, quantum_ns
        self.buffer = bytearray()
        self.accepted = False
        self.irq_level = None
        self.boot_level = None
        self.en_held = False
        self.send(registration(bool(quantum_ns)))
        self.pump = cosim_pump.Pump(library) if library else None

    def send(self, payload):
        self.sock.sendall(struct.pack("<I", len(payload)) + payload)

    def drive_irq(self):
        boot_level = not self.board.boot_held
        if self.accepted and self.boot_level != boot_level:
            self.send(uint(1, self.board.last_ns) + blob(6, uint(1, 0) + uint(2, int(boot_level))))
            self.boot_level = boot_level
        level = self.board.pmu.irq_level
        if self.accepted and self.irq_level != level:
            self.send(uint(1, self.board.last_ns) + blob(6, uint(1, 40) + uint(2, int(level))))
            self.irq_level = level

    def close(self):
        self.sock.close()
        if self.pump:
            self.pump.close()

    def wait(self, others, limit_ms):
        """Like receive(), but the compiled pump waits and takes the clock broadcasts."""
        stop = cosim_pump.FRAME
        while stop == cosim_pump.FRAME:
            try:
                stop = self.pump.wait(self.sock, others, limit_ms)
            finally:
                self.board.tick(self.pump.view.sim_ns)
            if stop == cosim_pump.CLOSED:
                raise ConnectionError("emulator disconnected")
            if stop == cosim_pump.FRAME:
                self.message(decode(self.pump.message()))
                self.pump.view.sim_ns = self.board.last_ns  # a chip reset puts time back to 0
                limit_ms = 0  # then only what has already arrived

    def receive(self):
        data = self.sock.recv(65536)
        if not data:
            raise ConnectionError("emulator disconnected")
        self.buffer.extend(data)
        while len(self.buffer) >= 4:
            size = struct.unpack_from("<I", self.buffer)[0]
            if size > 262144 or size < 2:
                raise ValueError("invalid co-simulation frame size")
            if len(self.buffer) < size + 4:
                break
            body = bytes(self.buffer[4:4 + size])
            del self.buffer[:4 + size]
            topic_len = struct.unpack_from("<H", body)[0]
            if topic_len > len(body) - 2:
                raise ValueError("invalid topic length")
            self.message(decode(body[2 + topic_len:]))

    def message(self, msg):
        if 5 in msg:
            ack = decode(msg[5])
            if not ack.get(5) or ack.get(1) != 1:
                raise RuntimeError("co-simulation registration refused: " +
                                   ack.get(6, b"incompatible protocol").decode(errors="replace"))
            self.accepted = True
            self.board.connected(int(msg.get(1, 0)))
            self.board.boot_held = False
            self.drive_irq()  # release BOOT before either EN edge
            # ESP-EMU can miss I2C devices attached after the driver routed its
            # pads. Restart the chip with the entire external board attached.
            # A board whose PMU is off keeps EN low until it is powered on.
            self.send(uint(1, self.board.last_ns) + blob(34, uint(1, 0)))
            if self.board.pmu.powered:
                self.send(uint(1, self.board.last_ns) + blob(34, uint(1, 1)))
            else:
                self.en_held = True
            print("board: co-simulation connected", file=sys.stderr, flush=True)
        self.board.tick(int(msg.get(1, 0)), reset=9 in msg)
        if 35 in msg and not decode(msg[35]).get(1, 0):
            self.board.boot_held = False  # another controller pulled EN low
        if 9 in msg:
            self.board.boot_held = False
            self.boot_level = None
            self.irq_level = None
            for device in self.board.devices.values():
                device.pointer = 0
        if 7 in msg:
            request = decode(msg[7])
            transaction = decode(request[2])
            device = self.board.devices.get((transaction.get(1, 0), transaction.get(2, 0)))
            ack = device is not None and not getattr(device, "fail", False)
            result = device.transact(transaction.get(3, b""), transaction.get(4, 0)) if ack else b""
            if not self.board.pmu.powered and not self.en_held:
                self.board.boot_held = False
                self.drive_irq()
                # Hold the CPU before completing the shutdown transaction.
                # The runner can take host time to stop/save the emulator.
                self.send(uint(1, self.board.last_ns) + blob(34, uint(1, 0)))
                self.en_held = True
            # Every I2C request, including writes and probes, requires a reply.
            reply = uint(1, request[1]) + uint(2, int(ack)) + blob(3, result) + uint(4, 1)
            self.send(blob(8, reply))
        self.drive_irq()
        if 41 in msg and self.quantum_ns:
            self.send(blob(40, uint(1, self.quantum_ns)))


def address(value):
    host, port = value.rsplit(":", 1)
    return host, int(port)


def gps_attached(control, powered):
    """Ask whether the GPS process has joined ESP-EMU yet, and tell it if the board starts with its power on."""
    try:
        with socket.create_connection(control, timeout=0.1) as sock:
            sock.settimeout(1.0)
            sock.sendall(b"attached on\n" if powered else b"attached off\n")
            return sock.recv(64) == b"ok yes\n"
    except OSError:
        return False


def run(args):
    def emit(event):
        print(json.dumps(event, separators=(",", ":")), flush=True)

    library = getattr(args, "library", None)
    if library:
        cosim_pump.Pump(library).close()  # a bad library must stop here, not look like a lost connection
    start_utc = getattr(args, "start_utc", None)
    start_utc_ns = viewer_sim.parse_start_utc(start_utc) if isinstance(start_utc, str) and start_utc else None
    board = Board(args.state, emit, start_utc_ns=start_utc_ns)
    selector = selectors.DefaultSelector()
    listener = socket.socket()
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(address(args.control))
    listener.listen()
    listener.setblocking(False)
    selector.register(listener, selectors.EVENT_READ, "listener")
    peers = {}
    cosim = None
    gps = address(args.gps) if getattr(args, "gps", None) else None
    retry_at = 0
    saved_at = time.monotonic()
    emit({"event": "ready"})

    def lost(reason=None):
        nonlocal cosim, retry_at
        if reason:
            print(f"board: {reason}; waiting for next boot", file=sys.stderr, flush=True)
        if not library:
            selector.unregister(cosim.sock)
        cosim.close()
        cosim = None
        board.disconnected()
        retry_at = time.monotonic() + 0.2

    try:
        while True:
            now = time.monotonic()
            if cosim is None and gps and now >= retry_at and not gps_attached(gps, board.pmu.powered):
                retry_at = now + 0.02
            if cosim is None and now >= retry_at:
                try:
                    sock = socket.create_connection(address(args.cosim), timeout=0.1)
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    sock.settimeout(1.0)
                    cosim = Cosim(sock, board, round(args.clock_quantum_ms * 1_000_000), library)
                    if not library:  # the pump waits for its own socket
                        selector.register(sock, selectors.EVENT_READ, "cosim")
                except OSError:
                    if 'sock' in locals():
                        sock.close()
                    retry_at = now + 0.2
            pumped = library and cosim is not None
            if pumped:
                try:
                    cosim.wait([listener, *peers], 50)
                except (OSError, ConnectionError) as exc:
                    lost(exc)
            for key, _ in selector.select(0 if pumped else 0.05):
                if key.data == "listener":
                    peer, _ = listener.accept()
                    peer.settimeout(1.0)
                    peers[peer] = bytearray()
                    selector.register(peer, selectors.EVENT_READ, "control")
                elif key.data == "cosim":
                    try:
                        cosim.receive()
                    except (OSError, ConnectionError) as exc:
                        lost(exc)
                else:
                    peer = key.fileobj
                    try:
                        chunk = peer.recv(4096)
                        if not chunk:
                            raise ConnectionError("closed")
                        peers[peer].extend(chunk)
                        if len(peers[peer]) > 8192:
                            raise ConnectionError("command too long")
                        while b"\n" in peers[peer]:
                            line, _, remainder = peers[peer].partition(b"\n")
                            peers[peer] = bytearray(remainder)
                            try:
                                board.command(line.decode("utf-8"))
                            except (ValueError, UnicodeError) as exc:
                                response = "error " + str(exc)
                            else:
                                response = "ok"
                            peer.sendall((response + "\n").encode())
                    except (OSError, ConnectionError):
                        selector.unregister(peer)
                        peers.pop(peer)
                        peer.close()
            if cosim is not None:
                try:
                    cosim.drive_irq()
                except OSError:
                    lost()
            if now - saved_at >= 1:
                board.save()
                saved_at = now
            board.publish()
    finally:
        board.save()
        if cosim is not None:
            cosim.close()
        for key in list(selector.get_map().values()):
            key.fileobj.close()
        selector.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cosim", required=True, help="ESP-EMU co-simulation HOST:PORT")
    parser.add_argument("--control", required=True, help="listen on loopback HOST:PORT")
    parser.add_argument("--state", required=True, help="persistent board JSON path")
    parser.add_argument("--gps", help="gps_sim.py's control HOST:PORT: connect only once it is attached, "
                                      "so it always sees the start-up reset")
    parser.add_argument("--clock-quantum-ms", type=float, default=0,
                        help="hold the clock; 0 leaves it to GPS or ESP-EMU")
    parser.add_argument("--library", type=Path,
                        help="compiled library from gps_sim.build_library(); without it, Python reads every clock message")
    parser.add_argument("--start-utc", help="Initial PCF8563 UTC on a fresh board (ISO-8601 with Z)")
    args = parser.parse_args()
    if args.start_utc:
        try:
            viewer_sim.parse_start_utc(args.start_utc)
        except ValueError as exc:
            parser.error(str(exc))
    if address(args.control)[0] != "127.0.0.1":
        parser.error("--control must bind 127.0.0.1")
    if not math.isfinite(args.clock_quantum_ms) or not 0 <= args.clock_quantum_ms <= 1000:
        parser.error("clock quantum must be 0..1000 ms")
    try:
        run(args)
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
