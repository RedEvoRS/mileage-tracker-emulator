"""Card-controller models and #782 signature recognition on synthetic images."""

from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch
import zlib

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from test_fatcheck import FatLayout, _make_dir_entry  # noqa: E402
import card_faults  # noqa: E402
import card_fault_campaign as campaign  # noqa: E402
import fatcheck  # noqa: E402
import mkfat32  # noqa: E402
import power_cut_soak as soak  # noqa: E402


class CardFaultTests(unittest.TestCase):
    def make(self, tmp, **layout):
        image = Path(tmp) / "sd.img"
        with patch("builtins.print"):
            mkfat32.create_fat32(str(image), **({"size_mib": 36, "spc": 1} | layout))
        return image, FatLayout(image)

    def populated(self, tmp):
        """/diag (cluster 15) with both ack slots in clusters 16 and 17."""
        image, layout = self.make(tmp)
        for cluster in (15, 16, 17):
            layout.set_fat(cluster, fatcheck.EOC)
        layout.write_cluster(2, _make_dir_entry(b"DIAG       ", 16, 15))
        layout.write_cluster(15, _make_dir_entry(b"ACK-0      ", 32, 17, 80) +
                             _make_dir_entry(b"ACK-1      ", 32, 16, 80))
        layout.write_cluster(16, card_faults.ack_record(937, 476, 8))
        layout.write_cluster(17, card_faults.ack_record(936, 475, 8))
        before = Path(tmp) / "prev.img"
        soak.snapshot_image(image, before)
        return image, layout, before

    def test_real_card_layout(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("builtins.print"):
                campaign.write_state(Path(tmp) / "board")
            g = card_faults.geometry(Path(tmp) / "board/sd.img")
            self.assertEqual((g["reserved"], g["fat_sz"], g["data"]), (1170, 7607, 16384))
            self.assertEqual(fatcheck.check_image(Path(tmp) / "board/sd.img").status, "ok")

    def test_full_signature_requires_crc_copies_and_empty_ack_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            image, layout = self.make(tmp)
            layout.write_cluster(2, _make_dir_entry(b"DIAG       ", 16, 15))
            layout.write_cluster(15, _make_dir_entry(b"ACK-1      ", 32, 0))
            before = Path(tmp) / "prev.img"
            soak.snapshot_image(image, before)
            data_before = image.read_bytes()[layout.data_off:]
            card_faults.apply_fault(image, before, "fat_wipe_782", 1, held=True)
            self.assertEqual(image.read_bytes()[layout.data_off:], data_before)
            record = bytearray(card_faults.ack_record(1, 477).ljust(512, b"\0"))
            record[:8] = card_faults.REAL_HEADER
            layout.write_fat_sector0(record)
            sig = fatcheck.signature_782(image)
            self.assertTrue(sig["full_match"], sig)
            self.assertFalse(sig["ack_crc_as_is"])
            self.assertTrue(sig["ack_crc_restored_header"])
            record[32] ^= 1
            layout.write_fat_sector0(record)
            self.assertFalse(fatcheck.signature_782(image)["ack_record_in_fat"])

    def test_dropped_is_exact_and_faults_require_hold(self):
        with tempfile.TemporaryDirectory() as tmp:
            image, layout = self.make(tmp)
            before = Path(tmp) / "prev.img"
            soak.snapshot_image(image, before)
            with self.assertRaises(ValueError):
                card_faults.apply_fault(image, before, "dropped", 3)
            layout.write_cluster(10, b"new data")
            self.assertEqual(len(card_faults.changed_sectors(before, image)), 1)
            detail = card_faults.apply_fault(image, before, "dropped", 3, held=True)
            self.assertTrue(detail["applied"])
            self.assertEqual(card_faults.changed_sectors(before, image), [])

    def test_torn_reproducible_and_no_change_is_not_counted_as_injection(self):
        with tempfile.TemporaryDirectory() as tmp:
            image, layout = self.make(tmp)
            before = Path(tmp) / "prev.img"
            soak.snapshot_image(image, before)
            self.assertFalse(card_faults.apply_fault(image, before, "au_erase", 9, held=True)["applied"])
            layout.write_cluster(10, b"a" * 512)
            first = card_faults.apply_fault(image, before, "torn", 9, held=True)
            raw = image.read_bytes()
            layout.write_cluster(10, b"a" * 512)
            self.assertEqual(first, card_faults.apply_fault(image, before, "torn", 9, held=True))
            self.assertEqual(raw, image.read_bytes())

    def test_malformed_boot_does_not_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / "bad.img"
            image.write_bytes(bytes(512))
            self.assertFalse(fatcheck.signature_782(image)["full_match"])

    def test_ack_starting_states(self):
        with tempfile.TemporaryDirectory() as tmp:
            image, layout, before = self.populated(tmp)
            detail = card_faults.apply_fault(image, before, "fat_first_sector_ack", 3, held=True)
            self.assertEqual((detail["generation"], detail["revision"]), (1, 477))
            copies = [layout.reserved, layout.reserved + layout.fat_sz]
            self.assertEqual(detail["injected_fat_sectors"], copies)
            sig = fatcheck.signature_782(image)
            self.assertTrue(sig["ack_record_in_fat"] and sig["fat0_overwritten_both"])
            soak.snapshot_image(before, image)
            card_faults.apply_fault(image, before, "ack_alias_fat0", 3, held=True)
            self.assertEqual(card_faults.changed_sectors(before, image), copies[:1])
            soak.snapshot_image(before, image)
            card_faults.apply_fault(image, before, "ack_alias_used_card", 3, held=True)
            self.assertEqual(card_faults.changed_sectors(before, image), [1, 7, copies[0]])
            soak.snapshot_image(before, image)
            card_faults.apply_fault(image, before, "ack_corrupt", 3, held=True)
            self.assertEqual(card_faults.ack_slots(image), [])

    def test_directory_starting_states(self):
        with tempfile.TemporaryDirectory() as tmp:
            image, _, before = self.populated(tmp)
            self.assertEqual(len(card_faults.list_dir(image, "diag")), 2)
            card_faults.apply_fault(image, before, "diag_dir_zero", 1, held=True)
            self.assertEqual(card_faults.list_dir(image, "diag"), [])
            soak.snapshot_image(before, image)
            card_faults.apply_fault(image, before, "diag_missing", 1, held=True)
            self.assertEqual(card_faults.list_dir(image, "diag"), [])
            self.assertEqual(fatcheck.signature_782(image)["diag_entries"], [])

    def test_only_entries_changed_by_the_step_are_flagged(self):
        with tempfile.TemporaryDirectory() as tmp:
            image, layout, before = self.populated(tmp)
            copies = [layout.reserved, layout.reserved + layout.fat_sz]
            # A write of record bytes over both FAT copies is flagged and mirrored.
            record = card_faults.ack_record(1, 477).ljust(512, b"\0")
            layout.write_fat_sector0(record)
            flags = card_faults.fat_write_signature(before, image, card_faults.changed_sectors(before, image))
            self.assertEqual(flags["fat_mirrored_nonfat_write"], copies)
            self.assertTrue(flags["fat_nonfat_write"][0]["ack_magic"])
            # A normal entry update on top of already-bad bytes is not.
            soak.snapshot_image(image, before)
            layout.set_fat(30, fatcheck.EOC)
            delta = card_faults.changed_sectors(before, image)
            self.assertEqual(delta, copies)
            self.assertEqual(card_faults.fat_write_signature(before, image, delta)["fat_nonfat_write"], [])

    def test_summary_counts_writes_after_e4011(self):
        base = dict(firmware="v1.14", run_id="r", board="b", cycle=1, event="cardfail:torn", fat_status="damaged",
                    signature={}, firmware_changed_sectors=[], injection={"model": "torn", "applied": True})
        rows = [base | {"stage": "injected", "firmware_findings": []},
                base | {"stage": "boot1", "firmware_findings": [{"kind": "E4011", "source": "serial"}]},
                base | {"stage": "boot2", "firmware_findings": [], "firmware_changed_sectors": [5]}]
        total = campaign.summarize(rows)["v1.14 torn"]
        self.assertEqual((total["sequences"], total["steps"], total["writes_after_e4011"]), (1, 2, 1))
        self.assertEqual(total["codes"], {"E4011": 1})

    def test_late_events_move_to_the_boot_that_raised_them(self):
        def row(boot, findings):
            return dict(run_id="r", board="b", epoch=1, boot_count=boot, stage=f"boot{boot}",
                        firmware_findings=findings)
        late = {"source": "events.db", "kind": "E4008", "detail": '{"boot_counter":2,"code":4008}'}
        codes = campaign.attribute_codes([row(2, []), row(3, [late])])
        self.assertEqual(codes, [{"E4008"}, set()])

    def test_write_trace_is_judged_write_by_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            image, layout, before = self.populated(tmp)
            offset = layout.reserved * 512
            record = card_faults.ack_record(1, 477).ljust(512, b"\0")
            hexed = "".join(f"\\x{b:02x}" for b in record)
            lines = [f"7 lseek(5, {offset}, SEEK_SET) = {offset}",
                     f'7 write(5, "{hexed}", 512) = 512',
                     '9 write(4, "\\x00", 1) = 1']
            writes = card_faults.parse_write_trace(lines)
            self.assertEqual(writes, [(layout.reserved, record)])
            flagged = card_faults.trace_signature(before, writes)["trace_fat_nonfat"]
            self.assertEqual(flagged[0]["sector"], layout.reserved)

    def test_high_alias_moves_files_then_aliases_record_into_fat1_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            image, layout, before = self.populated(tmp)
            layout.set_fat(14, fatcheck.EOC)
            layout.set_fat(18, fatcheck.EOC)
            layout.write_cluster(2, _make_dir_entry(b"DIAG       ", 16, 15) + _make_dir_entry(b"TRIPS      ", 16, 14))
            layout.write_cluster(14, _make_dir_entry(b"T000001 GPX", 32, 18, 300))
            layout.write_cluster(18, b"<gpx/>")
            soak.snapshot_image(image, before)
            detail = card_faults.apply_fault(image, before, "ack_alias_high_all", 5, held=True)
            self.assertTrue(detail["applied"], detail)
            moved = {m["name"]: m["new"] for m in detail["relocated"]}
            self.assertTrue(all(c >= 20 for new in moved.values() for c in new), moved)
            trip = card_faults.list_dir(image, "trips")[0]
            self.assertEqual(trip["cluster"], moved["T000001.GPX"][0])
            start = layout.data_off + (trip["cluster"] - 2) * layout.cluster_bytes
            self.assertEqual(image.read_bytes()[start:start + 6], b"<gpx/>")
            state = card_faults.sector0_state(image)
            self.assertTrue(state["fat1"]["elg2_header"] and state["fat1"]["record_crc_ok"] and state["fat1"]["tail_zero"])
            self.assertFalse(state["copies_equal"])
            raw = image.read_bytes()
            fat2 = struct.unpack_from("<I", raw, layout.fat1_off + trip["cluster"] * 4)[0]
            self.assertEqual(fat2 & fatcheck.FAT_MASK, fatcheck.EOC | 7)  # the real chain, kept in copy 2

    def test_high_zero_puts_acks_on_zero_record_words(self):
        with tempfile.TemporaryDirectory() as tmp:
            image, layout, before = self.populated(tmp)
            layout.set_fat(14, fatcheck.EOC)
            layout.set_fat(18, fatcheck.EOC)
            layout.write_cluster(2, _make_dir_entry(b"DIAG       ", 16, 15) + _make_dir_entry(b"TRIPS      ", 16, 14))
            layout.write_cluster(14, _make_dir_entry(b"T000001 GPX", 32, 18, 300))
            layout.write_cluster(18, b"<gpx/>")
            soak.snapshot_image(image, before)
            detail = card_faults.apply_fault(image, before, "ack_alias_high_zero", 5, held=True)
            self.assertTrue(detail["applied"], detail)
            record = card_faults.ack_record(937, 476, 8)
            zero = [c for c, w in enumerate(struct.unpack("<20I", record[:80])) if c >= 2 and w == 0]
            moved = {m["name"]: m["new"][0] for m in detail["relocated"]}
            self.assertIn(moved["ACK-0"], zero)
            self.assertIn(moved["ACK-1"], zero)
            self.assertGreaterEqual(moved["T000001.GPX"], 20)

    def test_high_far_keeps_acks_beyond_fat_sector_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            image, layout, before = self.populated(tmp)
            layout.set_fat(14, fatcheck.EOC)
            layout.set_fat(18, fatcheck.EOC)
            layout.write_cluster(2, _make_dir_entry(b"DIAG       ", 16, 15) + _make_dir_entry(b"TRIPS      ", 16, 14))
            layout.write_cluster(14, _make_dir_entry(b"T000001 GPX", 32, 18, 300))
            soak.snapshot_image(image, before)
            detail = card_faults.apply_fault(image, before, "ack_alias_high_far", 5, held=True)
            self.assertTrue(detail["applied"], detail)
            moved = {m["name"]: m["new"][0] for m in detail["relocated"]}
            self.assertGreaterEqual(moved["ACK-1"], 128)
            self.assertTrue(20 <= moved["T000001.GPX"] <= 127)
            self.assertEqual(struct.unpack_from("<I", image.read_bytes(), 512 + 492)[0], 40)  # FSInfo hint

    def test_fat0_history_names_the_write_before_the_flush(self):
        with tempfile.TemporaryDirectory() as tmp:
            image, layout, before = self.populated(tmp)
            sector = bytearray(512)
            struct.pack_into("<I", sector, 4 * 40, fatcheck.EOC)
            writes = [(layout.data_off // 512 + 14, b"x" * 512), (layout.reserved, bytes(sector))]
            history = card_faults.fat0_history(before, writes)
            self.assertEqual(history[0]["sector"], "FAT1[0]")
            self.assertIn(40, history[0]["changed_words"])
            self.assertEqual(len(history[0]["before"]), 1)

    def test_ack_record_crc(self):
        record = card_faults.ack_record(1, 477)
        self.assertEqual(zlib.crc32(record[:76]), struct.unpack_from("<I", record, 76)[0])


if __name__ == "__main__":
    unittest.main()
