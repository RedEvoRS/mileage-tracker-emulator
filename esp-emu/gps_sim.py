#!/usr/bin/env python3
"""C++ MAX-M10S model over ESP-EMU UART1, paced by its co-simulation clock."""

import argparse
import ctypes as ct
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import select
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import time

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import cosim_pump
import viewer_sim

ROOT = Path(__file__).resolve().parents[1]
# "route" follows the `sky` lines in the route file (clear sky if it has none); the others override them.
SKY_MODES = {"off": 0, "on": 1, "weak": 2, "worst": 3, "urban": 4, "route": 5}
SKY_NAMES = {code: name for name, code in SKY_MODES.items()}
MAX_FIX_SECONDS = 3600
MAX_SEED = 2**63 - 1
COMMAND_HELP = "expected: sky on|off|weak|worst|urban|route | antenna|ack on|off | backup lose"
BACKUP_STATE_VERSION = 1


def load_backup_lost(path):
    """Whether the receiver's backup domain has lost its UTC; no file means it kept it."""
    path = Path(path)
    if not path.exists():
        return False
    state = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(state, dict) or state.get("version") != BACKUP_STATE_VERSION or not isinstance(state.get("lost"), bool):
        raise ValueError(f"Unsupported GPS backup state in {path}")
    return state["lost"]


def save_backup_lost(path, lost):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(dict(version=BACKUP_STATE_VERSION, lost=bool(lost))) + "\n", encoding="utf-8")
    temporary.replace(path)


