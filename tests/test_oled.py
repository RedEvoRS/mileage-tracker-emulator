"""Pixel oracles captured from U8g2, plus protocol and output regression tests."""

import importlib.util
import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "esp-emu"))
from sh1106 import FrameOutput, SH1106, png, terminal

SPEC = importlib.util.spec_from_file_location("board_sim", ROOT / "esp-emu/board_sim.py")
board_sim = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(board_sim)
FIXTURES = Path(__file__).parent / "fixtures/oled"


def replay(name, panel=None):
    panel = panel or SH1106()
    fixture = json.loads((FIXTURES / (name + ".json")).read_text())
    for tx in fixture["transactions"]:
        panel.transact(bytes.fromhex(tx))
    return panel, fixture


class OledTests(unittest.TestCase):
    def test_u8g2_pixel_exact(self):
        files = sorted(FIXTURES.glob("*.json"))
        self.assertEqual(len(files), 7)
        for path in files:
            with self.subTest(screen=path.stem):
                panel, fixture = replay(path.stem)
                framebuffer = bytes.fromhex(fixture["framebuffer"])
                expected = bytes(((framebuffer[(y // 8) * 128 + x] >> (y % 8)) & 1) ^
                                 fixture["invert"] if fixture["on"] else 0
                                 for y in range(64) for x in range(128))
                self.assertEqual(panel.pixels(), expected)
                self.assertEqual(panel.contrast, fixture["contrast"])
                self.assertEqual(panel.unknown, 0)
                print(f"PASS: {path.stem}, all 8192 pixels match U8g2")

    def test_mixed_control_split_argument_margins_and_addressing(self):
        panel = SH1106()
        panel.transact(bytes.fromhex("80a180c880af8081805a80b080108002c001400204"))
        self.assertEqual(panel.contrast, 0x5A)
        self.assertEqual([panel.pixels()[y * 128 + x] for x, y in ((0, 0), (1, 1), (2, 2))],
                         [1, 1, 1])
        panel.transact(b"\0\x81")
        panel.transact(b"\0\x33")
        self.assertEqual(panel.contrast, 0x33)
        before = panel.pixels()
        panel.transact(bytes.fromhex("00b11000"))
        panel.transact(bytes.fromhex("40ffff"))  # hidden columns 0/1
        panel.transact(bytes.fromhex("00b11802"))
        panel.transact(bytes.fromhex("40aa557788"))  # clamp at column 132
        self.assertEqual(panel.pixels(), before)
        panel.transact(bytes.fromhex("0041"))
        self.assertEqual(panel.pixels()[63 * 128], 1)
        panel.transact(bytes.fromhex("0040d305"))
        self.assertEqual(panel.pixels()[5 * 128], 1)
        panel.transact(bytes.fromhex("00d300a801"))
        self.assertEqual(panel.pixels()[2 * 128 + 2], 0)
        panel.transact(bytes.fromhex("00a8 3f a5 a7"))
        self.assertEqual(sum(panel.pixels()), 8192)  # entire overrides inverse
        panel.transact(bytes.fromhex("00ae"))
        self.assertEqual(sum(panel.pixels()), 0)

    def test_sleep_wake_flip_and_dropped_transfer(self):
        panel, _ = replay("production")
        before = panel.pixels()
        panel.transact(bytes.fromhex("00ae"))
        self.assertFalse(any(panel.pixels()))
        panel.transact(bytes.fromhex("00af"))
        self.assertEqual(panel.pixels(), before)
        panel.transact(bytes.fromhex("00a0c0"))
        self.assertEqual(panel.pixels(), before[::-1])
        board = board_sim.Board()
        board.oled = panel
        board.devices[(0, 0x3C)] = panel

        class Sink:
            def sendall(self, data):
                pass

        cosim = board_sim.Cosim(Sink(), board)
        panel.fail = True
        image = panel.pixels()
        request = board_sim.uint(1, 10) + board_sim.blob(2, board_sim.uint(2, 0x3C) +
                                                        board_sim.blob(3, b"\0\xae"))
        cosim.message({7: request})
        self.assertEqual(panel.pixels(), image)
        panel.fail = False
        cosim.message({7: request})
        self.assertFalse(any(panel.pixels()))

    def test_atomic_text_png_rate_limit_and_viewer(self):
        panel, _ = replay("production")
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            output = FrameOutput(panel, directory)
            output.flush(0)
            text = (directory / "oled.txt").read_text(encoding="utf-8")
            self.assertEqual(text, terminal(panel.pixels()))
            first = (directory / "oled.png").read_bytes()
            panel.transact(bytes.fromhex("00a7"))
            output.flush(0.1)
            self.assertNotEqual((directory / "oled.txt").read_text(encoding="utf-8"), text)
            self.assertEqual((directory / "oled.png").read_bytes(), first)
            output.flush(0.2)
            self.assertNotEqual((directory / "oled.png").read_bytes(), first)
            modified = (directory / "oled.txt").stat().st_mtime_ns
            output.flush(1)
            self.assertEqual((directory / "oled.txt").stat().st_mtime_ns, modified)
            self.assertEqual(sorted(p.name for p in directory.iterdir()), ["oled.png", "oled.txt"])
            result = subprocess.run([sys.executable, str(ROOT / "esp-emu/oled_view.py"),
                                     str(directory), "--once"], capture_output=True, check=True)
            self.assertEqual(result.stdout.decode("utf-8").replace("\r\n", "\n"),
                             (directory / "oled.txt").read_text(encoding="utf-8"))

    def test_png_crc_pixels_and_contrast(self):
        panel, _ = replay("production")
        for contrast in (0, 42, 255):
            data = png(panel.pixels(), contrast, scale=1)
            self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n")
            pos, compressed = 8, bytearray()
            while pos < len(data):
                length, kind = struct.unpack_from(">I4s", data, pos)
                payload = data[pos + 8:pos + 8 + length]
                self.assertEqual(struct.unpack_from(">I", data, pos + 8 + length)[0],
                                 zlib.crc32(kind + payload))
                if kind == b"IDAT":
                    compressed.extend(payload)
                pos += 12 + length
            raw = zlib.decompress(compressed)
            actual = bytes(raw[y * 129 + x + 1] for y in range(64) for x in range(128))
            self.assertEqual(actual, bytes(max(1, contrast) if p else 0 for p in panel.pixels()))


if __name__ == "__main__":
    unittest.main()
