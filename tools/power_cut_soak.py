#!/usr/bin/env python3
"""Seeded power-cut soak driver for the emulated microSD card (tracker #782).

Drives one or more `soak-*` boards via esp-emu/run.py (--board-sim --fast),
injecting weighted power cuts across driving, upload/delete, diagnostics acks,
early boot, clean power-off, shutdown races, and server outages. Checks sd.img
with tools/fatcheck.py while ESP-EMU is stopped and watches serial + events.db
for E4011, E4008, E4006, E4007, and crashes.
"""

from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing, nullcontext
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import random
import re
import shutil
import signal
import sqlite3
import sys
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
for _dir in (ROOT / "esp-emu", ROOT / "tools"):
    if str(_dir) not in sys.path:
        sys.path.insert(0, str(_dir))

import fatcheck  # noqa: E402
from scenario import RunnerDriver, StepFailure, latest_run_log  # noqa: E402

CYCLE_TYPES = ("a", "b", "c", "d", "e", "f", "g", "h")
CYCLE_LABELS = {
    "a": "drive_gpx_append", "b": "upload_and_delete", "c": "diag_journal_ack",
    "d": "early_boot", "e": "clean_power_off", "f": "shutdown_race", "g": "server_outage",
    "h": "late_trip_append",
}
DEFAULT_WEIGHTS = {"a": 22.0, "b": 18.0, "c": 24.0, "d": 20.0, "e": 2.0, "f": 10.0, "g": 8.0}
DEFAULT_START_UTC = "2026-01-01T00:00:00Z"
ZERO_BLOCK = b"\x00" * (1024 * 1024)
FAILURE_LOCK = threading.Lock()

RE_SETUP = re.compile(r"Setup complete\. Logging trips\.")
RE_TRIP_START = re.compile(r"Trip started: /trips/t\d+\.gpx")
RE_TRIP_END = re.compile(r"Trip finalized: /trips/t\d+\.gpx")
RE_UPLOAD_REQ = re.compile(r'POST /upload HTTP/1\.1"\s+\d+')
RE_UPLOAD_SER = re.compile(r"Upload /trips/t\d+\.gpx")
RE_EVENTS_200 = re.compile(r'POST /v1/device-events HTTP/1\.1"\s+200')
RE_MOUNT_OR_SETUP = re.compile(r"(?:Trip storage: microSD|Setup complete\. Logging trips\.)")
RE_PREP_POWEROFF = re.compile(r"Preparing PMU power-off")
RE_PMU_STOPPED = re.compile(r"Chip stopped \(PMU power-off\)\.")
RE_POWEROFF_RECOVERED = re.compile(r"Power-off recovery complete")
RE_POWER_ON = re.compile(r'"event":\s*"power_on"')

SERIAL_WATCHERS = (
    ("E4011", True, re.compile(r"WARNING: microSD filesystem check failed|\bE4011\b")),
    ("crash", True, re.compile(r"Guru Meditation|Backtrace:|abort\(\) was called|assert failed")),
    ("E4006", False, re.compile(r"ERROR: (?:could not create trip file|write to .* failed|could not finalize)|\bE4006\b")),
    ("E4007", False, re.compile(r"fsck: could not repair|\bE4007\b")),
    ("E4008", False, re.compile(r"\bE4008\b")),
)
WATCHED_EVENT_CODES = (4006, 4007, 4008, 4011)


@dataclass
class CycleSpec:
    cycle_seed: int
    cycle_type: str
    submode: str
    offset_s: float
    emu_offset_s: float | None = None
    pre_delay_s: float = 0.0


@dataclass
class CycleRecord:
    board: str
    worker_seed: int
    cycle: int
    cycle_seed: int
    cycle_type: str
    submode: str
    offset_s: float
    emu_offset_s: float | None
    fat_status: str
    benign_kinds: list[str] = field(default_factory=list)
    lost_cluster_count: int = 0
    fat_diff_count: int = 0
    damaged: list[str] = field(default_factory=list)
    firmware_findings: list[dict[str, object]] = field(default_factory=list)
    elapsed_s: float = 0.0
    stopped_board: bool = False
    failure_dir: str | None = None
    arm: str = ""
    firmware: str = ""
    run_id: str = ""
    event: str = "power_cut"
    phase: str = ""
    next_boot_codes: list[str] = field(default_factory=list)
    signature: dict[str, object] = field(default_factory=dict)
    fat_detail: list[str] = field(default_factory=list)
    observed_emu_offset_s: float | None = None
    recovery_fat_status: str | None = None
    recovery_signature: dict[str, object] = field(default_factory=dict)


def parse_weights(text: str) -> dict[str, float]:
    weights = {k: 0.0 for k in CYCLE_TYPES}
    for part in text.split(","):
        item = part.strip()
        if not item:
            continue
        if "=" not in item:
            raise ValueError(f"invalid weight {item!r}; expected type=number")
        key, raw_val = item.split("=", 1)
        key = key.strip().lower()
        if key not in weights:
            raise ValueError(f"unknown cycle type {key!r}")
        val = float(raw_val.strip())
        if val < 0:
            raise ValueError(f"weight for {key!r} must be >= 0")
        weights[key] = val
    if sum(weights.values()) <= 0:
        raise ValueError("at least one cycle type must have weight > 0")
    return weights


