"""Tests for real-NTFS obstacles: unmapped bitmap clusters, $MFT zone, chunked defrag, and MFT flags."""

from __future__ import annotations

import struct

import numpy as np

from clustermap import mft_reader, win32_api
from clustermap.defrag_engine import (
    DefragExecutor,
    ExtentIndex,
    FreeSpaceIndex,
    SlidingWindowPlacer,
    SmartThreePhaseOptimizer,
    ZoneOptimizerExecutor,
)
from clustermap.disk_backend import SimulatedHddBackend
from clustermap.models import Extent, FileEntry, FileGroup, get_allocated_vcn_spans, is_recycle_bin_path


def _seed_obstacles(backend: SimulatedHddBackend) -> list[tuple[int, int]]:
    """Seed scattered unmapped NTFS directory/metadata clusters across outer and mid zones."""
    obstacles = [
        (500, 12),
        (2_400, 20),
        (6_000, 16),
        (14_000, 24),
        (28_000, 18),
        (55_000, 32),
    ]
    for s, length in obstacles:
        # Only seed where bitmap is currently free so we don't clobber existing FileEntry owners
        if not np.any(backend._bitmap[s : s + length]):
            backend.seed_unmapped_clusters(s, length)
    return obstacles


def test_smart_three_phase_handles_unmapped_clusters_and_mft_zone() -> None:
    backend = SimulatedHddBackend()
    vinfo = backend.scan()
    backend._enforce_mft_zone = True
    _seed_obstacles(backend)

    # Ensure a large fragmented file exists to exercise Phase 2 slice adaptation
    large_frags = [
        f
        for f in backend.files
        if f.is_fragmented and not f.is_locked and not f.is_system and f.cluster_count >= 500
    ]
    assert large_frags

    moved, errors = SmartThreePhaseOptimizer(backend).run(
        clusters_per_row=128 * 16,
        slice_clusters_override=256,
    )
    assert moved > 0
    # Zero collisions into unmapped clusters (183) or $MFT zone (87)
    collision_errors = [e for e in errors if e.win32_error in (87, 183)]
    assert collision_errors == []

    # Verify large files were significantly defragmented and placed in outer tracks
    movable = [
        f
        for f in backend.files
        if not f.is_locked and not f.is_system and not is_recycle_bin_path(f.path) and f.start_lcn >= 0
    ]
    large = [f for f in movable if f.cluster_count >= 500]
    small = [f for f in movable if f.cluster_count <= 120]
    assert large and small
    avg_large = sum(f.start_lcn for f in large) / len(large)
    avg_small = sum(f.start_lcn for f in small) / len(small)
    assert avg_large < avg_small

    # Verify no file extent overlaps the enforced $MFT zone
    mz_s, mz_e = vinfo.mft_zone_start, vinfo.mft_zone_end
    for f in movable:
        for ext in f.extents:
            assert not (ext.lcn < mz_e and (ext.lcn + ext.length) > mz_s)


def test_zone_optimizer_handles_unmapped_clusters_and_mft_zone() -> None:
    backend = SimulatedHddBackend()
    vinfo = backend.scan()
    backend._enforce_mft_zone = True
    _seed_obstacles(backend)

    moved, errors = ZoneOptimizerExecutor(backend).run(clusters_per_row=128 * 16)
    assert moved > 0
    assert [e for e in errors if e.win32_error in (87, 183)] == []

    mz_s, mz_e = vinfo.mft_zone_start, vinfo.mft_zone_end
    for f in backend.files:
        if not f.is_locked and not f.is_system and not is_recycle_bin_path(f.path):
            for ext in f.extents:
                assert not (ext.lcn < mz_e and (ext.lcn + ext.length) > mz_s)


def test_sliding_window_placer_handles_unmapped_clusters_and_extent_index_integrity() -> None:
    backend = SimulatedHddBackend()
    vinfo = backend.scan()
    backend._enforce_mft_zone = True
    _seed_obstacles(backend)

    candidates = [
        f
        for f in backend.files
        if not f.is_locked and not f.is_system and not is_recycle_bin_path(f.path) and f.cluster_count >= 500
    ][:4]
    assert len(candidates) >= 2

    placer = SlidingWindowPlacer(backend)
    report = placer.place_set_contiguously(
        label="Büyük Set",
        files_to_place=candidates,
        target_lcn=0,
        slice_clusters_override=256,
    )
    assert len(report.placed_files) == len(candidates)
    assert [e for e in report.errors if e.win32_error in (87, 183)] == []

    # Verify ExtentIndex built post-move still matches all file extents
    ext_idx = ExtentIndex(backend.files)
    for f in candidates:
        for ext in f.extents:
            # Should not report any OTHER file overlapping f's placed extents
            others = ext_idx.find_overlapping(ext.lcn, ext.lcn + ext.length, exclude_id=f.file_id)
            assert others == []


