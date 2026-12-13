#!/usr/bin/env python3
"""Read a strace write log of the emulated SD card image.

The soak driver can start ESP-EMU under
`strace -D -f --seccomp-bpf -ttt -e trace=lseek,write -P sd.img -A -o sd-writes.tr`
so every sector the emulator persists is listed, in order, with a wall-clock
time. This module turns that text into records and answers two questions for a
hot-swap cycle: which writes landed soon after the card was reseated, and did
any write touch the reserved sectors (boot sector, FSInfo, backups, gap before
the first FAT).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re

SECTOR = 512
RE_SEEK = re.compile(r"^(\d+)\s+(\d+\.\d+)\s+lseek\((\d+), (\d+), SEEK_SET\)\s+=\s+(\d+)")
RE_WRITE = re.compile(r'^(\d+)\s+(\d+\.\d+)\s+write\((\d+), "((?:\\x[0-9a-f]{2})*)"(\.\.\.)?, (\d+)\)\s+=\s+(-?\d+)')


@dataclass
class CardWrite:
    ts: float          # epoch seconds
    lba: int           # first sector
    sectors: int       # sectors in this write call
    zero_head: bool    # every logged byte is zero (the log may be truncated)
    head: str          # first 8 logged bytes, hex
    truncated: bool


class TraceReader:
    """Incrementally parse a growing strace log; keeps file positions between polls."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.offset = 0
        self.position: dict[str, int] = {}
        self.pending = ""

    def size(self) -> int:
        try:
            return self.path.stat().st_size
        except OSError:
            return 0

    def poll(self) -> list[CardWrite]:
        try:
            with self.path.open("rb") as handle:
                handle.seek(self.offset)
                chunk = handle.read()
        except OSError:
            return []
        self.offset += len(chunk)
        text = self.pending + chunk.decode("utf-8", errors="replace")
        *lines, self.pending = text.split("\n")
        return self.parse(lines)

    def parse(self, lines) -> list[CardWrite]:
        out: list[CardWrite] = []
        for line in lines:
            if m := RE_SEEK.match(line):
                self.position[m[3]] = int(m[4])
            elif (m := RE_WRITE.match(line)) and m[3] in self.position:
                done = int(m[7])
                data = bytes.fromhex(m[4].replace("\\x", ""))
                offset = self.position[m[3]]
                out.append(CardWrite(float(m[2]), offset // SECTOR, max(done, 0) // SECTOR,
                                     not any(data), data[:8].hex(), bool(m[5])))
                self.position[m[3]] = offset + max(done, 0)
        return out


def reserved_sectors(image: Path) -> int:
    """Sectors before the first FAT of a FAT32 image, from its boot sector (default 64)."""
    try:
        with Path(image).open("rb") as handle:
            boot = handle.read(SECTOR)
        count = int.from_bytes(boot[14:16], "little")
        return count if boot[510:512] == b"\x55\xaa" and 0 < count < 65536 else 64
    except OSError:
        return 64


def summarize_around(writes: list[CardWrite], reseat_start: float, reseat_end: float, reserved: int,
                     before_s: float = 0.5, after_s: float = 8.0, limit: int = 24) -> dict[str, object]:
    """What the card saw next to a reseat, relative to the reseat time.

    `after` lists writes after the card was put back; `reserved_writes` lists every
    write that touched the reserved area at any time in the cycle's trace slice
    except FSInfo sector 1 and its backup (sector 7 of a standard layout).
    """
    def row(w: CardWrite) -> dict[str, object]:
        return dict(dt=round(w.ts - reseat_end, 3), lba=w.lba, sectors=w.sectors, zero=w.zero_head, head=w.head)
    before = [row(w) for w in writes if reseat_start - before_s <= w.ts < reseat_start]
    after = [row(w) for w in writes if reseat_end <= w.ts <= reseat_end + after_s]
    low = [row(w) | dict(abs_ts=round(w.ts, 3)) for w in writes
           if w.lba < reserved and w.lba not in (1, 7)]
    return dict(writes_before=before[-limit:], writes_after=after[:limit], writes_after_count=len(after),
                reserved_writes=low[:limit], reserved_write_count=len(low))
