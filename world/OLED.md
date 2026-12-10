# SH1106 OLED Model and Real U8g2 Build Recipe

`world/sh1106_panel.h` (`emu::Sh1106Panel`) models the LilyGO T-Beam
Supreme's SH1106 128x64 I2C OLED at address `0x3C` on `Wire`. The emulator
board process compiles the real **U8g2 2.36.18** library (the version CI pins)
in place of `firmware/host_test/display_stubs/` and forwards each completed
`Wire` transaction for `0x3C` to `Sh1106Panel::onI2cWrite`.

## Compiling Real U8g2 for the Board Build

Point `U8G2_DIR` to the U8g2 2.36.18 library root (default:
`~/Documents/Arduino/libraries/U8g2`). Do **not** pass
`-I firmware/host_test/display_stubs`; pass `-isystem "$U8G2_DIR/src"` instead
so `<U8g2lib.h>` resolves to the real library without triggering project
warnings.

### Exact source list

1. **C core (compile as C, not C++):** all 131 files in `$U8G2_DIR/src/clib/*.c`.
   `u8g2_d_setup.c` references every `u8x8_d_*` display driver symbol, so
   compiling all `src/clib/*.c` into a cached build directory (e.g.
   `build/u8g2_clib/*.o`) matches Arduino's library build and avoids
   linker errors on COFF (`lld-link`) and ELF toolchains alike.
2. **Arduino C++ wrapper (compile as C++):**
   - `$U8G2_DIR/src/U8x8lib.cpp`
   - `$U8G2_DIR/src/U8g2lib.cpp` (optional unless `writeBufferPBM`/`XBM` are used)

### Flags

Compile U8g2 sources as third-party code with `-w`, keeping strict flags
(`-std=gnu++20 -O1 -Wall -Wextra -Werror -UNDEBUG`) for emulator and firmware
sources:

```bash
# 1. U8g2 C core (compile as C)
"$CC" -w -O1 -ffunction-sections -fdata-sections \
    -DARDUINO=100 -I"$U8G2_DIR/src/clib" \
    -c "$src" -o "$obj"

# 2. U8g2 Arduino C++ wrapper (compile as C++)
"$CXX" -std=gnu++20 -O1 -w -ffunction-sections -fdata-sections \
    -DARDUINO=100 -DU8X8_NO_HW_SPI -DU8X8_NO_HW_I2C \
    -include firmware/host_test/assertions_enabled.h \
    -I firmware/host_test/stubs -I"$U8G2_DIR/src" \
    -c "$U8G2_DIR/src/U8x8lib.cpp" -o "$build/U8x8lib.o"

"$CXX" -std=gnu++20 -O1 -w -ffunction-sections -fdata-sections \
    -DARDUINO=100 -DU8X8_NO_HW_SPI -DU8X8_NO_HW_I2C \
    -include firmware/host_test/assertions_enabled.h \
    -I firmware/host_test/stubs -I"$U8G2_DIR/src" \
    -c "$U8G2_DIR/src/U8g2lib.cpp" -o "$build/U8g2lib.o"

# 3. Board binary link (add -Wl,--gc-sections to strip unused drivers/fonts)
```

**ABI requirement (`-DARDUINO=100` on C and C++):** `clib/u8x8.h` defines
`U8X8_USE_PINS` whenever `ARDUINO` is defined, adding `uint8_t pins[U8X8_PIN_CNT]`
to `struct u8x8_struct` (the first member of `struct u8g2_struct`). Both
`src/clib/*.c` and every C++ translation unit including `U8g2lib.h` **must**
use the same `-DARDUINO=100` (or `-DU8X8_USE_PINS`) setting; mixing them shifts
every `u8g2_t` field after `u8x8` and crashes at runtime.

**Why `-DU8X8_NO_HW_SPI -DU8X8_NO_HW_I2C`:** `production_display.h` and
`debug_display.h` construct `U8G2_SH1106_128X64_NONAME_F_HW_I2C` (whose
constructor registers `u8x8_byte_arduino_hw_i2c`), then immediately overwrite
`getU8x8()->byte_cb` with `productionOledByte` / `debugOledByte` before
`initDisplay()`. Disabling U8g2's unused stock hardware SPI/I2C bodies keeps
`u8x8_byte_arduino_hw_i2c` defined as a no-op stub for linking while avoiding
extra `SPI` and `Wire` stub requirements.

