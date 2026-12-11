# SD wire trace: did the firmware ask for that write?

When a card image shows a write nobody expected, this kit answers whether the
firmware's SD driver asked for it or the emulator made it on its own. It was
built to settle the sector-0 zero write after a card swap (see "Card swaps and
the boot sector" in the top-level README).

**The build it makes is for the emulator only. Never flash it to a board.** It
lives in a scratch copy of the tracker; nothing here changes the tracker repo.

## What you need

- A scratch copy of the tracker checkout, for example `~/emu-tracker-e39`
  (`cp -a` of the checkout you already use with `--tracker-dir`).
- The Linux `arduino-cli` with the pinned ESP32 core, as for the soak builds.
- ESP-EMU run under `strace` so the image writes are logged. The soak README
  section "Replay aids" has the exact `strace` command; pass the wrapper with
  `--esp-emu`.

## Steps

1. Patch a copy of the core's SD library into a throwaway sketchbook. The core
   itself is not touched.

   ```bash
   python3 tools/sdwire/make_sketchbook.py ~/e39-sketchbook ~/Arduino/libraries
   ```

2. Add the hook to the scratch tracker's sketch folder:

   ```bash
   cp tools/sdwire/sd_wire_trace.cpp ~/emu-tracker-e39/firmware/04_trip_logger/
   ```

3. Run the soak (or the runner) with the patched sketchbook and the scratch
   tracker, with the write log on:

   ```bash
   ARDUINO_DIRECTORIES_USER=~/e39-sketchbook EMU_BUILD_ROOT=~/emu-build/e39 \
   python3 tools/power_cut_soak.py --only-type s --force-variant v --quick \
       --reseat-hold-ms 0 --tracker-dir ~/emu-tracker-e39 --esp-emu <strace wrapper> ...
   ```

   Every write step now prints an `E39` line on the serial console (the format
   is at the top of `sd_wire_trace.cpp`).

4. Compare the serial lines with the image writes for a board:

   ```bash
   python3 tools/sdwire/sd_wire_crosscheck.py state/<board>
   ```

   "Image writes the firmware never asked for" is the emulator's own doing. The
   script exits 1 when there is one. Firmware data blocks without an image write
   are normal: the card was out, or the swap swallowed the block. The summary
   also counts serial lines lost to overflow, so a missing request cannot hide
   behind a dropped line.

The first line of a write is `W` (what FatFs asked for), then `C` (the command
that went out on SPI), then `D` (the data block) and `R` (the card's reply; `5`
means accepted, `31` means nothing answered). A swap shows up as a `C` followed
by a `D` that gets `R 31`.
