"""Optimizer efficiency: index bookkeeping, stable re-runs, chunked evacuation, handle reuse."""

from __future__ import annotations

import random

import numpy as np
import pytest

from clustermap import defrag_engine as de
from clustermap import win32_api
from clustermap.defrag_engine import (
    ExtentIndex,
    FreeSpaceIndex,
    SmartThreePhaseOptimizer,
    ZoneOptimizerExecutor,
    _apply_extent_change,
)
from clustermap.disk_backend import DryRunBackend, SimulatedHddBackend, WindowsNtfsBackend
from clustermap.map_projection import DiskMapGrid
from clustermap.models import Extent, FileEntry, FileGroup, VolumeInfo


# ---------------------------------------------------------------- helpers


def _free_runs(used: np.ndarray, start: int = 0, end: int | None = None) -> list[tuple[int, int]]:
    end = len(used) if end is None else end
    runs: list[tuple[int, int]] = []
    s = None
    for c in range(start, end):
        if not used[c] and s is None:
            s = c
        elif used[c] and s is not None:
            runs.append((s, c))
            s = None
    if s is not None:
        runs.append((s, end))
    return runs


def _bitmap_bytes(used: np.ndarray) -> bytes:
    return np.packbits(used.astype(np.uint8), bitorder="little").tobytes()


def _layout(backend) -> dict[int, tuple[tuple[int, int], ...]]:
    return {f.file_id: tuple((e.lcn, e.length) for e in f.extents) for f in backend.files}


def _run(mode: str, backend, cpr: int) -> list:
    if mode == "zone":
        _, errors = ZoneOptimizerExecutor(backend).run(clusters_per_row=cpr, log_enabled=False)
    else:
        _, errors = SmartThreePhaseOptimizer(backend).run(
            clusters_per_row=cpr, slice_clusters_override=256, log_enabled=False
        )
    return errors


def _optimized_sim(mode: str) -> tuple[DryRunBackend, int]:
    sim = SimulatedHddBackend()
    vinfo = sim.scan()
    grid = DiskMapGrid(total_clusters=vinfo.total_clusters, cols=128)
    cpr = grid.cols * grid.clusters_per_cell
    dry = DryRunBackend(vinfo, sim.files, sim.get_bitmap_bytes())
    _run(mode, dry, cpr)
    return dry, cpr


# ---------------------------------------------------------------- index bookkeeping


def test_free_space_index_block_metadata_matches_brute_force(monkeypatch) -> None:
    monkeypatch.setattr(FreeSpaceIndex, "_BLOCK_SIZE", 4)
    monkeypatch.setattr(FreeSpaceIndex, "_SPLIT_THRESHOLD", 8)
    rng = random.Random(3)
    total = 3000
    used = np.zeros(total, dtype=bool)
    for _ in range(120):
        s = rng.randrange(total)
        used[s : s + rng.randint(1, 40)] = True
    idx = FreeSpaceIndex.from_bitmap_bytes(_bitmap_bytes(used), total)

    for step in range(1500):
        s = rng.randrange(total)
        e = min(total, s + rng.randint(1, 120))
        if rng.random() < 0.5:
            for fs, fe in _free_runs(used, s, e):
                idx.mark_allocated(fs, fe - fs)
                used[fs:fe] = True
        else:
            for us, ue in _free_runs(~used, s, e):
                idx.mark_free(us, ue - us)
                used[us:ue] = False

        expected = _free_runs(used)
        assert [tuple(iv) for iv in idx.intervals] == expected, step
        for b, blk in enumerate(idx._blocks):
            assert blk, step
            assert idx._block_mins[b] == blk[0][0], step
            assert idx._block_max_end[b] == blk[-1][1], step
            assert idx._block_max_len[b] == max(iv[1] - iv[0] for iv in blk), step
        assert idx.max_gap_length == max((fe - fs for fs, fe in expected), default=0)
        qs = rng.randrange(total)
        qe = min(total, qs + rng.randint(1, 300))
        assert idx.free_intervals_in(qs, qe) == _free_runs(used, qs, qe)