def plan_cycle(cycle_seed: int, weights: dict[str, float], *, fast_scale: float = 7.0) -> CycleSpec:
    rng = random.Random(cycle_seed)
    keys = [k for k in CYCLE_TYPES if weights.get(k, 0.0) > 0]
    ctype = rng.choices(keys, weights=[weights[k] for k in keys], k=1)[0]
    if ctype == "a":
        return CycleSpec(cycle_seed, ctype, "driving", round(rng.uniform(0.05, 2.5), 3))
    if ctype == "h":
        # Log-uniform: retain the full 1-30 minute range within the time box.
        emu = math.exp(rng.uniform(math.log(60), math.log(1800)))
        phase = rng.choice(("late_random", "flush_before", "flush_after"))
        if phase != "late_random":
            # FileWriter commits each 1 Hz point; sample either side of it.
            emu = min(1800.0, max(60.0, round(emu) + (-0.03 if phase == "flush_before" else 0.03)))
        return CycleSpec(cycle_seed, ctype, phase, round(emu / fast_scale, 4), emu_offset_s=round(emu, 3))
    if ctype == "b":
        return CycleSpec(cycle_seed, ctype, "upload", round(rng.uniform(0.0, 0.12), 3))
    if ctype == "c":
        emu = round(rng.uniform(0.0, 2.0), 3)
        return CycleSpec(cycle_seed, ctype, "post_events_200", round(emu / fast_scale, 4), emu_offset_s=emu)
    if ctype == "d":
        sub = rng.choice(("boot_mount", "post_mount", "rev_mirror"))
        lo, hi = {"boot_mount": (0.40, 0.90), "post_mount": (0.0, 0.60), "rev_mirror": (0.50, 1.80)}[sub]
        return CycleSpec(cycle_seed, ctype, sub, round(rng.uniform(lo, hi), 3))
    if ctype == "e":
        return CycleSpec(cycle_seed, ctype, "idle_pmu_off", 0.0)
    if ctype == "f":
        return CycleSpec(cycle_seed, ctype, rng.choice(("usb_cancel", "power_cut")),
                         round(rng.uniform(0.0, 1.05), 3), pre_delay_s=round(rng.uniform(0.0, 0.6), 3))
    fault, phase, pre = rng.choice(("down", "503")), rng.choice(("outage_cut", "recovery_ack")), round(rng.uniform(1.5, 3.5), 3)
    if phase == "recovery_ack":
        emu = round(rng.uniform(0.0, 2.0), 3)
        return CycleSpec(cycle_seed, ctype, f"{fault}_{phase}", round(emu / fast_scale, 4), emu_offset_s=emu, pre_delay_s=pre)
    return CycleSpec(cycle_seed, ctype, f"{fault}_{phase}", 0.0, pre_delay_s=pre)


def write_soak_route(path: Path, legs: int = 6000) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["# Synthetic repeating soak route (whole-degree origin only).", "origin 45 -93 260", "park 6"]
    lines += ["drive 0 500m 30", "park 4", "drive 180 500m 30", "park 4"] * legs
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def resumed_rng(worker_seed: int, completed_cycles: int) -> random.Random:
    """Continue the same seeded sequence after a clean process rollover."""
    if completed_cycles < 0:
        raise ValueError("completed cycles must be non-negative")
    rng = random.Random(worker_seed)
    for _ in range(completed_cycles):
        rng.randrange(0, 2**32)
    return rng


def snapshot_image(src: Path, dst: Path) -> None:
    """Copy a raw SD image while skipping all-zero 1 MiB blocks."""
    tmp = dst.with_suffix(".tmp")
    with src.open("rb") as fin, tmp.open("wb") as fout:
        fout.truncate(src.stat().st_size)
        offset = 0
        while chunk := fin.read(len(ZERO_BLOCK)):
            if len(chunk) != len(ZERO_BLOCK) or chunk != ZERO_BLOCK:
                fout.seek(offset)
                fout.write(chunk)
            offset += len(chunk)
    tmp.replace(dst)


def scan_serial_errors(lines: list[str]) -> list[dict[str, object]]:
    return [
        {"source": "serial", "kind": kind, "stop": stop, "line": line}
        for line in lines for kind, stop, pat in SERIAL_WATCHERS if pat.search(line)
    ]


def poll_events_db(db_path: Path, last_rowid: int, *, all_codes=False) -> tuple[int, list[dict[str, object]]]:
    if not db_path.is_file():
        return last_rowid, []
    try:
        with closing(sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=2)) as db:
            rows = db.execute(
                "SELECT rowid, code, canonical_json FROM events WHERE rowid > ? ORDER BY rowid ASC", (last_rowid,)
            ).fetchall()
    except sqlite3.Error:
        return last_rowid, []
    findings, max_id = [], last_rowid
    for rowid, code, raw_json in rows:
        max_id = max(max_id, int(rowid))
        if all_codes or int(code) in WATCHED_EVENT_CODES:
            findings.append({"source": "events.db", "kind": f"E{int(code)}", "stop": int(code) == 4011,
                             "rowid": int(rowid), "detail": str(raw_json)})
    return max_id, findings


