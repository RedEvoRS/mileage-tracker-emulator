# Emulator Scenarios

Scenarios are TOML files that run the real Stage 4 ESP32-S3 mileage tracker firmware
through a repeatable situation in ESP-EMU, inject faults through `esp-emu/run.py`,
and check what the firmware logged, displayed, stored on microSD, and uploaded to
the throwaway local ingest server. Scenarios run **locally** in WSL2 (Ubuntu) or
Linux — never in CI and never against real hardware or production.

## Running scenarios

From the repository root in WSL or Linux (after following the top-level README setup):

```bash
python3 esp-emu/scenario.py scenarios/server_down.toml   # one scenario
python3 esp-emu/scenario.py --all                        # all fast scenarios (skips slow = true)
python3 esp-emu/scenario.py --all --slow                 # include slow scenarios (e.g. 8 MiB split)
python3 esp-emu/scenario.py --all --slow --validate-only # validate TOML/regex/routes only
```

Each scenario prints `PASS`, `FAIL`, or `KNOWN-FAIL` with its wall time. Failures
show the failing step, what was expected, the last lines of the relevant stream, and
the run log path. Exit status is `0` when all pass or match a declared `known_failure`,
and nonzero otherwise.

## Where state and logs end up

Every scenario launches `esp-emu/run.py --board scn-<name> --fresh --yes ...`. State
stays on disk afterwards for inspection:

- `state/scn-<name>/logs/<timestamp>.log` — full UTC-timestamped log (`esp-emu.log` alongside).
- `state/scn-<name>/data/` — uploaded `YYYY-MM/*.gpx` + `*.json` pairs and `diagnostics/events.db`.
- `state/scn-<name>/sd.img` — emulated FAT32 card (`python3 esp-emu/mkfat32.py ls ...`).
- `state/scn-<name>/oled.txt` and `oled.png` — OLED frames when `board_sim = true`
  (`oled.txt` is a 128×32 Unicode half-block pixel render, not OCR text).
- `build/scn-<name>/` — compiled firmware cache reused across runs.

## File format

Files are validated up front (unknown keys, bad regexes, missing fields, missing
routes). Top-level keys: `name` (`[a-z0-9][a-z0-9_-]{0,27}`), `description`, `route`
(default `routes/quick_trip.route`), `board_sim` (`false`), `fast` (`true`), `timeout`
(wall seconds after boot, default `300`), `build_timeout` (`600`), `slow` (`false`),
`known_failure` (marks an expected firmware/emulator bug as `KNOWN-FAIL`),
`forbid_serial` (regex list forbidden on `[serial]`), `defines` (bench switches
compiled into the first run's build, passed to `run.py` as `--define`; each is
`NAME` or `NAME=NUMBER` in capitals, digits and underscores), `start_utc`
(optional ISO-8601 UTC timestamp with trailing `Z` passed to `run.py --start-utc`
on the initial fresh boot), and `display_tz` (optional IANA timezone name passed
to `run.py --display-tz`). Because the ingest server rejects GPX timestamps more
than one day ahead of its own clock, New Year scenarios use the past New Year
(`2025-12-31` → `2026-01-01` local), which exercises the same viewer split code
path.

Each entry in `step` (written as `[[step]]` blocks or a `step = [ { ... } ]` array)
sets exactly one action:

- `do = "<cmd>"` — send a runner console command (`sd out`, `server down`, `usb off`,
  `quit`, ...) and check the `[control]` reply starts with `expect` (default `"ok"`)
  and matches optional `match`. `do = "quit"` waits for clean exit so following checks
  run with the firmware idle.
- `wait = "<regex>"` — wait for `count` (default `1`) matches on `stream` (`serial`,
  `board`, `server`, `control`, `runner`, `gps`; default `serial`) within `timeout`
  (default `60` s). Matching advances the cursor so earlier lines never re-match.
- `sleep = <seconds>` — wait wall seconds while draining output (only where no event fits).
- `check = "<kind>"`:
  - `events`: read-only `events.db` check (`snapshot_accepted`, `raised`, `cleared`,
    `active`, `absent`, `no_active`; codes accept `5003` or `"E5003"`).
  - `trips`: stored GPX+JSON pairs (`count`, `min_count`, `min_distance_miles`,
    `max_distance_miles`, `min_total_distance_miles`, `max_gpx_bytes`,
    `crosses_utc` verifying trackpoint timestamps span a UTC instant).
  - `viewer`: drives the tracker's real `server/mileage-viewer` app through its
    Flask test client (login + CSRF, `/export.csv?year=...`, and
    `/admin/year/<year>`) in a subprocess under `--server-python`, using the
    board's remembered `display_tz`, `MAP_TILE_URL=none`, no geocoder, and
    state under `state/<board>/viewer/`. Keys: `year_miles` (`{ "YYYY" = [min, max] }`),
    `shared_trips`, `shares_match_total`, `new_year_splits`. Works after
    `do = "quit"` without a live server.
  - `sd`: FAT32 check via `Fat32Reader` (`present`, `absent`, or `file` + `contains`/`regex`);
    use only when the firmware is idle or after `do = "quit"`.
  - `oled`: `oled.txt` check (`exists`, `blank`, `contains`, `not_contains`, `regex`).
  - `forbid`: reject any match for `patterns` on `stream` (default `serial`).