def test_extent_index_diff_updates_match_brute_force(monkeypatch) -> None:
    monkeypatch.setattr(ExtentIndex, "_BLOCK_SIZE", 4)
    monkeypatch.setattr(ExtentIndex, "_SPLIT_THRESHOLD", 8)
    monkeypatch.setattr(ExtentIndex, "_LARGE_EXTENT_LEN", 48)
    rng = random.Random(11)
    total = 6000
    used = np.zeros(total, dtype=bool)
    files: list[FileEntry] = []
    for fid in range(80):
        n = rng.randint(1, 3)
        exts: list[Extent] = []
        vcn = 0
        for _ in range(n):
            ln = rng.choice([rng.randint(1, 20), rng.randint(40, 90)])
            runs = [r for r in _free_runs(used) if r[1] - r[0] >= ln]
            s = rng.choice(runs)[0]
            used[s : s + ln] = True
            exts.append(Extent(vcn, s, ln))
            vcn += ln
        files.append(FileEntry(fid, f"X:\\f{fid}", f"f{fid}", vcn * 4096, vcn, exts, FileGroup.OTHER))
    free_idx = FreeSpaceIndex.from_bitmap_bytes(_bitmap_bytes(used), total)
    ext_idx = ExtentIndex(files)

    for step in range(600):
        f = rng.choice(files)
        old = [Extent(e.vcn, e.lcn, e.length) for e in f.extents]
        # move one piece (or the whole file) somewhere free, like a slice or whole-file move
        piece = rng.randrange(len(f.extents))
        p = f.extents[piece]
        runs = [r for r in _free_runs(used) if r[1] - r[0] >= p.length]
        if not runs:
            continue
        dst = rng.choice(runs)[0]
        used[p.lcn : p.lcn + p.length] = False
        used[dst : dst + p.length] = True
        f.extents = sorted(
            [e for i, e in enumerate(f.extents) if i != piece] + [Extent(p.vcn, dst, p.length)],
            key=lambda e: e.vcn,
        )
        _apply_extent_change(free_idx, ext_idx, f, old, None)

        for _ in range(3):
            ws = rng.randrange(total)
            we = min(total, ws + rng.randint(1, 400))
            got = {g.file_id for g in ext_idx.find_overlapping(ws, we)}
            want = {
                g.file_id
                for g in files
                if any(e.lcn < we and e.lcn + e.length > ws for e in g.extents)
            }
            assert got == want, step


# ---------------------------------------------------------------- stable re-runs


@pytest.mark.parametrize("mode", ["zone", "3p"])
def test_rerun_on_optimized_layout_moves_nothing(mode: str) -> None:
    dry, cpr = _optimized_sim(mode)
    before = _layout(dry)
    errors = _run(mode, dry, cpr)
    assert _layout(dry) == before
    assert not errors


