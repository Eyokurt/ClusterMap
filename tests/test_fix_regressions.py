"""Regression tests for the correctness fixes (USA fixup, self-overlap, placement, retries...)."""

from __future__ import annotations

import os
import struct
import threading

import numpy as np

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from clustermap import mft_reader, win32_api
from clustermap.defrag_engine import (
    DefragExecutor,
    FreeSpaceIndex,
    PlacementPlanner,
    _build_immovable_intervals,
    _ProgressBatcher,
    _reserve_mft_zone,
    _unpack_bitmap_array,
)
from clustermap.disk_backend import DryRunBackend, SimulatedHddBackend, WindowsNtfsBackend
from clustermap.map_projection import DiskMapGrid
from clustermap.models import DefragProgress, Extent, FileEntry, FileGroup, MoveMode, ProblematicFile
from clustermap.speed_model import HddSpeedModel
from test_mft_reader import _attr_file_name, _attr_nonresident_data, _make_mft_record


def _alloc_count(backend) -> int:
    vinfo = backend.volume_info
    return int(np.count_nonzero(_unpack_bitmap_array(backend.get_bitmap_bytes(), vinfo.total_clusters)))


# ---------------------------------------------------------------- $MFT parsing


def _usa_record(size: int, usn: int = 0x0042) -> tuple[bytearray, list[bytes]]:
    """Record of `size` bytes protected every 512 bytes; returns (record, original block ends)."""
    blocks = size // 512
    rec = bytearray(os.urandom(size))
    usa_off = 48
    struct.pack_into("<HH", rec, 4, usa_off, blocks + 1)
    struct.pack_into("<H", rec, usa_off, usn)
    originals = []
    for i in range(1, blocks + 1):
        end = i * 512 - 2
        originals.append(bytes(rec[end : end + 2]))
        rec[usa_off + i * 2 : usa_off + i * 2 + 2] = rec[end : end + 2]
        struct.pack_into("<H", rec, end, usn)
    return rec, originals


def test_usa_fixup_uses_512_byte_stride_on_4k_records() -> None:
    rec, originals = _usa_record(4096)
    # bytes_per_sector=4096 (4Kn drive) must not change the 512-byte NTFS fixup stride
    assert mft_reader.apply_usa_fixup(rec, 4096) is True
    for i, orig in enumerate(originals, start=1):
        assert bytes(rec[i * 512 - 2 : i * 512]) == orig


def test_usa_fixup_rejects_torn_write() -> None:
    rec, _ = _usa_record(1024)
    rec[1022:1024] = b"\x99\x99"  # second block end does not carry the update sequence number
    assert mft_reader.apply_usa_fixup(rec, 512) is False


def _set_seq(record: bytes, seq: int) -> bytes:
    rec = bytearray(record)
    struct.pack_into("<H", rec, 16, seq)
    return bytes(rec)


def _attr_list_stub() -> bytes:
    buf = bytearray(32)
    struct.pack_into("<IIBBH", buf, 0, 0x20, 32, 0, 0, 0)
    struct.pack_into("<IH", buf, 16, 0, 24)
    return bytes(buf)


def _run_mft(monkeypatch, records: list[bytes]):
    bpc, rec_sz = 4096, 1024
    rec0 = _make_mft_record(
        flags=0x0001,
        attrs=[
            _attr_file_name(5, "$MFT", namespace=3),
            _attr_nonresident_data(bytes([0x11, 0x08, 100, 0x00]), real_size=32 * rec_sz),
        ],
    )
    unused = _make_mft_record(flags=0x0000, attrs=[])
    rec5 = _make_mft_record(flags=0x0003, attrs=[_attr_file_name(5, ".", namespace=3)])
    allrecs = [rec0] + [unused] * 4 + [rec5] + [unused] * 10 + records
    blob = b"".join(allrecs) + b"\x00" * (8 * bpc - len(allrecs) * rec_sz)

    def fake_read(handle: int, byte_offset: int, size: int) -> bytes:
        rel = byte_offset - 100 * bpc
        return blob[rel : rel + size]

    monkeypatch.setattr(win32_api, "read_volume_bytes", fake_read)
    ntfs = {
        "bytes_per_cluster": bpc,
        "bytes_per_sector": 512,
        "bytes_per_file_record_segment": rec_sz,
        "mft_start_lcn": 100,
        "mft_valid_data_length": len(allrecs) * rec_sz,
    }
    return mft_reader.read_mft_volume(1, "D:", ntfs)


