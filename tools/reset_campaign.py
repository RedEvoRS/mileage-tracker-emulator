"""Track soft and firmware watchdog resets on persistent emulated cards."""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime
import json
import random
import re
import shlex
import sys
import time

import fatcheck
from power_cut_soak import (
    CycleRecord, CycleSpec, RE_EVENTS_200, RE_PMU_STOPPED, RE_PREP_POWEROFF, RE_SETUP,
    RE_TRIP_END, RE_TRIP_START, RE_UPLOAD_REQ, RE_UPLOAD_SER, ROOT, RunnerDriver, SoakWorker,
    StepFailure, WATCHED_EVENT_CODES, plan_cycle, poll_events_db, preserve_failure,
    scan_serial_errors, snapshot_image, wait_any, write_soak_route,
)

PMU_BOOT = re.compile(r"PMU power-on source")
MOUNTED = re.compile(r"Trip storage: microSD")
WATCHDOG_START = re.compile(r"WATCHDOG BENCH: blocking card mount")
WATCHDOG_LOOP = re.compile(r"WATCHDOG BENCH: blocking loop")
TASK_WDT = re.compile(r"task_wdt: Task watchdog got triggered")
AFTER_WDT = re.compile(r"STARTUP WATCHDOG: previous hang in card mount; consecutive startup hangs (\d+)")
DIAG_CODE = re.compile(r"\bE[1-9]\d{3}\b")
RESET_PHASES = dict(a=1, b=1, c=1, d=2, f=1)


def reset_findings(lines, confirmed_wdt):
    """Keep unexpected faults, including those after a deliberate WDT reboot."""
    unexpected = []
    in_expected_panic = False
    for line in lines:
        if confirmed_wdt and "Task watchdog got triggered" in line:
            in_expected_panic = True
        if "Rebooting..." in line or "ESP-ROM:" in line:
            in_expected_panic = False
        if in_expected_panic and ("Backtrace:" in line or "abort() was called" in line):
            continue
        unexpected.append(line)
    return scan_serial_errors(unexpected)


@dataclass
class ResetRecord(CycleRecord):
    arm: str = "B"
    firmware: str = ""
    run_id: str = ""
    event: str = ""
    phase: str = ""
    session: str = ""
    next_boot_codes: list[str] = field(default_factory=list)
    signature: dict = field(default_factory=dict)
    fat_detail: list[str] = field(default_factory=list)
    evidence: dict = field(default_factory=dict)