def wait_any(driver: RunnerDriver, targets: list[tuple[str, str, re.Pattern[str]]],
             timeout: float, label: str) -> tuple[str, str]:
    deadline, idx = time.monotonic() + timeout, driver.cursor
    while True:
        driver.pump()
        while idx < len(driver.events):
            ev_stream, text = driver.events[idx]
            idx += 1
            for tag, stream, pat in targets:
                if ev_stream == stream and pat.search(text):
                    driver.cursor = idx
                    return tag, text
        if driver.eof or (driver.proc is not None and driver.proc.poll() is not None):
            driver.drain_after_exit()
            raise StepFailure(label, f"runner exited while waiting ({driver.proc.returncode})", stream="serial")
        if (rem := deadline - time.monotonic()) <= 0:
            raise StepFailure(label, f"timed out after {timeout:.1f}s waiting for {[t[0] for t in targets]}", stream="serial")
        driver.pump(timeout=min(0.05, rem))


def preserve_failure(state_dir: Path, board: str, rec: CycleRecord, fat_report: fatcheck.FatCheckReport,
                     serial_tail: list[str], prev_img: Path | None, *, failure_root: Path | None = None,
                     weights: dict[str, float] | None = None, resumed: bool = False, full: bool | None = None,
                     replay_command: str | None = None, failure_image: Path | None = None,
                     single_replay: str | None = None) -> Path:
    """Write a failure bundle. `full` None keeps images for the first 20 bundles under the root;
    reset campaigns pass it explicitly, with their own `replay_command` and `failure_image`."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    base = failure_root or ROOT / "state" / "soak-failures"
    out_dir = base / f"{stamp}_{board}_c{rec.cycle}_s{rec.cycle_seed}"
    with FAILURE_LOCK:
        if full is None:
            previous = {p.parent for pat in ("*/sd.img", "*/.full-bundle") for p in base.glob(pat)}
            full = len(previous) < 20
        out_dir.mkdir(parents=True, exist_ok=True)
        if full:
            (out_dir / ".full-bundle").touch()
    for src, name in (
        (failure_image or state_dir / "sd.img", "sd.img"), (prev_img, "sd_prev.img"),
        (latest_run_log(state_dir), None), (state_dir / "logs/esp-emu.log", "esp-emu.log"),
        (state_dir / "data/diagnostics/events.db", "events.db"),
    ):
        if full and src and src.is_file():
            shutil.copy2(src, out_dir / (name or src.name))
    replay_board = board[:20] + "-replay"
    weight_arg = ",".join(f"{k}={v:g}" for k, v in (weights or DEFAULT_WEIGHTS).items())
    replay = replay_command or (f"python3 tools/power_cut_soak.py --board {replay_board} --seed {rec.worker_seed} "
                                f"--cycles {rec.cycle} --weights {weight_arg}")
    payload = {
        "cycle": asdict(rec), "fatcheck": fat_report.to_dict(), "replay_full_history": replay,
        "replay_single_cycle": (single_replay if replay_command else
                                f"python3 tools/power_cut_soak.py --board {replay_board} "
                                f"--cycle-seed {rec.cycle_seed} --only-type {rec.cycle_type}"),
        "replay_note": ("Use the recorded firmware. Full history replays the worker seed sequence through this cycle. "
                        + ("Restore the original starting board state for a resumed history." if resumed
                           else "Single-cycle replay starts with a fresh card.")),
        "serial_tail": serial_tail[-40:], "diag_entries": fat_report.diag_entries,
    }
    (out_dir / "report.json").write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    lines = [
        f"FAILURE on {board} cycle {rec.cycle} (worker_seed={rec.worker_seed}, cycle_seed={rec.cycle_seed})",
        f"type={rec.cycle_type} ({CYCLE_LABELS[rec.cycle_type]}) submode={rec.submode} "
        f"offset_s={rec.offset_s} emu_offset_s={rec.emu_offset_s}",
        f"replay: {replay}", "", fatcheck.format_report(fat_report, dump_fat0=True), "",
        "Firmware findings:", *(f"  {item}" for item in rec.firmware_findings), "",
        "Last 40 serial lines:", *(f"  {line}" for line in serial_tail[-40:]),
    ]
    (out_dir / "report.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out_dir


class SoakWorker:
    def __init__(self, board: str, worker_seed: int, cycle_count: int, weights: dict[str, float],
                 args: argparse.Namespace, stop_event: threading.Event, print_lock: threading.Lock,
                 fixed_cycle_seed: int | None = None, start_cycle: int = 0):
        self.board, self.worker_seed, self.cycle_count = board, worker_seed, cycle_count
        self.weights, self.args, self.stop_event, self.print_lock = weights, args, stop_event, print_lock
        self.fixed_cycle_seed = fixed_cycle_seed
        self.start_cycle = start_cycle
        self.state_dir = ROOT / "state" / board
        self.route_path = ROOT / "state" / f".{board}.soak.route"
        self.sd_path, self.prev_path = self.state_dir / "sd.img", self.state_dir / "sd_prev.img"
        self.db_path = self.state_dir / "data/diagnostics/events.db"
        self.serial_checked = self.db_rowid = 0
        self.records: list[CycleRecord] = []
        self.halted_reason: str | None = None
        self.observed_emu_offset_s: float | None = None

    def _append_record(self, rec: CycleRecord) -> None:
        if self.args.records_jsonl:
            with self.print_lock:
                with self.args.records_jsonl.open("a", encoding="utf-8") as out:
                    out.write(json.dumps(asdict(rec)) + "\n")
                    out.flush()

    def _gps_elapsed(self, driver: RunnerDriver) -> float:
        return json.loads(self._cmd(driver, "gps status")[3:])["elapsed_ms"] / 1000.0

    def _sleep_emu(self, driver: RunnerDriver, seconds: float) -> None:
        started = self._gps_elapsed(driver)
        deadline = time.monotonic() + 30
        while (remaining := seconds - (self._gps_elapsed(driver) - started)) > 0:
            if time.monotonic() >= deadline:
                raise StepFailure("emulated_delay", f"clock did not advance {seconds}s")
            self._sleep(driver, min(0.05, max(0.001, remaining / self.args.fast_scale)))

    def _recover(self, driver: RunnerDriver, stopped_by: str) -> list[dict[str, object]]:
        before = self._drain_findings(driver)
        self._boot_from_stopped(driver, stopped_by)
        wait_any(driver, [("setup", "serial", RE_SETUP)], 90.0, "recovery_setup")
        wait_any(driver, [("ev", "server", RE_EVENTS_200)], 90.0, "recovery_events")
        recovery = before + self._drain_findings(driver)
        self._cmd(driver, "power cut hold", expect="any")
        return recovery

    def _log(self, msg: str) -> None:
        ts = datetime.now(timezone.utc).strftime("%H:%M:%S")
        with self.print_lock:
            print(f"{ts} [{self.board}] {msg}", flush=True)

    def _build_cmd(self) -> list[str]:
        cmd = [sys.executable, "-u", str(ROOT / "esp-emu/run.py"), "--board", self.board,
               "--route", str(self.route_path), "--board-sim", "--fast", "--checkpoint-seconds", "0"]
        if not self.args.resume:
            cmd += ["--fresh", "--yes", "--start-utc", self.args.start_utc]
        elif not (self.state_dir / "world.json").exists():
            cmd += ["--start-utc", self.args.start_utc]
        for flag, val in (("--tracker-dir", self.args.tracker_dir), ("--server-python", self.args.server_python),
                          ("--esp-emu", self.args.esp_emu), ("--arduino-cli", self.args.arduino_cli)):
            if val:
                cmd += [flag, str(val)]
        return cmd

    def _cmd(self, driver: RunnerDriver, text: str, expect: str = "ok", timeout: float = 25.0) -> str:
        return driver.send_command(text, expect, None, timeout, time.monotonic() + timeout, f"do {text!r}")

    def _sleep(self, driver: RunnerDriver, seconds: float) -> None:
        if seconds > 0:
            driver.sleep(seconds, time.monotonic() + seconds + 15.0, f"sleep {seconds:.3f}s")

    def _drain_findings(self, driver: RunnerDriver) -> list[dict[str, object]]:
        driver.pump()
        new_lines = driver.by_stream["serial"][self.serial_checked:]
        self.serial_checked = len(driver.by_stream["serial"])
        self.db_rowid, db_findings = poll_events_db(self.db_path, self.db_rowid)
        return scan_serial_errors(new_lines) + db_findings

    def _boot_from_stopped(self, driver: RunnerDriver, stopped_by: str) -> None:
        if stopped_by == "cut_hold":
            self._cmd(driver, "power resume")
            return
        self._cmd(driver, "usb on", expect="any")
        try:
            wait_any(driver, [("on", "board", RE_POWER_ON)], 2.5, "wake_usb")
        except StepFailure:
            self._cmd(driver, "power short", expect="any")
            wait_any(driver, [("on", "board", RE_POWER_ON)], 10.0, "wake_key")

    def _ensure_stopped_after_pmu_race(self, driver: RunnerDriver) -> str:
        try:
            wait_any(driver, [("on", "board", RE_POWER_ON)], 1.5, "race_check_wake")
        except StepFailure:
            return "pmu_off"
        wait_any(driver, [("setup", "serial", RE_SETUP)], 60.0, "race_wake_setup")
        self._cmd(driver, "power cut hold")
        return "cut_hold"

    def _run_cycle(self, driver: RunnerDriver, spec: CycleSpec, stopped_by: str) -> tuple[str, list[dict[str, object]]]:
        ctype = spec.cycle_type
        restore_cmd = None
        if ctype == "g":
            fault_cmd = "server down" if spec.submode.startswith("down_") else "server error on"
            restore_cmd = "server up" if spec.submode.startswith("down_") else "server error off"
            self._cmd(driver, fault_cmd)

        self._boot_from_stopped(driver, stopped_by)

        if ctype == "d":
            if spec.submode in ("post_mount", "rev_mirror"):
                wait_any(driver, [("mnt", "serial", RE_MOUNT_OR_SETUP)], 45.0, "d_mount")
            self._sleep(driver, spec.offset_s)
            self._cmd(driver, "power cut hold")
            return "cut_hold", self._drain_findings(driver)

        wait_any(driver, [("setup", "serial", RE_SETUP)], 60.0, f"{ctype}_setup")
        findings = self._drain_findings(driver)
        if any(f["stop"] for f in findings):
            self._cmd(driver, "power cut hold", expect="any")
            if restore_cmd:
                self._cmd(driver, restore_cmd, expect="any")
            return "cut_hold", findings

        if ctype in ("a", "h"):
            wait_any(driver, [("trip", "serial", RE_TRIP_START)], 60.0, "a_trip_start")
            if ctype == "h":
                start = self._gps_elapsed(driver)
                deadline = time.monotonic() + 1800
                while (elapsed := self._gps_elapsed(driver) - start) < spec.emu_offset_s:
                    if self.stop_event.is_set() or time.monotonic() > deadline:
                        raise StepFailure("h_elapsed", "late-trip delay interrupted or timed out")
                    self._sleep(driver, min(0.5, max(0.001, (spec.emu_offset_s - elapsed) / self.args.fast_scale)))
                self.observed_emu_offset_s = elapsed
            else:
                self._sleep(driver, spec.offset_s)
            self._cmd(driver, "power cut hold")
            return "cut_hold", findings + self._drain_findings(driver)

        if ctype == "b":
            tag, _ = wait_any(
                driver, [("req", "server", RE_UPLOAD_REQ), ("ser", "serial", RE_UPLOAD_SER),
                         ("trip", "serial", RE_TRIP_START)], 45.0, "b_trigger",
            )
            usb_toggled = tag == "trip"
            if usb_toggled:
                self._cmd(driver, "usb off")
                wait_any(driver, [("end", "serial", RE_TRIP_END)], 45.0, "b_finalize")
                wait_any(driver, [("req", "server", RE_UPLOAD_REQ), ("ser", "serial", RE_UPLOAD_SER)], 45.0, "b_upload")
            self._sleep(driver, spec.offset_s)
            self._cmd(driver, "power cut hold")
            if usb_toggled:
                self._cmd(driver, "usb on")
            return "cut_hold", findings + self._drain_findings(driver)

        if ctype == "c":
            wait_any(driver, [("ev", "server", RE_EVENTS_200)], 60.0, "c_events_200")
            self._sleep(driver, spec.offset_s)
            self._cmd(driver, "power cut hold")
            return "cut_hold", findings + self._drain_findings(driver)

        if ctype == "e":
            self._cmd(driver, "usb off")
            self._cmd(driver, "gps sky off")
            wait_any(driver, [("prep", "serial", RE_PREP_POWEROFF)], 260.0, "e_prep")
            wait_any(driver, [("stopped", "runner", RE_PMU_STOPPED)], 30.0, "e_stopped")
            self._cmd(driver, "gps sky on")
            return "pmu_off", findings + self._drain_findings(driver)

        if ctype == "f":
            self._sleep(driver, spec.pre_delay_s)
            self._cmd(driver, "usb off")
            # VBUS removal must leave its IRQ batch before a long-press IRQ.
            self._sleep_emu(driver, 2)
            self._cmd(driver, "power long")
            wait_any(driver, [("prep", "serial", RE_PREP_POWEROFF)], 30.0, "f_prep")
            self._sleep(driver, spec.offset_s)
            if spec.submode == "usb_cancel":
                self._cmd(driver, "usb on")
                tag, _ = wait_any(driver, [("rec", "serial", RE_POWEROFF_RECOVERED), ("setup", "serial", RE_SETUP),
                                           ("stopped", "runner", RE_PMU_STOPPED)], 45.0, "f_cancel_outcome")
                if tag == "stopped":
                    return self._ensure_stopped_after_pmu_race(driver), findings + self._drain_findings(driver)
                self._sleep(driver, 0.25)
                if self._cmd(driver, "power cut hold", expect="any").startswith("ok"):
                    return "cut_hold", findings + self._drain_findings(driver)
                return self._ensure_stopped_after_pmu_race(driver), findings + self._drain_findings(driver)
            if self._cmd(driver, "power cut hold", expect="any").startswith("ok"):
                self._cmd(driver, "usb on")
                return "cut_hold", findings + self._drain_findings(driver)
            return "pmu_off", findings + self._drain_findings(driver)

        assert restore_cmd is not None
        self._sleep(driver, spec.pre_delay_s)
        if spec.submode.endswith("_outage_cut"):
            self._cmd(driver, "power cut hold")
            self._cmd(driver, restore_cmd)
            return "cut_hold", findings + self._drain_findings(driver)
        self._cmd(driver, restore_cmd)
        wait_any(driver, [("ev", "server", RE_EVENTS_200)], 90.0, "g_recovery_ev")
        self._sleep(driver, spec.offset_s)
        self._cmd(driver, "power cut hold")
        return "cut_hold", findings + self._drain_findings(driver)

    def run(self) -> list[CycleRecord]:
        write_soak_route(self.route_path)
        driver, worker_rng = RunnerDriver(self._build_cmd(), ROOT), resumed_rng(self.worker_seed, self.start_cycle)
        try:
            self._log(f"starting (worker_seed={self.worker_seed}, cycles={self.cycle_count})")
            with self.args.startup_lock if self.args.stagger_start else nullcontext():
                while True:
                    if self.stop_event.is_set() or (self.args.deadline and time.monotonic() >= self.args.deadline):
                        return self.records
                    if (not self.args.stagger_start or self.args.start_load_limit <= 0
                            or os.getloadavg()[0] < self.args.start_load_limit):
                        break
                    time.sleep(5)
                driver.start()
                driver.wait_ready(1800.0)
                wait_any(driver, [("setup", "serial", RE_SETUP)], 90.0, "initial_setup")
                wait_any(driver, [("ev", "server", RE_EVENTS_200)], 90.0, "initial_enroll")
                self._drain_findings(driver)
                self._cmd(driver, "power cut hold")
            stopped_by = "cut_hold"

            for idx in range(self.start_cycle + 1, self.cycle_count + 1):
                if self.stop_event.is_set() or (self.args.deadline is not None and time.monotonic() >= self.args.deadline):
                    break
                if (self.state_dir / ".soak-stop").exists():
                    self._log("stopping between cycles (.soak-stop requested)")
                    break
                cseed = self.fixed_cycle_seed if self.fixed_cycle_seed is not None else worker_rng.randrange(0, 2**32)
                spec = plan_cycle(cseed, self.weights, fast_scale=self.args.fast_scale)
                if self.args.keep_prev_image and self.sd_path.is_file():
                    snapshot_image(self.sd_path, self.prev_path)
                t0 = time.monotonic()
                self.observed_emu_offset_s = None
                cycle_error = False
                try:
                    stopped_by, findings = self._run_cycle(driver, spec, stopped_by)
                except Exception as exc:
                    cycle_error = True
                    findings = self._drain_findings(driver) + [
                        {"source": "driver", "kind": "harness_error", "stop": True, "line": str(exc)}]
                    try:
                        self._cmd(driver, "power cut hold", expect="any")
                    except Exception:
                        driver.stop()
                fat_rep = fatcheck.check_image(self.sd_path)
                elapsed = time.monotonic() - t0
                stop_board = cycle_error or fat_rep.status == "damaged" or any(bool(f["stop"]) for f in findings)
                rec = CycleRecord(
                    self.board, self.worker_seed, idx, spec.cycle_seed, spec.cycle_type, spec.submode,
                    spec.offset_s, spec.emu_offset_s, fat_rep.status, list(fat_rep.benign_kinds),
                    len(fat_rep.lost_clusters), len(fat_rep.fat_diffs),
                    list(fat_rep.damaged), findings, round(elapsed, 2), stop_board,
                )
                rec.arm, rec.firmware, rec.run_id = self.args.arm, self.args.firmware, self.args.run_id
                rec.event = "pmu_shutdown" if spec.cycle_type == "e" else "power_cut"
                if cycle_error:
                    rec.event = "harness_error"
                rec.phase = spec.submode
                rec.signature = fatcheck.signature_782(self.sd_path)
                rec.fat_detail = list(fat_rep.damaged) + list(fat_rep.benign)
                rec.observed_emu_offset_s = self.observed_emu_offset_s
                # A recovery boot belongs to the injected event, not the next
                # random cycle. Hold it stopped again for the next snapshot.
                if not stop_board:
                    try:
                        recovery = self._recover(driver, stopped_by)
                    except Exception as exc:
                        recovery = self._drain_findings(driver) + [
                            {"source": "driver", "kind": "harness_error", "stop": True, "line": str(exc)}]
                        try:
                            self._cmd(driver, "power cut hold", expect="any")
                        except Exception:
                            driver.stop()
                    rec.next_boot_codes = sorted({f["kind"] for f in recovery if str(f["kind"]).startswith("E")})
                    rec.firmware_findings.extend(recovery)
                    stop_board = stop_board or any(bool(f["stop"]) for f in recovery)
                    stopped_by = "cut_hold"
                    recovered_rep = fatcheck.check_image(self.sd_path)
                    rec.recovery_fat_status = recovered_rep.status
                    rec.recovery_signature = fatcheck.signature_782(self.sd_path)
                    rec.fat_detail.extend("recovery: " + s for s in recovered_rep.damaged + recovered_rep.benign)
                    if recovered_rep.status == "damaged":
                        stop_board, fat_rep, rec.fat_status = True, recovered_rep, "damaged"
                        rec.damaged.extend("recovery: " + s for s in recovered_rep.damaged)
                rec.stopped_board = stop_board
                rec.elapsed_s = round(time.monotonic() - t0, 2)
                self.records.append(rec)
                if stop_board or any(f["kind"] in ("E4008", "E4011", "crash") for f in rec.firmware_findings):
                    fdir = preserve_failure(self.state_dir, self.board, rec, fat_rep, driver.by_stream["serial"],
                                            self.prev_path if self.args.keep_prev_image else None,
                                            failure_root=self.args.failure_root, weights=self.weights,
                                            resumed=self.args.resume)
                    rec.failure_dir = str(fdir)
                self._append_record(rec)
                if stop_board:
                    self.halted_reason = f"cycle {idx} ({spec.cycle_type}, seed={spec.cycle_seed}): fat={fat_rep.status}"
                    self._log(f"STOPPED: {self.halted_reason}; preserved -> {fdir}")
                    break
                if idx % 10 == 0 or idx == self.cycle_count or findings or fat_rep.status != "ok":
                    note = f" benign={fat_rep.benign_kinds}" if fat_rep.benign_kinds else ""
                    fnote = f" fw={[f['kind'] for f in findings]}" if findings else ""
                    self._log(f"cycle {idx}/{self.cycle_count} type={spec.cycle_type}({spec.submode}) "
                              f"seed={spec.cycle_seed} fat={fat_rep.status}{note}{fnote} ({elapsed:.1f}s)")

        except Exception:
            # Build failures precede a run log; retain the runner's output too.
            error_dir = self.args.failure_root or ROOT / "state" / "soak-failures"
            error_dir.mkdir(parents=True, exist_ok=True)
            (error_dir / f"{self.args.run_id}-{self.board}-runner-tail.txt").write_text(
                "\n".join(driver.untagged[-80:] + driver.by_stream["serial"][-80:]) + "\n", encoding="utf-8")
            raise
        finally:
            driver.stop()
            self.route_path.unlink(missing_ok=True)
        return self.records


def summarize_records(records: list[CycleRecord], wall_s: float) -> dict[str, object]:
    per_type = {t: {"label": CYCLE_LABELS[t], "cycles": 0, "ok": 0, "benign": 0, "damaged": 0, "benign_kinds": {}}
                for t in CYCLE_TYPES}
    benign_totals: Counter[str] = Counter()
    fw_events: list[dict[str, object]] = []
    for r in records:
        row = per_type[r.cycle_type]
        row["cycles"] = int(row["cycles"]) + 1
        row[r.fat_status] = int(row[r.fat_status]) + 1
        for kind in r.benign_kinds:
            row["benign_kinds"][kind] = int(row["benign_kinds"].get(kind, 0)) + 1
            benign_totals[kind] += 1
        for f in r.firmware_findings:
            fw_events.append({"board": r.board, "cycle": r.cycle, "worker_seed": r.worker_seed,
                              "cycle_seed": r.cycle_seed, "type": r.cycle_type, "submode": r.submode,
                              "offset_s": r.offset_s, **f})
    total = len(records)
    return {
        "total_cycles": total, "wall_seconds": round(wall_s, 2),
        "cycles_per_hour": round(total / (wall_s / 3600.0), 1) if wall_s > 0 else 0.0,
        "ok": sum(1 for r in records if r.fat_status == "ok"),
        "benign": sum(1 for r in records if r.fat_status == "benign"),
        "damaged": sum(1 for r in records if r.fat_status == "damaged"),
        "benign_kinds": dict(sorted(benign_totals.items())),
        "per_type": per_type, "firmware_findings": fw_events,
        "stopped_boards": [
            {"board": r.board, "cycle": r.cycle, "cycle_seed": r.cycle_seed, "failure_dir": r.failure_dir}
            for r in records if r.stopped_board
        ],
    }


def format_summary(summary: dict[str, object]) -> str:
    lines = [
        f"Soak summary: {summary['total_cycles']} cycles in {summary['wall_seconds']:.1f}s "
        f"({summary['cycles_per_hour']:.1f} cycles/hr)",
        f"  FAT totals: ok={summary['ok']} benign={summary['benign']} damaged={summary['damaged']} "
        f"benign_kinds={summary['benign_kinds']}",
        "  Per cycle type:",
    ]
    for t in CYCLE_TYPES:
        row = summary["per_type"][t]
        lines.append(f"    {t} ({row['label']:<18}): cycles={row['cycles']:3d} ok={row['ok']:3d} "
                     f"benign={row['benign']:3d} damaged={row['damaged']:2d} benign_kinds={row['benign_kinds']}")
    fw = summary["firmware_findings"]
    lines.append(f"  Firmware findings (E4011/E4008/E4006/E4007/crash): {len(fw)}")
    for item in fw[:30]:
        lines.append(f"    {item['kind']} [{item['source']}] board={item['board']} cycle={item['cycle']} "
                     f"seed={item['cycle_seed']} type={item['type']}")
    if summary["stopped_boards"]:
        lines.append(f"  STOPPED BOARDS: {summary['stopped_boards']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Seeded SD power-cut soak driver for esp-emu/run.py")
    ap.add_argument("--cycles", type=int, default=300)
    ap.add_argument("--boards", type=int, default=1)
    ap.add_argument("--board", default=None)
    ap.add_argument("--board-prefix", default="soak-")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--cycle-seed", type=int, default=None)
    ap.add_argument("--only-type", choices=CYCLE_TYPES, default=None)
    ap.add_argument("--weights", default=None)
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--cycle-offsets", type=Path,
                    help="JSON board-to-completed-cycle counts; continue seeds with --resume")
    ap.add_argument("--start-utc", default=DEFAULT_START_UTC)
    ap.add_argument("--fast-scale", type=float, default=7.0)
    ap.add_argument("--keep-prev-image", action=argparse.BooleanOptionalAction, default=True)
    ap.add_argument("--tracker-dir", type=Path, default=None)
    ap.add_argument("--server-python", type=Path, default=None)
    ap.add_argument("--esp-emu", type=Path, default=None)
    ap.add_argument("--arduino-cli", default=None)
    ap.add_argument("--reset-mode", choices=("soft", "wdt710", "mixed", "updel", "updel-wdt"))
    ap.add_argument("--stop-at-epoch", type=int, help="stop admitting reset cycles at this Unix timestamp")
    ap.add_argument("--results-dir", type=Path)
    ap.add_argument("--summary-json", type=Path, default=None)
    ap.add_argument("--records-jsonl", type=Path)
    ap.add_argument("--failure-root", type=Path)
    ap.add_argument("--arm", default="")
    ap.add_argument("--firmware", default="")
    ap.add_argument("--run-id", default="")
    ap.add_argument("--max-wall-seconds", type=float, default=None,
                    help="Stop between cycles after this run's wall-time budget")
    ap.add_argument("--stagger-start", action="store_true",
                    help="Start one board at a time (Linux)")
    ap.add_argument("--start-load-limit", type=float, default=23.0,
                    help="Maximum Linux load for staggered startup; 0 disables the load wait")
    args = ap.parse_args(argv)
    args.startup_lock = threading.Lock()
    args.deadline = time.monotonic() + args.max_wall_seconds if args.max_wall_seconds is not None else None
    if args.records_jsonl:
        args.records_jsonl.parent.mkdir(parents=True, exist_ok=True)

    worker_class = SoakWorker
    if args.reset_mode:
        from reset_campaign import ResetWorker
        if not (args.firmware and args.run_id and args.results_dir):
            ap.error("reset campaigns need --firmware, --run-id and --results-dir")
        if args.firmware not in ("v1.07", "v1.14"):
            ap.error("reset campaigns support --firmware v1.07 or v1.14")
        if args.cycle_offsets:
            ap.error("--cycle-offsets is not supported with --reset-mode")
        if args.reset_mode == "wdt710" and args.firmware != "v1.07":
            ap.error("wdt710 replay requires v1.07")
        if args.only_type or args.weights:
            ap.error("reset campaigns select their own SD activity mix")
        if args.summary_json is None:
            if re.fullmatch(r"[A-Za-z0-9_-]+", args.run_id) is None:
                ap.error("specify --summary-json or use a filename-safe run ID")
            args.summary_json = args.results_dir / f"summary-{args.run_id}.json"
        if args.reset_mode.startswith("updel"):
            from upload_delete import UploadDeleteWorker
            worker_class = UploadDeleteWorker
        else:
            worker_class = ResetWorker

    if args.only_type and args.weights:
        ap.error("specify either --only-type or --weights, not both")
    weights = ({k: (1.0 if k == args.only_type else 0.0) for k in CYCLE_TYPES} if args.only_type
               else parse_weights(args.weights) if args.weights else dict(DEFAULT_WEIGHTS))
    if args.cycle_seed is not None:
        boards, counts = [args.board or f"{args.board_prefix}replay"], [1]
    elif args.board:
        boards, counts = [args.board], [args.cycles]
    else:
        if args.boards < 1:
            ap.error("--boards must be >= 1")
        boards = [f"{args.board_prefix}{i:02d}" for i in range(1, args.boards + 1)]
        base, rem = divmod(args.cycles, args.boards)
        counts = [base + (1 if i < rem else 0) for i in range(args.boards)]

    offsets = {}
    if args.cycle_offsets:
        if not args.resume or args.cycle_seed is not None:
            ap.error("--cycle-offsets requires --resume and cannot be combined with --cycle-seed")
        try:
            offsets = json.loads(args.cycle_offsets.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            ap.error(f"cannot read cycle offsets: {exc}")
        limits = dict(zip(boards, counts, strict=True))
        if not isinstance(offsets, dict) or any(
            b not in limits or type(n) is not int or not 0 <= n <= limits[b] for b, n in offsets.items()
        ):
            ap.error("cycle offsets must map selected boards to counts between zero and their cycle target")

    stop_event, print_lock = threading.Event(), threading.Lock()
    signal.signal(signal.SIGINT, lambda *_: stop_event.set())
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, lambda *_: stop_event.set())

    workers = [
        worker_class(b, args.seed + i, n, weights, args, stop_event, print_lock, fixed_cycle_seed=args.cycle_seed,
                     start_cycle=offsets.get(b, 0))
        for i, (b, n) in enumerate(zip(boards, counts, strict=True)) if n > 0
    ]
    started, all_records, errors = time.monotonic(), [], []
    with ThreadPoolExecutor(max_workers=len(workers)) as pool:
        futs = {pool.submit(w.run): w for w in workers}
        for fut in as_completed(futs):
            w = futs[fut]
            try:
                all_records.extend(fut.result())
            except Exception as exc:
                all_records.extend(w.records)
                errors.append(f"{w.board}: {exc}")
                print(f"[{w.board}] ERROR: {exc}", file=sys.stderr, flush=True)

    summary = summarize_records(all_records, time.monotonic() - started)
    summary.update(seed=args.seed, boards=boards, weights=weights, cycle_offsets=offsets, errors=errors,
                   records=[asdict(r) for r in all_records])
    if args.reset_mode:
        summary.update(arm=args.arm or "B", firmware=args.firmware, run_id=args.run_id, reset_mode=args.reset_mode,
                       completed_events=sum(r.event != "incomplete" for r in all_records),
                       incomplete_attempts=sum(r.event == "incomplete" for r in all_records))
    out_json = args.summary_json or (
        ROOT / "state" / f"soak-summary-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.json"
    )
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print("\n" + format_summary(summary), flush=True)
    print(f"Summary saved: {out_json}", flush=True)
    return 1 if (summary["damaged"] or summary["stopped_boards"] or errors) else 0


if __name__ == "__main__":
    raise SystemExit(main())