def compiler(tools_python=None):
    if os.environ.get("CXX"):
        return shlex.split(os.environ["CXX"], posix=os.name != "nt")
    for name in ("g++", "clang++"):
        if shutil.which(name):
            return [name]
    python = str(Path(tools_python or os.environ.get("EMU_TOOLS_PYTHON", Path.home() / "venv-emu-tools/bin/python")).expanduser())
    if Path(python).is_file() and subprocess.run([python, "-m", "ziglang", "version"],
                                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
        return [python, "-m", "ziglang", "c++"]
    raise RuntimeError("No C++ compiler: set CXX or install ziglang in EMU_TOOLS_PYTHON (see README)")


def build_library(tools_python=None):
    cxx = compiler(tools_python)
    sources = [ROOT / "world" / name for name in ("gps_receiver.h", "cosim_pump.h",
                                                  "gps_receiver.cpp", "cosim_pump.cpp", "gps_capi.cpp")]
    flags = ["-std=c++20", "-O2", "-shared"] + ([] if os.name == "nt" else ["-fPIC"])
    identity = subprocess.check_output([*cxx, "--version"], stderr=subprocess.STDOUT)
    digest = hashlib.sha256(identity + repr((cxx, flags)).encode())
    for source in sources:
        digest.update(source.read_bytes())
    folder = ROOT / "build/gps_model"
    folder.mkdir(parents=True, exist_ok=True)
    key = digest.hexdigest()
    target = folder / (key + (".dll" if os.name == "nt" else ".so"))
    if not target.exists():
        temporary = target.with_name(target.stem + f".{os.getpid()}.tmp" + target.suffix)
        print("Building C++ GPS shared library.", flush=True)
        subprocess.run([*cxx, *flags, *(str(p) for p in sources if p.suffix == ".cpp"), "-o", str(temporary)], check=True)
        temporary.replace(target)
    return target


class GpsModel:
    """Receiver settings live here so a later control socket can call apply().

    `backup_path` keeps the receiver's backup-domain state between processes:
    the runner starts a new gps_sim after every power cut, and a receiver whose
    backup was lost must come up without UTC until it gets a fix.
    """
    def __init__(self, library, route, route_start_ms, backup_path=None, seed=0):
        self.lib = ct.CDLL(str(library))
        definitions = {
            "create": ([], ct.c_void_p), "destroy": ([ct.c_void_p], None),
            "error": ([ct.c_void_p], ct.c_char_p),
            "load_route": ([ct.c_void_p, ct.c_char_p, ct.c_int64], ct.c_int),
            "apply": ([ct.c_void_p, *([ct.c_int] * 4), ct.c_uint32, ct.c_uint32, ct.c_uint64, ct.c_int64], ct.c_int),
            "rebase": ([ct.c_void_p, ct.c_uint64, ct.c_int64], ct.c_int),
            "set_seed": ([ct.c_void_p, ct.c_uint64], ct.c_int), "sky_at": ([ct.c_void_p, ct.c_int64], ct.c_int),
            "lose_backup": ([ct.c_void_p], ct.c_int), "backup_lost": ([ct.c_void_p], ct.c_int),
            "from_firmware": ([ct.c_void_p, ct.c_void_p, ct.c_size_t, ct.c_uint64, ct.c_int64], ct.c_int),
            "to_firmware": ([ct.c_void_p, ct.c_void_p, ct.c_size_t, ct.c_uint64, ct.c_int64], ct.c_int),
            "next_byte_ms": ([ct.c_void_p], ct.c_uint64),
            "duration_ms": ([ct.c_void_p], ct.c_uint64), "distance_m": ([ct.c_void_p], ct.c_double),
        }
        for name, (arguments, result) in definitions.items():
            function = getattr(self.lib, "gps_" + name)
            function.argtypes, function.restype = arguments, result
        self.handle = self.lib.gps_create()
        if not self.handle:
            raise RuntimeError("Cannot allocate GPS model")
        self.settings = dict(powered=True, antenna=True, sky=SKY_MODES["route"], ack=0, fix_ms=2000, cold_fix_ms=33000)
        self.buffer = ct.create_string_buffer(4096)
        self.backup_path = Path(backup_path) if backup_path else None
        self.backup_saved = False
        try:
            self.check(self.lib.gps_load_route(self.handle, os.fsencode(route), route_start_ms))
            self.check(self.lib.gps_set_seed(self.handle, seed))
            if self.backup_path is not None and load_backup_lost(self.backup_path):
                self.check(self.lib.gps_lose_backup(self.handle))  # before the first power-on
                self.backup_saved = True
        except Exception:
            self.close()
            raise

    def check(self, result):
        if result <= 0:
            raise RuntimeError(self.lib.gps_error(self.handle).decode("utf-8", errors="replace"))

    def apply(self, mono_ms, utc_ms):
        s = self.settings
        self.check(self.lib.gps_apply(self.handle, int(s["powered"]), int(s["antenna"]), int(s["sky"]), s["ack"], s["fix_ms"], s["cold_fix_ms"],
                                       mono_ms, utc_ms))

    def sky_now(self, utc_ms):
        """The reception in effect at this moment: the route's, or a typed override."""
        return SKY_NAMES[self.lib.gps_sky_at(self.handle, utc_ms)]

    def rebase(self, mono_ms, utc_ms):
        self.check(self.lib.gps_rebase(self.handle, mono_ms, utc_ms))

    def lose_backup(self):
        """The backup supply goes too: the next receiver power-on is a cold start, with no UTC until a fix."""
        self.check(self.lib.gps_lose_backup(self.handle))
        self.sync_backup()

    def backup_lost(self):
        return bool(self.lib.gps_backup_lost(self.handle))

    def sync_backup(self):
        """Save the backup state when it changes (a lose, or the first fix after one)."""
        if not self.handle or self.backup_path is None:
            return
        lost = self.backup_lost()
        if lost != self.backup_saved:
            save_backup_lost(self.backup_path, lost)
            self.backup_saved = lost

    def from_firmware(self, data, mono_ms, utc_ms):
        self.check(self.lib.gps_from_firmware(self.handle, data, len(data), mono_ms, utc_ms))

    def to_firmware(self, mono_ms, utc_ms):
        size = self.lib.gps_to_firmware(self.handle, self.buffer, len(self.buffer), mono_ms, utc_ms)
        if size < 0:
            self.check(0)
        return self.buffer.raw[:size]

    def close(self):
        if self.handle:
            self.lib.gps_destroy(self.handle)
            self.handle = None


def whole_second(ns):
    return ns - ns % 1_000_000_000


class WorldClock:
    """Emulated time while attached; nonnegative host elapsed time between runs.

    Fixes come on whole UTC seconds, so a route starts on one too. Otherwise the
    fraction of a second the PC happened to be at would move every fix along the road.
    """
    def __init__(self, path, route, wall_ns=time.time_ns, start_utc_ns=None, board_sim=False):
        self.path, self.wall_ns = Path(path), wall_ns
        wall = wall_ns()
        key = hashlib.sha256(Path(route).read_bytes()).hexdigest()
        if self.path.exists():
            if start_utc_ns is not None:
                raise ValueError("world clock already exists; --start-utc requires a fresh board")
            state = json.loads(self.path.read_text())
            if state["version"] != 1:
                raise ValueError("Unsupported GPS world state version")
            self.utc_ns = state["utc_ns"] + max(0, wall - state["saved_wall_ns"])
            self.route_start_ns = state["route_start_ns"] if key == state["route_key"] else whole_second(self.utc_ns)
        else:
            origin = whole_second(wall) if start_utc_ns is None else int(start_utc_ns)
            self.utc_ns, self.route_start_ns = origin, origin
        self.route_key = key
        self.last_sim_ns = None
        # board_sim.py waits until this process is attached, then resets the chip once.
        # The firmware only starts after that, so with it running the first reset is that one.
        self.starting = board_sim
        self.starts_off = False  # the board's power is off: it holds the chip in reset instead
        self.attached = False
        self.save()

    def tick(self, sim_ns, reset=False, held=False):
        """Move on to emulated time sim_ns. True if the chip's clock or the world clock went back.

        held: the reset pin is low. That is the start-up itself for a board that starts off, and
        otherwise only the first half of the reset.
        """
        held = held and self.starts_off
        rebased = self.last_sim_ns is not None and (reset or sim_ns < self.last_sim_ns)
        if self.starting and (reset or rebased or held):
            self.starting = False
            # How long the parts took to attach depends on the PC. Leave it out, or
            # the fixes would sit a little differently against the firmware's timers.
            self.utc_ns -= self.last_sim_ns or 0
            if held:
                self.last_sim_ns = sim_ns
                return True
        if self.last_sim_ns is None or rebased:
            self.utc_ns += sim_ns
        else:
            self.utc_ns += sim_ns - self.last_sim_ns
        self.last_sim_ns = sim_ns
        return rebased

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(dict(version=1, utc_ns=self.utc_ns, saved_wall_ns=self.wall_ns(),
                                              route_start_ns=self.route_start_ns, route_key=self.route_key)) + "\n")
        temporary.replace(self.path)

    def now(self):
        return (self.last_sim_ns or 0) // 1_000_000, self.utc_ns // 1_000_000