- `restart = true`: start `run.py` again on the same board, keeping its flash, SD
  image and `events.db` (no `--fresh`). This models a cold power-on. It must come
  after a `do = "quit"` (checks may sit in between), and the steps after it run
  against the new process. The restarted build leaves out the top-level `defines`
  unless the step gives its own `defines` list, so a bench scenario can finish on
  normal firmware. `forbid_serial` is checked across every run, and the scenario
  timeout restarts after each build.

Short example:

```toml
name = "server_down"
description = "Server outage keeps the trip queued (E5003); recovery uploads it."
route = "routes/quick_trip.route"
timeout = 240

step = [
  { wait = 'Trip started: /trips/t\d+\.gpx' },
  { do = "server down" },
  { wait = 'Upload /trips/t\d+\.gpx .* -> HTTP -1 \(will retry\)', timeout = 120 },
  { do = "server up" },
  { wait = 'Upload /trips/t\d+\.gpx .* -> HTTP 200 \(deleted\)', timeout = 90 },
  { do = "quit" },
  { check = "events", raised = [5003], cleared = [5003], no_active = true },
]
```

## Starter scenarios

| Scenario | Route | What it checks |
|---|---|---|
| `normal_drive` | `routes/quick_trip.route` | Boot with `--board-sim` (OLED lit), drive, HTTP 200 upload, GPX+JSON stored, snapshot accepted, no active faults, SD trip deleted. |
| `card_pulled` | `routes/card_pulled.route` | `sd out` mid-trip fails write (`E4006`), marks SD unavailable (`E4001` active), and switches the next trip to LittleFS + upload. |
| `server_down` | `routes/quick_trip.route` | `server down` at trip end gives `HTTP -1` (`E5003`) with trip kept queued; `server up` uploads (HTTP 200), deletes SD copy, clears `E5003`. |
| `wrong_token` | `routes/quick_trip.route` | `server token wrong` gives `HTTP 401` (`E5004`) with trip kept; `server token right` uploads (HTTP 200), deletes SD copy, clears `E5004`. |
| `no_navpvt` | `routes/no_navpvt.route` | `gps ack off` + `power cut` times out config (`E3004`), falls back to RMC speed after 10 s, and records/uploads a sane trip. |
| `usb_unplugged_trip_open` | `routes/usb_unplug.route` | With `--board-sim`, `usb off` mid-trip confirms 10 s loss, finalizes trip, uploads while awake, powers off after 10 min idle (`E2009`, OLED blank), then wakes on `usb on` (`power-off source 0x02`). |
| `startup_hang` | `routes/quick_trip.route` | Bench build with `WATCHDOG_BENCH_STARTUP_HANG`: two 120 s startup watchdog resets in the card mount, then a boot that skips the card and records to internal flash. A `reset` keeps the skip. A restart on normal firmware (cold power-on) brings the card back, and the server has `E1003` and `E4001`. |
| `loop_hang` | `routes/quick_trip.route` | Bench build with `WATCHDOG_BENCH_HANG`: the main loop stops feeding the 60 s watchdog, the chip resets, and that boot reports `E1003` and carries on. Then a restart on normal firmware. |
| `new_year_utc` | `routes/new_year_drive.route` | Single 2 mi drive across 2025-12-31 → 2026-01-01 in `UTC` with `--board-sim`; GPX crosses midnight and viewer splits ~1 mi into each year (1 New Year split). |
| `new_year_west` | `routes/new_year_drive.route` | Same 2 mi drive across local midnight in `America/New_York` (UTC date is already 1 Jan throughout); viewer splits ~1 mi into 2025 and 2026. |
| `new_year_east` | `routes/new_year_drive.route` | Same 2 mi drive across local midnight in `Europe/Berlin` (UTC date is still 31 Dec throughout); viewer splits ~1 mi into 2025 and 2026. |
| `new_year_parked` | `routes/new_year_parked.route` | Drive 0.75 mi, park 3 min across midnight (under 5 min cooldown so it stays one trip), then drive 1.25 mi; viewer splits ~0.75 mi to 2025 and ~1.25 mi to 2026. |
| `long_trip_split` (`slow = true`) | `routes/long_trip.route` | ~20.2 h continuous drive splits past 8 MiB into two pieces strictly below 8 MiB, each uploaded separately. |
