"""Placement planner, transparent defragmenter, live bitmap watcher, and Qt workers."""

from __future__ import annotations

from bisect import bisect_left
from collections import Counter
from dataclasses import replace
import ntpath
import threading
import time
from typing import Callable

import numpy as np
from PySide6.QtCore import QThread, Signal

from clustermap import win32_api
from clustermap.disk_backend import DiskBackend, DryRunBackend, SimulatedHddBackend
from clustermap.map_projection import DiskMapGrid
from clustermap.session_log import get_session_logger
from clustermap.models import (
    OPTIMAL_ZONE_ORDER,
    DefragMode,
    DefragProgress,
    Extent,
    FileEntry,
    FileGroup,
    MoveMode,
    MoveOperationReport,
    OptimizationPreviewResult,
    ProblematicFile,
    VolumeInfo,
    extract_vcn_slice_lcns,
    get_allocated_vcn_spans,
    get_overlapping_vcn_slices,
    get_top_level_folder,
    is_recycle_bin_path,
)
from clustermap.speed_model import HddSpeedModel


def _unpack_bitmap_array(bitmap_bytes: bytes, total_clusters: int) -> np.ndarray:
    """Convert raw NTFS volume bitmap bytes into a uint8 array of length total_clusters."""
    raw = np.frombuffer(bitmap_bytes, dtype=np.uint8)
    bits = np.unpackbits(raw, bitorder="little")[:total_clusters]
    if len(bits) < total_clusters:
        out = np.zeros(total_clusters, dtype=np.uint8)
        out[: len(bits)] = bits
        return out
    return bits.copy()


def _subtract_intervals(
    base: list[tuple[int, int]], sub: list[tuple[int, int]]
) -> list[tuple[int, int]]:
    """Return sorted intervals in `base` not covered by `sub` in O(B + S) time."""
    if not base:
        return []
    if not sub:
        return list(base)
    out: list[tuple[int, int]] = []
    j = 0
    n_sub = len(sub)
    for bs, be in base:
        if be <= bs:
            continue
        cur = bs
        while j < n_sub and sub[j][1] <= cur:
            j += 1
        k = j
        while k < n_sub and sub[k][0] < be:
            ss, se = sub[k]
            if ss > cur:
                out.append((cur, min(be, ss)))
            cur = max(cur, se)
            if cur >= be:
                break
            k += 1
        if cur < be:
            out.append((cur, be))
    return out


def _is_target_collision_error(err: int) -> bool:
    """Return True if Win32 error indicates target LCN collision/reservation rather than file lock."""
    return err in (87, 112, 183)


def _find_next_obstacle_free_span(
    obstacles: list[tuple[int, int]],
    cursor: int,
    min_len: int,
    max_len: int,
    total_clusters: int,
) -> tuple[int, int]:
    """Find earliest gap [s, e) >= cursor free of `obstacles` with length >= min_len."""
    if min_len <= 0 or max_len < min_len or cursor >= total_clusters:
        return (-1, 0)
    pos = max(0, cursor)
    # Binary search for the first obstacle with end > pos
    lo, hi = 0, len(obstacles)
    while lo < hi:
        mid = (lo + hi) // 2
        if obstacles[mid][1] <= pos:
            lo = mid + 1
        else:
            hi = mid

    for idx in range(lo, len(obstacles)):
        os_s, os_e = obstacles[idx]
        if os_s > pos:
            avail = min(total_clusters, os_s) - pos
            if avail >= min_len:
                return (pos, min(max_len, avail))
        pos = max(pos, os_e)
        if pos >= total_clusters:
            return (-1, 0)
    avail = total_clusters - pos
    if avail >= min_len:
        return (pos, min(max_len, avail))
    return (-1, 0)


