#!/usr/bin/env python3
"""Build a disposable Stage 4 copy and run it locally (Linux or WSL)."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import runpy
import secrets
import shutil
import signal
import socket
import sqlite3
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_ROUTE = ROOT / "routes/quick_trip.route"
FQBN = "esp32:esp32:esp32s3:CDCOnBoot=cdc,USBMode=hwcdc,FlashSize=8M,PSRAM=enabled"
SSID, PASSWORD = "emu-wifi", "emu-wifi-pass"
SERVER = """
import json, os, sys
c = json.load(sys.stdin)
os.environ.update(INGEST_AUTH_TOKEN=c['token'], DISPLAY_TZ='UTC', INGEST_DATA_ROOT=c['data'])
sys.path.insert(0, c['app'])
import app
app.app.run(host='127.0.0.1', port=c['port'], debug=False, threaded=True, use_reloader=False)
"""


def atomic_json(path, value):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def address(port):
    return f"127.0.0.1:{port}"


def firmware_sources(source):
    """Exclude secrets BEFORE opening files; do not follow source symlinks."""
    for directory, folders, files in os.walk(source, followlinks=False):
        folders[:] = sorted(n for n in folders if n not in ("build", ".git")
                            and not (Path(directory) / n).is_symlink())
        for name in sorted(files):
            path = Path(directory) / name
            if name.lower() not in ("secrets.h", "firmware_version.h") and not path.is_symlink():
                yield path.relative_to(source), path.read_bytes()


def settings(config, enroll):
    values = dict(WIFI_SSID=SSID, WIFI_PASSWORD=PASSWORD, SERVER_HOST="10.0.2.1",
                  SERVER_PORT=config["port"], NTP_SERVER_1="", NTP_SERVER_2="",
                  AUTH_TOKEN=config["token"], DEVICE_ID="emu-01", USE_BSSID_FILTER=0)
    if enroll:
        values.update(DIAGNOSTICS_ENROLLMENT_ID="1ULL", DIAGNOSTICS_STATUS_HIGH_WATER="0ULL")
    lines = ["#pragma once"]
    for key, value in values.items():
        literal = value if key.startswith("DIAGNOSTICS_") else json.dumps(value)
        lines.append(f"#define {key} {literal}")
    # Zero placeholder, never a real router address.
    lines.append("static const uint8_t WIFI_BSSID[6] = {};")
    return "\n".join(lines) + "\n"


def stable_report(value):
    """Arduino CLI's platform/board/library arrays arrive in arbitrary order."""
    if isinstance(value, dict):
        return {key: stable_report(item) for key, item in value.items()}
    if isinstance(value, list):
        return sorted((stable_report(item) for item in value), key=lambda item: json.dumps(item, sort_keys=True))
    return value


def tracker_version(tracker):
    """Firmware version string, read without writing to the tracker."""
    # Call only the read-only version function; stamp() would write to the tracker.
    stamp = runpy.run_path(str(tracker / "tools/stamp_firmware_version.py"))
    # GIT_OPTIONAL_LOCKS=0 stops `git status` refreshing the tracker's index.
    # WSL git reading a Windows checkout must convert line endings the way
    # Windows git does, or every CRLF file looks modified (a false "-dirty").
    git_env = {"GIT_OPTIONAL_LOCKS": "0"}
    if str(tracker).startswith("/mnt/"):
        git_env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="core.autocrlf",
                       GIT_CONFIG_VALUE_0="true")
    saved_env = {name: os.environ.get(name) for name in git_env}
    os.environ.update(git_env)
    try:
        return stamp["git_version"](tracker)
    finally:
        for name, value in saved_env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def build(args, config):
    tracker = args.tracker_dir
    source = tracker / "firmware/04_trip_logger"
    if not (source / "04_trip_logger.ino").is_file():
        raise RuntimeError("TRACKER_DIR must contain firmware/04_trip_logger/04_trip_logger.ino")
    version = tracker_version(tracker)
    header = f'#pragma once\n#define FIRMWARE_VERSION_BASE "{version}"\n'
    sources = dict(firmware_sources(source))
    sources[Path("firmware_version.h")] = header.encode("ascii")
    sources[Path("secrets.h")] = settings(config, not config["enrolled"]).encode("ascii")
    cli = args.arduino_cli
    toolchain = [subprocess.check_output([cli, "version"], stderr=subprocess.STDOUT)]
    for kind in ("core", "lib"):
        report = subprocess.check_output([cli, kind, "list", "--format", "json"], stderr=subprocess.STDOUT)
        toolchain.append(json.dumps(stable_report(json.loads(report)), sort_keys=True).encode())
    digest = hashlib.sha256(FQBN.encode())
    for item in toolchain:
        digest.update(item)
    for name, data in sorted(sources.items()):
        digest.update(str(name).encode() + b"\0" + data)
    key = digest.hexdigest()
    folder = ROOT / "build" / args.board
    sketch, output = folder / "04_trip_logger", folder / "binaries"
    merged, elf = output / "04_trip_logger.ino.merged.bin", output / "04_trip_logger.ino.elf"
    cache = folder / "inputs.sha256"
    if cache.exists() and cache.read_text() == key and merged.is_file() and elf.is_file():
        print(f"Build unchanged; using cached {version}.", flush=True)
        return merged, elf
    folder.mkdir(parents=True, exist_ok=True)
    if sketch.exists():
        shutil.rmtree(sketch)
    for name, data in sources.items():
        target = sketch / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    def native(path):
        if cli.lower().endswith(".exe"):
            return subprocess.check_output(["wslpath", "-w", str(path)], text=True).strip()
        return str(path)

    print(f"Building {version}; diagnostics {'enrollment' if not config['enrolled'] else 'normal'}.", flush=True)
    subprocess.run([cli, "compile", "--fqbn", FQBN, "--export-binaries",
                    "--output-dir", native(output), "--build-path", native(folder / "objects"),
                    native(sketch)], check=True)
    if not merged.is_file() or not elf.is_file():
        raise RuntimeError("Arduino CLI did not produce the merged binary and ELF")
    cache.write_text(key)
    return merged, elf


