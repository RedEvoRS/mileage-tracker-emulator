"""Unit tests for the offline FAT32 checker (tools/fatcheck.py)."""

import contextlib
import io
import json
from pathlib import Path
import struct
import sys
import tempfile
import unittest
import zlib
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
for folder in (ROOT / "esp-emu", ROOT / "tools"):
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))

import fatcheck  # noqa: E402
import mkfat32  # noqa: E402


def _make_dir_entry(name83: bytes, attr: int, first_clus: int, size: int = 0) -> bytes:
    assert len(name83) == 11
    entry = bytearray(32)
    entry[0:11] = name83
    entry[11] = attr
    struct.pack_into("<H", entry, 20, (first_clus >> 16) & 0xFFFF)
    struct.pack_into("<H", entry, 26, first_clus & 0xFFFF)
    struct.pack_into("<I", entry, 28, size)
    return bytes(entry)


class FatLayout:
    """Tiny helper to mutate a mkfat32-generated image cleanly in tests."""

    def __init__(self, path: Path):
        self.path = path
        with path.open("rb") as f:
            bpb = f.read(512)
        self.bps = struct.unpack_from("<H", bpb, 11)[0]
        self.spc = bpb[13]
        self.reserved = struct.unpack_from("<H", bpb, 14)[0]
        self.fat_sz = struct.unpack_from("<I", bpb, 36)[0]
        self.root_clus = struct.unpack_from("<I", bpb, 44)[0]
        self.fat0_off = self.reserved * self.bps
        self.fat1_off = (self.reserved + self.fat_sz) * self.bps
        self.data_off = (self.reserved + 2 * self.fat_sz) * self.bps
        self.cluster_bytes = self.spc * self.bps

    def set_fat(self, index: int, value: int, *, copies: tuple[int, ...] = (0, 1)) -> None:
        raw = struct.pack("<I", value)
        with self.path.open("r+b") as f:
            for copy in copies:
                base = self.fat0_off if copy == 0 else self.fat1_off
                f.seek(base + index * 4)
                f.write(raw)

    def write_fat_sector0(self, sector: bytes, *, copies: tuple[int, ...] = (0, 1)) -> None:
        assert len(sector) == 512
        with self.path.open("r+b") as f:
            for copy in copies:
                base = self.fat0_off if copy == 0 else self.fat1_off
                f.seek(base)
                f.write(sector)

    def write_cluster(self, clus: int, data: bytes) -> None:
        padded = data.ljust(self.cluster_bytes, b"\x00")[:self.cluster_bytes]
        with self.path.open("r+b") as f:
            f.seek(self.data_off + (clus - 2) * self.cluster_bytes)
            f.write(padded)


