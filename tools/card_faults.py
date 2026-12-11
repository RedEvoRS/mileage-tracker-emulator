"""Seeded, offline card-controller failure models; never use on physical media.

Everything here edits an emulated card image while the emulated chip is stopped.
What these functions write is the *test's* doing, never the firmware's: callers
must keep injected sectors apart from sectors the firmware changed later.
"""

import mmap
from pathlib import Path
import random
import re
import struct
import zlib

import fatcheck

# Card-controller failures, applied to what the previous cycle wrote.
FAILURE_MODELS = ("torn", "dropped", "au_revert", "au_erase", "remapped", "fat_wipe_782")
# Hand-built starting states aimed at particular firmware paths.
START_STATES = ("fat_first_sector_ack", "ack_corrupt", "diag_dir_zero", "diag_missing",
                "fat_wipe_diag_zero", "ack_alias_fat0", "ack_alias_used_card", "ack_alias_high", "ack_alias_high_all", "ack_alias_high_zero",
                "ack_alias_high_far")
MODELS = FAILURE_MODELS + START_STATES
SECTOR = 512
REAL_HEADER = struct.pack("<II", 0, 0x7FFFFFFF)  # bytes 0-7 as found on the real card


def changed_sectors(before: Path, after: Path) -> list[int]:
    if before.stat().st_size != after.stat().st_size:
        raise ValueError("image sizes differ")
    out, chunk = [], 256 * SECTOR
    with before.open("rb") as a, after.open("rb") as b:
        with mmap.mmap(a.fileno(), 0, access=mmap.ACCESS_READ) as x, \
                mmap.mmap(b.fileno(), 0, access=mmap.ACCESS_READ) as y:
            for base in range(0, len(x), chunk):
                left, right = x[base:base + chunk], y[base:base + chunk]
                if left != right:
                    out += [(base + i) // SECTOR for i in range(0, len(left), SECTOR)
                            if left[i:i + SECTOR] != right[i:i + SECTOR]]
    return out


def geometry(image: Path) -> dict[str, int]:
    """Layout from the image's own boot sector (cheap: no FAT walk)."""
    with image.open("rb") as f:
        found = fatcheck._find_boot_lba(f, image.stat().st_size)
    if not found:
        raise ValueError("valid BPB required")
    start, boot = found
    bps, spc, reserved, fats = struct.unpack_from("<HBHB", boot, 11)
    total = struct.unpack_from("<H", boot, 19)[0] or struct.unpack_from("<I", boot, 32)[0]
    fat_sz, root = struct.unpack_from("<I", boot, 36)[0], struct.unpack_from("<I", boot, 44)[0]
    data = start + reserved + fats * fat_sz
    return dict(start=start, spc=spc, reserved=reserved, fats=fats, fat_sz=fat_sz, root=root,
                fat=start + reserved, data=data, clusters=(total - (data - start)) // spc,
                media=boot[21], fsinfo=struct.unpack_from("<H", boot, 48)[0])


def _short_entries(f, g: dict, cluster: int, limit: int = 4):
    """(file offset, 32-byte entry) of a directory. Safe on damaged images:
    reads the first cluster even if the FAT calls it free, never loops."""
    seen = set()
    while 2 <= cluster <= g["clusters"] + 1 and cluster not in seen and len(seen) < limit:
        seen.add(cluster)
        base = (g["data"] + (cluster - 2) * g["spc"]) * SECTOR
        f.seek(base)
        block = f.read(g["spc"] * SECTOR)
        for pos in range(0, len(block), 32):
            if not block[pos]:
                return
            yield base + pos, block[pos:pos + 32]
        f.seek(g["fat"] * SECTOR + cluster * 4)
        cluster = struct.unpack("<I", f.read(4))[0] & fatcheck.FAT_MASK


def list_dir(image: Path, folder: str) -> list[dict]:
    """Short-name entries of a root subfolder (name, cluster, size, offset)."""
    g = geometry(image)

    def parse(offset, e):
        cluster = struct.unpack_from("<H", e, 20)[0] << 16 | struct.unpack_from("<H", e, 26)[0]
        return dict(name=fatcheck._short_name(e), cluster=cluster, offset=offset, attr=e[11],
                    size=struct.unpack_from("<I", e, 28)[0])

    def live(cluster, f):
        return [parse(off, e) for off, e in _short_entries(f, g, cluster)
                if e[0] != 0xE5 and e[11] != 0x0F and not e[11] & 8]

    with image.open("rb") as f:
        parent = next((e for e in live(g["root"], f)
                       if e["name"].upper() == folder.upper() and e["attr"] & 16), None)
        if not parent:
            return []
        return [e for e in live(parent["cluster"], f) if e["name"] not in (".", "..")]


