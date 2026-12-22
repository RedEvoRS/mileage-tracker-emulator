#!/usr/bin/env python3
"""Create and inspect raw FAT32 SD card images without root or mtools.

Produces a standard superfloppy FAT32 volume with two FAT copies and FSInfo,
compatible with ESP-IDF FatFs and Stage 4's read-only FAT32 boot check.
"""

import argparse
from array import array
import struct
import sys

SECTOR = 512
EOC = 0x0FFFFFF8


def create_fat32(path: str, size_mib: int = 64, spc: int = 0, *, reserved: int = 32,
                 fat_sectors: int = 0, free_kib: int | None = None) -> None:
    """reserved/fat_sectors can copy a real card's layout; 0 sizes the FAT to fit.

    `free_kib` leaves only that much of the card free: one file, FILLER.BIN, takes the rest.
    """
    if size_mib < 36:
        raise ValueError("FAT32 requires at least 36 MiB (>65525 clusters)")
    total_sectors = (size_mib * 1024 * 1024) // SECTOR
    if spc == 0:
        # Pick smallest power-of-2 sectors/cluster that gives > 65525 clusters
        # while keeping FAT tables compact.
        for candidate in (8, 4, 2, 1):
            rsvd = 32
            est_clusters = (total_sectors - rsvd) // candidate
            if est_clusters > 0xFFF5 + 2048:
                spc = candidate
                break
        else:
            spc = 1

    num_fats = 2
    # Compute FAT size so fat_sectors * 128 >= clusters + 2.
    fixed = fat_sectors
    fat_sectors = fixed or 1
    while True:
        data_sectors = total_sectors - reserved - num_fats * fat_sectors
        clusters = data_sectors // spc
        needed = ((clusters + 2) * 4 + SECTOR - 1) // SECTOR
        if needed <= fat_sectors:
            break
        if fixed:
            raise ValueError(f"fat_sectors={fixed} is too small; need {needed}")
        fat_sectors = needed

    if clusters <= 0xFFF5 or clusters > 0x0FFFFFF5:
        raise ValueError(f"Cluster count {clusters} out of FAT32 range for {size_mib} MiB (spc={spc})")

    filler = 0  # clusters, from cluster 3 on; the root directory has cluster 2
    if free_kib is not None:
        filler = clusters - 1 - free_kib * 1024 // (spc * SECTOR)
        if free_kib < 0 or filler < 1 or filler * spc * SECTOR >= 1 << 32:
            raise ValueError(f"free_kib={free_kib} doesn't fit a {size_mib} MiB card")

    boot = bytearray(SECTOR)
    boot[0:3] = b"\xEB\x58\x90"
    boot[3:11] = b"MSDOS5.0"
    struct.pack_into("<H", boot, 11, SECTOR)       # BytesPerSec
    boot[13] = spc                                 # SecPerClus
    struct.pack_into("<H", boot, 14, reserved)     # RsvdSecCnt
    boot[16] = num_fats                            # NumFATs
    struct.pack_into("<H", boot, 17, 0)            # RootEntCnt (0 for FAT32)
    struct.pack_into("<H", boot, 19, 0)            # TotSec16
    boot[21] = 0xF8                                # Media
    struct.pack_into("<H", boot, 22, 0)            # FATSz16
    struct.pack_into("<H", boot, 24, 63)           # SecPerTrk
    struct.pack_into("<H", boot, 26, 255)          # NumHeads
    struct.pack_into("<I", boot, 28, 0)            # HiddSec
    struct.pack_into("<I", boot, 32, total_sectors)
    struct.pack_into("<I", boot, 36, fat_sectors)
    struct.pack_into("<H", boot, 40, 0)            # ExtFlags (mirroring on)
    struct.pack_into("<H", boot, 42, 0)            # FSVer
    struct.pack_into("<I", boot, 44, 2)            # RootClus
    struct.pack_into("<H", boot, 48, 1)            # FSInfo sector
    struct.pack_into("<H", boot, 50, 6)            # Backup boot sector
    boot[64] = 0x80                                # DrvNum
    boot[66] = 0x29                                # BootSig
    struct.pack_into("<I", boot, 67, 0x454D5501)   # VolID
    boot[71:82] = b"EMU-SD     "
    boot[82:90] = b"FAT32   "
    boot[510:512] = b"\x55\xAA"

    fsinfo = bytearray(SECTOR)
    struct.pack_into("<I", fsinfo, 0, 0x41615252)
    struct.pack_into("<I", fsinfo, 484, 0x61417272)
    struct.pack_into("<I", fsinfo, 488, clusters - 1 - filler)
    # Where to look for a free cluster first: the one after the filler, or unknown if none is free
    struct.pack_into("<I", fsinfo, 492, 3 + filler if filler < clusters - 1 else 0xFFFFFFFF)
    fsinfo[508:512] = b"\x00\x00\x55\xAA"

    entries = array("I", (0x0FFFFFF8, 0x0FFFFFFF, 0x0FFFFFFF))
    if filler:  # each entry names the next cluster of the file, and the last one ends it
        entries.extend(range(4, 3 + filler))
        entries.append(0x0FFFFFFF)
    if sys.byteorder == "big":
        entries.byteswap()
    fat0 = entries.tobytes()

    with open(path, "wb") as f:
        f.truncate(total_sectors * SECTOR)
        f.seek(0)
        f.write(boot)
        f.seek(1 * SECTOR)
        f.write(fsinfo)
        f.seek(6 * SECTOR)
        f.write(boot)
        f.seek(7 * SECTOR)
        f.write(fsinfo)
        for fat_idx in range(num_fats):
            f.seek((reserved + fat_idx * fat_sectors) * SECTOR)
            f.write(fat0)
        if filler:
            entry = bytearray(32)
            entry[0:11], entry[11] = b"FILLER  BIN", 0x20
            # Written 1980-01-01, first cluster 3, and the size
            struct.pack_into("<HHI", entry, 24, 0x21, 3, filler * spc * SECTOR)
            f.seek((reserved + num_fats * fat_sectors) * SECTOR)
            f.write(entry)

    print(f"Created FAT32 image {path}: {size_mib} MiB, {clusters} clusters x {spc * SECTOR} B")


