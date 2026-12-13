#!/usr/bin/env python3
"""Build a throwaway Arduino sketchbook whose SD library reports every write step.

The ESP32 Arduino core's SD library (`sd_diskio.cpp`) is copied and patched so that
it calls a weak `e39_trace()` hook, defined by `sd_wire_trace.cpp`, at four points:
FatFs write requests, CMD24/CMD25 on the wire, each data block and its response, and
card initialisation. The core itself is not modified. A sketchbook library shadows the
core's copy of the same name.

    python3 tools/sdwire/make_sketchbook.py ~/e39-sketchbook ~/Arduino/libraries

Then build with `ARDUINO_DIRECTORIES_USER=~/e39-sketchbook` and a scratch copy of the
tracker that has `sd_wire_trace.cpp` added to its sketch folder. Those builds are for
the emulator only.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import shutil
import sys

HOOK_DECL = (
    "// E39 diagnostic hook (emulator only): defined by the sketch; weak so the library still links without it.\n"
    'extern "C" void e39_trace(char kind, uint32_t a, uint32_t b, uint32_t c) __attribute__((weak));\n'
    "#define E39(k, a, b, c) do { if (e39_trace) e39_trace((k), (uint32_t)(a), (uint32_t)(b), (uint32_t)(c)); } while (0)\n"
)

# (text that must occur exactly once, replacement)
EDITS = (
    ('#include "esp32-hal-periman.h"\n', '#include "esp32-hal-periman.h"\n' + HOOK_DECL),
    ("    card->spi->writeBytes((uint8_t *)cmdPacket, (cmd == STOP_TRANSMISSION) ? 7 : 6);\n",
     "    if (cmd == WRITE_BLOCK_SINGLE || cmd == WRITE_BLOCK_MULTIPLE) E39('C', cmd, arg, card->type);\n"
     "    card->spi->writeBytes((uint8_t *)cmdPacket, (cmd == STOP_TRANSMISSION) ? 7 : 6);\n"),
    ("  card->spi->write(token);\n  card->spi->writeBytes((uint8_t *)buffer, 512);\n  card->spi->write16(crc);\n"
     "  return (card->spi->transfer(0xFF) & 0x1F);\n",
     "  uint32_t head39 = 0;\n  bool zero39 = true;\n"
     "  for (int i = 0; i < 512; i++) {\n    if (buffer[i]) {\n      zero39 = false;\n      break;\n    }\n  }\n"
     "  memcpy(&head39, buffer, 4);\n"
     "  E39('D', (uint8_t)token, head39, zero39);\n"
     "  card->spi->write(token);\n  card->spi->writeBytes((uint8_t *)buffer, 512);\n  card->spi->write16(crc);\n"
     "  char resp39 = (card->spi->transfer(0xFF) & 0x1F);\n"
     "  E39('R', (uint8_t)resp39, 0, 0);\n"
     "  return resp39;\n"),
    ("DRESULT ff_sd_write(uint8_t pdrv, const uint8_t *buffer, DWORD sector, UINT count) {\n"
     "  ardu_sdcard_t *card = s_cards[pdrv];\n",
     "DRESULT ff_sd_write(uint8_t pdrv, const uint8_t *buffer, DWORD sector, UINT count) {\n"
     "  ardu_sdcard_t *card = s_cards[pdrv];\n"
     "  E39('W', sector, count, card->status);\n"),
    ("DSTATUS ff_sd_initialize(uint8_t pdrv) {\n  char token;\n  unsigned int resp;\n  unsigned int start;\n",
     "DSTATUS ff_sd_initialize(uint8_t pdrv) {\n  char token;\n  unsigned int resp;\n  unsigned int start;\n"
     "  E39('I', pdrv, s_cards[pdrv]->status, 0);\n"),
)


MARKER = ".emu-sdwire-sketchbook"


def patch_source(text: str) -> str:
    """Apply the hook edits; fail loudly if the core's source is not the expected one."""
    for old, new in EDITS:
        if text.count(old) != 1:
            raise ValueError(f"expected exactly one occurrence of: {old.strip().splitlines()[0]!r}")
        text = text.replace(old, new)
    return text


def find_core_sd(core_version: str | None) -> Path:
    base = Path.home() / ".arduino15/packages/esp32/hardware/esp32"
    versions = sorted(p for p in base.glob("*") if (p / "libraries/SD/src/sd_diskio.cpp").is_file())
    if core_version:
        versions = [p for p in versions if p.name == core_version]
    if not versions:
        raise SystemExit(f"No esp32 core with libraries/SD under {base}")
    return versions[-1] / "libraries/SD"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("sketchbook", type=Path, help="Folder to create (one this tool made earlier is replaced)")
    ap.add_argument("libraries", type=Path, nargs="?", default=Path.home() / "Arduino/libraries",
                    help="Existing sketchbook libraries to link in (default ~/Arduino/libraries)")
    ap.add_argument("--core-version", default=None, help="esp32 core version (default: newest installed)")
    args = ap.parse_args()
    target = args.sketchbook.expanduser()
    # Only replace a sketchbook this tool made; never wipe a real one passed by mistake.
    if target.exists() and not (target / MARKER).is_file() and (not target.is_dir() or any(target.iterdir())):
        ap.error(f"{target} exists and was not made by this tool; choose a new folder")
    sd = find_core_sd(args.core_version)
    if target.exists():
        shutil.rmtree(target)
    (target / "libraries").mkdir(parents=True)
    (target / MARKER).write_text("Throwaway sketchbook from tools/sdwire/make_sketchbook.py\n", encoding="utf-8")
    libs = args.libraries.expanduser()
    for lib in sorted(libs.iterdir()) if libs.is_dir() else []:
        if lib.is_dir() and lib.name != "SD":
            (target / "libraries" / lib.name).symlink_to(lib, target_is_directory=True)
    shutil.copytree(sd, target / "libraries/SD")
    source = target / "libraries/SD/src/sd_diskio.cpp"
    source.write_text(patch_source(source.read_text()), encoding="utf-8")
    print(f"Patched {sd} -> {source}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
