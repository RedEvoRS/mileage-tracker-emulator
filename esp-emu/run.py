#!/usr/bin/env python3
"""Build a disposable Stage 4 copy and run it locally (Linux or WSL)."""

import argparse
from contextlib import closing, suppress
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import queue
import random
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
import tempfile
import threading
import time
import urllib.error
import urllib.request

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import card_swap
import gdb_wifi
import gps_sim
import viewer_sim
import web_ui

ROOT = Path(__file__).resolve().parents[1]


DEFAULT_ROUTE = ROOT / "routes/quick_trip.route"
FQBN = "esp32:esp32:esp32s3:CDCOnBoot=cdc,USBMode=hwcdc,FlashSize=8M,PSRAM=enabled"
SSID, SSID_OFF, PASSWORD = "emu-wifi", "emu-wifi-off", "emu-wifi-pass"
WRONG_TOKEN = "emu-wrong-token"
FLASH_NAME = "flash.bin"
CHECKPOINT_NAME = "flash.ckpt"
CHECKPOINT_TMP_NAME = "flash.ckpt.tmp"
# Compile-time defines from --define: a plain name, optionally =<decimal number>.
DEFINE_PATTERN = re.compile(r"[A-Z][A-Z0-9_]{0,63}(=[0-9]{1,10})?")
FLASH_BACKUP_NAME = "flash.bin.bak"
GPS_BACKUP_NAME = "gps_backup.json"
RUNNING_MARKER_NAME = "flash.running"
DEFAULT_CHECKPOINT_SECONDS = 5.0
BOARD_COMMANDS = frozenset({"usb", "boot", "battery", "battery-mv", "die", "air", "rtc"})
# Terminal colour and cursor codes (CSI sequences), e.g. Werkzeug's coloured log lines (#24).
ANSI_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
COMPILE_LOG_NAME = "compile.log"
# GCC and linker diagnostics: "file:line[:col]: [fatal ]error: message".
COMPILER_ERROR = re.compile(r":\d+(?::\d+)?: (?:fatal )?error: ")
SERVER = """
import json, os, sys, time
c = json.load(sys.stdin)
os.environ.update(INGEST_AUTH_TOKEN=c['token'], DISPLAY_TZ=c.get('display_tz', 'UTC'), INGEST_DATA_ROOT=c['data'])
sys.path.insert(0, c['app'])
import app
if c.get('error_status'):
    from flask import request
    code = int(c['error_status'])
    @app.app.before_request
    def _fault_error():
        if request.path != '/health':
            request.get_data(cache=False)
            return ('simulated server error', code)
handler = None
if c.get('upload_gate'):
    from pathlib import Path
    import time
    from werkzeug.serving import WSGIRequestHandler

    class PacedUploadReply(WSGIRequestHandler):
        def end_headers(self):
            if self.command == 'POST' and self.path == '/upload':
                try:
                    release = float(Path(c['upload_gate']).read_text())
                except (FileNotFoundError, ValueError):
                    release = 0
                release = min(release, time.monotonic() + 12)
                while time.monotonic() < release:
                    self.send_header('X-Emulator-Wait', '1')
                    self.flush_headers()
                    time.sleep(min(0.2, max(0.0, release - time.monotonic())))
            super().end_headers()

    handler = PacedUploadReply
delay_s = float(c.get('delay_seconds') or 0)
if delay_s > 0:
    from flask import request
    @app.app.after_request
    def _fault_delay(response):
        if request.path == '/upload':
            time.sleep(delay_s)
        return response
# Single-threaded so ingest's SIGALRM-bounded body drain runs on the main thread
# (matching Gunicorn sync workers) and 401 replies do not reset large uploads.
app.app.run(host='127.0.0.1', port=c['port'], debug=False, threaded=False, use_reloader=False, request_handler=handler)
"""


def atomic_json(path, value):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


PORTS = range(20000, 32000)  # below the ones Linux and macOS give out by themselves
port_claims = None  # open for as long as this process runs
claimed_ports = set()


def claim_port(port):
    """Keep other runners on this PC off a port until this process ends. False if another one has it.

    A port is picked well before anything listens on it, so looking free is not enough.
    """
    global port_claims
    if os.name != "nt":  # Windows only runs the tests
        import fcntl
        if port_claims is None:
            port_claims = open(Path(tempfile.gettempdir()) / f"mileage-emulator-ports-{os.getuid()}", "a+b")
        try:
            fcntl.lockf(port_claims, fcntl.LOCK_EX | fcntl.LOCK_NB, 1, port)  # one byte per port
        except (BlockingIOError, PermissionError):
            return False
    claimed_ports.add(port)
    return True


def release_port(port):
    claimed_ports.discard(port)
    if port_claims is not None:
        import fcntl
        fcntl.lockf(port_claims, fcntl.LOCK_UN, 1, port)


def free_port():
    saved = set()  # other boards come back to theirs
    for path in (ROOT / "state").glob("*/run.json"):
        with suppress(OSError, ValueError, KeyError, TypeError):
            saved.add(json.loads(path.read_text(encoding="utf-8"))["port"])
    for port in random.sample(PORTS, len(PORTS)):
        if port in saved or port in claimed_ports or not claim_port(port):
            continue
        with suppress(OSError), socket.socket() as sock:
            sock.bind(("127.0.0.1", port))
            return port
        release_port(port)  # another program is using it
    raise RuntimeError(f"no free port from {PORTS[0]} to {PORTS[-1]}")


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


class BuildError(RuntimeError):
    """A failed firmware compile; the message names its first error and full log."""

    def __init__(self, code, first_error, log):
        self.code, self.first_error, self.log = code, first_error, log
        super().__init__(f"Firmware build failed (compiler exit {code})\n"
                         f"Build error: {first_error}\nBuild log: {log}")


def cli_output(command):
    """Output of an Arduino CLI query; on failure, say what the CLI printed."""
    try:
        return subprocess.check_output(command, stderr=subprocess.STDOUT)
    except subprocess.CalledProcessError as exc:
        text = exc.output.decode("utf-8", "replace").strip().splitlines()[-5:] if exc.output else []
        detail = "; ".join(line.strip() for line in text if line.strip()) or "no output"
        raise RuntimeError(f"{Path(command[0]).name} {' '.join(command[1:])} exited {exc.returncode}: {detail}") from None


def run_logged(command, log):
    """Run command, echoing its combined output live and saving all of it to log."""
    log.parent.mkdir(parents=True, exist_ok=True)
    # Its own process group, so stopping the runner can stop the compilers it started too.
    with log.open("wb") as saved, subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                                   start_new_session=True) as process:
        try:
            for raw in process.stdout:
                saved.write(raw)
                saved.flush()
                sys.stdout.write(raw.decode("utf-8", "replace"))
                sys.stdout.flush()
            return process.wait()
        except BaseException:
            stop_group(process)
            raise


def stop_group(process):
    """End a process started in its own group, and everything still running in that group."""
    if not hasattr(os, "killpg"):  # Windows, where only the tests run this
        process.kill()
        process.wait()
        return
    for number in (signal.SIGTERM, signal.SIGKILL):
        with suppress(ProcessLookupError):
            os.killpg(process.pid, number)
        with suppress(subprocess.TimeoutExpired):
            process.wait(timeout=5)


def first_build_error(log):
    """The most useful single line of a failed compile's saved output."""
    try:
        lines = [ANSI_ESCAPE.sub("", line).strip() for line in log.read_text("utf-8", "replace").splitlines()]
    except OSError:
        return "compiler output could not be read"
    lines = [line for line in lines if line]
    for found in (lambda line: COMPILER_ERROR.search(line),
                  lambda line: re.search(r"\berror\b", line, re.IGNORECASE) and not line.startswith("Error during build"),
                  lambda line: line.startswith("Error during build")):
        match = next((line for line in lines if found(line)), None)
        if match:
            return match
    return lines[-1] if lines else "the compiler printed nothing"


