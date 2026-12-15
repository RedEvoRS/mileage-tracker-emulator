#!/usr/bin/env python3
"""Compare two tracker checkouts on identical GPS traffic routes, on the host."""

import argparse
import csv
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "esp-emu"))
from gps_sim import compiler  # noqa: E402
from web_ui import RouteSchedule  # noqa: E402


def build(tracker, tiny, folder, version):
    """Stage a clean sketch, fixture and stubs so quoted includes stay isolated."""
    firmware = tracker / "firmware"
    host = firmware / "host_test"
    sketch = firmware / "04_trip_logger"
    folder.mkdir()
    for src in (sketch, host / "stubs", host / "display_stubs"):
        target = folder / src.name
        target.mkdir()
        for path in src.glob("*.h"):
            if path.name.lower() not in {"secrets.h", "tinygpsplus.h", "firmware_version.h"}:
                shutil.copyfile(path, target / path.name)
    for path in (host / "test_gps.cpp", host / "assertions_enabled.h",
                 sketch / "04_trip_logger.ino", sketch / "event_log.cpp"):
        shutil.copyfile(path, folder / path.name)
    shutil.copyfile(firmware / "secrets.h.example", folder / "secrets.h")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.+_-]{0,31}", version):
        raise ValueError("invalid firmware version")
    (folder / "firmware_version.h").write_text(f'#define FIRMWARE_VERSION_BASE "{version}"\n', encoding="utf-8")
    (folder / "tiny.cpp").write_text("#include <TinyGPS++.cpp>\n", encoding="utf-8")
    binary = folder / "traffic"
    # Absolute include paths keep the two builds distinct in compiler caches.
    subprocess.run([*compiler(), "-std=gnu++20", "-O1", "-UNDEBUG", "-include", str(folder / "assertions_enabled.h"),
                    "-DARDUINO=100", "-DJOURNAL_HOST_TEST", "-Wall", "-Wextra", "-Werror",
                    "-I", str(folder / "stubs"), "-I", str(folder / "04_trip_logger"),
                    "-I", str(folder), "-I", str(folder / "display_stubs"),
                    "-isystem", str(tiny.resolve()), "-I", str(ROOT / "world"),
                    str(ROOT / "tools/traffic_host.cpp"), str(folder / "event_log.cpp"), str(folder / "tiny.cpp"),
                    str(ROOT / "world/gps_receiver.cpp"), "-o", str(binary)], cwd=folder, check=True)
    if subprocess.check_output([str(binary), "--version"], text=True).strip() != version:
        raise RuntimeError("compiled firmware version disagrees with checkout")
    return binary


def routes(phase_ms=0):
    """Each drive starts the trip well before reaching a traffic stop."""
    cases = {
        "control": "drive 0 800m 30",
        "queue": "".join(f"drive 0 {d}m 6\npark 12\n" for d in (5, 10, 15, 20, 25) * 20),
        "drive_through": "drive 0 6m 4\npark 12\n" * 15,
        "blocks": "drive 0 65m 18\npark 25\n" * 10,
        "garage_loop": "turn 720 10 6",
        "parking_lot": "drive 0 20m 6\nturn 180 5 5\ndrive 180 20m 6\npark 15\nturn -180 5 5\n" * 3,
    }
    for m in (10, 20, 29, 30, 31, 40, 60):
        cases[f"move_{m}m"] = f"drive 0 {m}m 6"
    for mph in (1, 2, 3, 4, 5):
        cases[f"crawl_{mph}mph"] = f"drive 0 200m {mph}"
    for seconds in (240, 295, 299, 300, 360, 600):
        cases[f"crossing_{seconds}s"] = "drive 0 800m 30"
    for name, body in cases.items():
        stop = int(name.split("_")[1][:-1]) if name.startswith("crossing_") else 60
        yield name, f"origin 45 -93\npark {20 + phase_ms / 1000:g}\ndrive 0 800m 30\npark {stop}\n{body.strip()}\n"