def install_firmware(merged, flash):
    fresh = merged.read_bytes()
    if not flash.exists():
        shutil.copyfile(merged, flash)
        return
    saved = bytearray(flash.read_bytes())
    # Refuse a changed bootloader/partition layout rather than lose saved data.
    if len(saved) != len(fresh) or saved[:0x9000] != fresh[:0x9000]:
        raise RuntimeError("Saved flash has a different bootloader/layout; use a new --board or --fresh")
    apps = []
    for offset in range(0x8000, 0x8C00, 32):
        magic, kind, _, start, size = struct.unpack_from("<HBBII", fresh, offset)
        if magic != 0x50AA:
            break
        if kind == 0:
            apps.append((start, size))
    if len(apps) != 1:
        raise RuntimeError("Expected exactly one app partition in the Stage 4 image")
    start, size = apps[0]
    if not (0x10000 <= start < start + size <= len(fresh)):
        raise RuntimeError("Invalid application partition bounds")
    saved[start:start + size] = fresh[start:start + size]
    temporary = flash.with_suffix(".tmp")
    temporary.write_bytes(saved)
    temporary.replace(flash)


def stop(process):
    if process and process.poll() is None:
        process.send_signal(signal.SIGINT)
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            raise RuntimeError("Process did not stop cleanly; flash persistence is unverified") from None


def send_command(port, command):
    with socket.create_connection(("127.0.0.1", port), timeout=2) as sock:
        sock.sendall(command.encode("utf-8") + b"\n")
        return sock.makefile().readline().strip()


class Session:
    def __init__(self, state, token):
        self.events = queue.Queue()
        self.processes = []
        self.readers = []
        self.token = token
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
        self.log = (state / "logs" / f"{stamp}.log").open("a", encoding="utf-8")

    def start(self, name, command, **kwargs):
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   text=True, bufsize=1, start_new_session=True, **kwargs)
        self.processes.append(process)

        def read():
            for line in process.stdout:
                self.events.put((name, line.rstrip()))
            process.stdout.close()

        reader = threading.Thread(target=read, daemon=True)
        self.readers.append(reader)
        reader.start()
        return process

    def write(self, name, line):
        line = line.replace(self.token, "[token]")
        text = f"{datetime.now(timezone.utc).isoformat(timespec='milliseconds')} [{name}] {line}"
        print(text, flush=True)
        self.log.write(text + "\n")
        self.log.flush()

    def close(self):
        errors = []
        for process in reversed(self.processes):
            try:
                stop(process)
            except RuntimeError as error:
                errors.append(str(error))
        for reader in self.readers:
            reader.join(timeout=2)
        while not self.events.empty():
            self.write(*self.events.get_nowait())
        self.log.close()
        if errors:
            raise RuntimeError("; ".join(errors))


def wait_health(server, port):
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if server.poll() is not None:
            raise RuntimeError("Local ingest server exited; see the run log")
        try:
            with urllib.request.urlopen(f"http://{address(port)}/health", timeout=1) as response:
                if response.status == 200:
                    return
        except (OSError, urllib.error.URLError):
            time.sleep(0.1)
    raise RuntimeError("Local ingest /health did not become ready")


