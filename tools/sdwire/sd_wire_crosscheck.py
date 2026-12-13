#!/usr/bin/env python3
"""Did the firmware ask for every write ESP-EMU made to the card image?

Inputs for one board (`state/<board>/`):

* `logs/*.log`: the runner's serial log, with `E39` lines from `sd_wire_trace.cpp`;
* `sd-writes.tr`: the strace write log of the image (see README, "Write log").

Every data block the firmware's SD driver put on the wire is counted per
sector against the image writes. A sector written more often than the firmware sent it is
something the emulator did on its own. Blocks with no image write are normal: the card was out, or
the swap swallowed them. Exit status 1 when an unmatched image write exists.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import sdtrace  # noqa: E402

RE_E39 = re.compile(r"^(\S+) \[serial\] E39 (\d+) (\d+) (\w) (\d+) ([0-9a-f]+) (\d+)")


@dataclass
class WireBlock:
    lba: int
    command: int
    seq: int


def parse_e39(lines) -> tuple[list[WireBlock], int, int]:
    """Data blocks on the wire, E39 lines seen, and lines lost to serial overflow (gaps in seq)."""
    blocks: list[WireBlock] = []
    current = None
    seen = lost = previous = 0
    for line in lines:
        m = RE_E39.match(line)
        if not m:
            continue
        seen += 1
        seq, kind, a, b, c = int(m[2]), m[4], int(m[5]), m[6], int(m[7])
        if seq != 1 and previous and seq > previous + 1:
            lost += seq - previous - 1  # seq restarts at 1 on every boot; a jump inside a boot is a lost line
        previous = seq
        if kind == "C":
            # b is the command argument: a sector number on SDHC (card type 3), else a byte address.
            current = dict(sector=int(b) if c == 3 else int(b) >> 9, cmd=a, index=0)
        elif kind == "D" and current is not None:
            blocks.append(WireBlock(current["sector"] + current["index"], current["cmd"], seq))
            current["index"] += 1
    return blocks, seen, lost


def unmatched_writes(image_writes, blocks) -> list:
    """Image writes beyond what the firmware asked for, counted per sector.

    Counting, not walking both lists in order: one lost serial line would otherwise knock an
    in-order match out of step and flag every later write. A sector written more often than the
    firmware sent it is reported with its latest writes, so a lost line shows up as at most one
    stray write and a real one (such as a zero write to sector 0) is always listed.
    """
    sent: dict[int, int] = {}
    for block in blocks:
        sent[block.lba] = sent.get(block.lba, 0) + 1
    written: dict[int, list] = {}
    for write in image_writes:
        written.setdefault(write.lba, []).append(write)
    unmatched = []
    for lba, writes in written.items():
        extra = len(writes) - sent.get(lba, 0)
        if extra > 0:
            unmatched += writes[-extra:]
    return sorted(unmatched, key=lambda w: w.ts)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("board_state", type=Path, help="state/<board> folder")
    args = ap.parse_args()
    lines = []
    for log in sorted((args.board_state / "logs").glob("2*.log")):
        lines += log.read_text(errors="replace").splitlines()
    blocks, seen, lost = parse_e39(lines)
    writes = sdtrace.TraceReader(args.board_state / "sd-writes.tr").poll()
    stray = unmatched_writes(writes, blocks)
    print(f"E39 lines {seen} (lost to serial overflow: {lost}); firmware data blocks {len(blocks)}; "
          f"image writes {len(writes)}")
    print(f"Image writes the firmware never asked for: {len(stray)}")
    for write in stray:
        print(f"  lba {write.lba}, {write.sectors} sector(s), all zero: {write.zero_head}, at {write.ts:.3f}")
    return 1 if stray else 0


if __name__ == "__main__":
    sys.exit(main())