def _merge_intervals(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Sort and merge overlapping or adjacent [start, end) intervals."""
    if not intervals:
        return []
    sorted_iv = sorted(intervals)
    merged: list[tuple[int, int]] = [sorted_iv[0]]
    for s, e in sorted_iv[1:]:
        prev_s, prev_e = merged[-1]
        if s <= prev_e:
            merged[-1] = (prev_s, max(prev_e, e))
        else:
            merged.append((s, e))
    return merged


def _insert_merged_interval(intervals: list[tuple[int, int]], start: int, end: int) -> None:
    """Insert [start, end) into a sorted, disjoint interval list and coalesce in O(log N)."""
    if end <= start:
        return
    idx = bisect_left(intervals, (start, end))
    if idx > 0 and intervals[idx - 1][1] >= start:
        idx -= 1
        intervals[idx] = (intervals[idx][0], max(intervals[idx][1], end))
    else:
        intervals.insert(idx, (start, end))
    while idx + 1 < len(intervals) and intervals[idx][1] >= intervals[idx + 1][0]:
        intervals[idx] = (intervals[idx][0], max(intervals[idx][1], intervals[idx + 1][1]))
        intervals.pop(idx + 1)


class FreeSpaceIndex:
    """Chunked 2-level interval index of contiguous free cluster runs [start, end)."""

    _BLOCK_SIZE = 512
    _SPLIT_THRESHOLD = 1024

    def __init__(self, intervals: list[list[int]], total_clusters: int) -> None:
        self.total_clusters = total_clusters
        self._blocks: list[list[list[int]]] = []
        self._block_starts: list[list[int]] = []
        self._block_mins: list[int] = []
        self._block_max_end: list[int] = []
        self._block_max_len: list[int] = []
        self._count: int = len(intervals)

        for i in range(0, len(intervals), self._BLOCK_SIZE):
            blk = intervals[i : i + self._BLOCK_SIZE]
            self._blocks.append(blk)
            self._block_starts.append([iv[0] for iv in blk])
            self._block_mins.append(blk[0][0])
            self._block_max_end.append(blk[-1][1])
            self._block_max_len.append(max(iv[1] - iv[0] for iv in blk))

    @property
    def intervals(self) -> list[list[int]]:
        """Flattened list of all free intervals (for compatibility/inspection)."""
        return [iv for blk in self._blocks for iv in blk]

    @property
    def interval_count(self) -> int:
        return self._count

    @property
    def max_gap_length(self) -> int:
        return max(self._block_max_len, default=0)

    def _sync_block(self, b: int) -> None:
        blk = self._blocks[b]
        if not blk:
            self._blocks.pop(b)
            self._block_starts.pop(b)
            self._block_mins.pop(b)
            self._block_max_end.pop(b)
            self._block_max_len.pop(b)
            return
        self._block_mins[b] = self._block_starts[b][0]
        self._block_max_end[b] = blk[-1][1]
        self._block_max_len[b] = max(iv[1] - iv[0] for iv in blk)

    def _maybe_split(self, b: int) -> None:
        blk = self._blocks[b]
        if len(blk) < self._SPLIT_THRESHOLD:
            return
        mid = len(blk) // 2
        r_blk = blk[mid:]
        r_starts = self._block_starts[b][mid:]
        self._blocks[b] = blk[:mid]
        self._block_starts[b] = self._block_starts[b][:mid]
        self._blocks.insert(b + 1, r_blk)
        self._block_starts.insert(b + 1, r_starts)
        self._block_mins.insert(b + 1, r_starts[0])
        self._block_max_end.insert(b + 1, r_blk[-1][1])
        self._block_max_len.insert(b + 1, max(iv[1] - iv[0] for iv in r_blk))
        self._sync_block(b)

    @classmethod
    def from_bitmap_bytes(cls, bitmap_bytes: bytes, total_clusters: int) -> FreeSpaceIndex:
        """Build FreeSpaceIndex in bounded 4 MB chunks without full-disk bit unpacking."""
        if total_clusters <= 0 or not bitmap_bytes:
            return cls([], total_clusters)

        raw = np.frombuffer(bitmap_bytes, dtype=np.uint8)
        chunk_bytes = 4 * 1024 * 1024  # 4 MB packed = 32M clusters per chunk
        intervals: list[list[int]] = []
        cluster_offset = 0

        for pos in range(0, len(raw), chunk_bytes):
            if cluster_offset >= total_clusters:
                break
            chunk = raw[pos : pos + chunk_bytes]
            bits = np.unpackbits(chunk, bitorder="little")
            remaining = total_clusters - cluster_offset
            if len(bits) > remaining:
                bits = bits[:remaining]

            free_mask = bits == 0
            padded = np.concatenate(([False], free_mask, [False]))
            diffs = np.diff(padded.astype(np.int8))
            starts = np.where(diffs == 1)[0]
            ends = np.where(diffs == -1)[0]

            for s_idx, e_idx in zip(starts, ends):
                s = cluster_offset + int(s_idx)
                e = cluster_offset + int(e_idx)
                if intervals and intervals[-1][1] == s:
                    intervals[-1][1] = e
                else:
                    intervals.append([s, e])

            cluster_offset += len(bits)

        return cls(intervals, total_clusters)

    def find_nearest_gap(
        self,
        length: int,
        preferred_lcn: int,
        forbidden_range: tuple[int, int] | None = None,
    ) -> int:
        """Find contiguous free gap of `length` clusters closest to `preferred_lcn`."""
        if length <= 0 or not self._blocks:
            return -1

        n_blocks = len(self._blocks)
        b_idx = bisect_left(self._block_mins, preferred_lcn)
        left_b = b_idx - 1
        right_b = b_idx
        best_lcn = -1
        best_dist = 10**18
        has_forb = forbidden_range is not None
        f_start, f_end = forbidden_range if forbidden_range is not None else (-1, -1)

        def _check_interval(s: int, e: int) -> None:
            nonlocal best_lcn, best_dist
            if (e - s) < length:
                return
            if has_forb:
                candidates: list[int] = []
                left_end = min(e, f_start)
                if left_end - s >= length:
                    max_cand = left_end - length
                    candidates.append(max(s, min(preferred_lcn, max_cand)))
                right_start = max(s, f_end)
                if e - right_start >= length:
                    min_cand = right_start
                    max_cand = e - length
                    candidates.append(max(min_cand, min(preferred_lcn, max_cand)))
            else:
                max_cand = e - length
                candidates = [max(s, min(preferred_lcn, max_cand))]

            for cand in candidates:
                dist = abs(cand - preferred_lcn)
                if dist < best_dist or (dist == best_dist and (best_lcn < 0 or cand < best_lcn)):
                    best_dist = dist
                    best_lcn = cand

        def _scan_block_outward(b: int) -> None:
            blk = self._blocks[b]
            starts = self._block_starts[b]
            idx = bisect_left(starts, preferred_lcn)
            li = idx - 1
            ri = idx
            nb = len(blk)
            while li >= 0 or ri < nb:
                if li >= 0:
                    ls, le = blk[li]
                    if best_dist < 10**18 and (le - length) <= (preferred_lcn - best_dist):
                        li = -1
                    else:
                        _check_interval(ls, le)
                        if best_dist == 0:
                            return
                        li -= 1
                if ri < nb:
                    rs, re = blk[ri]
                    if best_dist < 10**18 and (rs - preferred_lcn) > best_dist:
                        ri = nb
                    else:
                        _check_interval(rs, re)
                        if best_dist == 0:
                            return
                        ri += 1

        while left_b >= 0 or right_b < n_blocks:
            if left_b >= 0:
                if best_dist < 10**18 and (self._block_max_end[left_b] - length) <= (preferred_lcn - best_dist):
                    left_b = -1
                elif has_forb and f_start <= 0 and self._block_max_end[left_b] <= f_end:
                    left_b = -1
                else:
                    if self._block_max_len[left_b] >= length and not (
                        has_forb and self._block_mins[left_b] >= f_start and self._block_max_end[left_b] <= f_end
                    ):
                        _scan_block_outward(left_b)
                        if best_dist == 0:
                            return best_lcn
                    left_b -= 1

            if right_b < n_blocks:
                if best_dist < 10**18 and (self._block_mins[right_b] - preferred_lcn) > best_dist:
                    right_b = n_blocks
                elif has_forb and f_end >= self.total_clusters and self._block_mins[right_b] >= f_start:
                    right_b = n_blocks
                else:
                    if self._block_max_len[right_b] >= length and not (
                        has_forb and self._block_mins[right_b] >= f_start and self._block_max_end[right_b] <= f_end
                    ):
                        _scan_block_outward(right_b)
                        if best_dist == 0:
                            return best_lcn
                    right_b += 1

        return best_lcn

    def mark_allocated(self, start: int, length: int) -> None:
        """Remove [start, start + length) from free intervals."""
        if length <= 0 or not self._blocks:
            return
        end = start + length
        b = max(0, bisect_left(self._block_mins, start) - 1)
        while b < len(self._blocks):
            if self._block_mins[b] >= end:
                break
            if self._block_max_end[b] <= start:
                b += 1
                continue
            blk = self._blocks[b]
            starts = self._block_starts[b]
            idx = max(0, bisect_left(starts, start) - 1)
            modified = False
            while idx < len(blk):
                iv_s, iv_e = blk[idx]
                if iv_s >= end:
                    break
                if iv_e <= start:
                    idx += 1
                    continue
                modified = True
                if iv_s < start and iv_e > end:
                    blk[idx][1] = start
                    blk.insert(idx + 1, [end, iv_e])
                    starts.insert(idx + 1, end)
                    self._count += 1
                    break
                elif iv_s < start:
                    blk[idx][1] = start
                    idx += 1
                elif iv_e > end:
                    blk[idx][0] = end
                    starts[idx] = end
                    break
                else:
                    blk.pop(idx)
                    starts.pop(idx)
                    self._count -= 1
            if modified:
                self._sync_block(b)
                if b >= len(self._blocks):
                    break
                if not blk:
                    continue
                self._maybe_split(b)
            b += 1

    def mark_free(self, start: int, length: int) -> None:
        """Insert and coalesce [start, start + length) into free intervals."""
        if length <= 0:
            return
        end = start + length
        if not self._blocks:
            self._blocks.append([[start, end]])
            self._block_starts.append([start])
            self._block_mins.append(start)
            self._block_max_end.append(end)
            self._block_max_len.append(length)
            self._count = 1
            return

        b = bisect_left(self._block_mins, start)
        if b == len(self._blocks):
            b -= 1
        elif b > 0 and self._block_max_end[b - 1] >= start:
            b -= 1

        blk = self._blocks[b]
        starts = self._block_starts[b]
        idx = bisect_left(starts, start)

        if idx > 0 and blk[idx - 1][1] >= start:
            idx -= 1
            blk[idx][1] = max(blk[idx][1], end)
        else:
            blk.insert(idx, [start, end])
            starts.insert(idx, start)
            self._count += 1

        while idx + 1 < len(blk) and blk[idx][1] >= blk[idx + 1][0]:
            blk[idx][1] = max(blk[idx][1], blk[idx + 1][1])
            blk.pop(idx + 1)
            starts.pop(idx + 1)
            self._count -= 1

        while b + 1 < len(self._blocks) and blk[-1][1] >= self._block_mins[b + 1]:
            nblk = self._blocks[b + 1]
            nstarts = self._block_starts[b + 1]
            if blk[-1][1] >= nblk[0][0]:
                blk[-1][1] = max(blk[-1][1], nblk[0][1])
                nblk.pop(0)
                nstarts.pop(0)
                self._count -= 1
                self._sync_block(b + 1)
            else:
                break

        self._sync_block(b)
        self._maybe_split(b)

    def is_range_free(self, start: int, end: int) -> bool:
        """Return True iff [start, end) is completely contained in a single free interval."""
        if end <= start:
            return True
        if not self._blocks:
            return False
        b = bisect_left(self._block_mins, start)
        if b > 0 and self._block_max_end[b - 1] >= end:
            blk = self._blocks[b - 1]
            starts = self._block_starts[b - 1]
            idx = bisect_left(starts, start)
            if idx > 0 and blk[idx - 1][1] >= end:
                return True
            if idx < len(blk) and blk[idx][0] <= start and blk[idx][1] >= end:
                return True
        if b < len(self._blocks) and self._block_mins[b] <= start and self._block_max_end[b] >= end:
            blk = self._blocks[b]
            starts = self._block_starts[b]
            idx = bisect_left(starts, start)
            if idx > 0 and blk[idx - 1][1] >= end:
                return True
            if idx < len(blk) and blk[idx][0] <= start and blk[idx][1] >= end:
                return True
        return False

    def first_occupied_in(self, start: int, end: int) -> tuple[int, int] | None:
        """Return the first occupied [occ_s, occ_e) sub-range inside [start, end), or None."""
        if end <= start:
            return None
        if not self._blocks:
            return (start, end)
        b = max(0, bisect_left(self._block_mins, start) - 1)
        pos = start
        while b < len(self._blocks):
            if self._block_max_end[b] <= pos:
                b += 1
                continue
            if self._block_mins[b] > pos:
                return (pos, min(end, self._block_mins[b]))
            blk = self._blocks[b]
            starts = self._block_starts[b]
            idx = max(0, bisect_left(starts, pos) - 1)
            while idx < len(blk):
                iv_s, iv_e = blk[idx]
                if iv_e <= pos:
                    idx += 1
                    continue
                if iv_s > pos:
                    return (pos, min(end, iv_s))
                if iv_e >= end:
                    return None
                pos = iv_e
                idx += 1
            b += 1
        return (pos, end) if pos < end else None

    def occupied_intervals(self) -> list[tuple[int, int]]:
        """Return complement of free intervals in [0, total_clusters)."""
        if self.total_clusters <= 0:
            return []
        out: list[tuple[int, int]] = []
        cursor = 0
        for blk in self._blocks:
            for s, e in blk:
                if s > cursor:
                    out.append((cursor, min(self.total_clusters, s)))
                cursor = max(cursor, e)
                if cursor >= self.total_clusters:
                    return out
        if cursor < self.total_clusters:
            out.append((cursor, self.total_clusters))
        return out

    def find_largest_gap(
        self,
        min_len: int = 1,
        forbidden_range: tuple[int, int] | None = None,
    ) -> tuple[int, int]:
        """Return (start, length) of largest contiguous free gap >= min_len outside forbidden_range."""
        best_s = -1
        best_len = 0
        has_forb = forbidden_range is not None
        f_start, f_end = forbidden_range if forbidden_range is not None else (-1, -1)

        for b, blk in enumerate(self._blocks):
            if self._block_max_len[b] < min_len or self._block_max_len[b] <= best_len:
                continue
            if has_forb and self._block_mins[b] >= f_start and self._block_max_end[b] <= f_end:
                continue
            for s, e in blk:
                if (e - s) < min_len or (e - s) <= best_len:
                    continue
                if has_forb:
                    left_end = min(e, f_start)
                    if left_end - s >= min_len and (left_end - s) > best_len:
                        best_len = left_end - s
                        best_s = s
                    right_start = max(s, f_end)
                    if e - right_start >= min_len and (e - right_start) > best_len:
                        best_len = e - right_start
                        best_s = right_start
                else:
                    best_len = e - s
                    best_s = s
        return (best_s, best_len)


def diff_bitmap_bytes(
    prev_bytes: bytes,
    curr_bytes: bytes,
    total_clusters: int,
    max_samples: int = 4096,
) -> tuple[np.ndarray, np.ndarray, int, int]:
    """Compare two packed NTFS volume bitmaps using XOR without full-disk unpacking.

    Returns (added_sample_lcns, freed_sample_lcns, total_added_count, total_freed_count).
    """
    n_bytes = min(len(prev_bytes), len(curr_bytes), (total_clusters + 7) // 8)
    if n_bytes == 0:
        empty = np.empty(0, dtype=np.int64)
        return (empty, empty, 0, 0)

    p = np.frombuffer(prev_bytes, dtype=np.uint8, count=n_bytes)
    c = np.frombuffer(curr_bytes, dtype=np.uint8, count=n_bytes)
    xor = p ^ c
    changed_byte_idx = np.nonzero(xor)[0]
    if len(changed_byte_idx) == 0:
        empty = np.empty(0, dtype=np.int64)
        return (empty, empty, 0, 0)

    # Unpack ONLY the changed bytes!
    p_changed = p[changed_byte_idx]
    c_changed = c[changed_byte_idx]
    added_bytes = (~p_changed) & c_changed
    freed_bytes = p_changed & (~c_changed)

    added_bits = np.unpackbits(added_bytes, bitorder="little")
    freed_bits = np.unpackbits(freed_bytes, bitorder="little")

    base_lcns = (changed_byte_idx.astype(np.int64) * 8)[:, None] + np.arange(8, dtype=np.int64)[None, :]
    flat_lcns = base_lcns.ravel()
    valid = flat_lcns < total_clusters

    added_lcns = flat_lcns[(added_bits == 1) & valid]
    freed_lcns = flat_lcns[(freed_bits == 1) & valid]

    total_added = int(len(added_lcns))
    total_freed = int(len(freed_lcns))
    if total_added > max_samples:
        step = max(1, total_added // max_samples)
        added_lcns = added_lcns[::step][:max_samples]
    if total_freed > max_samples:
        step = max(1, total_freed // max_samples)
        freed_lcns = freed_lcns[::step][:max_samples]

    return (added_lcns, freed_lcns, total_added, total_freed)


def _build_locked_intervals(files: list[FileEntry]) -> list[tuple[int, int]]:
    """Build sorted, merged [start, end) intervals for all locked or system extents."""
    raw: list[tuple[int, int]] = []
    for f in files:
        if f.is_locked or f.is_system:
            for ext in f.extents:
                if ext.lcn >= 0 and ext.length > 0:
                    raw.append((ext.lcn, ext.lcn + ext.length))
    return _merge_intervals(raw)


def _reserve_mft_zone(free_idx: FreeSpaceIndex, vinfo: VolumeInfo) -> None:
    """Mark NTFS $MFT reserved zone as unavailable for normal file placement."""
    mz_s = vinfo.mft_zone_start
    mz_e = vinfo.mft_zone_end
    if 0 <= mz_s < mz_e <= vinfo.total_clusters and (mz_e - mz_s) < (vinfo.total_clusters // 2):
        free_idx.mark_allocated(mz_s, mz_e - mz_s)


def _build_immovable_intervals(
    free_idx: FreeSpaceIndex,
    files: list[FileEntry],
    vinfo: VolumeInfo,
) -> list[tuple[int, int]]:
    """Include locked/system files, unmapped occupied NTFS clusters, and $MFT zone."""
    occupied = free_idx.occupied_intervals()
    movable_raw = [
        (ext.lcn, ext.lcn + ext.length)
        for f in files
        if not f.is_locked and not f.is_system
        for ext in f.extents
        if ext.lcn >= 0 and ext.length > 0
    ]
    unmapped = _subtract_intervals(occupied, _merge_intervals(movable_raw))
    raw = _build_locked_intervals(files) + unmapped
    mz_s = vinfo.mft_zone_start
    mz_e = vinfo.mft_zone_end
    if 0 <= mz_s < mz_e <= vinfo.total_clusters and (mz_e - mz_s) < (vinfo.total_clusters // 2):
        raw.append((mz_s, mz_e))
    return _merge_intervals(raw)


def _evacuate_vcn_range_chunked(
    backend: DiskBackend,
    file_entry: FileEntry,
    start_vcn: int,
    length: int,
    free_idx: FreeSpaceIndex,
    extent_idx: "ExtentIndex",
    total_clusters: int,
    forbidden_range: tuple[int, int],
    prefer_lcn: int,
    fallback_forbidden_range: tuple[int, int] | None = None,
) -> tuple[bool, list[ProblematicFile], bool]:
    """Evacuate [start_vcn, start_vcn + length) of file_entry outside forbidden_range.

    Splits into largest available gaps when no single contiguous gap fits `length`, and
    optionally falls back to `fallback_forbidden_range` before giving up.
    Returns (all_ok, errors, disconnected).
    """
    errs: list[ProblematicFile] = []
    cur_vcn = start_vcn
    remaining = length
    while remaining > 0:
        gap = free_idx.find_nearest_gap(remaining, prefer_lcn, forbidden_range=forbidden_range)
        move_len = remaining
        if gap < 0:
            gap, gap_len = free_idx.find_largest_gap(min_len=1, forbidden_range=forbidden_range)
            if gap >= 0 and gap_len > 0:
                move_len = min(remaining, gap_len)
        if gap < 0 and fallback_forbidden_range is not None:
            gap = free_idx.find_nearest_gap(remaining, prefer_lcn, forbidden_range=fallback_forbidden_range)
            move_len = remaining
            if gap < 0:
                gap, gap_len = free_idx.find_largest_gap(min_len=1, forbidden_range=fallback_forbidden_range)
                if gap >= 0 and gap_len > 0:
                    move_len = min(remaining, gap_len)
        if gap < 0 or move_len <= 0:
            errs.append(
                ProblematicFile(
                    path=file_entry.path,
                    size_bytes=file_entry.size_bytes,
                    fragments=file_entry.fragment_count,
                    win32_error=112,
                    reason_code="TAHLIYE_ALAN_YOK",
                    reason_detail="Dilim tahliyesi için hedef dışında yeterli boşluk kalmadı.",
                    lcn_start=file_entry.start_lcn,
                )
            )
            return (False, errs, False)

        old_exts_snap = [Extent(e.vcn, e.lcn, e.length) for e in file_entry.extents]
        old_segs = extract_vcn_slice_lcns(file_entry.extents, cur_vcn, move_len)
        ok, prob = backend.move_file_vcn_slice(file_entry, cur_vcn, move_len, gap)
        if ok:
            for olcn, olen in old_segs:
                free_idx.mark_free(olcn, olen)
            free_idx.mark_allocated(gap, move_len)
            extent_idx.remove_file(file_entry, old_exts_snap)
            extent_idx.add_file(file_entry)
            cur_vcn += move_len
            remaining -= move_len
        else:
            if prob is not None:
                errs.append(prob)
                if win32_api.is_drive_disconnect_error(prob.win32_error):
                    return (False, errs, True)
                if _is_target_collision_error(prob.win32_error):
                    free_idx.mark_allocated(gap, move_len)
                    continue
            return (False, errs, False)
    return (True, errs, False)


def _find_unblocked_window(
    locked_intervals: list[tuple[int, int]],
    preferred_lcn: int,
    length: int,
    total_clusters: int,
) -> int:
    """Find closest [cand, cand + length) window that does not overlap any locked interval."""
    if length <= 0 or length > total_clusters:
        return -1

    # Check if preferred_lcn itself is unblocked
    pref_end = preferred_lcn + length
    blocked = False
    for ls, le in locked_intervals:
        if ls >= pref_end:
            break
        if le > preferred_lcn:
            blocked = True
            break
    if not blocked:
        return preferred_lcn

    # Complement of locked_intervals inside [0, total_clusters)
    best_lcn = -1
    best_dist = 10**18
    cursor = 0
    for ls, le in locked_intervals:
        if ls - cursor >= length:
            max_cand = ls - length
            cand = max(cursor, min(preferred_lcn, max_cand))
            dist = abs(cand - preferred_lcn)
            if dist < best_dist:
                best_dist = dist
                best_lcn = cand
        cursor = max(cursor, le)

    if total_clusters - cursor >= length:
        max_cand = total_clusters - length
        cand = max(cursor, min(preferred_lcn, max_cand))
        dist = abs(cand - preferred_lcn)
        if dist < best_dist:
            best_lcn = cand

    return best_lcn


def _snapshot_files(files: list[FileEntry]) -> list[FileEntry]:
    return [
        replace(f, extents=[Extent(e.vcn, e.lcn, e.length) for e in f.extents])
        for f in files
    ]


class PlacementPlanner:
    """Places dragged files/groups onto an exact LCN row/column with optional smart evacuation."""

    def __init__(self, backend: DiskBackend, speed_model: HddSpeedModel | None = None) -> None:
        self.backend = backend
        self.speed_model = speed_model or HddSpeedModel()

    def place_files_at_lcn(
        self,
        label: str,
        files_to_place: list[FileEntry],
        target_lcn: int,
        target_row: int,
        target_col: int,
        mode: MoveMode = MoveMode.EVACUATE_AND_PLACE,
        progress_cb: Callable[[str], None] | None = None,
    ) -> MoveOperationReport:
        t0 = time.perf_counter()
        vinfo = self.backend.volume_info
        if vinfo is None:
            return MoveOperationReport()

        movable = [f for f in files_to_place if not f.is_locked and not f.is_system and f.cluster_count > 0]
        skipped_locked = [f for f in files_to_place if f.is_locked or f.is_system]

        report = MoveOperationReport()
        for lf in skipped_locked:
            report.errors.append(
                ProblematicFile(
                    path=lf.path,
                    size_bytes=lf.size_bytes,
                    fragments=lf.fragment_count,
                    win32_error=5 if lf.is_system else 32,
                    reason_code="KILITLI_DOSYA",
                    reason_detail=lf.lock_reason or "Kilitli veya sistem dosyası taşınamaz.",
                    lcn_start=lf.start_lcn,
                )
            )

        if not movable:
            report.elapsed_seconds = time.perf_counter() - t0
            return report

        total_bytes_req = sum(f.size_bytes for f in movable)
        if mode == MoveMode.EVACUATE_AND_PLACE and (
            total_bytes_req >= 64 * 1024 * 1024 or any(f.size_bytes >= 64 * 1024 * 1024 for f in movable)
        ):
            return SlidingWindowPlacer(self.backend, self.speed_model).place_set_contiguously(
                label=label,
                files_to_place=files_to_place,
                target_lcn=target_lcn,
                target_row=target_row,
                target_col=target_col,
                progress_cb=lambda p: progress_cb(f"{p.current_file}") if progress_cb else None,
            )

        prev_snapshot = _snapshot_files(movable)
        total_clusters = vinfo.total_clusters
        needed = sum(f.cluster_count for f in movable)
        clamped_target = max(0, min(target_lcn, max(0, total_clusters - needed)))

        free_idx = FreeSpaceIndex.from_bitmap_bytes(self.backend.get_bitmap_bytes(), total_clusters)
        locked_intervals = _build_locked_intervals(self.backend.files)

        if mode == MoveMode.NEAREST_FREE_GAP:
            actual_lcn = free_idx.find_nearest_gap(needed, clamped_target)
            if actual_lcn < 0:
                report.errors.append(
                    ProblematicFile(
                        path=movable[0].path,
                        size_bytes=sum(f.size_bytes for f in movable),
                        fragments=sum(f.fragment_count for f in movable),
                        win32_error=112,
                        reason_code="YETERSIZ_BOS_ALAN",
                        reason_detail=f"{needed} bitişik boş cluster bulunamadı.",
                        lcn_start=clamped_target,
                    )
                )
                report.elapsed_seconds = time.perf_counter() - t0
                return report
        else:
            actual_lcn = _find_unblocked_window(locked_intervals, clamped_target, needed, total_clusters)
            if actual_lcn < 0:
                report.errors.append(
                    ProblematicFile(
                        path=movable[0].path,
                        size_bytes=sum(f.size_bytes for f in movable),
                        fragments=sum(f.fragment_count for f in movable),
                        win32_error=183,
                        reason_code="KILITLI_ENGEL",
                        reason_detail="Seçili bölgede kilitli sistem dosyası engelinden dolayı yer açılamadı.",
                        lcn_start=clamped_target,
                    )
                )
                report.elapsed_seconds = time.perf_counter() - t0
                return report

            if actual_lcn != clamped_target:
                report.errors.append(
                    ProblematicFile(
                        path="(Hedef Bölge Kaydırma)",
                        size_bytes=0,
                        fragments=0,
                        win32_error=183,
                        reason_code="KILITLI_ENGEL_ATLANDI",
                        reason_detail=(
                            f"Hedef LCN {clamped_target:,} bölgesinde kilitli/sistem dosyası bulunduğu için "
                            f"en yakın açık pencere LCN {actual_lcn:,} seçildi."
                        ),
                        lcn_start=clamped_target,
                    )
                )

            window_start = actual_lcn
            window_end = actual_lcn + needed
            moving_ids = {f.file_id for f in movable}

            occupants: list[FileEntry] = []
            for f in self.backend.files:
                if f.file_id in moving_ids:
                    continue
                for ext in f.extents:
                    if ext.lcn < window_end and (ext.lcn + ext.length) > window_start:
                        occupants.append(f)
                        break

            evac_hint = min(total_clusters - 1, max(window_end, int(total_clusters * 0.55)))
            for occ in occupants:
                if progress_cb:
                    progress_cb(f"Tahliye ediliyor: {occ.name}")
                gap = free_idx.find_nearest_gap(
                    occ.cluster_count,
                    evac_hint,
                    forbidden_range=(window_start, window_end),
                )
                if gap < 0:
                    gap = free_idx.find_nearest_gap(
                        occ.cluster_count,
                        0,
                        forbidden_range=(window_start, window_end),
                    )
                if gap < 0:
                    report.errors.append(
                        ProblematicFile(
                            path=occ.path,
                            size_bytes=occ.size_bytes,
                            fragments=occ.fragment_count,
                            win32_error=112,
                            reason_code="TAHLIYE_ALAN_YOK",
                            reason_detail="Tahliye için hedef dışında yeterli boşluk bulunamadı.",
                            lcn_start=occ.start_lcn,
                        )
                    )
                    continue

                old_exts = [Extent(e.vcn, e.lcn, e.length) for e in occ.extents]
                ok, prob = self.backend.move_file_to_lcn(occ, gap)
                if ok:
                    for e in old_exts:
                        free_idx.mark_free(e.lcn, e.length)
                    free_idx.mark_allocated(gap, occ.cluster_count)
                    report.evacuated_files.append(occ)
                elif prob is not None:
                    report.errors.append(prob)

        cursor = actual_lcn
        for f in movable:
            if progress_cb:
                progress_cb(f"Yerleştiriliyor: {f.name}")
            if len(f.extents) == 1 and f.extents[0].lcn == cursor:
                report.placed_files.append(f)
                cursor += f.cluster_count
                continue

            old_exts = [Extent(e.vcn, e.lcn, e.length) for e in f.extents]
            ok, prob = self.backend.move_file_to_lcn(f, cursor)
            if ok:
                for e in old_exts:
                    free_idx.mark_free(e.lcn, e.length)
                free_idx.mark_allocated(cursor, f.cluster_count)
                report.placed_files.append(f)
            elif prob is not None:
                report.errors.append(prob)
            cursor += f.cluster_count

        report.actual_start_lcn = actual_lcn
        report.actual_row = target_row
        report.actual_col = target_col
        report.speed_estimate = self.speed_model.estimate_placement(
            label=label,
            files=report.placed_files if report.placed_files else movable,
            target_lcn=actual_lcn,
            target_row=target_row,
            target_col=target_col,
            total_clusters=total_clusters,
            bytes_per_cluster=vinfo.bytes_per_cluster,
            prev_files_snapshot=prev_snapshot,
            is_preview=False,
        )
        report.elapsed_seconds = time.perf_counter() - t0
        return report


def _compute_group_zone_starts(
    files: list[FileEntry], total_clusters: int, clusters_per_row: int = 0
) -> dict[FileGroup, int]:
    """Compute target starting LCN for each FileGroup in OPTIMAL_ZONE_ORDER."""
    group_clusters: dict[FileGroup, int] = {g: 0 for g in OPTIMAL_ZONE_ORDER}
    for f in files:
        if not f.is_locked and not f.is_system and f.cluster_count > 0 and not is_recycle_bin_path(f.path):
            if f.group in group_clusters:
                group_clusters[f.group] += f.cluster_count

    starts: dict[FileGroup, int] = {}
    cursor = 0
    for grp in OPTIMAL_ZONE_ORDER:
        if clusters_per_row > 0 and cursor % clusters_per_row != 0:
            aligned = ((cursor // clusters_per_row) + 1) * clusters_per_row
            if aligned < total_clusters:
                cursor = aligned
        starts[grp] = min(max(0, total_clusters - 1), cursor)
        cursor += group_clusters[grp]
    return starts


class DefragExecutor:
    """Transparent defragmentation engine with pause/cancel and live telemetry."""

    def __init__(self, backend: DiskBackend) -> None:
        self.backend = backend

    def run(
        self,
        target_files: list[FileEntry] | None = None,
        progress_cb: Callable[[DefragProgress], None] | None = None,
        pause_event: threading.Event | None = None,
        cancel_event: threading.Event | None = None,
        clusters_per_row: int = 0,
        log_enabled: bool = True,
        progress_min_interval: float = 0.0,
    ) -> tuple[int, list[ProblematicFile]]:
        vinfo = self.backend.volume_info
        if vinfo is None:
            return (0, [])

        candidates = target_files if target_files is not None else self.backend.files
        frag_files = [
            f
            for f in candidates
            if f.is_fragmented
            and not f.is_locked
            and not f.is_system
            and f.cluster_count > 0
            and not is_recycle_bin_path(f.path)
        ]
        frag_files.sort(key=lambda f: f.cluster_count)
        zone_starts = _compute_group_zone_starts(
            self.backend.files, vinfo.total_clusters, clusters_per_row
        )

        total_files = len(frag_files)
        total_bytes = sum(f.size_bytes for f in frag_files)
        bytes_moved = 0
        moved_count = 0
        errors: list[ProblematicFile] = []

        free_idx = FreeSpaceIndex.from_bitmap_bytes(self.backend.get_bitmap_bytes(), vinfo.total_clusters)
        _reserve_mft_zone(free_idx, vinfo)
        t_start = time.perf_counter()
        last_prog_ts = 0.0
        disconnected = False

        for idx, f in enumerate(frag_files):
            if disconnected or (cancel_event and cancel_event.is_set()):
                break
            if pause_event and pause_event.is_set():
                if progress_cb:
                    progress_cb(
                        DefragProgress(
                            total_files=total_files,
                            processed_files=idx,
                            moved_files=moved_count,
                            failed_files=len(errors),
                            bytes_moved=bytes_moved,
                            total_bytes_to_move=total_bytes,
                            current_file=f.path,
                            source_lcn=f.start_lcn,
                            target_lcn=-1,
                            speed_mb_s=0.0,
                            eta_seconds=0.0,
                            is_paused=True,
                        )
                    )
                while pause_event.is_set():
                    if cancel_event and cancel_event.is_set():
                        break
                    time.sleep(0.15)

            if cancel_event and cancel_event.is_set():
                break

            src_lcn = f.start_lcn
            preferred = zone_starts.get(f.group, 0) if target_files is None else 0
            gap = free_idx.find_nearest_gap(f.cluster_count, preferred)
            if gap < 0:
                # Consolidate fragmented giant files into the largest available free gaps
                old_exts = [Extent(e.vcn, e.lcn, e.length) for e in f.extents]
                spans = get_allocated_vcn_spans(f.extents)
                consolidated_any = False
                for span_vcn, span_len in spans:
                    if disconnected or (cancel_event and cancel_event.is_set()):
                        break
                    vcn = span_vcn
                    rem = span_len
                    while rem > 0 and f.fragment_count > 1:
                        lg_gap, lg_len = free_idx.find_largest_gap(min_len=min(64, rem))
                        if lg_gap < 0 or lg_len <= 0:
                            break
                        move_len = min(rem, lg_len)
                        cur_segs = extract_vcn_slice_lcns(f.extents, vcn, move_len)
                        if len(cur_segs) <= 1:
                            vcn += move_len
                            rem -= move_len
                            continue
                        ok_s, prob_s = self.backend.move_file_vcn_slice(f, vcn, move_len, lg_gap)
                        if ok_s:
                            for olcn, olen in cur_segs:
                                free_idx.mark_free(olcn, olen)
                            free_idx.mark_allocated(lg_gap, move_len)
                            consolidated_any = True
                            vcn += move_len
                            rem -= move_len
                        else:
                            if prob_s is not None:
                                errors.append(prob_s)
                                if win32_api.is_drive_disconnect_error(prob_s.win32_error):
                                    disconnected = True
                                    break
                                if _is_target_collision_error(prob_s.win32_error):
                                    free_idx.mark_allocated(lg_gap, move_len)
                                    continue
                            break
                if consolidated_any:
                    moved_count += 1
                    bytes_moved += f.size_bytes
                elif not disconnected:
                    errors.append(
                        ProblematicFile(
                            path=f.path,
                            size_bytes=f.size_bytes,
                            fragments=f.fragment_count,
                            win32_error=112,
                            reason_code="YETERSIZ_BOS_ALAN",
                            reason_detail="Dosyayı tek parça birleştirmek için yeterli bitişik boş alan yok.",
                            lcn_start=src_lcn,
                        )
                    )
                elapsed = max(0.05, time.perf_counter() - t_start)
                speed_mb_s = (bytes_moved / (1024 * 1024)) / elapsed
                remaining_bytes = max(0, total_bytes - bytes_moved)
                eta_s = (remaining_bytes / (1024 * 1024)) / max(1.0, speed_mb_s) if speed_mb_s > 0.1 else 0.0
                if progress_cb:
                    progress_cb(
                        DefragProgress(
                            total_files=total_files,
                            processed_files=idx + 1,
                            moved_files=moved_count,
                            failed_files=len(errors),
                            bytes_moved=bytes_moved,
                            total_bytes_to_move=total_bytes,
                            current_file=f.path,
                            source_lcn=src_lcn,
                            target_lcn=f.start_lcn if consolidated_any else -1,
                            speed_mb_s=speed_mb_s,
                            eta_seconds=eta_s,
                            is_paused=False,
                            moved_file=f if consolidated_any else None,
                            old_extents=old_exts if consolidated_any else None,
                        )
                    )
                continue

            old_exts = [Extent(e.vcn, e.lcn, e.length) for e in f.extents]
            ok, prob = self.backend.move_file_to_lcn(f, gap)
            if ok:
                for e in old_exts:
                    free_idx.mark_free(e.lcn, e.length)
                free_idx.mark_allocated(gap, f.cluster_count)
                moved_count += 1
                bytes_moved += f.size_bytes
            elif prob is not None:
                errors.append(prob)
                if win32_api.is_drive_disconnect_error(prob.win32_error):
                    disconnected = True

            if progress_cb and (
                progress_min_interval <= 0.0
                or idx == total_files - 1
                or (time.perf_counter() - last_prog_ts) >= progress_min_interval
            ):
                last_prog_ts = time.perf_counter()
                elapsed = max(0.05, last_prog_ts - t_start)
                speed_mb_s = (bytes_moved / (1024 * 1024)) / elapsed
                remaining_bytes = max(0, total_bytes - bytes_moved)
                eta_s = (remaining_bytes / (1024 * 1024)) / max(1.0, speed_mb_s) if speed_mb_s > 0.1 else 0.0
                progress_cb(
                    DefragProgress(
                        total_files=total_files,
                        processed_files=idx + 1,
                        moved_files=moved_count,
                        failed_files=len(errors),
                        bytes_moved=bytes_moved,
                        total_bytes_to_move=total_bytes,
                        current_file=f.path,
                        source_lcn=src_lcn,
                        target_lcn=gap if ok else -1,
                        speed_mb_s=speed_mb_s,
                        eta_seconds=eta_s,
                        is_paused=False,
                        moved_file=f if ok else None,
                        old_extents=old_exts if ok else None,
                    )
                )

        if log_enabled:
            get_session_logger().info(
                "FAST_DEFRAG",
                f"Done moved={moved_count:,}/{total_files:,} bytes_gb={bytes_moved / (1024**3):.2f} errors={len(errors)}",
            )
        return (moved_count, errors)


class ExtentIndex:
    """Chunked 2-level interval index for fast O(log N) overlap queries and O(sqrt N) updates."""

    _BLOCK_SIZE = 1024
    _SPLIT_THRESHOLD = 2048
    _LARGE_EXTENT_LEN = 16_384

    def __init__(self, files: list[FileEntry]) -> None:
        small_raw: list[tuple[int, int, FileEntry]] = []
        self._large_items: dict[tuple[int, int], tuple[int, int, FileEntry]] = {}
        small_max_len = 0
        for f in files:
            if f.is_locked or f.is_system:
                continue
            for ext in f.extents:
                if ext.lcn >= 0 and ext.length > 0:
                    s = ext.lcn
                    e = s + ext.length
                    if ext.length >= self._LARGE_EXTENT_LEN:
                        self._large_items[(s, f.file_id)] = (s, e, f)
                    else:
                        small_raw.append((s, e, f))
                        if ext.length > small_max_len:
                            small_max_len = ext.length

        small_raw.sort(key=lambda item: item[0])
        self._small_max_len = small_max_len
        self._blocks: list[list[tuple[int, int, FileEntry]]] = []
        self._block_starts: list[list[int]] = []
        self._block_mins: list[int] = []
        self._block_max_end: list[int] = []

        for i in range(0, len(small_raw), self._BLOCK_SIZE):
            blk = small_raw[i : i + self._BLOCK_SIZE]
            self._blocks.append(blk)
            self._block_starts.append([item[0] for item in blk])
            self._block_mins.append(blk[0][0])
            self._block_max_end.append(max(item[1] for item in blk))

    def _recompute_block_meta(self, b: int) -> None:
        blk = self._blocks[b]
        if not blk:
            self._blocks.pop(b)
            self._block_starts.pop(b)
            self._block_mins.pop(b)
            self._block_max_end.pop(b)
            return
        self._block_mins[b] = self._block_starts[b][0]
        self._block_max_end[b] = max(item[1] for item in blk)

    def remove_file(self, file_entry: FileEntry, extents: list[Extent]) -> None:
        fid = file_entry.file_id
        for ext in extents:
            if ext.lcn < 0 or ext.length <= 0:
                continue
            if self._large_items.pop((ext.lcn, fid), None) is not None:
                continue
            if not self._blocks:
                continue
            b = max(0, bisect_left(self._block_mins, ext.lcn) - 1)
            while b < len(self._blocks) and self._block_mins[b] <= ext.lcn:
                starts = self._block_starts[b]
                blk = self._blocks[b]
                idx = bisect_left(starts, ext.lcn)
                found = False
                while idx < len(blk) and starts[idx] == ext.lcn:
                    if blk[idx][2].file_id == fid:
                        blk.pop(idx)
                        starts.pop(idx)
                        self._recompute_block_meta(b)
                        found = True
                        break
                    idx += 1
                if found:
                    break
                b += 1

    def add_file(self, file_entry: FileEntry) -> None:
        fid = file_entry.file_id
        for ext in file_entry.extents:
            if ext.lcn < 0 or ext.length <= 0:
                continue
            s = ext.lcn
            e = s + ext.length
            if ext.length >= self._LARGE_EXTENT_LEN:
                self._large_items[(s, fid)] = (s, e, file_entry)
                continue
            if ext.length > self._small_max_len:
                self._small_max_len = ext.length
            if not self._blocks:
                self._blocks.append([(s, e, file_entry)])
                self._block_starts.append([s])
                self._block_mins.append(s)
                self._block_max_end.append(e)
                continue

            b = max(0, bisect_left(self._block_mins, s) - 1)
            if b + 1 < len(self._blocks) and s >= self._block_mins[b + 1]:
                b += 1
            blk = self._blocks[b]
            starts = self._block_starts[b]
            idx = bisect_left(starts, s)
            blk.insert(idx, (s, e, file_entry))
            starts.insert(idx, s)
            if s < self._block_mins[b]:
                self._block_mins[b] = s
            if e > self._block_max_end[b]:
                self._block_max_end[b] = e

            if len(blk) >= self._SPLIT_THRESHOLD:
                mid = len(blk) // 2
                right_blk = blk[mid:]
                right_starts = starts[mid:]
                self._blocks[b] = blk[:mid]
                self._block_starts[b] = starts[:mid]
                self._blocks.insert(b + 1, right_blk)
                self._block_starts.insert(b + 1, right_starts)
                self._block_mins.insert(b + 1, right_starts[0])
                self._block_max_end.insert(b + 1, max(item[1] for item in right_blk))
                self._recompute_block_meta(b)

    def find_overlapping(
        self, win_start: int, win_end: int, exclude_id: int = -1
    ) -> list[FileEntry]:
        """Return deduplicated movable files overlapping [win_start, win_end)."""
        seen: set[int] = set()
        result: list[FileEntry] = []

        for s, e, f in self._large_items.values():
            if s < win_end and e > win_start and f.file_id != exclude_id and f.file_id not in seen:
                seen.add(f.file_id)
                result.append(f)

        if not self._blocks:
            return result

        min_start = win_start - self._small_max_len
        b = bisect_left(self._block_mins, win_end) - 1
        while b >= 0:
            if self._block_starts[b][-1] < min_start:
                break
            if self._block_max_end[b] > win_start:
                blk = self._blocks[b]
                starts = self._block_starts[b]
                idx = bisect_left(starts, win_end) - 1
                while idx >= 0:
                    s, e, f = blk[idx]
                    if s < min_start:
                        break
                    if e > win_start and f.file_id != exclude_id and f.file_id not in seen:
                        seen.add(f.file_id)
                        result.append(f)
                    idx -= 1
            b -= 1
        return result


class ZoneOptimizerExecutor:
    """Full platter optimizer: packs files tightly by group & folder from outer tracks inward."""

    def __init__(self, backend: DiskBackend) -> None:
        self.backend = backend

    def run(
        self,
        progress_cb: Callable[[DefragProgress], None] | None = None,
        pause_event: threading.Event | None = None,
        cancel_event: threading.Event | None = None,
        clusters_per_row: int = 0,
        log_enabled: bool = True,
        progress_min_interval: float = 0.0,
    ) -> tuple[int, list[ProblematicFile]]:
        vinfo = self.backend.volume_info
        if vinfo is None:
            return (0, [])

        group_rank: dict[FileGroup, int] = {g: i for i, g in enumerate(OPTIMAL_ZONE_ORDER)}
        movable = [
            f
            for f in self.backend.files
            if not f.is_locked
            and not f.is_system
            and f.cluster_count > 0
            and f.extents
            and not is_recycle_bin_path(f.path)
        ]
        movable.sort(
            key=lambda f: (
                group_rank.get(f.group, len(OPTIMAL_ZONE_ORDER)),
                ntpath.dirname(f.path).lower(),
                f.name.lower(),
            )
        )

        total_files = len(movable)
        total_bytes = sum(f.size_bytes for f in movable)
        bytes_moved = 0
        moved_count = 0
        errors: list[ProblematicFile] = []

        # Suffix cluster sums so row alignment never pushes remaining files past total_clusters
        suffix_clusters = [0] * (total_files + 1)
        for i in range(total_files - 1, -1, -1):
            suffix_clusters[i] = suffix_clusters[i + 1] + movable[i].cluster_count

        total_clusters = vinfo.total_clusters
        free_idx = FreeSpaceIndex.from_bitmap_bytes(self.backend.get_bitmap_bytes(), total_clusters)
        _reserve_mft_zone(free_idx, vinfo)
        locked_intervals = _build_immovable_intervals(free_idx, self.backend.files, vinfo)
        extent_idx = ExtentIndex(self.backend.files)

        t_start = time.perf_counter()
        last_prog_ts = 0.0
        cursor = 0
        prev_group: FileGroup | None = None
        disconnected = False

        for idx, f in enumerate(movable):
            if disconnected or (cancel_event and cancel_event.is_set()):
                break
            if pause_event and pause_event.is_set():
                if progress_cb:
                    progress_cb(
                        DefragProgress(
                            total_files=total_files,
                            processed_files=idx,
                            moved_files=moved_count,
                            failed_files=len(errors),
                            bytes_moved=bytes_moved,
                            total_bytes_to_move=total_bytes,
                            current_file=f.path,
                            source_lcn=f.start_lcn,
                            target_lcn=-1,
                            speed_mb_s=0.0,
                            eta_seconds=0.0,
                            is_paused=True,
                        )
                    )
                while pause_event.is_set():
                    if cancel_event and cancel_event.is_set():
                        break
                    time.sleep(0.15)
            if cancel_event and cancel_event.is_set():
                break

            # Start each new file category on a fresh horizontal row boundary when space allows
            if (
                prev_group is not None
                and f.group != prev_group
                and clusters_per_row > 0
                and cursor % clusters_per_row != 0
            ):
                next_row = ((cursor // clusters_per_row) + 1) * clusters_per_row
                if next_row + suffix_clusters[idx] <= total_clusters:
                    cursor = next_row
            prev_group = f.group

            cl = f.cluster_count
            placed_ok = False
            skip_file = False
            retries = 0

            while not placed_ok and not skip_file and not disconnected and retries < 6:
                if cancel_event and cancel_event.is_set():
                    break

                # Advance cursor past any locked/system intervals
                cursor = self._advance_past_locked(locked_intervals, cursor, cl)
                if cursor + cl > total_clusters:
                    skip_file = True
                    break

                # Already in exact optimal contiguous position
                if len(f.extents) == 1 and f.extents[0].lcn == cursor:
                    cursor += cl
                    placed_ok = True
                    break

                win_start = cursor
                win_end = cursor + cl

                # Self-overlap guard: move f out to inner free gap if its own extents overlap [win_start, win_end)
                if any(ext.lcn < win_end and (ext.lcn + ext.length) > win_start for ext in f.extents):
                    temp_gap = free_idx.find_nearest_gap(
                        cl, max(0, total_clusters - cl), forbidden_range=(0, win_end)
                    )
                    if temp_gap < 0:
                        # Cannot relocate self out of target window; advance past self's first overlapping extent
                        overlap_end = max(
                            ext.lcn + ext.length
                            for ext in f.extents
                            if ext.lcn < win_end and (ext.lcn + ext.length) > win_start
                        )
                        cursor = overlap_end
                        continue
                    old_self = [Extent(e.vcn, e.lcn, e.length) for e in f.extents]
                    ok_tmp, prob_tmp = self.backend.move_file_to_lcn(f, temp_gap)
                    if ok_tmp:
                        extent_idx.remove_file(f, old_self)
                        extent_idx.add_file(f)
                        for e in old_self:
                            free_idx.mark_free(e.lcn, e.length)
                        free_idx.mark_allocated(temp_gap, cl)
                        moved_count += 1
                        bytes_moved += f.size_bytes
                    else:
                        if prob_tmp is not None:
                            errors.append(prob_tmp)
                        locked_intervals = _merge_intervals(
                            locked_intervals + [(e.lcn, e.lcn + e.length) for e in f.extents]
                        )
                        skip_file = True
                        break

                # Evacuate any movable occupants overlapping [win_start, win_end) strictly inward (>= win_end)
                occupants = extent_idx.find_overlapping(win_start, win_end, exclude_id=f.file_id)
                blocked_retry = False
                for occ in occupants:
                    if cancel_event and cancel_event.is_set():
                        break
                    evac_gap = free_idx.find_nearest_gap(
                        occ.cluster_count,
                        max(0, total_clusters - occ.cluster_count),
                        forbidden_range=(0, win_end),
                    )
                    if evac_gap < 0:
                        errors.append(
                            ProblematicFile(
                                path=occ.path,
                                size_bytes=occ.size_bytes,
                                fragments=occ.fragment_count,
                                win32_error=112,
                                reason_code="TAHLIYE_ALAN_YOK",
                                reason_detail="Optimizasyon tahliyesi için iç bölgede yeterli boşluk yok.",
                                lcn_start=occ.start_lcn,
                            )
                        )
                        # Advance cursor past this occupant so optimizer never stalls
                        occ_end = max(
                            e.lcn + e.length
                            for e in occ.extents
                            if e.lcn < win_end and (e.lcn + e.length) > win_start
                        )
                        cursor = occ_end
                        blocked_retry = True
                        break

                    old_occ = [Extent(e.vcn, e.lcn, e.length) for e in occ.extents]
                    ok_occ, prob_occ = self.backend.move_file_to_lcn(occ, evac_gap)
                    if ok_occ:
                        extent_idx.remove_file(occ, old_occ)
                        extent_idx.add_file(occ)
                        for e in old_occ:
                            free_idx.mark_free(e.lcn, e.length)
                        free_idx.mark_allocated(evac_gap, occ.cluster_count)
                        moved_count += 1
                        bytes_moved += occ.size_bytes
                    else:
                        if prob_occ is not None:
                            errors.append(prob_occ)
                        # Treat immovable occupant as locked obstacle and advance cursor past it
                        for occ_s, occ_e in ((e.lcn, e.lcn + e.length) for e in occ.extents if e.lcn >= 0):
                            _insert_merged_interval(locked_intervals, occ_s, occ_e)
                        blocked_retry = True
                        break

                if blocked_retry:
                    continue

                if not free_idx.is_range_free(win_start, win_end):
                    occ_iv = free_idx.first_occupied_in(win_start, win_end)
                    if occ_iv is not None:
                        _insert_merged_interval(locked_intervals, occ_iv[0], occ_iv[1])
                        cursor = occ_iv[1]
                    else:
                        cursor = win_end
                    retries += 1
                    continue

                # Window [cursor, cursor + cl) is now clear; place f!
                src_lcn = f.start_lcn
                old_exts = [Extent(e.vcn, e.lcn, e.length) for e in f.extents]
                ok, prob = self.backend.move_file_to_lcn(f, cursor)
                if ok:
                    extent_idx.remove_file(f, old_exts)
                    extent_idx.add_file(f)
                    for e in old_exts:
                        free_idx.mark_free(e.lcn, e.length)
                    free_idx.mark_allocated(cursor, cl)
                    moved_count += 1
                    bytes_moved += f.size_bytes
                    cursor += cl
                    placed_ok = True

                    if progress_cb and (
                        progress_min_interval <= 0.0
                        or idx == total_files - 1
                        or (time.perf_counter() - last_prog_ts) >= progress_min_interval
                    ):
                        last_prog_ts = time.perf_counter()
                        elapsed = max(0.05, last_prog_ts - t_start)
                        speed_mb_s = (bytes_moved / (1024 * 1024)) / elapsed
                        remaining_bytes = max(0, total_bytes - (idx + 1) * (total_bytes // max(1, total_files)))
                        eta_s = (remaining_bytes / (1024 * 1024)) / max(1.0, speed_mb_s) if speed_mb_s > 0.1 else 0.0
                        progress_cb(
                            DefragProgress(
                                total_files=total_files,
                                processed_files=idx + 1,
                                moved_files=moved_count,
                                failed_files=len(errors),
                                bytes_moved=bytes_moved,
                                total_bytes_to_move=total_bytes,
                                current_file=f.path,
                                source_lcn=src_lcn,
                                target_lcn=win_start,
                                speed_mb_s=speed_mb_s,
                                eta_seconds=eta_s,
                                is_paused=False,
                                moved_file=f,
                                old_extents=old_exts,
                            )
                        )
                else:
                    if prob is not None and win32_api.is_drive_disconnect_error(prob.win32_error):
                        errors.append(prob)
                        disconnected = True
                        break
                    if prob is not None and _is_target_collision_error(prob.win32_error):
                        _insert_merged_interval(locked_intervals, win_start, win_end)
                        free_idx.mark_allocated(win_start, cl)
                        cursor = win_end
                        retries += 1
                        continue
                    if prob is not None:
                        errors.append(prob)
                    cursor = win_end
                    skip_file = True

            if not placed_ok and progress_cb and (idx % 10 == 0 or idx == total_files - 1):
                elapsed = max(0.05, time.perf_counter() - t_start)
                speed_mb_s = (bytes_moved / (1024 * 1024)) / elapsed
                progress_cb(
                    DefragProgress(
                        total_files=total_files,
                        processed_files=idx + 1,
                        moved_files=moved_count,
                        failed_files=len(errors),
                        bytes_moved=bytes_moved,
                        total_bytes_to_move=total_bytes,
                        current_file=f.path,
                        source_lcn=f.start_lcn,
                        target_lcn=-1,
                        speed_mb_s=speed_mb_s,
                        eta_seconds=0.0,
                        is_paused=False,
                    )
                )

        if log_enabled:
            get_session_logger().info(
                "ZONE_OPT",
                f"Done moved={moved_count:,}/{total_files:,} bytes_gb={bytes_moved / (1024**3):.2f} errors={len(errors)}",
            )
        return (moved_count, errors)

    @staticmethod
    def _advance_past_locked(
        locked_intervals: list[tuple[int, int]], cursor: int, length: int
    ) -> int:
        lo, hi = 0, len(locked_intervals)
        while lo < hi:
            mid = (lo + hi) // 2
            if locked_intervals[mid][1] <= cursor:
                lo = mid + 1
            else:
                hi = mid

        for idx in range(lo, len(locked_intervals)):
            ls, le = locked_intervals[idx]
            if ls >= cursor + length:
                break
            if le > cursor:
                cursor = le
        return cursor


class SlidingWindowPlacer:
    """Places giant multi-file sets contiguously using 64 MB atomic VCN slices & slice evacuation."""

    def __init__(
        self,
        backend: DiskBackend,
        speed_model: HddSpeedModel | None = None,
        slice_bytes: int = 64 * 1024 * 1024,
    ) -> None:
        self.backend = backend
        self.speed_model = speed_model or HddSpeedModel()
        self.slice_bytes = max(1024 * 1024, slice_bytes)

    def place_set_contiguously(
        self,
        label: str,
        files_to_place: list[FileEntry],
        target_lcn: int,
        target_row: int = 0,
        target_col: int = 0,
        progress_cb: Callable[[DefragProgress], None] | None = None,
        pause_event: threading.Event | None = None,
        cancel_event: threading.Event | None = None,
        slice_clusters_override: int | None = None,
    ) -> MoveOperationReport:
        t0 = time.perf_counter()
        vinfo = self.backend.volume_info
        if vinfo is None:
            return MoveOperationReport()

        movable = [
            f
            for f in files_to_place
            if not f.is_locked and not f.is_system and f.cluster_count > 0 and f.extents
        ]
        skipped_locked = [f for f in files_to_place if f.is_locked or f.is_system]

        report = MoveOperationReport()
        for lf in skipped_locked:
            report.errors.append(
                ProblematicFile(
                    path=lf.path,
                    size_bytes=lf.size_bytes,
                    fragments=lf.fragment_count,
                    win32_error=5 if lf.is_system else 32,
                    reason_code="KILITLI_DOSYA",
                    reason_detail=lf.lock_reason or "Kilitli veya sistem dosyası taşınamaz.",
                    lcn_start=lf.start_lcn,
                )
            )

        if not movable:
            report.elapsed_seconds = time.perf_counter() - t0
            return report

        prev_snapshot = _snapshot_files(movable)
        total_clusters = vinfo.total_clusters
        bpc = vinfo.bytes_per_cluster
        total_needed = sum(f.cluster_count for f in movable)
        total_bytes = sum(f.size_bytes for f in movable)
        slice_clusters = (
            max(1, slice_clusters_override)
            if slice_clusters_override is not None
            else max(1, self.slice_bytes // max(1, bpc))
        )

        cursor = max(0, min(target_lcn, max(0, total_clusters - total_needed)))
        set_start = cursor
        protected_end = min(total_clusters, set_start + total_needed)
        total_slices = sum((f.cluster_count + slice_clusters - 1) // slice_clusters for f in movable)

        free_idx = FreeSpaceIndex.from_bitmap_bytes(self.backend.get_bitmap_bytes(), total_clusters)
        _reserve_mft_zone(free_idx, vinfo)
        locked_intervals = _build_immovable_intervals(free_idx, self.backend.files, vinfo)
        extent_idx = ExtentIndex(self.backend.files)

        slog = get_session_logger()
        slog.info(
            "SLIDING",
            f"Start label={label!r} files={len(movable)} total_gb={total_bytes / (1024**3):.2f} "
            f"target_lcn={set_start:,} locked_iv={len(locked_intervals)} free_gaps={free_idx.interval_count}",
        )

        processed_slices = 0
        moved_slices = 0
        bytes_moved = 0
        first_placed_lcn: int | None = None
        placed_set: set[int] = set()
        evac_set: set[int] = set()
        disconnected = False

        for f in movable:
            if disconnected or (cancel_event and cancel_event.is_set()):
                break
            spans = get_allocated_vcn_spans(f.extents)
            if not spans:
                spans = [(0, f.cluster_count)]
            file_aborted = False
            for span_vcn, span_len in spans:
                if disconnected or file_aborted or (cancel_event and cancel_event.is_set()):
                    break
                vcn = span_vcn
                span_end = span_vcn + span_len
                while vcn < span_end and not disconnected and not file_aborted:
                    if cancel_event and cancel_event.is_set():
                        break
                    if pause_event and pause_event.is_set():
                        if progress_cb:
                            progress_cb(
                                DefragProgress(
                                    total_files=total_slices,
                                    processed_files=processed_slices,
                                    moved_files=moved_slices,
                                    failed_files=len(report.errors),
                                    bytes_moved=bytes_moved,
                                    total_bytes_to_move=total_bytes,
                                    current_file=f.path,
                                    source_lcn=f.start_lcn,
                                    target_lcn=-1,
                                    speed_mb_s=0.0,
                                    eta_seconds=0.0,
                                    is_paused=True,
                                )
                            )
                        while pause_event.is_set():
                            if cancel_event and cancel_event.is_set():
                                break
                            time.sleep(0.15)
                    if cancel_event and cancel_event.is_set():
                        break

                    want = min(slice_clusters, span_end - vcn)
                    min_slice = min(want, max(1, min(slice_clusters // 16, 256)))
                    slice_done = False
                    last_prob: ProblematicFile | None = None

                    for _attempt in range(8):
                        if disconnected or (cancel_event and cancel_event.is_set()):
                            break
                        win_start, chunk_len = _find_next_obstacle_free_span(
                            locked_intervals, cursor, min_slice, want, total_clusters
                        )
                        if win_start < 0 and min_slice > 1:
                            win_start, chunk_len = _find_next_obstacle_free_span(
                                locked_intervals, cursor, 1, want, total_clusters
                            )
                        if win_start < 0:
                            gap_s, gap_l = free_idx.find_largest_gap(
                                min_len=1, forbidden_range=(set_start, cursor)
                            )
                            if gap_s < 0 or gap_l <= 0:
                                report.errors.append(
                                    ProblematicFile(
                                        path=f.path,
                                        size_bytes=f.size_bytes,
                                        fragments=f.fragment_count,
                                        win32_error=112,
                                        reason_code="YETERSIZ_BOS_ALAN",
                                        reason_detail="Hedef bölgede kalan dilimler için yeterli alan kalmadı.",
                                        lcn_start=cursor,
                                    )
                                )
                                file_aborted = True
                                break
                            win_start = gap_s
                            chunk_len = min(want, gap_l)

                        win_end = win_start + chunk_len
                        cur_segs = extract_vcn_slice_lcns(f.extents, vcn, chunk_len)
                        if len(cur_segs) == 1 and cur_segs[0] == (win_start, chunk_len):
                            if first_placed_lcn is None:
                                first_placed_lcn = win_start
                            placed_set.add(f.file_id)
                            vcn += chunk_len
                            cursor = max(cursor, win_end)
                            processed_slices += 1
                            slice_done = True
                            break

                        # 1) Evacuate self-overlapping VCN sub-slices out of [win_start, win_end)
                        self_ov = get_overlapping_vcn_slices(f.extents, win_start, win_end)
                        self_blocked = False
                        for ov_vcn, ov_len in self_ov:
                            ok_s, errs_s, disc_s = _evacuate_vcn_range_chunked(
                                self.backend,
                                f,
                                ov_vcn,
                                ov_len,
                                free_idx,
                                extent_idx,
                                total_clusters,
                                forbidden_range=(set_start, win_end),
                                prefer_lcn=max(0, total_clusters - ov_len),
                            )
                            if errs_s:
                                report.errors.extend(errs_s)
                            if disc_s:
                                disconnected = True
                                break
                            if not ok_s:
                                self_blocked = True
                                break
                        if disconnected:
                            break
                        if self_blocked:
                            cursor = max(cursor, win_end)
                            continue

                        # 2) Evacuate overlapping occupants
                        occupants = extent_idx.find_overlapping(win_start, win_end, exclude_id=f.file_id)
                        occ_blocked = False
                        for occ in occupants:
                            if cancel_event and cancel_event.is_set():
                                break
                            ov_slices = get_overlapping_vcn_slices(occ.extents, win_start, win_end)
                            for ov_vcn, ov_len in ov_slices:
                                ok_o, errs_o, disc_o = _evacuate_vcn_range_chunked(
                                    self.backend,
                                    occ,
                                    ov_vcn,
                                    ov_len,
                                    free_idx,
                                    extent_idx,
                                    total_clusters,
                                    forbidden_range=(set_start, max(protected_end, win_end)),
                                    prefer_lcn=max(0, total_clusters - ov_len),
                                    fallback_forbidden_range=(set_start, win_end),
                                )
                                if errs_o:
                                    report.errors.extend(errs_o)
                                if disc_o:
                                    disconnected = True
                                    break
                                if ok_o:
                                    evac_set.add(occ.file_id)
                                else:
                                    is_space_only = bool(errs_o) and all(e.win32_error == 112 for e in errs_o)
                                    if is_space_only:
                                        cursor = max(cursor, win_end)
                                    else:
                                        occ_segs = extract_vcn_slice_lcns(occ.extents, ov_vcn, ov_len)
                                        locked_intervals = _merge_intervals(
                                            locked_intervals + [(l, l + ln) for l, ln in occ_segs]
                                        )
                                    occ_blocked = True
                                    break
                            if occ_blocked or disconnected:
                                break
                        if disconnected:
                            break
                        if occ_blocked:
                            continue

                        if not free_idx.is_range_free(win_start, win_end):
                            occ_iv = free_idx.first_occupied_in(win_start, win_end)
                            if occ_iv is not None:
                                _insert_merged_interval(locked_intervals, occ_iv[0], occ_iv[1])
                                cursor = max(cursor, occ_iv[1])
                            else:
                                cursor = max(cursor, win_end)
                            continue

                        # 3) Move f's VCN slice [vcn, vcn + chunk_len) into win_start
                        old_exts_snapshot = [Extent(e.vcn, e.lcn, e.length) for e in f.extents]
                        old_segs = extract_vcn_slice_lcns(f.extents, vcn, chunk_len)
                        src_lcn = old_segs[0][0] if old_segs else f.start_lcn
                        ok, prob = self.backend.move_file_vcn_slice(f, vcn, chunk_len, win_start)
                        if ok:
                            for olcn, olen in old_segs:
                                free_idx.mark_free(olcn, olen)
                            free_idx.mark_allocated(win_start, chunk_len)
                            extent_idx.remove_file(f, old_exts_snapshot)
                            extent_idx.add_file(f)
                            if first_placed_lcn is None:
                                first_placed_lcn = win_start
                            placed_set.add(f.file_id)
                            moved_slices += 1
                            bytes_moved += chunk_len * bpc
                            processed_slices += 1
                            vcn += chunk_len
                            cursor = max(cursor, win_end)
                            slice_done = True

                            elapsed = max(0.05, time.perf_counter() - t0)
                            speed_mb_s = (bytes_moved / (1024 * 1024)) / elapsed
                            rem_bytes = max(0, total_bytes - bytes_moved)
                            eta_s = (rem_bytes / (1024 * 1024)) / max(1.0, speed_mb_s) if speed_mb_s > 0.1 else 0.0
                            if progress_cb:
                                progress_cb(
                                    DefragProgress(
                                        total_files=total_slices,
                                        processed_files=processed_slices,
                                        moved_files=moved_slices,
                                        failed_files=len(report.errors),
                                        bytes_moved=bytes_moved,
                                        total_bytes_to_move=total_bytes,
                                        current_file=f.path,
                                        source_lcn=src_lcn,
                                        target_lcn=win_start,
                                        speed_mb_s=speed_mb_s,
                                        eta_seconds=eta_s,
                                        is_paused=False,
                                        moved_file=f,
                                        old_extents=old_exts_snapshot,
                                    )
                                )
                            break

                        if prob is not None and win32_api.is_drive_disconnect_error(prob.win32_error):
                            report.errors.append(prob)
                            disconnected = True
                            break
                        if prob is not None and _is_target_collision_error(prob.win32_error):
                            last_prob = prob
                            _insert_merged_interval(locked_intervals, win_start, win_end)
                            free_idx.mark_allocated(win_start, chunk_len)
                            cursor = max(cursor, win_end)
                            continue
                        if prob is not None:
                            report.errors.append(prob)
                        file_aborted = True
                        break

                    if not slice_done and not disconnected and not file_aborted:
                        if last_prob is not None:
                            report.errors.append(last_prob)
                        vcn += want
                        processed_slices += 1

        report.placed_files = [f for f in movable if f.file_id in placed_set]
        by_id = {f.file_id: f for f in self.backend.files}
        report.evacuated_files = [by_id[fid] for fid in evac_set if fid in by_id]
        report.actual_start_lcn = first_placed_lcn if first_placed_lcn is not None else set_start
        report.actual_row = target_row
        report.actual_col = target_col
        report.speed_estimate = self.speed_model.estimate_placement(
            label=label,
            files=report.placed_files if report.placed_files else movable,
            target_lcn=report.actual_start_lcn,
            target_row=target_row,
            target_col=target_col,
            total_clusters=total_clusters,
            bytes_per_cluster=bpc,
            prev_files_snapshot=prev_snapshot,
            is_preview=False,
        )
        report.elapsed_seconds = time.perf_counter() - t0
        slog.info(
            "SLIDING",
            f"Done placed={len(report.placed_files)} evac={len(report.evacuated_files)} "
            f"errors={len(report.errors)} elapsed={report.elapsed_seconds:.2f}s",
        )
        return report


class SmartThreePhaseOptimizer:
    """3-Phase Smart Platter Optimizer:
    Phase 1: Evacuate small files from the outer fast zone to inner free space.
    Phase 2: Pack large folders/files (largest first) contiguously at outer tracks via 64 MB slices.
    Phase 3: Compact small folders contiguously in the inner zone.
    """

    def __init__(self, backend: DiskBackend, slice_bytes: int = 64 * 1024 * 1024) -> None:
        self.backend = backend
        self.slice_bytes = max(1024 * 1024, slice_bytes)

    def run(
        self,
        progress_cb: Callable[[DefragProgress], None] | None = None,
        pause_event: threading.Event | None = None,
        cancel_event: threading.Event | None = None,
        clusters_per_row: int = 0,
        slice_clusters_override: int | None = None,
        log_enabled: bool = True,
        progress_min_interval: float = 0.0,
    ) -> tuple[int, list[ProblematicFile]]:
        vinfo = self.backend.volume_info
        if vinfo is None:
            return (0, [])

        total_clusters = vinfo.total_clusters
        bpc = max(1, vinfo.bytes_per_cluster)
        slice_clusters = (
            max(1, slice_clusters_override)
            if slice_clusters_override is not None
            else max(1, self.slice_bytes // bpc)
        )

        movable = [
            f
            for f in self.backend.files
            if not f.is_locked
            and not f.is_system
            and f.cluster_count > 0
            and f.extents
            and not is_recycle_bin_path(f.path)
        ]
        if not movable:
            return (0, [])

        # Group by top-level drive folder (e.g. D:\GTA6) and subfolder (TreeSize order)
        top_folder_clusters: dict[str, int] = {}
        subfolder_clusters: dict[str, int] = {}
        file_top: dict[int, str] = {}
        file_sub: dict[int, str] = {}
        for f in movable:
            top_d = get_top_level_folder(f.path)
            sub_d = ntpath.dirname(f.path).lower()
            file_top[f.file_id] = top_d
            file_sub[f.file_id] = sub_d
            subfolder_clusters[sub_d] = subfolder_clusters.get(sub_d, 0) + f.cluster_count
            if top_d:
                top_folder_clusters[top_d] = top_folder_clusters.get(top_d, 0) + f.cluster_count

        total_movable_bytes = sum(f.size_bytes for f in movable)
        large_thresh_bytes = max(
            32 * 1024 * 1024,
            min(256 * 1024 * 1024, int(total_movable_bytes * 0.02)),
        )
        large_thresh_cl = max(1, large_thresh_bytes // bpc)

        large_files: list[FileEntry] = []
        small_files: list[FileEntry] = []
        for f in movable:
            top_d = file_top[f.file_id]
            if f.cluster_count >= large_thresh_cl or (top_d and top_folder_clusters.get(top_d, 0) >= large_thresh_cl):
                large_files.append(f)
            else:
                small_files.append(f)

        def _top_weight(f: FileEntry) -> int:
            top_d = file_top[f.file_id]
            return top_folder_clusters[top_d] if top_d else f.cluster_count

        def _treesize_key(f: FileEntry) -> tuple[int, str, int, str, int, str]:
            return (
                -_top_weight(f),
                file_top[f.file_id],
                -subfolder_clusters.get(file_sub[f.file_id], 0),
                file_sub[f.file_id],
                -f.cluster_count,
                f.name.lower(),
            )

        large_files.sort(key=_treesize_key)
        small_files.sort(key=_treesize_key)

        big_zone_clusters = sum(f.cluster_count for f in large_files)
        big_zone_end = min(
            total_clusters,
            big_zone_clusters + (clusters_per_row if clusters_per_row > 0 else 0),
        )

        small_to_evac = [
            f
            for f in small_files
            if any(ext.lcn < big_zone_end for ext in f.extents if ext.lcn >= 0)
        ]

        total_steps = len(small_to_evac) + len(large_files) + len(small_files)
        total_work_bytes = (
            sum(f.size_bytes for f in small_to_evac)
            + sum(f.size_bytes for f in large_files)
            + sum(f.size_bytes for f in small_files)
        )

        free_idx = FreeSpaceIndex.from_bitmap_bytes(self.backend.get_bitmap_bytes(), total_clusters)
        _reserve_mft_zone(free_idx, vinfo)
        locked_intervals = _build_immovable_intervals(free_idx, self.backend.files, vinfo)
        extent_idx = ExtentIndex(self.backend.files)

        slog = get_session_logger()
        obs_clusters = sum(e - s for s, e in locked_intervals)
        max_gap_cl = free_idx.max_gap_length
        if log_enabled:
            slog.info(
                "3PHASE_PLAN",
                f"Drive={vinfo.drive_letter} total_cl={total_clusters:,} slice_cl={slice_clusters:,} "
                f"large_thresh={large_thresh_bytes // (1024*1024)}MB large_files={len(large_files):,} "
                f"small_files={len(small_files):,} small_evac={len(small_to_evac):,} "
                f"big_zone_end={big_zone_end:,} locked_iv={len(locked_intervals):,} (obs_cl={obs_clusters:,}) "
                f"free_gaps={free_idx.interval_count:,} max_gap_cl={max_gap_cl:,}",
            )

        t_start = time.perf_counter()
        last_log_ts = t_start
        last_prog_ts = 0.0
        processed_steps = 0
        moved_count = 0
        bytes_moved = 0
        errors: list[ProblematicFile] = []
        disconnected = False

        def check_pause_cancel(cur_path: str, cur_lcn: int, phase_lbl: str) -> bool:
            if cancel_event and cancel_event.is_set():
                return True
            if pause_event and pause_event.is_set():
                if progress_cb:
                    progress_cb(
                        DefragProgress(
                            total_files=total_steps,
                            processed_files=processed_steps,
                            moved_files=moved_count,
                            failed_files=len(errors),
                            bytes_moved=bytes_moved,
                            total_bytes_to_move=total_work_bytes,
                            current_file=cur_path,
                            source_lcn=cur_lcn,
                            target_lcn=-1,
                            speed_mb_s=0.0,
                            eta_seconds=0.0,
                            is_paused=True,
                            phase_label=phase_lbl,
                        )
                    )
                while pause_event.is_set():
                    if cancel_event and cancel_event.is_set():
                        return True
                    time.sleep(0.15)
            return bool(cancel_event and cancel_event.is_set())

        def emit_prog(
            cur_path: str,
            src_lcn: int,
            dst_lcn: int,
            phase_lbl: str,
            moved_f: FileEntry | None = None,
            old_exts: list[Extent] | None = None,
        ) -> None:
            nonlocal last_prog_ts
            if not progress_cb:
                return
            now = time.perf_counter()
            if progress_min_interval > 0.0 and (now - last_prog_ts) < progress_min_interval:
                return
            last_prog_ts = now
            elapsed = max(0.05, now - t_start)
            speed_mb_s = (bytes_moved / (1024 * 1024)) / elapsed
            rem_bytes = max(0, total_work_bytes - bytes_moved)
            eta_s = (rem_bytes / (1024 * 1024)) / max(1.0, speed_mb_s) if speed_mb_s > 0.1 else 0.0
            progress_cb(
                DefragProgress(
                    total_files=total_steps,
                    processed_files=processed_steps,
                    moved_files=moved_count,
                    failed_files=len(errors),
                    bytes_moved=bytes_moved,
                    total_bytes_to_move=total_work_bytes,
                    current_file=cur_path,
                    source_lcn=src_lcn,
                    target_lcn=dst_lcn,
                    speed_mb_s=speed_mb_s,
                    eta_seconds=eta_s,
                    is_paused=False,
                    moved_file=moved_f,
                    old_extents=old_exts,
                    phase_label=phase_lbl,
                )
            )

        # --- PHASE 1: Evacuate small files from outer zone to inner free space ---
        phase1 = "Faz 1/3 · Küçükler Uzak Boşluğa Taşınıyor"
        if log_enabled:
            slog.info("3PHASE_P1", f"Start small_to_evac={len(small_to_evac):,}")
        p1_moved = 0
        for f in small_to_evac:
            if check_pause_cancel(f.path, f.start_lcn, phase1):
                break
            gap = free_idx.find_nearest_gap(
                f.cluster_count,
                max(0, total_clusters - f.cluster_count),
                forbidden_range=(0, big_zone_end),
            )
            if gap >= 0:
                src_lcn = f.start_lcn
                old_exts = [Extent(e.vcn, e.lcn, e.length) for e in f.extents]
                ok, prob = self.backend.move_file_to_lcn(f, gap)
                if ok:
                    extent_idx.remove_file(f, old_exts)
                    extent_idx.add_file(f)
                    for e in old_exts:
                        free_idx.mark_free(e.lcn, e.length)
                    free_idx.mark_allocated(gap, f.cluster_count)
                    moved_count += 1
                    p1_moved += 1
                    bytes_moved += f.size_bytes
                    processed_steps += 1
                    emit_prog(f.path, src_lcn, gap, phase1, moved_f=f, old_exts=old_exts)
                    continue
                if prob is not None:
                    errors.append(prob)
                    if win32_api.is_drive_disconnect_error(prob.win32_error):
                        disconnected = True
                        break
            processed_steps += 1
            emit_prog(f.path, f.start_lcn, -1, phase1)

        if log_enabled:
            slog.info("3PHASE_P1", f"End moved={p1_moved:,}/{len(small_to_evac):,} errors={len(errors)} disc={disconnected}")
        if disconnected or (cancel_event and cancel_event.is_set()):
            if log_enabled:
                slog.log_layout_summary("POST_3PHASE_ABORT", self.backend.files, total_clusters)
            return (moved_count, errors)

        # --- PHASE 2: Pack large top-level folders/files contiguously at outer tracks via 64 MB slices ---
        phase2 = "Faz 2/3 · Büyük Üst Klasörler Dış Halkaya Yazılıyor"
        if log_enabled:
            slog.info("3PHASE_P2", f"Start large_files={len(large_files):,} free_gaps={free_idx.interval_count:,}")
        cursor = 0
        prev_top_folder: str | None = None
        suffix_large = [0] * (len(large_files) + 1)
        for i in range(len(large_files) - 1, -1, -1):
            suffix_large[i] = suffix_large[i + 1] + large_files[i].cluster_count

        for idx, f in enumerate(large_files):
            if check_pause_cancel(f.path, f.start_lcn, phase2):
                break

            cur_top = file_top[f.file_id] or file_sub[f.file_id]
            if cur_top != prev_top_folder:
                if (
                    prev_top_folder is not None
                    and clusters_per_row > 0
                    and cursor % clusters_per_row != 0
                ):
                    next_row = ((cursor // clusters_per_row) + 1) * clusters_per_row
                    if next_row + suffix_large[idx] <= total_clusters:
                        cursor = next_row
                top_cl = top_folder_clusters.get(file_top[f.file_id], f.cluster_count)
                if log_enabled:
                    slog.info(
                        "3PHASE_P2_FOLDER",
                        f"Folder={cur_top} weight_gb={(top_cl * bpc) / (1024**3):.2f} cursor={cursor:,} "
                        f"zone={(cursor / max(1, total_clusters)) * 100:.1f}%",
                    )
            prev_top_folder = cur_top

            spans = get_allocated_vcn_spans(f.extents)
            if not spans:
                spans = [(0, f.cluster_count)]
            file_aborted = False

            for span_vcn, span_len in spans:
                if disconnected or file_aborted or (cancel_event and cancel_event.is_set()):
                    break
                vcn = span_vcn
                span_end = span_vcn + span_len
                while vcn < span_end and not disconnected and not file_aborted:
                    if check_pause_cancel(f.path, f.start_lcn, phase2):
                        break
                    want = min(slice_clusters, span_end - vcn)
                    min_slice = min(want, max(1, min(slice_clusters // 16, 256)))
                    slice_done = False
                    last_prob: ProblematicFile | None = None

                    for _attempt in range(8):
                        if disconnected or (cancel_event and cancel_event.is_set()):
                            break
                        win_start, chunk_len = _find_next_obstacle_free_span(
                            locked_intervals, cursor, min_slice, want, total_clusters
                        )
                        if win_start < 0 and min_slice > 1:
                            win_start, chunk_len = _find_next_obstacle_free_span(
                                locked_intervals, cursor, 1, want, total_clusters
                            )
                        if win_start < 0:
                            gap_s, gap_l = free_idx.find_largest_gap(
                                min_len=1, forbidden_range=(0, cursor)
                            )
                            if gap_s < 0 or gap_l <= 0:
                                if log_enabled:
                                    slog.info(
                                        "3PHASE_P2_NOSPACE",
                                        f"Abort file={f.name} vcn={vcn} cursor={cursor:,} free_gaps={free_idx.interval_count}",
                                    )
                                file_aborted = True
                                break
                            win_start = gap_s
                            chunk_len = min(want, gap_l)

                        win_end = win_start + chunk_len
                        cur_segs = extract_vcn_slice_lcns(f.extents, vcn, chunk_len)
                        if len(cur_segs) == 1 and cur_segs[0] == (win_start, chunk_len):
                            vcn += chunk_len
                            cursor = max(cursor, win_end)
                            slice_done = True
                            break

                        # Self-overlap evacuation
                        self_ov = get_overlapping_vcn_slices(f.extents, win_start, win_end)
                        self_blocked = False
                        for ov_vcn, ov_len in self_ov:
                            ok_s, errs_s, disc_s = _evacuate_vcn_range_chunked(
                                self.backend,
                                f,
                                ov_vcn,
                                ov_len,
                                free_idx,
                                extent_idx,
                                total_clusters,
                                forbidden_range=(0, win_end),
                                prefer_lcn=max(0, total_clusters - ov_len),
                            )
                            if errs_s:
                                errors.extend(errs_s)
                            if disc_s:
                                disconnected = True
                                break
                            if not ok_s:
                                self_blocked = True
                                break

                        if disconnected:
                            break
                        if self_blocked:
                            cursor = max(cursor, win_end)
                            continue

                        # Slice-level occupant evacuation (inner zone first, then ahead of win_end)
                        occupants = extent_idx.find_overlapping(win_start, win_end, exclude_id=f.file_id)
                        occ_blocked = False
                        for occ in occupants:
                            if check_pause_cancel(occ.path, occ.start_lcn, phase2):
                                break
                            ov_slices = get_overlapping_vcn_slices(occ.extents, win_start, win_end)
                            for ov_vcn, ov_len in ov_slices:
                                prev_occ_exts = [Extent(e.vcn, e.lcn, e.length) for e in occ.extents]
                                old_occ_segs = extract_vcn_slice_lcns(occ.extents, ov_vcn, ov_len)
                                ok_o, errs_o, disc_o = _evacuate_vcn_range_chunked(
                                    self.backend,
                                    occ,
                                    ov_vcn,
                                    ov_len,
                                    free_idx,
                                    extent_idx,
                                    total_clusters,
                                    forbidden_range=(0, max(big_zone_end, win_end)),
                                    prefer_lcn=max(0, total_clusters - ov_len),
                                    fallback_forbidden_range=(0, win_end),
                                )
                                if errs_o:
                                    errors.extend(errs_o)
                                if disc_o:
                                    disconnected = True
                                    break
                                if ok_o:
                                    emit_prog(
                                        occ.path,
                                        old_occ_segs[0][0] if old_occ_segs else -1,
                                        occ.start_lcn,
                                        phase2,
                                        moved_f=occ,
                                        old_exts=prev_occ_exts,
                                    )
                                else:
                                    is_space_only = bool(errs_o) and all(e.win32_error == 112 for e in errs_o)
                                    if is_space_only:
                                        cursor = max(cursor, win_end)
                                    else:
                                        locked_intervals = _merge_intervals(
                                            locked_intervals + [(l, l + ln) for l, ln in old_occ_segs]
                                        )
                                    occ_blocked = True
                                    break
                            if occ_blocked or disconnected:
                                break

                        if disconnected:
                            break
                        if occ_blocked:
                            continue

                        if not free_idx.is_range_free(win_start, win_end):
                            occ_iv = free_idx.first_occupied_in(win_start, win_end)
                            if occ_iv is not None:
                                _insert_merged_interval(locked_intervals, occ_iv[0], occ_iv[1])
                                cursor = max(cursor, occ_iv[1])
                            else:
                                cursor = max(cursor, win_end)
                            continue

                        # Place large slice at win_start
                        old_exts_snap = [Extent(e.vcn, e.lcn, e.length) for e in f.extents]
                        old_segs = extract_vcn_slice_lcns(f.extents, vcn, chunk_len)
                        src_lcn = old_segs[0][0] if old_segs else f.start_lcn
                        ok, prob = self.backend.move_file_vcn_slice(f, vcn, chunk_len, win_start)
                        if ok:
                            for olcn, olen in old_segs:
                                free_idx.mark_free(olcn, olen)
                            free_idx.mark_allocated(win_start, chunk_len)
                            extent_idx.remove_file(f, old_exts_snap)
                            extent_idx.add_file(f)
                            moved_count += 1
                            bytes_moved += chunk_len * bpc
                            emit_prog(f.path, src_lcn, win_start, phase2, moved_f=f, old_exts=old_exts_snap)
                            now_ts = time.perf_counter()
                            if now_ts - last_log_ts >= 5.0:
                                last_log_ts = now_ts
                                if log_enabled:
                                    slog.info(
                                        "3PHASE_P2_TICK",
                                        f"file={f.name} cursor={win_end:,} moved_gb={bytes_moved / (1024**3):.2f} errors={len(errors)}",
                                    )
                            vcn += chunk_len
                            cursor = max(cursor, win_end)
                            slice_done = True
                            break

                        if prob is not None and win32_api.is_drive_disconnect_error(prob.win32_error):
                            errors.append(prob)
                            disconnected = True
                            break
                        if prob is not None and _is_target_collision_error(prob.win32_error):
                            last_prob = prob
                            _insert_merged_interval(locked_intervals, win_start, win_end)
                            free_idx.mark_allocated(win_start, chunk_len)
                            cursor = max(cursor, win_end)
                            continue
                        if prob is not None:
                            errors.append(prob)
                        file_aborted = True
                        break

                    if not slice_done and not disconnected and not file_aborted:
                        if last_prob is not None:
                            errors.append(last_prob)
                        vcn += want

            processed_steps += 1
            if disconnected or (cancel_event and cancel_event.is_set()):
                break

        if log_enabled:
            slog.info("3PHASE_P2", f"End cursor={cursor:,} moved_total={moved_count:,} errors={len(errors)} disc={disconnected}")
        if disconnected or (cancel_event and cancel_event.is_set()):
            if log_enabled:
                slog.log_layout_summary("POST_3PHASE_ABORT", self.backend.files, total_clusters)
            return (moved_count, errors)

        # --- PHASE 3: Compact small top-level folders in TreeSize order in inner zone ---
        phase3 = "Faz 3/3 · Küçük Üst Klasörler Boyut Sırasıyla İç Bölgeye Diziliyor"
        if log_enabled:
            slog.info("3PHASE_P3", f"Start small_files={len(small_files):,} cursor={cursor:,}")
        suffix_small = [0] * (len(small_files) + 1)
        for i in range(len(small_files) - 1, -1, -1):
            suffix_small[i] = suffix_small[i + 1] + small_files[i].cluster_count

        if clusters_per_row > 0 and cursor % clusters_per_row != 0 and small_files:
            next_row = ((cursor // clusters_per_row) + 1) * clusters_per_row
            if next_row + suffix_small[0] <= total_clusters:
                cursor = next_row

        prev_small_top: str | None = None
        for idx, f in enumerate(small_files):
            if check_pause_cancel(f.path, f.start_lcn, phase3) or disconnected:
                break

            cur_top = file_top[f.file_id] or file_sub[f.file_id]
            if (
                prev_small_top is not None
                and cur_top != prev_small_top
                and clusters_per_row > 0
                and cursor % clusters_per_row != 0
            ):
                next_row = ((cursor // clusters_per_row) + 1) * clusters_per_row
                if next_row + suffix_small[idx] <= total_clusters:
                    cursor = next_row
            prev_small_top = cur_top

            cl = f.cluster_count
            placed_ok = False
            skip_file = False
            retries = 0
            while not placed_ok and not skip_file and not disconnected and retries < 6:
                if check_pause_cancel(f.path, f.start_lcn, phase3):
                    break
                cursor = ZoneOptimizerExecutor._advance_past_locked(locked_intervals, cursor, cl)
                if cursor + cl > total_clusters:
                    skip_file = True
                    break

                if len(f.extents) == 1 and f.extents[0].lcn == cursor:
                    cursor += cl
                    placed_ok = True
                    break

                win_start = cursor
                win_end = cursor + cl

                if any(ext.lcn < win_end and (ext.lcn + ext.length) > win_start for ext in f.extents):
                    tmp_gap = free_idx.find_nearest_gap(
                        cl, max(0, total_clusters - cl), forbidden_range=(0, win_end)
                    )
                    if tmp_gap < 0:
                        cursor = max(
                            ext.lcn + ext.length
                            for ext in f.extents
                            if ext.lcn < win_end and (ext.lcn + ext.length) > win_start
                        )
                        continue
                    old_self = [Extent(e.vcn, e.lcn, e.length) for e in f.extents]
                    ok_t, prob_t = self.backend.move_file_to_lcn(f, tmp_gap)
                    if ok_t:
                        extent_idx.remove_file(f, old_self)
                        extent_idx.add_file(f)
                        for e in old_self:
                            free_idx.mark_free(e.lcn, e.length)
                        free_idx.mark_allocated(tmp_gap, cl)
                    else:
                        if prob_t is not None and win32_api.is_drive_disconnect_error(prob_t.win32_error):
                            errors.append(prob_t)
                            disconnected = True
                            break
                        if prob_t is not None and _is_target_collision_error(prob_t.win32_error):
                            free_idx.mark_allocated(tmp_gap, cl)
                            retries += 1
                            continue
                        if prob_t is not None:
                            errors.append(prob_t)
                        skip_file = True
                        break

                occupants = extent_idx.find_overlapping(win_start, win_end, exclude_id=f.file_id)
                blocked_retry = False
                for occ in occupants:
                    evac_gap = free_idx.find_nearest_gap(
                        occ.cluster_count,
                        max(0, total_clusters - occ.cluster_count),
                        forbidden_range=(0, win_end),
                    )
                    if evac_gap < 0:
                        cursor = max(
                            e.lcn + e.length
                            for e in occ.extents
                            if e.lcn < win_end and (e.lcn + e.length) > win_start
                        )
                        blocked_retry = True
                        break
                    old_occ = [Extent(e.vcn, e.lcn, e.length) for e in occ.extents]
                    ok_o, prob_o = self.backend.move_file_to_lcn(occ, evac_gap)
                    if ok_o:
                        extent_idx.remove_file(occ, old_occ)
                        extent_idx.add_file(occ)
                        for e in old_occ:
                            free_idx.mark_free(e.lcn, e.length)
                        free_idx.mark_allocated(evac_gap, occ.cluster_count)
                        emit_prog(occ.path, old_occ[0].lcn if old_occ else -1, evac_gap, phase3, moved_f=occ, old_exts=old_occ)
                    else:
                        if prob_o is not None and win32_api.is_drive_disconnect_error(prob_o.win32_error):
                            errors.append(prob_o)
                            disconnected = True
                            break
                        if prob_o is not None:
                            errors.append(prob_o)
                        locked_intervals = _merge_intervals(
                            locked_intervals + [(e.lcn, e.lcn + e.length) for e in occ.extents if e.lcn >= 0]
                        )
                        blocked_retry = True
                        break

                if disconnected:
                    break
                if blocked_retry:
                    continue

                if not free_idx.is_range_free(win_start, win_end):
                    occ_iv = free_idx.first_occupied_in(win_start, win_end)
                    if occ_iv is not None:
                        _insert_merged_interval(locked_intervals, occ_iv[0], occ_iv[1])
                        cursor = occ_iv[1]
                    else:
                        cursor = win_end
                    retries += 1
                    continue

                src_lcn = f.start_lcn
                old_exts = [Extent(e.vcn, e.lcn, e.length) for e in f.extents]
                ok, prob = self.backend.move_file_to_lcn(f, cursor)
                if ok:
                    extent_idx.remove_file(f, old_exts)
                    extent_idx.add_file(f)
                    for e in old_exts:
                        free_idx.mark_free(e.lcn, e.length)
                    free_idx.mark_allocated(cursor, cl)
                    moved_count += 1
                    bytes_moved += f.size_bytes
                    cursor += cl
                    placed_ok = True
                    processed_steps += 1
                    emit_prog(f.path, src_lcn, win_start, phase3, moved_f=f, old_exts=old_exts)
                else:
                    if prob is not None and win32_api.is_drive_disconnect_error(prob.win32_error):
                        errors.append(prob)
                        disconnected = True
                        break
                    if prob is not None and _is_target_collision_error(prob.win32_error):
                        _insert_merged_interval(locked_intervals, win_start, win_end)
                        free_idx.mark_allocated(win_start, cl)
                        cursor = win_end
                        retries += 1
                        continue
                    if prob is not None:
                        errors.append(prob)
                    cursor = win_end
                    skip_file = True

            # Fallback: if cursor packing hit end/retries but file is still fragmented, defragment into nearest gap
            if not placed_ok and not disconnected and f.is_fragmented:
                gap = free_idx.find_nearest_gap(cl, min(cursor, max(0, total_clusters - cl)))
                if gap >= 0:
                    src_lcn = f.start_lcn
                    old_exts = [Extent(e.vcn, e.lcn, e.length) for e in f.extents]
                    ok_fb, prob_fb = self.backend.move_file_to_lcn(f, gap)
                    if ok_fb:
                        extent_idx.remove_file(f, old_exts)
                        extent_idx.add_file(f)
                        for e in old_exts:
                            free_idx.mark_free(e.lcn, e.length)
                        free_idx.mark_allocated(gap, cl)
                        moved_count += 1
                        bytes_moved += f.size_bytes
                        placed_ok = True
                        processed_steps += 1
                        emit_prog(f.path, src_lcn, gap, phase3, moved_f=f, old_exts=old_exts)
                    elif prob_fb is not None and win32_api.is_drive_disconnect_error(prob_fb.win32_error):
                        errors.append(prob_fb)
                        disconnected = True

            if not placed_ok and not disconnected:
                processed_steps += 1
                if idx % 20 == 0 or idx == len(small_files) - 1:
                    emit_prog(f.path, f.start_lcn, -1, phase3)

        err_summary = dict(Counter(e.reason_code for e in errors).most_common(8))
        if log_enabled:
            slog.info(
                "3PHASE_DONE",
                f"moved={moved_count:,} bytes_gb={bytes_moved / (1024**3):.2f} "
                f"errors={len(errors):,} breakdown={err_summary} elapsed={time.perf_counter() - t_start:.2f}s",
            )
            slog.log_layout_summary("POST_3PHASE", self.backend.files, total_clusters)
        return (moved_count, errors)


def run_optimization_preview(
    source_vinfo: VolumeInfo,
    source_files: list[FileEntry],
    source_bitmap_bytes: bytes,
    mode: DefragMode,
    cols: int,
    clusters_per_row: int = 0,
    enforce_mft_zone: bool = True,
    progress_cb: Callable[[int, str], None] | None = None,
    cancel_event: threading.Event | None = None,
    slice_clusters_override: int | None = None,
) -> tuple[OptimizationPreviewResult, DiskMapGrid | None]:
    """Run the exact selected optimizer on a zero-I/O DryRunBackend snapshot."""
    t0 = time.perf_counter()
    if progress_cb:
        progress_cb(5, "Disk anlık görüntüsü hazırlanıyor...")

    dry = DryRunBackend(
        source_vinfo=source_vinfo,
        source_files=source_files,
        source_bitmap_bytes=source_bitmap_bytes,
        enforce_mft_zone=enforce_mft_zone,
    )
    frag_before = sum(
        1
        for f in dry.files
        if f.is_fragmented and not f.is_locked and not f.is_system and not is_recycle_bin_path(f.path)
    )

    last_emit = [0.0]

    def on_engine_prog(p: DefragProgress) -> None:
        if not progress_cb:
            return
        now = time.perf_counter()
        if now - last_emit[0] < 0.12:
            return
        last_emit[0] = now
        if p.total_bytes_to_move > 0:
            frac = min(1.0, p.bytes_moved / p.total_bytes_to_move)
        else:
            frac = min(1.0, p.processed_files / max(1, p.total_files))
        pct = 10 + int(frac * 78)
        raw_phase = p.phase_label or ""
        if raw_phase.startswith("Faz 1/3"):
            sim_phase = "[ÖNİZLEME · Diske yazılmıyor] Faz 1/3 · Küçük dosyalar simüle ediliyor"
        elif raw_phase.startswith("Faz 2/3"):
            sim_phase = "[ÖNİZLEME · Diske yazılmıyor] Faz 2/3 · Büyük üst klasörler simüle ediliyor"
        elif raw_phase.startswith("Faz 3/3"):
            sim_phase = "[ÖNİZLEME · Diske yazılmıyor] Faz 3/3 · Küçük üst klasörler simüle ediliyor"
        else:
            sim_phase = "[ÖNİZLEME · Diske yazılmıyor] Yerleşim simüle ediliyor"
        fname = ntpath.basename(p.current_file) if p.current_file else ""
        counts = f"({p.processed_files:,}/{p.total_files:,})"
        progress_cb(pct, f"{sim_phase} {counts}: {fname}" if fname else f"{sim_phase} {counts}")

    if mode == DefragMode.SMART_3PHASE:
        moved, errs = SmartThreePhaseOptimizer(dry).run(
            progress_cb=on_engine_prog,
            cancel_event=cancel_event,
            clusters_per_row=clusters_per_row,
            slice_clusters_override=slice_clusters_override,
            log_enabled=False,
            progress_min_interval=0.15,
        )
    elif mode == DefragMode.ZONE_PACK_GROUPS:
        moved, errs = ZoneOptimizerExecutor(dry).run(
            progress_cb=on_engine_prog,
            cancel_event=cancel_event,
            clusters_per_row=clusters_per_row,
            log_enabled=False,
            progress_min_interval=0.15,
        )
    else:
        moved, errs = DefragExecutor(dry).run(
            progress_cb=on_engine_prog,
            cancel_event=cancel_event,
            clusters_per_row=clusters_per_row,
            log_enabled=False,
            progress_min_interval=0.15,
        )

    cancelled = bool(cancel_event and cancel_event.is_set())
    final_bm = dry.get_bitmap_bytes()
    frag_after = sum(
        1
        for f in dry.files
        if f.is_fragmented and not f.is_locked and not f.is_system and not is_recycle_bin_path(f.path)
    )

    preview_grid: DiskMapGrid | None = None
    if not cancelled:
        if progress_cb:
            progress_cb(92, "Önizleme haritası oluşturuluyor...")
        preview_grid = DiskMapGrid(total_clusters=source_vinfo.total_clusters, cols=cols)
        preview_grid.update_from_bitmap(final_bm)
        preview_grid.project_files(dry.files)

    elapsed = time.perf_counter() - t0
    if not cancelled:
        get_session_logger().info(
            "PREVIEW",
            f"mode={mode.value} cols={cols} moved={moved:,} errors={len(errs):,} "
            f"frag={frag_before:,}->{frag_after:,} elapsed={elapsed:.2f}s",
        )

    result = OptimizationPreviewResult(
        mode=mode,
        cols=cols,
        volume_info=dry.volume_info,
        files=dry.files,
        bitmap_bytes=final_bm,
        moved_operations=moved,
        error_count=len(errs),
        fragmented_before=frag_before,
        fragmented_after=frag_after,
        elapsed_seconds=elapsed,
        cancelled=cancelled,
    )
    return (result, preview_grid)


class PreviewWorker(QThread):
    """Background worker that computes an exact, zero-I/O optimization preview."""

    progress = Signal(int, str)
    finished_preview = Signal(object, object)  # (OptimizationPreviewResult, DiskMapGrid | None)
    failed = Signal(str)

    def __init__(
        self,
        source_vinfo: VolumeInfo,
        source_files: list[FileEntry],
        source_bitmap_bytes: bytes,
        mode: DefragMode,
        cols: int,
        clusters_per_row: int = 0,
        enforce_mft_zone: bool = True,
    ) -> None:
        super().__init__()
        self.source_vinfo = source_vinfo
        self.source_files = source_files
        self.source_bitmap_bytes = source_bitmap_bytes
        self.mode = mode
        self.cols = cols
        self.clusters_per_row = clusters_per_row
        self.enforce_mft_zone = enforce_mft_zone
        self.cancel_event = threading.Event()

    def cancel(self) -> None:
        self.cancel_event.set()

    def run(self) -> None:
        try:
            result, grid = run_optimization_preview(
                source_vinfo=self.source_vinfo,
                source_files=self.source_files,
                source_bitmap_bytes=self.source_bitmap_bytes,
                mode=self.mode,
                cols=self.cols,
                clusters_per_row=self.clusters_per_row,
                enforce_mft_zone=self.enforce_mft_zone,
                progress_cb=lambda pct, msg: self.progress.emit(pct, msg),
                cancel_event=self.cancel_event,
            )
            self.finished_preview.emit(result, grid)
        except Exception as exc:
            self.failed.emit(str(exc))


class ScanWorker(QThread):
    """Background worker that scans volume bitmap and file extents."""

    progress = Signal(int, int, str, object, object)
    finished_scan = Signal(object)
    failed = Signal(str)

    def __init__(self, backend: DiskBackend) -> None:
        super().__init__()
        self.backend = backend
        self.cancel_event = threading.Event()

    def run(self) -> None:
        try:
            vinfo = self.backend.scan(
                progress_cb=lambda cur, tot, path, vi, bm: self.progress.emit(cur, tot, path, vi, bm),
                cancel_event=self.cancel_event,
            )
            self.finished_scan.emit(vinfo)
        except Exception as exc:
            self.failed.emit(str(exc))


class PlacementWorker(QThread):
    """Background worker for drag-and-drop placement with smart evacuation."""

    status_text = Signal(str)
    finished_place = Signal(object, object)  # (MoveOperationReport, bytes | None)
    failed = Signal(str)

    def __init__(
        self,
        backend: DiskBackend,
        speed_model: HddSpeedModel,
        label: str,
        files_to_place: list[FileEntry],
        target_lcn: int,
        target_row: int,
        target_col: int,
        mode: MoveMode,
    ) -> None:
        super().__init__()
        self.backend = backend
        self.speed_model = speed_model
        self.label = label
        self.files_to_place = files_to_place
        self.target_lcn = target_lcn
        self.target_row = target_row
        self.target_col = target_col
        self.mode = mode

    def run(self) -> None:
        try:
            planner = PlacementPlanner(self.backend, self.speed_model)
            report = planner.place_files_at_lcn(
                label=self.label,
                files_to_place=self.files_to_place,
                target_lcn=self.target_lcn,
                target_row=self.target_row,
                target_col=self.target_col,
                mode=self.mode,
                progress_cb=lambda txt: self.status_text.emit(txt),
            )
            try:
                bm: bytes | None = self.backend.get_bitmap_bytes()
            except Exception:
                bm = None
            self.finished_place.emit(report, bm)
        except Exception as exc:
            self.failed.emit(str(exc))


class DefragWorker(QThread):
    """Background worker for transparent defragmentation."""

    progress = Signal(object)
    finished_defrag = Signal(int, object, object)  # (moved, errors, bytes | None)
    failed = Signal(str)

    def __init__(
        self,
        backend: DiskBackend,
        target_files: list[FileEntry] | None = None,
        mode: DefragMode = DefragMode.ZONE_PACK_GROUPS,
        clusters_per_row: int = 0,
    ) -> None:
        super().__init__()
        self.backend = backend
        self.target_files = target_files
        self.mode = mode
        self.clusters_per_row = clusters_per_row
        self.pause_event = threading.Event()
        self.cancel_event = threading.Event()

    def pause(self) -> None:
        self.pause_event.set()

    def resume(self) -> None:
        self.pause_event.clear()

    def cancel(self) -> None:
        self.cancel_event.set()
        self.pause_event.clear()

    def run(self) -> None:
        try:
            if self.mode == DefragMode.SMART_3PHASE and self.target_files is None:
                moved, errs = SmartThreePhaseOptimizer(self.backend).run(
                    progress_cb=lambda p: self.progress.emit(p),
                    pause_event=self.pause_event,
                    cancel_event=self.cancel_event,
                    clusters_per_row=self.clusters_per_row,
                )
            elif self.mode == DefragMode.ZONE_PACK_GROUPS and self.target_files is None:
                moved, errs = ZoneOptimizerExecutor(self.backend).run(
                    progress_cb=lambda p: self.progress.emit(p),
                    pause_event=self.pause_event,
                    cancel_event=self.cancel_event,
                    clusters_per_row=self.clusters_per_row,
                )
            else:
                moved, errs = DefragExecutor(self.backend).run(
                    target_files=self.target_files,
                    progress_cb=lambda p: self.progress.emit(p),
                    pause_event=self.pause_event,
                    cancel_event=self.cancel_event,
                    clusters_per_row=self.clusters_per_row,
                )
            try:
                bm: bytes | None = self.backend.get_bitmap_bytes()
            except Exception:
                bm = None
            self.finished_defrag.emit(moved, errs, bm)
        except Exception as exc:
            self.failed.emit(str(exc))


class SlidingPlacementWorker(QThread):
    """Background worker for 64 MB sliding-window contiguous placement of large sets."""

    progress = Signal(object)
    finished_place = Signal(object, object)  # (MoveOperationReport, bytes | None)
    failed = Signal(str)

    def __init__(
        self,
        backend: DiskBackend,
        speed_model: HddSpeedModel,
        label: str,
        files_to_place: list[FileEntry],
        target_lcn: int,
        target_row: int = 0,
        target_col: int = 0,
    ) -> None:
        super().__init__()
        self.backend = backend
        self.speed_model = speed_model
        self.label = label
        self.files_to_place = files_to_place
        self.target_lcn = target_lcn
        self.target_row = target_row
        self.target_col = target_col
        self.pause_event = threading.Event()
        self.cancel_event = threading.Event()

    def pause(self) -> None:
        self.pause_event.set()

    def resume(self) -> None:
        self.pause_event.clear()

    def cancel(self) -> None:
        self.cancel_event.set()
        self.pause_event.clear()

    def run(self) -> None:
        try:
            placer = SlidingWindowPlacer(self.backend, self.speed_model)
            report = placer.place_set_contiguously(
                label=self.label,
                files_to_place=self.files_to_place,
                target_lcn=self.target_lcn,
                target_row=self.target_row,
                target_col=self.target_col,
                progress_cb=lambda p: self.progress.emit(p),
                pause_event=self.pause_event,
                cancel_event=self.cancel_event,
            )
            try:
                bm: bytes | None = self.backend.get_bitmap_bytes()
            except Exception:
                bm = None
            self.finished_place.emit(report, bm)
        except Exception as exc:
            self.failed.emit(str(exc))


class LiveWatcherWorker(QThread):
    """Polls volume bitmap periodically to visualize external (e.g., Windows Defrag) cluster changes."""

    # (raw_bitmap, added_sample_lcns, freed_sample_lcns, total_added, total_freed, mb_per_sec)
    bitmap_changed = Signal(bytes, object, object, int, int, float)
    status_error = Signal(str)

    def __init__(self, backend: DiskBackend, poll_interval_s: float = 1.2) -> None:
        super().__init__()
        self.backend = backend
        self.poll_interval_s = poll_interval_s
        self.stop_event = threading.Event()

    def stop(self) -> None:
        self.stop_event.set()

    def run(self) -> None:
        vinfo = self.backend.volume_info
        if vinfo is None:
            return
        try:
            prev_raw = self.backend.get_bitmap_bytes()
        except Exception as exc:
            self.status_error.emit(str(exc))
            return

        while not self.stop_event.wait(self.poll_interval_s):
            try:
                if isinstance(self.backend, SimulatedHddBackend):
                    self.backend.simulate_background_defrag_tick()
                raw = self.backend.get_bitmap_bytes()
                added_lcns, freed_lcns, total_added, total_freed = diff_bitmap_bytes(
                    prev_raw, raw, vinfo.total_clusters
                )
                changed_clusters = total_added + total_freed
                mb_s = (changed_clusters * vinfo.bytes_per_cluster / (1024 * 1024)) / self.poll_interval_s
                if changed_clusters > 0:
                    self.bitmap_changed.emit(raw, added_lcns, freed_lcns, total_added, total_freed, mb_s)
                prev_raw = raw
            except Exception as exc:
                self.status_error.emit(str(exc))
                break