def load_summary(tracker):
    # Use exactly the same ingest rules on both sets of firmware outputs.
    spec = importlib.util.spec_from_file_location("traffic_summary", tracker / "server/common/trip_summary.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def measure(binary, route, sky, summary):
    with tempfile.TemporaryDirectory() as temp:
        run = subprocess.run([str(binary), str(route), sky, temp], check=True, text=True,
                             stdout=subprocess.PIPE, timeout=120, env=dict(os.environ, HOST_DEBUG="0"))
        reference, firmware, count, resumes = run.stdout.split()
        meters = float(reference)
        if abs(meters - RouteSchedule.from_file(route).total_dist_m) > 0.001:
            raise ValueError("GPS and route parser disagree")
        miles = 0
        gaps = []
        for i in range(int(count)):
            parsed = summary.parse_gpx((Path(temp) / f"{i}.gpx").read_bytes())
            miles += summary.summarize(parsed)["distance_miles"]
            times = [p["time"] for seg in parsed["segments"] for p in seg]
            if len(times) < 2 or None in times:
                raise ValueError("Incomplete GPX timing")
            gaps.extend((b - a).total_seconds() for a, b in zip(times[:-1], times[1:], strict=True))
        if gaps and min(gaps) <= 0:
            raise ValueError("Non-increasing GPX timing")
        server = miles * summary.METERS_PER_MILE
        return dict(trips=int(count), resumes=int(resumes), firmware_m=round(float(firmware), 3),
                    server_m=round(server, 3), error_m=round(server - meters, 3),
                    max_gap_s=max(gaps, default=None))


def compare(case, sky, phase_ms, meters, before, after):
    row = dict(case=case, sky=sky, phase_ms=phase_ms, route_m=round(meters, 3))
    for name, data in (("base", before), ("candidate", after)):
        row.update({f"{name}_{k}": v for k, v in data.items()})
    row["server_delta_m"] = round(after["server_m"] - before["server_m"], 3)
    row["absolute_error_change_m"] = round(abs(after["error_m"]) - abs(before["error_m"]), 3)
    return row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", type=Path, default=ROOT.parent / "esp32-gps-mileage-tracker")
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--tinygps-dir", type=Path, default=os.environ.get(
        "TINYGPS_DIR", Path.home() / "Documents/Arduino/libraries/TinyGPSPlus/src"))
    args = parser.parse_args()
    out = ROOT / "work/traffic"
    out.mkdir(parents=True, exist_ok=True)
    sys.dont_write_bytecode = True
    summary = load_summary(args.base)
    builds = (args.base, args.candidate)
    versions = [(p / "firmware/VERSION").read_text(encoding="utf-8").strip() for p in builds]
    print(f"Base {versions[0]}, candidate {versions[1]}", flush=True)
    rows = []
    with tempfile.TemporaryDirectory() as temp:
        binaries = [build(p, args.tinygps_dir, Path(temp) / str(i), versions[i]) for i, p in enumerate(builds)]
        for phase in (0, 250, 500, 750):
            for name, text in routes(phase):
                route = out / f"{name}_{phase}.route"
                route.write_text(text, encoding="utf-8")
                meters = RouteSchedule.from_file(route).total_dist_m
                for sky in ("clear", "urban", "worst"):
                    before, after = [measure(b, route, sky, summary) for b in binaries]
                    rows.append(compare(name, sky, phase, meters, before, after))
            print(f"Departure offset {phase} ms complete", flush=True)
    with (out / "comparison.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    report = dict(base=versions[0], candidate=versions[1], comparisons=len(rows),
                  changed_trip_counts=sum(r["base_trips"] != r["candidate_trips"] for r in rows),
                  largest_increases_in_absolute_error=sorted(
                      (r for r in rows if r["absolute_error_change_m"] > 0),
                      key=lambda r: -r["absolute_error_change_m"])[:5])
    (out / "summary.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"{len(rows)} paired host comparisons in work/traffic/comparison.csv")


if __name__ == "__main__":
    main()