# --- Minimal protobuf helpers for ESP-EMU --cosim-tcp clock holder ---

def _varint(n: int) -> bytes:
    out = bytearray()
    while n > 0x7F:
        out.append((n & 0x7F) | 0x80)
        n >>= 7
    out.append(n)
    return bytes(out)


def _field(num: int, payload: bytes) -> bytes:
    return _varint(num << 3) + payload


def _ld(num: int, inner: bytes) -> bytes:
    return _varint((num << 3) | 2) + _varint(len(inner)) + inner


def _decode_pb(buf: bytes) -> dict[int, object]:
    out: dict[int, object] = {}
    i = 0
    while i < len(buf):
        tag = 0
        shift = 0
        while True:
            b = buf[i]
            i += 1
            tag |= (b & 0x7F) << shift
            shift += 7
            if not (b & 0x80):
                break
        num, wire = tag >> 3, tag & 7
        if wire == 0:
            v = 0
            shift = 0
            while True:
                b = buf[i]
                i += 1
                v |= (b & 0x7F) << shift
                shift += 7
                if not (b & 0x80):
                    break
            out[num] = v
        elif wire == 1:
            out[num] = buf[i:i + 8]
            i += 8
        elif wire == 2:
            n = 0
            shift = 0
            while True:
                b = buf[i]
                i += 1
                n |= (b & 0x7F) << shift
                shift += 7
                if not (b & 0x80):
                    break
            out[num] = buf[i:i + n]
            i += n
        elif wire == 5:
            out[num] = buf[i:i + 4]
            i += 4
        else:
            raise ValueError(f"Unsupported wire type {wire}")
    return out