def test_defrag_executor_consolidates_giant_file_when_no_single_gap_fits() -> None:
    backend = SimulatedHddBackend()
    vinfo = backend.scan()

    # Fill almost all free space with unmapped blocks, leaving 3 medium gaps (each 300 clusters)
    total = vinfo.total_clusters
    free_idx = FreeSpaceIndex.from_bitmap_bytes(backend.get_bitmap_bytes(), total)
    # Create a giant fragmented file of 600 clusters split into 6 fragments of 100 clusters each
    giant_exts: list[Extent] = []
    vcn = 0
    for _ in range(6):
        g = free_idx.find_nearest_gap(100, 0)
        assert g >= 0
        assert backend._allocate_range(99_999, g, 100)
        free_idx.mark_allocated(g, 100)
        giant_exts.append(Extent(vcn=vcn, lcn=g, length=100))
        vcn += 100

    giant = FileEntry(
        file_id=99_999,
        path="SIM:\\Games\\giant_bundle.pak",
        name="giant_bundle.pak",
        size_bytes=600 * vinfo.bytes_per_cluster,
        cluster_count=600,
        extents=giant_exts,
        group=FileGroup.GAME_ARCHIVE,
    )
    backend._files.append(giant)
    backend._file_by_id[giant.file_id] = giant

    # Now plug all free space except two 300-cluster gaps (so no single 600-cluster gap exists!)
    gaps_kept = 0
    for s, e in list(free_idx.intervals):
        length = e - s
        if gaps_kept < 2 and length >= 300:
            # Keep first 300 clusters free, plug the rest of this interval
            if length > 300:
                backend.seed_unmapped_clusters(s + 300, length - 300)
            gaps_kept += 1
        else:
            backend.seed_unmapped_clusters(s, length)
    assert gaps_kept == 2

    moved, errors = DefragExecutor(backend).run(target_files=[giant])
    assert moved == 1
    assert giant.fragment_count <= 2
    assert not any(e.reason_code == "YETERSIZ_BOS_ALAN" for e in errors)


def _build_minimal_mft_record(
    flags: int,
    parent_rec: int,
    name: str,
    dos_flags: int,
    data_lcn: int | None = None,
    data_clusters: int = 0,
    file_size: int = 0,
) -> bytes:
    """Build a minimal valid 1024-byte NTFS FILE record for unit tests."""
    rec = bytearray(1024)
    usa_off, usa_count, first_attr = 48, 3, 56
    rec[0:4] = b"FILE"
    struct.pack_into("<HH", rec, 4, usa_off, usa_count)
    struct.pack_into("<H", rec, 20, first_attr)
    struct.pack_into("<H", rec, 22, flags)

    pos = first_attr
    encoded = name.encode("utf-16le")
    fn_val_len = 66 + len(encoded)
    fn_attr_len = 24 + ((fn_val_len + 7) & ~7)
    struct.pack_into("<IIBBHI", rec, pos, 0x30, fn_attr_len, 0, 0, 0, 0)
    struct.pack_into("<IH", rec, pos + 16, fn_val_len, 24)
    struct.pack_into("<Q", rec, pos + 24, parent_rec)
    struct.pack_into("<I", rec, pos + 24 + 56, dos_flags)
    rec[pos + 24 + 64] = len(name)
    rec[pos + 24 + 65] = 1
    rec[pos + 24 + 66 : pos + 24 + 66 + len(encoded)] = encoded
    pos += fn_attr_len

    if data_lcn is not None and data_clusters > 0:
        run = bytes([0x11, data_clusters & 0xFF, data_lcn & 0xFF]) + b"\x00"
        d_attr_len = 64 + ((len(run) + 7) & ~7)
        struct.pack_into("<IIBBHI", rec, pos, 0x80, d_attr_len, 1, 0, 0, 0)
        struct.pack_into("<qq", rec, pos + 16, 0, data_clusters - 1)
        struct.pack_into("<H", rec, pos + 32, 64)
        struct.pack_into("<qqq", rec, pos + 40, data_clusters * 4096, file_size, file_size)
        rec[pos + 64 : pos + 64 + len(run)] = run
        pos += d_attr_len

    struct.pack_into("<I", rec, pos, 0xFFFFFFFF)
    struct.pack_into("<H", rec, usa_off, 0x0001)
    rec[usa_off + 2 : usa_off + 4] = rec[510:512]
    rec[usa_off + 4 : usa_off + 6] = rec[1022:1024]
    struct.pack_into("<H", rec, 510, 0x0001)
    struct.pack_into("<H", rec, 1022, 0x0001)
    return bytes(rec)


def test_mft_reader_does_not_mark_dos_system_attr_as_unmovable(monkeypatch) -> None:
    rec0 = _build_minimal_mft_record(0x0001, 5, "$MFT", 0, data_lcn=100, data_clusters=5, file_size=17 * 1024)
    rec5 = _build_minimal_mft_record(0x0003, 5, ".", 0)
    # Regular data file with DOS FILE_ATTRIBUTE_SYSTEM (0x0004) — should remain movable!
    rec16 = _build_minimal_mft_record(
        0x0001, 5, "desktop_cache.dat", 0x0004, data_lcn=50, data_clusters=4, file_size=16384
    )
    buf = bytearray(17 * 1024)
    buf[0:1024] = rec0
    buf[5 * 1024 : 6 * 1024] = rec5
    buf[16 * 1024 : 17 * 1024] = rec16

    monkeypatch.setattr(win32_api, "read_volume_bytes", lambda _h, off, sz: bytes(buf[:sz]))
    ntfs_data = {
        "bytes_per_cluster": 4096,
        "bytes_per_sector": 512,
        "bytes_per_file_record_segment": 1024,
        "mft_start_lcn": 100,
        "mft_valid_data_length": len(buf),
    }
    files, _ = mft_reader.read_mft_volume(1, "D:", ntfs_data)
    target = next(f for f in files if f.name == "desktop_cache.dat")
    assert target.is_system is False
    assert target.is_locked is False


def test_get_allocated_vcn_spans_handles_sparse_gaps() -> None:
    extents = [
        Extent(vcn=0, lcn=100, length=10),
        Extent(vcn=10, lcn=250, length=5),
        # Sparse gap at VCN [15, 20)
        Extent(vcn=20, lcn=400, length=8),
        Extent(vcn=28, lcn=500, length=4),
    ]
    assert get_allocated_vcn_spans(extents) == [(0, 15), (20, 12)]
