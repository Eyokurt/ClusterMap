"""Read-only sequential NTFS $MFT binary parser for 50-100x faster volume scanning."""

from __future__ import annotations

import struct
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from clustermap import win32_api
from clustermap.models import (
    Extent,
    FileEntry,
    ProblematicFile,
    VolumeInfo,
    classify_file,
)

ProgressCallback = Callable[[int, int, str, VolumeInfo | None, bytes | None], None]

_ATTR_ATTRIBUTE_LIST = 0x20
_ATTR_FILE_NAME = 0x30
_ATTR_DATA = 0x80
_ATTR_END = 0xFFFFFFFF

_LOCKED_SYSTEM_NAMES = {"pagefile.sys", "hiberfil.sys", "swapfile.sys"}

# NTFS protects every 512-byte block of a multi-sector record with the Update Sequence Array,
# independent of the physical sector size (also on 4Kn drives with 4096-byte sectors).
_USA_STRIDE = 512

_ROOT_DIR_RECORD = 5
_REF_RECORD_MASK = 0x0000FFFFFFFFFFFF

# Prefer Win32 (1) and Win32&DOS (3) over POSIX (0) and DOS 8.3 (2)
_NS_PRIORITY = {3: 4, 1: 3, 0: 2, 2: 1}


@dataclass(slots=True)
class ParsedMftRecord:
    """Extracted metadata and cluster runs from a single MFT FILE record."""

    record_num: int
    is_dir: bool
    base_record_num: int
    parent_record_num: int
    name: str
    size_bytes: int
    lowest_vcn: int
    extents: list[Extent] = field(default_factory=list)
    has_attribute_list: bool = False
    seq_num: int = 0
    parent_seq: int = 0
    name_prio: int = -1


def apply_usa_fixup(record: bytearray, bytes_per_sector: int = 512) -> bool:
    """Verify and restore NTFS Update Sequence Array (USA) fixups at every 512-byte block end.

    `bytes_per_sector` is accepted for API compatibility only: the NTFS fixup stride is always
    512 bytes. Returns False for malformed records and for torn writes (a block end that does
    not carry the update sequence number), exactly like NTFS treats them as corrupt.
    """
    if len(record) < 48:
        return False
    usa_offset, usa_count = struct.unpack_from("<HH", record, 4)
    if usa_count < 2 or usa_offset < 42:
        return False
    if usa_offset + usa_count * 2 > len(record):
        return False
    if (usa_count - 1) * _USA_STRIDE > len(record):
        return False

    usn = bytes(record[usa_offset : usa_offset + 2])
    for i in range(1, usa_count):
        block_end = i * _USA_STRIDE - 2
        if bytes(record[block_end : block_end + 2]) != usn:
            return False
        fixup_pos = usa_offset + i * 2
        record[block_end] = record[fixup_pos]
        record[block_end + 1] = record[fixup_pos + 1]
    return True


def decode_data_runs(
    buf: bytes | bytearray | memoryview,
    start: int,
    end: int,
    start_vcn: int = 0,
) -> list[Extent]:
    """Decode NTFS variable-length Mapping Pairs (Data Runs) into Extent objects."""
    extents: list[Extent] = []
    pos = start
    cur_vcn = start_vcn
    cur_lcn = 0

    while pos < end:
        header = buf[pos]
        pos += 1
        if header == 0:
            break
        len_sz = header & 0x0F
        off_sz = (header >> 4) & 0x0F
        if len_sz == 0 or pos + len_sz + off_sz > end:
            break

        run_len = int.from_bytes(buf[pos : pos + len_sz], "little", signed=False)
        pos += len_sz

        if off_sz == 0:
            # Sparse / virtual run: advance VCN without modifying LCN
            cur_vcn += run_len
            continue

        lcn_delta = int.from_bytes(buf[pos : pos + off_sz], "little", signed=True)
        pos += off_sz
        cur_lcn += lcn_delta
        if cur_lcn >= 0 and run_len > 0:
            extents.append(Extent(vcn=cur_vcn, lcn=cur_lcn, length=run_len))
        cur_vcn += run_len

    return extents


