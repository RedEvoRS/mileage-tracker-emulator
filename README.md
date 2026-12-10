# Mileage tracker emulator

Run the [GPS mileage tracker](https://github.com/RedEvoRS/esp32-gps-mileage-tracker)
firmware on a PC, with no T-Beam Supreme plugged in. Boot it, drive a made-up
route, watch it record a trip, and see the trip upload to a server. All of it
runs locally.

This is a companion project to the tracker. The tracker repo holds the
firmware and the server; this repo holds the tools that run that firmware in an
emulator.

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
| AXP2101 power chip, PCF8563 clock, BME280 sensor, SH1106 OLED (I2C) | `esp-emu/board.json` (fixed register values for now) |
| u-blox MAX-M10S GPS (UART) | `esp-emu/gps_sim.py`, over ESP-EMU's UART1 TCP channel |
| microSD card (SPI) | A FAT32 image file, made with `esp-emu/mkfat32.py` |
| Home WiFi and the upload server | ESP-EMU's emulated network, plus a throwaway copy of the tracker's ingest server on 127.0.0.1 |

`world/sh1106_panel.h` is a model of the OLED controller. It turns the bytes
the firmware sends to the display into a picture (terminal view or PNG). It
isn't connected to ESP-EMU yet.

`world/gps_receiver.*` is a fuller model of the MAX-M10S than `gps_sim.py`.
It follows route files in `routes/` (drives, turns and parks from a
whole-degree starting point), answers the firmware's configuration messages,
reports antenna status, and paces its output at the real 9,600-baud UART
speed. Its tests check the distance it drives against the real TinyGPSPlus
library. It isn't connected to ESP-EMU yet; see the GPS issue.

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
- **ESP-EMU v1.5.0**, installed from its GitHub release (steps in
  [docs/esp-emu-trial.md](docs/esp-emu-trial.md)).
- **Arduino CLI** with the tracker's pinned ESP32 core and libraries, to build
  the firmware.
- **A checkout of the tracker repo** next to this one. The emulator builds the
  firmware from it and runs its ingest server.
- **Python 3**, plus the tracker's `server/mileage-ingest/requirements.txt` in
  a virtual environment for the local server.

## Getting started

Install ESP-EMU and the pinned Arduino core/libraries using
[the trial instructions](docs/esp-emu-trial.md). Install the local ingest
server's dependencies in a WSL/Linux virtual environment:

```bash
python3 -m venv ~/venv-mileage
~/venv-mileage/bin/python -m pip install -r ../esp32-gps-mileage-tracker/server/mileage-ingest/requirements.txt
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
and compiles. It creates an SD image, boots the firmware and drives the GPS
helper's default synthetic route: 5 seconds idle, 25 seconds driving, then
315 seconds parked. Allow about six minutes after compilation. The server
listens only on `127.0.0.1`; the firmware reaches it through ESP-EMU's
`10.0.2.1` gateway. `--until-upload` exits after a new trip's GPX and JSON
exist and a diagnostics snapshot has been accepted. Without it, the emulator
stays running after the route finishes. Type `reset` for a software reset or
`quit` to save and exit; Ctrl+C also stops the child processes.

Add `--fast` to drive using the co-simulation clock. Host HTTP still depends
on wall time, so accelerated runs may need additional time for upload retries.
Use `--timeout 240` for a wall-time limit (a timeout exits with an error).
The firmware's serial output appears with UTC timestamps and is saved.

The default state folder is `state/emu-01/`:

| File or folder | Purpose |
|---|---|
| `flash.bin` | Saved flash, including NVS, boot/trip counters and LittleFS |
| `sd.img` | Persistent 256 MiB FAT32 SD card |
| `run.json` | Random local token, server port and diagnostics enrollment status |
| `data/` | Local server output: trip GPX/JSON and diagnostics database |
| `logs/` | Timestamped console/helper output and ESP-EMU logs |
| `board.json` | Retained board-model state when `--board-sim` is used |

Run the same command again to keep this state. The first successful diagnostics
snapshot completes enrollment; subsequent builds omit the enrollment defines.
An interrupted first run retains its enrollment settings until that snapshot
arrives. A rebuild updates only the application partition in saved flash;
a changed bootloader or partition layout requires a new state. The build cache
includes copied inputs, generated settings/version and Arduino CLI/core/library
versions. Changing between enrollment and normal firmware requires one rebuild.

To start over, add `--fresh`. It asks before deleting this board's flash, SD,
token, logs and server data. `--fresh --yes` skips the question. To keep several
independent runs, use `--board experiment-01`; each has its own state, build
and OS-selected ports. The firmware device ID remains `emu-01` inside each
isolated local server. A second process cannot use the same board state. If
another program takes a saved server port, the runner refuses to start; use
another board name or free that port.

Configuration for other installations:

| Setting | Default / use |
|---|---|
| `TRACKER_DIR` / `--tracker-dir` | Sibling `esp32-gps-mileage-tracker` checkout |
| `ARDUINO_CLI` / `--arduino-cli` | `arduino-cli` on `PATH`, or Windows Arduino IDE's bundled CLI in WSL |
| `ESP_EMU` / `--esp-emu` | `~/esp-emu-1.5.0/esp-emu-1.5.0-x86_64-unknown-linux-gnu/esp-emu` |
| `SERVER_PYTHON` / `--server-python` | `~/venv-mileage/bin/python` with ingest requirements installed |

Pass WSL/Linux paths to Python's options. In PowerShell, `-TrackerDir`
accepts a Windows path and converts it; `-Distro` chooses another WSL
distribution. Environment variables for the WSL programs can be set inside
WSL; `TRACKER_DIR` is also accepted by the PowerShell launcher.

`--board-sim` starts `esp-emu/board_sim.py` when installed, replacing the
fixed I2C register board. Typed commands other than `reset` and `quit` go to
its local control socket. The board process stays alive when it emits
`power_off`; the runner saves and stops ESP-EMU, then waits for the board's
`power_on` event after `usb on` or `power short`. On reboot it reuses the
same co-simulation port and saved flash/SD. For accelerated operation, GPS
holds the clock; the board connects as a separate co-simulation client.
The GPS helper remains one subprocess in the runner's `boot()` function so
the newer route model can replace it later.

Local runner checks (no emulator or real board):

```bash
python3 -m unittest discover -s tests -p test_runner.py
python3 -m ruff check --select F,E9,B esp-emu/run.py tests/test_runner.py
```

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
esp-emu/       ESP-EMU board config and the GPS and SD card helpers
world/         Models of board parts (OLED controller, GPS receiver)
routes/        Route files for the GPS receiver model
tests/         Tests for the models (run locally)
docs/          The ESP-EMU trial report and how-to
tools/         check_pii.py: personal-information scan, run before every push
```

## License

GPL-3.0, the same as the tracker. ESP-EMU itself is not included; it is
downloaded separately under its own Apache-2.0 license.
