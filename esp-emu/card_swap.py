"""Hot-swap safety for the emulated microSD card (issue #39).

ESP-EMU's card model has one bug that matters to reseat tests. If the card is
swapped while the firmware's SD driver is between a write command and its
data block, the data block reaches the freshly inserted card, which has not
been initialised and has no write pending. That card writes 512 zero bytes to
sector 0 of the image, the boot sector. A real card ignores a data block it was
never asked for, and the firmware never writes sector 0 (it never formats), so
the damage is the emulator's, not the firmware's.

Two layers keep it out of test results:

* `sd reseat` holds the card out for a short emulated time before putting it
  back, so the in-flight data block goes to an empty bus. See
  `RESEAT_HOLD_MS`.
* `BootSectorGuard` watches sector 0 for a few seconds after every insertion
  and puts the boot sector back if the card model zeroed it. Each repair is
  recorded and announced, so a campaign can count it as an emulator artifact
  rather than firmware damage.
"""

from __future__ import annotations

import os
from pathlib import Path
import threading
import time

SECTOR = 512
# Emulated milliseconds the card stays out during `sd reseat`. The firmware sends
# a write command and its data block about 0.1 emulated ms apart, so 20 ms is
# a wide margin and still far below anything a person can do with a card.
RESEAT_HOLD_MS = 20
# The stray write lands within a few wall milliseconds of the insertion; the guard
# keeps watching much longer than that.
GUARD_WINDOW_S = 3.0
GUARD_POLL_S = 0.002
ZERO_SECTOR = bytes(SECTOR)


class BootSectorGuard:
    """After a card insertion, restore sector 0 if the card model zeroes it.

    `arm()` is called just before ESP-EMU is told to insert the card. It copies
    sector 0 from the image, then polls the file for `window_s` seconds. Only the
    observed damage is repaired: sector 0 turning into 512 zero bytes. Any other
    change is reported but left alone, because it would be something the firmware
    or the test did on purpose.
    """

    def __init__(self, image, *, window_s=GUARD_WINDOW_S, poll_s=GUARD_POLL_S, notify=None,
                 clock=time.monotonic, sleep=time.sleep):
        self.image = Path(image)
        self.window_s = float(window_s)
        self.poll_s = float(poll_s)
        self._notify = notify or (lambda _message: None)
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._events = []
        self._thread = None
        self._cancel = threading.Event()
        self.reference = None

    def _read(self):
        fd = os.open(self.image, os.O_RDONLY)
        try:
            return os.pread(fd, SECTOR, 0)
        finally:
            os.close(fd)

    def _write(self, data):
        fd = os.open(self.image, os.O_WRONLY)
        try:
            os.pwrite(fd, data, 0)
            os.fsync(fd)
        finally:
            os.close(fd)

    @property
    def armed(self):
        thread = self._thread
        return thread is not None and thread.is_alive()

    def arm(self):
        """Start watching. Returns False when the image cannot be read (nothing to guard)."""
        self.stop()
        try:
            reference = self._read()
        except OSError:
            return False
        if len(reference) != SECTOR:
            return False
        self.reference = reference
        self._cancel = threading.Event()
        self._thread = threading.Thread(target=self._watch, args=(reference, self._cancel),
                                        name="boot-sector-guard", daemon=True)
        self._thread.start()
        return True

    def stop(self):
        thread = self._thread
        if thread is not None:
            self._cancel.set()
            thread.join(timeout=self.window_s + 1.0)
        self._thread = None

    def wait(self):
        """Block until the current watch window has ended."""
        thread = self._thread
        if thread is not None:
            thread.join(timeout=self.window_s + 1.0)

    def drain(self):
        """Return the recorded events and forget them."""
        with self._lock:
            events, self._events = self._events, []
        return events

    def _record(self, event):
        with self._lock:
            self._events.append(event)

    def _watch(self, reference, cancel):
        start = self._clock()
        deadline = start + self.window_s
        while not cancel.is_set() and self._clock() < deadline:
            reference = self._check(reference, start)
            self._sleep(self.poll_s)
        # The card model has been seen writing zeros twice a millisecond apart, so look once more
        # after the last repair: sector 0 must not be left zeroed.
        self._check(reference, start)

    def _check(self, reference, start):
        """Compare sector 0 with `reference`; returns the reference to keep using."""
        try:
            current = self._read()
        except OSError:
            return reference
        if current == reference:
            return reference
        repaired = self._handle(reference, current, round((self._clock() - start) * 1000, 1))
        # Keep the old boot sector as the reference only while it can be put back; a change that was
        # left alone (or a failed restore) is reported once, then accepted so it is not repeated.
        return reference if repaired else current

    def _handle(self, reference, current, after_ms):
        """Record one change of sector 0 and put the old boot sector back if it was zeroed."""
        zeroed = current == ZERO_SECTOR and reference != ZERO_SECTOR
        repaired = False
        if zeroed:
            try:
                self._write(reference)
                repaired = True
            except OSError:
                repaired = False
        self._record(dict(kind="boot_sector_zeroed" if zeroed else "boot_sector_changed",
                          after_insert_wall_ms=after_ms, repaired=repaired))
        when = f"{after_ms:.0f} ms after the card was inserted"
        if zeroed:
            outcome = "restored" if repaired else "RESTORE FAILED"
            self._notify(f"EMULATOR ARTIFACT (ESP-EMU card model, issue #39): sector 0 of {self.image.name} "
                         f"was overwritten with zeros {when}; {outcome}")
        else:
            self._notify(f"WARNING: sector 0 of {self.image.name} changed {when}; "
                         "not the known zero write, so it was left as it is")
        return repaired