def ack_record(generation: int, revision: int, epoch: int = 0) -> bytes:
    """An 80-byte ELG2 metadata record, as EventLog::save() builds it."""
    record = bytearray(80)
    record[:4] = b"ELG2"
    struct.pack_into("<Q", record, 8, generation)
    struct.pack_into("<I", record, 24, 1)       # next segment id
    struct.pack_into("<Q", record, 32, revision)
    record[60] = 1                              # revisionReady
    struct.pack_into("<Q", record, 64, epoch)
    struct.pack_into("<I", record, 76, zlib.crc32(record[:76]))
    return bytes(record)


def ack_slots(image: Path) -> list[tuple[str, int, bytes]]:
    """Valid /diag/ack-N records: (name, file offset of the record, bytes)."""
    g, out = geometry(image), []
    rows = list_dir(image, "diag")
    with image.open("rb") as f:
        for row in rows:
            if row["name"].upper() not in ("ACK-0", "ACK-1") or row["cluster"] < 2 or row["size"] != 80:
                continue
            offset = (g["data"] + (row["cluster"] - 2) * g["spc"]) * SECTOR
            f.seek(offset)
            record = f.read(80)
            if record[:4] == b"ELG2" and zlib.crc32(record[:76]) == struct.unpack_from("<I", record, 76)[0]:
                out.append((row["name"], offset, record))
    return out


def _set_next_free(f, g: dict, cluster: int = 0xFFFFFFFF) -> None:
    for sec in (g["fsinfo"], 6 + g["fsinfo"]):
        if sec < g["reserved"]:
            f.seek((g["start"] + sec) * SECTOR + 492)
            f.write(struct.pack("<I", cluster))


def relocate_files(f, g: dict, rows: list[dict], floor: int = 20, low_slots: list[int] | None = None,
                   hint: int | None = None) -> list[dict]:
    """TEST EDIT: move each file's data to the first free clusters at or above
    `floor`, in both FAT copies and the directory entry. Names unchanged.

    `rows` come from list_dir(); only plain files with data move. The image
    must be healthy (FAT 1 is trusted). Returns what moved, for the record.
    """
    cluster_bytes = g["spc"] * SECTOR
    window = 1024
    f.seek(g["fat"] * SECTOR)
    fat = list(struct.unpack(f"<{window}I", f.read(window * 4)))
    moved, cursors = [], {}
    for row in sorted(rows, key=lambda r: r["offset"]):
        cursor = cursors.get(row.get("floor", floor), row.get("floor", floor))
        if row["attr"] & 16 or not row["size"] or row["cluster"] < 2:
            continue
        chain, c = [], row["cluster"]
        while 2 <= c < window and len(chain) < 64:
            chain.append(c)
            c = fat[c] & fatcheck.FAT_MASK
            if c >= 0x0FFFFFF8:
                break
        new = []
        if row.get("low") and len(chain) == 1 and low_slots:  # a named spot below `floor`
            slot = next((c for c in low_slots if fat[c] == 0), None)
            if slot is not None:
                new.append(slot)
                fat[slot] = 0x0FFFFFFF
        while len(new) < len(chain):
            while fat[cursor] != 0 and cursor < window - 1:
                cursor += 1
            new.append(cursor)
            fat[cursor] = 0x0FFFFFFF  # reserved until linked below
        cursors[row.get("floor", floor)] = cursor
        for src, dst in zip(chain, new, strict=True):
            f.seek((g["data"] + (src - 2) * g["spc"]) * SECTOR)
            block = f.read(cluster_bytes)
            f.seek((g["data"] + (dst - 2) * g["spc"]) * SECTOR)
            f.write(block)
        for src in chain:
            fat[src] = 0
        for i, dst in enumerate(new):
            fat[dst] = new[i + 1] if i + 1 < len(new) else 0x0FFFFFFF
        f.seek(row["offset"] + 20)
        f.write(struct.pack("<H", new[0] >> 16))
        f.seek(row["offset"] + 26)
        f.write(struct.pack("<H", new[0] & 0xFFFF))
        moved.append(dict(name=row["name"], folder=row.get("folder"), old=chain, new=new))
    for copy in range(2):
        f.seek((g["fat"] + copy * g["fat_sz"]) * SECTOR)
        f.write(struct.pack(f"<{window}I", *fat))
    _set_next_free(f, g, hint or max(cursors.values(), default=floor) + 1)
    return moved


