#!/usr/bin/env python3
"""Offline FAT32 consistency checker for emulated microSD images (stdlib only).

Checks BPB, FSInfo, FAT[0]/FAT[1] in both copies, FAT copy equality, directory
entries (including '.'/'..'), cluster chains (range, termination, no loops, no
cross-links, no chains through 0/1), and lost clusters. Classifies an image as
'ok', 'benign' (lost clusters or an unfinished FAT copy sync), or 'damaged'.
"""

from __future__ import annotations

import argparse
from array import array
from dataclasses import dataclass, field
import json
from pathlib import Path
import struct
import sys
import zlib

SECTOR, FAT_MASK, EOC, BAD_CLUSTER, FIRST_RESERVED = 512, 0x0FFFFFFF, 0x0FFFFFF8, 0x0FFFFFF7, 0x0FFFFFF0
FSINFO_SIGS = (0x41615252, 0x61417272, 0xAA550000)
FAT32_PART_TYPES = frozenset({0x0B, 0x0C})


@dataclass
class FatCheckReport:
    path: str
    status: str = "ok"
    damaged: list[str] = field(default_factory=list)
    benign: list[str] = field(default_factory=list)
    benign_kinds: list[str] = field(default_factory=list)
    fat_diffs: list[tuple[int, int, int]] = field(default_factory=list)
    fat_diff_sectors: list[int] = field(default_factory=list)
    lost_clusters: list[int] = field(default_factory=list)
    files_checked: int = 0
    dirs_checked: int = 0
    bpb: dict[str, int] = field(default_factory=dict)
    diag_entries: list[tuple[str, int, int, bool]] = field(default_factory=list)
    fat0_sector0: bytes = b""
    fat1_sector0: bytes = b""

    def to_dict(self) -> dict[str, object]:
        return {
            "path": self.path, "status": self.status,
            "damaged": list(self.damaged), "benign": list(self.benign),
            "benign_kinds": list(self.benign_kinds),
            "fat_diff_count": len(self.fat_diffs), "fat_diff_sectors": list(self.fat_diff_sectors),
            "fat_diffs_sample": [
                {"cluster": i, "fat0": f"0x{a:08X}", "fat1": f"0x{b:08X}"} for i, a, b in self.fat_diffs[:32]
            ],
            "lost_cluster_count": len(self.lost_clusters), "lost_clusters_sample": self.lost_clusters[:32],
            "files_checked": self.files_checked, "dirs_checked": self.dirs_checked, "bpb": dict(self.bpb),
        }


def hex_dump(data: bytes, base_offset: int = 0) -> str:
    lines = []
    for off in range(0, len(data), 16):
        chunk = data[off:off + 16]
        hex_part = " ".join(f"{b:02x}" for b in chunk)
        ascii_part = "".join(chr(b) if 32 <= b < 127 else "." for b in chunk)
        lines.append(f"{base_offset + off:04x}: {hex_part:<47}  |{ascii_part}|")
    return "\n".join(lines)


def _looks_like_bpb(sec: bytes) -> bool:
    if len(sec) < SECTOR or sec[510:512] != b"\x55\xAA":
        return False
    jump_ok = (sec[0] == 0xEB and sec[2] == 0x90) or sec[0] == 0xE9
    bps, spc, rsvd, fats = struct.unpack_from("<HBHB", sec, 11)
    return jump_ok and bps == SECTOR and 0 < spc <= 128 and (spc & (spc - 1)) == 0 and rsvd > 0 and fats > 0


def _find_boot_lba(f, file_size: int) -> tuple[int, bytes] | None:
    if file_size < SECTOR:
        return None
    f.seek(0)
    sec0 = f.read(SECTOR)
    if _looks_like_bpb(sec0):
        return 0, sec0
    if len(sec0) == SECTOR and sec0[510:512] == b"\x55\xAA":
        for i in range(4):
            off = 446 + i * 16
            lba = struct.unpack_from("<I", sec0, off + 8)[0]
            if sec0[off + 4] in FAT32_PART_TYPES and lba > 0 and (lba + 1) * SECTOR <= file_size:
                f.seek(lba * SECTOR)
                cand = f.read(SECTOR)
                if _looks_like_bpb(cand):
                    return lba, cand
    return None


def _load_fat_array(raw: bytes) -> array:
    arr = array("I")
    arr.frombytes(raw)
    if sys.byteorder != "little":
        arr.byteswap()
    return arr


