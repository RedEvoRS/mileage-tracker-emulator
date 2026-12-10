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

The step-by-step commands that were proven in the first trial are in
[docs/esp-emu-trial.md](docs/esp-emu-trial.md). They cover installing ESP-EMU,
building the firmware with throwaway settings, booting it, driving a trip and
uploading it. A one-command runner is planned; see the open issues.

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
