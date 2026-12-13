"""Observe successful GPX deletion and compare the card across the next reset."""

from contextlib import closing
import random
import re
import struct
import time

import fatcheck
from power_cut_soak import CycleSpec, RE_TRIP_END, RE_TRIP_START, wait_any
from reset_campaign import ResetWorker, TASK_WDT, WATCHDOG_LOOP
from mkfat32 import Fat32Reader

DELETE = re.compile(r"Upload (/trips/t\d+\.gpx)\b.*? -> HTTP 200 \(deleted\)")
REBOOT = re.compile(r"Rebooting\.\.\.")
TRIP = re.compile(r"Trip started: (/trips/t\d+\.gpx)")


def compare_sectors(before, after):
    results = {}
    with before.open("rb") as prev, after.open("rb") as current:
        for lba in (0, 1, 6):
            prev.seek(lba * 512)
            current.seek(lba * 512)
            old, new = prev.read(512), current.read(512)
            changed = [i for i in range(max(len(old), len(new))) if old[i:i + 1] != new[i:i + 1]]
            if lba == 1:
                valid = len(old) == len(new) == 512 and (
                    tuple(struct.unpack_from("<I", new, i)[0] for i in (0, 484, 508)) == fatcheck.FSINFO_SIGS
                )
                intact = valid and all(488 <= i < 496 for i in changed)
            else:
                intact = not changed and fatcheck._looks_like_bpb(new)
            result = dict(intact=intact, changed_bytes=len(changed), all_zero=len(new) == 512 and not any(new))
            if lba == 1 and len(old) == len(new) == 512:
                result.update(before=struct.unpack_from("<II", old, 488), after=struct.unpack_from("<II", new, 488))
            results[str(lba)] = result
    return results


def trip_sizes(path):
    with closing(Fat32Reader(path)) as card:
        for name, directory, cluster, _ in card.list_dir(card.root_clus):
            if directory and name.lower() == "trips":
                return {"/trips/" + n.lower(): size for n, d, _, size in card.list_dir(cluster)
                        if not d and n.lower().endswith(".gpx")}
    return {}


def gpx_growth(before, after):
    return {name: [before.get(name), size] for name, size in after.items() if size > before.get(name, -1)}


class UploadDeleteWorker(ResetWorker):
    def _build_cmd(self):
        cmd = super()._build_cmd()
        if self.args.reset_mode == "updel-wdt":
            cmd.append("--pace-upload-reply")
        return cmd

    def make_plan(self, idx, seed):
        rng = random.Random(seed)
        kind = "wdt_reset" if self.args.reset_mode == "updel-wdt" else rng.choice(("soft_reset", "power_cut"))
        return None, CycleSpec(seed, "b", kind, round(rng.uniform(0, 3), 4))

    def inspect_image(self, point):
        report = super().inspect_image(point)
        sectors = compare_sectors(self.prev_path, self.sd_path)
        self.evidence["sectors_" + point] = sectors
        details = []
        for lba, value in sectors.items():
            if not value["intact"]:
                status = "all zero" if value["all_zero"] else "structural difference"
                report.status = "damaged"
                report.damaged.append(f"{point} sector {lba} {status}")
            elif value["changed_bytes"]:
                status = "FSInfo counters changed"
            else:
                status = "unchanged"
            details.append(f"{lba} {status}")
        self.evidence.setdefault("sector_detail", []).append(point + " sectors " + ", ".join(details))
        if point == "at_event" and report.status != "damaged":
            before, after = trip_sizes(self.prev_path), trip_sizes(self.sd_path)
            if self.at_delete_sizes is not None:
                writes = gpx_growth(self.at_delete_sizes, after)
                writes.pop(self.evidence.get("deleted_gpx"), None)
                self.evidence["gpx_writes_since_delete"] = writes
            self.evidence["gpx_created_or_grown"] = gpx_growth(before, after)
        return report

    def wait_delete(self):
        seen, line = wait_any(self.driver, [("delete", "serial", DELETE), ("start", "serial", TRIP)], 90, "GPX activity")
        if seen == "start":
            self.inspection_command("usb off")
            self.wait_for("serial", RE_TRIP_END, "trip finalized")
            self.inspection_command("usb on")
            line = self.wait_for("serial", DELETE, "successful GPX delete")
        return line

    def phase_reset(self, spec):
        self.at_delete_sizes = None
        wdt = spec.submode == "wdt_reset"
        self.command("usb on")
        if wdt:
            self.command("server down")
            self.boot_bank("normal")
            self.wait_for("serial", RE_TRIP_START, "normal trip started")
            self.command("usb off")
            self.wait_for("serial", RE_TRIP_END, "queued trip finalized")
            self.boot_bank("loop")
            self.wait_for("serial", WATCHDOG_LOOP, "loop bench armed")
            armed = time.monotonic()
            # Pace a real successful reply while the stock watchdog countdown
            # runs. Keep the remaining HTTP header readable by the guest.
            expected = getattr(self, "watchdog_wall_s", 7.8)
            gate = self.state_dir / "upload-release.at"
            gate.write_text(str(armed + expected - spec.offset_s))
            self.inspection_command("server up")
        else:
            self.command("power cut")
        start = self.driver.cursor
        if wdt:
            marker, stamp = None, None
            while True:
                tag, line = wait_any(self.driver, [("delete", "serial", DELETE), ("watchdog", "serial", TASK_WDT)],
                                     100, "queued upload or real watchdog")
                if tag == "watchdog":
                    self.evidence["task_watchdog"] = line
                    break
                marker, stamp = line, time.monotonic()
            self.wait_for("serial", REBOOT, "watchdog reboot")
            self.watchdog_wall_s = time.monotonic() - armed
            gate.unlink(missing_ok=True)
        else:
            marker = self.wait_delete()
            stamp = time.monotonic()
            self.hold()
            try:
                with self.sd_path.open("rb") as image:
                    readable_boot = fatcheck._looks_like_bpb(image.read(512))
                if readable_boot:
                    try:
                        self.at_delete_sizes = trip_sizes(self.sd_path)
                    except (OSError, struct.error) as exc:
                        self.evidence["delete_directory_error"] = str(exc)
                else:
                    self.evidence["delete_directory_error"] = "invalid primary boot sector"
            finally:
                self.release()
            self.evidence["delete_inspection_s"] = round(time.monotonic() - stamp, 4)
            self.delay(max(0.0, stamp + spec.offset_s - time.monotonic()))
        self.mark_boot()
        elapsed = round(time.monotonic() - stamp, 4) if stamp is not None else None
        self.driver.pump()
        lines = [s for channel, s in self.driver.events[start:] if channel == "serial"]
        if marker:
            deleted = DELETE.search(marker)[1]
            pos = max(i for i, line in enumerate(lines) if line == marker)
            self.evidence.update(trigger=marker, deleted_gpx=deleted,
                                 started_after_delete=[TRIP.search(s)[1] for s in lines[pos + 1:] if TRIP.search(s)],
                                 started_before_delete=[TRIP.search(s)[1] for s in lines[:pos] if TRIP.search(s)])
        self.evidence.update(delete_to_event_s=elapsed, within_3s=elapsed is not None and elapsed <= 3)
        if spec.submode == "power_cut":
            self.command("power cut hold")
            self.check_at_event()
            self.command("power resume")
        else:
            if not wdt:
                self.command("reset", "ok soft reset")
            self.hold()
            self.check_at_event()
            self.release()
        self.observe_reboot(False)
        return spec.submode
