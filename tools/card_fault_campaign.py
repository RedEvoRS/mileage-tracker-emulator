#!/usr/bin/env python3
"""Card failure campaign: damage the emulated card while the chip is off.

Each sequence restores a healthy populated SD snapshot, optionally runs one
seeded soak phase, applies one failure from card_faults.py, then observes later
boots with seeded actions (ack, early boot, driving, upload, power-off). Flash
and server counters carry on between sequences; only the card is restored.
Damage the test injects is recorded apart from sectors the firmware changed.

Board settings come from state/<board>/run.json (made on first use). The card,
flash and trips are recreated at every start.
"""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict
import json
from pathlib import Path
import random
import re
import secrets
import shlex
import shutil
import signal
import socket
import threading
import time

import card_faults
import fatcheck
import power_cut_soak as soak
from scenario import RunnerDriver, StepFailure
import mkfat32

soak.WATCHED_EVENT_CODES = (*soak.WATCHED_EVENT_CODES, 4001)

ACTIONS = {"ack_cut": 35, "early_cut": 15, "drive_cut": 20, "upload_cut": 15, "shutdown": 15}
# The real card's layout: 1,170 reserved sectors, two 7,607-sector FATs, data at
# 8 MiB. Smaller clusters keep the image at 256 MiB.
LAYOUT = dict(size_mib=256, spc=4, reserved=1170, fat_sectors=7607)
# Same sector layout with 4 KiB clusters, so a short trip fits one cluster as
# it does on the real card (32 KiB clusters there; FAT32 needs 65,525+ clusters).
LAYOUT_4K = dict(size_mib=512, spc=8, reserved=1170, fat_sectors=7607)
SCRIPTS = ("delete", "ack_delete", "alloc_delete")
RE_NOTE = re.compile(r"Trip storage|Trip started|Trip finalized|Upload /trips|fsck:|ERROR|WARNING|\bE\d{4}\b|"
                     r"Guru Meditation|abort\(\)|assert failed|Preparing PMU|Setup complete|rst:0x")
RE_UPLOADED = re.compile(r"Upload /trips/(t\d+)\.gpx.*HTTP 200")


def write_state(state: Path, layout: dict = LAYOUT) -> None:
    """Fresh card, flash and server data, keeping the board's saved settings."""
    saved = state / "run.json"
    if saved.is_file():
        config = json.loads(saved.read_text())
    else:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            config = dict(port=probe.getsockname()[1], token=secrets.token_hex(32), display_tz="UTC")
    config["enrolled"] = False  # empty server data, so the build enrols again
    shutil.rmtree(state, ignore_errors=True)
    (state / "logs").mkdir(parents=True)
    saved.write_text(json.dumps(config))
    mkfat32.create_fat32(str(state / "sd.img"), **layout)


def tracing_emulator(folder: Path, strace: Path, libs: Path | None) -> Path:
    """A stand-in for esp-emu that records every write to the card image.

    strace -D leaves esp-emu as the runner's own child, so signals and exit
    codes are unchanged. The trace is appended to sd-writes.tr beside sd.img.
    """
    wrapper = folder / "esp-emu-traced"
    real = Path.home() / "esp-emu-1.5.0/esp-emu-1.5.0-x86_64-unknown-linux-gnu/esp-emu"
    env = f"LD_LIBRARY_PATH={shlex.quote(str(libs))} " if libs else ""
    wrapper.write_text(f"""#!/bin/sh
card=
previous=
for arg in "$@"; do
  [ "$previous" = --sd ] && card=${{arg%%,*}}
  previous=$arg
done
[ -n "$card" ] || exec {shlex.quote(str(real))} "$@"
exec env {env}{shlex.quote(str(strace))} -D -f --seccomp-bpf -e trace=lseek,write -e signal=none -qq -xx -s 8192 \\
  -P "$card" -A -o "$(dirname "$card")/sd-writes.tr" {shlex.quote(str(real))} "$@"
""", encoding="utf-8", newline="\n")
    wrapper.chmod(0o755)
    return wrapper


def attribute_codes(rows: list[dict]) -> list[set]:
    """Diagnostic codes raised during each record's own boot.

    The server receives events late (they wait in flash or on the card), so an
    events.db finding is moved to the record whose boot counter raised it.
    Serial findings already belong to their record.
    """
    boots = {(r["run_id"], r["board"], r.get("epoch"), r.get("boot_count")): i
             for i, r in enumerate(rows) if r["stage"] != "injected"}
    codes = [{f["kind"] for f in r["firmware_findings"] if f["source"] == "serial"} for r in rows]
    for row in rows:
        for finding in row["firmware_findings"]:
            if finding["source"] != "events.db":
                continue
            found = re.search(r'"boot_counter":(\d+)', finding.get("detail", ""))
            index = found and boots.get((row["run_id"], row["board"], row.get("epoch"), int(found[1])))
            if index is not None:
                codes[index].add(finding["kind"])
    return codes