def _wipe_fats(f, g: dict) -> dict:
    """Sectors 9..data-1 read back as zero, as on the real card."""
    first, count = g["start"] + 9, g["data"] - g["start"] - 9
    f.seek(first * SECTOR)
    effective = f.read(count * SECTOR) != bytes(count * SECTOR)
    f.seek(first * SECTOR)
    f.write(bytes(count * SECTOR))
    _set_next_free(f, g)
    return dict(first_sector=first, sector_count=count, effective=effective)


def _start_state(image: Path, model: str, g: dict) -> dict:
    detail: dict = dict(effective=True)
    alias = model.startswith("ack_alias_")
    needs_slots = alias or model in ("fat_first_sector_ack", "ack_corrupt")
    if model.startswith("ack_alias_high"):
        # TEST EDIT first: queued trips move to clusters 20..127 (so firmware updates
        # to them touch FAT entries outside the record's words). _all also moves the
        # ack and segment files there, _zero puts them on zero words of the record,
        # _far puts them beyond FAT sector 0 and leaves the allocator hint inside it.
        # Directories stay where they are.
        with image.open("r+b") as f:
            trips = [{**r, "folder": "trips"} for r in list_dir(image, "trips")]
            diag = [{**r, "folder": "diag"} for r in list_dir(image, "diag")]
            low = hint = None
            if model == "ack_alias_high":
                diag = []
            elif model == "ack_alias_high_zero":
                # Zero record words read as free clusters, so truncating such a file
                # finds nothing to free.
                diag = [{**r, "low": True} for r in diag]
                record = max((rec for _, _, rec in ack_slots(image)), key=lambda x: struct.unpack_from("<Q", x, 8)[0])
                low = [c for c, w in enumerate(struct.unpack("<20I", record[:80])) if c >= 2 and w == 0]
                detail["zero_word_clusters"] = low
            elif model == "ack_alias_high_far":
                diag = [{**r, "floor": 128} for r in diag]
                hint = 40
            detail["relocated"] = relocate_files(f, g, trips + diag, low_slots=low, hint=hint)
        high = [c for item in detail["relocated"] if item["folder"] == "trips" for c in item["new"]]
        detail["relocated_max_cluster"] = max(high, default=0)
        if not high or not 20 <= min(high) <= max(high) <= 127:
            return dict(reason=f"trip clusters outside 20..127: {high[:8]}")
    slots = ack_slots(image) if needs_slots else []
    if needs_slots and not slots:
        return dict(reason="no valid ELG2 ack slot")
    diag = None
    if model in ("diag_dir_zero", "diag_missing", "fat_wipe_diag_zero"):
        with image.open("rb") as f:
            for offset, e in _short_entries(f, g, g["root"]):
                if e[0] != 0xE5 and e[11] != 0x0F and e[11] & 16 and fatcheck._short_name(e).upper() == "DIAG":
                    diag = (offset, struct.unpack_from("<H", e, 20)[0] << 16 | struct.unpack_from("<H", e, 26)[0])
        if not diag:
            return dict(reason="no /diag directory")
    with image.open("r+b") as f:
        if model == "ack_corrupt":
            for _, offset, _ in slots:
                f.seek(offset)
                f.write(b"BAD!")
            detail["ack_slots"] = [name for name, _, _ in slots]
        elif model == "fat_first_sector_ack":
            latest = max(slots, key=lambda row: struct.unpack_from("<Q", row[2], 8)[0])[2]
            revision = max(struct.unpack_from("<Q", r, 32)[0] for _, _, r in slots) + 1
            payload = bytearray(ack_record(1, revision, struct.unpack_from("<Q", latest, 64)[0]).ljust(SECTOR, b"\0"))
            payload[:8] = REAL_HEADER
            for copy in range(2):
                f.seek((g["fat"] + copy * g["fat_sz"]) * SECTOR)
                f.write(payload)
            _set_next_free(f, g)
            detail.update(generation=1, revision=revision,
                          injected_fat_sectors=[g["fat"], g["fat"] + g["fat_sz"]])
        elif alias:
            # The newest ack's data sector also turns up as FAT 1 sector 0 only.
            latest = max(slots, key=lambda row: struct.unpack_from("<Q", row[2], 8)[0])[2]
            f.seek(g["fat"] * SECTOR)
            f.write(latest.ljust(SECTOR, b"\0"))
            detail["injected_fat_sectors"] = [g["fat"]]
            if model == "ack_alias_used_card":
                # A card in use allocates well past the 20 clusters whose FAT
                # entries the 80-byte record covers.
                _set_next_free(f, g, 40)
                detail["next_free_hint"] = 40
        elif model == "diag_missing":
            offset = diag[0]
            f.seek(offset)
            f.write(b"\xE5")
            offset -= 32
            while offset >= g["data"] * SECTOR:  # its long-name entries
                f.seek(offset)
                entry = f.read(32)
                if entry[11] != 0x0F or entry[0] == 0xE5:
                    break
                f.seek(offset)
                f.write(b"\xE5")
                offset -= 32
            detail["diag_cluster"] = diag[1]
        else:  # diag_dir_zero, fat_wipe_diag_zero
            f.seek((g["data"] + (diag[1] - 2) * g["spc"]) * SECTOR)
            f.write(bytes(SECTOR))
            detail["diag_cluster"] = diag[1]
            if model == "fat_wipe_diag_zero":
                detail.update(_wipe_fats(f, g))
                detail["effective"] = True
    return detail