def parse_mft_record(
    raw_record: bytes | bytearray | memoryview,
    record_num: int,
    bytes_per_sector: int = 512,
) -> ParsedMftRecord | None:
    """Parse a single 1024-byte (or segment-sized) NTFS FILE record."""
    if len(raw_record) < 48 or raw_record[:4] != b"FILE":
        return None

    flags = struct.unpack_from("<H", raw_record, 22)[0]
    if (flags & 0x0001) == 0:
        return None

    rec = bytearray(raw_record)
    if not apply_usa_fixup(rec, bytes_per_sector):
        return None

    is_dir = bool(flags & 0x0002)
    seq_num = struct.unpack_from("<H", rec, 16)[0]
    first_attr_off = struct.unpack_from("<H", rec, 20)[0]
    base_ref = struct.unpack_from("<Q", rec, 32)[0]
    base_record_num = base_ref & _REF_RECORD_MASK

    best_name = ""
    best_ns_prio = -1
    best_parent = _ROOT_DIR_RECORD
    best_parent_seq = 0
    has_attr_list = False
    data_extents: list[Extent] = []
    lowest_vcn = 0
    real_size = 0

    pos = first_attr_off
    rec_len = len(rec)
    while pos + 16 <= rec_len:
        attr_type = struct.unpack_from("<I", rec, pos)[0]
        if attr_type == _ATTR_END:
            break
        attr_len = struct.unpack_from("<I", rec, pos + 4)[0]
        if attr_len < 16 or pos + attr_len > rec_len:
            break

        non_resident = rec[pos + 8]
        name_len = rec[pos + 9]

        if attr_type == _ATTR_ATTRIBUTE_LIST:
            has_attr_list = True

        elif attr_type == _ATTR_FILE_NAME and non_resident == 0:
            val_len, val_off = struct.unpack_from("<IH", rec, pos + 16)
            val_start = pos + val_off
            if val_len >= 66 and val_start + 66 <= pos + attr_len:
                parent_ref = struct.unpack_from("<Q", rec, val_start)[0]
                fn_len = rec[val_start + 64]
                fn_ns = rec[val_start + 65]
                fn_end = val_start + 66 + fn_len * 2
                if fn_len > 0 and fn_end <= pos + attr_len:
                    prio = _NS_PRIORITY.get(fn_ns, 0)
                    if prio > best_ns_prio:
                        best_name = bytes(rec[val_start + 66 : fn_end]).decode("utf-16le", errors="replace")
                        best_ns_prio = prio
                        best_parent = parent_ref & _REF_RECORD_MASK
                        best_parent_seq = (parent_ref >> 48) & 0xFFFF

        elif attr_type == _ATTR_DATA and name_len == 0:
            if non_resident == 1 and pos + 56 <= pos + attr_len:
                attr_low_vcn = struct.unpack_from("<q", rec, pos + 16)[0]
                mapping_off = struct.unpack_from("<H", rec, pos + 32)[0]
                if attr_low_vcn == 0:
                    real_size = max(0, struct.unpack_from("<q", rec, pos + 48)[0])
                    lowest_vcn = 0
                elif not data_extents:
                    lowest_vcn = attr_low_vcn
                runs_start = pos + mapping_off
                if runs_start < pos + attr_len:
                    parsed_runs = decode_data_runs(
                        rec, runs_start, pos + attr_len, start_vcn=attr_low_vcn
                    )
                    data_extents.extend(parsed_runs)
            elif non_resident == 0 and pos + 20 <= pos + attr_len:
                val_len = struct.unpack_from("<I", rec, pos + 16)[0]
                if val_len > real_size:
                    real_size = val_len

        pos += attr_len

    return ParsedMftRecord(
        record_num=record_num,
        is_dir=is_dir,
        base_record_num=base_record_num,
        parent_record_num=best_parent,
        name=best_name,
        size_bytes=real_size,
        lowest_vcn=lowest_vcn,
        extents=data_extents,
        has_attribute_list=has_attr_list,
        seq_num=seq_num,
        parent_seq=best_parent_seq,
        name_prio=best_ns_prio,
    )