def _valid_entry(val: int, last_cluster: int) -> bool:
    m = val & FAT_MASK
    return m == 0 or (2 <= m <= last_cluster and m < FIRST_RESERVED) or m == BAD_CLUSTER or m >= EOC


def _short_name(e: bytes) -> str:
    n8 = e[0:8].decode("ascii", errors="replace").rstrip(" ")
    e3 = e[8:11].decode("ascii", errors="replace").rstrip(" ")
    return f"{n8}.{e3}" if e3 else n8


def check_image(path: str | Path) -> FatCheckReport:
    """Inspect a raw FAT32 image and classify it as ok, benign, or damaged."""
    img_path = Path(path)
    report = FatCheckReport(path=str(img_path))

    def fail(msg: str) -> FatCheckReport:
        report.damaged.append(msg)
        report.status = "damaged"
        return report

    if not img_path.is_file():
        return fail(f"image missing: {img_path}")

    file_size = img_path.stat().st_size
    with img_path.open("rb") as f:
        found = _find_boot_lba(f, file_size)
        if found is None:
            return fail("invalid or missing FAT32 boot sector (BPB)")

        start_lba, bpb = found
        bps, spc, reserved, num_fats, root_ent, tot16, media, fat_sz16 = struct.unpack_from("<HBHBHHBH", bpb, 11)
        tot32, fat_sz32, ext_flags, fs_ver, root_clus, fsinfo_sec = struct.unpack_from("<IIHHIH", bpb, 32)
        tot_sec = tot16 or tot32
        if root_ent != 0 or fat_sz16 != 0 or fs_ver != 0 or fat_sz32 == 0 or tot_sec == 0:
            return fail("invalid FAT32 BPB fields (RootEntCnt/FATSz16/FSVer/FATSz32/TotSec)")
        if (start_lba + tot_sec) * bps > file_size:
            return fail(f"image truncated: BPB TotSec={tot_sec} ({(start_lba + tot_sec) * bps} B) > {file_size} B")
        data_offset = reserved + num_fats * fat_sz32
        if data_offset >= tot_sec:
            return fail("BPB data region starts past end of volume")
        clusters = (tot_sec - data_offset) // spc
        last_cluster = clusters + 1
        entries_per_sector = bps // 4
        if not (0xFFF5 < clusters <= 0x0FFFFFF5) or fat_sz32 * entries_per_sector < clusters + 2:
            return fail(f"FAT32 cluster count {clusters} or FATSz32 {fat_sz32} out of range")
        if not (2 <= root_clus <= last_cluster):
            return fail(f"RootClus {root_clus} outside 2..{last_cluster}")
        if (ext_flags & 0x80) and (ext_flags & 0x0F) != 0:
            report.damaged.append(f"unsupported ExtFlags 0x{ext_flags:04X} (mirroring off, non-zero active FAT)")
        if num_fats != 2:
            report.damaged.append(f"expected 2 FAT copies, found NumFATs={num_fats}")

        report.bpb = dict(start_lba=start_lba, bps=bps, spc=spc, reserved=reserved, num_fats=num_fats,
                          fat_sz=fat_sz32, tot_sec=tot_sec, clusters=clusters, root_clus=root_clus,
                          fsinfo_sec=fsinfo_sec, media=media)

        # FSInfo validation.
        if fsinfo_sec == 0 or fsinfo_sec >= reserved:
            report.damaged.append(f"invalid FSInfo sector index {fsinfo_sec} (reserved={reserved})")
        else:
            f.seek((start_lba + fsinfo_sec) * bps)
            fsi = f.read(bps)
            sigs = tuple(struct.unpack_from("<I", fsi, off)[0] for off in (0, 484, 508))
            if sigs != FSINFO_SIGS:
                report.damaged.append(
                    f"corrupt FSInfo signatures (lead=0x{sigs[0]:08X} struct=0x{sigs[1]:08X} trail=0x{sigs[2]:08X})"
                )

        # Read FAT copies and validate reserved & data entries in both copies.
        fat_bytes = fat_sz32 * bps
        f.seek((start_lba + reserved) * bps)
        fat0_raw = f.read(fat_bytes)
        report.fat0_sector0 = fat0_raw[:SECTOR]
        fat0 = _load_fat_array(fat0_raw)
        fat1_raw, fat1 = b"", None
        if num_fats >= 2:
            f.seek((start_lba + reserved + fat_sz32) * bps)
            fat1_raw = f.read(fat_bytes)
            report.fat1_sector0 = fat1_raw[:SECTOR]
            fat1 = _load_fat_array(fat1_raw)

        expected_fat0 = 0x0FFFFF00 | media
        tables = [("FAT0", fat0)] + ([("FAT1", fat1)] if fat1 is not None else [])
        bad_entries = 0
        for label, table in tables:
            e0, e1 = table[0] & FAT_MASK, table[1] & FAT_MASK
            if e0 != expected_fat0:
                report.damaged.append(f"{label}[0]=0x{table[0]:08X} (masked 0x{e0:08X}, expected 0x{expected_fat0:08X})")
            if (e1 | 0x0C000000) < EOC:
                report.damaged.append(f"{label}[1]=0x{table[1]:08X} (invalid EOC/flags)")
            for c in range(2, last_cluster + 1):
                if not _valid_entry(table[c], last_cluster):
                    if bad_entries < 16:
                        report.damaged.append(f"{label}[{c}]=0x{table[c]:08X} invalid cluster value")
                    bad_entries += 1
        if bad_entries > 16:
            report.damaged.append(f"... and {bad_entries - 16} more invalid FAT entries")

        if fat1 is not None and fat0_raw != fat1_raw:
            diff_secs: set[int] = set()
            for idx in range(len(fat0)):
                if fat0[idx] != fat1[idx]:
                    report.fat_diffs.append((idx, fat0[idx], fat1[idx]))
                    diff_secs.add(idx // entries_per_sector)
            report.fat_diff_sectors = sorted(diff_secs)
            report.benign_kinds.append("fat_copy_mismatch")
            sample = ", ".join(f"[{i}]:0x{a:08X}!=0x{b:08X}" for i, a, b in report.fat_diffs[:6])
            more = f" (+{len(report.fat_diffs) - 6} more)" if len(report.fat_diffs) > 6 else ""
            report.benign.append(
                f"FAT copy mismatch: {len(report.fat_diffs)} entry(s) in "
                f"{len(report.fat_diff_sectors)} sector(s) {report.fat_diff_sectors[:8]} ({sample}{more})"
            )

        # Traverse directory tree and validate every cluster chain against FAT0.
        data_start_byte = (start_lba + data_offset) * bps
        cluster_bytes = spc * bps
        owner_of: dict[int, str] = {}

        def walk_chain(start: int, owner: str, is_dir: bool, size: int) -> list[int]:
            if start == 0:
                if is_dir:
                    report.damaged.append(f"{owner}: directory has start cluster 0")
                elif size > 0:
                    report.damaged.append(f"{owner}: start cluster 0 with non-zero size {size}")
                return []
            if start == 1 or not (2 <= start <= last_cluster):
                report.damaged.append(f"{owner}: invalid start cluster {start} (valid 2..{last_cluster})")
                return []
            chain: list[int] = []
            seen: set[int] = set()
            c = start
            while True:
                if c in seen:
                    report.damaged.append(f"{owner}: cluster chain loop at cluster {c}")
                    break
                if c in owner_of:
                    report.damaged.append(f"{owner}: cross-linked cluster {c} (also owned by {owner_of[c]})")
                    break
                seen.add(c)
                owner_of[c] = owner
                chain.append(c)
                nxt = fat0[c] & FAT_MASK
                if nxt >= EOC:
                    break
                if nxt in (0, 1, BAD_CLUSTER) or nxt > last_cluster:
                    kind = {0: "free cluster 0", 1: "cluster 1", BAD_CLUSTER: "bad cluster"}.get(
                        nxt, f"out of range ({nxt} > {last_cluster})"
                    )
                    report.damaged.append(f"{owner}: chain at cluster {c} passes through {kind}")
                    break
                c = nxt
            if not is_dir and size > len(chain) * cluster_bytes:
                report.damaged.append(
                    f"{owner}: file size {size} B exceeds chain capacity {len(chain) * cluster_bytes} B"
                )
            return chain

        queue: list[tuple[str, int, int | None]] = [("/", root_clus, None)]
        while queue:
            dir_path, dir_clus, parent_clus = queue.pop(0)
            chain = walk_chain(dir_clus, dir_path, True, 0)
            report.dirs_checked += 1
            if not chain:
                continue
            raw_dir = bytearray()
            for c in chain:
                f.seek(data_start_byte + (c - 2) * cluster_bytes)
                raw_dir.extend(f.read(cluster_bytes))
            lfn: list[str] = []
            dots = [0, 0]
            for off in range(0, len(raw_dir), 32):
                e = raw_dir[off:off + 32]
                if len(e) < 32 or e[0] == 0x00:
                    break
                if e[0] == 0xE5:
                    lfn.clear()
                    continue
                attr = e[11]
                if attr == 0x0F:
                    part = (e[1:11] + e[14:26] + e[28:32]).decode("utf-16-le", errors="ignore").split("\x00", 1)[0]
                    lfn.insert(0, part)
                    continue
                if attr & 0x08:
                    lfn.clear()
                    continue
                short = _short_name(e)
                name = "".join(lfn) if lfn else short
                lfn.clear()
                is_dir = bool(attr & 0x10)
                first_clus = (struct.unpack_from("<H", e, 20)[0] << 16) | struct.unpack_from("<H", e, 26)[0]
                size = struct.unpack_from("<I", e, 28)[0]

                if dir_path.lower() == "/diag":
                    report.diag_entries.append((short, first_clus, size, is_dir))
                if short in (".", ".."):
                    idx = 0 if short == "." else 1
                    dots[idx] += 1
                    if parent_clus is None:
                        report.damaged.append(f"root directory contains {short!r} entry")
                    else:
                        valid = {dir_clus} if idx == 0 else ({0, root_clus} if parent_clus == root_clus else {parent_clus})
                        if not is_dir or first_clus not in valid or size != 0:
                            report.damaged.append(
                                f"{dir_path}: invalid {short!r} entry (dir={is_dir} clus={first_clus} expected={sorted(valid)} size={size})"
                            )
                    continue

                child = f"/{name}" if dir_path == "/" else f"{dir_path}/{name}"
                if is_dir:
                    if size != 0:
                        report.damaged.append(f"{child}: directory has non-zero size {size}")
                    queue.append((child, first_clus, dir_clus))
                else:
                    report.files_checked += 1
                    walk_chain(first_clus, child, False, size)

            if parent_clus is not None:
                for label, count in ((".", dots[0]), ("..", dots[1])):
                    if count != 1:
                        report.damaged.append(f"{dir_path}: expected 1 {label!r} entry, found {count}")

        for c in range(2, last_cluster + 1):
            v = fat0[c] & FAT_MASK
            if v != 0 and v != BAD_CLUSTER and _valid_entry(v, last_cluster) and c not in owner_of:
                report.lost_clusters.append(c)
        if report.lost_clusters:
            report.benign_kinds.append("lost_clusters")
            report.benign.append(f"lost clusters: {len(report.lost_clusters)}")

    report.status = "damaged" if report.damaged else ("benign" if report.benign else "ok")
    return report


def signature_782(path: str | Path) -> dict[str, object]:
    """Measure the tracker #782 incident signature, independent of the generic status.

    The incident left four things: the FAT region zeroed, both copies of FAT
    sector 0 overwritten with the same bytes, an ack record (an 80-byte ELG
    record with a valid CRC) where FAT[0] and FAT[1] should be, and a /DIAG
    folder holding only an empty ack file at cluster 0. The ack's first eight
    bytes may have been replaced by FAT[0] and FAT[1], so the CRC is also tried
    with the ELG2 header restored (`ack_crc_restored_header`). Directory reads
    include the first cluster even when its FAT link is erased, because that
    is the surviving evidence. Read-only: this never repairs the image.
    """
    result = dict(fat_region_zeroed=0.0, fat0_overwritten_both=False, ack_record_in_fat=False,
                  ack_crc_as_is=False, ack_crc_restored_header=False,
                  diag_single_ack_cluster0=False, full_match=False, diag_entries=[])
    size = Path(path).stat().st_size
    with Path(path).open("rb") as f:
        found = _find_boot_lba(f, size)
        if found is None:
            return {**result, "error": "missing FAT32 BPB"}
        start, b = found
        spc, reserved, copies = b[13], struct.unpack_from("<H", b, 14)[0], b[16]
        fat_sz, root = struct.unpack_from("<I", b, 36)[0], struct.unpack_from("<I", b, 44)[0]
        data = start + reserved + copies * fat_sz
        if copies != 2 or not fat_sz or data * SECTOR >= size:
            return {**result, "error": "unsupported FAT geometry"}
        starts = [start + reserved + i * fat_sz for i in range(2)]
        sectors = []
        for lba in starts:
            f.seek(lba * SECTOR)
            sectors.append(f.read(SECTOR))
        f.seek((start + 9) * SECTOR)
        region = f.read(max(0, data - start - 9) * SECTOR)
        checked = [region[i:i + SECTOR] for i in range(0, len(region), SECTOR)
                   if start + 9 + i // SECTOR not in starts]
        result["fat_region_zeroed"] = sum(s == bytes(SECTOR) for s in checked) / len(checked) if checked else 0.0
        result["fat_reserved_values"] = [struct.unpack_from("<II", s) for s in sectors]
        expected = 0x0FFFFF00 | b[21]
        result["fat0_overwritten_both"] = sectors[0] == sectors[1] and all(
            (struct.unpack_from("<I", s)[0] & FAT_MASK) != expected for s in sectors)

        def ack_ok(record: bytes) -> bool:
            return (record[:4] in (b"ELG1", b"ELG2") and struct.unpack_from("<Q", record, 8)[0] > 0
                    and zlib.crc32(record[:76]) == struct.unpack_from("<I", record, 76)[0])

        record = sectors[0][:80]
        result["ack_crc_as_is"] = ack_ok(record)
        result["ack_crc_restored_header"] = ack_ok(b"ELG2" + bytes(4) + record[8:])
        result["ack_record_in_fat"] = result["ack_crc_as_is"] or result["ack_crc_restored_header"]

        def entries(cluster):
            out, seen = [], set()
            while 2 <= cluster < EOC and cluster not in seen:
                seen.add(cluster)
                offset = (data + (cluster - 2) * spc) * SECTOR
                if offset + spc * SECTOR > size:
                    break
                f.seek(offset)
                raw = f.read(spc * SECTOR)
                for i in range(0, len(raw), 32):
                    e = raw[i:i + 32]
                    if e[0] == 0:
                        return out
                    if e[0] == 0xE5 or e[11] == 0x0F or e[11] & 8:
                        continue
                    out.append(dict(name=_short_name(e), directory=bool(e[11] & 16),
                                    cluster=(struct.unpack_from("<H", e, 20)[0] << 16)
                                    | struct.unpack_from("<H", e, 26)[0], size=struct.unpack_from("<I", e, 28)[0]))
                f.seek(starts[0] * SECTOR + cluster * 4)
                raw_link = f.read(4)
                if len(raw_link) != 4:
                    break
                cluster = struct.unpack("<I", raw_link)[0] & FAT_MASK
            return out

        diag = next((e for e in entries(root) if e["name"].lower() == "diag" and e["directory"]), None)
        listing = entries(diag["cluster"]) if diag else []
        result["diag_entries"] = listing
        result["diag_single_ack_cluster0"] = len(listing) == 1 and (
            listing[0]["name"].upper() in ("ACK-0", "ACK-1") and not listing[0]["directory"]
            and listing[0]["cluster"] == 0 and listing[0]["size"] == 0)
        result["full_match"] = bool(result["fat_region_zeroed"] == 1.0 and result["fat0_overwritten_both"]
                                    and result["ack_record_in_fat"] and result["diag_single_ack_cluster0"])
    return result


def format_report(report: FatCheckReport, *, dump_fat0: bool = False) -> str:
    lines = [f"STATUS: {report.status} ({report.path})"]
    if report.bpb:
        b = report.bpb
        lines.append(
            f"  BPB: clusters={b['clusters']} spc={b['spc']} fat_sz={b['fat_sz']} "
            f"fats={b['num_fats']} root={b['root_clus']} fsinfo={b['fsinfo_sec']}"
        )
    lines.append(f"  checked: {report.dirs_checked} dir(s), {report.files_checked} file(s)")
    lines += [f"  DAMAGED: {item}" for item in report.damaged]
    lines += [f"  BENIGN:  {item}" for item in report.benign]
    if dump_fat0 and report.fat0_sector0:
        for label, sec in (("FAT0", report.fat0_sector0), ("FAT1", report.fat1_sector0)):
            if sec:
                lines.append(f"  {label} sector 0:")
                lines.extend("    " + ln for ln in hex_dump(sec).splitlines())
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Offline FAT32 consistency checker for SD card images")
    ap.add_argument("image", type=Path, help="Path to raw FAT32 SD image")
    ap.add_argument("--json", action="store_true", dest="as_json", help="Print JSON report")
    ap.add_argument("--dump-fat0", action="store_true", help="Include hex dump of FAT0/FAT1 sector 0")
    args = ap.parse_args(argv)
    if not args.image.is_file():
        print(f"fatcheck: file not found: {args.image}", file=sys.stderr)
        return 2
    report = check_image(args.image)
    print(json.dumps(report.to_dict(), indent=2) if args.as_json else format_report(report, dump_fat0=args.dump_fat0))
    return 1 if report.status == "damaged" else 0


if __name__ == "__main__":
    raise SystemExit(main())
