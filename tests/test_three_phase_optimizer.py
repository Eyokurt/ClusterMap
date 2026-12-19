"""Tests for 3-Phase Smart Platter Optimizer, dominant cell coloring, and disconnect guard."""

from __future__ import annotations

import threading
from pathlib import Path

import numpy as np

from clustermap.defrag_engine import SmartThreePhaseOptimizer, _unpack_bitmap_array
from clustermap.disk_backend import SimulatedHddBackend
from clustermap.map_projection import DiskMapGrid
from clustermap.models import (
    Extent,
    FileEntry,
    FileGroup,
    ProblematicFile,
    build_top_folder_stats,
    get_top_level_display_name,
    get_top_level_folder,
    is_recycle_bin_path,
)


def test_three_phase_optimizer_puts_large_outer_and_conserves_clusters() -> None:
    backend = SimulatedHddBackend()
    vinfo = backend.scan()
    initial_alloc = int(
        np.count_nonzero(_unpack_bitmap_array(backend.get_bitmap_bytes(), vinfo.total_clusters))
    )
    grid = DiskMapGrid(total_clusters=vinfo.total_clusters, cols=128)
    clusters_per_row = grid.cols * grid.clusters_per_cell

    rb_before = {
        f.file_id: f.start_lcn for f in backend.files if is_recycle_bin_path(f.path)
    }
    events = []
    moved, _ = SmartThreePhaseOptimizer(backend).run(
        progress_cb=lambda p: events.append(p),
        clusters_per_row=clusters_per_row,
        slice_clusters_override=256,
    )
    assert moved > 0
    phases = {e.phase_label for e in events if e.phase_label}
    assert any("Faz 1/3" in ph for ph in phases)
    assert any("Faz 2/3" in ph for ph in phases)
    assert any("Faz 3/3" in ph for ph in phases)

    # Recycle bin files must not be pulled into the fast outer zone
    for f in backend.files:
        if f.file_id in rb_before:
            assert f.start_lcn >= rb_before[f.file_id]

    # Strict cluster conservation
    final_alloc = int(
        np.count_nonzero(_unpack_bitmap_array(backend.get_bitmap_bytes(), vinfo.total_clusters))
    )
    assert final_alloc == initial_alloc

    # Large files should have much lower average LCN than small files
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


def test_three_phase_cancel_preserves_clusters() -> None:
    backend = SimulatedHddBackend()
    vinfo = backend.scan()
    initial_alloc = int(
        np.count_nonzero(_unpack_bitmap_array(backend.get_bitmap_bytes(), vinfo.total_clusters))
    )
    cancel_ev = threading.Event()
    calls = 0

    def on_prog(p) -> None:
        nonlocal calls
        calls += 1
        if calls >= 10:
            cancel_ev.set()

    SmartThreePhaseOptimizer(backend).run(
        progress_cb=on_prog,
        cancel_event=cancel_ev,
        slice_clusters_override=256,
    )
    final_alloc = int(
        np.count_nonzero(_unpack_bitmap_array(backend.get_bitmap_bytes(), vinfo.total_clusters))
    )
    assert final_alloc == initial_alloc


def test_three_phase_halts_immediately_on_drive_disconnect(monkeypatch) -> None:
    backend = SimulatedHddBackend()
    backend.scan()
    calls = 0

    def fake_move(file_entry, target_lcn):
        nonlocal calls
        calls += 1
        return (
            False,
            ProblematicFile(
                path=file_entry.path,
                size_bytes=file_entry.size_bytes,
                fragments=file_entry.fragment_count,
                win32_error=21,
                reason_code="SURUCU_HAZIR_DEGIL",
                reason_detail="Sürücü hazır değil.",
                lcn_start=target_lcn,
            ),
        )

    monkeypatch.setattr(backend, "move_file_to_lcn", fake_move)
    monkeypatch.setattr(backend, "move_file_vcn_slice", lambda f, v, c, t: fake_move(f, t))

    moved, errs = SmartThreePhaseOptimizer(backend).run(slice_clusters_override=256)
    assert moved == 0
    assert len(errs) == 1
    assert errs[0].win32_error == 21
    assert calls == 1


