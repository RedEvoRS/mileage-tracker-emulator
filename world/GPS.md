# Simulated MAX-M10S GPS Receiver (`world/gps_receiver.*`)

Standalone C++20 model of the u-blox MAX-M10S (SPG 5.10) receiver on a
9,600-baud (8N1, 960 B/s) UART for the PC emulator.

## Route File Format

Route files are plain UTF-8 text (LF or CRLF). Blank lines and `#` comments
(full-line or trailing) are ignored. Keywords are case-insensitive.

| Directive | Arguments | Meaning |
|---|---|---|
| `origin` | `<lat_int> <lon_int> [alt_m]` | Required first (and only once). Whole-degree integers in `[-90, 90]` and `[-180, 180]` only; decimal coordinates are rejected so committed routes pass `tools/check_pii.py`. Optional altitude defaults to `250` m. |
| `park` | `<seconds>` | Remain stationary (speed 0, position and heading held) for `<seconds>` (> 0). |
| `drive` | `<heading_deg> <distance> <speed_mph>` | Straight leg along compass bearing (`0` = N, `90` = E, `180` = S, `270` = W). Distance accepts bare meters or `m`, `km`, `mi` suffixes (e.g. `800m`, `1.2km`, `0.5mi`). Speed is in mph (optional `mph` suffix). |
| `turn` | `<delta_deg> <radius_m> <speed_mph>` | Smooth circular arc from the current heading. Positive `<delta_deg>` turns clockwise (right), negative turns counter-clockwise (left). Radius is in meters (optional `m` suffix). |
| `sky` | `<on\|off\|weak\|worst\|urban>` | GPS reception from this point of the route on, until the next `sky` line or for good. Takes no time and no distance. Before the first one, the sky is clear (`on`). To change it partway through a leg, cut the leg in two (`park 8`, `sky worst`, `park 52`); the drive stays the same. The modes are described [below](#usable-degraded-sky-and-parked-wander). |

### Speed Profile and Kinematics

- The route starts and ends at 0 m/s, and comes to 0 m/s at every `park` leg.
- Consecutive moving legs share a continuous junction speed capped by both legs'
  target speeds (and slowed automatically if two `drive` legs meet at a sharp
  angle without a `turn`).
- Each moving leg uses a trapezoidal (or triangular, for short legs) velocity
  profile with 2.0 m/s^2 acceleration and 2.5 m/s^2 braking — never an instant
  speed jump.
- `GpsRoute::at(routeMs)` clamps before start and after end to parked at the
  endpoints. `GpsRoute::distanceM()` returns the total moving arc length.
- `GpsReceiver::setRoute(route, routeStartUtcMs)` evaluates route time as
  `utcMs - routeStartUtcMs`, so a board reboot mid-drive continues seamlessly
  along the route.

### Example Routes

- `routes/quick_trip.route` — default short 300 m drive, with an initial park
  long enough for first-boot setup. The bridge keeps emitting parked fixes
  after the route ends, including the firmware's full five-minute cooldown.
- `routes/town_drive.route` — ~10-minute town drive (~7.6 km) with
  turns and brief traffic stops, ending in a 6-minute park (long enough to clear
  the firmware's 5-minute trip cooldown).
- `routes/short_hop.route` — ~2-minute neighborhood hop (~1.1 km).
- `routes/stop_and_go_worst.route` — two legs with a stop, and `sky` lines that
  make reception poor from the stop until the car parks.

## Receiver Behaviour

- **Power & boot:** While `!powered`, the receiver emits nothing, ignores
  incoming UART bytes, and clears RAM configuration. On power-on, it resets to
  MAX-M10S defaults, emits four `$GNTXT` boot lines, and outputs no-fix epochs
  until it has had an open sky and an antenna for long enough: `timeToFixMs`
  (2 s) for a hot start, `coldFixMs` (33 s) after losing its backup supply. The
  time without a sky doesn't count. The 33 s is what the tracker's
  `firmware/README.md` records outdoors after the battery was out.
  `--gps-fix-seconds` on the runner sets both.
- **UTC before a fix:** UTC is modelled apart from position. The board feeds
  the receiver's backup domain (V_BCKP) from the battery, so by default its RTC
  keeps UTC through a power cut: void `GNRMC` (time and date), `GNGGA` and
  `GNGLL` (time) carry UTC from the first epoch, and `NAV-PVT` sets
  `validDate`/`validTime` (`valid = 0x03`) before the first fix.
  `GpsReceiver::loseBackup()` (`gps backup lose` in the runner, which keeps it
  in `state/<board>/gps_backup.json` across power cuts) models that supply
  going too: from the next power-on the receiver leaves those NMEA fields empty
  and the `NAV-PVT` flags clear until its first fix. After any fix, later no-fix
  epochs keep coasted UTC, including across an ESP reset. Time to fix is still
  `timeToFixMs`, set separately.
- **Default output (unconfigured):** 1 Hz UTC-aligned NMEA 4.11 (`GNRMC`,
  `GNVTG`, `GNGGA`, four `GNGSA`, `GPGSV`/`GLGSV`/`GAGSV`/`GBGSV`, `GNGLL`), no
  `NAV-PVT`.
- **UBX-CFG-VALSET (`06 8A`):** Validated with Fletcher-8 checksum and key size
  decoding. Responds with `ACK-ACK` (`05 01`), `ACK-NAK` (`05 00`), or silence
  according to `GpsSettings::ackMode`. On `Ack`, applies RAM-layer UART1 message
  rates (`RMC`, `GGA`, `GSV`, `GSA`, `VTG`, `GLL`, `NAV-PVT`) and dynamic model
  (`CFG-NAVSPG-DYNMODEL`). Malformed payloads receive `ACK-NAK` without altering
  state.
- **UBX-NAV-PVT (`01 07`, 92-byte payload):** Emitted at the configured rate with
  `iTOW`, UTC date/time, `fixType`, `flags` (`gnssFixOK`), `numSV`, `lon`,
  `lat`, `hMSL`, `gSpeed`, `headMot`, `hAcc` (~2.4–3.2 m), and `sAcc`
  (~0.21–0.35 m/s) consistent with the same epoch's NMEA sentences. Jitter uses
  a deterministic seeded PRNG (no `std::random_device`) with smooth correlated
  position drift so 1 Hz distance stays accurate.
- **RF, GSV, and UBX-MON-RF (`0A 38`):** Empty-payload `MON-RF` polls return a
  single 24-byte RF block (`28`-byte payload) whose antenna status, power, and
  AGC agree with `GSV` C/N0 levels:
  - `antennaConnected=true, skyVisible=true, skyQuality=Clear`: `antStatus=OK (2)`,
    `antPower=ON (1)`, AGC ~29%, 17 satellites heard / 13 strong (>=30 dB-Hz).
  - `antennaConnected=true, skyVisible=true, skyQuality=Weak|Worst`: valid 3D fix
    under concrete multipath (`antStatus=OK (2)`, AGC ~18% / ~23%, attenuated `GSV`
    C/N0, 5 / 7 SVs), correlated AR(1) position walk, elevated fluctuating
    `hAcc`/`sAcc` and parked speed jitter (seeded PRNG). `Weak` fails the firmware's
    in-trip trust gate on most epochs; `Worst` passes a fraction with occasional
    speeds above 2 mph.
  - `antennaConnected=true, skyVisible=false`: fix lost (`RMC` status `V`,
    `NAV-PVT` `fixType=0`), sentences continue, `antStatus=OK (2)`, AGC ~14%
    (indoor/garage — healthy to `GpsAntenna`).
  - `antennaConnected=false`: fix lost, `antStatus=OPEN (4)`, `antPower=ON (1)`,
    AGC ~79%, weak leakage signals in `GSV` (`strong=0`, max C/N0 <=20 dB-Hz),
    matching the firmware's missing-antenna check (`gps_antenna.h`).
- **UART pacing:** Exact rational pacing at 960 bytes per 1,000 ms of virtual
  time (9,600 baud 8N1). Epochs align to UTC whole seconds, and bursts queue
  behind in-flight traffic without ever exceeding 960 B/s.

## ESP-EMU bridge and world clock

`esp-emu/gps_sim.py` contains transport and timekeeping, with no second GPS
receiver implementation. `world/gps_capi.cpp` exposes create/destroy, route
loading and metrics, settings, UART input/output, next-byte timing and clock
rebasing. Exceptions become Python errors. The runner builds the shared
library into gitignored `build/gps_model/` using `CXX`, g++, clang++, or
`EMU_TOOLS_PYTHON -m ziglang c++`; `--tools-python` can select that venv.
The runner and bridge use Python's standard library only.

The bridge always attaches to `--cosim-tcp`, including at normal speed. With
`--fast` it claims the clock and grants 25 ms at a time. Each pump passes
`monoMs = sim_time_ns / 1000000` and independent world UTC to the model.
UART batches contain only bytes whose 9,600-baud wire deadlines are due.

ESP-EMU sends its clock to every client about 1,000 times per emulated second.
`world/cosim_pump.cpp`, in the same shared library, reads those messages,
moves the UART bytes and grants the next 25 ms without returning to Python.
Python (`esp-emu/cosim_pump.py`) wakes for control commands, resets, the
parked report and the once-a-second save. The pump needs Linux or macOS, as
ESP-EMU does; Windows builds the library without it, for the model tests.

An ESP reset rebases pending byte deadlines and time-to-fix age, retaining
the external receiver's configuration and route position.

The board's one start-up reset (see `esp-emu/BOARD_SIM.md`) is the exception.
How much emulated time passes before it depends only on how quickly the parts
attach, so that time is left out of world UTC. The fixes then fall at the same
point of the firmware's own timers in every run.

`state/<board>/world.json` saves world UTC, host save time and route start,
once per host second and on clean exit. Between runs it adds nonnegative host
elapsed time, like the board RTC. It never uses a reset's zero timestamp as
UTC. Route time remains world UTC minus its original start; changing route
contents starts a new route without resetting world time. A completed route
stays parked indefinitely. To repeat a route, use another `--board` or
`--fresh`, which resets all that board's state.

`gps_sim.py` exposes `GpsModel.settings` through an optional loopback control
socket (`--control 127.0.0.1:<port>`) accepting newline-delimited
`sky on|off|weak|worst|urban|route` and `antenna|ack on|off` commands (`ok` / `error <reason>`),
plus matching `--sky`, `--antenna` and `--ack` startup flags so settings survive
reboots within a runner session. The default, `sky route`, follows the route's
`sky` lines. Any other mode overrides them until `sky route` hands control back.
The bridge prints `GPS sky: <mode> at route <seconds> s` whenever the reception
in effect changes, which scenarios can wait for on the `gps` stream.

To run the Python bridge tests:

```bash
python3 -m unittest discover -s tests -p test_gps_bridge.py
python3 -m unittest discover -s tests -p test_cosim_pump.py   # Linux or macOS
```

They compile the native library first if the C++ sources have changed. Without a
C++ compiler they skip the native-model tests and say so; the world-clock tests
still run. `GPS_LIBRARY` can select an explicit native library instead. To build
one without starting ESP-EMU, run from the repository root:

```bash
python3 -c "import runpy; runpy.run_path('esp-emu/gps_sim.py')['build_library']()"
```

On Windows, set `EMU_TOOLS_PYTHON` to a Windows Python with `ziglang` for both
commands; a WSL `.so` cannot be loaded by Windows Python. The C++ model tests
remain `bash tests/run_gps_tests.sh`. In WSL, if TinyGPSPlus is installed in
Windows Arduino's library folder, set `TINYGPS_DIR` to its WSL path first.

## Repeatable noise

The same route and seed give the same fixes in every run. Two things make that so:

- **Noise comes from the second of the route and the seed.** It doesn't depend on
  what the firmware asks for. Position and speed, `GSV` signal strengths and
  `MON-RF` replies each have their own random numbers, so an extra antenna check
  or a different `GSV` rate leaves every fix as it was. Position noise drifts
  from one fix to the next, so after a late power-on it can take a minute or so
  to settle on the same values.
- **Routes start on a whole UTC second,** as fixes do, unless `--start-utc` gives
  a fraction. Each fix then lands at the same place along the road.

One seed shows only one version of a poor sky, and a firmware bug may need
another. `--gps-seed N` (on `run.py` and `scenario.py`), `gps_seed` in a scenario
and `--seed` on `tools/traffic_host.cpp` select a different one. The default is 0.

## Usable degraded sky and parked wander

`gps sky urban` keeps valid fixes with seeded, mildly correlated position
noise (each axis bounded to 4 m), horizontal accuracy 6-9 m and speed
accuracy 0.6-0.9 m/s. It represents usable driving accuracy that cannot
start a trip under the tracker's stricter gate. The 15-minute C++ driving
sample gives 100% in-trip passes and 0% start passes (898 fixes); these
bounds are model choices, not measurements from a real receiver.

The table shows how far positions that pass the in-trip limits wander in 15
minutes of parking. The span is the largest distance between any two of them,
which matters when a stop's anchor is itself a noisy fix.

| Mode | From the true position: seed 0 | 200 seeds, median / largest | Span: seed 0 | 200 seeds, median / largest |
|---|---:|---:|---:|---:|
| `weak` | 9.5 m | 9.6 / 14.5 m | 16.9 m | 16.5 / 23.8 m |
| `worst` | 12.4 m | 12.7 / 19.0 m | 21.6 m | 22.4 / 28.3 m |

Don't take a firmware limit from a single seed. Even 200 seeds don't bound real
multipath: a sustained position jump or a falsely optimistic accuracy report can
go further.