class CosimClock:
    def __init__(self, sock: socket.socket, hold_clock=True) -> None:
        self.sock = sock
        # Register with Claim.time (field 23)
        reg = _field(1, _varint(1)) + _ld(2, b"gps-clock")
        if hold_clock:
            reg += _ld(3, _ld(23, b""))
        self.send(_ld(4, reg))

    def send(self, msg: bytes) -> None:
        self.sock.sendall(struct.pack("<I", len(msg)) + msg)


def grant_frame(advance_ns: int) -> bytes:
    """Lets a held chip run on for this much emulated time."""
    message = _ld(40, _field(1, _varint(advance_ns)))
    return struct.pack("<I", len(message)) + message


def apply_command(model, line, now):
    words = line.strip().lower().split()
    if len(words) != 2:
        raise ValueError(COMMAND_HELP)
    name, value = words
    if name == "backup" and value == "lose":
        model.lose_backup()  # takes effect at the receiver's next power-on
        return
    if name == "sky" and value in SKY_MODES:
        model.settings["sky"] = SKY_MODES[value]
    elif name == "antenna" and value in ("on", "off"):
        model.settings["antenna"] = value == "on"
    elif name == "ack" and value in ("on", "off"):
        model.settings["ack"] = 0 if value == "on" else 2
    else:
        raise ValueError(COMMAND_HELP)
    model.apply(*now)


