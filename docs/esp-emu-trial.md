# ESP-EMU v1.5.0 Trial — Running Real Stage 4 Firmware

> Historical trial: the current runner uses the C++ GPS route model through
> `gps_sim.py`. The old `--schedule` / `--cosim-clock` helper commands below
> describe the original trial. For current commands and persistent world time,
> use [the README](../README.md#getting-started) and [GPS guide](../world/GPS.md).
> The runner now uses a newer ESP-EMU than this trial did; the README has the
> steps to install it.

This is the report from a time-boxed trial, with the commands it used. The
trial checked whether Espressif's
[ESP-EMU v1.5.0](https://github.com/espressif/esp-emulator/releases/tag/v1.5.0)
(Apache-2.0) can usefully run the real, unmodified Stage 4 ESP32-S3 binary
(`firmware/04_trip_logger`) for the LilyGO T-Beam Supreme without physical
hardware. The scripts and board configuration it describes are in
[`esp-emu/`](../esp-emu/).

**Paths:** `firmware/...` and `server/...` paths below are in a checkout of the
tracker repo, not this one. Run those commands from the tracker checkout, and
point `esp-emu/...` paths at this repo.

**Safety boundary:** Nothing here opens a serial/COM port, runs `esptool`
against hardware, or touches `firmware/04_trip_logger/secrets.h`. All builds
run in a temporary directory outside the repository with throwaway credentials.

## Files

- `board.json` — ESP-EMU `--cosim-board` config declaring the four Supreme I2C
  devices (`axp2101` at `0x34` and `pcf8563` at `0x51` on `Wire1` / I2C port 1;
  `sh1106` at `0x3c` and `bme280` at `0x77` on `Wire` / I2C port 0) using
  ESP-EMU's built-in `regfile` device (zero lines of custom PMU/RTC code).
- `gps_sim.py` — Stdlib-only MAX-M10S GPS simulator over `--uart1-tcp`.
  Generates synthetic positions at runtime, sends 1 Hz NMEA RMC+GGA (plus GSV
  every 5 epochs), answers UBX `CFG-VALSET` (`06 8A`) with `ACK-ACK` (`05 01`),
  emits UBX `NAV-PVT` (`01 07`) once configured, and answers `MON-RF` (`0A 38`)
  polls. Optionally attaches to `--cosim-tcp` (`--cosim-clock`) to accelerate
  emulated time while keeping 1 Hz GPS epochs locked to emulated time.
- `mkfat32.py` — Stdlib-only helper to create and inspect raw FAT32 SD card
  images (two FAT copies + FSInfo, passing Stage 4's read-only FAT32 boot
  check) without requiring `root`, `dosfstools`, or `mtools`.
- `.gitignore` — Excludes compiled images, ELFs, SD images, logs, and throwaway
  secrets from Git.

---

## How to Reproduce

### Prerequisites

- **Linux or WSL Ubuntu** (`wsl -d Ubuntu` on Windows; ESP-EMU v1.5.0 has no
  native Windows build).
- **Arduino CLI** with the repo's pinned toolchain (`esp32:esp32` 3.3.11,
  `XPowersLib` 0.3.3, `TinyGPSPlus` 1.0.3, `U8g2` 2.36.18).
- **Python 3** (stdlib only for `gps_sim.py` and `mkfat32.py`; the ingest
  service requirements in a venv for Step 7).

### 1. Install ESP-EMU v1.5.0 in WSL

Run as a normal user in WSL Ubuntu:

```bash
mkdir -p ~/esp-emu-1.5.0 && cd ~/esp-emu-1.5.0
BASE="https://github.com/espressif/esp-emulator/releases/download/v1.5.0"
curl -fL -o SHA256SUMS "$BASE/SHA256SUMS"
curl -fL -o esp-emu-1.5.0-x86_64-unknown-linux-gnu.tar.gz \
  "$BASE/esp-emu-1.5.0-x86_64-unknown-linux-gnu.tar.gz"
grep esp-emu-1.5.0-x86_64-unknown-linux-gnu.tar.gz SHA256SUMS | sha256sum -c -
tar -xzf esp-emu-1.5.0-x86_64-unknown-linux-gnu.tar.gz
./esp-emu-1.5.0-x86_64-unknown-linux-gnu/esp-emu --version
```

### 2. Build Stage 4 with Throwaway Emulator Settings

Copy `firmware/04_trip_logger/` to a temporary directory **outside** the repo,
ensure no real `secrets.h` is present, write a throwaway `secrets.h` targeting
ESP-EMU's user-mode network gateway (`10.0.2.1` redirects to host `127.0.0.1`),
and compile with `arduino-cli`.

On Windows PowerShell (from the repo root):

```powershell
$tmpRoot   = Join-Path $env:TEMP "esp-emu-trial"
$sketchDir = Join-Path $tmpRoot "04_trip_logger"
if (Test-Path $sketchDir) { Remove-Item -Recurse -Force $sketchDir }
New-Item -ItemType Directory -Force -Path $sketchDir | Out-Null

# Copy everything except secrets.h (never copy or read the real secrets.h).
Get-ChildItem -Path "firmware/04_trip_logger" -File |
  Where-Object { $_.Name -ne "secrets.h" } |
  ForEach-Object { Copy-Item $_.FullName (Join-Path $sketchDir $_.Name) }

$rng = New-Object System.Security.Cryptography.RNGCryptoServiceProvider
$buf = New-Object byte[] 32
$rng.GetBytes($buf)
$token = ($buf | ForEach-Object { $_.ToString("x2") }) -join ""
Set-Content -Path (Join-Path $tmpRoot "auth_token.txt") -Value $token -NoNewline -Encoding Ascii

Set-Content -Path (Join-Path $sketchDir "secrets.h") -Encoding Ascii -Value @"
#ifndef SECRETS_H
#define SECRETS_H
#define WIFI_SSID     "emu-wifi"
#define WIFI_PASSWORD "emu-wifi-pass"
#define SERVER_HOST   "10.0.2.1"
#define SERVER_PORT   18090
#define NTP_SERVER_1  ""
#define NTP_SERVER_2  ""
#define AUTH_TOKEN    "$token"
#define DEVICE_ID     "emu-01"
#define DIAGNOSTICS_ENROLLMENT_ID 1ULL
#define DIAGNOSTICS_STATUS_HIGH_WATER 0ULL
#define USE_BSSID_FILTER 0
static const uint8_t WIFI_BSSID[6] = { 0x00, 0x00, 0x00, 0x00, 0x00, 0x00 };
#endif
"@

& "C:/Program Files/Arduino IDE/resources/app/lib/backend/resources/arduino-cli.exe" compile `
  --fqbn "esp32:esp32:esp32s3:CDCOnBoot=cdc,USBMode=hwcdc,FlashSize=8M,PSRAM=enabled" `
  --export-binaries $sketchDir
```

Copy `04_trip_logger.ino.merged.bin` (8 MiB merged flash image) and
`04_trip_logger.ino.elf` into a WSL working directory (e.g. `~/esp-emu-work/`).

### 3. Boot Bare (No PMU -> Degraded Mode)

Because Stage 4 uses Arduino HWCDC (`CDCOnBoot=cdc,USBMode=hwcdc`), pass
`--console usb-jtag`:

```bash
EMU=~/esp-emu-1.5.0/esp-emu-1.5.0-x86_64-unknown-linux-gnu/esp-emu
"$EMU" --chip esp32s3 --firmware ~/esp-emu-work/fw.bin \
  --elf ~/esp-emu-work/fw.elf --psram-size 8M --console usb-jtag \
  --net "user,net=10.0.2.0/24" --timeout 15s
```

### 4. Boot with Supreme I2C Devices and FAT32 SD Image

Create a 64 MiB FAT32 SD card image (or use `truncate -s 64M card.img && mkfs.vfat -F 32 card.img` if `dosfstools` is installed):

```bash
python3 esp-emu/mkfat32.py create ~/esp-emu-work/card.img --size-mib 64
```

Minimal PMU-only boot (single flag, zero model code):

```bash
"$EMU" --chip esp32s3 --firmware ~/esp-emu-work/fw.bin \
  --psram-size 8M --console usb-jtag --net "user,net=10.0.2.0/24" \
  --i2c-dev 1:0x34,fill=0x00,reg=0x03=0x4a --timeout 20s
```

Full Supreme board (`board.json` + SPI microSD on CS GPIO 47):

```bash
"$EMU" --chip esp32s3 --firmware ~/esp-emu-work/fw.bin \
  --elf ~/esp-emu-work/fw.elf --save-state \
  --psram-size 8M --console usb-jtag --net "user,net=10.0.2.0/24" \
  --cosim-board esp-emu/board.json \
  --sd ~/esp-emu-work/card.img,cs=47 --timeout 15s
```

### 5. Drive a Synthetic Trip onto the SD Image (Accelerated Clock)

Start `gps_sim.py` in the background (it retries connecting to UART1 and the
co-simulation clock socket until ESP-EMU starts), then run ESP-EMU with
`--wifi-ssid not-home-ap` so the completed GPX stays on the SD image for
inspection:

```bash
python3 esp-emu/gps_sim.py \
  --host 127.0.0.1 --port 5561 \
  --cosim-clock 127.0.0.1:5590 --quantum-ms 25 \
  --lat 10 --lon 20 --schedule "5:0,25:15,310:0" &

"$EMU" --chip esp32s3 --firmware ~/esp-emu-work/fw.bin \
  --elf ~/esp-emu-work/fw.elf --save-state \
  --psram-size 8M --console usb-jtag \
  --net "user,net=10.0.2.0/24" --wifi-ssid not-home-ap \
  --cosim-board esp-emu/board.json \
  --cosim-tcp 127.0.0.1:5590 \
  --sd ~/esp-emu-work/card.img,cs=47 \
  --uart1-tcp 127.0.0.1:5561 \
  --exit-on "Trip finalized:" --timeout 400s

python3 esp-emu/mkfat32.py ls ~/esp-emu-work/card.img
```

### 6. Upload Trip and Diagnostics to a Throwaway Local Ingest

Start `server/mileage-ingest/app.py` against a temporary data directory on
`127.0.0.1:18090` (matching `SERVER_HOST "10.0.2.1"` and `SERVER_PORT 18090` in
the throwaway `secrets.h`):

```bash
mkdir -p ~/esp-emu-work/ingest-data
INGEST_AUTH_TOKEN="$(tr -d '\r\n' < /path/to/temp/auth_token.txt)" \
DISPLAY_TZ=UTC INGEST_DATA_ROOT=~/esp-emu-work/ingest-data \
~/venv-mileage/bin/python -c "
import sys; sys.path.insert(0, 'server/mileage-ingest')
import app; app.app.run(host='127.0.0.1', port=18090, debug=False, threaded=True)
" &

python3 esp-emu/gps_sim.py --port 5561 --schedule "40:0" &

"$EMU" --chip esp32s3 --firmware ~/esp-emu-work/fw.bin \
  --elf ~/esp-emu-work/fw.elf --save-state \
  --psram-size 8M --console usb-jtag \
  --net "user,net=10.0.2.0/24" \
  --wifi-ssid emu-wifi --wifi-password emu-wifi-pass \
  --cosim-board esp-emu/board.json \
  --sd ~/esp-emu-work/card.img,cs=47 \
  --uart1-tcp 127.0.0.1:5561 --timeout 45s
```

### 7. Test In-Process Reset and Persistence

Add `--control-tcp 127.0.0.1:5556` to the `esp-emu` command, then trigger a
software reset while the firmware runs:

```bash
printf 'reset --soft\n' | nc -N 127.0.0.1 5556
```

---

## REPORT

### Test Matrix (Steps 1–8)

| Step | Result | Summary & Evidence |
| --- | --- | --- |
| 1. Install ESP-EMU v1.5.0 in WSL & read docs | **PASSED** | Downloaded `esp-emu-1.5.0-x86_64-unknown-linux-gnu.tar.gz` + `SHA256SUMS` from official GitHub release; `sha256sum -c` returned `OK`; ran `./esp-emu --version` -> `esp-emu 1.5.0` as normal user. |
| 2. Build Stage 4 with throwaway settings | **PASSED** | Copied `firmware/04_trip_logger` outside repo (excluding `secrets.h`), wrote throwaway `secrets.h`, compiled with `arduino-cli` (`esp32:esp32:esp32s3:CDCOnBoot=cdc,USBMode=hwcdc,FlashSize=8M,PSRAM=enabled`). Produced 8,388,608 B merged image (`Sketch uses 1180371 bytes (90%)`). |
| 3. Boot without PMU (8 MB flash, 8 MB PSRAM, USB-JTAG) | **PASSED** | Real ESP32-S3 mask ROM -> bootloader -> Stage 4 booted on `--console usb-jtag` with `PSRAM configured as 8192 KB`. `PMU startup attempt 1/3..3/3 failed`, LittleFS refused to format in degraded mode, entered degraded loop: `DEGRADED: power chip not responding -- not recording; no charge or rail control. Retrying in 60 s.` |
| 4. Minimal AXP2101 (+ PCF8563) model | **PASSED** | **Zero lines of custom model code.** Single CLI flag `--i2c-dev 1:0x34,fill=0x00,reg=0x03=0x4a` passed `PMU.begin()`, verified `ALDO3`/`BLDO1`/`VBACKUP` off, `ALDO4` 3.3 V on, 4.1 V charge target, provisioned LittleFS (`6.30 MiB free`), and reached `Setup complete. Logging trips.` Preloading status/ADC regs (`board.json` + PCF8563 + SH1106 + BME280) also passed VBUS present and two-sensor charge guard (`Charge guard: using both sensors. Charge guard: die 30.0 C (battery ~21 C, board air 22.0 C), charging on.`). |
| 5. MAX-M10S GPS over `--uart1-tcp` | **PASSED** | `gps_sim.py` fed 1 Hz NMEA RMC+GGA+GSV, answered UBX `CFG-VALSET` (44 B) with `ACK-ACK`, emitted UBX `NAV-PVT` and answered `MON-RF`. Firmware logged `System clock set from GPS UTC.`, `RTC: set from gps, verified`, `GPS configured on attempt 1 (82 ms after config start): RMC+GGA+NAV-PVT...`, and started a trip using trusted `NAV-PVT` speed. |
| 6. FAT32 SD over HSPI + synthetic trip | **PASSED** | 64 MiB FAT32 image (`--sd card.img,cs=47`) mounted over HSPI, passed Stage 4's read-only `checkSdFat()`, and logged `Trip storage: microSD (0.06 GiB free); internal flash queue ready.` Using `--cosim-tcp` clock holding, a full 332 s simulated trip (5 s idle, 25 s @ 15 m/s, 5 min cooldown) ran in **47 s wall-clock (~7x real time)**: `Trip started: /trips/t000001.gpx` -> `Trip finalized: /trips/t000001.gpx (0.20 mi)`. Verified `FILE 37904 /TRIPS/T000001.GPX` (325 points) plus `/DIAG/ACK-1` and `/DIAG/seg-00000001.open` on the image. |
| 7. Emulated WiFi + local ingest upload | **PASSED** | Ran `server/mileage-ingest/app.py` on `127.0.0.1:18090` (`DISPLAY_TZ=UTC`, temp data dir). Firmware scanned and joined `emu-wifi` (WPA2/WPA3), reached `10.0.2.1:18090`, and uploaded both the queued trip (`Upload /trips/t000001.gpx (37904 B, 0.2 s) -> HTTP 200 (deleted); send 0.1 s, reply 0.1 s`) and 3 diagnostic batches (`POST /v1/device-events -> 200`). Ingest saved the GPX + JSON summary (`0.205 mi, 325 pts, timing_status: complete`) and SQLite snapshot (`active: []`, all 32 conditions `clear`, `boot_counter: 2`, `dropped_events: 0`, `storage_backend: "sd"`). |
| 8. Reset & SD/LittleFS/NVS persistence | **PASSED** | **8a (mid-trip soft reset):** Started `/trips/t000002.gpx` (confirming NVS `tripno` persisted across runs), sent `reset --soft` via `--control-tcp`. ROM rebooted with `rst:0x3 (RTC_SW_SYS_RST)`, LittleFS mounted without re-provisioning, SD mounted cleanly, `fsck: repaired /trips/t000002.gpx` closed the interrupted 13-point trip on SD, and the journal recorded `boot_counter: 4`, `reset_reason: "software"`, and `E4010` (`TRIP_RECOVERED`). **8b (real 60 s Task Watchdog):** Built temp copy with `-DWATCHDOG_BENCH_HANG` and ran with `--no-panic-intercept` + `--cosim-clock` (~7.7x real time). ESP-IDF's real TWDT triggered on `loopTask (CPU 1)` at 76.6 s (`E (76642) task_wdt: Task watchdog got triggered`), printed a CPU 1 backtrace, rebooted (`rst:0xc (RTC_SW_CPU_RST)`), preserved LittleFS + `/TRIPS/T000002.GPX` on SD, skipped the bench hang, and logged `boot=2`, `reset_reason: "watchdog"`, and `E1003` (`WATCHDOG_RESET`) to the SD journal. |

### Selected Trimmed Log Evidence

Step 3 (no PMU -> degraded):
```text
rst:0x1 (POWERON),boot:0x8 (SPI_FAST_FLASH_BOOT)
=== Stage 4: Trip Logger ===
Firmware: v1.13+d096ee3e13
PMU startup attempt 1/3 failed.
...
PMU startup attempt 3/3 failed.
DEGRADED: power chip not responding -- not recording; no charge or rail control. Retrying in 60 s.
```

Steps 6–7 (full Supreme board, SD mount, GPS config, trip, WiFi upload):
```text
PMU ready, MAX-M10S GPS rail (ALDO4) verified on at 3.3 V, charge to 4.1 V. VBUS present.
Trip storage: microSD (0.06 GiB free); internal flash queue ready.
Charge guard: using both sensors.
Charge guard: die 30.0 C (battery ~21 C, board air 22.0 C), charging on.
Setup complete. Logging trips.
System clock set from GPS UTC.
RTC: set from gps, verified
GPS configured on attempt 1 (82 ms after config start): RMC+GGA+NAV-PVT, GSV every 5 epochs, automotive model.
Trip started: /trips/t000001.gpx
Trip finalized: /trips/t000001.gpx (0.20 mi)
Net stack (after HTTP upload): minimum free 7236 / 12288 bytes
Upload /trips/t000001.gpx (37904 B, 0.2 s) -> HTTP 200 (deleted); send 0.1 s, reply 0.1 s
```

Step 8a (mid-trip soft reset + in-place `fsck` repair):
```text
Trip started: /trips/t000002.gpx
rst:0x3 (RTC_SW_SYS_RST),boot:0x8 (SPI_FAST_FLASH_BOOT)
=== Stage 4: Trip Logger ===
Trip storage: microSD (0.06 GiB free); internal flash queue ready.
fsck: repaired /trips/t000002.gpx
```

Step 8b (real 60 s Task Watchdog reset with `-DWATCHDOG_BENCH_HANG` and `--no-panic-intercept`):
```text
WATCHDOG BENCH: blocking loop until watchdog reset.
E (76642) task_wdt: Task watchdog got triggered. The following tasks/users did not reset the watchdog in time:
E (76642) task_wdt:  - loopTask (CPU 1)
E (76642) task_wdt: Aborting.
Rebooting...
rst:0xc (RTC_SW_CPU_RST),boot:0x8 (SPI_FAST_FLASH_BOOT)
Trip storage: microSD (0.06 GiB free); internal flash queue ready.
Setup complete. Logging trips.
```
SD journal after 8b reboot: `boot=2 seq=1 code=1000 ctx={'reset_reason': 'watchdog', ...}`, `boot=2 seq=2 code=1003` (`WATCHDOG_RESET`), `/TRIPS/T000002.GPX` (1,702 B) preserved.

### Blockers & Noteworthy Observations

No hard blockers were hit across Steps 1–8. Notable findings and caveats:

1. **Built-in `regfile` I2C devices reset on chip reset (ESP-EMU quirk):**
   ESP-EMU's `PARTS.md` notes that `.wasm` parts preserve state across chip
   resets, but built-in `regfile` devices (`--i2c-dev` / `board.json` `devices`)
   are re-initialized to their starting `regs` on `reset --soft`. In Step 8a,
   PCF8563 reverted to `0x02=0x80` (`RTC: invalid (stopped/VL)`) immediately
   after `reset --soft` even though GPS had set and verified it seconds earlier
   in the same emulator process. Testing RTC retention or retained PMU charger
   state across ESP resets therefore requires a `--cosim-tcp` Python device or
   `.wasm` part rather than `regfile`.
2. **USB-Serial-JTAG console requires `--console usb-jtag`:**
   Because Stage 4 uses Arduino HWCDC (`CDCOnBoot=cdc,USBMode=hwcdc`), it never
   writes ESP-IDF's ROM console selector, so `--console auto` stays on UART0
   while app `Serial` prints to USB-JTAG EP1. Passing `--console usb-jtag`
   captures both ROM boot output and all `Serial` logs cleanly.
3. **Stack headroom matches silicon closely:**
   Measured core-0 network task high-water mark was `7,236–7,412 / 12,288`
   bytes free, closely matching the `7,436 / 12,288` bytes measured on physical
   Supreme hardware.
4. **7x faster-than-real-time trips via `--cosim-tcp` clock holding (and `sim_time_ns` reset quirk):**
   Claiming the co-simulation clock (`Claim.time`) disables ESP-EMU's wall-clock
   pacing, allowing a 5.5-minute trip (including the full 5-minute cooldown) to
   execute in ~47 s wall time and a 60 s Task Watchdog hang + reboot to run in
   ~12 s wall time (~7.7x real time) while keeping 1 Hz GPS epochs aligned to
   emulated time. (During WiFi HTTP uploads to host services, keep normal 1x
   pacing.) Note that an in-process reboot resets ESP-EMU's `sim_time_ns` back
   to `0`, so clock-holding co-simulation clients must re-anchor scheduled
   events when `sim_time_ns` decreases (`gps_sim.py` handles this).
5. **Real Task Watchdog panic requires `--no-panic-intercept`:**
   When `--elf` is supplied, ESP-EMU intercepts `abort()` / `esp_panic_handler`
   by default and exits; adding `--no-panic-intercept` lets ESP-IDF's real TWDT
   panic handler print the backtrace, reboot, and preserve `ESP_RST_TASK_WDT`
   for `esp_reset_reason()`.
6. **No native Windows binary:**
   Running on Windows requires WSL2 (Ubuntu) for `esp-emu`, while `arduino-cli`
   can build on either Windows or Linux.

### Estimate for Finishing Remaining Hardware Fidelity

Steps 1–8 already work end-to-end with `board.json` (0 lines of PMU/RTC code),
`gps_sim.py` (~280 lines), and `mkfat32.py` (~180 lines). To test interactive
board behaviors that `regfile` cannot model, the remaining work is small and
fits cleanly over `--cosim-tcp` in Python:

| Model / Harness Piece | What It Adds | Rough Size |
| --- | --- | --- |
| Dynamic AXP2101 (`--cosim-tcp`) | VBUS insert/remove + GPIO 40 IRQ edges, W1C `INTSTS1..3`, `PMU.shutdown()` cutting `EN`, dynamic die temp for hot/cold charge-guard hysteresis, retained regs across ESP reset | ~150–200 lines Python |
| Persistent PCF8563 (`--cosim-tcp`) | Retains written UTC across chip resets and advances with emulated clock | ~60–80 lines Python |
| Dynamic BME280 (`--cosim-tcp`) | Injectable air temperature for two-sensor charge-guard tests | ~60 lines Python |
| Optional SH1106 framebuffer viewer | Capture OLED frames / render PNGs to verify production & debug cards | ~100–150 lines Python (or adapt ESP-EMU's `ssd1306` `.wasm`) |
| Automated smoke runner script | One-command build + trip + upload + reset + assert script for local runs in Linux/WSL | ~120 lines bash/Python |

### Recommendation: **GO** (as an Integration Tier Alongside Host Stubs)

**Verdict: GO.** ESP-EMU v1.5.0 exceeded expectations: it booted and ran the
unmodified Stage 4 ESP32-S3 binary through every real driver (mask ROM,
bootloader, dual-core FreeRTOS, 8 MB PSRAM, HSPI SD + FatFs, LittleFS, NVS,
WiFi WPA2/WPA3, LWIP/HTTPClient, and software reset recovery) with zero
firmware changes and zero custom PMU/RTC model code.

**Comparison with a PC-native emulator built on `firmware/host_test/stubs/`:**

| Dimension | PC-Native Stub Emulator (`host_test/stubs/`) | ESP-EMU v1.5.0 |
| --- | --- | --- |
| Speed | Milliseconds to ~1 s per scenario | ~15–50 s per scenario (~7x real time with `--cosim-clock`) |
| Determinism & fault injection | 100% deterministic fake clock; trivial to inject torn writes, I2C NACKs, NVS errors, wraparound | Real dual-core scheduling & host-timed networking; fault injection via `--control-tcp` (`sd eject`, `reset`, `erase-region`) and `--cosim-tcp` |
| Real ESP-IDF drivers | **Not covered** (C++ mocks for `LittleFS`, `SD`, `WiFi`, `HTTPClient`, `Preferences`, `esp_task_wdt`) | **Fully exercised** (real ROM, FreeRTOS SMP, FatFs, LittleFS, NVS, WiFi/LWIP, real stack high-water marks) |
| Platform & setup | Native Windows/macOS/Linux; fast host C++ compile | Linux/macOS (WSL on Windows); ~2 min `arduino-cli` ESP32-S3 compile |
| Best role | Fast inner-loop development, interactive virtual-board UI, exhaustive state-machine & fault-matrix tests | Pre-release integration smoke runs (local) exercising the real flashed binary end-to-end against `mileage-ingest` |

**Use both, not one instead of the other:** Keep the PC-native stub emulator
and `firmware/host_test/` for fast, deterministic logic, display, and
fault-injection coverage; adopt ESP-EMU v1.5.0 as a real-binary integration
harness (especially valuable before hardware releases) to catch
ESP-IDF driver, partition, stack, WiFi, and recovery regressions that stubs
cannot see.
