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
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import random
import re
import shutil
import shlex
import signal
import sqlite3
import struct
import sys
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
for _dir in (ROOT / "esp-emu", ROOT / "tools"):
    if str(_dir) not in sys.path:
        sys.path.insert(0, str(_dir))

import fatcheck  # noqa: E402
import sdtrace  # noqa: E402
from scenario import RunnerDriver, StepFailure, latest_run_log  # noqa: E402

CYCLE_TYPES = ("a", "b", "c", "d", "e", "f", "g", "h", "s")
CYCLE_LABELS = {
    "a": "drive_gpx_append", "b": "upload_and_delete", "c": "diag_journal_ack",
    "d": "early_boot", "e": "clean_power_off", "f": "shutdown_race", "g": "server_outage",
    "h": "late_trip_append", "s": "sd_out_in",
}
# About 1 cycle in 10 is a late-trip cut (h), so mid-trip cluster allocations get hit too.
DEFAULT_WEIGHTS = {"a": 22.0, "b": 18.0, "c": 24.0, "d": 20.0, "e": 2.0, "f": 10.0, "g": 8.0, "h": 12.0}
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
    ("E4001", False, re.compile(r"\bE4001\b|microSD unavailable|no microSD card or mount failed")),
    ("E4011", True, re.compile(r"WARNING: microSD filesystem check failed|\bE4011\b")),
    ("crash", True, re.compile(r"Guru Meditation|Backtrace:|abort\(\) was called|assert failed")),
    ("E4006", False, re.compile(r"ERROR: (?:could not create trip file|write to .* failed|could not finalize)|\bE4006\b")),
    ("E4007", False, re.compile(r"fsck: could not repair|\bE4007\b")),
    ("E4008", False, re.compile(r"\bE4008\b")),
)
WATCHED_EVENT_CODES = (4001, 4006, 4007, 4008, 4011)


@dataclass
class CycleSpec:
    cycle_seed: int
    cycle_type: str
    submode: str
    offset_s: float
    emu_offset_s: float | None = None
    pre_delay_s: float = 0.0
    variant: str = ""
    absent_s: float = 0.0
    reseat_after_writes: int = 0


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
    injection: dict[str, object] = field(default_factory=dict)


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
    if ctype == "s":
        phase = rng.choice(("gpx_append", "upload_delete", "ack_write", "boot_mount", "shutdown_seal"))
        variant = rng.choice(("i", "ii", "iii", "iv", "v"))
        return CycleSpec(cycle_seed, ctype, phase, round(rng.uniform(0, 0.15 if phase == "shutdown_seal" else 2), 3),
                         variant=variant, absent_s=round(0 if variant == "v"
                                                       else rng.uniform(0, 30), 3))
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


def force_spec(spec: CycleSpec, args: argparse.Namespace, index: int) -> CycleSpec:
    """Pin a type-s cycle's phase, variant and offset for a replay.

    --force-offsets cycles through its values by cycle number, so a few cycles
    sweep the neighbourhood of one reported timing.
    """
    if spec.cycle_type != "s":
        return spec
    phase = getattr(args, "force_phase", None) or spec.submode
    variant = getattr(args, "force_variant", None) or spec.variant
    offsets = getattr(args, "force_offsets", None)
    offset = offsets[(index - 1) % len(offsets)] if offsets else spec.offset_s
    absent = 0.0 if variant == "v" else spec.absent_s
    after = getattr(args, "reseat_on_write", None)
    return replace(spec, submode=phase, variant=variant, offset_s=offset, absent_s=absent,
                   reseat_after_writes=after[(index - 1) % len(after)] if after else 0)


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


