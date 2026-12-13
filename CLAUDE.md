# Mileage tracker emulator: project instructions

## What this is

A local-only tool that runs the
[mileage tracker](https://github.com/RedEvoRS/esp32-gps-mileage-tracker)
Stage 4 firmware without the LilyGO T-Beam Supreme board. It is a companion
project to the tracker, in its own public repo.

- **Main route:** Espressif's ESP-EMU runs the real, unchanged ESP32-S3
  firmware binary. This project simulates the rest of the board around the
  chip: AXP2101 power chip, PCF8563 clock, BME280 sensor, SH1106 OLED,
  MAX-M10S GPS and the microSD card. It also runs a throwaway copy of the
  tracker's ingest server for uploads.
- **Local only.** The emulator is never run in CI. Tests in this repo are run
  by hand on a developer's PC. The only CI job is the personal-information
  scan (`.github/workflows/pii-scan.yml`).
- **Platform:** ESP-EMU is Linux/macOS only, so on Windows it runs in WSL2
  (Ubuntu). The firmware build can use Windows `arduino-cli`.
- **Tracker checkout:** tools take the tracker repo's path as a setting. They
  read `firmware/04_trip_logger/` and `server/mileage-ingest/` from it and never
  write to it.

## Where status lives

GitHub issues in this repo are the record of what's open, fixed or next. This
file names no issue numbers on purpose. File every finding as its own issue.

## Rules

- **Never use the tracker's real `secrets.h`.** Builds copy the sketch without
  it and write throwaway settings (device ID `emu-01`, a random token). Never
  read, print or copy the real file.
- **Uploads go only to a throwaway local ingest** on 127.0.0.1. Never to
  production.
- **Never flash a board, open a serial port or run esptool against hardware.**
- **No changes to the tracker repo from here.** If the firmware needs a change
  to be emulated, file an issue in the tracker repo instead.
- **No personal information.** This repo is public. Use placeholders
  (`<user>`, `<host>`, `~/...`), never a real name, account path, email,
  SSID, MAC or real coordinates. Routes use a whole-degree origin plus
  headings and distances. Generated NMEA, GPX, firmware and SD images, logs
  and run state stay in gitignored folders. Commit with `TZ=UTC` and the
  GitHub noreply email.
- **Before every push:** run `python tools/check_pii.py --commits
  origin/main..HEAD` with the denylist in the `PII_DENYLIST` environment
  variable. Python must pass `ruff check` (rules F, E9 and B).
- **`main` is protected.** Changes reach it only through a pull request; it
  can't be force-pushed or deleted. The `pii-scan` check must pass on a branch
  that is up to date with `main`. To bring a branch up to date, merge `main`
  into it locally with `TZ=UTC` and push; GitHub's "Update branch" button makes
  a merge commit that isn't dated in UTC, and the scan rejects it.
- **Docs for newcomers:** assume a reader who knows ESP32 basics but not this
  project. No dated test-result blurbs in the README; evidence goes in issues
  and PRs.

## Known ESP-EMU behaviour (v1.5.0)

- Arduino's USB serial needs `--console usb-jtag`.
- A real watchdog reset needs `--no-panic-intercept` together with `--elf`.
- The built-in `regfile` I2C devices go back to their starting values on a chip
  reset, so an RTC or PMU that must keep state across resets needs a
  co-simulation part (`--cosim-tcp`) or a `.wasm` part.
- Holding the co-simulation clock (`--cosim-tcp`) runs about 7x faster than
  real time. `sim_time_ns` restarts at 0 after an in-process reboot, so clients
  must re-anchor their timers.
- ESP-EMU's network gateway `10.0.2.1` reaches the host's 127.0.0.1.
- An I2C co-simulation part that registers after the firmware has set up its I2C
  pins is accepted but gets no transactions. `board_sim.py` pulses EN once right
  after registering so every part is attached before the firmware starts; the
  board process must start before ESP-EMU (see `esp-emu/BOARD_SIM.md`).
- The control port's `sd eject` rejects the slot or CS argument its own help lists;
  only plain `sd eject` works. Fine for this one-card board.
- A card swapped while the firmware is between a write command and its data block
  makes the new, uninitialised card write 512 zero bytes to sector 0 of the image.
  The firmware never asked for it. `sd reseat` holds the card out for a short
  emulated time and a guard repairs sector 0 and reports it; see the README,
  "Card swaps and the boot sector". `tools/sdwire/` shows who issued a write.