def test_mft_takes_name_from_extension_record_and_rejects_stale_parent(monkeypatch) -> None:
    data = _attr_nonresident_data(bytes([0x21, 0x10, 0x00, 0x05, 0x00]), real_size=65536)
    records = [
        # 16: directory "Games" with sequence number 3
        _set_seq(_make_mft_record(flags=0x0003, attrs=[_attr_file_name(5, "Games")]), 3),
        # 17: base record holding only $DATA (+ attribute list); its name lives in record 18
        _make_mft_record(flags=0x0001, attrs=[_attr_list_stub(), data]),
        _make_mft_record(flags=0x0001, base_record_num=17, attrs=[_attr_file_name(16 | (3 << 48), "big.pak")]),
        # 19: parent reference with a stale sequence number (old, reused directory record)
        _make_mft_record(
            flags=0x0001,
            attrs=[
                _attr_file_name(16 | (2 << 48), "orphan.bin"),
                _attr_nonresident_data(bytes([0x21, 0x04, 0x00, 0x09, 0x00]), real_size=16384),
            ],
        ),
    ]
    files, _ = _run_mft(monkeypatch, records)
    by_name = {f.name: f for f in files}
    assert by_name["big.pak"].path == "D:\\Games\\big.pak"
    assert by_name["big.pak"].cluster_count == 0x10
    assert "orphan.bin" not in by_name


def test_mft_attribute_list_fallback_failure_is_reported(monkeypatch) -> None:
    records = [
        _make_mft_record(flags=0x0001, attrs=[_attr_file_name(5, "huge.vhdx"), _attr_list_stub()]),
    ]
    monkeypatch.setattr(win32_api, "get_file_extents", lambda path: ([], 32))
    files, probs = _run_mft(monkeypatch, records)
    assert "huge.vhdx" not in {f.name for f in files}
    assert any(p.path == "D:\\huge.vhdx" and p.win32_error == 32 for p in probs)


# ---------------------------------------------------------------- win32 helpers


def test_extended_length_paths_roundtrip() -> None:
    assert win32_api.to_win32_path("D:\\a\\b.bin") == "\\\\?\\D:\\a\\b.bin"
    assert win32_api.to_win32_path("\\\\srv\\share\\x") == "\\\\?\\UNC\\srv\\share\\x"
    assert win32_api.to_win32_path("\\\\?\\D:\\x") == "\\\\?\\D:\\x"
    for p in ("D:\\a\\b.bin", "\\\\srv\\share\\x"):
        assert win32_api.strip_extended_prefix(win32_api.to_win32_path(p)) == p