@pytest.mark.parametrize("mode", ["zone", "3p"])
def test_deleting_a_front_file_does_not_repack_everything(mode: str) -> None:
    dry, cpr = _optimized_sim(mode)
    vinfo = dry.volume_info
    movable = sorted(
        (f for f in dry.files if not f.is_locked and not f.is_system and f.extents),
        key=lambda f: f.start_lcn,
    )
    front = movable[: len(movable) // 4]
    victim = max(front, key=lambda f: f.cluster_count)

    used = np.unpackbits(
        np.frombuffer(dry.get_bitmap_bytes(), dtype=np.uint8), bitorder="little"
    )[: vinfo.total_clusters].astype(bool)
    for e in victim.extents:
        used[e.lcn : e.lcn + e.length] = False
    after = DryRunBackend(vinfo, [f for f in dry.files if f.file_id != victim.file_id], _bitmap_bytes(used))

    before = _layout(after)
    _run(mode, after, cpr)
    sizes = {f.file_id: f.cluster_count for f in after.files}
    moved_cl = sum(sizes[fid] for fid, lay in _layout(after).items() if lay != before[fid])
    # Closing the gap the old way rewrote every file behind it; now the gap stays, and at
    # most about its size is backfilled from the end of the order
    behind_cl = sum(f.cluster_count for f in movable if f.start_lcn > victim.start_lcn)
    assert moved_cl <= max(64, 2 * victim.cluster_count), (moved_cl, victim.cluster_count)
    assert moved_cl * 4 < behind_cl

    settled = _layout(after)
    _run(mode, after, cpr)
    assert _layout(after) == settled


# ---------------------------------------------------------------- zone: big occupant, no gap fits it


def test_zone_evacuates_big_occupant_in_chunks_when_no_single_gap_fits() -> None:
    total = 12_000
    vinfo = VolumeInfo(
        drive_letter="X:",
        label="T",
        filesystem="NTFS",
        total_bytes=total * 4096,
        free_bytes=total * 4096,
        bytes_per_cluster=4096,
        total_clusters=total,
    )
    video = FileEntry(1, "X:\\v\\movie.mkv", "movie.mkv", 3000 * 4096, 3000,
                      [Extent(0, 0, 3000)], FileGroup.VIDEO_MEDIA)
    exe = FileEntry(2, "X:\\app\\tool.exe", "tool.exe", 100 * 4096, 100,
                    [Extent(0, 5000, 100)], FileGroup.EXECUTABLE)
    files = [video, exe]
    used = np.zeros(total, dtype=bool)
    used[0:3000] = True
    used[5000:5100] = True
    # Locked files cut the free space into pieces smaller than the video
    for i, s in enumerate((3000, 4400, 5800, 7200, 8600, 10000, 11400)):
        files.append(FileEntry(10 + i, f"X:\\sys\\l{i}.sys", f"l{i}.sys", 100 * 4096, 100,
                               [Extent(0, s, 100)], FileGroup.EXECUTABLE, is_locked=True))
        used[s : s + 100] = True
    dry = DryRunBackend(vinfo, files, _bitmap_bytes(used))

    _, errors = ZoneOptimizerExecutor(dry).run(clusters_per_row=0, log_enabled=False)

    by_id = {f.file_id: f for f in dry.files}
    assert [(e.lcn, e.length) for e in by_id[2].extents] == [(0, 100)]
    assert not [e for e in errors if e.reason_code == "TAHLIYE_ALAN_YOK"]
    assert sum(e.length for e in by_id[1].extents) == 3000
    final = np.zeros(total, dtype=int)
    for f in dry.files:
        for e in f.extents:
            final[e.lcn : e.lcn + e.length] += 1
    assert final.max() == 1


# ---------------------------------------------------------------- real backend: one handle per move


def test_real_backend_opens_each_file_once_per_move(monkeypatch) -> None:
    opened: list[str] = []
    closed: list[int] = []
    move_handles: list[int | None] = []
    query_handles: list[int | None] = []

    def fake_open(path: str):
        opened.append(path)
        return (1000 + len(opened), 0)

    def fake_move(vol, path, starting_vcn, target_lcn, cluster_count, file_handle=None):
        move_handles.append(file_handle)
        return (True, 0)

    def fake_query(path, file_handle=None):
        query_handles.append(file_handle)
        return ([Extent(0, 50_000, 40_000)], None)

    monkeypatch.setattr(win32_api, "open_file_for_defrag", fake_open)
    monkeypatch.setattr(win32_api, "close_file_handle", lambda h: closed.append(h))
    monkeypatch.setattr(win32_api, "move_file_extents", fake_move)
    monkeypatch.setattr(win32_api, "get_file_extents", fake_query)
    monkeypatch.setattr(win32_api, "open_volume", lambda d: 7)

    backend = WindowsNtfsBackend("X:")
    backend._volume_info = VolumeInfo("X:", "T", "NTFS", 1 << 40, 1 << 39, 4096, 1 << 28, is_ssd=True)
    # 40,000 clusters of 4 KB = 156 MB: three 64 MB FSCTL_MOVE_FILE chunks
    f = FileEntry(1, "X:\\big.bin", "big.bin", 40_000 * 4096, 40_000,
                  [Extent(0, 10, 40_000)], FileGroup.OTHER)

    ok, prob = backend.move_file_to_lcn(f, 50_000)
    assert ok and prob is None
    assert opened == ["X:\\big.bin"]
    assert len(move_handles) == 3 and set(move_handles) == {1001}
    assert query_handles == [1001]
    assert closed == [1001]

    ok, _ = backend.move_file_vcn_slice(f, 0, 100, 90_000)
    assert ok
    assert len(opened) == 2 and move_handles[-1] == 1002 and query_handles[-1] == 1002
    assert closed == [1001, 1002]


# ---------------------------------------------------------------- locked-overlap cache


def test_overlap_len_stays_exact_when_the_interval_list_changes_in_place() -> None:
    rng = random.Random(9)
    intervals: list[tuple[int, int]] = []
    covered = np.zeros(5000, dtype=bool)
    for _ in range(400):
        s = rng.randrange(4900)
        e = s + rng.randint(1, 60)
        de._insert_merged_interval(intervals, s, e)
        covered[s:e] = True
        for _ in range(3):
            qs = rng.randrange(5000)
            qe = qs + rng.randint(0, 400)
            assert de._overlap_len(intervals, qs, qe) == int(covered[qs:qe].sum())


# ---------------------------------------------------------------- zone: huge file between locked files


def test_zone_lays_a_huge_file_out_between_locked_files() -> None:
    total = 20_000
    bpc = 1 << 20  # 1 MB clusters: files of 256+ clusters may be split, pieces of 64+
    vinfo = VolumeInfo("X:", "T", "NTFS", total * bpc, total * bpc, bpc, total)
    used = np.zeros(total, dtype=bool)
    files: list[FileEntry] = []
    # Locked files every 500 clusters: no whole window for a 1,800-cluster file anywhere
    for i, s in enumerate(range(400, total, 500)):
        files.append(FileEntry(100 + i, f"X:\\sys\\l{i}.sys", f"l{i}.sys", 10 * bpc, 10,
                               [Extent(0, s, 10)], FileGroup.EXECUTABLE, is_locked=True))
        used[s : s + 10] = True
    big_exts = [Extent(0, 15_000, 300), Extent(300, 16_000, 300), Extent(600, 17_000, 300),
                Extent(900, 18_000, 300), Extent(1200, 18_500, 300), Extent(1500, 19_500, 300)]
    for e in big_exts:
        used[e.lcn : e.lcn + e.length] = True
    files.append(FileEntry(1, "X:\\vm\\disk.vhdx", "disk.vhdx", 1800 * bpc, 1800, big_exts,
                           FileGroup.GAME_ARCHIVE))
    files.append(FileEntry(2, "X:\\app\\tool.exe", "tool.exe", 50 * bpc, 50,
                           [Extent(0, 12_000, 50)], FileGroup.EXECUTABLE))
    used[12_000:12_050] = True
    dry = DryRunBackend(vinfo, files, _bitmap_bytes(used))

    _, errors = ZoneOptimizerExecutor(dry).run(clusters_per_row=0, log_enabled=False)
    assert not errors

    by_id = {f.file_id: f for f in dry.files}
    big = by_id[1]
    assert sum(e.length for e in big.extents) == 1800
    locked = sorted((f.extents[0].lcn, f.extents[0].lcn + 10) for f in dry.files if f.is_locked)
    span = de._ordered_span(big, locked)
    assert span is not None  # forward pieces with nothing but locked files between them
    assert span[0] < 500  # packed right behind the executable, not skipped to the far end
    final = np.zeros(total, dtype=int)
    for f in dry.files:
        for e in f.extents:
            final[e.lcn : e.lcn + e.length] += 1
    assert final.max() == 1

    before = _layout(dry)
    ZoneOptimizerExecutor(dry).run(clusters_per_row=0, log_enabled=False)
    assert _layout(dry) == before


# ---------------------------------------------------------------- 3-phase: an already laid out big folder


def _gta_like_disk(stray: int, lead: int) -> tuple[DryRunBackend, set[int]]:
    """A big folder already laid out in order: 64-slice pieces, `stray` clusters of tiny
    files between pieces, the first piece `lead` clusters after LCN 0."""
    total = 60_000
    vinfo = VolumeInfo("X:", "T", "NTFS", total * 4096, total * 4096, 4096, total)
    used = np.zeros(total, dtype=bool)
    files: list[FileEntry] = []
    big_ids: set[int] = set()
    pos = lead
    fid = 1
    tiny_id = 1000
    for name, size in (("fg-01.bin", 6000), ("fg-02.bin", 4000), ("fg-03.bin", 2000)):
        exts = []
        vcn = 0
        while vcn < size:
            n = min(500, size - vcn)
            exts.append(Extent(vcn, pos, n))
            used[pos : pos + n] = True
            pos += n
            vcn += n
            if stray:
                files.append(FileEntry(tiny_id, f"X:\\Other\\t{tiny_id}.txt", f"t{tiny_id}.txt",
                                       stray * 4096, stray, [Extent(0, pos, stray)], FileGroup.OTHER))
                used[pos : pos + stray] = True
                pos += stray
                tiny_id += 1
        files.append(FileEntry(fid, f"X:\\GTA6\\{name}", name, size * 4096, size, exts,
                               FileGroup.GAME_ARCHIVE))
        big_ids.add(fid)
        fid += 1
    return DryRunBackend(vinfo, files, _bitmap_bytes(used)), big_ids


@pytest.mark.parametrize("stray,lead", [(0, 0), (3, 0), (3, 40), (0, 40)])
def test_three_phase_leaves_an_ordered_big_folder_alone(stray: int, lead: int) -> None:
    dry, big_ids = _gta_like_disk(stray, lead)
    before = {f.file_id: _layout(dry)[f.file_id] for f in dry.files if f.file_id in big_ids}
    SmartThreePhaseOptimizer(dry).run(clusters_per_row=0, slice_clusters_override=64, log_enabled=False)
    after = _layout(dry)
    assert {fid: after[fid] for fid in big_ids} == before
