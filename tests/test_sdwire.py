"""Tests for tools/sdwire (SD driver hook helpers); no emulator, compiler or tracker checkout needed."""

import contextlib
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for folder in (ROOT / "tools", ROOT / "tools/sdwire"):
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))

import make_sketchbook  # noqa: E402
import sd_wire_crosscheck as crosscheck  # noqa: E402
import sdtrace  # noqa: E402

STAMP = "2026-12-11T00:00:00.000+00:00 [serial] E39"


def e39(seq, kind, a, b, c):
    return f"{STAMP} {seq} {seq * 100} {kind} {a} {b} {c}"


def write(sector, zero=False):
    return sdtrace.CardWrite(ts=1.0, lba=sector, sectors=1, zero_head=zero, head="00", truncated=False)


class CrosscheckTests(unittest.TestCase):
    def test_blocks_follow_their_command_and_multi_block_writes_advance(self):
        blocks, seen, lost = crosscheck.parse_e39([
            e39(1, "W", 2100, 1, 0), e39(2, "C", 24, 2100, 3), e39(3, "D", 254, "6373227b", 0), e39(4, "R", 5, 0, 0),
            e39(5, "C", 25, 40, 3), e39(6, "D", 252, "0", 1), e39(7, "D", 252, "0", 1),
            "not an E39 line",
        ])
        self.assertEqual([(b.lba, b.command) for b in blocks], [(2100, 24), (40, 25), (41, 25)])
        self.assertEqual((seen, lost), (7, 0))

    def test_non_sdhc_cards_use_byte_addresses_and_gaps_count_as_lost_lines(self):
        blocks, _, lost = crosscheck.parse_e39([
            e39(1, "C", 24, 4096, 2), e39(2, "D", 254, "0", 1),
            e39(5, "C", 24, 7, 3),  # lines 3 and 4 never arrived
            e39(1, "C", 24, 9, 3),  # a new boot restarts the counter: not a gap
        ])
        self.assertEqual([b.lba for b in blocks], [8])
        self.assertEqual(lost, 2)

    def test_image_writes_without_a_firmware_block_are_reported(self):
        blocks = [crosscheck.WireBlock(lba, 24, i) for i, lba in enumerate((32, 1056, 2088, 2089), 1)]
        # 1056 was never persisted (card swapped), and a zero write to sector 0 appears from nowhere.
        stray = crosscheck.unmatched_writes([write(32), write(0, zero=True), write(2088), write(2089)], blocks)
        self.assertEqual([w.lba for w in stray], [0])
        self.assertEqual(crosscheck.unmatched_writes([write(32), write(2089)], blocks), [])
        # A lost serial line leaves one write unexplained, not every write after it.
        many = [crosscheck.WireBlock(lba, 24, i) for i, lba in enumerate(range(100, 200), 1)]
        writes = [write(lba) for lba in range(100, 200)] + [write(150)]
        self.assertEqual([w.lba for w in crosscheck.unmatched_writes(writes, many)], [150])
        missing = many[:20] + many[21:]
        self.assertEqual([w.lba for w in crosscheck.unmatched_writes([write(lba) for lba in range(100, 200)], missing)], [120])

class PatchTests(unittest.TestCase):
    CORE = (
        '#include "esp32-hal-periman.h"\n'
        "    card->spi->writeBytes((uint8_t *)cmdPacket, (cmd == STOP_TRANSMISSION) ? 7 : 6);\n"
        "  card->spi->write(token);\n  card->spi->writeBytes((uint8_t *)buffer, 512);\n  card->spi->write16(crc);\n"
        "  return (card->spi->transfer(0xFF) & 0x1F);\n"
        "DRESULT ff_sd_write(uint8_t pdrv, const uint8_t *buffer, DWORD sector, UINT count) {\n"
        "  ardu_sdcard_t *card = s_cards[pdrv];\n"
        "DSTATUS ff_sd_initialize(uint8_t pdrv) {\n  char token;\n  unsigned int resp;\n  unsigned int start;\n"
    )

    def test_patch_adds_every_hook_and_keeps_the_original_calls(self):
        out = make_sketchbook.patch_source(self.CORE)
        for kind in ("'C'", "'D'", "'R'", "'W'", "'I'"):
            self.assertIn(f"E39({kind}", out)
        self.assertIn("(cmd == STOP_TRANSMISSION) ? 7 : 6);", out)
        self.assertIn("__attribute__((weak))", out)

    def test_patch_refuses_a_core_it_does_not_recognise(self):
        with self.assertRaises(ValueError):
            make_sketchbook.patch_source("int main() { return 0; }\n")
        with self.assertRaises(ValueError):
            make_sketchbook.patch_source(self.CORE + self.CORE)  # ambiguous: every edit occurs twice

    def test_a_folder_the_tool_did_not_make_is_never_wiped(self):
        with tempfile.TemporaryDirectory() as tmp:
            keep = Path(tmp) / "Arduino" / "sketch.ino"
            keep.parent.mkdir()
            keep.write_text("mine", encoding="utf-8")
            argv = ["make_sketchbook.py", str(keep.parent)]
            with mock.patch.object(sys, "argv", argv), mock.patch.object(make_sketchbook, "find_core_sd") as core, \
                    contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                make_sketchbook.main()
            core.assert_not_called()
            self.assertEqual(keep.read_text(encoding="utf-8"), "mine")


if __name__ == "__main__":
    unittest.main()
