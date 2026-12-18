"""Tests for exact dry-run Optimization Preview Mode, DryRunBackend, and chunked ExtentIndex."""

from __future__ import annotations

import os
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", r"C:\Windows\Fonts")

import pytest
from PySide6.QtWidgets import QApplication

from clustermap.defrag_engine import (
    DefragExecutor,
    ExtentIndex,
    FreeSpaceIndex,
    SmartThreePhaseOptimizer,
    ZoneOptimizerExecutor,
    run_optimization_preview,
)
from clustermap.disk_backend import DryRunBackend, SimulatedHddBackend
from clustermap.models import DefragMode, Extent, FileEntry, FileGroup, VolumeInfo
from clustermap.ui.main_window import MainWindow


@pytest.mark.parametrize(
    "mode",
    [DefragMode.SMART_3PHASE, DefragMode.ZONE_PACK_GROUPS, DefragMode.FRAGMENTED_ONLY],
)
def test_preview_matches_real_execution_one_to_one(mode: DefragMode) -> None:
    src_backend = SimulatedHddBackend(seed=101)
    src_vinfo = src_backend.scan()
    src_backend._enforce_mft_zone = True
    src_bm_before = src_backend.get_bitmap_bytes()
    src_extents_before = {
        f.file_id: [(e.vcn, e.lcn, e.length) for e in f.extents] for f in src_backend.files
    }

    cols = 128
    clusters_per_row = cols * 16
    preview_res, preview_grid = run_optimization_preview(
        source_vinfo=src_vinfo,
        source_files=src_backend.files,
        source_bitmap_bytes=src_bm_before,
        mode=mode,
        cols=cols,
        clusters_per_row=clusters_per_row,
        enforce_mft_zone=True,
        slice_clusters_override=256,
    )

    # Zero-mutation guarantee on source backend
    assert src_backend.get_bitmap_bytes() == src_bm_before
    for f in src_backend.files:
        assert [(e.vcn, e.lcn, e.length) for e in f.extents] == src_extents_before[f.file_id]

    assert not preview_res.cancelled
    assert preview_grid is not None

    # Now execute the exact same algorithm for real on src_backend
    if mode == DefragMode.SMART_3PHASE:
        real_moved, _ = SmartThreePhaseOptimizer(src_backend).run(
            clusters_per_row=clusters_per_row,
            slice_clusters_override=256,
            log_enabled=False,
        )
    elif mode == DefragMode.ZONE_PACK_GROUPS:
        real_moved, _ = ZoneOptimizerExecutor(src_backend).run(
            clusters_per_row=clusters_per_row,
            log_enabled=False,
        )
    else:
        real_moved, _ = DefragExecutor(src_backend).run(
            clusters_per_row=clusters_per_row,
            log_enabled=False,
        )

    assert preview_res.moved_operations == real_moved
    assert preview_res.bitmap_bytes == src_backend.get_bitmap_bytes()

    preview_by_id = {f.file_id: f for f in preview_res.files}
    for real_f in src_backend.files:
        prev_f = preview_by_id[real_f.file_id]
        assert [(e.vcn, e.lcn, e.length) for e in prev_f.extents] == [
            (e.vcn, e.lcn, e.length) for e in real_f.extents
        ]


