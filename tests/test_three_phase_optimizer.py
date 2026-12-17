"""Tests for 3-Phase Smart Platter Optimizer, dominant cell coloring, and disconnect guard."""

from __future__ import annotations

import threading

import numpy as np

from clustermap.defrag_engine import SmartThreePhaseOptimizer, _unpack_bitmap_array
from clustermap.disk_backend import SimulatedHddBackend
from clustermap.map_projection import DiskMapGrid
from clustermap.models import Extent, FileEntry, FileGroup, ProblematicFile, is_recycle_bin_path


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