def apply_fault(image: Path, before: Path, model: str, seed: int, *, held: bool = False,
                last_writes: list[int] | None = None) -> dict:
    """Mutate an emulated image only after the caller confirms the chip is off.

    "Recently written" comes from the sector write trace when there is one
    (last_writes, oldest first); otherwise a seeded pick among changed sectors,
    whose address order says nothing about write order. Allocation-unit
    failures also affect unchanged sectors, by definition.
    """
    if not held:
        raise ValueError("chip must be held off before card fault injection")
    if model not in MODELS:
        raise ValueError(f"unknown card failure model: {model}")
    rng = random.Random(seed)
    changed = changed_sectors(before, image)
    g = geometry(image)
    recent = (last_writes or [])[-8:]
    if model in ("au_revert", "au_erase"):
        anchor = recent[-1] if recent else (rng.choice(changed) if changed else None)
    else:
        pool = [lba for lba in dict.fromkeys(recent) if lba in set(changed)]
        anchor = rng.choice(pool or changed) if changed else None
    detail = dict(model=model, seed=seed, changed_sectors=changed[:64], changed_count=len(changed),
                  anchor_sector=anchor, anchor_source="write_trace" if recent else "changed_set",
                  applied=False)
    if model in START_STATES:
        detail.update(_start_state(image, model, g))
        detail["applied"] = bool(detail.get("effective"))
        return detail
    if model == "fat_wipe_782":
        with image.open("r+b") as f:
            detail.update(_wipe_fats(f, g))
        detail["applied"] = True
        return detail
    if anchor is None:
        return {**detail, "reason": "no completed changed sector"}
    with before.open("rb") as old, image.open("r+b") as new:
        if model in ("torn", "dropped", "remapped"):
            old.seek(anchor * SECTOR)
            previous = old.read(SECTOR)
            new.seek(anchor * SECTOR)
            current = new.read(SECTOR)
            target = anchor
            if model == "torn":
                split, fill = rng.randrange(1, SECTOR), rng.choice(("old", "00", "ff"))
                tail = previous if fill == "old" else bytes([0 if fill == "00" else 255]) * SECTOR
                payload = current[:split] + tail[split:]
                detail.update(split=split, tail=fill)
            elif model == "dropped":
                payload = previous
            else:
                # Half the time another FAT sector that is in use or just past it,
                # half the time anywhere on the card.
                bias = rng.choice((False, True))
                if bias:
                    target = g["fat"] + rng.randrange(8) + rng.choice((0, g["fat_sz"]))
                else:
                    target = rng.randrange(image.stat().st_size // SECTOR)
                payload = current
                detail["fat_biased"] = bias
            new.seek(target * SECTOR)
            detail["effective"] = new.read(SECTOR) != payload
            new.seek(target * SECTOR)
            new.write(payload)
            detail.update(first_sector=target, sector_count=1)
        else:
            unit = (rng.choice((4, 8)) if model == "au_erase" else 4) * 1024 * 1024
            off = anchor * SECTOR // unit * unit
            length = min(unit, image.stat().st_size - off)
            old.seek(off)
            fill = rng.choice((0, 255))
            payload = old.read(length) if model == "au_revert" else bytes([fill]) * length
            new.seek(off)
            detail["effective"] = new.read(length) != payload
            new.seek(off)
            new.write(payload)
            detail.update(first_sector=off // SECTOR, sector_count=length // SECTOR,
                          allocation_unit_bytes=unit, fill=fill if model == "au_erase" else None)
    detail["applied"] = True
    return detail


def bad_fat_entries(g: dict, lba: int, old: bytes, new: bytes) -> list[int]:
    """Clusters whose entry this write *changed* to something no FAT holds."""
    relative = (lba - g["fat"]) % g["fat_sz"]
    last = g["clusters"] + 1
    bad = []
    for i, (was, now) in enumerate(zip(struct.unpack("<128I", old), struct.unpack("<128I", new), strict=True)):
        if was == now:
            continue
        cluster, masked = relative * 128 + i, now & fatcheck.FAT_MASK
        if cluster == 0:
            ok = masked == (0x0FFFFF00 | g["media"])
        elif cluster == 1:
            ok = (masked | 0x0C000000) >= fatcheck.EOC
        elif cluster > last:
            ok = now == 0
        else:
            ok = fatcheck._valid_entry(now, last)
        if not ok:
            bad.append(cluster)
    return bad


def fat_write_signature(before: Path, image: Path, changed: list[int]) -> dict:
    """Flag FAT sectors a firmware step filled with non-FAT content.

    Call only for firmware steps, never for the offline injection. Only entries
    changed in this step count, so bytes inherited from an injected sector do
    not. This is a before/after diff: writes later overwritten are not seen.
    """
    g = geometry(before)
    first, size = g["fat"], g["fat_sz"]
    invalid, mirrored = [], []
    with before.open("rb") as old, image.open("rb") as new:
        for lba in changed:
            if not first <= lba < first + 2 * size:
                continue
            old.seek(lba * SECTOR)
            new.seek(lba * SECTOR)
            raw = new.read(SECTOR)
            bad = bad_fat_entries(g, lba, old.read(SECTOR), raw)
            if bad:
                invalid.append(dict(sector=lba, invalid_clusters=bad[:16], ack_magic=raw[:4] == b"ELG2"))
                new.seek((lba + size if lba < first + size else lba - size) * SECTOR)
                if raw == new.read(SECTOR):
                    mirrored.append(lba)
    return dict(fat_nonfat_write=invalid, fat_mirrored_nonfat_write=mirrored)


# `strace -f -xx -e trace=lseek,write -P sd.img`: the emulator seeks, then writes.
RE_SEEK = re.compile(r"^\d+\s+lseek\((\d+), (\d+), SEEK_SET")
RE_WRITE = re.compile(r'^\d+\s+write\((\d+), "((?:\\x[0-9a-f]{2})*)", (\d+)')


def parse_write_trace(lines) -> list[tuple[int, bytes]]:
    """(sector, 512 bytes) for every card write, oldest first."""
    position: dict[str, int] = {}
    out = []
    for line in lines:
        if m := RE_SEEK.match(line):
            position[m[1]] = int(m[2])
        elif (m := RE_WRITE.match(line)) and m[1] in position:
            data = bytes.fromhex(m[2].replace("\\x", ""))
            if len(data) != int(m[3]) or len(data) % SECTOR or position[m[1]] % SECTOR:
                raise ValueError(f"unexpected card write: {line[:120]}")
            for i in range(0, len(data), SECTOR):
                out.append((position[m[1]] // SECTOR, data[i:i + SECTOR]))
                position[m[1]] += SECTOR
    return out


def trace_signature(before: Path, writes: list[tuple[int, bytes]]) -> dict:
    """Judge every write in order, including ones later overwritten.

    Flags FAT-region writes that put non-FAT content into an entry, and writes
    to reserved sectors other than the FSInfo copies.
    """
    g = geometry(before)
    first, size = g["fat"], g["fat_sz"]
    shadow: dict[int, bytes] = {}
    flagged, below_data = [], 0
    with before.open("rb") as old:
        for order, (lba, data) in enumerate(writes):
            if lba >= g["data"]:
                continue
            below_data += 1
            if lba not in shadow:
                old.seek(lba * SECTOR)
                shadow[lba] = old.read(SECTOR)
            if first <= lba < first + 2 * size:
                bad = bad_fat_entries(g, lba, shadow[lba], data)
            else:
                allowed = {g["start"] + g["fsinfo"], g["start"] + 6 + g["fsinfo"]}
                bad = [] if lba in allowed else [-1]
            if bad or data[:4] in (b"ELG1", b"ELG2"):
                flagged.append(dict(order=order, sector=lba, invalid_clusters=bad[:16], head=data[:16].hex()))
            shadow[lba] = data
    return dict(trace_writes=len(writes), trace_writes_below_data=below_data, trace_fat_nonfat=flagged[:16])


def sector0_state(image: Path) -> dict:
    """Both FAT copies' first sector: header, record CRC with ELG2 restored, tail."""
    g = geometry(image)
    out = {}
    with image.open("rb") as f:
        for name, lba in (("fat1", g["fat"]), ("fat2", g["fat"] + g["fat_sz"])):
            f.seek(lba * SECTOR)
            d = f.read(SECTOR)
            restored = b"ELG2" + bytes(4) + d[8:76]
            out[name] = dict(header=d[:8].hex(), words0_19=[f"{w:x}" for w in struct.unpack_from("<20I", d)],
                             record_crc_ok=zlib.crc32(restored) == struct.unpack_from("<I", d, 76)[0],
                             elg2_header=d[:4] == b"ELG2", tail_zero=not any(d[80:]), nonzero_words=[
                                 i for i, w in enumerate(struct.unpack("<128I", d)) if w and i >= 20][:16])
        f.seek(g["fat"] * SECTOR)
        a = f.read(SECTOR)
        f.seek((g["fat"] + g["fat_sz"]) * SECTOR)
        out["copies_equal"] = a == f.read(SECTOR)
    return out


def fat0_history(before: Path, writes: list[tuple[int, bytes]], *, window: int = 3) -> list[dict]:
    """Every write to either FAT copy's first sector, in order, with the words it
    changed (against the previous content of that sector) and the `window`
    writes just before it, named by what they belong to (dir/file/FAT/other)."""
    g = geometry(before)
    fat1, fat2 = g["fat"], g["fat"] + g["fat_sz"]
    owners: dict[int, str] = {g["root"]: "dir:/"}
    for folder in ("trips", "diag"):
        for e in list_dir(before, folder):
            owners[e["cluster"]] = f"{folder}/{e['name']}"
        for cluster in fatcheck_dirs(before, folder, g):
            owners[cluster] = f"dir:/{folder}"

    def role(lba: int) -> str:
        if lba == fat1 or lba == fat2:
            return "FAT1[0]" if lba == fat1 else "FAT2[0]"
        if fat1 <= lba < fat1 + g["fat_sz"]:
            return f"FAT1[{lba - fat1}]"
        if fat2 <= lba < fat2 + g["fat_sz"]:
            return f"FAT2[{lba - fat2}]"
        if lba < g["data"]:
            return f"reserved[{lba}]"
        cluster = (lba - g["data"]) // g["spc"] + 2
        return owners.get(cluster, f"data:c{cluster}")

    state, out = {}, []
    with before.open("rb") as f:
        for lba in (fat1, fat2):
            f.seek(lba * SECTOR)
            state[lba] = f.read(SECTOR)
    for order, (lba, data) in enumerate(writes):
        if lba in (fat1, fat2):
            old = struct.unpack("<128I", state[lba])
            new = struct.unpack("<128I", data)
            out.append(dict(order=order, sector=role(lba), changed_words={i: [f"{old[i]:x}", f"{new[i]:x}"]
                                                                          for i in range(128) if old[i] != new[i]}
                            if len([1 for i in range(128) if old[i] != new[i]]) <= 24 else "many",
                            record_words_0_19_same=old[:20] == new[:20],
                            tail_zero_after=not any(data[80:]), before=[role(w[0]) for w in writes[max(0, order - window):order]]))
            state[lba] = data
    return out[:12]


def fatcheck_dirs(image: Path, folder: str, g: dict) -> list[int]:
    """Cluster of the named root subfolder (empty list if absent)."""
    with image.open("rb") as f:
        for _, e in _short_entries(f, g, g["root"]):
            if e[0] != 0xE5 and e[11] != 0x0F and e[11] & 16 and fatcheck._short_name(e).upper() == folder.upper():
                return [struct.unpack_from("<H", e, 20)[0] << 16 | struct.unpack_from("<H", e, 26)[0]]
    return []
