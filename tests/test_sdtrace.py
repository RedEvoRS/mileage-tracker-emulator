"""Tests for tools/sdtrace.py and the replay pinning options (no emulator required)."""

from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

import power_cut_soak as soak  # noqa: E402
import sdtrace  # noqa: E402


def hexbytes(data: bytes) -> str:
    return "".join(f"\\x{b:02x}" for b in data)


def seek(pid, ts, fd, off):
    return f"{pid} {ts:.6f} lseek({fd}, {off}, SEEK_SET) = {off}"


def write(pid, ts, fd, data, truncated=False):
    return f'{pid} {ts:.6f} write({fd}, "{hexbytes(data)}"{"..." if truncated else ""}, {len(data)}) = {len(data)}'


class TraceTests(unittest.TestCase):
    def test_parses_seek_then_write_and_advances_the_position(self):
        reader = sdtrace.TraceReader(Path("unused"))
        out = reader.parse([
            seek(10, 100.5, 7, 1024), write(10, 100.6, 7, b"\x00" * 8),
            write(10, 100.7, 7, b"RRaA" + b"\x01" * 4),
            write(10, 100.8, 9, b"ignored"),   # fd that was never seeked
        ])
        self.assertEqual([(w.lba, w.zero_head, w.head) for w in out],
                         [(2, True, "0000000000000000"), (2, False, "5252614101010101")])

    def test_multi_sector_write_counts_sectors_and_truncated_flag(self):
        reader = sdtrace.TraceReader(Path("unused"))
        data = b"\x01" * 1024
        out = reader.parse([seek(1, 5.0, 3, 0), write(1, 5.1, 3, data[:40], True).replace(", 40)", ", 1024)").replace("= 40", "= 1024")])
        self.assertEqual((out[0].lba, out[0].sectors, out[0].truncated), (0, 2, True))

    def test_poll_reads_only_new_complete_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sd-writes.tr"
            first = seek(1, 1.0, 4, 512) + "\n" + write(1, 1.1, 4, b"\x00" * 8)
            path.write_text(first[:-9], encoding="utf-8")        # a line cut in half
            reader = sdtrace.TraceReader(path)
            self.assertEqual(reader.poll(), [])
            path.write_text(first + "\n" + write(1, 1.2, 4, b"abc") + "\n", encoding="utf-8")
            got = reader.poll()
            self.assertEqual([w.lba for w in got], [1, 1])   # the position advances by bytes written
            self.assertEqual(reader.poll(), [])

    def test_summary_lists_reserved_writes_and_the_writes_after_the_reseat(self):
        writes = [sdtrace.CardWrite(9.9, 2088, 1, False, "00", False),
                  sdtrace.CardWrite(10.2, 0, 1, True, "0000000000000000", False),
                  sdtrace.CardWrite(10.3, 1, 1, False, "5252614100000000", False)]
        out = sdtrace.summarize_around(writes, 10.0, 10.0, reserved=32)
        self.assertEqual(out["reserved_write_count"], 1)   # sector 1 (FSInfo) is expected
        self.assertEqual(out["reserved_writes"][0]["lba"], 0)
        self.assertEqual(out["writes_after_count"], 2)
        self.assertEqual(out["writes_before"][0]["lba"], 2088)

    def test_reserved_sectors_reads_the_boot_sector(self):
        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / "sd.img"
            boot = bytearray(512)
            boot[14:16] = (1170).to_bytes(2, "little")
            boot[510:512] = b"\x55\xaa"
            image.write_bytes(bytes(boot))
            self.assertEqual(sdtrace.reserved_sectors(image), 1170)
            image.write_bytes(b"\x00" * 512)               # a zeroed boot sector falls back
            self.assertEqual(sdtrace.reserved_sectors(image), 64)


class ForceSpecTests(unittest.TestCase):
    def test_force_options_pin_phase_variant_and_cycle_offsets(self):
        spec = soak.plan_cycle(5, {"s": 1.0})
        args = SimpleNamespace(force_phase="upload_delete", force_variant="v", force_offsets=[0.1, 0.2],
                               reseat_on_write=[2, 5])
        first, second, third = (soak.force_spec(spec, args, n) for n in (1, 2, 3))
        self.assertEqual((first.submode, first.variant, first.absent_s), ("upload_delete", "v", 0.0))
        self.assertEqual((first.offset_s, second.offset_s, third.offset_s), (0.1, 0.2, 0.1))
        self.assertEqual((first.reseat_after_writes, second.reseat_after_writes, third.reseat_after_writes), (2, 5, 2))

    def test_other_cycle_types_and_unset_options_are_unchanged(self):
        spec = soak.plan_cycle(5, {"s": 1.0})
        self.assertEqual(soak.force_spec(spec, SimpleNamespace(), 1), spec)
        other = soak.plan_cycle(5, {"a": 1.0})
        self.assertEqual(soak.force_spec(other, SimpleNamespace(force_phase="ack_write"), 1), other)


if __name__ == "__main__":
    unittest.main()