def test_dominant_volume_cell_coloring() -> None:
    # Cell 0 covers LCN [0..16). Place a 14-cluster GAME_ARCHIVE and a 2-cluster FRAGMENTED file in cell 0.
    grid = DiskMapGrid(total_clusters=262_144, cols=128)
    assert grid.clusters_per_cell == 16

    big_game = FileEntry(
        file_id=1,
        path="D:\\game.pak",
        name="game.pak",
        size_bytes=14 * 65536,
        cluster_count=14,
        extents=[Extent(0, 0, 14)],
        group=FileGroup.GAME_ARCHIVE,
    )
    tiny_frag = FileEntry(
        file_id=2,
        path="D:\\tiny.txt",
        name="tiny.txt",
        size_bytes=4 * 65536,
        cluster_count=4,
        extents=[Extent(0, 14, 2), Extent(2, 1000, 2)],
        group=FileGroup.DOCUMENT_CODE,
    )
    grid.project_files([tiny_frag, big_game])

    group_list = list(FileGroup)
    assert group_list[int(grid.cell_group[0])] == FileGroup.GAME_ARCHIVE

    # Locked file in cell 0 must still take precedence for safety visibility
    locked = FileEntry(
        file_id=3,
        path="D:\\$MFT",
        name="$MFT",
        size_bytes=65536,
        cluster_count=1,
        extents=[Extent(0, 15, 1)],
        group=FileGroup.SYSTEM_MFT,
        is_locked=True,
        is_system=True,
    )
    grid.project_files([tiny_frag, big_game, locked])
    assert group_list[int(grid.cell_group[0])] == FileGroup.LOCKED_UNMOVABLE


def test_get_top_level_folder_variants() -> None:
    assert get_top_level_folder(r"D:\GTA6\bin\game.exe") == r"d:\gta6"
    assert get_top_level_folder("SIM:/Videos/2026/clip.mp4") == r"sim:\videos"
    assert get_top_level_folder(r"D:\loose_root_archive.iso") == ""
    assert get_top_level_folder(r"D:\top_file.txt") == ""
    assert get_top_level_display_name(r"D:\GTA6\bin\game.exe") == "GTA6"
    assert get_top_level_display_name(r"D:\loose.iso") == "(Kök Dosyalar)"


def test_build_top_folder_stats_and_folder_color_mode() -> None:
    backend = SimulatedHddBackend()
    backend.scan()
    stats = build_top_folder_stats(backend.files)
    # Normal folders must appear in descending size order before special entries
    normal = [s for s in stats if not s.is_special]
    assert len(normal) >= 3
    assert [s.total_bytes for s in normal] == sorted((s.total_bytes for s in normal), reverse=True)
    assert any(s.key == "__recycle__" and s.display_name == "$RECYCLE.BIN" for s in stats)

    assert backend.volume_info is not None
    grid = DiskMapGrid(total_clusters=backend.volume_info.total_clusters, cols=128)
    grid.project_files(backend.files)
    rgba_folders = grid.render_rgba(color_mode="folders")
    rgba_focused = grid.render_rgba(color_mode="folders", focused_folder_key=normal[0].key)
    assert rgba_folders.shape == (grid.rows, grid.cols, 4)
    assert not np.array_equal(rgba_folders, rgba_focused)


def test_three_phase_groups_top_folders_treesize_order_without_splitting() -> None:
    backend = SimulatedHddBackend()
    vinfo = backend.scan()
    # 1 large top folder, plus 3 small top folders:
    # - SmallVideos: 120 + 15 = 135 clusters (mixed VIDEO_MEDIA + DOCUMENT_CODE)
    # - SmallApps: 90 clusters
    # - SmallDocs: 80 clusters
    backend._bitmap.fill(0)
    backend._owner.fill(-1)
    backend._files.clear()
    backend._file_by_id.clear()

    bpc = vinfo.bytes_per_cluster
    custom_specs = [
        (1, r"SIM:\BigGame\sub1\data.pak", 1200, FileGroup.GAME_ARCHIVE, 150_000),
        (2, r"SIM:\SmallVideos\clips\part1.mp4", 120, FileGroup.VIDEO_MEDIA, 5_000),
        (3, r"SIM:\SmallVideos\notes\readme.txt", 15, FileGroup.DOCUMENT_CODE, 42_000),
        (4, r"SIM:\SmallDocs\src\main.py", 80, FileGroup.DOCUMENT_CODE, 12_000),
        (5, r"SIM:\SmallApps\bin\tool.exe", 90, FileGroup.EXECUTABLE, 88_000),
    ]
    for fid, path, cl, grp, lcn in custom_specs:
        assert backend._allocate_range(fid, lcn, cl)
        fe = FileEntry(
            file_id=fid,
            path=path,
            name=path.rsplit("\\", 1)[-1],
            size_bytes=cl * bpc,
            cluster_count=cl,
            extents=[Extent(0, lcn, cl)],
            group=grp,
        )
        backend._files.append(fe)
        backend._file_by_id[fid] = fe

    moved, errors = SmartThreePhaseOptimizer(backend).run(
        clusters_per_row=128 * 16,
        slice_clusters_override=256,
    )
    assert moved > 0
    assert errors == []

    by_id = {f.file_id: f for f in backend.files}
    # BigGame must be at the outer zone (LCN 0)
    assert by_id[1].start_lcn < by_id[2].start_lcn
    # TreeSize descending folder size order in inner zone: SmallVideos (135) < SmallApps (90) < SmallDocs (80)
    assert by_id[2].start_lcn < by_id[5].start_lcn < by_id[4].start_lcn
    # SmallVideos\notes\readme.txt must stay adjacent to SmallVideos\clips\part1.mp4 without splitting
    assert abs(by_id[3].start_lcn - by_id[2].end_lcn) <= 4 or abs(by_id[2].start_lcn - by_id[3].end_lcn) <= 4