def summarize(rows: list[dict]) -> dict:
    """Totals per firmware and model, from records (also after a killed run)."""
    out: dict = {}
    after_e4011: dict = {}
    for row, kinds in zip(rows, attribute_codes(rows), strict=True):
        key = f"{row['firmware']} {row['injection'].get('model', row['event'].split(':')[-1])}"
        item = out.setdefault(key, dict(sequences=0, not_applied=0, steps=0, ok=0, benign=0, damaged=0,
                                        codes=Counter(), crashes=0, signature=0, fat_nonfat_write=0,
                                        mirrored_nonfat_write=0, errors=0, writes_after_e4011=0,
                                        traced_steps=0, traced_writes=0, trace_fat_nonfat=0))
        if row["stage"] == "injected":
            item["sequences" if row["injection"].get("applied") else "not_applied"] += 1
            continue
        item["steps"] += 1
        item[row["fat_status"]] += 1
        item["codes"].update(k for k in kinds if k.startswith("E"))
        item["crashes"] += "crash" in kinds
        sig = row["signature"]
        item["signature"] += bool(sig.get("full_match"))
        item["fat_nonfat_write"] += bool(sig.get("fat_nonfat_write"))
        item["mirrored_nonfat_write"] += bool(sig.get("fat_mirrored_nonfat_write"))
        item["errors"] += bool(row.get("error"))
        item["traced_steps"] += "trace_writes" in sig
        item["traced_writes"] += sig.get("trace_writes", 0)
        item["trace_fat_nonfat"] += bool(sig.get("trace_fat_nonfat"))
        sequence = (row["run_id"], row["board"], row.get("epoch"), row["cycle"])
        if sequence in after_e4011:
            item["writes_after_e4011"] += bool(row["firmware_changed_sectors"])
        if "E4011" in kinds:
            after_e4011[sequence] = True
    for item in out.values():
        item["codes"] = dict(item["codes"])
    return out


