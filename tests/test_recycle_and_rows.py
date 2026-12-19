"""Tests for Recycle Bin exclusion/emptying and per-category row alignment."""

from __future__ import annotations

import numpy as np

from clustermap import win32_api
from clustermap.defrag_engine import (
    DefragExecutor,
    ZoneOptimizerExecutor,
    _compute_group_zone_starts,
    _unpack_bitmap_array,
)
from clustermap.disk_backend import SimulatedHddBackend
from clustermap.map_projection import DiskMapGrid
from clustermap.models import OPTIMAL_ZONE_ORDER, FileGroup, is_recycle_bin_path
from conftest import windows_only


def test_is_recycle_bin_path() -> None:
    assert is_recycle_bin_path("D:\\$RECYCLE.BIN\\S-1-5-21-123\\$R123.html") is True
    assert is_recycle_bin_path("c:\\$Recycle.Bin\\foo.txt") is True
    assert is_recycle_bin_path("D:\\RECYCLER\\old.zip") is True
    assert is_recycle_bin_path("D:\\Games\\StarField\\data.pak") is False


def test_simulated_empty_recycle_bin_frees_clusters() -> None:
    backend = SimulatedHddBackend()
    vinfo = backend.scan()
    rb_files = [f for f in backend.files if is_recycle_bin_path(f.path)]
    assert len(rb_files) == 6
    rb_clusters = sum(f.cluster_count for f in rb_files)

    before_alloc = int(
        np.count_nonzero(_unpack_bitmap_array(backend.get_bitmap_bytes(), vinfo.total_clusters))
    )
    ok, msg = backend.empty_recycle_bin()
    assert ok is True
    assert "6 dosya" in msg

    after_alloc = int(
        np.count_nonzero(_unpack_bitmap_array(backend.get_bitmap_bytes(), vinfo.total_clusters))
    )
    assert before_alloc - after_alloc == rb_clusters
    assert not any(is_recycle_bin_path(f.path) for f in backend.files)


def test_zone_optimizer_skips_recycle_bin_and_aligns_categories_to_rows() -> None:
    backend = SimulatedHddBackend()
    vinfo = backend.scan()
    grid = DiskMapGrid(total_clusters=vinfo.total_clusters, cols=128)
    clusters_per_row = grid.cols * grid.clusters_per_cell

    rb_extents_before = {
        f.file_id: [(e.vcn, e.lcn, e.length) for e in f.extents]
        for f in backend.files
        if is_recycle_bin_path(f.path)
    }

    prog_paths: list[str] = []
    ZoneOptimizerExecutor(backend).run(
        progress_cb=lambda p: prog_paths.append(p.current_file),
        clusters_per_row=clusters_per_row,
    )

    # Recycle bin files must NOT be selected as optimization targets
    assert not any(is_recycle_bin_path(p) for p in prog_paths)
    # Any Recycle Bin file that was sitting in the outer zone was pushed inward (not packed into outer tracks)
    for f in backend.files:
        if f.file_id in rb_extents_before:
            assert f.start_lcn >= rb_extents_before[f.file_id][0][1]

    # Different categories must NOT share rows!
    rows_by_group: dict[FileGroup, set[int]] = {}
    for f in backend.files:
        if f.is_locked or f.is_system or is_recycle_bin_path(f.path) or f.start_lcn < 0:
            continue
        start_row = f.start_lcn // clusters_per_row
        end_row = (f.end_lcn - 1) // clusters_per_row
        rows_by_group.setdefault(f.group, set()).update(range(start_row, end_row + 1))

    # Check pairwise disjointness between adjacent groups in OPTIMAL_ZONE_ORDER
    present = [g for g in OPTIMAL_ZONE_ORDER if g in rows_by_group]
    assert len(present) >= 4
    for i in range(len(present) - 1):
        g1, g2 = present[i], present[i + 1]
        assert rows_by_group[g1].isdisjoint(rows_by_group[g2]), f"{g1} and {g2} shared a row!"


def test_fast_defrag_skips_recycle_bin_and_routes_by_zone() -> None:
    backend = SimulatedHddBackend()
    vinfo = backend.scan()
    clusters_per_row = 2048

    starts = _compute_group_zone_starts(backend.files, vinfo.total_clusters, clusters_per_row)
    assert starts[FileGroup.EXECUTABLE] == 0
    assert starts[FileGroup.VIDEO_MEDIA] > starts[FileGroup.GAME_ARCHIVE] > starts[FileGroup.EXECUTABLE]

    rb_extents_before = {
        f.file_id: [(e.vcn, e.lcn, e.length) for e in f.extents]
        for f in backend.files
        if is_recycle_bin_path(f.path)
    }

    moved, _ = DefragExecutor(backend).run(clusters_per_row=clusters_per_row)
    assert moved > 0
    for f in backend.files:
        if f.file_id in rb_extents_before:
            assert [(e.vcn, e.lcn, e.length) for e in f.extents] == rb_extents_before[f.file_id]


@windows_only
def test_win32_empty_recycle_bin_binding_exists() -> None:
    assert callable(win32_api.empty_recycle_bin)
    assert win32_api.shell32.SHEmptyRecycleBinW is not None