def build_root():
    """Firmware build output; a Linux disk in WSL builds much faster."""
    return Path(os.environ.get("EMU_BUILD_ROOT", ROOT / "build")).expanduser().resolve()


def build(args, config, *, variant=None):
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
    toolchain = [cli_output([cli, "version"])]
    for kind in ("core", "lib"):
        report = cli_output([cli, kind, "list", "--format", "json"])
        toolchain.append(json.dumps(stable_report(json.loads(report)), sort_keys=True).encode())
    digest = hashlib.sha256(FQBN.encode())
    for item in toolchain:
        digest.update(item)
    for name, data in sorted(sources.items()):
        digest.update(str(name).encode() + b"\0" + data)
    defines = sorted(set(getattr(args, "define", None) or ()))
    if defines:  # Only hash when set, so boards without bench flags keep their cache.
        digest.update(b"defines\0" + " ".join(defines).encode("ascii"))
    key = digest.hexdigest()
    folder = build_root() / args.board
    if variant:
        folder = folder / variant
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

    bench = f"; bench defines: {' '.join(defines)}" if defines else ""
    print(f"Building {version}; diagnostics {'enrollment' if not config['enrolled'] else 'normal'}{bench}.", flush=True)
    # Same switch as the tracker's documented bench builds (firmware/README.md).
    extra = ["--build-property", "compiler.cpp.extra_flags=" + " ".join(f"-D{d}" for d in defines)] if defines else []
    log = folder / COMPILE_LOG_NAME
    code = run_logged([cli, "compile", "--fqbn", FQBN, "--export-binaries", *extra,
                       "--output-dir", native(output), "--build-path", native(folder / "objects"),
                       native(sketch)], log)
    if code != 0:
        raise BuildError(code, first_build_error(log), log)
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


def format_age(seconds):
    seconds = max(0.0, float(seconds))
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes, rem = divmod(int(round(seconds)), 60)
    if minutes < 60:
        return f"{minutes}m {rem}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes}m"


def save_checkpoint(state, flash, emu_control):
    """Snapshot running flash via ESP-EMU read-region into flash.ckpt atomically."""
    size = flash.stat().st_size
    if size <= 0:
        raise RuntimeError(f"{FLASH_NAME} is empty")
    tmp = state / CHECKPOINT_TMP_NAME
    target = state / CHECKPOINT_NAME
    tmp.unlink(missing_ok=True)
    try:
        # Pass a relative filename (ESP-EMU runs with cwd=state) so spaces in
        # parent directories do not break ESP-EMU's whitespace-split control channel.
        reply = emu_control(f"read-region 0 {size} {tmp.name}")
        if not reply.startswith("ok"):
            raise RuntimeError(reply or "no reply from ESP-EMU")
        if not tmp.is_file() or tmp.stat().st_size != size:
            raise RuntimeError(f"checkpoint size did not match {FLASH_NAME}")
        tmp.replace(target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return target


def recover_flash(state, *, now=None):
    """Restore flash.bin from flash.ckpt if the previous run ended uncleanly."""
    for leftover in (CHECKPOINT_TMP_NAME, f"{FLASH_NAME}.tmp", f"{FLASH_BACKUP_NAME}.tmp"):
        (state / leftover).unlink(missing_ok=True)
    marker = state / RUNNING_MARKER_NAME
    if not marker.exists():
        return None
    flash = state / FLASH_NAME
    checkpoint = state / CHECKPOINT_NAME
    backup = state / FLASH_BACKUP_NAME
    flash_stat = flash.stat() if flash.is_file() else None
    has_flash = bool(flash_stat and flash_stat.st_size > 0)
    if not checkpoint.is_file() or checkpoint.stat().st_size == 0:
        marker.unlink(missing_ok=True)
        action = f"keeping {FLASH_NAME}" if has_flash else "starting from built firmware"
        return f"Previous run ended uncleanly, but no flash checkpoint was found; {action}."
    ckpt_stat = checkpoint.stat()
    if has_flash:
        if ckpt_stat.st_mtime_ns <= flash_stat.st_mtime_ns:
            marker.unlink(missing_ok=True)
            return f"Previous run ended uncleanly, but {FLASH_NAME} is newer than {CHECKPOINT_NAME}; keeping {FLASH_NAME}."
        if ckpt_stat.st_size != flash_stat.st_size:
            marker.unlink(missing_ok=True)
            return (f"Previous run ended uncleanly, but {CHECKPOINT_NAME} size does not match {FLASH_NAME}; "
                    f"keeping {FLASH_NAME}.")
        backup_tmp = state / f"{FLASH_BACKUP_NAME}.tmp"
        shutil.copy2(flash, backup_tmp)
        backup_tmp.replace(backup)
    flash_tmp = state / f"{FLASH_NAME}.tmp"
    shutil.copyfile(checkpoint, flash_tmp)
    flash_tmp.replace(flash)
    marker.unlink(missing_ok=True)
    age = format_age((time.time() if now is None else now) - ckpt_stat.st_mtime)
    if has_flash:
        return (f"Previous run ended uncleanly; restored {FLASH_NAME} from {CHECKPOINT_NAME} "
                f"({age} old; old {FLASH_NAME} backed up to {FLASH_BACKUP_NAME}).")
    return f"Previous run ended uncleanly; restored missing {FLASH_NAME} from {CHECKPOINT_NAME} ({age} old)."


def pdeathsig_command(command):
    """Ask Linux to send SIGINT to a helper if the runner dies abruptly."""
    if sys.platform.startswith("linux"):
        setpriv = shutil.which("setpriv")
        if setpriv:
            return [setpriv, "--pdeathsig", "INT", "--", *command]
    return list(command)


def acquire_board_lock(lock_file, wait_seconds=3.0):
    """Acquire the per-board lock, waiting briefly for dying helpers to finish saving."""
    import fcntl
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)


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


def stop_on_signals():
    """Shut down on SIGTERM or SIGHUP the same way as Ctrl+C.

    ESP-EMU saves flash only when it exits on SIGINT, so a runner that dies
    without Session.close() loses the run's flash writes (#16, #17). The first
    signal starts the clean shutdown; later ones are ignored so it can finish.

    SIGINT gets Python's normal handler even if the runner was started with
    it ignored (a background job in a script, some supervisors). Helpers
    inherit an ignored SIGINT, and stop() relies on SIGINT reaching them.
    """
    signal.signal(signal.SIGINT, signal.default_int_handler)
    numbers = [getattr(signal, name) for name in ("SIGTERM", "SIGHUP") if hasattr(signal, name)]

    def interrupt(signum, frame):
        for number in numbers:
            signal.signal(number, signal.SIG_IGN)
        raise KeyboardInterrupt

    for number in numbers:
        signal.signal(number, interrupt)


def send_command(port, command, timeout=2):
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
        sock.sendall(command.encode("utf-8") + b"\n")
        return sock.makefile().readline().strip()