class CardWorker(soak.SoakWorker):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.healthy = self.state_dir / "sd_healthy.img"
        self.step_prev = self.state_dir / "sd_step.img"
        self.records_path = self.args.output / f"records-{self.args.run_id}.jsonl"
        self.stopped_by = "cut_hold"
        self.epoch = self.boot_count = 0
        self.note_cursor = 0
        self.bundled: set = set()
        self.trace_path = self.state_dir / "sd-writes.tr"
        self.last_writes: list[int] = []

    def _boot_from_stopped(self, driver, stopped_by) -> None:
        self.boot_count += 1  # matches the tracker's own boot counter
        super()._boot_from_stopped(driver, stopped_by)

    def _notes(self, driver) -> list[str]:
        driver.pump()
        lines = driver.by_stream["serial"]
        out = [line[:200] for line in lines[self.note_cursor:] if RE_NOTE.search(line)]
        self.note_cursor = len(lines)
        return out[-40:]

    def _take_trace(self) -> list[tuple[int, bytes]]:
        """Card writes since the last call (the chip must be stopped)."""
        if not self.args.strace or not self.trace_path.is_file():
            return []
        writes = card_faults.parse_write_trace(self.trace_path.read_text().splitlines())
        self.trace_path.write_text("")
        return writes

    def _bundle(self, driver, rep, row) -> None:
        """Keep evidence for new kinds of outcome; at most 20 full images."""
        sig, kinds = row["signature"], {f["kind"] for f in row["firmware_findings"]}
        hot = (sig.get("full_match") or sig.get("fat_nonfat_write") or sig.get("trace_fat_nonfat")
               or "crash" in kinds)
        keys = {(row["injection"].get("model"), k) for k in kinds}
        if rep.status == "damaged":
            keys.add((row["injection"].get("model"), "damaged"))
        if row.get("error"):
            keys.add((row["injection"].get("model"), "error"))
        new = keys - self.bundled
        if not (hot or new):
            return
        self.bundled |= keys
        failures = self.args.output / "failures"
        out = failures / f"{self.args.run_id}-{self.board}-{row['cycle']:05d}-{row['stage']}"
        out.mkdir(parents=True, exist_ok=True)
        with self.print_lock:
            full = len(list(failures.glob("*/sd.img")))
            # Reserve half the slots for the rare results.
            if full < (20 if hot else 10):
                soak.snapshot_image(self.sd_path, out / "sd.img")
                soak.snapshot_image(self.step_prev, out / "sd_prev.img")
        (out / "fat.txt").write_text(fatcheck.format_report(rep, dump_fat0=True)[:20000], encoding="utf-8")
        (out / "serial.txt").write_text("\n".join(driver.by_stream["serial"][-80:]), encoding="utf-8")
        row["failure_dir"] = str(out)
        (out / "report.json").write_text(json.dumps(row, indent=1) + "\n", encoding="utf-8")

    def save_record(self, driver, idx, spec, model, stage, injection, t0, *, action=None, error=None):
        rep = fatcheck.check_image(self.sd_path)
        sig = fatcheck.signature_782(self.sd_path)
        sig["diag_entries"] = sig.get("diag_entries", [])[:12]
        findings = self._drain_findings(driver)
        delta = card_faults.changed_sectors(self.step_prev, self.sd_path)
        injected = stage == "injected"
        if not injected and "error" not in sig:
            sig.update(card_faults.fat_write_signature(self.step_prev, self.sd_path, delta))
        writes = self._take_trace()
        if not injected and self.args.strace and "error" not in sig:
            sig.update(card_faults.trace_signature(self.step_prev, writes))
            if self.args.script:
                sig["fat0_history"] = card_faults.fat0_history(self.step_prev, writes)
        if self.args.script and "error" not in sig:
            sig["sector0"] = card_faults.sector0_state(self.sd_path)
        stop = bool(error or any(f["stop"] for f in findings))
        rec = soak.CycleRecord(
            self.board, self.worker_seed, idx, injection.get("seed", spec.cycle_seed), spec.cycle_type,
            spec.submode, spec.offset_s, spec.emu_offset_s, rep.status, list(rep.benign_kinds),
            len(rep.lost_clusters), len(rep.fat_diffs), [d[:200] for d in rep.damaged[:20]], findings,
            round(time.monotonic() - t0, 3), stop)
        for finding in findings:
            for key in ("line", "detail"):
                if key in finding:
                    finding[key] = finding[key][:400]
        try:
            trips = [e["name"] for e in card_faults.list_dir(self.sd_path, "trips")][:20]
        except (ValueError, OSError):
            trips = None
        notes = self._notes(driver)
        row = {**asdict(rec), "arm": "D", "firmware": self.args.firmware, "run_id": self.args.run_id,
               "event": f"cardfail:{model}", "phase": f"{stage}:{action or spec.submode}",
               "epoch": self.epoch, "boot_count": self.boot_count,
               "next_boot_codes": sorted({f["kind"] for f in findings if f["kind"].startswith("E")}),
               "signature": sig, "fat_detail": [d[:200] for d in (rep.damaged + rep.benign)[:12]],
               "injection": injection, "stage": stage, "ending": self.stopped_by,
               "injected_changed_sectors": delta[:64] if injected else [],
               "firmware_changed_sectors": [] if injected else delta[:200],
               "firmware_changed_count": 0 if injected else len(delta),
               "serial_notes": notes, "trips_on_card": trips,
               "uploaded_trips": sorted({m.group(1) for n in notes if (m := RE_UPLOADED.search(n))}),
               "ingested_gpx_count": len(list((self.state_dir / "data").glob("*/*.gpx"))),
               "error": error}
        if not injected:
            self._bundle(driver, rep, row)
        with self.print_lock:
            with self.records_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(row, separators=(",", ":")) + "\n")
        self.records.append(row)
        return row

    def _hold(self, driver) -> None:
        reply = self._cmd(driver, "power cut hold", expect="any")
        if reply.startswith("ok"):
            self.stopped_by = "cut_hold"
        else:  # the board had already switched itself off
            self.stopped_by = "pmu_off"

    def _optional(self, driver, pattern, stream, timeout) -> bool:
        try:
            soak.wait_any(driver, [("x", stream, pattern)], timeout, "optional")
            return True
        except StepFailure:
            if driver.eof:
                raise
            return False

    def _step(self, driver, action, rng) -> None:
        """Boot, do one seeded action, and leave the chip stopped."""
        self._boot_from_stopped(driver, self.stopped_by)
        if action == "early_cut":
            soak.wait_any(driver, [("mnt", "serial", soak.RE_MOUNT_OR_SETUP)], 90, "fault_mount")
            self._sleep(driver, rng.uniform(0.0, 0.6))
            self._hold(driver)
            return
        soak.wait_any(driver, [("setup", "serial", soak.RE_SETUP)], 90, "fault_setup")
        if action == "ack_cut":
            self._optional(driver, soak.RE_EVENTS_200, "server", self.args.ack_timeout)
            self._sleep(driver, rng.uniform(0.0, 0.4))
        elif action == "drive_cut":
            self._optional(driver, soak.RE_TRIP_START, "serial", 20)
            self._sleep(driver, rng.uniform(0.1, 1.5))
        elif action == "upload_cut":
            self._sleep(driver, rng.uniform(0.5, 2.0))
            self._cmd(driver, "usb off")
            self._optional(driver, soak.RE_UPLOAD_SER, "serial", 12)
            self._sleep(driver, rng.uniform(0.0, 0.2))
            self._hold(driver)
            self._cmd(driver, "usb on", expect="any")
            return
        else:  # shutdown: long press on battery
            self._sleep(driver, rng.uniform(0.3, 1.5))
            self._cmd(driver, "usb off")
            self._sleep(driver, 0.05)
            self._cmd(driver, "power long")
            if self._optional(driver, soak.RE_PMU_STOPPED, "runner", 35):
                self.stopped_by = "pmu_off"
                return
            self._hold(driver)
            self._cmd(driver, "usb on", expect="any")
            return
        self._hold(driver)

    def _wait_uploads(self, driver, wanted: int, timeout: float) -> int:
        """Serial 'HTTP 200' trip uploads seen since the last wait; stops at `wanted`."""
        seen, deadline = 0, time.monotonic() + timeout
        while seen < wanted and time.monotonic() < deadline:
            try:
                soak.wait_any(driver, [("up", "serial", RE_UPLOADED)], max(0.5, deadline - time.monotonic()), "upload")
                seen += 1
            except StepFailure:
                if driver.eof:
                    raise
                break
        return seen

    def _script_step(self, driver, script, rng) -> None:
        """Boot, record/upload/delete trips as `script` says, then switch off cleanly."""
        queued = len([e for e in card_faults.list_dir(self.sd_path, "trips") if e["size"]])
        self._boot_from_stopped(driver, self.stopped_by)
        soak.wait_any(driver, [("setup", "serial", soak.RE_SETUP)], 90, "fault_setup")
        if script == "ack_delete":  # the ack write comes first, while the vehicle is still on
            self._optional(driver, soak.RE_EVENTS_200, "server", 30)
        if script == "alloc_delete":  # a new trip is allocated, then uploaded and deleted
            self._optional(driver, soak.RE_TRIP_START, "serial", 30)
            self._sleep(driver, 1.5)
        self._cmd(driver, "usb off")  # the tracker uploads once the vehicle is off
        if script == "alloc_delete":
            self._optional(driver, soak.RE_TRIP_END, "serial", 30)
            queued += 1
        self._wait_uploads(driver, queued, self.args.upload_wait)
        self._sleep(driver, rng.uniform(0.3, 1.0))
        self._cmd(driver, "power long")
        if self._optional(driver, soak.RE_PMU_STOPPED, "runner", 35):
            self.stopped_by = "pmu_off"
            return
        self._hold(driver)
        self._cmd(driver, "usb on", expect="any")

    def _populate(self, driver) -> None:
        """A healthy card with acks, journal segments and queued trips."""
        driver.wait_ready(self.args.ready_timeout)
        soak.wait_any(driver, [("setup", "serial", soak.RE_SETUP)], 120, "initial_setup")
        soak.wait_any(driver, [("ack", "server", soak.RE_EVENTS_200)], 120, "initial_ack")
        self._cmd(driver, "server down")
        soak.wait_any(driver, [("trip", "serial", soak.RE_TRIP_START)], 120, "populate_trip")
        self._sleep(driver, 1.5)
        self._cmd(driver, "usb off")
        self._optional(driver, soak.RE_TRIP_END, "serial", 30)
        self._cmd(driver, "usb on", expect="any")
        self._optional(driver, soak.RE_TRIP_START, "serial", 30)
        self._sleep(driver, 1.0)
        self._hold(driver)
        self._cmd(driver, "server up")
        soak.snapshot_image(self.sd_path, self.healthy)
        report = fatcheck.check_image(self.healthy)
        if report.status == "damaged":
            raise RuntimeError(f"healthy template damaged: {report.damaged[:5]}")
        trips = [e["name"] for e in card_faults.list_dir(self.healthy, "trips")]
        diag = [e["name"] for e in card_faults.list_dir(self.healthy, "diag")]
        if not (trips and card_faults.ack_slots(self.healthy) and any(n.upper().startswith("SEG") for n in diag)):
            raise RuntimeError(f"healthy template lacks trips, acks or segments: {trips} {diag}")
        (self.args.output / "templates").mkdir(exist_ok=True)
        (self.args.output / "templates" / f"{self.args.run_id}-{self.board}.json").write_text(
            json.dumps(dict(trips=trips, diag=diag, signature=fatcheck.signature_782(self.healthy),
                            geometry=card_faults.geometry(self.healthy)), indent=1), encoding="utf-8")
        self._drain_findings(driver)
        self._notes(driver)

    def _sequence(self, driver, idx, seed, model) -> None:
        rng = random.Random(seed)
        # A fresh copy of the healthy card for every sequence (chip is stopped).
        soak.snapshot_image(self.healthy, self.sd_path)
        soak.snapshot_image(self.healthy, self.prev_path)
        self._notes(driver)
        spec = soak.CycleSpec(seed, "c", "populated_card", 0, None)
        pre_findings = []
        self._take_trace()
        if not self.args.signature and model not in card_faults.START_STATES:
            spec = soak.plan_cycle(seed, {"a": 3, "b": 2, "c": 3, "d": 1, "f": 1})
            self.stopped_by, pre_findings = self._run_cycle(driver, spec, self.stopped_by)
        soak.snapshot_image(self.sd_path, self.step_prev)
        t0 = time.monotonic()
        last_writes = [lba for lba, _ in self._take_trace()]
        injection = card_faults.apply_fault(self.sd_path, self.prev_path, model, seed, held=True,
                                            last_writes=last_writes)
        injection["preparation_findings"] = [f["kind"] for f in pre_findings]
        self.save_record(driver, idx, spec, model, "injected", injection, t0)
        if not injection["applied"]:
            return
        small = {k: v for k, v in injection.items() if k != "changed_sectors"}
        for step in range(1, self.args.followups + 1):
            if self.stop_event.is_set():
                return
            action = rng.choices(list(ACTIONS), weights=list(ACTIONS.values()))[0]
            soak.snapshot_image(self.sd_path, self.step_prev)
            t0, error = time.monotonic(), None
            try:
                if self.args.script and step == 1:
                    action = self.args.script[(idx - 1) % len(self.args.script)]
                    self._script_step(driver, action, rng)
                else:
                    self._step(driver, action, rng)
            except StepFailure as exc:
                error = str(exc)[:300]
                if driver.eof:
                    self.save_record(driver, idx, spec, model, f"boot{step}", small, t0, action=action, error=error)
                    raise
                self._hold(driver)
            self.save_record(driver, idx, spec, model, f"boot{step}", small, t0, action=action, error=error)

    def run(self):
        rng = random.Random(self.worker_seed)
        models = self.args.models
        idx, restarts = 0, 0
        deadline = time.monotonic() + self.args.max_minutes * 60
        while idx < self.cycle_count and not self.stop_event.is_set() and time.monotonic() < deadline:
            write_state(self.state_dir, LAYOUT_4K if self.args.layout == "4k" else LAYOUT)
            soak.write_soak_route(self.route_path)
            self.serial_checked = self.db_rowid = self.note_cursor = 0
            self.stopped_by = "cut_hold"
            self.epoch, self.boot_count = self.epoch + 1, 1
            driver = RunnerDriver(self._build_cmd(), soak.ROOT)
            try:
                self._log("starting board and populating a healthy card")
                driver.start()
                self._populate(driver)
                self._log("template ready")
                while idx < self.cycle_count and not self.stop_event.is_set() and time.monotonic() < deadline:
                    idx += 1
                    seed = self.args.cycle_seed if self.args.cycle_seed is not None else rng.randrange(2**32)
                    # Boards start at different models so a short run still covers all.
                    model = models[(idx - 1 + self.worker_seed) % len(models)]
                    self._sequence(driver, idx, seed, model)
                    if idx % 5 == 0 or idx == self.cycle_count:
                        self._log(f"sequence {idx}/{self.cycle_count} ({len(self.records)} records)")
            except Exception as exc:
                restarts += 1
                tail = " | ".join(driver.untagged[-6:] + driver.by_stream["runner"][-4:])
                self._log(f"restart {restarts} after sequence {idx}: {type(exc).__name__}: {exc}; {tail[:600]}")
                if restarts > 5:
                    raise
            finally:
                driver.stop()
        self.route_path.unlink(missing_ok=True)
        return self.records


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--cycles", type=int, help="sequences (one injected failure each)")
    ap.add_argument("--boards", type=int, default=1)
    ap.add_argument("--board-prefix", default="cardfail-")
    ap.add_argument("--firmware", help="label stored in the records, e.g. v1.07")
    ap.add_argument("--run-id")
    ap.add_argument("--seed", type=int, default=782040)
    ap.add_argument("--cycle-seed", type=int, default=None, help="replay one recorded injection seed")
    ap.add_argument("--output", type=Path, required=True)
    ap.add_argument("--tracker-dir", type=Path)
    ap.add_argument("--arduino-cli", default=None)
    ap.add_argument("--models", default=",".join(card_faults.FAILURE_MODELS),
                    help=f"comma list from {','.join(card_faults.MODELS)}")
    ap.add_argument("--signature", action="store_true", help="inject straight into the healthy card, no pre-cycle")
    ap.add_argument("--followups", type=int, default=3)
    ap.add_argument("--script", default=None,
                    help=f"comma list from {','.join(SCRIPTS)}: boot 1 of sequence N uploads/deletes trips "
                         "as the Nth entry (cycled) says; later follow-ups are seeded as usual")
    ap.add_argument("--upload-wait", type=float, default=30, help="seconds to wait for the queued uploads")
    ap.add_argument("--layout", choices=("2k", "4k"), default="2k", help="card cluster size")
    ap.add_argument("--ack-timeout", type=float, default=6)
    ap.add_argument("--ready-timeout", type=float, default=1800, help="includes the first firmware build")
    ap.add_argument("--max-minutes", type=float, default=600)
    ap.add_argument("--strace", type=Path, default=None,
                    help="trace every card write with this strace binary (Linux)")
    ap.add_argument("--strace-libs", type=Path, default=None, help="LD_LIBRARY_PATH for a locally unpacked strace")
    ap.add_argument("--summarize", nargs="+", type=Path, help="only total these records files")
    args = ap.parse_args(argv)
    if args.summarize:
        rows = [json.loads(line) for path in args.summarize for line in path.read_text(encoding="utf-8").splitlines()]
        print(json.dumps(summarize(rows), indent=1))
        return 0
    if not (args.cycles and args.firmware and args.run_id and args.tracker_dir):
        ap.error("--cycles, --firmware, --run-id and --tracker-dir are required")
    args.models = args.models.split(",")
    args.script = args.script.split(",") if args.script else None
    if args.script and set(args.script) - set(SCRIPTS):
        ap.error("unknown script")
    if set(args.models) - set(card_faults.MODELS) or args.followups < 1 or args.boards < 1:
        ap.error("unknown model, or fewer than one board or follow-up")
    args.output.mkdir(parents=True, exist_ok=True)
    args.resume, args.start_utc = True, soak.DEFAULT_START_UTC  # write_state() does the --fresh part
    args.server_python = args.esp_emu = None
    if args.strace:
        args.esp_emu = tracing_emulator(args.output, args.strace, args.strace_libs)
    stop, lock = threading.Event(), threading.Lock()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    base, rem = divmod(args.cycles, args.boards)
    workers = [CardWorker(f"{args.board_prefix}{i + 1:02d}", args.seed + i, base + (i < rem), {}, args, stop, lock)
               for i in range(min(args.boards, args.cycles))]
    start, records, errors = time.monotonic(), [], []
    with ThreadPoolExecutor(max_workers=len(workers)) as pool:
        futures = {pool.submit(w.run): w for w in workers}
        for future in as_completed(futures):
            try:
                records.extend(future.result())
            except Exception as exc:
                records.extend(futures[future].records)
                errors.append(f"{futures[future].board}: {exc}")
                print(errors[-1], flush=True)
    wall = time.monotonic() - start
    summary = dict(run_id=args.run_id, firmware=args.firmware, records=len(records),
                   wall_seconds=round(wall, 1), records_per_hour=round(len(records) * 3600 / wall, 1),
                   errors=errors, totals=summarize(records))
    (args.output / f"summary-{args.run_id}.json").write_text(json.dumps(summary, indent=1) + "\n", encoding="utf-8")
    print(json.dumps({k: v for k, v in summary.items() if k != "totals"}), flush=True)
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
