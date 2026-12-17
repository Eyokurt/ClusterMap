"""Tests for FreeSpaceIndex, packed-byte watcher diff, popcount projection, and incremental moves."""

from __future__ import annotations

import numpy as np

from clustermap.defrag_engine import (
    DefragExecutor,
    FreeSpaceIndex,
    _unpack_bitmap_array,
    diff_bitmap_bytes,
)
from clustermap.disk_backend import SimulatedHddBackend
from clustermap.map_projection import DiskMapGrid
from clustermap.models import Extent, FileEntry, FileGroup


def test_free_space_index_operations() -> None:
    bits = np.zeros(256, dtype=np.uint8)
    bits[0:32] = 1
    bits[100:120] = 1
    raw = np.packbits(bits, bitorder="little").tobytes()

    idx = FreeSpaceIndex.from_bitmap_bytes(raw, 256)
    assert idx.intervals == [[32, 100], [120, 256]]

    # Find nearest gap avoiding forbidden range
    gap = idx.find_nearest_gap(20, preferred_lcn=40, forbidden_range=(32, 90))
    assert gap == 120

    # Allocate and split [120, 256) -> [120, 140), [160, 256)
    idx.mark_allocated(140, 20)
    assert idx.intervals == [[32, 100], [120, 140], [160, 256]]

    # Free and coalesce back
    idx.mark_free(140, 20)
    assert idx.intervals == [[32, 100], [120, 256]]


def test_diff_bitmap_bytes_exactness() -> None:
    total = 2048
    rng = np.random.default_rng(11)
    b1 = rng.integers(0, 2, size=total, dtype=np.uint8)
    b2 = b1.copy()
    # Flip specific bits
    b2[10:25] = 1
    b1[10:25] = 0
    b2[500:512] = 0
    b1[500:512] = 1

    r1 = np.packbits(b1, bitorder="little").tobytes()
    r2 = np.packbits(b2, bitorder="little").tobytes()

    added_s, freed_s, tot_add, tot_free = diff_bitmap_bytes(r1, r2, total)
    assert tot_add == 15
    assert tot_free == 12
    assert set(added_s.tolist()) == set(range(10, 25))
    assert set(freed_s.tolist()) == set(range(500, 512))


def test_popcount_projection_non_multiple_of_8() -> None:
    total_clusters = 300_000
    rng = np.random.default_rng(99)
    raw = rng.integers(0, 256, size=(total_clusters + 7) // 8, dtype=np.uint8).tobytes()

    grid = DiskMapGrid(total_clusters=total_clusters, cols=128)
    assert grid.clusters_per_cell % 8 != 0
    assert grid.clusters_per_cell >= 16
    grid.update_from_bitmap(raw)

    # Verify mean occupancy across all cells matches unpacked bitmap mean closely
    unpacked_mean = float(
        np.unpackbits(np.frombuffer(raw, dtype=np.uint8), bitorder="little")[:total_clusters].mean()
    )
    grid_mean = float(grid.cell_occupancy.mean())
    assert abs(grid_mean - unpacked_mean) < 0.02


def test_incremental_update_moved_file() -> None:
    grid = DiskMapGrid(total_clusters=262_144, cols=128)
    f = FileEntry(
        file_id=7,
        path="D:\\demo.bin",
        name="demo.bin",
        size_bytes=64 * 65536,
        cluster_count=64,
        extents=[Extent(0, 1000, 32), Extent(32, 20000, 32)],
        group=FileGroup.GAME_ARCHIVE,
    )
    grid.project_files([f])
    old_c1 = grid.lcn_to_cell(1000)
    old_c2 = grid.lcn_to_cell(20000)
    assert grid.cell_file_id[old_c1] == 7
    assert grid.cell_file_id[old_c2] == 7

    old_exts = list(f.extents)
    f.extents = [Extent(0, 50000, 64)]
    grid.update_moved_file(f, old_exts)

    new_c = grid.lcn_to_cell(50000)
    assert grid.cell_file_id[old_c1] == -1
    assert grid.cell_file_id[old_c2] == -1
    assert grid.cell_file_id[new_c] == 7


def test_defrag_executor_emits_moved_file_and_old_extents() -> None:
    backend = SimulatedHddBackend()
    backend.scan()
    events = []
    executor = DefragExecutor(backend)
    moved, _ = executor.run(progress_cb=lambda p: events.append(p))
    assert moved > 0
    moved_events = [e for e in events if e.moved_file is not None]
    assert len(moved_events) == moved
    assert all(e.old_extents for e in moved_events)