## Feasibility Check: Stub Additions Needed

Tested in an external throwaway build compiling real `U8x8lib.cpp`,
`U8g2lib.cpp`, `U8g2lib.h`, `firmware/04_trip_logger/production_display.h`, and
`firmware/04_trip_logger/debug_display.h` against `firmware/host_test/stubs/`
and linking with `Sh1106Panel`.

### Minimal additions required (with `-DARDUINO=100 -DU8X8_NO_HW_SPI -DU8X8_NO_HW_I2C`)

1. **`firmware/host_test/stubs/Print.h` (new header):** unconditionally
   included by `U8x8lib.h` and `U8g2lib.h` when `ARDUINO` is defined (`U8X8`
   and `U8G2` inherit from `Print`):
   ```cpp
   #pragma once
   #include <cstddef>
   #include <cstdint>
   class Print {
   public:
       virtual ~Print() = default;
       virtual size_t write(uint8_t) = 0;
       virtual size_t write(const uint8_t* buffer, size_t size) {
           size_t n = 0;
           while (size--) n += write(*buffer++);
           return n;
       }
       size_t print(const char* s) {
           size_t n = 0;
           while (s && *s) n += write(static_cast<uint8_t>(*s++));
           return n;
       }
   };
   ```
2. **`yield()` in `arduino_stub.h` (or `Arduino.h`):** called by
   `U8x8lib.cpp` (`u8x8_gpio_and_delay_arduino`) and `U8g2lib.cpp`
   (`u8g2_print_callback`):
   ```cpp
   inline void yield() {}
   ```
3. **`<cassert>` availability when compiling `U8x8lib.cpp` / `U8g2lib.cpp`:**
   `arduino_stub.h` calls `assert(...)` without `#include <cassert>` itself
   (host tests rely on `-include assertions_enabled.h`). Either add
   `#include <cassert>` to `arduino_stub.h` or force-include
   `assertions_enabled.h` when compiling the U8g2 C++ wrappers.

### Extra stubs needed only if `-DU8X8_NO_HW_I2C` / `-DU8X8_NO_HW_SPI` are omitted

- **Without `-DU8X8_NO_HW_I2C`:** `TwoWire::begin()` zero-argument overload (or
  default arguments `bool begin(int a = -1, int b = -1, uint32_t = 0)`) in
  `arduino_stub.h`; plus `void TwoWire::setClock(uint32_t)` if `ARDUINO >= 10600`
  without `-DU8X8_DO_NOT_SET_WIRE_CLOCK`.
- **Without `-DU8X8_NO_HW_SPI`:** global `extern SPIClass SPI;` (with
  definition), `SPI_MODE0`..`SPI_MODE3`, `SPI_CLOCK_DIV2`/`4`/`8`, `MSBFIRST`,
  and `SPIClass` methods `uint8_t transfer(uint8_t)`,
  `void setClockDivider(uint8_t)`, `void setDataMode(uint8_t)`,
  `void setBitOrder(uint8_t)` (and for `ARDUINO >= 10600`: `SPISettings` plus
  `beginTransaction`/`endTransaction`).

## Wiring `Sh1106Panel` into the Board Process

- Call `panel.powerOn()` on board power-up / PMU rail enable.
- In `TwoWire::transaction`, when `&wire == &Wire && wire.address == 0x3C`:
  - On simulated ACK (return `0`), call `panel.onI2cWrite(wire.tx.data(), wire.tx.size())`.
    Note that the firmware's startup probe sends an empty transaction (`len == 0`),
    which `onI2cWrite` treats as a no-op.
  - On simulated bus error/NACK (non-zero return), do **not** call `onI2cWrite`;
    the panel keeps its previous RAM and picture.
- Note that `u8x8_d_helper_display_init()` calls `delay(100)` three times
  (300 ms reset pulse/wait via `u8x8_gpio_and_delay_arduino`) even with
  `U8X8_PIN_NONE`.

## Standalone OLED Tests

From the repository root in Git Bash:

```bash
bash tests/run_oled_tests.sh
```

Set `CXX` (and optionally `CC`, `U8G2_DIR`, `PYTHON`) as documented in
`firmware/host_test/README.md`. Outputs go under `build/`, including
`build/sample_oled.png`.