class ResetWorker(SoakWorker):
    """Use the stock soak markers, runner, FAT checker and failure bundles."""

    def wait_for(self, stream, pattern, label, timeout=90):
        return wait_any(self.driver, [(label, stream, pattern)], timeout, label)[1]

    def command(self, name, expect="ok"):
        return self._cmd(self.driver, name, expect)

    def inspection_command(self, command, expect="ok"):
        # Inspection is observational. An intervening firmware line (e.g. the
        # second hang banner) must still be available after the check.
        cursor = self.driver.cursor
        try:
            return self.command(command, expect)
        finally:
            self.driver.cursor = cursor

    def hold(self, allow_off=False):
        reply = self.inspection_command("inspect hold", "any" if allow_off else "ok")
        if reply == "error chip is powered off" and allow_off:
            return False
        if not reply.startswith("ok"):
            raise StepFailure("hold for inspection", reply)
        self.held = True
        return True

    def release(self):
        if self.held:
            self.inspection_command("inspect release")
            self.held = False

    def delay(self, seconds):
        self._sleep(self.driver, seconds)

    def boot_bank(self, name):
        self.command("power cut hold")
        self.command("firmware " + name)
        self.command("usb on")
        self.command("power resume")

    def inspect_image(self, point):
        return fatcheck.check_image(self.sd_path)

    def check_at_event(self):
        self.off_report = self.inspect_image("at_event")
        self.off_signature = fatcheck.signature_782(self.sd_path, self.off_report)
        if self.off_report.status == "damaged" or self.off_signature["full_match"]:
            self.failure_image = self.state_dir / "sd_at_reset.img"
            snapshot_image(self.sd_path, self.failure_image)

    def setup_ack(self):
        self.wait_for("serial", RE_SETUP, "setup")
        self.wait_for("server", RE_EVENTS_200, "boot POST 200")

    def observe_reboot(self, allow_shutdown):
        targets = [("setup", "serial", RE_SETUP)]
        if allow_shutdown:
            targets.append(("powered_off", "runner", RE_PMU_STOPPED))
        outcome, _ = wait_any(self.driver, targets, 90, "setup after reset")
        if outcome == "powered_off":
            self.check_at_event()
            self.command("usb on")
            self.wait_for("serial", RE_SETUP, "setup after shutdown")
        try:
            self.wait_for("server", RE_EVENTS_200, "next boot POST", timeout=12)
            self.evidence["next_boot_post_200"] = True
        except StepFailure:
            if self.driver.eof or self.driver.proc.poll() is not None:
                raise
            self.evidence["next_boot_post_200"] = False
        return outcome

    def upload(self):
        tag, line = wait_any(self.driver, [("upload", "server", RE_UPLOAD_REQ),
                                           ("upload", "serial", RE_UPLOAD_SER),
                                           ("trip", "serial", RE_TRIP_START)], 90, "trip or upload")
        if tag == "trip":
            self.command("usb off")
            self.wait_for("serial", RE_TRIP_END, "trip finalized")
            return wait_any(self.driver, [("post", "server", RE_UPLOAD_REQ),
                                          ("upload", "serial", RE_UPLOAD_SER)], 90, "upload")[1]
        return line

    def phase_reset(self, spec):
        # A failed preceding upload/shutdown attempt may have left VBUS off.
        self.command("usb on")
        self.command("power cut")
        phase = spec.submode
        if spec.cycle_type == "d":
            if phase == "boot_mount":
                marker = self.wait_for("serial", PMU_BOOT, "before card mount")
            else:
                marker = self.wait_for("serial", MOUNTED, "card mounted")
        else:
            self.wait_for("serial", RE_SETUP, "setup")
            if spec.cycle_type == "a":
                marker = self.wait_for("serial", RE_TRIP_START, "trip started")
            elif spec.cycle_type == "b":
                marker = self.upload()
            elif spec.cycle_type == "c":
                marker = self.wait_for("server", RE_EVENTS_200, "diagnostics POST")
            else:
                self.command("usb off")
                self.command("power long")
                marker = self.wait_for("serial", RE_PREP_POWEROFF, "shutdown start")
        self.evidence["trigger"] = marker
        # The local ingest includes its own wall timestamp. Control/serial can
        # queue up under host load, so record what the POST offset really was.
        stamp = re.match(r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3}) ", marker)
        posted = datetime.strptime(stamp[1], "%Y-%m-%d %H:%M:%S,%f").timestamp() if stamp else None
        lag = max(0.0, time.time() - posted) if posted is not None else 0.0
        self.delay(max(0.0, spec.offset_s - lag))
        self.mark_boot()
        if posted is not None:
            self.evidence["post_to_reset_request_wall_s"] = round(time.time() - posted, 4)
        reply = self.command("reset", "any")
        self.evidence["control"] = reply
        if reply.startswith("error chip is powered off") and spec.cycle_type == "f":
            # If shutdown won the race, count what actually happened.
            self.check_at_event()
            self.command("usb on")
            event = "pmu_power_off"
        elif reply.startswith("ok soft reset"):
            held = self.hold(allow_off=spec.cycle_type == "f")
            self.check_at_event()
            if held:
                self.release()
                event = "soft_reset"
            else:
                self.command("usb on")
                event = "reset_ack_then_pmu_off"
        else:
            raise StepFailure("reset", reply)
        if self.observe_reboot(allow_shutdown=event == "soft_reset" and spec.cycle_type == "f") == "powered_off":
            event = "reset_ack_then_pmu_off"
        if spec.cycle_type in ("b", "f"):
            self.command("usb on")
        return event

    def mark_boot(self):
        self.driver.pump()
        self.boot_serial = len(self.driver.by_stream["serial"])
        self.boot_row, _ = poll_events_db(self.db_path, self.db_rowid, all_codes=True)

    def verify_watchdog(self):
        self.mark_boot()
        self.evidence["task_watchdog"] = self.wait_for("serial", TASK_WDT, "task watchdog fired")
        self.wait_for("serial", re.compile(r"Rebooting\.\.\."), "watchdog reboot")

    def replay_step(self, step, spec):
        # The two mount hangs occur on the same ESP-EMU process. Only the
        # inspection pause separates them, preserving the startup RTC latch.
        if step in (0, 1):
            if step == 0:
                self.boot_bank("startup")
            self.wait_for("serial", WATCHDOG_START, "startup bench arm")
            self.verify_watchdog()
            line = self.wait_for("serial", AFTER_WDT, "watchdog restarted startup")
            if int(AFTER_WDT.search(line).group(1)) != step + 1:
                raise StepFailure("startup watchdog count", line)
            self.evidence["verified_reset"] = line
            if step == 1:
                self.setup_ack()
            return "wdt_reset"
        if step == 2:
            self.boot_bank("loop")
            self.wait_for("serial", WATCHDOG_LOOP, "loop bench arm")
            self.verify_watchdog()
            self.setup_ack()
            self.evidence["verified_reset"] = "setup and POST after blocking the loop"
            return "wdt_reset"
        if step == 3:
            self.boot_bank("normal")
            self.mark_boot()
            self.setup_ack()
            self.delay(spec.offset_s)
            return "normal_boot"
        if step == 4:
            self.wait_for("serial", RE_TRIP_START, "normal trip")
            self.delay(spec.offset_s)
            self.command("usb off")
            self.wait_for("serial", RE_TRIP_END, "normal trip finalized")
            self.wait_for("server", re.compile(r'POST /upload HTTP/1\.1"\s+200'), "trip uploaded")
            self.command("usb on")
            return "trip_upload"
        if step == 5:
            self.command("usb off")
            self.delay(spec.offset_s)
            self.command("power long")
            self.wait_for("runner", RE_PMU_STOPPED, "long press shutdown")
            self.check_at_event()
            self.mark_boot()
            self.command("usb on")
            self.setup_ack()
            return "pmu_power_off"
        self.delay(spec.offset_s)
        self.mark_boot()
        self.command("power cut")
        self.setup_ack()
        return "power_cut"

    def make_plan(self, idx, seed):
        block = (idx - 1) % (7 if self.args.reset_mode == "wdt710" else 70)
        if self.args.reset_mode != "soft" and block < 7:
            kind, phase = (("d", "card_mount_first_hang"), ("d", "card_mount_second_hang"),
                           ("d", "loop_watchdog"), ("c", "normal_boot_ack"), ("b", "trip_upload"),
                           ("f", "long_press"), ("a", "running_cut"))[block]
            offset = round(random.Random(seed).uniform(0.01, 0.3), 4) if block >= 3 else 0.0
            return block, CycleSpec(seed, kind, phase, offset)
        spec = plan_cycle(seed, RESET_PHASES, fast_scale=self.args.fast_scale)
        if spec.cycle_type == "f":
            spec.submode = "shutdown"
            spec.offset_s = round(random.Random(seed).uniform(0, 0.1), 4)
        return None, spec

    def bundle(self, record, report):
        dest = self.args.results_dir / "failures"
        slots = dest / ".full"
        slots.mkdir(parents=True, exist_ok=True)
        full = False
        for i in range(20):
            try:
                (slots / str(i)).mkdir()
                full = True
                break
            except FileExistsError:
                continue
        command = [sys.executable, "tools/power_cut_soak.py", "--reset-mode", self.args.reset_mode,
                   "--firmware", self.args.firmware, "--run-id", self.args.run_id + "-replay",
                   "--results-dir", str(self.args.results_dir), "--board", self.board + "-r",
                   "--seed", str(self.worker_seed), "--cycles", str(record.cycle)]
        if self.args.tracker_dir:
            command += ["--tracker-dir", str(self.args.tracker_dir)]
        single_replay = None
        if self.args.reset_mode == "soft":
            single_replay = shlex.join([*command, "--cycle-seed", str(record.cycle_seed)])
        return str(preserve_failure(self.state_dir, self.board, record, report, self.driver.by_stream["serial"],
                                    self.prev_path, output=dest, full=full, replay_command=shlex.join(command),
                                    failure_image=self.failure_image, single_replay=single_replay))

    def run(self):
        from fcntl import flock, LOCK_EX

        args = self.args
        args.results_dir.mkdir(parents=True, exist_ok=True)
        write_soak_route(self.route_path)
        cmd = self._build_cmd()
        if args.reset_mode in ("mixed", "wdt710", "updel-wdt"):
            cmd.append("--reset-bench")
        self.driver = RunnerDriver(cmd, ROOT)
        self._log(f"starting {args.firmware} {args.reset_mode} ({self.cycle_count} cycles)")
        rng = random.Random(self.worker_seed)
        self.held = False
        try:
            self.driver.start()
            self.driver.wait_ready(1800)
            observed = self.wait_for("serial", re.compile(r"Firmware: v[0-9].*"), "firmware version")
            if not re.search(r"Firmware: " + re.escape(args.firmware) + r"(?:\+|\s|$)", observed):
                raise StepFailure("firmware version mismatch", observed)
            self.setup_ack()
            self.hold()
            self.serial_checked = len(self.driver.by_stream["serial"])
            self.db_rowid, _ = poll_events_db(self.db_path, 0, all_codes=True)
            for idx in range(1, self.cycle_count + 1):
                if self.stop_event.is_set() or (args.stop_at_epoch and time.time() >= args.stop_at_epoch):
                    break
                seed = self.fixed_cycle_seed if self.fixed_cycle_seed is not None else rng.randrange(2**32)
                step, spec = self.make_plan(idx, seed)
                self.evidence = {}
                self.boot_row = self.boot_serial = None
                self.off_report = self.off_signature = self.failure_image = None
                started = time.monotonic()
                snapshot_image(self.sd_path, self.prev_path)
                self.release()
                try:
                    event = self.phase_reset(spec) if step is None else self.replay_step(step, spec)
                    self.hold()
                except (StepFailure, OSError) as exc:
                    self.evidence["error"] = str(exc)
                    event = "incomplete"
                    self.driver.pump()
                    if self.driver.eof or self.driver.proc.poll() is not None:
                        self.driver.stop()
                        self.evidence["runner_exit"] = self.driver.proc.returncode
                    elif self.command("inspect hold", "any").startswith("ok"):
                        self.held = True
                    elif not self.command("power cut hold", "any").startswith(("ok", "error chip is powered off")):
                        raise
                report = self.inspect_image("next_boot" if event != "incomplete" else "incomplete")
                sig = fatcheck.signature_782(self.sd_path, report)
                if self.off_report is not None:
                    self.evidence["post_boot_fat"] = report.status
                    self.evidence["post_boot_detail"] = report.benign + report.damaged
                    self.evidence["at_event_fat"] = self.off_report.status
                    self.evidence["at_event_signature"] = self.off_signature
                    if (self.off_report.status == "damaged" or self.off_signature["full_match"]
                            or (self.off_report.status == "benign" and report.status == "ok")):
                        report, sig = self.off_report, self.off_signature
                self.driver.pump()
                serial = self.driver.by_stream["serial"]
                findings = reset_findings(serial[self.serial_checked:], event == "wdt_reset")
                self.serial_checked = len(serial)
                self.db_rowid, rows = poll_events_db(self.db_path, self.db_rowid, all_codes=True)
                findings.extend(row for row in rows if int(row["kind"][1:]) in WATCHED_EVENT_CODES)
                codes = set()
                if self.boot_row is not None:
                    codes.update(row["kind"] for row in rows if row["rowid"] > self.boot_row)
                    codes.update(code for line in serial[self.boot_serial:] for code in DIAG_CODE.findall(line))
                # A confirmed missed long press never reached the shutdown
                # injection. Keep that attempt, and let the next cold boot
                # start the next trial. Damage and crashes still stop the board.
                missed_press = (event == "incomplete" and step is None and self.held
                                and self.evidence.get("error", "").startswith("shutdown start: timed out"))
                stop = ((event == "incomplete" and not missed_press) or report.status == "damaged" or sig["full_match"]
                        or any(f["stop"] for f in findings))
                rec = ResetRecord(self.board, self.worker_seed, idx, seed, spec.cycle_type, spec.submode,
                                  spec.offset_s, spec.emu_offset_s, report.status, list(report.benign_kinds),
                                  len(report.lost_clusters), len(report.fat_diffs), list(report.damaged), findings,
                                  round(time.monotonic() - started, 3), stop, firmware=args.firmware,
                                  run_id=args.run_id, event=event, phase=spec.submode,
                                  session="wdt710" if step is not None and args.firmware == "v1.07" else args.reset_mode,
                                  next_boot_codes=sorted(codes), signature=sig,
                                  fat_detail=report.benign + report.damaged + self.evidence.get("sector_detail", []),
                                  evidence=self.evidence)
                if stop or any(f["kind"] == "E4008" for f in findings):
                    rec.failure_dir = self.bundle(rec, report)
                with self.print_lock, (args.results_dir / "records.jsonl").open("a", encoding="utf-8") as out:
                    flock(out, LOCK_EX)
                    out.write(json.dumps(asdict(rec), separators=(",", ":")) + "\n")
                self.records.append(rec)
                if event == "incomplete" or stop or idx % 10 == 0 or idx == 1:
                    self._log(f"{idx}/{self.cycle_count} {event} {spec.submode} {report.status} "
                              f"{dict(Counter(f['kind'] for f in findings))} {self.evidence.get('error', '')}")
                if stop:
                    self.halted_reason = f"{event} {report.status}"
                    break
        finally:
            try:
                self.release()
            finally:
                self.driver.stop()
                self.route_path.unlink(missing_ok=True)
        return self.records
