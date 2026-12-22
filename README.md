# Mileage tracker emulator

Run the [GPS mileage tracker](https://github.com/RedEvoRS/esp32-gps-mileage-tracker)
firmware on a PC, with no T-Beam Supreme plugged in. Boot it, drive a made-up
route, watch it record a trip, and see the trip upload to a server. All of it
runs locally.

For a **[one-page tour](docs/overview.html)**, open the HTML file in a browser.
On GitHub, choose **Download raw file** first. The tour works offline and
walks through four example drives without running the emulator.

This is a companion project to the tracker. The tracker repo holds the
firmware and the server; this repo holds the tools that run that firmware in an
emulator.

![Emulator web page in debug mode](docs/screenshots/debug-mode.png)

## How it works

The emulator runs the **real firmware binary**, the same file you would flash
to the board. It uses Espressif's
[ESP-EMU](https://github.com/espressif/esp-emulator) (Apache-2.0), which
emulates the ESP32-S3 chip itself: its boot ROM, both CPU cores, PSRAM, flash,
USB serial, SPI and WiFi. The firmware's own drivers run unchanged: FreeRTOS,
the FAT and LittleFS filesystems, NVS, WiFi and HTTP.

The parts of the board outside the chip are simulated by this project:

| Board part | Simulated by |
|---|---|
| AXP2101 power chip, PCF8563 clock, BME280 sensor, SH1106 OLED (I2C), POWER and BOOT buttons | `esp-emu/board_sim.py` with `--board-sim`: live models you can control while the firmware runs. Without `--board-sim`, `esp-emu/board.json` gives fixed register values and no display |
| u-blox MAX-M10S GPS (UART) | `esp-emu/gps_sim.py`, over ESP-EMU's UART1 TCP channel |
| microSD card (SPI) | A FAT32 image file, made with `esp-emu/mkfat32.py` |
| Home WiFi and the upload server | ESP-EMU's emulated network, plus a throwaway copy of the tracker's ingest server on 127.0.0.1 |

`esp-emu/board_sim.py` connects to ESP-EMU as a co-simulation client. It
keeps the power chip's state (USB, battery, buttons, power-off and wake), the
clock and the board air temperature across reboots, and you change them by
typing commands such as `usb off` or `power short`. The full command list is
in [esp-emu/BOARD_SIM.md](esp-emu/BOARD_SIM.md).

`esp-emu/sh1106.py` decodes what the firmware sends to the OLED, so you can
watch the real screen. With `--board-sim` running, open a second terminal and
run `python3 esp-emu/oled_view.py state/<board>` (for example
`state/emu-01`). The board also saves the current screen as `oled.txt` and
`oled.png` in that folder. Its tests compare it pixel for pixel with screens
drawn by the real U8g2 library; see [world/OLED.md](world/OLED.md).

`world/gps_receiver.*` is the MAX-M10S model used by `gps_sim.py` through a
small C interface and Python's standard-library `ctypes`. It follows route
files in `routes/` (drives, turns and parks from a
whole-degree starting point), answers the firmware's configuration messages,
reports antenna status, and paces its output at the real 9,600-baud UART
speed. Its tests check the distance it drives against the real TinyGPSPlus
library. Python carries the model's bytes over ESP-EMU's UART1 TCP socket.

## What it can't tell you

- **Real-world hardware:** GPS reception, antenna problems, power draw, battery
  and charging behaviour, and the radio.
- **Exact timing:** how long SD and flash writes really take, what survives a
  sudden power loss, and timing between the two cores on real silicon.
- **What the simulated parts get wrong:** they are only as accurate as the
  models in this repo.

Bench and road checks on a real board are still the evidence for those.

## Requirements

- **Windows 11 with WSL2 (Ubuntu), or Linux.** ESP-EMU has no Windows build,
  so on Windows it runs inside WSL.
- **ESP-EMU v1.6.0**, installed from its GitHub release (steps in
  [Getting started](#getting-started)).
- **Arduino CLI** with the tracker's pinned ESP32 core and libraries, to build
  the firmware.
- **A checkout of the tracker repo** next to this one. The emulator builds the
  firmware from it and runs its ingest server.
- **Python 3**, plus the tracker's `server/mileage-ingest/requirements.txt` (and
  `server/mileage-viewer/requirements.txt` when using `--viewer` or viewer scenario
  checks) in a virtual environment for the local servers.
- **A C++20 compiler** for the GPS shared library: `CXX`, `g++`, `clang++`, or
  Zig's C++ driver in a tools virtual environment (no system installation needed).
- **U8g2 2.36.18** (the tracker's pinned version) only if you run the OLED
  pixel tests.

## Getting started

Install ESP-EMU in WSL or Linux, as a normal user. This is the folder the runner
looks in; `--esp-emu` or `ESP_EMU` can point it somewhere else:

```bash
V=1.6.0; NAME=esp-emu-$V-x86_64-unknown-linux-gnu
mkdir -p ~/esp-emu-$V && cd ~/esp-emu-$V
BASE=https://github.com/espressif/esp-emulator/releases/download/v$V
curl -fLO "$BASE/$NAME.tar.gz" && curl -fLO "$BASE/SHA256SUMS"
grep "$NAME.tar.gz" SHA256SUMS | sha256sum -c - && tar -xzf "$NAME.tar.gz"
"$NAME/esp-emu" --version
cd -   # back to this repo for the next steps
```

Install the pinned Arduino core and libraries using
[the trial instructions](docs/esp-emu-trial.md). Install the local ingest
server's dependencies in a WSL/Linux virtual environment:

```bash
python3 -m venv ~/venv-mileage
~/venv-mileage/bin/python -m pip install -r ../esp32-gps-mileage-tracker/server/mileage-ingest/requirements.txt
```

WSL's Ubuntu comes without a C++ compiler. If you can use `sudo`, install one
the usual way:

```bash
sudo apt install g++
```

If you cannot use `sudo`, install Zig in a separate tools environment outside
both repositories instead:

```bash
python3 -m venv ~/venv-emu-tools
~/venv-emu-tools/bin/python -m pip install ziglang
```

If `venv` reports that `ensurepip` is unavailable, bootstrap pip into that
environment instead (these commands do not install anything system-wide):

```bash
python3 -m venv --without-pip ~/venv-emu-tools
curl -fL https://bootstrap.pypa.io/get-pip.py -o ~/venv-emu-tools/get-pip.py
~/venv-emu-tools/bin/python ~/venv-emu-tools/get-pip.py
~/venv-emu-tools/bin/python -m pip install ziglang
```

From this repository on **Windows**, run in PowerShell:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\emu.ps1 --until-upload
```

The execution-policy option applies to this invocation. The launcher uses
the Ubuntu WSL distribution and calls the Windows Arduino CLI when it is
installed with Arduino IDE. ESP-EMU, the GPS process and the local server all
run in WSL. On **Linux**, with Arduino CLI on `PATH`:

```bash
python3 esp-emu/run.py --until-upload
```

This copies Stage 4 into `build/` without opening or copying any `secrets.h`,
writes disposable WiFi and local-server settings, stamps the firmware version,
and compiles. It also builds the GPS C++ shared library into `build/`, caching
it by source, compiler and flags. It creates an SD image, boots the firmware
and drives `routes/quick_trip.route`: an initial park, a 300 m drive, then
indefinite parked GPS fixes so the firmware can finish its five-minute
cooldown. Allow about six minutes after compilation at normal speed. The server
listens only on `127.0.0.1`; the firmware reaches it through ESP-EMU's
`10.0.2.1` gateway. `--until-upload` exits after a new trip's GPX and JSON
exist and a diagnostics snapshot has been accepted. Without it, the emulator
stays running after the route finishes. Type `reset` for a software reset,
`help` for fault and board commands, or `quit` to save and exit. Ctrl+C,
closing the terminal window and `kill` also save and exit.

If the runner itself is stopped with `kill -9` on Linux or WSL, the kernel
sends `SIGINT` to the helper processes (`setpriv --pdeathsig INT`) so ESP-EMU
still saves `flash.bin` cleanly and no helper stays running in the background;
the board lock stays held until those helpers finish exiting. While ESP-EMU
runs, the runner also saves a full flash checkpoint (`flash.ckpt`) every 5 wall
seconds via ESP-EMU's `read-region` control command (written to a temporary
file and renamed into place; change the interval with `--checkpoint-seconds` or
`EMU_CHECKPOINT_SECONDS`, or pass `0` to disable). If ESP-EMU itself dies
without a clean exit (`kill -9`, a crash, `wsl --shutdown`, host power loss),
the next start detects the unclean exit, backs up the older `flash.bin` to
`flash.bin.bak`, and restores from `flash.ckpt` so at most the last few seconds
of flash writes are lost. A clean exit leaves `flash.bin` as ESP-EMU saved it.

Add `--fast` to drive using the co-simulation clock. Host HTTP still depends
on wall time, so accelerated runs may need additional time for upload retries.
Use `--timeout 240` for a wall-time limit (a timeout exits with an error).
The firmware's serial output appears with UTC timestamps and is saved.

Select a longer route with `--route routes/town_drive.route` (7,616 m moving
distance). `--route` accepts a WSL/Linux path; a relative path is relative to
the directory where you start the runner. Routes use the format described in
[world/GPS.md](world/GPS.md).

The default state folder is `state/emu-01/`:

| File or folder | Purpose |
|---|---|
| `flash.bin` | Saved flash, including NVS, boot/trip counters and LittleFS |
| `flash.ckpt` | Periodic flash checkpoint; restored after an unclean exit (old image saved as `flash.bin.bak`) |
| `sd.img` | Persistent 256 MiB FAT32 SD card |
| `run.json` | Random local token, server port, display timezone and diagnostics enrollment status |
| `data/` | Local server output: trip GPX/JSON and diagnostics database |
| `viewer/` | Throwaway viewer SQLite database, settings mirror and saved login (when `--viewer` or a viewer check is used) |
| `logs/` | Timestamped console/helper output and ESP-EMU logs |
| `board.json` | Retained board-model state when `--board-sim` is used |
| `world.json` | GPS world UTC and the selected route's original start time |

Run the same command again to keep this state. The first successful diagnostics
snapshot completes enrollment; subsequent builds omit the enrollment defines.
The runner saves this to `run.json` within about a second of the local server
accepting the snapshot, so it holds even if the runner is later killed. An
interrupted first run retains its enrollment settings until that snapshot
arrives. A rebuild updates only the application partition in saved flash;
a changed bootloader or partition layout requires a new state. The build cache
includes copied inputs, generated settings/version and Arduino CLI/core/library
versions. Changing between enrollment and normal firmware requires one rebuild.

GPS world time advances with emulated time while attached, and by elapsed host
time between boots/runs. Resetting the chip re-anchors its zero-based clock
without rewinding world time. A reboot mid-drive continues from the route's
current point. After the route ends, GPS keeps sending parked fixes and `--fast`
keeps holding the clock until shutdown. Restarting a completed route on the
same board therefore starts parked; use `--fresh` or another board name to
drive it again. Selecting different route contents starts that route at the
current world time. Abruptly killing GPS can lose its last second of saved time.

To simulate a drive at a chosen date and timezone — for example, crossing local
New Year's midnight — pass `--start-utc <ISO-8601 with Z>` and `--display-tz
<IANA zone>`:

```bash
python3 esp-emu/run.py --board ny-01 --fresh --yes --fast \
  --route routes/new_year_drive.route \
  --start-utc 2026-01-01T04:57:27Z --display-tz America/New_York --viewer
```

`--start-utc` sets the initial GPS world clock, route start, and (with
`--board-sim`) the fresh PCF8563 clock; it is only allowed on a board without a
saved `world.json` (fresh board or `--fresh`). `--display-tz` defaults to `UTC`,
is validated with Python's `zoneinfo`, is passed to the local ingest and viewer
as `DISPLAY_TZ`, and is remembered in `run.json` for later runs on that board
until changed. The ingest server rejects GPX timestamps more than one day ahead
of its own clock, so New Year simulations use the past New Year
(`2025-12-31` → `2026-01-01` local), which exercises the same code path.

GPS noise is repeatable: the same route gives the same fixes in every run. To try
the same drive with different noise, pass another seed, such as `--gps-seed 1`.
For poor reception on part of a drive, put `sky` lines in the route file; both are
described in [world/GPS.md](world/GPS.md).

After a power-on the GPS needs 2 seconds of open sky for its first fix, or 33 if
it lost its backup supply (`gps backup lose`). `--gps-fix-seconds N` sets another
time for every power-on of the run, for example to see how much of a drive is
missed when fixes come slowly.

To jump an existing board forward in time, as if it had sat powered off,
pass `--advance-to <ISO-8601 with Z>`. Before booting, it moves the GPS world
clock and the board's clock forward by the same amount (never backwards), so a
day's drive can follow the previous evening without emulating the night.
`tools/year_sim.py` uses it between drives.

To start over, add `--fresh`. It asks before deleting this board's flash, SD,
token, logs and server data. `--fresh --yes` skips the question. To keep several
independent runs, use `--board experiment-01`; each has its own state, build
and ports, and boards running at once never pick the same port. The firmware
device ID remains `emu-01` inside each isolated local server. A second process
cannot use the same board state. If another program takes a saved server port,
the runner refuses to start; use another board name or free that port.

Configuration for other installations:

| Setting | Default / use |
|---|---|
| `TRACKER_DIR` / `--tracker-dir` | Sibling `esp32-gps-mileage-tracker` checkout |
| `ARDUINO_CLI` / `--arduino-cli` | `arduino-cli` on `PATH`, or Windows Arduino IDE's bundled CLI in WSL |
| `EMU_BUILD_ROOT` | Build output root (default `build/`); a WSL ext4 path speeds up Linux toolchain builds |
| `ESP_EMU` / `--esp-emu` | `~/esp-emu-1.6.0/esp-emu-1.6.0-x86_64-unknown-linux-gnu/esp-emu` |
| `SERVER_PYTHON` / `--server-python` | `~/venv-mileage/bin/python` with ingest requirements installed |
| `EMU_TOOLS_PYTHON` / `--tools-python` | `~/venv-emu-tools/bin/python` with `ziglang`; used after `CXX`, `g++`, `clang++` |
| `EMU_CHECKPOINT_SECONDS` / `--checkpoint-seconds` | Wall seconds between flash checkpoints (default `5`; `0` disables) |

Pass WSL/Linux paths to Python's options. In PowerShell, `-TrackerDir`
accepts a Windows path and converts it; `-Distro` chooses another WSL
distribution. Environment variables for the WSL programs can be set inside
WSL; `TRACKER_DIR` is also accepted by the PowerShell launcher.

Pass `--no-sd` to `run.py` to boot with no microSD card attached from power-on (trips and diagnostics use internal flash only).

Pass `--sd-free-kib N` with a new or `--fresh` board to start with a nearly full
card: a filler file leaves only N KiB free. The firmware starts no trip below
64 KiB (`E4004`) and ends an open one below 24 KiB (`E4005`).

`--board-sim` starts `esp-emu/board_sim.py`, replacing the fixed I2C register
board. Board commands (`usb`, `power short`/`long`, `boot`, `battery`,
`battery-mv`, `die`, `air`, `rtc`) go to its local control socket, alongside the
runner's fault and reset commands below. The board process stays alive when it
emits `power_off`; the runner saves and stops ESP-EMU, then waits for the
board's `power_on` event after `usb on` or `power short`. On reboot it reuses
the same co-simulation port and saved flash/SD. For accelerated operation, GPS
holds the clock; the board connects as a separate co-simulation client.
The GPS bridge remains one subprocess in the runner's `boot()` function.

## Breaking things on purpose

While the runner is running, type fault commands into the same console as
`reset` and `quit` (type `help` for a one-line reminder). Each command prints
one reply line starting with `ok` or `error`; unknown or malformed commands
print an error and never stop the run.

| Command | What it does | What the firmware should show |
|---|---|---|
| `sd out` / `sd in` | Ejects or re-inserts the board's microSD image (`cs=47`) | Mid-trip `sd out` fails the write (`E4006`), marks SD unavailable (`E4001`), and switches new trips to LittleFS so they still record and upload. After `sd in`, the next reboot remounts SD, clears `E4001`, and repairs any interrupted SD trip |
| `sd reseat [ms]` | Takes the card out and puts it back while the firmware keeps running. The card stays out for `ms` emulated milliseconds (default 20, set at start with `--reseat-hold-ms`; `0` is back-to-back, see below). The reply gives the measured gap, e.g. `{"upper_bound_emu_s": 0.031, "hold_ms": 20, "held_emu_ms": 21, "hold_met": true}` | A write in flight fails (`E4006`) and the card is marked unavailable (`E4001`); trips go to LittleFS. The firmware only uses the card again after a reboot |
| `sd guard` | Reports what the boot-sector guard did since it was last asked, then forgets it: `{"events": []}` when sector 0 was never touched | Nothing: this is an emulator check, not a firmware behaviour |
| `wifi off` / `wifi on` | With `--gdb-wifi`, hides or restores the emulated home AP (`emu-wifi`) immediately in the same boot; by default, switches `--wifi-ssid` on the next ESP-EMU restart | While off, finished trips stay queued (`home WiFi not found "emu-wifi"`) and each miss increments `E5001`. With `--gdb-wifi`, `wifi on` lets the next scan in the same boot upload queued trips and report the `5001` miss count |
| `server down` / `server up` | Stops or restarts the throwaway local ingest server on `127.0.0.1` | Uploads fail (`HTTP -1`, `E5003`) and stay queued; after `server up`, retries succeed with `HTTP 200` and clear `E5003` |
| `server token wrong` / `server token right` | Restarts the local server with a mismatched throwaway token or restores the board's token (the firmware keeps its own) | Uploads fail with `HTTP 401` (`E5004`); after `server token right`, retries upload with `HTTP 200` and clear `E5004`. Diagnostics `/v1/device-events` keeps a 60-minute backoff after a 401 until that time elapses or a `reset` clears it |
| `server error on` / `server error off` | Makes the local server return `HTTP 503` for uploads and diagnostics (`/health` stays `200`), then restores normal replies | Uploads fail with `HTTP 503` (`E5008`) and stay queued; `server error off` lets retries succeed with `HTTP 200`. With `server token wrong` also set, the 503 wins |
| `server delay <seconds>` / `server delay off` | Restarts the local server with a 0..30 wall-second delay after processing `/upload`; health and diagnostics replies have no added delay. The setting survives server down/up and token/error changes | Extends the firmware reply wait (fast-mode firmware time advances faster than wall time); use the upload log's `reply` duration to compare with its timeout |
| `gps status` | Reports elapsed route time, route duration, distance, `world_utc` and the reception in effect (`sky`) from the GPS model | A read-only control reply, useful for scenario UTC references |
| `gps sky on` / `off` / `weak` / `worst` / `urban` / `route` | Overrides the route's own reception (its `sky` lines, or a clear sky if it has none) until `gps sky route` hands control back. Switches GPS sky visibility while keeping the antenna healthy (`urban` gives 6-9 m position / 0.6-0.9 m/s speed accuracy and mild noise, passing the in-trip gate but failing the start gate): clear sky (`on`), complete fix loss (`off`), or seeded degraded-sky multipath under concrete (`weak` = typical garage where >90% of fixes fail the in-trip trust gate; `worst` = worst-plausible garage where a fraction pass with speed jitter sometimes exceeding 2 mph) | `off` prevents trips from starting (`E3002` after 2 minutes idle) or ends an active trip after 5 minutes without a fix (`E3005`, `"No GPS fix for 5 min during trip -- finalizing."`). `weak` and `worst` keep valid 3D fixes with correlated 4–15 m position walk, elevated `hAcc`/`sAcc` and speed jitter to exercise the firmware's NAV-PVT trust gate and 5-minute cooldown |
| `gps antenna off` / `gps antenna on` | Simulates an unplugged GPS antenna (high AGC and weak satellite signals) | After the firmware's 2-minute check window, raises `E3009` (`GPS_ANTENNA_SUSPECT`); `gps antenna on` clears it on the next RF check |
| `gps ack off` / `gps ack on` | Stops or restores `UBX-CFG-VALSET` replies from the GPS receiver | Applies at the next boot or reset: five retries time out (`E3004`, `"GPS not configured after 5 attempts"`), and after a `power cut` the firmware falls back to RMC speed |
| `gps backup lose` | Takes away the GPS receiver's backup supply, as when the battery is disconnected too. Works with the chip running or off, and lasts across power cuts until the receiver gets a fix | At the next GPS power-on (`power cut`) the receiver makes a cold start: it outputs no UTC until its first fix, and that fix needs about 33 seconds of open sky instead of 2. With `gps sky off` the firmware can't set its clock, raising `E3006` after 2 minutes |
| `reset` | Sends ESP-EMU `reset --soft` inside the running emulator process | Software reset; RAM clears while the external GPS keeps its settings |
| `power cut` | Stops ESP-EMU abruptly without the firmware's clean shutdown, resets the simulated PMU/OLED (`--board-sim`), and boots again as from power-on | Cold boot (`rst:0x1 (POWERON)`, `power-off source 0x00`). Mid-trip cuts leave the open GPX unclosed so the next boot repairs it (`fsck: repaired ...`, `E4010`) and uploads it without losing earlier trips |
| `power cut hold` / `power resume` | Same abrupt cut as `power cut`, but leaves ESP-EMU stopped until `power resume` so offline tools can inspect `sd.img` while the chip is off | Same cold boot on `power resume` |

SD presence, WiFi state and GPS fault settings stay active across reboots inside
the same runner session.

**Limits of emulated faults:**

- **Degraded sky (`weak` / `worst`) models a MAX-M10S under concrete.** Both modes
  keep a valid 3D fix (`antStatus=OK`, moderate AGC so `E3009` does not fire) while
  applying a deterministic, seeded correlated AR(1) random walk, fluctuating `hAcc`/`sAcc`,
  and parked speed jitter. `weak` models a deep concrete deck (5 SVs, ~18 m typical `hAcc`,
  ~1.65 m/s typical `sAcc`, ~5% of fixes passing the in-trip 10 m / 1.0 m/s gate); `worst`
  models a partial-sky garage deck or ramp with strong multipath reflections (7 SVs,
  ~11.5 m typical `hAcc`, ~1.15 m/s typical `sAcc`, ~27% passing the in-trip gate and
  occasional speed bursts over 2 mph; these figures vary a little with `--gps-seed`). Real concrete structures vary widely, so bench and
  garage checks on hardware remain the final word.
- **Same-boot WiFi switching is opt-in (`--gdb-wifi`).** ESP-EMU v1.6.0 has no
  runtime AP switch, so by default `wifi off` and `wifi on` change `--wifi-ssid`
  on the next ESP-EMU restart (`power cut` or a PMU `power long` / `power short`
  cycle), which resets the RAM-only `5001` (`HOME_AP_ABSENT`) counter. Pass
  `--gdb-wifi` to switch WiFi immediately in the same boot and across soft
  resets: `esp-emu/gdb_wifi.py` attaches to ESP-EMU's GDB stub, sets a
  breakpoint on Arduino's `WiFiScanClass::SSID()` using addresses read from the
  build's ELF, and zeroes `WiFiScanClass::_scanCount` on each scan while off so
  the firmware sees no matching AP until `wifi on` removes the breakpoint.
  The `5001` count includes scans the firmware makes only to send diagnostics,
  which print nothing, so it can be higher than the number of
  `home WiFi not found` lines. If an Arduino core update renames those symbols,
  the runner warns and falls back to the next-boot SSID switch without opening
  the debugger port.

  The flag is opt-in because ESP-EMU v1.6.0 opens its debugger port on all
  network interfaces and can't be told to use loopback only. With WSL's default
  NAT networking only this PC can reach it; with mirrored networking, other
  machines on your network may too. The exposure is small: the port serves one
  debugger at a time and the runner takes that slot about a second after each
  start, and ESP-EMU offers no host-file or monitor commands over it, so a
  connection reaches only the emulated chip's memory. Still, don't use the flag
  on a network you don't trust.
- **Power cuts keep completed writes, not torn sectors.** ESP-EMU writes SD
  sectors live to `sd.img`, but keeps flash writes (NVS and LittleFS) in memory
  and flushes `flash.bin` only on clean `SIGINT` exit. `power cut` therefore
  halts the chip immediately via `SIGINT` (the firmware gets no shutdown
  warning) so every write already finished before the cut is preserved; it
  cannot simulate a half-written flash page or torn SD sector. On a forced kill
  of ESP-EMU, recovery uses the latest periodic `flash.ckpt` instead (losing at
  most the last checkpoint interval of flash writes, while SD writes up to the
  kill remain); a checkpoint taken while the firmware is mid-write acts like a
  real power cut at that moment, which NVS and LittleFS are built to survive.
- **A power cut leaves the clock running.** The simulated PCF8563 keeps its
  time through `power cut`, as if its backup supply held, so the firmware
  boots with a valid clock. A real cut of all power (battery disconnected and
  USB gone) may stop the clock too. To model that, type `rtc lose-backup`
  before `power cut`: the firmware then boots with an invalid clock and waits
  for GPS or network time. The GPS receiver also keeps UTC through a cut by
  default, so it sends time before its first fix; add `gps backup lose` to
  take that away as well.

### Bench builds

The tracker sketch has compile-time bench switches that make the firmware hang
on purpose, so its watchdogs can be tested (tracker `firmware/README.md`,
"Watchdog bench check"). Normal builds leave them out. Pass `--define NAME` to
compile one into this run's build. Repeat it for several, and write
`NAME=NUMBER` for a value:

```bash
python3 esp-emu/run.py --board hang-01 --fresh --yes --board-sim --fast \
  --define WATCHDOG_BENCH_STARTUP_HANG
```

Names may only use capital letters, digits and underscores, plus an optional
`=<number>`, so nothing else reaches the compiler. The defines are part of the
build cache key, so a later run without them rebuilds a normal image. A bench
build keeps hanging on every power-on, so finish with a run that leaves the
define out.

- `WATCHDOG_BENCH_STARTUP_HANG` blocks the card mount until the 120-second
  startup watchdog resets the chip (about 5 s of wall time with `--fast`).
  After two hangs, the third boot prints
  `STARTUP WATCHDOG: skipping card until next power-on`, records trips to
  internal flash and reports `E4001`. A `reset` keeps the card skipped. Quit
  and run again without the define (a cold power-on) to get the card back.
- `WATCHDOG_BENCH_HANG` blocks the main loop after startup. The 60-second
  loop watchdog resets the chip, and that boot reports `E1003` and carries on.

The SD power-cut bench (`SD_BENCH_POWER_CUT`) isn't supported yet. It needs a
`SDBENCH.OK` marker file on the card, and its mode 2 also needs a linker
option that `--define` can't pass.

## Web page

Add `--web` (or `--web <port>`) to serve a local control page alongside the
console, bound only to `127.0.0.1`. Omitting the port or passing `--web 0` picks
a free port and prints the URL:

```bash
python3 esp-emu/run.py --board-sim --fast --gdb-wifi --web
```

From PowerShell on Windows, `emu.ps1` forwards `--web` into WSL and WSL2
forwards `localhost:<port>` to your Windows browser automatically:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\emu.ps1 --board-sim --fast --gdb-wifi --web
```

The page works offline with no external assets and shares the same command path
as the console, so typed and clicked changes stay in sync:

- **OLED & board buttons:** live pixelated 128x64 display, **POWER short** /
  **long**, and **BOOT (hold)** (press-and-hold or **Latch BOOT** while tapping
  **POWER short** to toggle debug mode). These controls are disabled when
  `--board-sim` is off.
- **Switches & power actions:** USB power, SD card, home WiFi (shows whether
  the switch applies immediately via `--gdb-wifi` or at the next restart),
  local server up/down, wrong token (401), server error (503), GPS sky, GPS
  antenna, GPS ACK, plus **Reset**, **Power cut**, and **Quit & save**.
- **Route progress & logs:** route name, driving/parked/finished state, elapsed
  and planned time/distance, live filterable stream log (`serial`, `control`,
  `runner`, `gps`, `server`, `board`) with auto-scroll that pauses when you
  scroll up, recent command replies, and a command bar.

### Regular and debug modes

The same web page shows either firmware display mode. In **regular mode**, the
OLED shows the normal status display:

![Emulator web page in regular mode, showing the trip OLED, board buttons, switches and route progress](docs/screenshots/regular-mode.png)

In **debug mode**, the OLED shows detailed GPS, power and system readings:

![Emulator web page in debug mode, showing diagnostic readings on the OLED alongside the same controls](docs/screenshots/debug-mode.png)

To switch modes, select **Latch BOOT**, click **POWER short**, then clear
**Latch BOOT**. Repeat the sequence to switch back.

After **Quit & save** (or Ctrl+C in the terminal) the page shows "Stopped" and
disables its controls; the log and its filters stay readable until you close
the tab.

## Viewer

Add `--viewer` (or `--viewer <port>`) to run a throwaway copy of the tracker's
`server/mileage-viewer` alongside the local ingest, bound only to `127.0.0.1`:

```bash
python3 esp-emu/run.py --board-sim --fast --display-tz America/New_York --viewer
```

The runner reads the tracker's viewer code without modifying it, points
`INGEST_DATA_ROOT` at `state/<board>/data/`, keeps the viewer's SQLite database
and settings mirror inside `state/<board>/viewer/`, sets `MAP_TILE_URL=none`
(no third-party map tiles) with no geocoder, and uses the board's remembered
`display_tz`. On startup it prints the `127.0.0.1` URL and generated throwaway
admin login once, saves them in gitignored `state/<board>/viewer/login.json`,
and stops the viewer cleanly when the run ends (including on Ctrl+C or
`SIGTERM`).

## Scenarios

`esp-emu/scenario.py` runs scripted situations from TOML files in
`scenarios/`: a normal drive, a card pulled mid-trip, the server down, a wrong
token, a receiver without NAV-PVT, USB pulled with a trip open, the two
watchdog bench hangs, four New Year's midnight drives across timezones, and an
all-day drive that splits at 8 MiB. Each starts a fresh board, types the same
console commands you would, waits for log lines, then checks the stored trips,
viewer exports/year review, diagnostics, SD image and OLED. It prints `PASS` or
`FAIL` with the failing step:

```bash
python3 esp-emu/scenario.py --all          # the fast ones, about 2 minutes each
python3 esp-emu/scenario.py --all --slow   # adds the ~3-hour 8 MiB split drive
python3 esp-emu/scenario.py --all --jobs 6 # six at once; see the note below
```

`--jobs N` runs up to N scenarios at once and is much quicker on a PC with many
cores. Firmware builds wait for each other, one at a time for every 8 CPU
threads. Results print in the usual order, with a summary at the end.

Each scenario keeps a core or two busy, `--fast` slows down when the PC is
overloaded, and server replies always take real time. Too many jobs can
therefore make a wait time out in a scenario that has nothing wrong with it.
Start with a quarter of your PC's threads, and rerun a surprising failure alone
before you trust it.

The format and every check are described in [scenarios/README.md](scenarios/README.md).

For local browser safety, the server binds `127.0.0.1` only, rejects requests
whose `Host` is not `127.0.0.1:<port>` or `localhost:<port>`, serves only the
page assets and `oled.png` with strict CSP and frame/sniff headers, and
requires a per-run token header plus `Content-Type: application/json` for
`POST /command`.

## A year of driving

`tools/year_sim.py` drives one board through a year of use: six days a week,
about 50 miles on each work day and about 20 on the sixth day, with Sundays
off. It is a long-running check that trips, uploads, counters and storage keep
working as they pile up.

- **Work days** follow the same commute: about 21.6 miles each way, with
  residential streets, an arterial road with traffic lights and 14 miles of
  highway. Each day picks its own departure times, light stops, highway speed
  and the odd slow stretch. On most days there is also a lunch run and/or an
  errand stop on the way home, bringing the average to the work-day target.
- **The short day** (Saturday by default) is one or two errands from home and
  back.
- **Ignition is USB power**, as in a car: the board boots as the car starts,
  the trip ends ten seconds after the ignition goes off, the firmware uploads
  it and then powers itself off after its ten-minute battery idle. Parks
  longer than that (the working day, errand stops, overnight) aren't emulated
  minute by minute: once the board is off, the next drive starts with
  `run.py --advance-to`.

Every day starts and ends at home, from one whole-degree origin. Each day's
plan depends only on `--seed` and the date, so a stopped run carries on from
the next unfinished day when you run the same command again. Make the file
`work/year/<board>/stop` to stop cleanly between days (for a parallel run, the
parent board's folder stops every board).

If the PC loses power while a day is being saved, the next run leaves that day
out and counts it as skipped. It can't be driven again, because the board's clock
only moves forward. Its trips stay in the board's server data.

```bash
python3 tools/year_sim.py --plan-only                      # print the year's plan; no emulator
python3 tools/year_sim.py --board year-01 --fresh --days 2 # first two days on a new board
python3 tools/year_sim.py --board year-01                  # carry on to the end of the year
python3 tools/year_sim.py --board year-01 --report         # totals so far
```

The defaults are calendar year 2025 in `America/Chicago`; `--start`, `--end`,
`--display-tz`, `--workday-miles`, `--short-day-miles`, `--short-day` and
`--rest-day` change them. The year must be in the past, because the local
ingest rejects trips dated ahead of its own clock. A full year is about 313
driving days, 975 trips and 14,000 miles.

On one board that takes about three days of wall time, nearly all of it
driving at the `--fast` speed of about 7x. Two options make it quicker:

- `--parallel N` splits the dates into N back-to-back ranges and runs each on
  its own board, `<board>-01` to `<board>-NN`, at the same time, then merges
  the totals into `work/year/<board>/summary.json`. Each board then holds only
  its own weeks, so this checks a year of driving but not a year of build-up
  on one device. One board uses about 1.4 CPU cores and each runs slower as
  more share the machine: 12 boards on a 24-thread PC finish a year in about
  6 hours at about 4x each. `--stagger` spaces the starts so the firmware
  builds don't all compile at once.
- `--park-off button` presses POWER long once each trip has uploaded, instead
  of waiting for the firmware's ten-minute battery idle power-off. Both take
  the firmware's normal shutdown path; the idle wait adds about 90 wall
  seconds per trip.

```bash
python3 tools/year_sim.py --board year --parallel 12 --park-off button --fresh
python3 tools/year_sim.py --board year --parallel 12 --report   # merged totals so far
```

Results go to `work/year/<board>/`: `days.jsonl` has one line per day (planned,
firmware and server miles, trips started, finalized and uploaded, event codes
printed on the serial port, firmware error lines and anything unexpected),
`summary.json` the totals by month and day type, and `routes/` each day's
generated route. The board itself is an ordinary `state/<board>/`, so
`run.py --board year-01 --viewer` shows the year in the throwaway viewer
afterwards.

The totals also list the warnings and errors the board sent to the local server,
such as `E3008` when the real-time clock has lost its time. The firmware prints
very few of these codes on the serial port, so the report reads them from the
server's database, `state/<board>/data/diagnostics/events.db` (one for each
board of a parallel run): how often each was raised, repeated or cleared, in how
many boots, and whether it is still active. The tracker repo's
`server/common/diagnostics/catalog.json` lists every code.

"Diagnostic warnings: none" means that database was read and holds no warning. If
it is missing, empty, unreadable or damaged, the report says "NOT CHECKED" and
why, and still lists any warnings it could read. A "Not yet checked" line is
normal for a board stopped soon after it started: the firmware hadn't reached
those checks when it last reported.

`--report` reads the database too, so it also shows the warnings of runs made
before the report included them. Firmware error lines are counted while a day is
driven, so an older run's count doesn't change.

A parallel report also adds days that `<board>` drove on its own. Starting the
parallel run with `--fresh` leaves out the days it drove before that.

## Mileage accuracy by trip

`tools/mileage_accuracy.py` checks what `tools/year_sim.py` saves, including
the completed days of a run still in progress. It reads `work/year/<board>/`
(settings, day records and generated routes) and the matching
`state/<board>/` logs and ingest data. No board or running emulator is
needed, and `--root` reads them from another checkout.

```bash
python3 tools/mileage_accuracy.py --board year       # follow parallel.json
python3 tools/mileage_accuracy.py --board year-01    # one board
python3 tools/mileage_accuracy.py --root ../other-checkout --board year
```

The tool opens a temporary copy of each board's completed trips in the real
viewer using its local Flask test client. It uses the same `--tracker-dir`
and `--server-python` defaults as the runner. Use `--no-viewer` to skip
that check and leave the export columns empty. No viewer account, settings
or annotations are changed on the board.

Results go under `work/accuracy/<board>/` in the checkout running the tool.
Rerun it to refresh the two files.

- **trips.csv** compares each drive's route length with the firmware finalization
  line (rounded to hundredths of a mile), ingest summary and viewer CSV. Signed
  errors are measured minus route, so a negative value means an undercount.
  `max_gap_s` is the longest interval between successive timed GPX points.
- **summary.json** gives counts, signed total error, mean, median, 95th
  percentile (nearest rank) and worst absolute error in miles. Each source
  shows its own sample size and route total for comparable drives. The
  firmware and server measure distance separately.

The reference is the route actually sent to the simulated GPS, including
turns. Labelled parks separate drives. Traffic lights stay within a drive.
The tool uses the simulated clock in the logs and the trip start times to
match uploads, so a missing trip doesn't shift later comparisons. Multiple
recordings in one drive appear as candidates beside an ambiguous drive.
They count toward extra recordings and stay out of the mileage statistics.
The report covers completed local driving days only. It cannot measure
real-world GPS accuracy.

Exit status is 0 for a complete reconciliation, 1 for missing or extra
trips or a row with issues, and 2 if the report could not be built.
The tool reports mileage errors and track gaps without imposing a tolerance.

## A year of awkward days

`tools/fault_year.py` drives the days that go wrong: across midnight, month ends
and clock changes, through tunnels, garages and city streets with poor GPS
reception, during server outages, and with the car coming back just as the board
powers itself off. It found several bugs that ordinary days never showed, so run it
again to check their fixes.

The 102 drives, about 690 miles, are split into eight groups:

| Group | What goes wrong |
|---|---|
| `midnight` | New Year, month and quarter ends, both clock changes, a long drive across midnight |
| `gps-a`, `gps-b` | No, weak, very weak or urban reception at the start, in the middle or at the end of a drive; a GPS that lost its backup supply |
| `server` | Server down for one or several drives, 503 and 401 replies, replies that come too late |
| `idle` | Fuel stops, short power dips, and the ignition coming back around the ten-minute idle power-off |
| `mix-1` to `mix-3` | Random times of day, GPS problems and server problems together |

```bash
python3 tools/fault_year.py --plan-only                  # print every drive; no emulator
python3 tools/fault_year.py --fresh                      # all eight groups at once
python3 tools/fault_year.py --group gps-a --fresh        # one group; repeat --group for more
python3 tools/fault_review.py                            # compare the drives with what was recorded
```

Each group runs on its own board, `<board>-<group>` (`--board` is `faults` by
default), so all eight at once need about 12 CPU threads. The drives are the same
every time. Poor reception is written into the generated routes as `sky` lines
([world/GPS.md](world/GPS.md)), so it comes at the same point of the drive each run;
the ignition and the server are switched by timed console commands, a second or two
either way. Run the same command again without `--fresh` to carry on after a stop. Creating
`work/year/<board>/stop` stops all the groups between days, and `work/year/<board>-<group>/stop`
only that one; remove the file before you carry on.

The dates are in 2026, and the clock changes are the ones in the United States.
`--tracker-dir` picks the tracker checkout, so you can compare a fix with the version
before it: use a different `--board` name for each.

`tools/fault_review.py` lines up every drive with the trips on the server and the
miles in the viewer, and marks a drive with `<<<<` if it has no trip, more than one,
or miles that are off by 0.05 or more. For each drive it also shows:

- the miles driven before the recording started and after it ended
- every gap in the track, with the road miles driven during it
- uploads, failed tries, and how long after ignition off the board powered itself off

After the drives come planned days that were skipped or not driven yet, trips that
belong to no drive, duplicates, and the warnings the board sent to the server. Groups
without results are named at the end; use `--group` to review only the ones you ran. Some drives lose miles for a good reason: nothing can be
recorded without a GPS fix. The review only shows what is missing, so read the note on
the drive before you call it a bug. Use `--no-viewer` to skip the viewer. Exit status is
0 when nothing is marked, 1 when something is, and 2 when the results can't be read.

## Power-cut soak

`tools/power_cut_soak.py` runs repeated seeded power-cut and reboot cycles on
one or more `soak-*` boards (`--board-sim --fast`), checking the SD image with
`tools/fatcheck.py` after every cut while ESP-EMU is held stopped (`power cut
hold` / `power resume`) and watching the next boot's serial log and local
`events.db` for `E4011`, `E4008`, `E4006`, `E4007` and crashes (`Guru
Meditation` / `Backtrace:`).

**What it can and can't find:**

- **Can find:** firmware, FatFs or driver write-ordering bugs, or a write to the
  wrong SD sector, across hundreds of cuts while driving (`a`), uploading and
  deleting (`b`), acknowledging diagnostics (`c`), early in boot (`d`), during
  clean idle power-off (`e`), racing USB return or a cut against shutdown (`f`),
  and during/after an ingest outage (`g`).
  Type `h` (about 1 cycle in 10 by default) cuts 1-30 emulated minutes into a trip, sampled logarithmically,
  including targets just before/after 1 Hz point commits. `gps status` verifies
  elapsed emulated time rather than assuming a fixed acceleration rate. At
  normal 1 Hz logging, 30 minutes does not reach the 8 MiB GPX size split.
- **Can't rule out:** card-internal damage, controller firmware bugs, or torn
  sector writes. Because ESP-EMU commits every completed SD sector write and
  never tears a sector, a clean soak does not prove a physical microSD card
  survives real power loss.

Run a soak from WSL or Linux (with `TRACKER_DIR` set if not a sibling checkout):

```bash
python3 tools/power_cut_soak.py --cycles 300 --boards 3 --seed 1
python3 tools/power_cut_soak.py --cycles 50 --board soak-01 --weights a=25,b=20,c=25,d=20,f=10
python3 tools/fatcheck.py state/soak-01/sd.img            # standalone offline FAT32 check
python3 tools/power_cut_soak.py --cycles 20 --boards 2 --only-type h
```

To replay a failing run or an individual cycle seed:

```bash
python3 tools/power_cut_soak.py --board soak-replay --seed <worker_seed> --cycles <cycle>
python3 tools/power_cut_soak.py --board soak-replay --cycle-seed <cycle_seed> --only-type <type>
```

Every run writes a JSON summary to `state/soak-summary-<timestamp>.json` (or
`--summary-json`), keeping board state and logs under `state/soak-*`. If the
checker reports `damaged` or the firmware reports `E4011` or a crash, that
board stops immediately and copies `sd.img`, the pre-cycle `sd_prev.img`, logs,
`events.db`, serial tail, and FAT0/FAT1 sector 0 hex dumps into
`state/soak-failures/<timestamp>_<board>_c<cycle>_s<seed>/`.

For multi-run campaigns, `--records-jsonl <path>` appends each completed
cycle, while `--arm`, `--firmware` and `--run-id` label its provenance.
Records include the incident signature (`signature_782` in `fatcheck.py`),
short FAT findings, and watched diagnostic codes from an explicit recovery
boot after each injected event. This recovery boot is held stopped again
before the next cycle; that additional cut is part of the harness setup.
`--failure-root <path>` keeps failure bundles outside the repository, with
full images limited to 20 bundles; later bundles retain reports and logs.
An E4008 also preserves a bundle. Harness errors stop that board and appear
separately from firmware crashes. The default a-g weights remain unchanged;
include `h=8` in `--weights` to add late-trip cuts to a mixed run.
`--stagger-start` starts one board at a time while Linux load is below 23;
create `state/<board>/.soak-stop` to stop that board between cycles.
Use `--start-load-limit 0` to keep serial startup without the load wait.
For a clean rollover, `--resume --cycle-offsets <json>` accepts completed
cycle counts by board, preserving each worker's seed sequence and cycle numbers.
Shutdown-race cycles wait two measured emulated seconds after USB removal
before the long-press IRQ, so the VBUS interrupt batch can finish first.
Set `EMU_BUILD_ROOT` to a WSL ext4 directory to store firmware build objects
there when using Linux `ARDUINO_CLI`. Board state stays under `state/`.

Use `--only-type s` for mounted-card removal and reinsertion. It chooses a
GPX append, upload/delete, diagnostics acknowledgment, boot mount window, or
shutdown seal, then one of five seeded variants: keep running, soft reset,
power cut after reinsertion, power cut while absent and insert while off, or
a quick reseat. The requested absence is 0–30 emulated seconds for variants
i–iv; a reseat ejects, holds the card out for `--reseat-hold-ms` emulated
milliseconds (default 20) and inserts it again, with a conservative GPS-clock
bracket around the whole swap. `gps status` measures model elapsed time.
Control latency can extend the interval, so inspect `injection` in the record
(`reseat_upper_bound_emu_s`, `reseat_held_emu_ms`, `reseat_hold_met`)
before treating a reseat as achieved within one second. A PMU shutdown during
absence is recorded separately. A recovery boot and acknowledgment are checked
before the cycle record is appended.

For a campaign, pass `--arm C --firmware v1.07 --run-id <run>` together with
`--records-jsonl <results>/records.jsonl --summary-json <results>/summary-<run>.json
--failure-root <results>/failures`. Records append after each cycle, including
driver failures. Failure bundles contain at most 20 full image pairs per
failure directory; later bundles retain the report, FAT sector dumps and serial
tail. Each record includes FAT-sector differences and `signature_782()` results:
the fraction of zero sectors before the data area, invalid matching FAT heads,
ack CRC checks with original and restored headers, and the `/diag` listing.
These observations describe the emulator's completed sector writes. They do
not model connector bounce, torn writes or card controller power-loss behavior.
`--serial-builds` is another name for `--stagger-start`.
`--objects-from build/<finished-board>/objects` copies only Arduino intermediate
objects; each board still performs its own normal build and cache validation
with its own throwaway settings. Firmware binaries and cache keys are not copied.

Replay aids for type `s`: `--force-phase`, `--force-variant` and `--force-offsets a,b,...`
pin the plan (offsets cycle by cycle number); `--reseat-on-write n,m,...` makes a
variant `v` reseat come right after that many card writes follow the phase trigger;
`--quick` skips the recovery boot and E4008 follow-ups. For a per-write log of the
card image, pass `--esp-emu` a wrapper that runs ESP-EMU under
`strace -D -f --seccomp-bpf -ttt -e trace=lseek,write -P <sd.img> -A -o <board>/sd-writes.tr`.
`tools/sdtrace.py` then adds `injection.card_trace` to each record (writes just
before and after the reseat) and any write below the first FAT sector other than
FSInfo (sector 1 or 7) saves a failure bundle, unless the card-swap guard below
explains it.

### Card swaps and the boot sector

ESP-EMU's card model has a bug that only a swap exposes. If the card is swapped
between the firmware's write command and its data block, the data block reaches
the newly inserted card, which is uninitialised and has no write pending. That
card writes 512 zero bytes to sector 0, the boot sector, and the next mount sees
an invalid boot sector (`E4011`, or `damaged` in the FAT check). A real card
ignores a data block it never asked for, and the firmware never writes sector 0,
so this is not firmware damage. The window is a fraction of a millisecond
inside a write of a few milliseconds, so a random reseat rarely hits it and a
reseat timed to follow a card write (`--reseat-on-write`) hits it often.

Two layers keep it out of results:

- `sd reseat` holds the card out for 20 emulated milliseconds, long enough for
  the in-flight data block to go to an empty bus.
- A guard copies sector 0 just before every card insertion and watches it for
  three seconds. If it turns into 512 zero bytes, the guard writes the copy back
  and prints an `EMULATOR ARTIFACT` line. Any other change to sector 0 is
  reported as a `WARNING` and left alone. The soak driver asks with `sd guard` at
  the end of each swap, records `injection.emulator_artifact`, counts it under
  "Emulator artifacts" in the summary, and does not stop the board for it.

Pass `--reseat-hold-ms 0` to the runner or the soak driver to get the old
back-to-back swap, for example to reproduce the bug or to check the guard.
The guard cannot undo a read of the zeroed sector that happens in the first few
milliseconds after the insertion; none was seen.

To tell an emulator write from a firmware write, `tools/sdwire/` holds a
diagnostic build kit: a patched SD library that prints every write the
firmware's driver issues, and a script that compares those lines with the image
writes in the strace log. See `tools/sdwire/README.md`. Builds made with it are for the
emulator only and must never be flashed to a board.

### Reset campaign

Run a soft-reset campaign against an explicitly selected tracker checkout. The
firmware label in the output should match that checkout. Keep each run ID unique.

```bash
python3 tools/power_cut_soak.py --reset-mode soft --firmware v1.07 \
  --tracker-dir "$TRACKER_DIR" --board-prefix c782b- --boards 2 --cycles 100 \
  --seed 42 --run-id soft-42 --results-dir "$RESULTS" \
  --summary-json "$RESULTS/summary-soft-42.json"
```

`--reset-mode wdt710` repeats two startup watchdog resets, a loop watchdog
reset, a normal boot with a diagnostics ack, a trip upload, a long-press
shutdown and a cut on the same card. `mixed` follows each seven-step sequence
with 63 soft-reset cycles. These runs prebuild the tracker's two stock bench
variants and install their application partitions while the chip is off.
Normal soft-reset cycles use a cold power-on to establish the target phase,
then send the runner's chip-only `reset`. The trigger line and seeded offset
identify a timing window around each operation.

`--reset-mode updel` waits for the firmware to upload a trip and delete it from
the card, then cuts power or soft-resets up to three seconds after the
delete. `updel-wdt` does the same with a real watchdog reset while a paced
upload reply is still arriving. Both compare card sectors 0, 1 and 6 with the
image from before the cycle (only the FSInfo counters may change) and record
which GPX files grew after the delete.

The driver holds the ESP-EMU process for stable FAT inspection, preserving
chip and card state across the two consecutive watchdog resets. Every
completed attempt appends to `records.jsonl`. An `incomplete` attempt includes
its error. A missed long press can proceed to the next cold boot. Other
incomplete attempts stop that board. The signature fields independently describe
zero sectors, invalid mirrored FAT headers, the ack-record CRC and the
directory entry. A mostly empty healthy card can have a zero fraction near one.
## Card failure campaign

The soak above only cuts power. Real cards can also lose or garble data inside
themselves. `tools/card_fault_campaign.py` imitates that by editing the card
image while the emulated chip is off, then boots the board a few more times and
records what the firmware does and which sectors it changes.

- **Failures** (applied to what the previous cycle wrote): `torn`, `dropped`,
  `au_revert`, `au_erase` (allocation unit), `remapped`, and `fat_wipe_782`
  (both FAT copies read back as zero).
- **Starting states** aimed at one code path: `fat_first_sector_ack`,
  `ack_corrupt`, `diag_dir_zero`, `diag_missing`, `fat_wipe_diag_zero`,
  `ack_alias_fat0`, `ack_alias_used_card`, and `ack_alias_high` / `_all` / `_zero` /
  `_far`, which first MOVE the queued trips (and, for the variants, the ack and
  segment files) to other clusters so a later FAT update touches other words of the
  aliased sector (a test edit, recorded under `relocated`).
- `--script delete,ack_delete,alloc_delete` makes boot 1 of each sequence upload
  and delete the queued trips (after a new trip, or an ack write, first) and switch
  off cleanly; records then carry `sector0` (record CRC and tail in both FAT
  copies) and `fat0_history` (every write to either copy's first sector, with the
  changed words and the writes just before it). `--layout 4k` uses 4 KiB clusters
  in a 512 MiB image so a short trip fits one cluster.

The card uses the layout of the tracker's own 32 GB card (1,170 reserved
sectors, two 7,607-sector FATs, data at 8 MiB), in a 256 MiB image.

```bash
python3 tools/card_fault_campaign.py --firmware v1.14 --run-id demo --cycles 11 \
  --tracker-dir "$TRACKER_DIR" --output state/cardfail \
  --models torn,dropped,fat_first_sector_ack --followups 3
python3 tools/card_fault_campaign.py --output state/cardfail --summarize state/cardfail/records-demo.jsonl
```

`records-<run-id>.jsonl` has one line per boot. Sectors the test wrote are in
`injected_changed_sectors`; only `firmware_changed_sectors` and the flags in
`signature` describe the firmware. With `--strace <strace binary>`, every card
write is also checked in order (`trace_fat_nonfat`: non-FAT data written into
the FAT area). Emulated failures say how the firmware copes with a failed card,
not how often real cards fail that way.

## Stop-and-go mileage comparison

Use `tools/traffic_campaign.py` to compare the trip logger in two tracker
checkouts while ESP-EMU is busy. Run from this repository in Linux or WSL
with a C++20 compiler and the same TinyGPSPlus library as the GPS tests.
Both checkouts need the Stage 4 sketch and the tracker's GPS host tests.

```bash
export TINYGPS_DIR="$HOME/Documents/Arduino/libraries/TinyGPSPlus/src"
python3 tools/traffic_campaign.py --base ../tracker-base --candidate ../tracker-candidate
```

The tool stages each sketch in a temporary directory using example settings,
then checks the version reported by each compiled program. It feeds the
simulated receiver's bytes through TinyGPSPlus and the sketch's real loop
using the tracker's host test stubs. Storage is in memory. Both sets of
recordings go through the base checkout's GPX parser and mileage calculation.
This checks trip logic without an ESP32 binary, uploads, viewer or real board.

Each of 24 routes starts with an 800 m drive and a stop. The rest covers
queues, turns, short moves, crawling at 1–5 mph and waits around the five-minute
timeout. Each runs in clear, urban and worst sky. Reception changes during
the stop and returns to clear at the end of the route. Four departure times
spaced 250 ms apart vary where the once-per-second GPS samples land. These
test sensitivity to sampling time. They cannot estimate how often this happens on the road.

Find the generated routes, `comparison.csv` and `summary.json` under
`work/traffic/`. Each row compares the same drive on both builds.
`firmware_m` uses the internal counter at finalization. `server_m` sums
the server's rounded mileage across all recorded pieces, converted to meters.
`error_m` is that distance minus the route length. A positive
`absolute_error_change_m` means the candidate was farther from the route
length. Check trip counts separately. Gaps are measured within recordings.
The command reports differences without imposing a pass threshold.

To follow up in ESP-EMU, run the three short scenarios against each checkout
in turn. They check the stored distance after an actual local upload.

```bash
python3 esp-emu/scenario.py --tracker-dir ../tracker-candidate scenarios/traffic_*.toml
```

### A mixed month

`tools/mixed_month.py` uses the same host harness and build for a longer,
more ordinary test: a synthetic 30-day month of 98 sessions. It has weekday
commutes, business and personal drives, Saturday errands and parked sessions.
Some drives include a traffic jam, a long red-light wait, a garage, a
drive-through queue, or urban or weak sky. The plan comes from fixed per-day
seeds, so every run gets the same month.

```bash
python3 tools/mixed_month.py --candidate ../tracker-candidate      # base defaults to ../esp32-gps-mileage-tracker
python3 tools/mixed_month.py --candidate ../tracker-candidate --offsets 0 --power running --running-minutes 10
python3 tools/mixed_month.py --plan-only                            # write the plan only
```

`--power` sets how the car is switched off, which decides whether parked GPS
noise can be logged at all. `car` (the default) cuts USB power 20 s after each
arrival, as in the real install. `running` leaves the engine on for
`--running-minutes` first. `--offsets` picks which of the four 250 ms departure
offsets to run (all four by default). The run takes well under a minute per
offset.

Results go to `work/mixed_month/`: `plan.json`, one `drives_<offset>.csv` per
offset with each session's trips and server mileage for both builds, then
`totals.csv` per category, `conditions.csv` per case and `summary.json`. Each
session's server mileage is what the ingest would store. Group totals are
summed exactly and rounded only after grouping. `missing` and `extra` count
trips against the number the plan expects. A parked session expects none, and
a wait longer than the stop timeout expects two.

## Checks

These need no emulator and no board. Run them from this repository before
pushing:

```bash
python3 -m unittest discover -s tests          # runner, board, GPS bridge and OLED decoder
bash tests/run_gps_tests.sh                    # GPS model against the real TinyGPSPlus
bash tests/run_oled_tests.sh                   # OLED decoder against the real U8g2
python3 -m ruff check --select F,E9,B esp-emu tests tools
python3 tools/check_pii.py --commits origin/main..HEAD
```

The last command is also the only check that runs on GitHub. The `pii-scan`
workflow scans every pull request and every push to `main`, using the
`PII_DENYLIST` repository secret for names and other personal terms. A pull
request can't merge into `main` until it passes. Nothing else runs in CI: the
emulator and its tests need a PC with WSL and the tracker checkout.

`run_gps_tests.sh` needs the tracker checkout (`TRACKER_DIR`) and TinyGPSPlus
(`TINYGPS_DIR`, default `~/Documents/Arduino/libraries/TinyGPSPlus/src`).
`run_oled_tests.sh` needs U8g2 2.36.18 (`U8G2_DIR`) and regenerates the
fixtures in `tests/fixtures/oled/`; Git shows a change if U8g2 draws
differently. In WSL, Arduino IDE's libraries are on the Windows side, so point
both settings there, for example
`TINYGPS_DIR=/mnt/c/Users/<user>/Documents/Arduino/libraries/TinyGPSPlus/src`
and `U8G2_DIR=/mnt/c/Users/<user>/Documents/Arduino/libraries/U8g2`. Both use `CXX` when set, otherwise `g++`, `clang++`, or Zig from
the tools environment (`EMU_TOOLS_PYTHON`, default
`~/venv-emu-tools/bin/python`). In Git Bash on Windows, set `CXX` to Zig's
driver, for example `CXX="<venv python> -m ziglang c++"`.

## Safety rules

- **Never build with the tracker's real `secrets.h`.** It holds your WiFi
  password, your server address and its upload token. Emulator builds copy the
  firmware sources without it and write throwaway settings: device ID `emu-01`
  and a random token.
- **Upload only to a throwaway local server.** Never point an emulator build at
  the production server. It would mix fake trips and diagnostics into your real
  records.
- **Never flash or open a real board** from these tools.
- **Never commit run output.** Firmware images, SD card images, logs and
  recorded trips stay in gitignored folders, because trips contain positions.

## Repository layout

```
emu.ps1                 Windows launcher: runs esp-emu/run.py inside WSL
esp-emu/run.py          The runner: build, SD image, local server, viewer, ESP-EMU, GPS, board
esp-emu/viewer_sim.py   Throwaway viewer launcher, time/TZ validators and scenario viewer check
esp-emu/scenario.py     Runs the TOML scenarios in scenarios/ and checks the results
scenarios/              Scripted situations, each with its own route and checks
esp-emu/web_ui.py       Local-only HTTP/SSE server for run.py --web
esp-emu/web/            Self-contained offline web control page (HTML, CSS, JS)
esp-emu/gdb_wifi.py     Optional GDB hook for immediate same-boot wifi off/on
esp-emu/board_sim.py    Live board parts: power chip, clock, air sensor, OLED, buttons
esp-emu/BOARD_SIM.md    Board commands, events and clock rules
esp-emu/sh1106.py       OLED decoder used by board_sim.py
esp-emu/oled_view.py    Watch a board's screen in a terminal
esp-emu/gps_sim.py      GPS bridge: loads the C++ model, sends its bytes to UART1
esp-emu/cosim_pump.py   Python side of world/cosim_pump.cpp, which reads ESP-EMU's clock messages
esp-emu/board.json      Fixed I2C registers, used without --board-sim
esp-emu/mkfat32.py      Makes the FAT32 SD card image
world/                  GPS receiver model (C++), its C interface, GPS and OLED guides
routes/                 Route files for the GPS model
tests/                  Tests (run locally), OLED pixel fixtures in tests/fixtures/oled/
docs/                   The ESP-EMU trial report and how-to
tools/mileage_accuracy.py  Compare saved drives with firmware, ingest and viewer mileage
tools/fatcheck.py       Offline FAT32 consistency checker for SD card images
tools/power_cut_soak.py Seeded power-cut soak driver across driving, upload, ack, boot and shutdown
tools/year_sim.py       A year of six-day weeks of commuting on one board
tools/fault_year.py     Drives with poor GPS, server outages, midnights and idle power-offs, on eight boards
tools/fault_review.py   Compares those drives with the firmware, server and viewer
tools/card_faults.py    Card failure models for an emulated SD image
tools/card_fault_campaign.py  Runs those failures against the firmware and records each boot
tools/traffic_campaign.py  Compare two tracker checkouts with the GPS host harness
tools/mixed_month.py    The same comparison over a synthetic 30-day month
tools/traffic_host.cpp  The host harness both use: route, sky window, noise seed, power cut
tools/check_pii.py      Personal-information scan, run before every push
.github/workflows/       pii-scan.yml: the same scan on every pull request (the only CI)
```

## License

GPL-3.0, the same as the tracker. ESP-EMU itself is not included; it is
downloaded separately under its own Apache-2.0 license.