def test_dry_run_backend_respects_unmapped_clusters_and_mft_zone() -> None:
    total_clusters = 1024
    vinfo = VolumeInfo(
        drive_letter="X:",
        label="Test",
        filesystem="NTFS",
        total_bytes=total_clusters * 4096,
        free_bytes=total_clusters * 4096,
        bytes_per_cluster=4096,
        total_clusters=total_clusters,
        mft_start_lcn=200,
        mft_zone_start=200,
        mft_zone_end=260,
    )
    f = FileEntry(
        file_id=1,
        path="X:\\data\\sample.bin",
        name="sample.bin",
        size_bytes=20 * 4096,
        cluster_count=20,
        extents=[Extent(vcn=0, lcn=10, length=20)],
        group=FileGroup.OTHER,
    )
    bm = bytearray((total_clusters + 7) // 8)
    # Mark file [10, 30) and unmapped cluster block [100, 110) as occupied
    for c in list(range(10, 30)) + list(range(100, 110)):
        bm[c >> 3] |= 1 << (c & 7)

    dry = DryRunBackend(vinfo, [f], bytes(bm), enforce_mft_zone=True)
    dry_f = dry.files[0]

    # Moving into unmapped occupied block [95, 115) must fail (183) and preserve old bitmap bits [10, 30)
    ok_unmapped, err_unmapped = dry.move_file_to_lcn(dry_f, 95)
    assert not ok_unmapped
    assert err_unmapped is not None and err_unmapped.win32_error == 183
    assert [(e.lcn, e.length) for e in dry_f.extents] == [(10, 20)]
    bm_after_fail = dry.get_bitmap_bytes()
    for c in range(10, 30):
        assert (bm_after_fail[c >> 3] >> (c & 7)) & 1 == 1

    # Moving into $MFT Zone [200, 260) must fail (87)
    ok_mft, err_mft = dry.move_file_to_lcn(dry_f, 210)
    assert not ok_mft
    assert err_mft is not None and err_mft.win32_error == 87

    # Moving into free range [400, 420) must succeed and update bitmap bits cleanly
    ok_free, err_free = dry.move_file_to_lcn(dry_f, 400)
    assert ok_free and err_free is None
    assert [(e.lcn, e.length) for e in dry_f.extents] == [(400, 20)]
    bm_after_ok = dry.get_bitmap_bytes()
    for c in range(10, 30):
        assert (bm_after_ok[c >> 3] >> (c & 7)) & 1 == 0
    for c in range(400, 420):
        assert (bm_after_ok[c >> 3] >> (c & 7)) & 1 == 1


def test_chunked_extent_index_scales_with_100k_extents_and_large_span() -> None:
    files: list[FileEntry] = []
    # Giant 5,000,000-cluster file starting at LCN 100
    giant = FileEntry(
        file_id=1,
        path="X:\\giant.bin",
        name="giant.bin",
        size_bytes=5_000_000 * 4096,
        cluster_count=5_000_000,
        extents=[Extent(vcn=0, lcn=100, length=5_000_000)],
        group=FileGroup.GAME_ARCHIVE,
    )
    files.append(giant)

    # 100,000 small 4-cluster extents spaced across the disk
    for i in range(2, 100_002):
        lcn = 6_000_000 + i * 8
        files.append(
            FileEntry(
                file_id=i,
                path=f"X:\\small\\f_{i}.dat",
                name=f"f_{i}.dat",
                size_bytes=4 * 4096,
                cluster_count=4,
                extents=[Extent(vcn=0, lcn=lcn, length=4)],
                group=FileGroup.OTHER,
            )
        )

    t0 = time.perf_counter()
    idx = ExtentIndex(files)

    # Query far inside the giant extent without scanning 100k small items
    ov_giant = idx.find_overlapping(4_500_000, 4_500_100)
    assert [f.file_id for f in ov_giant] == [1]

    # Query a specific small file
    target_small = files[50_000]
    s_lcn = target_small.start_lcn
    ov_small = idx.find_overlapping(s_lcn, s_lcn + 4)
    assert [f.file_id for f in ov_small] == [target_small.file_id]

    # Remove and re-add small file
    old_exts = [Extent(e.vcn, e.lcn, e.length) for e in target_small.extents]
    idx.remove_file(target_small, old_exts)
    assert idx.find_overlapping(s_lcn, s_lcn + 4) == []
    target_small.extents = [Extent(vcn=0, lcn=5_500_000, length=4)]
    idx.add_file(target_small)
    assert [f.file_id for f in idx.find_overlapping(5_500_000, 5_500_004)] == [target_small.file_id]

    elapsed = time.perf_counter() - t0
    assert elapsed < 1.5


def test_ui_preview_mode_toggle_render_and_invalidate(tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    win = MainWindow()
    win.resize(1280, 800)
    win.show()

    backend = SimulatedHddBackend()
    vinfo = backend.scan()
    win._backend = backend
    win._on_scan_finished(vinfo)
    assert win._preview_btn.isEnabled()
    assert not win._preview_active

    # Compute preview via FRAGMENTED_ONLY for fast UI smoke verification
    win._defrag_mode_combo.setCurrentIndex(2)
    assert win._selected_defrag_mode() == DefragMode.FRAGMENTED_ONLY
    result, grid = run_optimization_preview(
        source_vinfo=vinfo,
        source_files=backend.files,
        source_bitmap_bytes=backend.get_bitmap_bytes(),
        mode=DefragMode.FRAGMENTED_ONLY,
        cols=128,
        clusters_per_row=win._grid.cols * win._grid.clusters_per_cell if win._grid else 0,
    )
    win._on_preview_finished(result, grid)

    assert win._preview_active
    assert win._preview_btn.isChecked()
    assert win._map_widget._preview_mode
    assert win._preview_btn.text() == "Gerçek Harita"

    # Cell inspection in preview mode should query preview grid/files
    win._on_map_cell_clicked(0, 0, 0)
    app.processEvents()

    # Render preview screenshot
    pix = win.grab()
    out_file = tmp_path / "preview_mode.png"
    assert pix.save(str(out_file))
    assert out_file.exists() and out_file.stat().st_size > 10_000

    # Toggle back to real map (cache preserved)
    win._on_preview_btn_clicked(False)
    assert not win._preview_active
    assert not win._map_widget._preview_mode
    assert win._preview_result is not None

    # Changing defrag mode invalidates cache
    win._defrag_mode_combo.setCurrentIndex(0)
    assert win._preview_result is None

    # Re-enter preview and verify exit on start_defrag
    win._enter_preview_view(result, grid)  # type: ignore[arg-type]
    assert win._preview_active
    win._exit_preview_view(clear_cache=True)
    assert not win._preview_active
    assert win._preview_result is None

    win.close()
    app.processEvents()


def test_chunked_free_space_index_exactness_and_200k_scale() -> None:
    # 1) Randomized exactness check against brute-force interval list (including cross-block merges)
    import random

    rng = random.Random(77)
    total = 20_000
    raw_ivs = [[i * 10, i * 10 + 4] for i in range(1500)]
    f_idx = FreeSpaceIndex([list(iv) for iv in raw_ivs], total_clusters=total)
    occ = [True] * total
    for s, e in raw_ivs:
        for c in range(s, e):
            occ[c] = False

    def brute_nearest(length: int, pref: int, forb: tuple[int, int] | None) -> int:
        best = -1
        best_d = 10**18
        run = 0
        for c in range(total):
            is_free = (not occ[c]) and (forb is None or not (forb[0] <= c < forb[1]))
            if is_free:
                run += 1
                if run >= length:
                    cand = c - length + 1
                    d = abs(cand - pref)
                    if d < best_d or (d == best_d and (best < 0 or cand < best)):
                        best_d = d
                        best = cand
            else:
                run = 0
        return best

    for step in range(80):
        s = rng.randint(0, total - 25)
        ln = rng.randint(1, 20)
        if step % 2 == 0:
            f_idx.mark_free(s, ln)
            for c in range(s, s + ln):
                occ[c] = False
        else:
            f_idx.mark_allocated(s, ln)
            for c in range(s, s + ln):
                occ[c] = True

        req_len = rng.randint(1, 12)
        pref = rng.randint(0, total - 1)
        forb = (0, rng.randint(1000, 12000)) if step % 3 == 0 else None
        assert f_idx.find_nearest_gap(req_len, pref, forbidden_range=forb) == brute_nearest(
            req_len, pref, forb
        )

    # 2) 200,000 free gaps x 2,000 forbidden_range=(0, big_end) lookups + mutations < 1.0s
    big_total = 4_000_000
    big_ivs = [[i * 16, i * 16 + 8] for i in range(200_000)]
    big_idx = FreeSpaceIndex(big_ivs, total_clusters=big_total)
    t0 = time.perf_counter()
    for i in range(2_000):
        g = big_idx.find_nearest_gap(4, big_total - 4, forbidden_range=(0, 1_600_000))
        assert g >= 1_600_000
        big_idx.mark_allocated(g, 4)
        if i % 5 == 0:
            big_idx.mark_free(g, 4)
    assert (time.perf_counter() - t0) < 1.0


@pytest.mark.parametrize(
    "mode",
    [DefragMode.SMART_3PHASE, DefragMode.ZONE_PACK_GROUPS, DefragMode.FRAGMENTED_ONLY],
)
def test_preview_progress_messages_never_claim_disk_write(mode: DefragMode) -> None:
    backend = SimulatedHddBackend(seed=55)
    vinfo = backend.scan()
    messages: list[str] = []

    res, grid = run_optimization_preview(
        source_vinfo=vinfo,
        source_files=backend.files,
        source_bitmap_bytes=backend.get_bitmap_bytes(),
        mode=mode,
        cols=128,
        clusters_per_row=128 * 16,
        progress_cb=lambda _pct, msg: messages.append(msg),
        slice_clusters_override=256,
    )
    assert not res.cancelled and grid is not None
    assert len(messages) >= 2
    for m in messages:
        assert "Yazılıyor" not in m
        assert "Taşınıyor" not in m
        assert any(tok in m for tok in ("ÖNİZLEME", "hazırlanıyor", "oluşturuluyor"))
