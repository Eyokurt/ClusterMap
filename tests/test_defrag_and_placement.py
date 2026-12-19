"""Verify SimulatedHddBackend, Smart Evacuate & Place, DefragExecutor, and bitmap diff."""

import numpy as np

from clustermap.defrag_engine import DefragExecutor, PlacementPlanner, _unpack_bitmap_array
from clustermap.disk_backend import SimulatedHddBackend
from clustermap.models import MoveMode


def test_simulated_scan_and_smart_evacuate_placement() -> None:
    backend = SimulatedHddBackend()
    vinfo = backend.scan()
    assert vinfo.total_clusters == 262_144
    assert len(backend.files) > 300
    assert any(f.is_fragmented for f in backend.files)
    assert len(backend.problematic_files) >= 3

    initial_allocated = int(np.count_nonzero(_unpack_bitmap_array(backend.get_bitmap_bytes(), vinfo.total_clusters)))

    # Pick a fragmented movable file and place it into an occupied outer-zone LCN
    movable_frags = [f for f in backend.files if f.is_fragmented and not f.is_locked and not f.is_system]
    assert len(movable_frags) > 0
    target_file = movable_frags[0]

    # Find an occupied LCN that is NOT locked (e.g., where another movable file lives)
    other_movable = next(
        f for f in backend.files
        if f.file_id != target_file.file_id and not f.is_locked and not f.is_system and f.start_lcn > 0
    )
    desired_lcn = other_movable.start_lcn

    planner = PlacementPlanner(backend)
    report = planner.place_files_at_lcn(
        label=target_file.name,
        files_to_place=[target_file],
        target_lcn=desired_lcn,
        target_row=2,
        target_col=10,
        mode=MoveMode.EVACUATE_AND_PLACE,
    )

    assert len(report.placed_files) == 1
    assert target_file.fragment_count == 1
    assert target_file.start_lcn == desired_lcn
    assert report.speed_estimate is not None
    assert report.speed_estimate.estimated_mb_s > 0.0

    # Verify zero cluster leaks or collisions
    final_allocated = int(np.count_nonzero(_unpack_bitmap_array(backend.get_bitmap_bytes(), vinfo.total_clusters)))
    assert final_allocated == initial_allocated


def test_locked_file_obstacle_is_skipped_safely() -> None:
    backend = SimulatedHddBackend()
    backend.scan()
    locked = next(f for f in backend.files if f.is_locked)
    movable = next(f for f in backend.files if not f.is_locked and not f.is_system)

    planner = PlacementPlanner(backend)
    report = planner.place_files_at_lcn(
        label=movable.name,
        files_to_place=[movable],
        target_lcn=locked.start_lcn,
        target_row=0,
        target_col=0,
        mode=MoveMode.EVACUATE_AND_PLACE,
    )
    assert len(report.placed_files) == 1
    # Must not overwrite locked file's LCN
    assert movable.start_lcn != locked.start_lcn
    assert any(e.reason_code == "KILITLI_ENGEL_ATLANDI" for e in report.errors)


def test_defrag_executor_and_live_tick_diff() -> None:
    backend = SimulatedHddBackend()
    vinfo = backend.scan()
    before_frags = sum(1 for f in backend.files if f.is_fragmented and not f.is_locked and not f.is_system)
    assert before_frags > 10

    bm_before = _unpack_bitmap_array(backend.get_bitmap_bytes(), vinfo.total_clusters)
    ticked = backend.simulate_background_defrag_tick()
    assert ticked is not None
    bm_after = _unpack_bitmap_array(backend.get_bitmap_bytes(), vinfo.total_clusters)
    assert not np.array_equal(bm_before, bm_after)

    progress_events = []
    executor = DefragExecutor(backend)
    moved, _errs = executor.run(progress_cb=lambda p: progress_events.append(p))
    assert moved > 0
    assert len(progress_events) > 0
    after_frags = sum(1 for f in backend.files if f.is_fragmented and not f.is_locked and not f.is_system)
    assert after_frags < before_frags


def test_simulated_scan_with_progress_callback_does_not_deadlock() -> None:
    """The UI scans with a progress callback that reads the bitmap mid-scan."""
    import threading

    backend = SimulatedHddBackend()
    calls: list[int] = []
    done = threading.Event()

    def run() -> None:
        backend.scan(progress_cb=lambda cur, tot, path, vi, bm: calls.append(len(bm) if bm is not None else 0))
        done.set()

    threading.Thread(target=run, daemon=True).start()
    assert done.wait(10), "simulated scan hung while reporting progress"
    assert calls and all(n > 0 for n in calls)