class Session:
    def __init__(self, state, token, lock_fd=None, on_write=None, redactions=()):
        self.events = queue.Queue()
        self.processes = []
        self.readers = []
        self.token = token
        self.redactions = [item for item in redactions if item]
        self.lock_fd = lock_fd
        self.on_write = on_write
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
        self.log = (state / "logs" / f"{stamp}.log").open("a", encoding="utf-8")

    def start(self, name, command, **kwargs):
        # Must be called from the main thread: PR_SET_PDEATHSIG tracks the spawning thread.
        if self.lock_fd is not None and os.name != "nt":
            kwargs["pass_fds"] = (*kwargs.get("pass_fds", ()), self.lock_fd)
        process = subprocess.Popen(pdeathsig_command(command), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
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
        line = ANSI_ESCAPE.sub("", line).replace(self.token, "[token]")
        for secret in self.redactions:
            line = line.replace(secret, "[secret]")
        ts = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        text = f"{ts} [{name}] {line}"
        try:
            print(text, flush=True)
        except OSError:
            pass  # The terminal is gone (window closed); keep logging and shutting down.
        self.log.write(text + "\n")
        self.log.flush()
        if self.on_write is not None:
            self.on_write(ts, name, line)

    def stop_process(self, process):
        try:
            stop(process)
        finally:
            if process in self.processes:
                self.processes.remove(process)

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
            name, payload = self.events.get_nowait()
            if name == "web_command":
                payload.reply = "error runner shutting down"
                payload.done.set()
            elif name:
                self.write(name, payload)
        self.log.close()
        if errors:
            raise RuntimeError("; ".join(errors))


def wait_health(server, port, label="Local ingest"):
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if server.poll() is not None:
            raise RuntimeError(f"{label} exited; see the run log")
        try:
            with urllib.request.urlopen(f"http://{address(port)}/health", timeout=1) as response:
                if response.status == 200:
                    return
        except (OSError, urllib.error.URLError):
            time.sleep(0.1)
    raise RuntimeError(f"{label} /health did not become ready")


def enrolled(data):
    path = data / "diagnostics/events.db"
    if not path.exists():
        return False
    try:
        # closing(): a bare `with connect()` only ends a transaction and leaves
        # the file open; this runs once a second during a run.
        with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
            row = db.execute("SELECT status_sequence FROM devices WHERE device_id='emu-01'").fetchone()
            return bool(row and row[0] and row[0] > 0)
    except sqlite3.OperationalError:
        return False  # Server may still be creating its schema or writing a snapshot.


def record_enrollment(config, state, data):
    """Save enrollment in run.json as soon as the local server holds a snapshot.

    Called during the run, not only at exit, so a killed runner does not
    rebuild with the one-use enrollment settings again (#23).
    """
    if config.get("enrolled") or not enrolled(data):
        return False
    config["enrolled"] = True
    atomic_json(state / "run.json", config)
    return True


def server_payload(config, data, app_dir, token_ok=True, error_status=0, delay_seconds=0.0):
    payload = dict(token=config["token"] if token_ok else WRONG_TOKEN,
                   data=str(data), port=config["port"], app=str(app_dir),
                   display_tz=config.get("display_tz", "UTC"),
                   error_status=int(error_status))
    if delay_seconds:
        payload["delay_seconds"] = float(delay_seconds)
    return payload


def gps_command(args, state, uart, cosim, gps_control, gps_state, *, start_utc=None):
    command = [sys.executable, "-u", str(ROOT / "esp-emu/gps_sim.py"),
               "--port", str(uart), "--connect-timeout", "60", "--cosim", address(cosim),
               "--control", address(gps_control),
               "--sky", gps_state["sky"], "--antenna", gps_state["antenna"], "--ack", gps_state["ack"],
               "--route", str(args.route), "--library", str(args.gps_library),
               "--world-state", str(state / "world.json"), "--backup-state", str(state / GPS_BACKUP_NAME)]
    if args.fast:
        command += ["--fast"]
    if args.board_sim:
        command += ["--board-sim"]
    if seed := getattr(args, "gps_seed", 0):
        command += ["--seed", str(seed)]
    if (fix_seconds := getattr(args, "gps_fix_seconds", None)) is not None:
        command += ["--fix-seconds", str(fix_seconds)]
    if start_utc:
        command += ["--start-utc", start_utc]
    return command


def advance_clocks(state, target_ns, *, wall_ns=time.time_ns):
    """Move a powered-off board's GPS world clock and backup RTC forward to target_ns.

    It is as if the board had sat unpowered until then: both clocks move by the
    same amount, so an RTC that was off by some seconds stays off by them.
    Refuses to move the world clock backwards.
    """
    now = wall_ns()
    world_path = state / "world.json"
    world = json.loads(world_path.read_text(encoding="utf-8"))
    current = world["utc_ns"] + max(0, now - world["saved_wall_ns"])
    if target_ns < current:
        raise ValueError(f"--advance-to is {(current - target_ns) / 1e9:.1f} s behind this board's world clock")
    world.update(utc_ns=int(target_ns), saved_wall_ns=now)
    atomic_json(world_path, world)
    board_path = state / "board.json"
    if board_path.exists():
        board = json.loads(board_path.read_text(encoding="utf-8"))
        rtc = board["rtc"]
        if not rtc["registers"][0] & 0x20:  # a stopped RTC (STOP bit) stays where it is
            elapsed = max(0, round((now / 1e9 - board["saved_wall"]) * 1e9))
            rtc["utc_ns"] = int(rtc["utc_ns"]) + elapsed + (int(target_ns) - current)
        board["saved_wall"] = now / 1e9
        atomic_json(board_path, board)


def board_command(args, state, cosim, board_control, gps_control, *, start_utc=None):
    command = [sys.executable, "-u", str(ROOT / "esp-emu/board_sim.py"),
               "--cosim", address(cosim), "--control", address(board_control), "--gps", address(gps_control),
               "--library", str(args.gps_library), "--state", str(state / "board.json")]
    if start_utc:
        command += ["--start-utc", start_utc]
    return command


def emu_command(args, state, flash, elf, sd, uart, control, cosim, *,
                sd_inserted=True, wifi_on=True, gdb_port=None):
    ssid = SSID if (wifi_on or gdb_port is not None) else SSID_OFF
    command = [str(args.esp_emu), "--chip", "esp32s3", "--firmware", str(flash),
               "--elf", str(elf), "--save-state", "--no-panic-intercept", "--psram-size", "8M",
               "--console", "usb-jtag", "--net", "user,net=10.0.2.0/24",
               "--wifi-ssid", ssid, "--wifi-password", PASSWORD,
               "--uart1-tcp", address(uart), "--control-tcp", address(control),
               "--log-file", str(state / "logs/esp-emu.log"), "--cosim-tcp", address(cosim)]
    if gdb_port is not None:
        command += ["--gdb", str(gdb_port)]
    if sd_inserted:
        command += ["--sd", f"{sd},cs=47"]
    if not args.board_sim:
        command += ["--cosim-board", str(ROOT / "esp-emu/board.json")]
    return command


class Controller:
    """Typed runner command handler shared by the console and web UI."""

    def __init__(self, *, sd_path, has_board, emu_running, emu_control, gps_control,
                 board_control, stop_server, start_server, power_cut,
                 power_cut_hold=None, power_resume=None, inspect_chip=None, select_firmware=None,
                 wifi_control=None, wifi_fallback_reason=None, usb_on=True, sd_inserted=True,
                 reseat_hold_ms=card_swap.RESEAT_HOLD_MS, card_guard=None, notify=print,
                 sleep=time.sleep, clock=time.monotonic, gps_backup_path=None):
        self.sd_path = Path(sd_path)
        self.gps_backup_path = Path(gps_backup_path) if gps_backup_path else None
        self.has_board = bool(has_board)
        self._emu_running = emu_running
        self._emu_control = emu_control
        self._gps_control = gps_control
        self._board_control = board_control
        self._stop_server = stop_server
        self._start_server = start_server
        self._power_cut = power_cut
        self._power_cut_hold = power_cut_hold
        self._power_resume = power_resume
        self._inspect_chip = inspect_chip
        self._select_firmware = select_firmware
        self._wifi_control = wifi_control
        self._wifi_fallback_reason = wifi_fallback_reason
        self.usb_on = bool(usb_on)
        self.boot_held = False
        self.cut_held = False
        self.sd_inserted = bool(sd_inserted)
        self.wifi_on = True
        if wifi_control is not None:
            self.wifi_note = "applies now via GDB hook (--gdb-wifi)"
        elif wifi_fallback_reason:
            self.wifi_note = f"applies at next ESP-EMU restart (fallback: {wifi_fallback_reason})"
        else:
            self.wifi_note = "applies at next ESP-EMU restart (pass --gdb-wifi for same-boot)"
        self.server_up = True
        self.server_token_ok = True
        self.server_error = False
        self.server_delay_s = 0.0
        self.gps_state = {"sky": "route", "antenna": "on", "ack": "on"}
        self.route_sky = "on"  # what the route's `sky` lines last gave, for the web page
        self.quit_requested = False
        # Card swaps: `sd reseat` keeps the card out this many emulated ms (issue #39), and the
        # guard puts sector 0 back if the card model zeroes it after an insertion.
        self.reseat_hold_ms = int(reseat_hold_ms)
        self.card_guard = card_guard or card_swap.BootSectorGuard(
            self.sd_path, notify=lambda message: notify(message))
        self._sleep = sleep
        self._clock = clock

    def snapshot(self, *, board="", powered=True):
        return {
            "board": board,
            "has_board": self.has_board,
            "powered": bool(powered),
            "usb_on": self.usb_on,
            "boot_held": self.boot_held,
            "sd_inserted": self.sd_inserted,
            "wifi_on": self.wifi_on,
            "wifi_live": self._wifi_control is not None,
            "wifi_note": self.wifi_note,
            "server_up": self.server_up,
            "server_token_ok": self.server_token_ok,
            "server_error": self.server_error,
            "server_delay_s": self.server_delay_s,
            "gps_sky": self.route_sky if self.gps_state["sky"] == "route" else self.gps_state["sky"],
            "gps_antenna": self.gps_state["antenna"],
            "gps_ack": self.gps_state["ack"],
        }

    def _server_note(self):
        notes = []
        if not self.server_token_ok:
            notes.append("token=wrong")
        if self.server_error:
            notes.append("error=503")
        if self.server_delay_s > 0:
            notes.append(f"delay={self.server_delay_s:g}s")
        return f" ({', '.join(notes)})" if notes else ""

    def _start_server_with_state(self):
        if self.server_delay_s > 0:
            self._start_server(self.server_token_ok, 503 if self.server_error else 0, self.server_delay_s)
        else:
            self._start_server(self.server_token_ok, 503 if self.server_error else 0)

    def _restart_server(self):
        try:
            self._stop_server()
        finally:
            self.server_up = False
        self._start_server_with_state()
        self.server_up = True

    def execute(self, raw_line):
        text = (raw_line or "").strip()
        if not text:
            return ""
        words = text.lower().split()
        try:
            return self._dispatch(words)
        except (OSError, RuntimeError, ValueError) as error:
            return f"error {error}"

    def _board_reply(self, words):
        command = " ".join(words)
        reply = self._board_control(command) or "error no reply from board"
        # board_sim.py answers most commands with a bare "ok"; name the command (#25).
        return f"ok {command}" if reply == "ok" else reply

    def _hold_card_out(self, hold_ms):
        """Keep the ejected card out for `hold_ms` emulated ms, measured on the GPS model's clock.

        Returns (emulated ms held, whether the hold was met). Gives up after a wall deadline
        so a stalled clock cannot hang the console; the reply then says `hold_met: false`.
        """
        if hold_ms <= 0:
            return 0, True
        start = json.loads(self._gps_control("status")[3:])["elapsed_ms"]
        deadline = self._clock() + max(2.0, hold_ms / 20.0)
        held = 0
        while held < hold_ms:
            if self._clock() >= deadline:
                return held, False
            self._sleep(0.001)
            held = json.loads(self._gps_control("status")[3:])["elapsed_ms"] - start
        return held, True

    def _dispatch(self, words):
        head = words[0]
        if head == "quit":
            if len(words) != 1:
                return "error usage: quit"
            self.quit_requested = True
            return "ok quitting"
        if head == "help":
            if len(words) != 1:
                return "error usage: help"
            board_help = "; board: usb, power short|long, boot, battery, battery-mv, die, air, rtc" if self.has_board else ""
            return ("ok commands: sd out|in|reseat [ms]|guard, wifi off|on, server down|up|token wrong|right|error on|off|delay <s|off>, "
                    f"gps sky on|off|weak|worst|urban|route, gps antenna|ack off|on, gps backup lose, gps status, reset, power cut [hold], power resume, quit{board_help}")
        if head == "inspect" and self._inspect_chip and words[1:] in (["hold"], ["release"]):
            return self._inspect_chip(words[1] == "hold")
        if head == "firmware" and self._select_firmware and len(words) == 2:
            if self._emu_running():
                return "error select firmware while powered off"
            return self._select_firmware(words[1])
        if head == "reset":
            if len(words) != 1:
                return "error usage: reset"
            if not self._emu_running():
                return "error chip is powered off"
            reply = self._emu_control("reset --soft")
            if reply.startswith("ok"):
                self.boot_held = False
                return "ok soft reset"
            return f"error {reply or 'no reply from ESP-EMU'}"
        if head == "power":
            if words == ["power", "cut"]:
                if not self._emu_running():
                    return "error chip is powered off"
                self._power_cut()
                self.boot_held = False
                self.cut_held = False
                notes = (["sd=out"] if not self.sd_inserted else []) + (["wifi=off"] if not self.wifi_on else [])
                suffix = f" ({', '.join(notes)})" if notes else ""
                return f"ok power cut; rebooted{suffix}"
            if words == ["power", "cut", "hold"]:
                if self._power_cut_hold is None:
                    return "error power cut hold is unavailable"
                if not self._emu_running():
                    return "error chip is powered off"
                self._power_cut_hold()
                self.boot_held = False
                self.cut_held = True
                return "ok power cut; held off"
            if words == ["power", "resume"]:
                if self._power_resume is None:
                    return "error power resume is unavailable"
                if self._emu_running():
                    return "error chip is already running"
                if not self.cut_held:
                    return "error chip is not held off from power cut"
                self._power_resume()
                self.cut_held = False
                self.boot_held = False
                notes = (["sd=out"] if not self.sd_inserted else []) + (["wifi=off"] if not self.wifi_on else [])
                suffix = f" ({', '.join(notes)})" if notes else ""
                return f"ok power resumed{suffix}"
            if len(words) == 2 and words[1] in ("short", "long"):
                if not self.has_board:
                    return "error power short/long require --board-sim"
                return self._board_reply(words)
            return ("error usage: power cut [hold] | power resume"
                    + (" | power short | power long" if self.has_board else ""))
        if head == "sd":
            if words[:2] == ["sd", "reseat"] and len(words) <= 3:
                hold_ms = self.reseat_hold_ms
                if len(words) == 3:
                    if not words[2].isdigit() or int(words[2]) > 5000:
                        return "error usage: sd reseat [hold emulated ms, 0-5000]"
                    hold_ms = int(words[2])
                if not self._emu_running():
                    return "error chip is powered off"
                if not self.sd_inserted:
                    return "error card is already out"
                before = json.loads(self._gps_control("status")[3:])["elapsed_ms"]
                removed = self._dispatch(["sd", "out"])
                if not removed.startswith("ok"):
                    return removed
                held_ms, hold_met = self._hold_card_out(hold_ms)
                inserted = self._dispatch(["sd", "in"])
                if not inserted.startswith("ok"):
                    return inserted
                after = json.loads(self._gps_control("status")[3:])["elapsed_ms"]
                return "ok sd reseat " + json.dumps(dict(
                    upper_bound_emu_s=(after - before) / 1000, hold_ms=hold_ms,
                    held_emu_ms=held_ms, hold_met=hold_met))
            if words == ["sd", "guard"]:
                # Wait out the watch window, then report (and forget) what it found.
                self.card_guard.wait()
                return "ok sd guard " + json.dumps(dict(events=self.card_guard.drain()))
            if words == ["sd", "out"]:
                if not self.sd_inserted:
                    return "ok sd already out"
                if not self._emu_running():
                    self.sd_inserted = False
                    return "ok sd out (card will stay out at next boot)"
                reply = self._emu_control("sd eject")
                if not reply.startswith("ok"):
                    return f"error {reply or 'no reply from ESP-EMU'}"
                self.sd_inserted = False
                return "ok sd out"
            if words == ["sd", "in"]:
                if self.sd_inserted:
                    return "ok sd already in"
                if not self._emu_running():
                    self.sd_inserted = True
                    return "ok sd in (card will be present at next boot)"
                # ESP-EMU runs with cwd=state and its control channel splits on
                # whitespace with no quoting, so send the bare file name (#22).
                self.card_guard.arm()  # reference copy of sector 0, taken before the new card exists
                reply = self._emu_control(f"sd insert {self.sd_path.name},cs=47")
                if not reply.startswith("ok"):
                    self.card_guard.stop()
                    return f"error {reply or 'no reply from ESP-EMU'}"
                self.sd_inserted = True
                return "ok sd in (firmware remounts on reboot)"
            return "error usage: sd out | sd in | sd reseat [ms] | sd guard"
        if head == "wifi":
            if len(words) == 2 and words[1] in ("off", "on"):
                want_on = words[1] == "on"
                if self._wifi_control is not None:
                    if not self._emu_running():
                        self.wifi_on = want_on
                        reply = f"ok wifi {words[1]} (live GDB hook will apply at next boot)"
                    else:
                        changed = self._wifi_control(want_on)
                        self.wifi_on = want_on
                        if not changed:
                            reply = f"ok wifi already {words[1]} (live GDB hook)"
                        else:
                            reply = f"ok wifi {words[1]} (active now via GDB hook)"
                    self.wifi_note = reply[3:]
                    return reply
                self.wifi_on = want_on
                if self._wifi_fallback_reason:
                    mode = f"next-boot fallback: {self._wifi_fallback_reason}"
                else:
                    mode = "next-boot SSID mode; pass --gdb-wifi for same-boot switching"
                if self._emu_running():
                    reply = (f"ok wifi {words[1]} ({mode}; applies on next ESP-EMU restart: "
                             "power cut or power off/on; soft reset keeps current AP)")
                else:
                    reply = f"ok wifi {words[1]} ({mode}; applies at next boot)"
                self.wifi_note = reply[3:]
                return reply
            return "error usage: wifi off | wifi on"
        if head == "server":
            if words == ["server", "down"]:
                if not self.server_up:
                    return "ok server already down"
                self._stop_server()
                self.server_up = False
                return "ok server down"
            if words == ["server", "up"]:
                if self.server_up:
                    return "ok server already up"
                self._start_server_with_state()
                self.server_up = True
                return f"ok server up{self._server_note()}"
            if len(words) == 3 and words[1] == "token" and words[2] in ("wrong", "right"):
                want_ok = words[2] == "right"
                if self.server_token_ok == want_ok:
                    return f"ok server token already {words[2]}"
                self.server_token_ok = want_ok
                if self.server_up:
                    self._restart_server()
                    return f"ok server token {words[2]} (server restarted)"
                return f"ok server token {words[2]} (server is down; applies on server up)"
            if len(words) == 3 and words[1] == "error" and words[2] in ("on", "off"):
                want_err = words[2] == "on"
                if self.server_error == want_err:
                    return f"ok server error already {words[2]}"
                self.server_error = want_err
                if self.server_up:
                    self._restart_server()
                    note = "HTTP 503 on uploads/events" if want_err else "normal responses"
                    return f"ok server error {words[2]} ({note}; server restarted)"
                return f"ok server error {words[2]} (server is down; applies on server up)"
            if len(words) == 3 and words[1] == "delay":
                if words[2] == "off":
                    want_delay = 0.0
                else:
                    try:
                        want_delay = float(words[2])
                    except ValueError:
                        return "error server delay must be 0..30 seconds (or 'off')"
                    if not math.isfinite(want_delay) or not 0.0 <= want_delay <= 30.0:
                        return "error server delay must be 0..30 seconds (or 'off')"
                label = "off" if want_delay == 0.0 else f"{want_delay:g}s"
                if self.server_delay_s == want_delay:
                    return f"ok server delay already {label}"
                self.server_delay_s = want_delay
                if self.server_up:
                    self._restart_server()
                    note = f"/upload replies delayed {want_delay:g}s" if want_delay > 0 else "normal responses"
                    return f"ok server delay {label} ({note}; server restarted)"
                return f"ok server delay {label} (server is down; applies on server up)"
            return "error usage: server down | server up | server token wrong|right | server error on|off | server delay <seconds|off>"
        if head == "gps":
            if words == ["gps", "status"]:
                if not self._emu_running():
                    return "error chip is powered off"
                reply = self._gps_control("status")
                return reply if reply.startswith("ok") else f"error {reply or 'no reply from GPS'}"
            if len(words) == 3 and ((words[1] == "sky" and words[2] in gps_sim.SKY_MODES)
                                    or (words[1] in ("antenna", "ack") and words[2] in ("on", "off"))):
                kind, state = words[1], words[2]
                if self._emu_running():
                    reply = self._gps_control(f"{kind} {state}")
                    if not reply.startswith("ok"):
                        return f"error {reply or 'no reply from GPS'}"
                    self.gps_state[kind] = state
                    if kind == "ack":
                        return f"ok gps ack {state} (applies to next GPS configuration on boot/reset)"
                    return f"ok gps {kind} {state}"
                self.gps_state[kind] = state
                return f"ok gps {kind} {state} (saved for next boot)"
            if words == ["gps", "backup", "lose"]:
                # Like `rtc lose-backup`: it lasts across power cuts until the receiver gets a fix.
                note = "the next GPS power-on has no UTC until a fix"
                if self._emu_running():
                    reply = self._gps_control("backup lose")
                    if not reply.startswith("ok"):
                        return f"error {reply or 'no reply from GPS'}"
                    return f"ok gps backup lose ({note})"
                if self.gps_backup_path is None:
                    return "error gps backup lose is unavailable"
                gps_sim.save_backup_lost(self.gps_backup_path, True)
                return f"ok gps backup lose (saved for next boot; {note})"
            return "error usage: gps sky on|off|weak|worst|urban|route | gps antenna|ack off|on | gps backup lose | gps status"
        if head in BOARD_COMMANDS:
            if not self.has_board:
                return f"error {head} requires --board-sim"
            reply = self._board_reply(words)
            if reply.startswith("ok") and len(words) == 2:
                if head == "usb" and words[1] in ("on", "off"):
                    self.usb_on = words[1] == "on"
                elif head == "boot" and words[1] in ("hold", "release"):
                    self.boot_held = words[1] == "hold"
            return reply
        return f"error unknown command: {head} (type 'help' for commands)"


def saved_usb_state(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return bool(data["pmu"]["usb"])
    except (OSError, ValueError, KeyError, TypeError):
        return True


def run(args, state, config, merged, elf, lock_fd=None):
    data, flash, marker = state / "data", state / FLASH_NAME, state / RUNNING_MARKER_NAME
    sd = state / "sd.img"
    wifi_symbols = None
    wifi_fallback_reason = None
    if getattr(args, "gdb_wifi", False):
        try:
            wifi_symbols = gdb_wifi.find_wifi_symbols(elf)
        except (OSError, gdb_wifi.SymbolLookupError) as error:
            wifi_fallback_reason = str(error)
    need_ports = 6 if wifi_symbols is not None else 5
    web_port = getattr(args, "web", None)
    viewer_req = getattr(args, "viewer", None)
    reserved_ports = {config["port"]}
    if web_port:
        reserved_ports.add(web_port)
    viewer_port = None
    if viewer_req is not None:
        if viewer_req > 0:
            viewer_port = viewer_req
        else:
            while True:
                candidate = free_port()
                if candidate not in reserved_ports:
                    viewer_port = candidate
                    break
        reserved_ports.add(viewer_port)
    ports = set()
    while len(ports) < need_ports:
        candidate = free_port()
        if candidate not in reserved_ports:
            ports.add(candidate)
    ordered = sorted(ports)
    uart, control, cosim, board_control, gps_control = ordered[:5]
    gdb_port = ordered[5] if wifi_symbols is not None else None
    display_tz = config.get("display_tz", "UTC")
    viewer_creds = viewer_creds_path = viewer_url = None
    redactions = ()
    if viewer_port is not None:
        viewer_url = f"http://{address(viewer_port)}"
        viewer_creds, viewer_creds_path = viewer_sim.load_or_create_credentials(
            state, url=viewer_url, display_tz=display_tz,
        )
        redactions = (viewer_creds["password"], viewer_creds["secret_key"])
    session = Session(state, config["token"], lock_fd=lock_fd, redactions=redactions)
    server = viewer = board = emu = gps = wifi_hook = None
    next_checkpoint = 0.0
    next_enrollment_check = 0.0
    uploaded_at = None

    def mark_running():
        marker.write_text(f"{datetime.now(timezone.utc).isoformat(timespec='milliseconds')}\n", encoding="utf-8")

    def clear_running():
        marker.unlink(missing_ok=True)

    def start_server(token_ok=True, error_status=0, delay_seconds=0.0):
        nonlocal server
        proc = session.start("server", [str(args.server_python), "-B", "-u", "-c", SERVER],
                             stdin=subprocess.PIPE, cwd=str(ROOT))
        payload = server_payload(config, data, args.tracker_dir / "server/mileage-ingest",
                                 token_ok=token_ok, error_status=error_status,
                                 delay_seconds=delay_seconds)
        if args.pace_upload_reply:
            payload["upload_gate"] = str(state / "upload-release.at")
        json.dump(payload, proc.stdin)
        proc.stdin.close()
        try:
            wait_health(proc, config["port"])
        except Exception:
            try:
                session.stop_process(proc)
            except RuntimeError:
                pass
            raise
        server = proc

    def stop_server():
        nonlocal server
        old, server = server, None
        session.stop_process(old)

    inspection_held = False

    def inspect_chip(hold):
        # SD writes reach the backing file synchronously. Waiting for the
        # kernel stop gives the checker a stable view without another reset.
        nonlocal inspection_held
        if emu is None:
            return "error chip is powered off"
        if hold != inspection_held:
            emu.send_signal(signal.SIGSTOP if hold else signal.SIGCONT)
            os.waitid(os.P_PID, emu.pid, os.WSTOPPED if hold else os.WCONTINUED)
            inspection_held = hold
        return "ok"

    def select_firmware(name):
        nonlocal elf
        banks = getattr(args, "firmware_banks", {})
        if name not in banks:
            return "error unknown firmware bank"
        image, selected_elf = banks[name]
        install_firmware(image, flash)
        elf = selected_elf
        return "ok " + name

    def stop_chip():
        nonlocal emu, gps, wifi_hook
        if inspection_held:
            inspect_chip(False)
        old_hook, old_emu, old_gps = wifi_hook, emu, gps
        wifi_hook = emu = gps = None
        emu_clean = False
        try:
            if old_hook is not None:
                old_hook.close()
        finally:
            try:
                if old_emu is not None:
                    was_alive = old_emu.poll() is None
                    session.stop_process(old_emu)
                    emu_clean = was_alive and old_emu.returncode == 0
            finally:
                try:
                    if emu_clean:
                        clear_running()
                finally:
                    session.stop_process(old_gps)

    def boot():
        nonlocal next_checkpoint, wifi_hook
        gps_start_utc = getattr(args, "start_utc", None) if not (state / "world.json").exists() else None
        gps_process = session.start("gps", gps_command(args, state, uart, cosim, gps_control,
                                                       controller.gps_state, start_utc=gps_start_utc))
        mark_running()
        try:
            emu_process = session.start("serial", emu_command(args, state, flash, elf, sd, uart, control,
                                                              cosim, sd_inserted=controller.sd_inserted,
                                                              wifi_on=controller.wifi_on,
                                                              gdb_port=gdb_port),
                                        cwd=str(state), stdin=subprocess.DEVNULL)
        except Exception:
            clear_running()
            raise
        if wifi_symbols is not None:
            hook = gdb_wifi.GdbWifiHook(
                gdb_port, wifi_symbols, initial_wifi_on=controller.wifi_on,
                is_alive=lambda: emu_process.poll() is None,
                on_error=lambda msg: session.events.put(("runner", f"GDB WiFi hook error: {msg}")),
            )
            hook.start()
            wifi_hook = hook
        next_checkpoint = time.monotonic() + args.checkpoint_seconds
        return emu_process, gps_process

    def set_wifi_live(want_on):
        if wifi_hook is None:
            raise RuntimeError("GDB WiFi hook is not running")
        return wifi_hook.set_wifi_on(want_on)

    def do_power_cut_hold():
        stop_chip()
        if board:
            reply = send_command(board_control, "power cut")
            if not reply.startswith("ok"):
                raise RuntimeError(f"board power cut failed: {reply}")

    def do_power_resume():
        nonlocal emu, gps
        emu, gps = boot()

    def do_power_cut():
        do_power_cut_hold()
        do_power_resume()

    controller = Controller(
        sd_path=sd, has_board=args.board_sim,
        emu_running=lambda: emu is not None,
        emu_control=lambda cmd: send_command(control, cmd),
        gps_control=lambda cmd: send_command(gps_control, cmd),
        board_control=lambda cmd: send_command(board_control, cmd),
        stop_server=stop_server, start_server=start_server,
        power_cut=do_power_cut,
        power_cut_hold=do_power_cut_hold,
        power_resume=do_power_resume,
        inspect_chip=inspect_chip, select_firmware=select_firmware,
        wifi_control=set_wifi_live if wifi_symbols is not None else None,
        wifi_fallback_reason=wifi_fallback_reason,
        usb_on=saved_usb_state(state / "board.json") if args.board_sim else True,
        reseat_hold_ms=args.reseat_hold_ms,
        notify=lambda message: print(message, flush=True),
        sd_inserted=not getattr(args, "no_sd", False),
        gps_backup_path=state / GPS_BACKUP_NAME,
    )
    web_server = None
    route_schedule = None
    last_route_elapsed_ms = 0
    next_oled_poll = 0.0
    next_route_poll = 0.0
    if web_port is not None:
        route_schedule = web_ui.RouteSchedule.from_file(args.route)
        last_route_elapsed_ms = web_ui.world_elapsed_ms(state / "world.json")
        web_server = web_ui.WebServer(
            port=web_port,
            state_dir=state,
            enqueue_command=lambda req: session.events.put(("web_command", req)),
            initial_state=controller.snapshot(board=args.board, powered=False),
            initial_route=route_schedule.progress(last_route_elapsed_ms, powered=False),
        )
        session.on_write = web_server.push_log

    def push_web_state():
        if web_server is not None:
            web_server.update_state(controller.snapshot(board=args.board, powered=emu is not None))

    def poll_web_route():
        nonlocal last_route_elapsed_ms
        if web_server is None or route_schedule is None:
            return
        duration_ms = distance_m = None
        if emu is not None:
            try:
                reply = send_command(gps_control, "status", timeout=0.5)
                if reply.startswith("ok "):
                    info = json.loads(reply[3:])
                    last_route_elapsed_ms = int(info["elapsed_ms"])
                    duration_ms = int(info["duration_ms"])
                    distance_m = float(info["distance_m"])
                    if controller.gps_state["sky"] == "route" and info["sky"] != controller.route_sky:
                        controller.route_sky = info["sky"]
                        push_web_state()
            except (OSError, ValueError, KeyError, TypeError):
                pass
        else:
            last_route_elapsed_ms = max(last_route_elapsed_ms, web_ui.world_elapsed_ms(state / "world.json"))
        web_server.update_route(
            route_schedule.progress(last_route_elapsed_ms, duration_ms=duration_ms,
                                    distance_m=distance_m, powered=emu is not None)
        )

    try:
        if web_server is not None:
            web_server.start()
            print(f"Web control page: {web_server.url} (127.0.0.1:{web_server.port})", flush=True)
        if wifi_symbols is not None:
            session.write(
                "runner",
                f"WARNING: --gdb-wifi opens ESP-EMU's debugger port {gdb_port} on all interfaces "
                "(ESP-EMU can't bind it to loopback). WSL's default NAT networking keeps it to this PC; "
                "with mirrored networking, other machines on your network may reach it.",
            )
        elif wifi_fallback_reason:
            session.write(
                "runner",
                f"Live GDB WiFi hook unavailable ({wifi_fallback_reason}); "
                "falling back to next-boot SSID mode (GDB port not opened).",
            )
        recovery_note = recover_flash(state)
        if recovery_note:
            session.write("runner", recovery_note)
        install_firmware(merged, flash)
        if not sd.exists():
            subprocess.run([sys.executable, str(ROOT / "esp-emu/mkfat32.py"), "create", str(sd), "--size-mib", "256",
                            *(["--free-kib", str(args.sd_free_kib)] if args.sd_free_kib is not None else [])], check=True)
        data.mkdir(exist_ok=True)
        previous = set(data.rglob("*.gpx")) if args.until_upload else set()
        start = time.monotonic()
        start_server()
        print(f"Local ingest ready: http://{address(config['port'])}; tz: {display_tz}; trips: {data}", flush=True)
        if viewer_port is not None:
            payload = viewer_sim.viewer_payload(args.tracker_dir, data, state, display_tz,
                                                viewer_creds, port=viewer_port)
            viewer = session.start("viewer", [str(args.server_python), "-B", "-u", "-c", viewer_sim.VIEWER_SERVER],
                                   stdin=subprocess.PIPE, cwd=str(ROOT))
            json.dump(payload, viewer.stdin)
            viewer.stdin.close()
            wait_health(viewer, viewer_port, label="Throwaway viewer")
            print(f"Throwaway viewer ready: {viewer_url} (user: {viewer_creds['username']}, "
                  f"password: {viewer_creds['password']}; saved: {viewer_creds_path})", flush=True)
        if getattr(args, "advance_to", None):
            advance_clocks(state, viewer_sim.parse_start_utc(args.advance_to))
            session.write("runner", f"World clock and RTC advanced to {args.advance_to}.")
        if args.board_sim:
            board_start_utc = getattr(args, "start_utc", None) if not (state / "board.json").exists() else None
            board = session.start("board", board_command(args, state, cosim, board_control, gps_control, start_utc=board_start_utc))
        emu, gps = boot()
        push_web_state()
        poll_web_route()

        def keyboard():
            for line in sys.stdin:
                session.events.put(("input", line.strip()))

        threading.Thread(target=keyboard, daemon=True).start()
        print("Commands: sd out|in, wifi off|on, server down|up|token|error|delay, gps sky|antenna|ack|backup|status, "
              "reset, power cut, help, quit" + (", or board commands." if board else "."), flush=True)
        while True:
            try:
                name, line = session.events.get(timeout=0.2)
            except queue.Empty:
                name, line = "", ""
            if name == "input":
                if not line:
                    continue
                reply = controller.execute(line)
                if reply:
                    session.write("control", reply)
                push_web_state()
                if controller.quit_requested:
                    break
            elif name == "web_command":
                reply = controller.execute(line.command)
                if reply:
                    session.write("control", reply)
                line.reply = reply
                push_web_state()
                line.done.set()
                if controller.quit_requested:
                    break
            elif name:
                session.write(name, line)
                if name == "board":
                    try:
                        event = json.loads(line).get("event")
                    except (ValueError, AttributeError):
                        event = None
                    if event == "power_off" and emu:
                        controller.boot_held = False
                        controller.cut_held = False
                        stop_chip()
                        session.write("runner", "Chip stopped (PMU power-off).")
                        push_web_state()
                        poll_web_route()
                    elif event == "power_on" and emu is None:
                        controller.boot_held = False
                        controller.cut_held = False
                        emu, gps = boot()
                        push_web_state()
                        poll_web_route()
            if ((server and server.poll() is not None) or (board and board.poll() is not None)
                    or (viewer and viewer.poll() is not None)):
                raise RuntimeError("A required helper exited; see the run log")
            if emu and emu.poll() is not None:
                raise RuntimeError(f"ESP-EMU exited ({emu.returncode}); see the run log")
            if gps and gps.poll() not in (None, 0):
                raise RuntimeError("GPS process failed; see the run log")
            now_mono = time.monotonic()
            if web_server is not None:
                if args.board_sim and now_mono >= next_oled_poll:
                    web_server.poll_oled()
                    next_oled_poll = now_mono + 0.2
                if now_mono >= next_route_poll:
                    poll_web_route()
                    next_route_poll = now_mono + 0.5
            if emu and args.checkpoint_seconds > 0 and now_mono >= next_checkpoint:
                try:
                    save_checkpoint(state, flash, lambda cmd: send_command(control, cmd, timeout=10))
                except (OSError, RuntimeError) as error:
                    if emu.poll() is None:
                        session.write("runner", f"Flash checkpoint failed: {error}")
                next_checkpoint = now_mono + args.checkpoint_seconds
            if not config["enrolled"] and now_mono >= next_enrollment_check:
                next_enrollment_check = now_mono + 1
                if record_enrollment(config, state, data):
                    session.write("runner", "Diagnostics snapshot accepted; the next build drops the enrollment settings.")
            if args.until_upload:
                complete = [p for p in set(data.rglob("*.gpx")) - previous if p.with_suffix(".json").is_file()]
                if complete and enrolled(data):
                    uploaded_at = uploaded_at or now_mono
                    if now_mono - uploaded_at > 3:
                        session.write("runner", f"Uploaded {complete[-1].name} and JSON; diagnostics snapshot accepted.")
                        break
            if args.timeout and now_mono - start > args.timeout:
                raise RuntimeError("Run timeout reached before quit/upload completion")
    finally:
        try:
            if web_server is not None:
                web_server.notify_shutdown()
            try:
                try:
                    stop_chip()
                finally:
                    session.close()
            finally:
                if web_server is not None:
                    web_server.close()
        finally:
            record_enrollment(config, state, data)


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
    parser.add_argument("--sd-free-kib", type=int, default=None, metavar="N",
                        help="Make a new board's microSD card nearly full, with only N KiB free")
    parser.add_argument("--no-sd", action="store_true", help="Start with no microSD card inserted (internal flash only)")
    parser.add_argument("--gdb-wifi", action="store_true",
                        help="Enable immediate same-boot wifi off/on via ESP-EMU --gdb "
                             "(its debugger port listens on all interfaces; see README)")
    parser.add_argument("--reseat-hold-ms", type=int, default=card_swap.RESEAT_HOLD_MS, metavar="MS",
                        help="Emulated ms `sd reseat` keeps the card out (0 = back-to-back; default %(default)s)")
    parser.add_argument("--define", action="append", default=[], metavar="NAME[=NUMBER]",
                        help="Add a compile-time define, such as a firmware bench flag "
                             "(WATCHDOG_BENCH_STARTUP_HANG); repeatable")
    parser.add_argument("--pace-upload-reply", action="store_true",
                        help="pace local GPX response headers until the board-specific test deadline")
    parser.add_argument("--reset-bench", action="store_true",
                        help="Prepare normal, startup-hang and loop-hang banks for reset replay")
    parser.add_argument("--web", nargs="?", const=0, default=None, type=int, metavar="PORT",
                        help="Serve local web control page on 127.0.0.1 (PORT 0 or omitted picks a free port)")
    parser.add_argument("--viewer", nargs="?", const=0, default=None, type=int, metavar="PORT",
                        help="Serve throwaway mileage viewer on 127.0.0.1 (PORT 0 or omitted picks a free port)")
    parser.add_argument("--start-utc", default=None, metavar="ISO8601_Z",
                        help="Start fresh GPS world clock and PCF8563 at this UTC instant (e.g. 2025-12-31T23:45:00Z)")
    parser.add_argument("--gps-seed", type=int, default=0, metavar="N",
                        help="GPS noise seed. The same route and seed give the same fixes; "
                             "another seed is the same drive with different noise (default: 0)")
    parser.add_argument("--gps-fix-seconds", type=int, default=None, metavar="N",
                        help="Seconds of open sky the GPS needs after every power-on before its first fix "
                             "(default: 2, or 33 after `gps backup lose`)")
    parser.add_argument("--advance-to", default=None, metavar="ISO8601_Z",
                        help="Before booting, move this board's GPS world clock and RTC forward to this UTC, "
                             "as if it had sat powered off until then (existing board only)")
    parser.add_argument("--display-tz", default=None, metavar="IANA_ZONE",
                        help="IANA display timezone for local ingest and viewer (default: UTC; remembered per board)")
    parser.add_argument("--until-upload", action="store_true", help="Exit after a new GPX+JSON and diagnostics snapshot")
    parser.add_argument("--timeout", type=float, default=0, help="Wall seconds; 0 keeps running until quit")
    parser.add_argument("--checkpoint-seconds", type=float,
                        default=os.environ.get("EMU_CHECKPOINT_SECONDS", str(int(DEFAULT_CHECKPOINT_SECONDS))),
                        help="Wall seconds between flash checkpoints; 0 disables (default: 5)")
    parser.add_argument("--arduino-cli", default=os.environ.get("ARDUINO_CLI", "arduino-cli"))
    parser.add_argument("--server-python", type=Path, default=os.environ.get("SERVER_PYTHON", Path.home() / "venv-mileage/bin/python"))
    parser.add_argument("--esp-emu", type=Path, default=os.environ.get("ESP_EMU", Path.home() / "esp-emu-1.6.0/esp-emu-1.6.0-x86_64-unknown-linux-gnu/esp-emu"))
    args = parser.parse_args()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", args.board):
        parser.error("--board must use 1-32 lowercase letters, digits, underscores or hyphens")
    if not math.isfinite(args.checkpoint_seconds) or args.checkpoint_seconds < 0:
        parser.error("--checkpoint-seconds must be 0 or greater")
    if not 0 <= args.gps_seed <= gps_sim.MAX_SEED:
        parser.error("--gps-seed must be 0 or a positive 64-bit integer")
    if args.gps_fix_seconds is not None and not 0 <= args.gps_fix_seconds <= gps_sim.MAX_FIX_SECONDS:
        parser.error(f"--gps-fix-seconds must be 0 to {gps_sim.MAX_FIX_SECONDS}")
    if args.sd_free_kib is not None and not 0 <= args.sd_free_kib <= 200 * 1024:
        parser.error("--sd-free-kib must be 0 to 204800")
    for define in args.define:
        if not DEFINE_PATTERN.fullmatch(define):
            parser.error(f"--define {define!r}: use NAME or NAME=NUMBER (capital letters, digits, underscores)")
    if args.web is not None and not (0 <= args.web <= 65535):
        parser.error("--web port must be between 0 and 65535")
    if args.viewer is not None and not (0 <= args.viewer <= 65535):
        parser.error("--viewer port must be between 0 and 65535")
    if args.start_utc is not None:
        try:
            viewer_sim.parse_start_utc(args.start_utc)
        except ValueError as exc:
            parser.error(f"--start-utc: {exc}")
    if args.advance_to is not None:
        if args.start_utc is not None or args.fresh:
            parser.error("--advance-to moves an existing board's clock; it can't be combined with --start-utc or --fresh")
        try:
            viewer_sim.parse_start_utc(args.advance_to)
        except ValueError as exc:
            parser.error(f"--advance-to: {exc}")
    if args.display_tz is not None:
        try:
            viewer_sim.validate_display_tz(args.display_tz)
        except ValueError as exc:
            parser.error(f"--display-tz: {exc}")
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
    state.parent.mkdir(exist_ok=True)
    with (state.parent / f".{args.board}.lock").open("w") as lock:
        try:
            acquire_board_lock(lock)
        except BlockingIOError:
            parser.error("This board is already running (or an earlier helper is still exiting); choose another --board")
        if state.is_symlink() or (build_root() / args.board).is_symlink():
            parser.error("State/build board folders must not be symlinks")
        if args.fresh and state.exists():
            if not args.yes and input(f"Delete saved flash, SD, token, trips and logs for {args.board}? [y/N] ").lower() != "y":
                return 0
            shutil.rmtree(state)
        if args.start_utc is not None and (state / "world.json").exists():
            parser.error("--start-utc can only be used on a fresh board (world.json already exists); use --fresh or another --board")
        if args.sd_free_kib is not None and (state / "sd.img").exists():
            parser.error("--sd-free-kib only applies to a new card (sd.img already exists); use --fresh or another --board")
        if args.advance_to is not None and not (state / "world.json").exists():
            parser.error("--advance-to needs a board that has run before (no world.json yet); use --start-utc on a fresh board")
        (state / "logs").mkdir(parents=True, exist_ok=True)
        os.chmod(state, 0o700)
        for flag, port in (("--web", args.web), ("--viewer", args.viewer)):
            if port and not claim_port(port):
                parser.error(f"{flag} port {port} belongs to another running board; choose another one")
        if args.web == 0:
            args.web = free_port()
        path = state / "run.json"
        if path.exists():
            config = json.loads(path.read_text())
            if args.display_tz is not None:
                config["display_tz"] = args.display_tz
                atomic_json(path, config)
            else:
                try:
                    config["display_tz"] = viewer_sim.validate_display_tz(config.get("display_tz", "UTC"))
                except ValueError as exc:
                    parser.error(f"Saved display_tz in run.json is invalid: {exc}")
        else:
            if any((state / name).exists() for name in ("flash.bin", "sd.img", "data")):
                parser.error("Run settings are missing from existing state; restore them or choose --fresh")
            config = dict(port=free_port(), token=secrets.token_hex(32), enrolled=False,
                          display_tz=args.display_tz or "UTC")
            atomic_json(path, config)
        # Reusing the saved port permits build caching; refuse contention before compiling.
        if args.web and args.web == config["port"]:
            parser.error("--web port conflicts with this board's ingest server port")
        if args.viewer and args.viewer == config["port"]:
            parser.error("--viewer port conflicts with this board's ingest server port")
        if args.viewer and args.web and args.viewer == args.web:
            parser.error("--viewer port conflicts with --web port")
        if not claim_port(config["port"]):
            parser.error(f"another board is using this board's saved ingest server port {config['port']}; stop it first")
        with socket.socket() as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind(("127.0.0.1", config["port"]))
        gps_module = runpy.run_path(str(ROOT / "esp-emu/gps_sim.py"))
        args.gps_library = gps_module["build_library"](args.tools_python)
        merged, elf = build(args, config)
        if args.reset_bench:
            if args.define:
                parser.error("--reset-bench requires a normal base image")
            args.firmware_banks = {"normal": (merged, elf)}
            for name, flag in (("startup", "WATCHDOG_BENCH_STARTUP_HANG"), ("loop", "WATCHDOG_BENCH_HANG")):
                bench = argparse.Namespace(**vars(args))
                bench.define = [flag]
                args.firmware_banks[name] = build(bench, config, variant=name)
        run(args, state, config, merged, elf, lock_fd=lock.fileno())
    return 0


if __name__ == "__main__":
    stop_on_signals()
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130) from None
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"Runner: {error}", file=sys.stderr)
        raise SystemExit(1) from None