def test_get_volume_bitmap_keeps_reading_on_more_data(monkeypatch) -> None:
    total_bits = 64 * 8 + 5
    full = bytes((i * 37) & 0xFF for i in range((total_bits + 7) // 8))
    calls: list[int] = []

    def fake_chunk(handle: int, starting_lcn: int, payload_bytes: int):
        calls.append(starting_lcn)
        start = starting_lcn & ~7
        piece = full[start // 8 : start // 8 + 16]  # buffer only holds 16 bytes per call
        complete = start // 8 + 16 >= len(full)
        return (complete, start, total_bits - start, piece)

    monkeypatch.setattr(win32_api, "_query_volume_bitmap_chunk", fake_chunk)
    start, size_bits, data = win32_api.get_volume_bitmap(1, 8)
    assert (start, size_bits) == (0, total_bits)
    assert data == full
    assert len(calls) > 1

    # Range query: NTFS answers from LCN 8 (rounded down); bit 5 of that first byte is LCN 13
    monkeypatch.setattr(
        win32_api,
        "_query_volume_bitmap_chunk",
        lambda h, s, n: (False, s & ~7, 999, bytes([0x20, 0x00, 0x00, 0x00])),
    )
    assert win32_api.is_cluster_range_allocated(1, 13, 1) is True
    assert win32_api.is_cluster_range_allocated(1, 9, 5) is True
    assert win32_api.is_cluster_range_allocated(1, 14, 10) is False


def test_real_backend_reports_occupied_target_as_collision(monkeypatch) -> None:
    backend = WindowsNtfsBackend("Z:")
    f = FileEntry(
        file_id=1, path="Z:\\x.bin", name="x.bin", size_bytes=4096, cluster_count=1,
        extents=[Extent(0, 10, 1)], group=FileGroup.OTHER,
    )
    monkeypatch.setattr(win32_api, "is_cluster_range_allocated", lambda h, s, n: True)
    prob = backend._move_failure(1, f, 5, 500, 1)
    assert prob.win32_error == 183
    monkeypatch.setattr(win32_api, "is_cluster_range_allocated", lambda h, s, n: False)
    assert backend._move_failure(1, f, 5, 500, 1).win32_error == 5
    backend.close()
    try:
        backend._ensure_handle()
        raise AssertionError("closed backend must not reopen the volume")
    except OSError as exc:
        assert exc.errno == 6


# ---------------------------------------------------------------- backends


def test_sim_scan_with_progress_callback_does_not_deadlock() -> None:
    backend = SimulatedHddBackend()
    calls = []
    t = threading.Thread(target=lambda: backend.scan(progress_cb=lambda *a: calls.append(a[0])), daemon=True)
    t.start()
    t.join(timeout=20)
    assert not t.is_alive(), "scan() deadlocked while reporting progress"
    assert calls


def test_sim_and_dry_run_reject_moves_onto_own_clusters() -> None:
    sim = SimulatedHddBackend()
    vinfo = sim.scan()
    f = next(x for x in sim.files if not x.is_locked and not x.is_system and not x.is_fragmented and x.cluster_count > 4)
    dry = DryRunBackend(vinfo, sim.files, sim.get_bitmap_bytes(), enforce_mft_zone=False)
    dry_f = next(x for x in dry.files if x.file_id == f.file_id)

    for backend, entry in ((sim, f), (dry, dry_f)):
        before = backend.get_bitmap_bytes()
        old = [(e.vcn, e.lcn, e.length) for e in entry.extents]
        ok, prob = backend.move_file_to_lcn(entry, entry.start_lcn + 1)
        assert not ok and prob is not None and prob.win32_error == 183
        ok, prob = backend.move_file_vcn_slice(entry, 0, 2, entry.start_lcn + 1)
        assert not ok and prob is not None and prob.win32_error == 183
        assert backend.get_bitmap_bytes() == before
        assert [(e.vcn, e.lcn, e.length) for e in entry.extents] == old


# ---------------------------------------------------------------- engines


def _find_free_window(backend, needed: int, start_hint: int) -> int:
    vinfo = backend.volume_info
    free_idx = FreeSpaceIndex.from_bitmap_bytes(backend.get_bitmap_bytes(), vinfo.total_clusters)
    _reserve_mft_zone(free_idx, vinfo)
    immovable = _build_immovable_intervals(free_idx, backend.files, vinfo)
    for lcn in range(start_hint, vinfo.total_clusters - needed, 97):
        if all(e <= lcn or s >= lcn + needed for s, e in immovable):
            return lcn
    raise AssertionError("no obstacle-free window")


def test_group_placement_where_members_occupy_each_others_slots() -> None:
    backend = SimulatedHddBackend()
    backend.scan()
    initial = _alloc_count(backend)
    small = [
        f for f in backend.files
        if not f.is_locked and not f.is_system and not f.is_fragmented and 8 <= f.cluster_count <= 120
    ]
    a, b = small[0], small[1]
    # Place [A, B] starting exactly where B currently lives: A's slot overlaps B
    target = b.start_lcn
    vinfo = backend.volume_info
    assert vinfo is not None
    free_idx = FreeSpaceIndex.from_bitmap_bytes(backend.get_bitmap_bytes(), vinfo.total_clusters)
    _reserve_mft_zone(free_idx, vinfo)
    immovable = _build_immovable_intervals(free_idx, backend.files, vinfo)
    needed = a.cluster_count + b.cluster_count
    if any(s < target + needed and e > target for s, e in immovable):
        target = _find_free_window(backend, needed, 20_000)
        # Put B on A's future slot first so the overlap scenario still holds
        ok, _ = backend.move_file_to_lcn(b, backend._find_free_gap(b.cluster_count, target + needed + 50))
        assert ok

    report = PlacementPlanner(backend, HddSpeedModel()).place_files_at_lcn(
        "A+B", [a, b], target, 0, 0, mode=MoveMode.EVACUATE_AND_PLACE
    )
    assert [f.file_id for f in report.placed_files] == [a.file_id, b.file_id]
    assert not [e for e in report.errors if e.reason_code != "KILITLI_ENGEL_ATLANDI"]
    start = report.actual_start_lcn
    assert [(e.lcn, e.length) for e in a.extents] == [(start, a.cluster_count)]
    assert [(e.lcn, e.length) for e in b.extents] == [(start + a.cluster_count, b.cluster_count)]
    assert _alloc_count(backend) == initial


def test_drop_onto_mft_zone_is_shifted_out_of_the_zone() -> None:
    backend = SimulatedHddBackend()
    vinfo = backend.scan()
    backend._enforce_mft_zone = True  # behave like NTFS: the zone refuses normal files
    f = next(x for x in backend.files if not x.is_locked and not x.is_system and 8 <= x.cluster_count <= 120)
    zone_mid = (vinfo.mft_zone_start + vinfo.mft_zone_end) // 2
    report = PlacementPlanner(backend).place_files_at_lcn("f", [f], zone_mid, 0, 0)
    assert report.placed_files == [f]
    assert any(e.reason_code == "KILITLI_ENGEL_ATLANDI" for e in report.errors)
    assert not any(e.win32_error == 87 for e in report.errors)
    assert f.start_lcn >= vinfo.mft_zone_end or f.end_lcn <= vinfo.mft_zone_start


def test_defrag_executor_retries_file_after_target_collision(monkeypatch) -> None:
    backend = SimulatedHddBackend()
    backend.scan()
    frag = [f for f in backend.files if f.is_fragmented and not f.is_locked and not f.is_system]
    target = min(frag, key=lambda f: f.cluster_count)  # processed first (smallest)
    real_move = backend.move_file_to_lcn
    collided: list[int] = []

    def stale_bitmap_move(file_entry, lcn):
        if file_entry.file_id == target.file_id and not collided:
            collided.append(lcn)
            return (False, ProblematicFile(file_entry.path, file_entry.size_bytes, 2, 183, "HEDEF_DOLU", "stale"))
        return real_move(file_entry, lcn)

    monkeypatch.setattr(backend, "move_file_to_lcn", stale_bitmap_move)
    moved, errors = DefragExecutor(backend).run(target_files=[target])
    assert collided, "first attempt should have hit the simulated stale gap"
    assert moved == 1 and errors == []
    assert target.fragment_count == 1
    assert target.start_lcn != collided[0]


def test_progress_batcher_keeps_every_move_with_extent_snapshots() -> None:
    emitted: list[DefragProgress] = []
    batcher = _ProgressBatcher(emitted.append, interval_s=3600)
    f = FileEntry(file_id=1, path="x", name="x", size_bytes=1, cluster_count=4,
                  extents=[Extent(0, 10, 4)], group=FileGroup.OTHER)

    def prog(old):
        return DefragProgress(1, 0, 0, 0, 0, 0, "x", 0, 0, 0.0, 0.0, moved_file=f, old_extents=old)

    batcher(prog([Extent(0, 10, 4)]))  # first call always flushes (interval elapsed since 0)
    old1 = [Extent(0, 10, 4)]
    f.extents = [Extent(0, 50, 4)]
    batcher(prog(old1))
    old2 = list(f.extents)
    f.extents = [Extent(0, 90, 4)]
    batcher(prog(old2))
    batcher.flush()
    batch = emitted[-1].moved_batch
    assert batch is not None and len(batch) == 2
    assert batch[0][2][0].lcn == 50 and batch[1][2][0].lcn == 90
    assert all(e.moved_file is None for e in emitted)


def test_incremental_occupancy_is_exact_not_binary() -> None:
    grid = DiskMapGrid(total_clusters=262_144, cols=128)
    cpc = grid.clusters_per_cell
    assert cpc > 2
    f = FileEntry(file_id=3, path="D:\\x", name="x", size_bytes=1, cluster_count=2,
                  extents=[Extent(0, 0, 2)], group=FileGroup.OTHER)
    bm = bytearray(262_144 // 8)
    bm[0] = 0b11  # clusters 0 and 1 allocated
    grid.update_from_bitmap(bytes(bm))
    grid.project_files([f])
    old = list(f.extents)
    f.extents = [Extent(0, cpc * 10, 2)]
    grid.update_moved_file(f, old)
    assert abs(grid.cell_occupancy[0]) < 1e-6
    assert abs(grid.cell_occupancy[10] - 2 / cpc) < 1e-6


# ---------------------------------------------------------------- UI job state


def test_ui_refuses_concurrent_jobs_and_incomplete_scans() -> None:
    from clustermap.ui.main_window import MainWindow

    _app = QApplication.instance() or QApplication([])
    win = MainWindow()
    backend = SimulatedHddBackend()
    vinfo = backend.scan()
    win._backend = backend

    win._on_scan_finished(vinfo, cancelled=True)
    assert not win._defrag_btn.isEnabled() and not win._preview_btn.isEnabled()
    win.start_defrag(None)
    assert win._defrag_worker is None

    win._on_scan_finished(vinfo)
    assert win._defrag_btn.isEnabled()

    win._active_job = "preview"  # pretend another job owns the backend
    win._update_controls()
    assert not win._defrag_btn.isEnabled() and not win._recycle_btn.isEnabled()
    f = next(x for x in backend.files if not x.is_locked and not x.is_system)
    win._on_drop_requested({"file_ids": [f.file_id], "label": "x"}, 0, 0, 0)
    win.start_defrag(None)
    win.start_sliding_placement("x", [f])
    assert win._place_worker is None and win._defrag_worker is None and win._sliding_worker is None

    win._end_job()
    assert win._defrag_btn.isEnabled()
    win.close()
