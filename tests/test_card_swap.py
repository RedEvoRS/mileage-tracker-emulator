"""Tests for esp-emu/card_swap.py: the boot-sector guard for card swaps (no emulator required)."""

from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "esp-emu") not in sys.path:
    sys.path.insert(0, str(ROOT / "esp-emu"))

import card_swap  # noqa: E402

BOOT = (b"\xeb\x58\x90MSDOS5.0" + bytes(range(1, 200))).ljust(510, b"\x07") + b"\x55\xaa"


class FakeTime:
    """A clock that only moves when the guard sleeps, so a 3 s window takes no real time."""

    def __init__(self, on_sleep=None):
        self.now = 0.0
        self.sleeps = 0
        self.on_sleep = on_sleep

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps += 1
        self.now += seconds
        if self.on_sleep:
            self.on_sleep(self.sleeps)


class BootSectorGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.image = Path(self.tmp.name) / "sd.img"
        self.image.write_bytes(BOOT + bytes(range(256)) * 8 + b"rest of the card")
        self.messages = []

    def guard(self, on_sleep=None, **kwargs):
        fake = FakeTime(on_sleep)
        guard = card_swap.BootSectorGuard(self.image, notify=self.messages.append, clock=fake.clock,
                                          sleep=fake.sleep, **kwargs)
        return guard, fake

    def poke(self, data, offset=0):
        with self.image.open("r+b") as handle:
            handle.seek(offset)
            handle.write(data)

    def run_window(self, guard):
        self.assertTrue(guard.arm())
        guard.wait()
        return guard.drain()

    def test_quiet_card_records_nothing(self):
        guard, fake = self.guard()
        self.assertEqual(self.run_window(guard), [])
        self.assertEqual(self.messages, [])
        self.assertGreater(fake.sleeps, 100)  # it really watched for the whole window

    def test_zeroed_boot_sector_is_restored_and_announced(self):
        before = self.image.read_bytes()
        guard, _ = self.guard(on_sleep=lambda n: n == 5 and self.poke(bytes(512)))
        events = self.run_window(guard)
        self.assertEqual(self.image.read_bytes(), before)
        self.assertEqual([(e["kind"], e["repaired"]) for e in events], [("boot_sector_zeroed", True)])
        self.assertGreater(events[0]["after_insert_wall_ms"], 0)
        self.assertEqual(len(self.messages), 1)
        self.assertIn("EMULATOR ARTIFACT", self.messages[0])
        self.assertIn("sd.img", self.messages[0])
        self.assertIn("restored", self.messages[0])

    def test_a_second_zero_write_is_repaired_too(self):
        before = self.image.read_bytes()
        guard, _ = self.guard(on_sleep=lambda n: n in (5, 9) and self.poke(bytes(512)))
        events = self.run_window(guard)
        self.assertEqual(self.image.read_bytes(), before)
        self.assertEqual(len(events), 2)
        self.assertTrue(all(e["repaired"] for e in events))

    def test_zero_write_right_after_a_repair_is_repaired_again(self):
        # The card model has been seen writing zeros twice, a millisecond apart.
        before = self.image.read_bytes()
        guard, _ = self.guard(on_sleep=lambda n: n == 5 and self.poke(bytes(512)))
        real_write = guard._write
        pokes = []

        def write_then_zero_again(data):
            real_write(data)
            if not pokes:
                pokes.append(1)
                self.poke(bytes(512))
        guard._write = write_then_zero_again
        events = self.run_window(guard)
        self.assertEqual(self.image.read_bytes(), before)
        self.assertEqual([(e["kind"], e["repaired"]) for e in events], [("boot_sector_zeroed", True)] * 2)

    def test_zero_write_in_the_last_moment_is_still_repaired(self):
        before = self.image.read_bytes()
        guard, fake = self.guard(window_s=0.05, poll_s=0.01)
        sleeps = []
        fake.on_sleep = lambda n: (sleeps.append(n), n == 5 and self.poke(bytes(512)))
        events = self.run_window(guard)
        self.assertEqual(self.image.read_bytes(), before)
        self.assertEqual(len(events), 1)

    def test_other_changes_are_reported_once_and_left_alone(self):
        other = b"\x00" * 100 + b"formatted by someone else" + b"\x00" * 387
        guard, _ = self.guard(on_sleep=lambda n: n == 3 and self.poke(other))
        events = self.run_window(guard)
        self.assertEqual(self.image.read_bytes()[:512], other)
        self.assertEqual([(e["kind"], e["repaired"]) for e in events], [("boot_sector_changed", False)])
        self.assertIn("WARNING", self.messages[0])
        self.assertNotIn("EMULATOR ARTIFACT", self.messages[0])

    def test_damage_elsewhere_on_the_card_is_not_touched(self):
        guard, _ = self.guard(on_sleep=lambda n: n == 3 and self.poke(bytes(512), offset=512))
        self.assertEqual(self.run_window(guard), [])
        self.assertEqual(self.image.read_bytes()[512:1024], bytes(512))

    def test_a_card_whose_boot_sector_was_already_zero_is_not_repaired(self):
        self.poke(bytes(512))
        guard, _ = self.guard(on_sleep=lambda n: n == 3 and self.poke(b"\x01" * 512))
        events = self.run_window(guard)
        self.assertEqual([(e["kind"], e["repaired"]) for e in events], [("boot_sector_changed", False)])

    def test_unreadable_image_means_nothing_to_guard(self):
        self.image.unlink()
        guard, _ = self.guard()
        self.assertFalse(guard.arm())
        self.assertFalse(guard.armed)
        guard.wait()
        self.assertEqual(guard.drain(), [])

    def test_failed_restore_is_reported_as_such(self):
        guard, _ = self.guard(on_sleep=lambda n: n == 5 and self.poke(bytes(512)))
        guard._write = lambda data: (_ for _ in ()).throw(OSError("read-only"))
        events = self.run_window(guard)
        self.assertEqual([(e["kind"], e["repaired"]) for e in events], [("boot_sector_zeroed", False)])
        self.assertIn("RESTORE FAILED", self.messages[0])

    def test_drain_forgets_events_and_arm_restarts_the_watch(self):
        guard, _ = self.guard(on_sleep=lambda n: n == 5 and self.poke(bytes(512)))
        self.assertEqual(len(self.run_window(guard)), 1)
        self.assertEqual(guard.drain(), [])
        self.assertEqual(self.run_window(guard), [])  # the card is healthy again, so nothing new


if __name__ == "__main__":
    unittest.main()
