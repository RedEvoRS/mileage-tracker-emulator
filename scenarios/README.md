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
python3 esp-emu/scenario.py --all --jobs 6               # up to six at once (see the main README on load)
python3 esp-emu/scenario.py --all --slow --validate-only # validate TOML/regex/routes only
python3 esp-emu/scenario.py --gps-seed 5 scenarios/stop_go_worst.toml  # the same drive, different GPS noise
```

Each scenario prints `PASS`, `FAIL`, or `KNOWN-FAIL` with its wall time. Failures
show the failing step, what was expected, the last lines of the relevant stream, and
the run log path. A run of several scenarios ends with a summary. Exit status is `0` when all pass or match a declared `known_failure`,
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
(default `routes/quick_trip.route`), `board_sim` (`false`), `fast` (`true`), `sd`
(`true`; set `false` to pass `--no-sd` and boot with no microSD card from power-on),
`timeout` (wall seconds after boot, default `300`), `build_timeout` (`600`), `slow`
(`false`), `known_failure` (marks an expected firmware/emulator bug as `KNOWN-FAIL`),
`forbid_serial` (regex list forbidden on `[serial]`), `defines` (bench switches
compiled into the first run's build, passed to `run.py` as `--define`; each is
`NAME` or `NAME=NUMBER` in capitals, digits and underscores), `start_utc`
(optional ISO-8601 UTC timestamp with trailing `Z` passed to `run.py --start-utc`
on the initial fresh boot), `display_tz` (optional IANA timezone name passed
to `run.py --display-tz`), `gps_seed` (`0`; GPS noise seed, passed to `run.py --gps-seed`
on every boot. The command line's `--gps-seed` wins), and `gps_fix_seconds` (seconds of
open sky before the first fix after every power-on, passed to `run.py --gps-fix-seconds`;
default 2, or 33 after `gps backup lose`), `sd_free_kib` (leave only this many KiB
free on the new card, passed to `run.py --sd-free-kib`) and `gdb_wifi` (`false`; `wifi off`
and `wifi on` take effect at once, as with `run.py --gdb-wifi`, instead of at the next
ESP-EMU start). For poor reception, put `sky` lines in
the route file ([world/GPS.md](../world/GPS.md)) and wait for `GPS sky: <mode> at route` on the
`gps` stream. A typed `gps sky` command lands at a slightly different point of the drive each
run. Because the ingest server rejects GPX timestamps more
than one day ahead of its own clock, New Year scenarios use the past New Year
(`2025-12-31` → `2026-01-01` local), which exercises the same viewer split code
path.

Each entry in `step` (written as `[[step]]` blocks or a `step = [ { ... } ]` array)
sets exactly one action:

- `do = "<cmd>"` — send a runner console command (`sd out`, `server down`, `usb off`,
  `quit`, ...) and check the `[control]` reply starts with `expect` (default `"ok"`)
  and matches optional `match`. `do = "quit"` waits for clean exit so following checks
  run with the firmware idle. Optional `capture_utc = "<name>"` saves the first
  ISO-8601 UTC timestamp in the control reply (for example `do = "gps status"`
  returns the GPS world clock); it cannot be used with `quit`.
  The GPS receiver keeps UTC across a `power cut` by default, as its backup supply
  does on the board, so the firmware gets time from void RMC sentences before the
  first fix. `do = "gps backup lose"` makes the next GPS power-on start with no
  UTC until a fix, like `rtc lose-backup` does for the PCF8563; it lasts across
  power cuts until the receiver gets a fix.
- `wait = "<regex>"` — wait for `count` (default `1`) matches on `stream` (`serial`,
  `board`, `server`, `control`, `runner`, `gps`; default `serial`) within `timeout`
  (default `60` s). Matching advances the cursor so earlier lines never re-match.
  When two streams report the same moment, their lines can arrive in either order.
  Give the second of the two waits `with_previous = true`, so that it also looks at
  the lines the wait before it looked through.
  Optional `capture_utc = "<name>"` saves the first ISO-8601 UTC timestamp on the
  matched line for a later `trips` check (`end_ref` or `crosses_ref`).
- `sleep = <seconds>` — wait wall seconds while draining output (only where no event fits).
- `check = "<kind>"`:
  - `events`: read-only `events.db` check (`snapshot_accepted`, `raised`, `cleared`,
    `active`, `absent`, `no_active`, `match`; codes accept `5003` or `"E5003"`).
    `match` is a list of `{ code, transition?, context? }` tables asserting that a
    recorded event matches the given transition and/or exact `context` fields.
    Optional `within = <seconds>` (only before `do = "quit"`) re-reads `events.db`
    about once a second while the board keeps running, until the assertions hold or
    the time runs out. Use it to wait for a condition change to be uploaded: the
    firmware journals it first, so a fixed wait can quit before it reaches the server.
    By default `raised`, `cleared`, `absent` and `match` look at every boot's records.
    `latest_boot = true` limits them to the boot named by the newest accepted
    check-in, so a record an earlier boot left behind can't satisfy them; the
    check keeps failing until that boot has checked in. `active`, `no_active` and
    the condition half of `cleared`/`absent` always come from the newest check-in.
    `min_counters = { 5001 = 1 }` checks the event counters in the newest check-in, for
    codes the firmware only counts and never sends as events.
  - `trips`: stored GPX+JSON pairs (`count`, `min_count`, `min_distance_miles`,
    `max_distance_miles`, `min_total_distance_miles`, `max_gpx_bytes`,
    `month_folders` matching the exact sorted list of ingest `YYYY-MM` folder names,
    `duration_seconds` `[min, max]` bounds on summary duration (every trip, or
    only the one `trip_index` selects),
    `crosses_utc` verifying trackpoint timestamps span a UTC instant, and
    `end_ref` with optional `end_max_lag_seconds` [default `5`], `end_max_lead_seconds`
    [default `1`] and `trip_index` [default `0`] comparing the summary `end_time`
    against a UTC instant captured by an earlier `wait` or `do`).
    `crosses_ref = "<name>"` requires trackpoints strictly before and after a
    captured UTC instant in the selected trip (`trip_index`, default `0`).
    `max_point_gap_seconds = <positive seconds>` checks consecutive GPX
    trackpoint timestamps in file order, requiring at least two strictly
    increasing timestamps and no gap above the limit. It checks all trips
    unless `trip_index` selects one. Trips are ordered by summary start time
    and then filename; the first is index `0`.
  - `viewer`: drives the tracker's real `server/mileage-viewer` app through its
    Flask test client (login + CSRF, `/export.csv?year=...`, and
    `/admin/year/<year>`) in a subprocess under `--server-python`, using the
    board's remembered `display_tz`, `MAP_TILE_URL=none`, no geocoder, and
    state under `state/<board>/viewer/`. Keys: `year_miles` (`{ "YYYY" = [min, max] }`),
    `shared_trips`, `shares_match_total`, `new_year_splits`, and `trip_rows` (a list of
    per-row checks `{ year, index?, start_date?, end_date?, start_offset?, end_offset?,
    duration_minutes?, timing_status?, date_contains? }` against `/export.csv`).
    `index` (default `0`) counts that year's trips in ascending order of their start
    instant in UTC, so the order holds across a DST change; trips without a start
    time come last and `trip_id` breaks ties. Dates and offsets are read from the
    complete exported timestamp, and a malformed one fails the check. Works
    after `do = "quit"` without a live server.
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
| `traffic_drive_through` | `routes/traffic_drive_through.route` | An 800 m approach followed by fifteen 6 m advances. Check that one uploaded trip includes the queue. |
| `traffic_garage_loop` | `routes/traffic_garage_loop.route` | After stopping, drive two circles of radius 10 m. They stay within 20 m of the stop, and firmware v1.15 and later leaves out movement that never gets 30 m from a stop, so only the 800 m before it is recorded. |
| `traffic_crossing_295s` | `routes/traffic_crossing_295s.route` | Resume after 295 s with urban reception and keep both 800 m legs in one trip. The 5-minute cooldown deadline arrives while the car is already pulling away. Firmware v1.15 then dropped the second leg (tracker #909, fixed in v1.16). |
| `stop_go_clear` | `routes/stop_and_go.route` | Two 800 m legs, 60 s stop; one trip within 0.96-1.03 mi of the 0.994 mi route. |
| `stop_go_urban` | `routes/stop_and_go_urban.route` | Urban sky from 8 s into the stop through leg 2; in-trip-only accuracy must preserve both legs in one 0.96-1.03 mi trip. |
| `stop_go_worst` | `routes/stop_and_go_worst.route` | Worst sky from 8 s into the stop through leg 2; 0.96-1.06 mi permits noise around the 0.994 mi route without allowing a lost leg. `KNOWN-FAIL` on firmware v1.15 and v1.16: GPS recovers for only one or two moving fixes before the car parks, and the end of the drive is lost (tracker #922). |
| `four_stops_miles` | `routes/four_stops.route` | A drive with four 60 s stops, 1.243 mi in all. The server's miles and the tracker's own must both match the route. `KNOWN-FAIL` on firmware v1.15 and v1.16: each resume leaves about 115 ft out of the tracker's miles (tracker #921). |
| `missed_leg` | `routes/missed_leg.route` | A leg between two stops with no GPS fix on the way must still be counted, as a straight line. `KNOWN-FAIL` with firmware v1.16 or server v1.35 and older (tracker #923). |
| `garage_idle_shutdown` | `routes/garage_idle.route` | Ignition off in a noisy garage. One false speed reading must not restart the 10-minute battery shutdown timer. `KNOWN-FAIL` on firmware v1.16 (tracker #925). |
| `urban_whole_drive` | `routes/urban_drive.route` | A drive with urban reception from start to end must be recorded. `KNOWN-FAIL` on firmware v1.16: no trip starts (tracker #928). |
| `normal_drive` | `routes/quick_trip.route` | Boot with `--board-sim` (OLED lit), drive, HTTP 200 upload, GPX+JSON stored, snapshot accepted, no active faults, SD trip deleted. |
| `card_pulled` | `routes/card_pulled.route` | `sd out` mid-trip fails write (`E4006`), marks SD unavailable (`E4001` active), and switches the next trip to LittleFS + upload. |
| `server_down` | `routes/quick_trip.route` | `server down` at trip end gives `HTTP -1` (`E5003`) with trip kept queued; `server up` uploads (HTTP 200), deletes SD copy, clears `E5003`. |
| `wrong_token` | `routes/quick_trip.route` | `server token wrong` gives `HTTP 401` (`E5004`) with trip kept; `server token right` uploads (HTTP 200), deletes SD copy, clears `E5004`. |
| `server_error` | `routes/quick_trip.route` | `server error on` gives `HTTP 503` (`E5008`) with the trip kept; normal replies upload it, delete the SD copy and clear `E5008`. |
| `wifi_missing` | `routes/quick_trip.route` | No home WiFi for a whole boot: the trip stays queued and nothing is sent. It uploads at the next boot with WiFi. |
| `wifi_missing_same_boot` (`slow = true`) | `routes/quick_trip.route` | WiFi goes and comes back while the firmware runs (`gdb_wifi`). The trip uploads in the same boot and the missed scans are counted (`E5001`). Marked slow only to keep it out of `--all`: it makes ESP-EMU open a debugger port on every network interface. |
| `storage_full` | `routes/town_drive.route` | A card with 84 KiB free raises `E4004`, then `E4005`. The trip ends while it can still be closed, uploads and frees the space, so a second trip records the rest of the drive. |
| `battery_critical` | `routes/town_drive.route` | Battery at 9%, then 4% with USB off (`E2002`, `E2003`): the open trip is closed and the board shuts down cleanly (`E2009`). The trip uploads after USB returns. |
| `battery_false_low` | `routes/short_hop.route` | The gauge reads 1% at a healthy 4.07 V while USB is on (tracker #920). `E2002` and `E2003` raise and clear, the board stays on, and the drive is recorded in full. |
| `antenna_unplugged` | `routes/parked.route` | `gps antenna off` raises `E3009` after two minutes; `gps antenna on` clears it. |
| `no_navpvt` | `routes/no_navpvt.route` | `gps ack off` + `power cut` times out config (`E3004`), falls back to RMC speed after 10 s, and records/uploads a sane trip. |
| `usb_unplugged_trip_open` | `routes/usb_unplug.route` | With `--board-sim`, `usb off` mid-trip confirms 10 s loss, finalizes trip, uploads while awake, powers off after 10 min idle (`E2009`, OLED blank), then wakes on `usb on` (`power-off source 0x02`). |
| `startup_hang` | `routes/quick_trip.route` | Bench build with `WATCHDOG_BENCH_STARTUP_HANG`: two 120 s startup watchdog resets in the card mount, then a boot that skips the card and records to internal flash. A `reset` keeps the skip. A restart on normal firmware (cold power-on) brings the card back, and the server has `E1003` and `E4001`. |
| `loop_hang` | `routes/quick_trip.route` | Bench build with `WATCHDOG_BENCH_HANG`: the main loop stops feeding the 60 s watchdog, the chip resets, and that boot reports `E1003` and carries on. Then a restart on normal firmware. |
| `new_year_utc` | `routes/new_year_drive.route` | Single 2 mi drive across 2025-12-31 → 2026-01-01 in `UTC` with `--board-sim`; GPX crosses midnight and viewer splits ~1 mi into each year (1 New Year split). |
| `new_year_west` | `routes/new_year_drive.route` | Same 2 mi drive across local midnight in `America/New_York` (UTC date is already 1 Jan throughout); viewer splits ~1 mi into 2025 and 2026. |
| `new_year_east` | `routes/new_year_drive.route` | Same 2 mi drive across local midnight in `Europe/Berlin` (UTC date is still 31 Dec throughout); ingest files it by local end time under `2026-01/` (UTC would give `2025-12/`); viewer splits ~1 mi into 2025 and 2026. |
| `new_year_parked` | `routes/new_year_parked.route` | Drive 0.75 mi, park 3 min across midnight (under 5 min cooldown so it stays one trip), then drive 1.25 mi; viewer splits ~0.75 mi to 2025 and ~1.25 mi to 2026. |
| `dst_spring_forward` | `routes/new_year_drive.route` | Single 2 mi drive across US DST spring-forward (`01:59 EST` → `03:00 EDT`) in `America/New_York`; checks monotonic UTC GPX, `2026-03/` ingest folder, `-05:00` → `-04:00` viewer offsets and true ~4.1 min duration. |
| `dst_fall_back` | `routes/new_year_drive.route` | Single 2 mi drive across US DST fall-back (`01:59 EDT` → `01:00 EST`) in `America/New_York`; checks monotonic UTC GPX across the repeated hour, `2026-11/` ingest folder, `-04:00` → `-05:00` viewer offsets and positive ~4.1 min duration. |
| `month_end_midnight` | `routes/new_year_drive.route` | Single 2 mi drive across `2026-03-31` → `2026-04-01` local midnight in `America/New_York` (UTC already April 1); checks ingest files it by end time (`2026-04/`), not start date; UTC is April too, so `new_year_east` covers local against UTC. Viewer dates `2026-03-31` → `2026-04-01` with 0 New Year splits. |
| `leap_day` | `routes/new_year_drive.route` | Single 2 mi drive across `2024-02-28` → `2024-02-29` UTC midnight; checks leap-day handling across GPS RMC calendar validation, ingest (`2024-02/`), and viewer (`2024-02-28` → `2024-02-29`). |
| `rtc_lost_recovery` | `routes/rtc_lost_drive.route` | `gps sky off` + `gps backup lose` + `rtc lose-backup` + `power cut` raises `E3008` (`reason = "stopped"`) and `E3006` in the second boot (`latest_boot`); `gps sky on` restores GPS UTC and PCF8563, records/uploads a 1 mi trip, clears both faults in that boot, and boots `RTC: valid` across soft reset. |
| `cut_trip_sd` | `routes/cut_trip.route` | `power cut` mid-drive on microSD repairs the open GPX in place at next boot (`E4010`, `backend = "sd"`, no `E4007`), uploads once, and preserves points up to the cut. |
| `cut_trip_littlefs` | `routes/cut_trip.route` | Same mid-drive `power cut` with no card from power-on (`sd = false`), repairing in place on internal flash (`E4010`, `backend = "littlefs"`, `E4001` active, no `E4007`). |
| `cut_during_repair` | `routes/cut_trip.route` | Mid-drive `power cut` followed by repeated cuts at fixed delays spanning before, around/during, and after `fsck` repair; the trip still uploads once with all points up to the first cut and no `E4007`. |
| `charge_cold` | `routes/parked.route` | Charge guard cold limits and hysteresis on board air (0 / 3 / 6 °C), PMU die with -9 °C offset (8 / 13 / 15 °C), and either-sensor pause/resume (`E2005`). |
| `charge_hot` | `routes/parked.route` | Charge guard hot limits and hysteresis on board air (46 / 40 / 37 °C), PMU die with -9 °C offset (55 / 49 / 46 °C), and either-sensor pause/resume (`E2004`). |
| `charge_sensor_startup` | `routes/parked.route` | `air fail` before power-on recovers on `air ok` after boot, and sustained `air fail` past 10 s falls back to PMU die-only protection without `E2006`. |
| `charge_die_unreadable` | `routes/parked.route` | `die fail` (PMU die reads as an unready ADC): recovering inside the 10 s startup grace raises no `E2006`; failing during a cold pause keeps the pause (`E2006` raised, `E2005` stays active, no resume at a battery estimate between the pause and resume limits); failing past 10 s at power-on raises `E2006` with charging off until `die ok`. |
| `garage_no_fix` | `routes/garage_off.route` | Drive 800 m, then no GPS fix from the moment the car stops; trip finalizes after 5 min (`E3005`), uploads exact driven distance, starts no phantom trip in 16 min parked or after the sky clears. |
| `garage_noisy` | `routes/garage_weak.route` | Same drive ending in `weak` sky (typical concrete garage multipath); trip finalizes cleanly after 5 min cooldown with no added parked distance or phantom trips. |
| `garage_noisy_worst` | `routes/garage_worst.route` | Same drive ending in `worst` sky (worst-plausible garage multipath with some trusted fixes >2 mph); tests whether cooldown finalizes without parked distance or phantom trips. Covers tracker #897 and #898, fixed in firmware v1.15. |
| `upload_during_trip` | `routes/upload_during_trip.route` | Debug mode on; a large queued trip uploads while trip 2 records. Trip 2 spans upload completion with no trackpoint gap over 3 s, no UART drain stall report, and no active diagnostics. |
| `upload_during_trip_slow` | `routes/upload_during_trip.route` | Same drive with a 1.5 s wall-time delay before local `/upload` replies; exercises a longer reply wait while recording. |
| `long_trip_split` (`slow = true`) | `routes/long_trip.route` | ~20.2 h continuous drive splits past 8 MiB into two pieces strictly below 8 MiB, each uploaded separately; debug mode forbids UART drain stalls and the second piece has no trackpoint gap over 3 s. |

The upload scenarios use about 19 simulated minutes of driving to build the first
queued GPX, then start a second drive before restoring the server. They capture
the GPS world clock after trip 1 uploads and require trip 2 to have points on
both sides of that instant. The gap check covers all of trip 2, including the
upload window. The delayed variant uses `server delay 1.5`: delay is wall seconds,
while firmware deadlines advance in emulated time in fast mode, so the firmware
sees a longer wait. Its measured `reply` duration in the serial upload line is
the useful comparison with the firmware's 10 s reply timeout. The ratio varies
with host load: with debug mode and the board simulator on, one run measured
2.2 to 3.4 firmware seconds per wall second, so 1.5 s becomes roughly 3-5
firmware seconds. The reply would reach the timeout only above about 6.5
firmware seconds per wall second; if a faster host gets there, lower the delay.
Neither variant models
physical SD latency or radio throughput, so passing is emulator evidence only.