def status_reply(model, world):
    elapsed_ms = max(0, (world.utc_ns - world.route_start_ns) // 1_000_000)
    duration_ms = int(model.lib.gps_duration_ms(model.handle))
    distance_m = float(model.lib.gps_distance_m(model.handle))
    payload = dict(elapsed_ms=elapsed_ms, duration_ms=duration_ms,
                   distance_m=round(distance_m, 1), world_utc=utc_text(world.utc_ns),
                   sky=model.sky_now(world.utc_ns // 1_000_000))
    return "ok " + json.dumps(payload, separators=(",", ":"))


def parse_control_address(value):
    host, port = value.rsplit(":", 1)
    return host, int(port)


def service_control(listener, peers, model, world, timeout=0):
    readable, _, _ = select.select([listener, *peers], [], [], timeout)
    for sock in readable:
        if sock is listener:
            peer, _ = listener.accept()
            peer.settimeout(1.0)
            peers[peer] = bytearray()
            continue
        try:
            chunk = sock.recv(4096)
            if not chunk:
                raise ConnectionError("closed")
            peers[sock].extend(chunk)
            if len(peers[sock]) > 8192:
                raise ConnectionError("command too long")
            while b"\n" in peers[sock]:
                raw, _, rest = peers[sock].partition(b"\n")
                peers[sock] = bytearray(rest)
                try:
                    line = raw.decode("utf-8")
                    if line.strip().lower() == "status":
                        reply = status_reply(model, world) + "\n"
                    elif line in ("attached on", "attached off"):  # board_sim.py asks before it connects
                        world.starts_off = line == "attached off"
                        reply = f"ok {'yes' if world.attached else 'no'}\n"
                    else:
                        apply_command(model, line, world.now())
                        reply = "ok\n"
                except (ValueError, UnicodeError, RuntimeError) as exc:
                    reply = f"error {exc}\n"
                sock.sendall(reply.encode("utf-8"))
        except (OSError, ConnectionError):
            peers.pop(sock, None)
            sock.close()


def connect_with_retry(host, port, timeout_s, on_wait=None):
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            sock = socket.create_connection((host, port), timeout=2)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            return sock
        except OSError:
            if time.monotonic() >= deadline:
                raise RuntimeError(f"Could not connect to {host}:{port}") from None
            if on_wait:
                on_wait()
            else:
                time.sleep(0.05)


def serve(args):
    start_utc = getattr(args, "start_utc", None)
    start_utc_ns = viewer_sim.parse_start_utc(start_utc) if isinstance(start_utc, str) and start_utc else None
    world = WorldClock(args.world_state, args.route, start_utc_ns=start_utc_ns, board_sim=args.board_sim)
    backup_state = getattr(args, "backup_state", None)
    backup_path = backup_state if isinstance(backup_state, (str, Path)) and str(backup_state) else None
    seed = getattr(args, "seed", 0)
    model = GpsModel(args.library, args.route, world.route_start_ns // 1_000_000, backup_path, seed)
    sky_arg = getattr(args, "sky", None)
    if sky_arg in SKY_MODES:
        model.settings["sky"] = SKY_MODES[sky_arg]
    fix_seconds = getattr(args, "fix_seconds", None)
    if isinstance(fix_seconds, int):
        model.settings["fix_ms"] = model.settings["cold_fix_ms"] = fix_seconds * 1000
    if getattr(args, "antenna", None) == "off":
        model.settings["antenna"] = False
    if getattr(args, "ack", None) == "off":
        model.settings["ack"] = 2
    uart = cosim = listener = pump = None
    peers = {}
    sent = ct.c_uint64(0)
    parked_at = -1
    shown_sky = "on"
    saved_at = time.monotonic()
    try:
        model.apply(*world.now())  # before the control socket opens, so `status` is right from the start
        control = getattr(args, "control", None)
        if isinstance(control, str) and control:
            listener = socket.socket()
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(parse_control_address(control))
            listener.listen()
            listener.setblocking(False)
        on_wait = (lambda: service_control(listener, peers, model, world, timeout=0.05)) if listener else None
        uart = connect_with_retry(args.host, args.port, args.connect_timeout, on_wait)
        host, port = args.cosim.rsplit(":", 1)
        cosim = connect_with_retry(host, int(port), args.connect_timeout, on_wait)
        cosim.settimeout(None)
        pump = cosim_pump.Pump(args.library)
        grant = grant_frame(int(args.quantum_ms * 1_000_000)) if args.fast else None
        CosimClock(cosim, args.fast)
        duration = model.lib.gps_duration_ms(model.handle)
        print(f"C++ GPS: route={args.route.name}, moving={model.lib.gps_distance_m(model.handle):.1f} m, duration={duration/1000:.1f}s; world UTC={utc_text(world.utc_ns)}; noise seed={seed}", flush=True)
        while True:
            # The compiled pump runs the UART and the clock. It stops on time for both reports below.
            report_ns = world.route_start_ns + max(duration, (parked_at + 1) * 30000) * 1_000_000
            stop = run_pump(pump, model, world, cosim, uart, [listener, *peers] if listener else [], grant, report_ns, sent)
            if stop == cosim_pump.CLOSED:
                break
            if stop == cosim_pump.OTHER:
                service_control(listener, peers, model, world)
            elif stop == cosim_pump.FRAME:
                message = _decode_pb(pump.message())
                world.attached = world.attached or 5 in message  # the answer to CosimClock's registration
                held = 35 in message and not _decode_pb(message[35]).get(1, 0)
                if 1 in message or 41 in message or 9 in message or held:  # at time 0 the time itself is left out
                    if world.tick(int(message.get(1, 0)), reset=9 in message, held=held):
                        model.rebase(*world.now())
                        print(f"GPS timeline rebased; world UTC={utc_text(world.utc_ns)}", flush=True)
                    if not exchange_uart(uart, model, world.now(), sent):
                        break
                    if 41 in message and grant:
                        cosim.sendall(grant)
            route_ms = (world.utc_ns - world.route_start_ns) // 1_000_000
            if (sky := model.sky_now(world.now()[1])) != shown_sky:
                shown_sky = sky
                print(f"GPS sky: {sky} at route {route_ms/1000:.1f} s", flush=True)
            if route_ms >= duration and route_ms // 30000 != parked_at:
                parked_at = route_ms // 30000
                print(f"Parked GPS continues: sim={(world.last_sim_ns or 0)/1e9:.1f}s, UART sent={sent.value} B, world UTC={utc_text(world.utc_ns)}; clock {'held' if args.fast else 'observed'}", flush=True)
            if time.monotonic() - saved_at >= 1:
                world.save()
                model.sync_backup()
                saved_at = time.monotonic()
    finally:
        shutdown(world, model, (uart, cosim, listener, *list(peers)), sent.value)
        if pump:
            pump.close()


def exchange_uart(uart, model, now, sent):
    """What the pump does at every timestamp, for one that came in a frame of its own. False if closed."""
    while select.select([uart], [], [], 0)[0]:
        if not (incoming := uart.recv(4096)):
            return False
        model.from_firmware(incoming, *now)
    while outgoing := model.to_firmware(*now):
        uart.sendall(outgoing)
        sent.value += len(outgoing)
    return True


def run_pump(pump, model, world, cosim, uart, others, grant, report_ns, sent):
    """One stretch of the compiled pump, keeping `world` right even if a signal ends it."""
    pump.view.sim_ns = world.last_sim_ns or 0
    utc_ns = ct.c_int64(world.utc_ns)
    try:
        return pump.gps(model.handle, cosim, uart, others, 100, grant, report_ns, utc_ns, sent)
    finally:
        if pump.view.sim_ns:
            world.last_sim_ns = pump.view.sim_ns
        world.utc_ns = utc_ns.value


def shutdown(world, model, socks, sent):
    """Save the world clock, close everything and print the final line.

    The runner stops ESP-EMU first and then sends this process SIGINT. If the
    loop has already seen the closed socket and started this cleanup, that late
    SIGINT would interrupt it, skipping the world save and the `GPS stopped`
    line that scenarios use to time a power cut. Ignore SIGINT from here on.
    """
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    world.save()
    model.sync_backup()
    model.close()
    for sock in socks:
        if sock:
            sock.close()
    print(f"GPS stopped: sent={sent} B; world UTC={utc_text(world.utc_ns)}", flush=True)


def utc_text(ns):
    return datetime.fromtimestamp(ns / 1e9, timezone.utc).isoformat(timespec="milliseconds")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--cosim", required=True, help="ESP-EMU HOST:PORT (also used at normal speed)")
    parser.add_argument("--fast", action="store_true")
    parser.add_argument("--board-sim", action="store_true",
                        help="board_sim.py is running with --gps: leave the time before its start-up reset out of world UTC")
    parser.add_argument("--quantum-ms", type=float, default=25)
    parser.add_argument("--connect-timeout", type=float, default=60)
    parser.add_argument("--route", type=Path, default=ROOT / "routes/quick_trip.route")
    parser.add_argument("--world-state", type=Path, required=True)
    parser.add_argument("--library", type=Path, required=True)
    parser.add_argument("--control", help="optional loopback HOST:PORT for runtime fault control")
    parser.add_argument("--sky", choices=tuple(SKY_MODES), default="route",
                        help="override the route's own `sky` lines (default: follow the route)")
    parser.add_argument("--seed", type=int, default=0, help="GPS noise seed: the same drive with different noise")
    parser.add_argument("--fix-seconds", type=int, metavar="N",
                        help="seconds of open sky from every power-on to the first fix "
                             "(default: 2, or 33 after losing the backup)")
    parser.add_argument("--antenna", choices=("on", "off"), default="on")
    parser.add_argument("--ack", choices=("on", "off"), default="on")
    parser.add_argument("--start-utc", help="Initial world UTC (ISO-8601 with Z; fresh board only)")
    parser.add_argument("--backup-state", type=Path,
                        help="JSON file that keeps GPS backup loss across power cuts (default: backup always kept)")
    args = parser.parse_args()
    if args.start_utc:
        try:
            viewer_sim.parse_start_utc(args.start_utc)
        except ValueError as exc:
            parser.error(str(exc))
    if args.control and parse_control_address(args.control)[0] != "127.0.0.1":
        parser.error("--control must bind 127.0.0.1")
    if not 0 <= args.seed <= MAX_SEED:
        parser.error("--seed must be 0 or a positive 64-bit integer")
    if args.fix_seconds is not None and not 0 <= args.fix_seconds <= MAX_FIX_SECONDS:
        parser.error(f"--fix-seconds must be 0 to {MAX_FIX_SECONDS}")
    if not 0 < args.quantum_ms <= 1000:
        parser.error("--quantum-ms must be greater than 0 and at most 1000")
    serve(args)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except (OSError, RuntimeError, ValueError) as error:
        print(f"GPS: {error}", file=sys.stderr)
        raise SystemExit(1) from None
