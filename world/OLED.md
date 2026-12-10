# SH1106 OLED in ESP-EMU

`esp-emu/sh1106.py` is the live SH1106 decoder used by `board_sim.py` at
I2C 0:0x3c, SCL 18 / SDA 17. It reads the real firmware's successful I2C
writes and models the NONAME 128x64 glass, including its two hidden RAM
columns on each side. Python 3's standard library is sufficient at runtime.

The previous `world/sh1106_panel.h` was removed. Nothing in the running
emulator used it, and maintaining two decoders would add a second source of
truth. The C++ harness now captures U8g2's transactions and framebuffer
directly; the Python decoder is the implementation under test, not the oracle.

## Watch a board

Start the normal runner with `--board-sim`, then open another terminal:

```sh
python3 esp-emu/oled_view.py state/<board>
```

The viewer redraws when `oled.txt` changes. It needs a UTF-8 terminal with
128 columns and 32 rows, plus space for the terminal's own prompt. Each
half-block character retains two vertical pixels: `▀` is the upper pixel,
`▄` the lower, and `█` both. This is a pixel picture, not OCR. For one frame
without terminal escape sequences, add `--once`.

Next to the board's `--state` JSON, the board process writes:

- `oled.txt`: the current 128-column, 32-row half-block frame in UTF-8.
- `oled.png`: a 512x256 grayscale image, scaled four times without smoothing.

Each file is replaced atomically. Identical frames do not rewrite files.
Text follows visible changes; PNG updates are limited to five per host
second, coalescing intermediate pictures and eventually writing the latest
one even if no further I2C transfers arrive. The pair is not replaced as
one transaction, so a PNG can briefly lag its text frame. Hardware updates
RAM page by page; a capture during a transfer can likewise show partial
progress. A power-off blanks the text immediately and the PNG by the next
allowed update. Captures are local run state and must stay out of Git.

## BOOT and POWER

The board claims GPIO 0 and drives it high when released. From the runner:

```text
boot hold
power short
boot release
```

Wait at least 40 milliseconds of **emulated time** after holding BOOT before
pressing POWER. The firmware samples and debounces BOOT on core 1; a batch of
all three commands without that interval will not toggle debug mode. In an
interactive terminal the normal pause between commands is enough. Wait for
`Debug mode: on` and release BOOT; after the firmware's feedback card the
debug page appears. Repeat the sequence to leave debug mode. POWER short
without BOOT requests the production status card.

Holding BOOT is refused while the PMU is off. A held BOOT is automatically
released before the board's EN pulses or shutdown hold, on any chip-reset
notification, and when another controller pulls EN low. Hold it again after
the next boot if needed. These commands are runtime modifiers, not a way to
select the ROM download loader. ESP-EMU's ROM strap mode is separately
selected by its command-line option.

## What the model covers

The decoder handles SH1106 page/column addressing, control-byte continuation,
commands with arguments split across transactions, display sleep, normal and
inverse display, entire-display-on, segment/COM orientation, start line,
display offset and multiplex ratio. Contrast changes PNG intensity; contrast
zero is minimum drive, while display-off is blank. The grayscale intensity
is an illustrative mapping, not calibrated OLED brightness. Text preserves
binary pixels regardless of contrast.

A NACKed transfer never calls the decoder and cannot change its RAM or
picture. Earlier successful writes in a partially failed frame remain, as on
hardware. An ESP reset retains panel RAM until firmware changes it. PMU
shutdown blanks the glass; a later board power-on starts fresh panel state.
Pressure, electrical bus behaviour, OLED ageing and analog timing are not
part of this model.

## Rebuild the pixel oracle

`tests/test_sh1106_panel.cpp` links the real U8g2 2.36.18 C core and uses
`u8g2_Setup_sh1106_i2c_128x64_noname_f`, `U8G2_R0` and address 0x3c, matching
the firmware's setup. Its byte callback records complete I2C transactions;
its expected framebuffer comes straight from `u8g2_GetBufferPtr`.

The seven committed JSON fixtures cover synthetic production, error, debug
and geometry screens, plus sleep, inverse display and contrast. They contain
no live captures, coordinates, names or places. All 8192 visible pixels in
each fixture are checked against the Python decoder. Further tests cover
continuation bytes, split commands, hidden columns, dropped transfers,
orientation, reset-time BOOT release, PNG CRC/decompression, atomic output,
rate limiting and the terminal viewer.

In Git Bash on Windows, or a Linux machine with a C/C++ compiler:

```sh
# U8G2_DIR defaults to ~/Documents/Arduino/libraries/U8g2.
# CXX may be a multiword command such as: python -m ziglang c++
bash tests/run_oled_tests.sh
```

The script generates fixtures and immediately runs their Python checks.
Only fixture generation needs a compiler and U8g2; consuming the committed
fixtures on Windows or WSL does not:

```sh
python -m unittest discover -s tests -p 'test_oled*.py' -v
python -m unittest discover -s tests -p test_board_sim.py -v
```