def test_three_phase_never_rewinds_cursor_or_overwrites_outer_folder() -> None:
    """Verify Phase 2 never rewinds cursor into already-placed outer folders when space is tight."""
    backend = SimulatedHddBackend()
    vinfo = backend.scan()
    backend._bitmap.fill(0)
    backend._owner.fill(-1)
    backend._files.clear()
    backend._file_by_id.clear()

    bpc = vinfo.bytes_per_cluster
    # Reserve MFT zone safely in mid-disk and seed an unmapped obstacle inside BigA's outer zone
    # so BigA leaves a small gap behind it, then put BigB + SmallInner filling the inner zone.
    vinfo.mft_zone_start = 900
    vinfo.mft_zone_end = 1100
    backend.seed_unmapped_clusters(500, 120)

    # BigA (largest: 1600 clusters) + BigB (1200 clusters) + SmallC (200 clusters)
    # Plus fill almost all inner clusters [10_000..260_000) with unmapped clusters so
    # find_largest_gap without forbidden_range=(0, cursor) would have jumped back into BigA's hole!
    specs = [
        (1, r"SIM:\BigA\pak1.bin", 900, FileGroup.GAME_ARCHIVE, 1_500),
        (2, r"SIM:\BigA\pak2.bin", 700, FileGroup.GAME_ARCHIVE, 3_000),
        (3, r"SIM:\BigB\vid1.mkv", 1200, FileGroup.VIDEO_MEDIA, 5_000),
        (4, r"SIM:\SmallC\doc.pdf", 200, FileGroup.DOCUMENT_CODE, 200),
    ]
    for fid, path, cl, grp, lcn in specs:
        assert backend._allocate_range(fid, lcn, cl)
        fe = FileEntry(
            file_id=fid,
            path=path,
            name=path.rsplit("\\", 1)[-1],
            size_bytes=cl * bpc,
            cluster_count=cl,
            extents=[Extent(0, lcn, cl)],
            group=grp,
        )
        backend._files.append(fe)
        backend._file_by_id[fid] = fe

    # Plug most of the back half so inner free space is bounded
    backend.seed_unmapped_clusters(15_000, 240_000)

    moved, errors = SmartThreePhaseOptimizer(backend).run(
        clusters_per_row=128 * 16,
        slice_clusters_override=256,
    )
    assert moved > 0
    assert errors == []

    by_id = {f.file_id: f for f in backend.files}
    big_a_max = max(e.lcn + e.length for fid in (1, 2) for e in by_id[fid].extents)
    big_b_min = min(e.lcn for e in by_id[3].extents)
    # BigA must stay strictly before BigB on the outer platter (never overwritten or jumped behind)
    assert big_a_max <= big_b_min


def test_session_logger_writes_scan_and_layout_summary(tmp_path: Path) -> None:
    from clustermap.session_log import SessionLogger

    backend = SimulatedHddBackend()
    vinfo = backend.scan()
    log_file = tmp_path / "clustermap_test.log"
    logger = SessionLogger(log_path=log_file)
    logger.log_scan_summary(vinfo, backend.files, backend.problematic_files)
    logger.log_layout_summary("POST_TEST", backend.files, vinfo.total_clusters)
    logger.close()

    text = log_file.read_text(encoding="utf-8")
    assert "[SCAN]" in text
    assert "[SCAN_TOP]" in text
    assert "[POST_TEST]" in text
    assert "LCN=[" in text
