"""SH1106 NONAME 128x64 glass, I2C decoder and atomic local frame outputs."""

from pathlib import Path
import struct
import time
import zlib


class SH1106:
    WIDTH, HEIGHT = 128, 64
    ARGUMENTS = {0x20, 0x81, 0x8D, 0xA8, 0xAD, 0xD3, 0xD5, 0xD9, 0xDA, 0xDB}

    def __init__(self):
        self.fail = False
        self.pointer = 0  # board reset interface; not an SH1106 register pointer
        self.revision = 0
        self.power_on()

    def power_on(self):
        self.ram = bytearray(132 * 8)
        self.page = self.column = self.start_line = self.offset = 0
        self.on = self.invert = self.entire = self.remap = self.reverse = False
        self.contrast, self.multiplex = 128, 63
        self.pending = None
        self.unknown = 0
        self.revision += 1

    def power_off(self):
        self.on = False
        self.revision += 1

    def command(self, value):
        if self.pending is not None:
            cmd, self.pending = self.pending, None
            if cmd == 0x81:
                self.contrast = value
            elif cmd == 0xA8:
                self.multiplex = value & 63
            elif cmd == 0xD3:
                self.offset = value & 63
        elif value in self.ARGUMENTS:
            self.pending = value
        elif value < 0x10:
            self.column = (self.column & 0xF0) | value
        elif value < 0x20:
            self.column = (self.column & 15) | ((value & 15) << 4)
        elif 0x40 <= value <= 0x7F:
            self.start_line = value & 63
        elif 0xB0 <= value <= 0xB7:
            self.page = value & 7
        elif value in (0xA0, 0xA1):
            self.remap = value == 0xA1
        elif value in (0xC0, 0xC8):
            self.reverse = value == 0xC8
        elif value in (0xA4, 0xA5):
            self.entire = value == 0xA5
        elif value in (0xA6, 0xA7):
            self.invert = value == 0xA7
        elif value in (0xAE, 0xAF):
            self.on = value == 0xAF
        elif value not in (0x2E, 0xE3, 0x30, 0x31, 0x32, 0x33):
            self.unknown += 1

    def transact(self, data=b"", count=0):
        # Only successfully delivered writes call this method. Co and D/C are
        # I2C control bits, including mixed single-byte and streaming payloads.
        pos = 0
        while pos < len(data):
            control = data[pos]
            pos += 1
            if control & 63:
                self.unknown += 1
                break
            end = min(pos + 1, len(data)) if control & 128 else len(data)
            for value in data[pos:end]:
                if control & 64:
                    if self.column < 132:
                        self.ram[self.page * 132 + self.column] = value
                        self.column += 1
                else:
                    self.command(value)
            pos = end
        if data:
            self.revision += 1
        return b"\xff" * count

    def pixels(self):
        result = bytearray(128 * 64)
        if not self.on:
            return bytes(result)
        for y in range(64):
            scan = ((y if self.reverse else 63 - y) - self.offset) % 64
            if scan > self.multiplex:
                continue
            row = (scan + self.start_line) % 64
            for x in range(128):
                col = (x if self.remap else 127 - x) + 2
                lit = (self.ram[(row // 8) * 132 + col] >> (row % 8)) & 1
                result[y * 128 + x] = 1 if self.entire else lit ^ self.invert
        return bytes(result)


def terminal(pixels):
    """One terminal cell per column and pair of rows, preserving every pixel."""
    glyphs = " ▀▄█"
    return "\n".join("".join(glyphs[pixels[y * 128 + x] +
                                             2 * pixels[(y + 1) * 128 + x]]
                             for x in range(128)) for y in range(0, 64, 2)) + "\n"


def png(pixels, contrast=255, scale=4):
    def chunk(kind, payload):
        return (struct.pack(">I", len(payload)) + kind + payload +
                struct.pack(">I", zlib.crc32(kind + payload)))

    rows = bytearray()
    for y in range(64):
        # Contrast zero is the controller's minimum drive, not display-off.
        row = b"\0" + bytes(v for x in pixels[y * 128:(y + 1) * 128]
                             for v in [max(1, contrast) if x else 0] * scale)
        rows.extend(row * scale)
    header = struct.pack(">IIBBBBB", 128 * scale, 64 * scale, 8, 0, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) +
            chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


def atomic_write(path, data):
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_bytes(data)
    temporary.replace(path)


class FrameOutput:
    """Text follows changed pixels; PNG catches the latest change at <=5 Hz."""
    def __init__(self, panel, directory):
        self.panel, self.directory = panel, Path(directory)
        self.seen = -1
        self.text_pixels = self.png_key = None
        self.latest = bytes(8192)
        self.next_png = 0

    def flush(self, now=None):
        now = time.monotonic() if now is None else now
        if self.seen != self.panel.revision:
            self.latest = self.panel.pixels()
            self.seen = self.panel.revision
            self.directory.mkdir(parents=True, exist_ok=True)
            if self.latest != self.text_pixels:
                atomic_write(self.directory / "oled.txt", terminal(self.latest).encode("utf-8"))
                self.text_pixels = self.latest
        key = (self.latest, self.panel.contrast)
        if key != self.png_key and now >= self.next_png:
            atomic_write(self.directory / "oled.png", png(*key))
            self.png_key = key
            self.next_png = now + 0.2