def fat_write_diff(previous: Path, current: Path, report: fatcheck.FatCheckReport) -> dict[str, object]:
    """Capture FAT-sector changes, including invalid entries after reinsertion."""
    if not previous.is_file() or not report.bpb:
        return {}
    b = report.bpb
    changed, invalid, dumps = [], [], []
    with previous.open("rb") as old, current.open("rb") as new:
        base = b["start_lba"] + b["reserved"]
        old.seek(base * 512)
        new.seek(base * 512)
        for sector in range(b["num_fats"] * b["fat_sz"]):
            a, z = old.read(512), new.read(512)
            if a == z:
                continue
            changed.append(base + sector)
            for i in range(128):
                before, after = struct.unpack_from("<I", a, i * 4)[0], struct.unpack_from("<I", z, i * 4)[0]
                cluster = (sector % b["fat_sz"]) * 128 + i
                valid = (after & fatcheck.FAT_MASK == 0x0FFFFF00 | b["media"] if cluster == 0
                         else (after & fatcheck.FAT_MASK | 0x0C000000) >= fatcheck.EOC if cluster == 1
                         else fatcheck._valid_entry(after, b["clusters"] + 1))
                if before != after and not valid and len(invalid) < 32:
                    invalid.append(dict(lba=base + sector, cluster=cluster, old=before, new=after))
                    if len(dumps) < 4:
                        dumps.append(dict(lba=base + sector, before=a.hex(), after=z.hex()))
    return dict(changed_sectors=changed, invalid_updates=invalid, invalid_sector_dumps=dumps)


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