def read_mft_volume(
    vol_handle: int,
    drive_letter: str,
    ntfs_data: dict[str, int],
    progress_cb: ProgressCallback | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[list[FileEntry], list[ProblematicFile]]:
    """Read and parse the NTFS $MFT sequentially in 4 MB chunks."""
    bytes_per_cluster = ntfs_data["bytes_per_cluster"]
    bytes_per_sector = max(512, ntfs_data.get("bytes_per_sector", 512))
    record_size = ntfs_data.get("bytes_per_file_record_segment", 1024) or 1024
    mft_start_lcn = ntfs_data["mft_start_lcn"]
    mft_valid_len = ntfs_data.get("mft_valid_data_length", 0)

    # Step A: Read Record #0 ($MFT) to discover all $MFT extents
    rec0_read_size = max(bytes_per_cluster, record_size)
    rec0_raw = win32_api.read_volume_bytes(
        vol_handle, mft_start_lcn * bytes_per_cluster, rec0_read_size
    )
    rec0 = parse_mft_record(rec0_raw[:record_size], 0, bytes_per_sector)
    mft_extents = rec0.extents if (rec0 and rec0.extents) else []
    if not mft_extents:
        fallback_len = mft_valid_len if mft_valid_len > 0 else bytes_per_cluster * 64
        cl_count = max(1, (fallback_len + bytes_per_cluster - 1) // bytes_per_cluster)
        mft_extents = [Extent(vcn=0, lcn=mft_start_lcn, length=cl_count)]

    total_mft_bytes = sum(e.length * bytes_per_cluster for e in mft_extents)
    if mft_valid_len > 0:
        total_mft_bytes = min(total_mft_bytes, mft_valid_len)

    # Step B: Stream $MFT sequentially in 4 MB cluster-aligned chunks
    chunk_clusters = max(1, (4 * 1024 * 1024) // bytes_per_cluster)
    # dir record -> (parent record, name, parent sequence number, name priority)
    dir_map: dict[int, tuple[int, str, int, int]] = {}
    # dir record -> its own sequence number (used to reject stale/orphaned parent references)
    dir_seq: dict[int, int] = {}
    nameless_dirs: set[int] = set()
    base_files: dict[int, ParsedMftRecord] = {}
    ext_runs_by_base: dict[int, list[tuple[int, list[Extent], int]]] = {}
    # base record -> best $FILE_NAME found in one of its extension records
    ext_names: dict[int, tuple[int, str, int, int]] = {}

    bytes_processed = 0
    rec_num = 0
    carryover = bytearray()

    for ext in mft_extents:
        if cancel_event and cancel_event.is_set():
            break
        if bytes_processed >= total_mft_bytes:
            break

        ext_cl_remaining = ext.length
        cur_lcn = ext.lcn
        while ext_cl_remaining > 0 and bytes_processed < total_mft_bytes:
            if cancel_event and cancel_event.is_set():
                break

            to_read_cl = min(chunk_clusters, ext_cl_remaining)
            raw_chunk = win32_api.read_volume_bytes(
                vol_handle, cur_lcn * bytes_per_cluster, to_read_cl * bytes_per_cluster
            )
            if not raw_chunk:
                break

            buf = memoryview(carryover + raw_chunk) if carryover else memoryview(raw_chunk)
            usable = (len(buf) // record_size) * record_size
            off = 0
            while off < usable and bytes_processed < total_mft_bytes:
                parsed = parse_mft_record(buf[off : off + record_size], rec_num, bytes_per_sector)
                if parsed is not None:
                    if parsed.base_record_num == 0:
                        if parsed.is_dir:
                            dir_seq[rec_num] = parsed.seq_num
                            if rec_num != _ROOT_DIR_RECORD:
                                if parsed.name:
                                    dir_map[rec_num] = (
                                        parsed.parent_record_num,
                                        parsed.name,
                                        parsed.parent_seq,
                                        parsed.name_prio,
                                    )
                                else:
                                    nameless_dirs.add(rec_num)
                        else:
                            base_files[rec_num] = parsed
                    else:
                        base_num = parsed.base_record_num
                        if parsed.extents or parsed.size_bytes > 0:
                            ext_runs_by_base.setdefault(base_num, []).append(
                                (parsed.lowest_vcn, parsed.extents, parsed.size_bytes)
                            )
                        if parsed.name:
                            prev = ext_names.get(base_num)
                            if prev is None or parsed.name_prio > prev[3]:
                                ext_names[base_num] = (
                                    parsed.parent_record_num,
                                    parsed.name,
                                    parsed.parent_seq,
                                    parsed.name_prio,
                                )
                off += record_size
                rec_num += 1
                bytes_processed += record_size

            carryover = bytearray(buf[usable:])
            cur_lcn += to_read_cl
            ext_cl_remaining -= to_read_cl

            if progress_cb:
                mb_done = bytes_processed // (1024 * 1024)
                mb_tot = max(1, total_mft_bytes // (1024 * 1024))
                progress_cb(
                    bytes_processed,
                    total_mft_bytes,
                    f"$MFT okunuyor: {mb_done}/{mb_tot} MB ({len(base_files):,} dosya)",
                    None,
                    None,
                )

    # Step C1: Take $FILE_NAME from extension records when the base record has none (or a worse one)
    for base_num, (p_rec, name, p_seq, prio) in ext_names.items():
        base_rec = base_files.get(base_num)
        if base_rec is not None:
            if prio > base_rec.name_prio:
                base_rec.name = name
                base_rec.parent_record_num = p_rec
                base_rec.parent_seq = p_seq
                base_rec.name_prio = prio
            continue
        if base_num == _ROOT_DIR_RECORD:
            continue
        if base_num in nameless_dirs or (base_num in dir_map and prio > dir_map[base_num][3]):
            dir_map[base_num] = (p_rec, name, p_seq, prio)

    # Step C2: Merge extension record $DATA runs onto base records
    for base_num, extra_list in ext_runs_by_base.items():
        base_rec = base_files.get(base_num)
        if base_rec is None:
            continue
        extra_list.sort(key=lambda item: item[0])
        for _low_vcn, exts, sz in extra_list:
            if exts:
                base_rec.extents.extend(exts)
            if base_rec.size_bytes == 0 and sz > 0:
                base_rec.size_bytes = sz
        base_rec.extents.sort(key=lambda e: e.vcn)

    def parent_ref_valid(parent_rec: int, parent_seq: int) -> bool:
        """A parent reference is stale if the parent's MFT record was freed and reused."""
        if parent_seq == 0:
            return True  # sequence check not possible for this reference
        known = dir_seq.get(parent_rec)
        return known is None or known == 0 or known == parent_seq

    # Step D: Memoized directory path resolution
    resolved_dirs: dict[int, str | None] = {_ROOT_DIR_RECORD: f"{drive_letter}\\"}

    def resolve_dir(dir_rec: int) -> str | None:
        if dir_rec in resolved_dirs:
            return resolved_dirs[dir_rec]
        chain: list[int] = []
        visited: set[int] = set()
        cur = dir_rec
        while cur not in resolved_dirs:
            entry = dir_map.get(cur)
            if (
                cur in visited
                or len(chain) > 128
                or entry is None
                or not parent_ref_valid(entry[0], entry[2])
            ):
                for node in chain:
                    resolved_dirs[node] = None
                resolved_dirs[cur] = None
                return None
            visited.add(cur)
            chain.append(cur)
            cur = entry[0]

        base_path = resolved_dirs[cur]
        if base_path is None:
            for node in chain:
                resolved_dirs[node] = None
            return None

        acc = base_path.rstrip("\\")
        for node in reversed(chain):
            acc = f"{acc}\\{dir_map[node][1]}"
            resolved_dirs[node] = acc
        return acc

    # Step E1: Resolve full paths. Orphans with stale parent references are skipped: their
    # clusters stay "allocated but unmapped" and are therefore treated as immovable obstacles.
    pending: list[tuple[int, ParsedMftRecord, str]] = []
    fallback_idx: list[int] = []
    for r_num, parsed in base_files.items():
        if not parsed.name:
            continue
        if r_num < 16:
            full_path = f"{drive_letter}\\{parsed.name}"
        else:
            if not parent_ref_valid(parsed.parent_record_num, parsed.parent_seq):
                continue
            parent_path = resolve_dir(parsed.parent_record_num)
            if parent_path is None:
                continue
            full_path = f"{parent_path.rstrip('\\')}\\{parsed.name}"
        if not parsed.extents and parsed.has_attribute_list and r_num >= 16:
            fallback_idx.append(len(pending))
        pending.append((r_num, parsed, full_path))

    # Step E2: Rare multi-record $ATTRIBUTE_LIST files whose runs live outside the scanned
    # records are queried via FSCTL_GET_RETRIEVAL_POINTERS in parallel (never serially).
    fallback_set = set(fallback_idx)
    fallback_results: dict[int, tuple[list[Extent], int | None]] = {}
    if fallback_idx and not (cancel_event and cancel_event.is_set()):
        if progress_cb:
            progress_cb(
                bytes_processed,
                total_mft_bytes,
                f"Çok kayıtlı dosyalar sorgulanıyor ({len(fallback_idx):,})...",
                None,
                None,
            )
        pool = ThreadPoolExecutor(max_workers=8)
        try:
            paths = [pending[i][2] for i in fallback_idx]
            for i, res in zip(fallback_idx, pool.map(win32_api.get_file_extents, paths)):
                fallback_results[i] = res
                if cancel_event and cancel_event.is_set():
                    break
        finally:
            pool.shutdown(wait=True, cancel_futures=True)

    # Step E3: Build FileEntry & ProblematicFile lists
    files: list[FileEntry] = []
    problematic: list[ProblematicFile] = []
    next_id = 1

    for idx, (r_num, parsed, full_path) in enumerate(pending):
        extents = parsed.extents
        if idx in fallback_set:
            if idx not in fallback_results:
                continue  # cancelled before this file could be queried
            extents, q_err = fallback_results[idx]
            if q_err is not None:
                code_str, detail = win32_api.describe_win32_error(q_err)
                problematic.append(
                    ProblematicFile(
                        path=full_path,
                        size_bytes=parsed.size_bytes,
                        fragments=0,
                        win32_error=q_err,
                        reason_code=code_str,
                        reason_detail=(
                            "Çok kayıtlı ($ATTRIBUTE_LIST) dosyanın küme haritası okunamadı: "
                            f"{detail}"
                        ),
                    )
                )
                continue

        cl_count = sum(e.length for e in extents)
        if cl_count == 0:
            # Resident small file stored directly inside the MFT record
            continue

        lower_name = parsed.name.lower()
        lower_path = full_path.lower()
        is_meta = r_num < 16 or lower_name in _LOCKED_SYSTEM_NAMES
        is_sys = (
            is_meta
            or "\\windows\\" in lower_path
            or "\\system volume information\\" in lower_path
            or "\\$extend\\" in lower_path
        )
        is_locked = is_meta
        lock_reason = ""
        if is_meta:
            lock_reason = "NTFS meta dosyası veya sistem bellek dosyası taşınamaz."
            problematic.append(
                ProblematicFile(
                    path=full_path,
                    size_bytes=parsed.size_bytes or cl_count * bytes_per_cluster,
                    fragments=len(extents),
                    win32_error=5,
                    reason_code="SISTEM_KILIDI",
                    reason_detail=lock_reason,
                    lcn_start=extents[0].lcn if extents else -1,
                )
            )

        size_bytes = parsed.size_bytes if parsed.size_bytes > 0 else cl_count * bytes_per_cluster
        files.append(
            FileEntry(
                file_id=next_id,
                path=full_path,
                name=parsed.name,
                size_bytes=size_bytes,
                cluster_count=cl_count,
                extents=extents,
                group=classify_file(full_path, is_system=is_sys, is_locked=is_locked),
                is_locked=is_locked,
                is_system=is_sys,
                lock_reason=lock_reason,
            )
        )
        next_id += 1

    return (files, problematic)
