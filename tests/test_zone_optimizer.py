"""Tests for full Zone & Group packing optimization engine."""

from __future__ import annotations

import threading

import numpy as np

from clustermap.defrag_engine import ZoneOptimizerExecutor, _unpack_bitmap_array
from clustermap.disk_backend import SimulatedHddBackend
from clustermap.models import FileGroup
from clustermap.speed_model import HddSpeedModel


def test_zone_optimizer_packs_groups_and_conserves_clusters() -> None:
    backend = SimulatedHddBackend()
    vinfo = backend.scan()
    initial_alloc = int(
        np.count_nonzero(_unpack_bitmap_array(backend.get_bitmap_bytes(), vinfo.total_clusters))
    )
    locked_positions = {
        f.file_id: list(f.extents) for f in backend.files if f.is_locked or f.is_system
    }

    speed_model = HddSpeedModel(rpm=7200)
    exe_before = [
        f for f in backend.files if f.group == FileGroup.EXECUTABLE and not f.is_locked and not f.is_system
    ]
    mb_before, _, _, _ = speed_model.estimate_files_read_speed(
        exe_before, vinfo.total_clusters, vinfo.bytes_per_cluster
    )

    events = []
    moved, _errs = ZoneOptimizerExecutor(backend).run(progress_cb=lambda p: events.append(p))
    assert moved > 0
    assert len(events) > 0

    # Cluster count must be strictly conserved (no leaks, no collisions)
    final_alloc = int(
        np.count_nonzero(_unpack_bitmap_array(backend.get_bitmap_bytes(), vinfo.total_clusters))
    )
    assert final_alloc == initial_alloc

    # Locked/system files must never be moved
    for f in backend.files:
        if f.file_id in locked_positions:
            assert [(e.vcn, e.lcn, e.length) for e in f.extents] == [
                (e.vcn, e.lcn, e.length) for e in locked_positions[f.file_id]
            ]

    # Groups should be ordered from outer tracks inward: EXECUTABLE < GAME_ARCHIVE < VIDEO_MEDIA
    def avg_lcn(grp: FileGroup) -> float:
        items = [f.start_lcn for f in backend.files if f.group == grp and not f.is_locked and not f.is_system and f.start_lcn >= 0]
        return sum(items) / len(items)

    assert avg_lcn(FileGroup.EXECUTABLE) < avg_lcn(FileGroup.GAME_ARCHIVE) < avg_lcn(FileGroup.VIDEO_MEDIA)

    # Fragmentation should drop dramatically
    remaining_frags = sum(
        1 for f in backend.files if f.is_fragmented and not f.is_locked and not f.is_system
    )
    assert remaining_frags <= 2

    # EXECUTABLE sequential read speed should improve
    mb_after, _, _, _ = speed_model.estimate_files_read_speed(
        exe_before, vinfo.total_clusters, vinfo.bytes_per_cluster
    )
    assert mb_after >= mb_before


def test_zone_optimizer_cancel_preserves_integrity() -> None:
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
        if calls >= 15:
            cancel_ev.set()

    ZoneOptimizerExecutor(backend).run(progress_cb=on_prog, cancel_event=cancel_ev)
    final_alloc = int(
        np.count_nonzero(_unpack_bitmap_array(backend.get_bitmap_bytes(), vinfo.total_clusters))
    )
    assert final_alloc == initial_alloc