def boot_observation(db_path: Path, findings: list[dict[str, object]]) -> dict[str, object]:
    """Separate current-boot diagnostics from queued events about older boots."""
    with closing(sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)) as db:
        row = db.execute("SELECT snapshot_json FROM devices WHERE device_id='emu-01'").fetchone()
    status = json.loads(row[0]) if row else {}
    active = status.get("active", [])
    active_codes = sorted({f"E{v['code']}" if isinstance(v, dict) else f"E{v}" for v in active})
    current, historical = set(), set()
    for finding in findings:
        code = finding["kind"]
        if not code.startswith("E"):
            continue
        detail = json.loads(finding["detail"]) if finding["source"] == "events.db" else {}
        (current if not detail or detail.get("boot_counter") == status.get("boot_counter") else historical).add(code)
    return dict(boot_counter=status.get("boot_counter"), active_codes=active_codes,
                current_boot_codes=sorted(current), historical_codes=sorted(historical))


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
                     single_replay: str | None = None, tracker_dir: Path | None = None) -> Path:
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
    replay_board = f"c782{rec.arm.lower()}-replay" if rec.arm else board[:20] + "-replay"
    replay_base = f"python3 tools/power_cut_soak.py --board {replay_board}"
    if tracker_dir:
        replay_base += " --tracker-dir " + shlex.quote(str(tracker_dir))
    weight_arg = ",".join(f"{k}={v:g}" for k, v in (weights or DEFAULT_WEIGHTS).items())
    replay = replay_command or f"{replay_base} --seed {rec.worker_seed} --cycles {rec.cycle} --weights {weight_arg}"
    payload = {
        "cycle": asdict(rec), "fatcheck": fat_report.to_dict(), "replay_full_history": replay,
        "replay_single_cycle": (single_replay if replay_command else
                                f"{replay_base} --cycle-seed {rec.cycle_seed} --only-type {rec.cycle_type}"),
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
        self.injection: dict[str, object] = {}
        self.trace = sdtrace.TraceReader(self.state_dir / "sd-writes.tr")
        self.cycle_writes: list[sdtrace.CardWrite] = []

    def _collect_trace(self) -> None:
        self.cycle_writes.extend(self.trace.poll())

    def _wait_card_writes(self, driver: RunnerDriver, count: int, timeout: float = 20.0) -> None:
        """Block until the card write log shows `count` more writes (a replay aid)."""
        seen, deadline = 0, time.monotonic() + timeout
        while seen < count:
            new = self.trace.poll()
            self.cycle_writes.extend(new)
            seen += len(new)
            if time.monotonic() >= deadline:
                raise StepFailure("card write wait", f"only {seen} of {count} card writes seen")
            driver.pump()
            time.sleep(0.001)

    def _stamp_record(self, rec: CycleRecord) -> None:
        rec.arm, rec.firmware, rec.run_id = self.args.arm, self.args.firmware, self.args.run_id
        if rec.cycle_type == "s" and rec.event == "power_cut":
            rec.event = "sd_out_in"
        rec.phase = rec.phase or rec.submode

    def _append_record(self, rec: CycleRecord) -> None:
        self._stamp_record(rec)
        if self.args.records_jsonl:
            self.args.records_jsonl.parent.mkdir(parents=True, exist_ok=True)
            with self.print_lock, self.args.records_jsonl.open("a", encoding="utf-8") as out:
                out.write(json.dumps(asdict(rec)) + "\n")
                out.flush()

    def _emu_time(self, driver: RunnerDriver) -> float:
        reply = self._cmd(driver, "gps status")
        return json.loads(reply[3:])["elapsed_ms"] / 1000.0

    def _sleep_emu(self, driver: RunnerDriver, seconds: float) -> float:
        """Wait `seconds` of emulated (GPS clock) time and return how long it really took."""
        start = self._emu_time(driver)
        deadline = time.monotonic() + max(90, seconds * 5)
        now = start
        while now - start < seconds:
            if time.monotonic() >= deadline:
                raise StepFailure("emulated delay", "GPS clock did not reach the requested elapsed time")
            remaining = seconds - (now - start)
            self._sleep(driver, min(0.05, max(0.001, remaining / getattr(self.args, "fast_scale", 7.0))))
            now = self._emu_time(driver)
        return now - start

    def _run_hotswap(self, driver: RunnerDriver, spec: CycleSpec, stopped_by: str):
        event_start = len(driver.events)
        self._boot_from_stopped(driver, stopped_by)
        if spec.submode == "boot_mount":
            wait_any(driver, [("pmu", "serial", re.compile(r"PMU ready, MAX-M10S GPS rail"))], 60, "s_pre_mount")
        else:
            wait_any(driver, [("setup", "serial", RE_SETUP)], 60, "s_setup")
            if spec.submode == "gpx_append":
                wait_any(driver, [("trip", "serial", RE_TRIP_START)], 60, "s_trip")
            elif spec.submode == "upload_delete":
                tag, _ = wait_any(driver, [("upload", "serial", RE_UPLOAD_SER),
                    ("req", "server", RE_UPLOAD_REQ), ("trip", "serial", RE_TRIP_START)], 60, "s_upload_trigger")
                if tag == "trip":
                    self._cmd(driver, "usb off")
                    wait_any(driver, [("upload", "serial", RE_UPLOAD_SER),
                        ("req", "server", RE_UPLOAD_REQ)], 60, "s_upload")
            elif spec.submode == "ack_write":
                wait_any(driver, [("ack", "server", RE_EVENTS_200)], 60, "s_ack")
            else:
                self._cmd(driver, "usb off")
                # Give the VBUS interrupt batch time to clear before injecting
                # a long-press IRQ; a physical hold also takes time to mature.
                self._sleep_emu(driver, 2)
                self._cmd(driver, "power long")
                wait_any(driver, [("seal", "serial", RE_PREP_POWEROFF)], 45, "s_shutdown")
        reseat_on_write = spec.reseat_after_writes
        try:
            if reseat_on_write and spec.variant == "v":
                # Replay aid: reseat right after the Nth card write that follows the phase trigger.
                self._collect_trace()
                self._wait_card_writes(driver, reseat_on_write)
                actual_offset = None
            elif spec.submode == "shutdown_seal":
                # Clock-query round trips can outlive this narrow window.
                self._sleep(driver, spec.offset_s / getattr(self.args, "fast_scale", 7.0))
                actual_offset = None
            else:
                actual_offset = self._sleep_emu(driver, spec.offset_s)
        except StepFailure:
            driver.pump()
            if spec.submode != "shutdown_seal" or not any(
                    stream == "runner" and RE_PMU_STOPPED.search(line) for stream, line in driver.events[event_start:]):
                raise
            self.injection = dict(phase_missed="PMU stopped before card removal", injected_while_running=False)
            return "pmu_off", self._drain_findings(driver)
        self.injection = dict(variant=spec.variant, requested_absent_s=spec.absent_s,
                              requested_offset_emu_s=spec.offset_s, actual_offset_emu_s=actual_offset)
        self.injection["wall_reseat_start"] = time.time()
        reply = self._cmd(driver, "sd reseat" if spec.variant == "v" else "sd out", expect="any")
        self.injection["wall_reseat_end"] = time.time()
        if "next boot" in reply or reply == "error chip is powered off":
            self._cmd(driver, "sd in")
            self.injection["phase_missed"] = "PMU stopped before card removal"
            self.injection["injected_while_running"] = False
            return "pmu_off", self._drain_findings(driver)
        if not reply.startswith("ok"):
            raise StepFailure("card removal", reply)
        self.injection["injected_while_running"] = True
        if spec.variant == "v":
            reseat = json.loads(reply.split(" ", 3)[3])
            self.injection["reseat_upper_bound_emu_s"] = reseat["upper_bound_emu_s"]
            self.injection["reseat_hold_ms"] = reseat.get("hold_ms")
            self.injection["reseat_held_emu_ms"] = reseat.get("held_emu_ms")
            self.injection["reseat_hold_met"] = reseat.get("hold_met")
        if spec.submode == "shutdown_seal":
            self.injection["offset_clock"] = "wall sleep / fast_scale; no clock query before removal"
        if spec.variant == "iv":
            reply = self._cmd(driver, "power cut hold", expect="any")
            stopped_by = "cut_hold" if reply.startswith("ok") else "pmu_off"
            self._cmd(driver, "sd in")
            self.injection["absent_clock"] = "off after pull; no emulated time while stopped"
        else:
            try:
                if spec.variant != "v":
                    absent_start = self._emu_time(driver)
                    self._sleep_emu(driver, spec.absent_s)
                    self._cmd(driver, "sd in")
                    self.injection["actual_absent_emu_s"] = self._emu_time(driver) - absent_start
                # Allow the stale mounted filesystem to attempt writes on the card.
                if spec.variant == "ii":
                    self._cmd(driver, "reset")
                    wait_any(driver, [("setup", "serial", RE_SETUP)], 90, "s_soft_reset")
                elif spec.variant in ("i", "v"):
                    self.injection["after_insert_emu_s"] = self._sleep_emu(driver, 15)
                reply = self._cmd(driver, "power cut hold", expect="any")
                stopped_by = "cut_hold" if reply.startswith("ok") else "pmu_off"
            except StepFailure:
                # Shutdown can turn the chip off while the card is absent.
                driver.pump()
                if not any(RE_PMU_STOPPED.search(line) for stream, line in driver.events[event_start:]
                           if stream == "runner"):
                    raise
                self._cmd(driver, "sd in")
                stopped_by = "pmu_off"
                self.injection["pmu_off_during_absence"] = True
        self._collect_card_artifacts(driver)
        if stopped_by == "cut_hold":
            self._cmd(driver, "usb on")
        return stopped_by, self._drain_findings(driver)

    def _collect_card_artifacts(self, driver: RunnerDriver) -> None:
        """Record what the runner's sector-0 guard saw after the card went back in (issue #39)."""
        reply = self._cmd(driver, "sd guard", expect="any", timeout=30.0)
        if not reply.startswith("ok sd guard "):
            self.injection["card_guard_error"] = reply
            return
        events = json.loads(reply.split(" ", 3)[3])["events"]
        if events:
            self.injection["emulator_artifact"] = events
            self._log("emulator artifact: ESP-EMU's card model changed sector 0 after the card went back in "
                      f"(repaired={all(e.get('repaired') for e in events)}); not counted as firmware damage")

    def _e4008_followups(self, driver: RunnerDriver, stopped_by: str):
        followups, findings = [], []
        report = fatcheck.check_image(self.sd_path)
        self.injection["e4008_followup_boots"] = followups
        try:
            for _ in range(2):
                self._boot_from_stopped(driver, stopped_by)
                wait_any(driver, [("setup", "serial", RE_SETUP)], 90, "s_e4008_setup")
                wait_any(driver, [("ack", "server", RE_EVENTS_200)], 90, "s_e4008_ack")
                self._sleep_emu(driver, 3)
                self._cmd(driver, "power cut hold")
                stopped_by = "cut_hold"
                extra = self._drain_findings(driver)
                report = fatcheck.check_image(self.sd_path)
                observation = boot_observation(self.db_path, extra)
                observation["fat_status"] = report.status
                followups.append(observation)
                findings += extra
                if report.status == "damaged" or any(f["stop"] for f in extra):
                    break
        except Exception as exc:
            driver.stop()
            findings += self._drain_findings(driver)
            findings.append(dict(source="driver", kind="harness_error", stop=True, line=str(exc)))
            report = fatcheck.check_image(self.sd_path)
        self.injection["e4008_persisted"] = any(
            "E4008" in o["active_codes"] or "E4008" in o["current_boot_codes"] for o in followups)
        self.injection["e4008_followup_complete"] = len(followups) == 2 and not any(f["stop"] for f in findings)
        return stopped_by, findings, report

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
        hold = getattr(self.args, "reseat_hold_ms", None)
        if hold is not None:
            cmd += ["--reseat-hold-ms", str(hold)]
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
        if ctype == "s":
            return self._run_hotswap(driver, spec, stopped_by)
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
                start = self._emu_time(driver)
                deadline = time.monotonic() + 1800
                while (elapsed := self._emu_time(driver) - start) < spec.emu_offset_s:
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
                if self.args.objects_from:
                    destination = Path(os.environ.get("EMU_BUILD_ROOT", ROOT / "build")).expanduser() / self.board / "objects"
                    source = self.args.objects_from.resolve()
                    if source != destination.resolve():
                        shutil.copytree(source, destination, dirs_exist_ok=True)
                    self._log("reused Arduino objects; normal per-board build validation remains enabled")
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
                spec = force_spec(plan_cycle(cseed, self.weights, fast_scale=self.args.fast_scale),
                                  self.args, idx)
                if self.args.keep_prev_image and self.sd_path.is_file():
                    snapshot_image(self.sd_path, self.prev_path)
                self.trace.poll()
                self.cycle_writes = []
                t0 = time.monotonic()
                self.observed_emu_offset_s = None
                self.injection = {}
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
                sig = fatcheck.signature_782(self.sd_path)
                next_findings = []
                if (spec.cycle_type == "s" and not cycle_error and fat_rep.status != "damaged"
                        and not any(f["stop"] for f in findings) and not getattr(self.args, "quick", False)):
                    # Scan this event's recovery boot now, before appending its record.
                    try:
                        self._boot_from_stopped(driver, stopped_by)
                        wait_any(driver, [("setup", "serial", RE_SETUP)], 90, "s_recovery_setup")
                        wait_any(driver, [("ack", "server", RE_EVENTS_200)], 60, "s_recovery_ack")
                        self._sleep(driver, 0.15)
                        self._cmd(driver, "power cut hold")
                        stopped_by = "cut_hold"
                        next_findings = self._drain_findings(driver)
                    except Exception as exc:
                        driver.stop()
                        next_findings = self._drain_findings(driver)
                        next_findings.append(dict(source="driver", kind="harness_error", stop=True, line=str(exc)))
                    after = fatcheck.check_image(self.sd_path)
                    if after.status == "damaged" or fat_rep.status == "ok":
                        fat_rep = after
                    sig = fatcheck.signature_782(self.sd_path)
                    findings += next_findings
                    if not any(f["stop"] for f in findings):
                        self.injection["recovery_boot"] = boot_observation(self.db_path, next_findings)
                        if any(f["kind"] == "E4008" for f in findings):
                            stopped_by, extra, rep = self._e4008_followups(driver, stopped_by)
                            findings += extra
                            if rep.status == "damaged" or fat_rep.status == "ok":
                                fat_rep = rep
                            sig = fatcheck.signature_782(self.sd_path)
                elapsed = time.monotonic() - t0
                stop_board = cycle_error or fat_rep.status == "damaged" or any(bool(f["stop"]) for f in findings)
                rec = CycleRecord(
                    self.board, self.worker_seed, idx, spec.cycle_seed, spec.cycle_type, spec.submode,
                    spec.offset_s, spec.emu_offset_s, fat_rep.status, list(fat_rep.benign_kinds),
                    len(fat_rep.lost_clusters), len(fat_rep.fat_diffs),
                    list(fat_rep.damaged), findings, round(elapsed, 2), stop_board,
                )
                self._stamp_record(rec)
                if spec.cycle_type == "e":
                    rec.event = "pmu_shutdown"
                if cycle_error:
                    rec.event = "harness_error"
                rec.fat_detail = list(fat_rep.damaged) + list(fat_rep.benign)
                rec.observed_emu_offset_s = self.observed_emu_offset_s
                # A recovery boot belongs to the injected event, not the next
                # random cycle. Hold it stopped again for the next snapshot.
                if not stop_board and spec.cycle_type != "s":  # type s runs its own recovery boot above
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
                rec.signature, rec.injection = sig, dict(self.injection)
                if spec.cycle_type == "s":
                    rec.injection.update(variant=spec.variant, requested_absent_s=spec.absent_s)
                    rec.injection["fat_writes"] = fat_write_diff(self.prev_path, self.sd_path, fat_rep)
                    if "wall_reseat_start" in self.injection and self.trace.size():
                        self._collect_trace()
                        rec.injection["card_trace"] = sdtrace.summarize_around(
                            self.cycle_writes, float(self.injection["wall_reseat_start"]),
                            float(self.injection["wall_reseat_end"]), sdtrace.reserved_sectors(self.prev_path))
                    rec.next_boot_codes = sorted({f["kind"] for f in next_findings if f["kind"].startswith("E")})
                reserved_hit = reserved_writes_unexplained(rec.injection)
                if (stop_board or sig["full_match"] or reserved_hit
                        or any(f["kind"] in ("E4008", "E4011", "crash") for f in rec.firmware_findings)):
                    fdir = preserve_failure(self.state_dir, self.board, rec, fat_rep, driver.by_stream["serial"],
                                            self.prev_path if self.args.keep_prev_image else None,
                                            failure_root=self.args.failure_root, weights=self.weights,
                                            resumed=self.args.resume, tracker_dir=self.args.tracker_dir)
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
            (error_dir / f"{self.args.run_id or self.board}-{self.board}-runner-tail.txt").write_text(
                "\n".join(driver.untagged[-80:] + [f"[{s}] {t}" for s, t in driver.events[-80:]]) + "\n",
                encoding="utf-8")
            raise
        finally:
            driver.stop()
            self.route_path.unlink(missing_ok=True)
        return self.records


def reserved_writes_unexplained(injection: dict[str, object]) -> int:
    """Writes below the first FAT sector that no known card-model artifact accounts for.

    The runner's guard reports the card model zeroing sector 0 after a swap. Those zero writes
    to LBA 0 are emulator artifacts; any other reserved-area write still counts.
    """
    trace = injection.get("card_trace", {})
    count = int(trace.get("reserved_write_count", 0))
    if injection.get("emulator_artifact"):
        count -= sum(1 for w in trace.get("reserved_writes", []) if w.get("lba") == 0 and w.get("zero"))
    return max(count, 0)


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
        "emulator_artifacts": sum(1 for r in records if r.injection.get("emulator_artifact")),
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
        f"  Emulator artifacts (card model; not firmware damage): {summary['emulator_artifacts']}",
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
    ap.add_argument("--stagger-start", "--serial-builds", dest="stagger_start", action="store_true",
                    help="Build and start boards one at a time (Linux)")
    ap.add_argument("--start-load-limit", type=float, default=23.0,
                    help="Maximum Linux load for staggered startup; 0 disables the load wait")
    ap.add_argument("--force-phase", choices=("gpx_append", "upload_delete", "ack_write", "boot_mount", "shutdown_seal"),
                    default=None, help="replay: pin every type-s cycle to this phase")
    ap.add_argument("--force-variant", choices=("i", "ii", "iii", "iv", "v"), default=None,
                    help="replay: pin every type-s cycle to this variant")
    ap.add_argument("--force-offsets", type=lambda t: [float(x) for x in t.split(",") if x], default=None,
                    help="replay: comma-separated emulated-second offsets used cycle by cycle")
    ap.add_argument("--reseat-on-write", type=lambda t: [int(x) for x in t.split(",") if x], default=None,
                    help="replay: comma-separated counts, used cycle by cycle; a variant v reseat comes right "
                         "after that many card writes follow the phase trigger (needs the strace wrapper "
                         "that writes sd-writes.tr)")
    ap.add_argument("--reseat-hold-ms", type=int, default=None, metavar="MS",
                    help="Emulated ms an `sd reseat` keeps the card out (runner default 20; 0 = back-to-back, "
                         "which can make the card model zero sector 0)")
    ap.add_argument("--quick", action="store_true",
                    help="type s: skip the recovery boot and E4008 follow-ups (about twice as many cycles per hour; "
                         "next_boot_codes stays empty). The next cycle's own boot still scans the card")
    ap.add_argument("--objects-from", type=Path, default=None,
                    help="Reuse a finished Arduino objects directory; each board still builds its own settings")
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
