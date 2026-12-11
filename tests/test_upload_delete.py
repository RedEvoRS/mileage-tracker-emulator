"""Coverage for raw reserved sectors and the successful delete marker."""
from pathlib import Path
import struct
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from upload_delete import DELETE, compare_sectors, gpx_growth  # noqa: E402
from mkfat32 import create_fat32  # noqa: E402


class DeleteEvidenceTests(unittest.TestCase):
    def test_requires_success_and_removed_file(self):
        self.assertIsNotNone(DELETE.search("Upload /trips/t000021.gpx (8 B) -> HTTP 200 (deleted)"))
        self.assertIsNone(DELETE.search("Upload /trips/t000021.gpx -> HTTP 200 (delete failed)"))
        self.assertIsNone(DELETE.search('POST /upload HTTP/1.1" 200'))

    def test_records_new_empty_file_and_growth(self):
        before = {"old": 12, "same": 22, "gone": 32}
        after = {"old": 13, "same": 22, "new": 0}
        self.assertEqual(gpx_growth(before, after), {"old": [12, 13], "new": [None, 0]})

    def test_boot_and_fsinfo_compared_independently(self):
        with tempfile.TemporaryDirectory() as tmp:
            original = Path(tmp) / "old"
            current = Path(tmp) / "new"
            create_fat32(original, 64)
            with original.open("rb") as source:
                header = bytearray(source.read(7 * 512))
            current.write_bytes(header)
            self.assertTrue(all(s["intact"] and s["changed_bytes"] == 0
                                for s in compare_sectors(original, current).values()))
            struct.pack_into("<II", header, 512 + 488, 12, 15)
            current.write_bytes(header)
            observed = compare_sectors(original, current)
            self.assertTrue(observed["1"]["intact"])
            self.assertGreater(observed["1"]["changed_bytes"], 0)
            header[:512] = bytes(512)
            header[512 + 484] ^= 1
            header[6 * 512 + 44] ^= 1
            current.write_bytes(header)
            observed = compare_sectors(original, current)
            self.assertTrue(observed["0"]["all_zero"])
            self.assertFalse(observed["6"]["all_zero"])
            self.assertTrue(all(not s["intact"] for s in observed.values()))
