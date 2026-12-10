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

- `routes/town_drive.route` — ~10-minute town drive (~7.6 km) with
  turns and brief traffic stops, ending in a 6-minute park (long enough to clear
  the firmware's 5-minute trip cooldown).
- `routes/short_hop.route` — ~2-minute neighborhood hop (~1.1 km).

## Receiver Behaviour

- **Power & boot:** While `!powered`, the receiver emits nothing, ignores
  incoming UART bytes, and clears RAM configuration. On power-on, it resets to
  MAX-M10S defaults, emits four `$GNTXT` boot lines, and outputs no-fix epochs
  until `timeToFixMs` has elapsed since power-on (hot start ~2 s, cold ~33 s).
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
  - `antennaConnected=true, skyVisible=true`: `antStatus=OK (2)`,
    `antPower=ON (1)`, AGC ~29%, 17 satellites heard / 13 strong (>=30 dB-Hz).
  - `antennaConnected=true, skyVisible=false`: fix lost (`RMC` status `V`,
    `NAV-PVT` `fixType=0`), sentences continue, `antStatus=OK (2)`, AGC ~14%
    (indoor/garage — healthy to `GpsAntenna`).
  - `antennaConnected=false`: fix lost, `antStatus=OPEN (4)`, `antPower=ON (1)`,
    AGC ~79%, weak leakage signals in `GSV` (`strong=0`, max C/N0 <=20 dB-Hz),
    matching the firmware's missing-antenna check (`gps_antenna.h`).
- **UART pacing:** Exact rational pacing at 960 bytes per 1,000 ms of virtual
  time (9,600 baud 8N1). Epochs align to UTC whole seconds, and bursts queue
  behind in-flight traffic without ever exceeding 960 B/s.