class FatCheckTests(unittest.TestCase):
    def test_nearly_full_card_is_sound_and_has_the_space_asked_for(self):
        with tempfile.TemporaryDirectory() as tmp:
            for size_mib, free_kib in ((36, 0), (64, 24), (256, 100)):
                image = Path(tmp) / "sd.img"
                with self.subTest(size_mib=size_mib), contextlib.redirect_stdout(io.StringIO()):
                    mkfat32.create_fat32(str(image), size_mib, free_kib=free_kib)
                    report = fatcheck.check_image(image)
                    self.assertEqual(report.status, "ok", report)
                    reader = mkfat32.Fat32Reader(str(image))
                    try:
                        clusters = (size_mib * 1024 * 1024 - reader.data_start) // reader.cluster_bytes
                        reader.f.seek(reader.fat_start)
                        fat = struct.unpack(f"<{clusters + 2}I", reader.f.read((clusters + 2) * 4))
                        free = fat.count(0)
                        self.assertEqual(free, free_kib * 1024 // reader.cluster_bytes)
                        first_free = fat.index(0) if free else 0xFFFFFFFF  # that means unknown
                        for sector in (1, 7):  # FSInfo and its backup
                            self.assertEqual(struct.unpack_from("<II", reader._read_sector(sector), 488), (free, first_free))
                        self.assertEqual([(p, s) for p, _d, _c, s in reader.walk()],
                                         [("/FILLER.BIN", (clusters - 1 - free) * reader.cluster_bytes)])
                    finally:
                        reader.close()
            with self.assertRaisesRegex(ValueError, "free_kib"):
                mkfat32.create_fat32(str(Path(tmp) / "sd.img"), 36, free_kib=40 * 1024)

    def test_signature_782_recovers_ack_crc_and_directory_on_wiped_fat(self):
        with tempfile.TemporaryDirectory() as tmp:
            img, lay = self._fresh_image(tmp)
            self.assertFalse(fatcheck.signature_782(img)["full_match"])
            lay.write_cluster(lay.root_clus, _make_dir_entry(b"DIAG       ", 0x10, 3))
            lay.write_cluster(3, _make_dir_entry(b"ACK-1      ", 0x20, 0))
            with img.open("r+b") as f:
                f.seek(9 * 512)
                f.write(bytes(lay.data_off - 9 * 512))
            ack = bytearray(512)
            ack[:4] = b"ELG2"
            struct.pack_into("<Q", ack, 8, 1)
            struct.pack_into("<Q", ack, 32, 477)
            struct.pack_into("<I", ack, 76, zlib.crc32(ack[:76]))
            struct.pack_into("<II", ack, 0, 0, 0x7FFFFFFF)
            lay.write_fat_sector0(ack)
            sig = fatcheck.signature_782(img)
            self.assertEqual(sig["fat_region_zeroed"], 1)
            self.assertTrue(sig["full_match"], sig)
            self.assertFalse(sig["ack_crc_as_is"])
            self.assertTrue(sig["ack_crc_restored_header"])
            ack[20] ^= 1
            lay.write_fat_sector0(ack)
            self.assertFalse(fatcheck.signature_782(img)["ack_record_in_fat"])
            self.assertFalse(fatcheck.signature_782(img)["full_match"])

    def _fresh_image(self, tmp: str) -> tuple[Path, FatLayout]:
        img = Path(tmp) / "card.img"
        with patch("builtins.print"):
            mkfat32.create_fat32(str(img), size_mib=36, spc=1)
        return img, FatLayout(img)

    def test_signature_782_reads_an_intact_ack_record_as_is(self):
        with tempfile.TemporaryDirectory() as tmp:
            img, lay = self._fresh_image(tmp)
            lay.write_cluster(lay.root_clus, _make_dir_entry(b"DIAG       ", 0x10, 3))
            lay.write_cluster(3, _make_dir_entry(b"ACK-1      ", 0x20, 0))
            ack = bytearray(512)
            ack[:4] = b"ELG2"
            struct.pack_into("<Q", ack, 8, 1)
            struct.pack_into("<I", ack, 76, zlib.crc32(ack[:76]))
            lay.write_fat_sector0(bytes(ack))
            sig = fatcheck.signature_782(img)
            self.assertTrue(sig["ack_crc_as_is"], sig)
            self.assertTrue(sig["ack_record_in_fat"])
            self.assertTrue(sig["diag_single_ack_cluster0"])
            self.assertTrue(sig["full_match"], sig)  # a fresh card has an all-zero FAT region

    def test_signature_requires_four_independent_features(self):
        with tempfile.TemporaryDirectory() as tmp:
            img, lay = self._fresh_image(tmp)
            healthy = fatcheck.signature_782(img)
            self.assertFalse(healthy["full_match"])
            self.assertFalse(healthy["fat0_overwritten_both"])
            lay.write_cluster(lay.root_clus, _make_dir_entry(b"DIAG       ", 0x10, 3))
            lay.write_cluster(3, _make_dir_entry(b"ACK-1      ", 0x20, 0))
            sector = bytearray(512)
            sector[:4] = b"ELG2"
            struct.pack_into("<Q", sector, 8, 1)
            struct.pack_into("<I", sector, 76, zlib.crc32(sector[:76]))
            struct.pack_into("<II", sector, 0, 0, 0x7fffffff)
            lay.write_fat_sector0(sector)
            sig = fatcheck.signature_782(img)
            self.assertTrue(sig["full_match"], sig)
            self.assertFalse(sig["ack_crc_as_is"])
            self.assertTrue(sig["ack_crc_restored_header"])
            sector[30] ^= 1
            lay.write_fat_sector0(sector)
            sig = fatcheck.signature_782(img)
            self.assertFalse(sig["full_match"])
            self.assertFalse(sig["ack_record_in_fat"])

    def test_clean_blank_and_populated_images_are_ok(self):
        with tempfile.TemporaryDirectory() as tmp:
            img, lay = self._fresh_image(tmp)
            rep = fatcheck.check_image(img)
            self.assertEqual(rep.status, "ok")
            self.assertEqual(rep.damaged, [])
            self.assertEqual(rep.benign, [])
            self.assertEqual(rep.dirs_checked, 1)
            self.assertEqual(rep.files_checked, 0)

            # Populate /DIAG subdir with valid ./.. and two files (empty + 2-cluster chain).
            lay.set_fat(3, fatcheck.EOC)
            lay.set_fat(4, 5)
            lay.set_fat(5, fatcheck.EOC)
            lay.write_cluster(lay.root_clus, _make_dir_entry(b"DIAG       ", 0x10, 3, 0))
            diag_entries = (
                _make_dir_entry(b".          ", 0x10, 3, 0)
                + _make_dir_entry(b"..         ", 0x10, 0, 0)
                + _make_dir_entry(b"ACK-0      ", 0x20, 4, 80)
                + _make_dir_entry(b"EMPTY      ", 0x20, 0, 0)
            )
            lay.write_cluster(3, diag_entries)
            rep = fatcheck.check_image(img)
            self.assertEqual(rep.status, "ok", rep)
            self.assertEqual(rep.dirs_checked, 2)
            self.assertEqual(rep.files_checked, 2)

    def test_issue_782_fat0_overwritten_in_both_copies_is_damaged(self):
        with tempfile.TemporaryDirectory() as tmp:
            img, lay = self._fresh_image(tmp)
            sector = bytearray(512)
            for idx, val in ((0, 0), (1, 0x7FFFFFFF), (2, 1), (6, 1), (8, 0x1DD), (15, 1), (19, 0xC61C6C9E)):
                struct.pack_into("<I", sector, idx * 4, val)
            lay.write_fat_sector0(bytes(sector), copies=(0, 1))
            rep = fatcheck.check_image(img)
            self.assertEqual(rep.status, "damaged")
            joined = "\n".join(rep.damaged)
            self.assertIn("FAT0[0]=0x00000000", joined)
            self.assertIn("FAT1[0]=0x00000000", joined)
            self.assertIn("FAT0[2]=0x00000001", joined)
            self.assertIn("cluster 1", joined)
            self.assertEqual(rep.fat_diffs, [])

    def test_single_fat_copy_difference_is_benign_and_lists_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            img, lay = self._fresh_image(tmp)
            # Simulate cut between FAT0 write and FAT1 mirror while writing a file at cluster 3.
            lay.set_fat(3, fatcheck.EOC, copies=(0,))
            lay.write_cluster(lay.root_clus, _make_dir_entry(b"TRIP    GPX", 0x20, 3, 128))
            rep = fatcheck.check_image(img)
            self.assertEqual(rep.status, "benign", rep)
            self.assertEqual(rep.damaged, [])
            self.assertIn("fat_copy_mismatch", rep.benign_kinds)
            self.assertEqual(rep.fat_diffs, [(3, fatcheck.EOC, 0)])
            self.assertEqual(rep.fat_diff_sectors, [0])

    def test_cross_linked_files_are_damaged(self):
        with tempfile.TemporaryDirectory() as tmp:
            img, lay = self._fresh_image(tmp)
            lay.set_fat(3, 5)
            lay.set_fat(4, 5)
            lay.set_fat(5, fatcheck.EOC)
            root = (
                _make_dir_entry(b"A       GPX", 0x20, 3, 600)
                + _make_dir_entry(b"B       GPX", 0x20, 4, 600)
            )
            lay.write_cluster(lay.root_clus, root)
            rep = fatcheck.check_image(img)
            self.assertEqual(rep.status, "damaged")
            self.assertTrue(any("cross-linked cluster 5" in msg for msg in rep.damaged), rep.damaged)

    def test_chain_into_cluster_1_and_zero_cluster_with_nonzero_size_are_damaged(self):
        with tempfile.TemporaryDirectory() as tmp:
            img, lay = self._fresh_image(tmp)
            lay.set_fat(3, 1)
            root = (
                _make_dir_entry(b"BAD1    GPX", 0x20, 3, 100)
                + _make_dir_entry(b"ZERO    GPX", 0x20, 0, 50)
            )
            lay.write_cluster(lay.root_clus, root)
            rep = fatcheck.check_image(img)
            self.assertEqual(rep.status, "damaged")
            joined = "\n".join(rep.damaged)
            self.assertIn("passes through cluster 1", joined)
            self.assertIn("start cluster 0 with non-zero size 50", joined)

    def test_lost_cluster_is_benign(self):
        with tempfile.TemporaryDirectory() as tmp:
            img, lay = self._fresh_image(tmp)
            lay.set_fat(7, 8)
            lay.set_fat(8, fatcheck.EOC)
            rep = fatcheck.check_image(img)
            self.assertEqual(rep.status, "benign", rep)
            self.assertEqual(rep.damaged, [])
            self.assertEqual(rep.benign_kinds, ["lost_clusters"])
            self.assertEqual(rep.lost_clusters, [7, 8])

    def test_missing_dot_entries_and_corrupt_fsinfo_are_damaged(self):
        with tempfile.TemporaryDirectory() as tmp:
            img, lay = self._fresh_image(tmp)
            lay.set_fat(3, fatcheck.EOC)
            lay.write_cluster(lay.root_clus, _make_dir_entry(b"DIAG       ", 0x10, 3, 0))
            # Like #782 /diag: holds ACK-1 with cluster 0, size 0, and no '.'/'..'.
            lay.write_cluster(3, _make_dir_entry(b"ACK-1      ", 0x20, 0, 0))
            with img.open("r+b") as f:
                f.seek(512)
                f.write(b"\x00\x00\x00\x00")
            rep = fatcheck.check_image(img)
            self.assertEqual(rep.status, "damaged")
            joined = "\n".join(rep.damaged)
            self.assertIn("corrupt FSInfo", joined)
            self.assertIn("expected 1 '.' entry", joined)
            self.assertIn("expected 1 '..' entry", joined)

    def test_cli_json_and_exit_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            img, lay = self._fresh_image(tmp)
            buf = io.StringIO()
            with patch("sys.stdout", buf):
                rc = fatcheck.main([str(img), "--json"])
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["status"], "ok")

            lay.set_fat(0, 0)
            buf2 = io.StringIO()
            with patch("sys.stdout", buf2):
                rc2 = fatcheck.main([str(img), "--dump-fat0"])
            self.assertEqual(rc2, 1)
            self.assertIn("STATUS: damaged", buf2.getvalue())
            self.assertIn("FAT0 sector 0:", buf2.getvalue())


if __name__ == "__main__":
    unittest.main()
