# Supreme board co-simulation

`board_sim.py` supplies the power chip, backup clock, air thermometer and OLED while
ESP-EMU runs the real Stage 4 firmware. It uses Python 3's standard library and
opens TCP sockets only. Register tests run on Windows or Linux without ESP-EMU.

## Runner interface

Start the board process before ESP-EMU. The runner chooses free loopback ports
and gives the same co-simulation port to every ESP-EMU boot in that session:

```sh
python3 esp-emu/board_sim.py \
  --cosim 127.0.0.1:<cosim-port> \
  --control 127.0.0.1:<board-control-port> \
  --state state/<board>/board.json
```

The runner also passes `--library` with the compiled GPS library. The board then
leaves ESP-EMU's clock messages, about 1,000 per emulated second, to compiled
code (see [the GPS guide](../world/GPS.md#esp-emu-bridge-and-world-clock)) and
Python handles only I2C, resets and commands. Without it Python reads every
message: same behaviour, more CPU.

Run ESP-EMU with `--cosim-tcp 127.0.0.1:<cosim-port>` and **omit
`--cosim-board esp-emu/board.json`**. Board registration provides these claims:

| Device | Firmware bus/address | SCL / SDA GPIO |
|---|---|---|
| AXP2101 | I2C 1 / 0x34 | 41 / 42 |
| PCF8563 | I2C 1 / 0x51 | 41 / 42 |
| BME280 | I2C 0 / 0x77 | 18 / 17 |
| SH1106 OLED | I2C 0 / 0x3c | 18 / 17 |

GPIO 40 (PMU IRQ) and GPIO 0 (BOOT) are driven inputs, and EN is claimed for
startup and power-off. The OLED decoder publishes `oled.txt` and `oled.png`
beside the board state. Run `python esp-emu/oled_view.py <state-directory>`
to watch the display; see [the OLED guide](../world/OLED.md).
Once a part claims a bus, unclaimed addresses on that bus
NACK and ESP-EMU's built-in register files no longer answer there.

The board retries connection every 200 ms. An ESP-EMU disconnect saves state
and returns to waiting without exiting. Registration refusal is fatal and is
reported on stderr, rather than silently booting without peripherals.

With `--gps HOST:PORT` (as `run.py` starts it) the board first waits until the
GPS process says it is attached. The GPS then always sees the pulse below, and
can leave the time before it out of world UTC.

After each accepted connection the board pulses EN low/high once. This starts
the chip with all peripheral claims in place and reports a power-on reset.
ESP-EMU (checked up to v1.6.0) has a late-attachment problem: registering after the firmware has
routed I2C pads can leave even accepted devices receiving no transactions.
An artificial 800 ms registration delay reproduced all three PMU startup
failures; the EN bootstrap made that same experiment boot normally. Treat
connection as a new ESP boot, rather than attaching this process to a chip
whose running application needs to keep its RAM.

Boot-accounting checks used full flash and SD snapshots taken after acceptance
but before the pulse, with a clock claim holding the CPU for the snapshot.
At approximately 85 ms and with delayed registration at 897 ms, both snapshots
were byte-for-byte unchanged, `diag/boots` was still 0 and no Stage 4 banner
had printed. The ROM/bootloader had run; the early application was still at
PMU initialization, before its USB reporting and storage setup. Each start
then completed one application boot: NVS became 1 and the SD E1000 BOOT event
said `power_on`. An explicit soft reset made NVS 2 and E1000 said `software`.
With the trial's watchdog image, NVS went from 2 to 3 (`power_on`) to 4
(`watchdog`), without another board connection or pulse.

These checks do not make late attachment safe in general. TCP consumers may
drive EN only after registration has been accepted, so this interface cannot
hold the chip before its very first instruction. Start the waiting board
process first; attaching arbitrarily late could interrupt an application
that already wrote state. EN bootstrap is a startup workaround, not a
transactional rollback of that earlier work.

## Control protocol

The board listens only on `127.0.0.1`. Connections may stay open and send
multiple UTF-8 lines. Each command gets exactly one text reply, `ok` or
`error <reason>`. Both LF and CRLF work. Lines longer than 8192 bytes close the
connection. These unauthenticated sockets are intended for a local runner.

| Command | Effect |
|---|---|
| `usb on` / `usb off` | Change VBUS presence; latch insert/remove IRQ |
| `power short` / `power long` | Latch POWER short/long IRQ while on |
| `power cut` | Reset PMU registers and `off_source` to power-on defaults and blank the OLED without emitting `power_on` (used by the runner's `power cut`) |
| `boot hold` / `boot release` | Drive GPIO 0 low/high; hold is refused while off |
| `battery <percent>` | Set 0..100 percent; crossing configured warning levels latches IRQs |
| `battery-mv <mV>` | Set battery voltage, 2500..4500 mV; independent of percent |
| `die <C>` | Set PMU die temperature, -40..125 C |
| `die fail` / `die ok` | Read the die temperature as raw 0 (385.7 C, an unready ADC), which the firmware treats as unreadable / restore the `die <C>` value |
| `air <C>` | Set BME280 temperature, -40..85 C |
| `air fail` / `air ok` | NACK BME280 transactions / restore normal reads |
| `rtc lose-backup` | Set the clock's voltage-low flag |

stdout contains JSON event lines only; diagnostics go to stderr. Events are:

```json
{"event":"ready"}
{"event":"power_off","reason":"pmu_shutdown"}
{"event":"power_on","reason":"usb"}
{"event":"power_on","reason":"power"}
{"event":"rtc_set","utc":1767225600}
{"event":"charging","on":true}
```

`ready` means the control listener is available; ESP-EMU may not be connected
yet. `rtc_set.utc` is an integer Unix UTC second accepted from a register
write. `charging.on` reports actual simulated charging: charger enabled,
board powered, VBUS present, battery below 100 percent. Commands that do not
change an event-producing state still return `ok`.

When firmware sets AXP2101 register 0x10 bit 0, the board emits `power_off` once.
It also holds EN low before completing that I2C request, so the firmware
cannot resume while the runner handles the event.
The runner must then stop ESP-EMU, allowing it to save flash/SD state. The
board process stays alive. While off, a USB insert (`usb on` when USB was
off) or `power short` resets the PMU to power-on register defaults and emits
`power_on`; the runner starts another ESP-EMU process with the same images and
ports. As on the real board, USB that stays plugged in does not wake it: `usb
on` while USB is already present changes nothing. If ESP-EMU connects while
the PMU is off, the board keeps EN low instead of pulsing it, so the chip
cannot run until `power_on`. RTC time and the externally
set battery/temperature values survive. Chip-only resets keep PMU registers.
Register 0x21 (power-off source) also survives: after a software power-off it
reads 0x02 at the next power-on, as on the real chip, so the firmware's boot
log shows `power-off source 0x02`. A fresh board reads 0x00.

USB removal alone does not immediately power off idle firmware: Stage 4 waits
its normal ten-minute battery-idle interval. A POWER long press requests the
firmware's normal shutdown path. A simulated button event is an IRQ, rather
than a forced emulator reset or a forced cut of power.

To toggle debug mode, `boot hold`, wait at least 40 ms of emulated time for
the firmware debounce, `power short`, then `boot release`. BOOT is released
automatically before board-driven EN transitions, on chip reset, on an
external EN-low notification and at power-off. It cannot stay held into the
next boot. POWER short without BOOT requests the production status card.

## Clock and GPS integration

ESP-EMU v1.5.0 accepts **64 simultaneous TCP co-simulation connections**. An
experiment registered 64 clock consumers; connection 65's handshake waited
until one disconnected. More than one consumer may hold `TimeClaim`; the
chip advances only as far as the least-granted holder allows.

Keep `gps_sim.py --cosim-clock 127.0.0.1:<cosim-port>` on its own connection
for accelerated GPS runs. The board needs no clock claim: it receives
timestamps and services I2C while GPS supplies grants. This combination was
tested with the real Stage 4 binary. Do not switch GPS to its wall-clock
schedule during an accelerated board-clock run: its epochs would lag the
firmware's emulated seconds.

`--clock-quantum-ms N` optionally makes the board a clock holder, granting N
milliseconds at each `TimeWaiting`. The default, 0, leaves pacing to GPS or
ESP-EMU. It can also coexist with GPS holding the clock; the smaller grant
budget limits progress. It is useful for register-only experiments, and
does not accelerate or synchronize a wall-clock GPS client by itself.

`sim_time_ns` is time since chip reset. `ChipReset` arrives on `SIM/RESET` and
starts a new timeline; it does not reset external chips. The board advances
RTC time by timestamp differences, ignores older event timestamps and
re-anchors at reset. A future GPS adapter can consume the same timestamps as
`monoMs = sim_time_ns / 1000000`; its world `utcMs` must use a separately
maintained UTC anchor, because chip reset does not rewind world time.

The RTC advances with emulated time while attached. Between ESP-EMU runs it
advances with host elapsed time, including across board-process restarts.
Its state file stores UTC nanoseconds, VL, control registers and the host
save time, plus external battery/temperature values. Saves use atomic replace
once per host second, after commands, on disconnect and at normal process
exit. Abruptly killing the board can lose its last second of saved state.
Restore rejects unsupported state versions; deleting the file creates a
fresh board with VL set. `rtc lose-backup` persists VL until firmware sets
the clock again. The PCF8563 STOP bit freezes its time.

## Wire contract and shutdown

The upstream [host interface guide](https://github.com/espressif/esp-emulator/blob/main/docs/guides/HOST-INTERFACES.md#co-simulation-over-tcp)
and [protobuf contract](https://github.com/espressif/esp-emulator/blob/main/proto/esp_cosim.proto)
describe the interface. Frames use a four-byte little-endian size. Outbound
client frames contain bare `EmulatorMessage`; inbound frames prepend a
two-byte topic length and topic. Registration includes protocol version 1,
repeated I2C claims naming pads/address, and a GPIO drive bitmask. ESP-EMU
derives I2C bus numbers from the firmware's GPIO routing.

Every I2C `BusRequest`, including probes and write-only requests, gets a
`BusReply` with the correlation ID and `BUS_OP_I2C`. Read continuations retain
the device's register pointer. Firmware waits for the reply without emulated
time advancing. `GpioDrive` sets GPIO 40 low while any enabled PMU IRQ is
latched; W1C clearing releases it. The same mechanism drives GPIO 0 for BOOT.

There is no stop-process message in this co-simulation contract. A clock
holder can withhold grants to pause progress. This model uses EN to hold the
chip in reset after PMU shutdown. The runner sends SIGINT to ESP-EMU, waits for
exit, and restarts it for power-on. SIGINT with `--save-state` was checked to
exit successfully and save the throwaway flash image. The host control
channel supports `reset --soft`, but has no quit command.

## Model scope and checks

AXP2101 settings used by XPowersLib 0.3.3 and Stage 4 read back. Status and
ADC registers reflect commanded inputs; IRQ flags are W1C and stay latched
even when masked. There is no electrical, charger, battery-discharge or rail
load simulation. BME280 exposes Bosch calibration and an inverse-searched
20-bit ADC value; the firmware's own compensation produces the commanded
temperature. Forced measurements finish immediately; pressure/humidity are
outside this temperature-only model. The RTC models the firmware's calendar
and STOP/VL usage, not alarm or clock-output hardware.

Run locally:

```sh
python -m unittest discover -s tests -p test_board_sim.py -v
python -m unittest discover -s tests -p test_cosim_pump.py -v   # Linux or macOS, library built
python -m ruff check --select F,E9,B esp-emu/board_sim.py tests/test_board_sim.py
```

Live acceptance uses copies of the trial's throwaway `fw-base.bin` and
`fw.elf`, an isolated state file and OS-selected free ports. Expected evidence:
`Setup complete`, GPS RTC write followed by `RTC: valid` after `reset --soft`,
charging pause/resume at 50/25 C, and `power_off` after USB removal and idle.
These are emulator integration checks; they do not establish physical battery
or shutdown safety.