class Fat32Reader:
    def __init__(self, path: str):
        self.f = open(path, "rb")
        bpb = self._read_sector(0)
        self.bps = struct.unpack_from("<H", bpb, 11)[0]
        self.spc = bpb[13]
        self.reserved = struct.unpack_from("<H", bpb, 14)[0]
        self.fats = bpb[16]
        self.fat_sz = struct.unpack_from("<I", bpb, 36)[0]
        self.root_clus = struct.unpack_from("<I", bpb, 44)[0]
        self.fat_start = self.reserved * self.bps
        self.data_start = (self.reserved + self.fats * self.fat_sz) * self.bps
        self.cluster_bytes = self.spc * self.bps

    def close(self) -> None:
        self.f.close()

    def _read_sector(self, lba: int) -> bytes:
        self.f.seek(lba * SECTOR)
        return self.f.read(SECTOR)

    def _next_cluster(self, clus: int) -> int:
        self.f.seek(self.fat_start + clus * 4)
        return struct.unpack("<I", self.f.read(4))[0] & 0x0FFFFFFF

    def read_chain(self, start_clus: int, size: int | None = None) -> bytes:
        if start_clus < 2:
            return b""
        out = bytearray()
        clus = start_clus
        seen = set()
        while 2 <= clus < EOC and clus not in seen:
            seen.add(clus)
            self.f.seek(self.data_start + (clus - 2) * self.cluster_bytes)
            out.extend(self.f.read(self.cluster_bytes))
            if size is not None and len(out) >= size:
                return bytes(out[:size])
            clus = self._next_cluster(clus)
        return bytes(out if size is None else out[:size])

    def list_dir(self, clus: int) -> list[tuple[str, bool, int, int]]:
        raw = self.read_chain(clus)
        entries = []
        lfn_parts: list[str] = []
        for off in range(0, len(raw), 32):
            e = raw[off:off + 32]
            if len(e) < 32 or e[0] == 0x00:
                break
            if e[0] == 0xE5:
                lfn_parts.clear()
                continue
            attr = e[11]
            if attr == 0x0F:
                chars = e[1:11] + e[14:26] + e[28:32]
                part = chars.decode("utf-16-le", errors="ignore").split("\x00", 1)[0]
                lfn_parts.insert(0, part)
                continue
            if attr & 0x08:
                lfn_parts.clear()
                continue
            name8 = e[0:8].decode("ascii", errors="replace").rstrip(" ")
            ext3 = e[8:11].decode("ascii", errors="replace").rstrip(" ")
            short = f"{name8}.{ext3}" if ext3 else name8
            name = "".join(lfn_parts) if lfn_parts else short
            lfn_parts.clear()
            if name in (".", ".."):
                continue
            hi = struct.unpack_from("<H", e, 20)[0]
            lo = struct.unpack_from("<H", e, 26)[0]
            first_clus = (hi << 16) | lo
            size = struct.unpack_from("<I", e, 28)[0]
            entries.append((name, bool(attr & 0x10), first_clus, size))
        return entries

    def walk(self, clus: int | None = None, prefix: str = "") -> list[tuple[str, bool, int, int]]:
        if clus is None:
            clus = self.root_clus
        results = []
        for name, is_dir, fclus, size in self.list_dir(clus):
            full = f"{prefix}/{name}"
            results.append((full, is_dir, fclus, size))
            if is_dir and fclus >= 2:
                results.extend(self.walk(fclus, full))
        return results

    def read_path(self, target: str) -> bytes:
        target_norm = "/" + target.strip("/").lower()
        for full, is_dir, fclus, size in self.walk():
            if not is_dir and full.lower() == target_norm:
                return self.read_chain(fclus, size)
        raise FileNotFoundError(target)


def main() -> int:
    ap = argparse.ArgumentParser(description="Create or inspect a raw FAT32 image")
    sub = ap.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("create", help="Create a blank FAT32 image")
    c.add_argument("image", help="Output image path")
    c.add_argument("--size-mib", type=int, default=64, help="Image size in MiB (default: 64)")
    c.add_argument("--spc", type=int, default=0, help="Sectors per cluster (0 = auto)")
    c.add_argument("--free-kib", type=int, default=None, help="Fill the card, leaving only this much free")

    ls = sub.add_parser("ls", help="List files in a FAT32 image")
    ls.add_argument("image", help="FAT32 image path")

    cat = sub.add_parser("cat", help="Print a file from a FAT32 image")
    cat.add_argument("image", help="FAT32 image path")
    cat.add_argument("path", help="Path inside image (e.g. /trips/t000001.gpx)")

    args = ap.parse_args()
    if args.cmd == "create":
        create_fat32(args.image, args.size_mib, args.spc, free_kib=args.free_kib)
        return 0
    reader = Fat32Reader(args.image)
    try:
        if args.cmd == "ls":
            for full, is_dir, _clus, size in reader.walk():
                kind = "DIR " if is_dir else "FILE"
                print(f"{kind} {size:10d}  {full}")
        elif args.cmd == "cat":
            sys.stdout.buffer.write(reader.read_path(args.path))
    finally:
        reader.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
