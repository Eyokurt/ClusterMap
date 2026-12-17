"""Tests for 64 MB sliding-window chunked placement and slice-level evacuation."""

from __future__ import annotations

import threading

import numpy as np

from clustermap.defrag_engine import SlidingWindowPlacer, _unpack_bitmap_array
from clustermap.disk_backend import SimulatedHddBackend
from clustermap.models import (
    Extent,
    FileGroup,
    apply_slice_move_to_extents,
    extract_vcn_slice_lcns,
    get_overlapping_vcn_slices,
)


def test_extent_slice_helpers_split_and_coalesce() -> None:
    exts = [Extent(vcn=0, lcn=1000, length=100)]
    segs = extract_vcn_slice_lcns(exts, 20, 30)
    assert segs == [(1020, 30)]

    ov = get_overlapping_vcn_slices(exts, 1040, 1070)
    assert ov == [(40, 30)]

    # Move middle slice [20..50) to LCN 5000 -> splits into 3 extents
    after_mid = apply_slice_move_to_extents(exts, 20, 30, 5000)
    assert [(e.vcn, e.lcn, e.length) for e in after_mid] == [
        (0, 1000, 20),
        (20, 5000, 30),
        (50, 1050, 50),
    ]

    # Move [0..20) to 4980 and [50..100) to 5030 -> coalesces into 1 contiguous extent!
    after_left = apply_slice_move_to_extents(after_mid, 0, 20, 4980)
    after_all = apply_slice_move_to_extents(after_left, 50, 50, 5030)
    assert [(e.vcn, e.lcn, e.length) for e in after_all] == [(0, 4980, 100)]


def test_simulated_move_file_vcn_slice_and_conservation() -> None:
    backend = SimulatedHddBackend()
    vinfo = backend.scan()
    initial_alloc = int(
        np.count_nonzero(_unpack_bitmap_array(backend.get_bitmap_bytes(), vinfo.total_clusters))
    )

    f = next(
        x for x in backend.files if not x.is_locked and not x.is_system and x.cluster_count >= 200
    )
    # Find a free gap of 100 clusters
    bm = _unpack_bitmap_array(backend.get_bitmap_bytes(), vinfo.total_clusters)
    free_lcn = next(i for i in range(0, vinfo.total_clusters - 100, 50) if np.sum(bm[i : i + 100]) == 0)

    ok, err = backend.move_file_vcn_slice(f, 0, 100, free_lcn)
    assert ok is True
    assert err is None
    assert extract_vcn_slice_lcns(f.extents, 0, 100) == [(free_lcn, 100)]

    final_alloc = int(
        np.count_nonzero(_unpack_bitmap_array(backend.get_bitmap_bytes(), vinfo.total_clusters))
    )
    assert final_alloc == initial_alloc


def test_sliding_window_placer_packs_large_set_contiguously() -> None:
    backend = SimulatedHddBackend()
    vinfo = backend.scan()
    initial_alloc = int(
        np.count_nonzero(_unpack_bitmap_array(backend.get_bitmap_bytes(), vinfo.total_clusters))
    )

    # Pick 3 large movable files (e.g., GAME_ARCHIVE / VIDEO_MEDIA)
    large_set = sorted(
        [f for f in backend.files if f.group in (FileGroup.GAME_ARCHIVE, FileGroup.VIDEO_MEDIA) and not f.is_locked],
        key=lambda x: -x.cluster_count,
    )[:3]
    assert len(large_set) == 3

    # Place them into an occupied region starting at LCN 5000 with small slice_clusters_override=256
    placer = SlidingWindowPlacer(backend)
    events = []
    report = placer.place_set_contiguously(
        label="Dev Set (3 dosya)",
        files_to_place=large_set,
        target_lcn=5000,
        target_row=0,
        target_col=0,
        progress_cb=lambda p: events.append(p),
        slice_clusters_override=256,
    )

    assert len(report.placed_files) == 3
    assert len(events) > 0
    # Each file should now be 1 contiguous extent!
    for f in large_set:
        assert f.fragment_count == 1

    # Verify back-to-back or near-contiguous placement and improved speed
    assert report.speed_estimate is not None
    assert report.speed_estimate.estimated_mb_s > 150.0

    # Strict cluster conservation
    final_alloc = int(
        np.count_nonzero(_unpack_bitmap_array(backend.get_bitmap_bytes(), vinfo.total_clusters))
    )
    assert final_alloc == initial_alloc


def test_sliding_window_cancel_preserves_clusters() -> None:
    backend = SimulatedHddBackend()
    vinfo = backend.scan()
    initial_alloc = int(
        np.count_nonzero(_unpack_bitmap_array(backend.get_bitmap_bytes(), vinfo.total_clusters))
    )

    large_set = [f for f in backend.files if not f.is_locked and not f.is_system and f.cluster_count >= 500][:3]
    cancel_ev = threading.Event()
    calls = 0

    def on_prog(p) -> None:
        nonlocal calls
        calls += 1
        if calls >= 2:
            cancel_ev.set()

    SlidingWindowPlacer(backend).place_set_contiguously(
        label="Cancel Test",
        files_to_place=large_set,
        target_lcn=2000,
        progress_cb=on_prog,
        cancel_event=cancel_ev,
        slice_clusters_override=128,
    )
    final_alloc = int(
        np.count_nonzero(_unpack_bitmap_array(backend.get_bitmap_bytes(), vinfo.total_clusters))
    )
    assert final_alloc == initial_alloc