def enrolled(data):
    path = data / "diagnostics/events.db"
    if not path.exists():
        return False
    try:
        with sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True) as db:
            row = db.execute("SELECT status_sequence FROM devices WHERE device_id='emu-01'").fetchone()
            return bool(row and row[0] and row[0] > 0)
    except sqlite3.OperationalError:
        return False  # Server may still be creating its schema or writing a snapshot.


def run(args, state, config, merged, elf):
    data, flash = state / "data", state / "flash.bin"
    install_firmware(merged, flash)
    sd = state / "sd.img"
    if not sd.exists():
        subprocess.run([sys.executable, str(ROOT / "esp-emu/mkfat32.py"), "create",
                        str(sd), "--size-mib", "256"], check=True)
    data.mkdir(exist_ok=True)
    ports = set()
    while len(ports) < 4:
        candidate = free_port()
        if candidate != config["port"]:
            ports.add(candidate)
    uart, control, cosim, board_control = sorted(ports)
    session = Session(state, config["token"])
    board = emu = gps = None
    previous = set(data.rglob("*.gpx"))
    start = time.monotonic()
    uploaded_at = None

    def boot():
        gps_args = [sys.executable, "-u", str(ROOT / "esp-emu/gps_sim.py"),
                    "--port", str(uart), "--connect-timeout", "60", "--cosim", address(cosim),
                    "--route", str(args.route), "--library", str(args.gps_library),
                    "--world-state", str(state / "world.json")]
        if args.fast:
            gps_args += ["--fast"]
        gps_process = session.start("gps", gps_args)
        command = [str(args.esp_emu), "--chip", "esp32s3", "--firmware", str(flash),
                   "--elf", str(elf), "--save-state", "--no-panic-intercept", "--psram-size", "8M",
                   "--console", "usb-jtag", "--net", "user,net=10.0.2.0/24",
                   "--wifi-ssid", SSID, "--wifi-password", PASSWORD, "--sd", f"{sd},cs=47",
                   "--uart1-tcp", address(uart), "--control-tcp", address(control),
                   "--log-file", str(state / "logs/esp-emu.log")]
        command += ["--cosim-tcp", address(cosim)]
        if not args.board_sim:
            command += ["--cosim-board", str(ROOT / "esp-emu/board.json")]
        return session.start("serial", command, stdin=subprocess.DEVNULL), gps_process

    try:
        server = session.start("server", [str(args.server_python), "-B", "-u", "-c", SERVER],
                               stdin=subprocess.PIPE, cwd=str(ROOT))
        json.dump(dict(token=config["token"], data=str(data), port=config["port"],
                       app=str(args.tracker_dir / "server/mileage-ingest")), server.stdin)
        server.stdin.close()
        wait_health(server, config["port"])
        print(f"Local ingest ready: http://{address(config['port'])}; trips: {data}", flush=True)
        if args.board_sim:
            command = [sys.executable, "-u", str(ROOT / "esp-emu/board_sim.py"),
                       "--cosim", address(cosim), "--control", address(board_control),
                       "--state", str(state / "board.json")]
            board = session.start("board", command)
        emu, gps = boot()

        def keyboard():
            for line in sys.stdin:
                session.events.put(("input", line.strip()))

        threading.Thread(target=keyboard, daemon=True).start()
        print("Commands: reset, quit" + (", or board commands (usb off/on, power short)." if board else "."), flush=True)
        while True:
            try:
                name, line = session.events.get(timeout=0.2)
            except queue.Empty:
                name, line = "", ""
            if name == "input":
                if line == "quit":
                    break
                try:
                    if line == "reset" and emu:
                        session.write("control", send_command(control, "reset --soft"))
                    elif board and line:
                        session.write("control", send_command(board_control, line))
                    elif line:
                        session.write("control", "No board process for this command.")
                except OSError as error:
                    session.write("control", f"Command failed: {error}")
            elif name:
                session.write(name, line)
                if name == "board":
                    try:
                        event = json.loads(line).get("event")
                    except (ValueError, AttributeError):
                        event = None
                    if event == "power_off" and emu:
                        stop(emu)
                        stop(gps)
                        emu = gps = None
                    elif event == "power_on" and emu is None:
                        emu, gps = boot()
            if server.poll() is not None or (board and board.poll() is not None):
                raise RuntimeError("A required helper exited; see the run log")
            if emu and emu.poll() is not None:
                raise RuntimeError(f"ESP-EMU exited ({emu.returncode}); see the run log")
            if gps and gps.poll() not in (None, 0):
                raise RuntimeError("GPS process failed; see the run log")
            complete = [p for p in set(data.rglob("*.gpx")) - previous if p.with_suffix(".json").is_file()]
            if args.until_upload and complete and enrolled(data):
                uploaded_at = uploaded_at or time.monotonic()
                if time.monotonic() - uploaded_at > 3:
                    session.write("runner", f"Uploaded {complete[-1].name} and JSON; diagnostics snapshot accepted.")
                    break
            if args.timeout and time.monotonic() - start > args.timeout:
                raise RuntimeError("Run timeout reached before quit/upload completion")
    finally:
        try:
            session.close()
        finally:
            if enrolled(data):
                config["enrolled"] = True
                atomic_json(state / "run.json", config)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tracker-dir", type=Path, default=os.environ.get("TRACKER_DIR", ROOT.parent / "esp32-gps-mileage-tracker"))
    parser.add_argument("--board", default="emu-01", help="Name of the independent state/build folder")
    parser.add_argument("--fresh", action="store_true")
    parser.add_argument("--yes", action="store_true", help="Confirm --fresh deletion")
    parser.add_argument("--fast", action="store_true", help="Use the co-simulation clock for GPS epochs")
    parser.add_argument("--route", type=Path, default=DEFAULT_ROUTE)
    parser.add_argument("--tools-python", type=Path, default=os.environ.get("EMU_TOOLS_PYTHON"),
                        help="Python venv with ziglang when no system C++ compiler is installed")
    parser.add_argument("--board-sim", action="store_true", help="Use board_sim.py instead of fixed board.json")
    parser.add_argument("--until-upload", action="store_true", help="Exit after a new GPX+JSON and diagnostics snapshot")
    parser.add_argument("--timeout", type=float, default=0, help="Wall seconds; 0 keeps running until quit")
    parser.add_argument("--arduino-cli", default=os.environ.get("ARDUINO_CLI", "arduino-cli"))
    parser.add_argument("--server-python", type=Path, default=os.environ.get("SERVER_PYTHON", Path.home() / "venv-mileage/bin/python"))
    parser.add_argument("--esp-emu", type=Path, default=os.environ.get("ESP_EMU", Path.home() / "esp-emu-1.5.0/esp-emu-1.5.0-x86_64-unknown-linux-gnu/esp-emu"))
    args = parser.parse_args()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", args.board):
        parser.error("--board must use 1-32 lowercase letters, digits, underscores or hyphens")
    if args.board_sim and not (ROOT / "esp-emu/board_sim.py").is_file():
        parser.error("board_sim.py is not installed yet")
    args.tracker_dir = args.tracker_dir.expanduser().resolve()
    args.route = args.route.expanduser().resolve()
    if not args.route.is_file():
        parser.error("--route must name an existing route file")
    # Resolving the venv's Python symlink would bypass its site-packages.
    args.server_python = Path(os.path.abspath(args.server_python.expanduser()))
    args.esp_emu = args.esp_emu.expanduser().resolve()
    if not shutil.which(args.arduino_cli):
        windows = Path("/mnt/c/Program Files/Arduino IDE/resources/app/lib/backend/resources/arduino-cli.exe")
        if args.arduino_cli == "arduino-cli" and windows.is_file():
            args.arduino_cli = str(windows)
        else:
            parser.error("Set ARDUINO_CLI or --arduino-cli to the compiler executable")
    state = ROOT / "state" / args.board
    # Lock outside the deletable state tree: two sessions must never share flash.
    import fcntl
    state.parent.mkdir(exist_ok=True)
    with (state.parent / f".{args.board}.lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.error("This board is already running; choose another --board")
        if state.is_symlink() or (ROOT / "build" / args.board).is_symlink():
            parser.error("State/build board folders must not be symlinks")
        if args.fresh and state.exists():
            if not args.yes and input(f"Delete saved flash, SD, token, trips and logs for {args.board}? [y/N] ").lower() != "y":
                return 0
            shutil.rmtree(state)
        (state / "logs").mkdir(parents=True, exist_ok=True)
        os.chmod(state, 0o700)
        path = state / "run.json"
        if path.exists():
            config = json.loads(path.read_text())
        else:
            if any((state / name).exists() for name in ("flash.bin", "sd.img", "data")):
                parser.error("Run settings are missing from existing state; restore them or choose --fresh")
            config = dict(port=free_port(), token=secrets.token_hex(32), enrolled=False)
            atomic_json(path, config)
        # Reusing the saved port permits build caching; refuse contention before compiling.
        with socket.socket() as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind(("127.0.0.1", config["port"]))
        gps_module = runpy.run_path(str(ROOT / "esp-emu/gps_sim.py"))
        args.gps_library = gps_module["build_library"](args.tools_python)
        merged, elf = build(args, config)
        run(args, state, config, merged, elf)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130) from None
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"Runner: {error}", file=sys.stderr)
        raise SystemExit(1) from None
