"""Placement planner, transparent defragmenter, live bitmap watcher, and Qt workers."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import Counter
from dataclasses import dataclass, field, replace
from operator import attrgetter, itemgetter
import os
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
    global _overlap_cache
    if end <= start:
        return
    if _overlap_cache[0] is intervals:
        _overlap_cache = (None, [], [0])  # changed in place: its prefix sums are stale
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

    def _sync_block(self, b: int, recompute_len: bool = True) -> None:
        """Refresh block b's metadata; drop it when empty.

        recompute_len=False keeps the cached max gap: callers pass it when no interval that
        could have been the longest one shrank, which avoids an O(block) rescan per update.
        """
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
        if recompute_len:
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
            block_max = self._block_max_len[b]
            idx = max(0, bisect_left(starts, start) - 1)
            modified = False
            shrank_max = False
            while idx < len(blk):
                iv_s, iv_e = blk[idx]
                if iv_s >= end:
                    break
                if iv_e <= start:
                    idx += 1
                    continue
                modified = True
                if iv_e - iv_s >= block_max:
                    shrank_max = True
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
                self._sync_block(b, recompute_len=shrank_max)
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
                absorbed = nblk[0][1] - nblk[0][0]
                blk[-1][1] = max(blk[-1][1], nblk[0][1])
                nblk.pop(0)
                nstarts.pop(0)
                self._count -= 1
                self._sync_block(b + 1, recompute_len=absorbed >= self._block_max_len[b + 1])
            else:
                break

        # Freeing only grows or merges intervals of block b: its longest gap can only grow
        self._block_mins[b] = starts[0]
        self._block_max_end[b] = blk[-1][1]
        grown = max(blk[idx][1] - blk[idx][0], blk[-1][1] - blk[-1][0])
        if grown > self._block_max_len[b]:
            self._block_max_len[b] = grown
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

    def free_intervals_in(self, start: int, end: int) -> list[tuple[int, int]]:
        """Return the free runs inside [start, end), clipped to it."""
        out: list[tuple[int, int]] = []
        if end <= start or not self._blocks:
            return out
        b = max(0, bisect_left(self._block_mins, start) - 1)
        while b < len(self._blocks) and self._block_mins[b] < end:
            if self._block_max_end[b] > start:
                blk = self._blocks[b]
                idx = max(0, bisect_left(self._block_starts[b], start) - 1)
                while idx < len(blk):
                    iv_s, iv_e = blk[idx]
                    if iv_s >= end:
                        break
                    if iv_e > start:
                        out.append((max(iv_s, start), min(iv_e, end)))
                    idx += 1
            b += 1
        return out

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


def _mft_zone_bounds(vinfo: VolumeInfo) -> tuple[int, int] | None:
    """Return the NTFS $MFT reserved zone [start, end) if it is plausible, else None."""
    mz_s = vinfo.mft_zone_start
    mz_e = vinfo.mft_zone_end
    if 0 <= mz_s < mz_e <= vinfo.total_clusters and (mz_e - mz_s) < (vinfo.total_clusters // 2):
        return (mz_s, mz_e)
    return None


def _reserve_mft_zone(free_idx: FreeSpaceIndex, vinfo: VolumeInfo) -> None:
    """Mark NTFS $MFT reserved zone as unavailable for normal file placement."""
    zone = _mft_zone_bounds(vinfo)
    if zone is not None:
        free_idx.mark_allocated(zone[0], zone[1] - zone[0])


def _release_range(
    free_idx: FreeSpaceIndex, start: int, length: int, zone: tuple[int, int] | None
) -> None:
    """Mark [start, start + length) free, except the part inside the reserved $MFT zone.

    A file that used to live in the zone frees real clusters, but the zone must stay
    reserved in the planner's index or later placements would be steered into it.
    """
    if length <= 0:
        return
    end = start + length
    if zone is None or end <= zone[0] or start >= zone[1]:
        free_idx.mark_free(start, length)
        return
    if start < zone[0]:
        free_idx.mark_free(start, zone[0] - start)
    if end > zone[1]:
        free_idx.mark_free(zone[1], end - zone[1])


def _allocated_intervals(extents: list[Extent]) -> list[tuple[int, int]]:
    return _merge_intervals(
        [(e.lcn, e.lcn + e.length) for e in extents if e.lcn >= 0 and e.length > 0]
    )


def _apply_extent_change(
    free_idx: FreeSpaceIndex,
    extent_idx: "ExtentIndex | None",
    file_entry: FileEntry,
    old_extents: list[Extent],
    zone: tuple[int, int] | None,
) -> None:
    """Sync the planner indexes with file_entry's layout change (old_extents -> extents).

    Call it after successful AND failed moves: a real move that failed halfway may still
    have relocated earlier chunks, and an unchanged layout makes this a no-op.
    """
    # Only the extents that changed: a 64 MB slice move touches one or two of a big file's
    # extents, and merging or re-indexing all of them made slice-by-slice moves quadratic.
    # A file's extents never overlap each other, so releasing every vanished extent before
    # allocating every new one leaves exactly the new layout allocated.
    old_set = {(e.lcn, e.length) for e in old_extents if e.lcn >= 0 and e.length > 0}
    new_set = {(e.lcn, e.length) for e in file_entry.extents if e.lcn >= 0 and e.length > 0}
    if old_set == new_set:
        return
    gone = old_set - new_set
    added = new_set - old_set
    for s, n in gone:
        _release_range(free_idx, s, n, zone)
    for s, n in added:
        free_idx.mark_allocated(s, n)
    if extent_idx is not None:
        extent_idx.remove_file(file_entry, [Extent(0, l, n) for l, n in gone])
        extent_idx.add_extents(file_entry, [Extent(0, l, n) for l, n in added])


def _copy_extents(extents: list[Extent]) -> list[Extent]:
    # Extents are values that are never changed in place: a shallow copy is a snapshot
    return list(extents)


def _overlaps_window(f: FileEntry, win_start: int, win_end: int) -> bool:
    return any(
        e.lcn >= 0 and e.lcn < win_end and (e.lcn + e.length) > win_start for e in f.extents
    )


def _is_at_lcn(f: FileEntry, lcn: int) -> bool:
    return (
        len(f.extents) == 1
        and f.extents[0].lcn == lcn
        and f.extents[0].length == f.cluster_count
    )


def _slice_unplaced_error(
    f: FileEntry, vcn: int, length: int, cursor: int, last_prob: ProblematicFile | None
) -> ProblematicFile:
    """Explicit record for a VCN slice that could not be placed after all retries."""
    why = (
        f"son hata: {last_prob.reason_code} ({last_prob.win32_error})"
        if last_prob is not None
        else "uygun hedef pencere bulunamadı"
    )
    return ProblematicFile(
        path=f.path,
        size_bytes=f.size_bytes,
        fragments=f.fragment_count,
        win32_error=last_prob.win32_error if last_prob is not None else 112,
        reason_code="DILIM_YERLESTIRILEMEDI",
        reason_detail=(
            f"VCN [{vcn:,}, {vcn + length:,}) dilimi denemeler tükendiği için yerinde bırakıldı; "
            f"dosya bu noktada parçalı kalabilir ({why})."
        ),
        lcn_start=cursor,
    )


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


_MIN_EVAC_PIECE = 2048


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
    zone: tuple[int, int] | None = None,
    parking_floor: int | None = None,
) -> tuple[bool, list[ProblematicFile], bool]:
    """Evacuate [start_vcn, start_vcn + length) of file_entry outside forbidden_range.

    Splits into largest available gaps when no single contiguous gap fits `length`, and
    optionally falls back to `fallback_forbidden_range` before giving up. With parking_floor
    (the planned end of the packed area) the free space right after it is tried first: it is
    out of every later window and much closer than the disk's slow inner end.
    Returns (all_ok, errors, disconnected).
    """
    tiers: list[tuple[tuple[int, int], int]] = []
    if parking_floor is not None:
        floor = max(parking_floor, forbidden_range[1])
        if floor < total_clusters:
            tiers.append(((0, floor), floor))
    tiers.append((forbidden_range, prefer_lcn))
    if fallback_forbidden_range is not None:
        tiers.append((fallback_forbidden_range, prefer_lcn))
    errs: list[ProblematicFile] = []
    cur_vcn = start_vcn
    remaining = length
    while remaining > 0:
        gap = -1
        move_len = 0
        # Pieces of at least _MIN_EVAC_PIECE first, tier by tier, and only then whatever is
        # left: taking the preferred tier's largest gap however small it was scattered a slice
        # into hundreds of tiny pieces (one seek each, now and again when the file is placed)
        for pass_no, min_piece in enumerate((min(remaining, _MIN_EVAC_PIECE), 1)):
            for forb, pref in tiers:
                if pass_no == 0:
                    gap = free_idx.find_nearest_gap(remaining, pref, forbidden_range=forb)
                    if gap >= 0:
                        move_len = remaining
                        break
                gap, gap_len = free_idx.find_largest_gap(min_len=min_piece, forbidden_range=forb)
                if gap >= 0 and gap_len > 0:
                    move_len = min(remaining, gap_len)
                    break
                gap = -1
            if gap >= 0:
                break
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

        old_exts_snap = _copy_extents(file_entry.extents)
        ok, prob = backend.move_file_vcn_slice(file_entry, cur_vcn, move_len, gap)
        _apply_extent_change(free_idx, extent_idx, file_entry, old_exts_snap, zone)
        if ok:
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


def _eta_seconds(elapsed: float, done_steps: int, total_steps: int) -> float:
    """Step-based ETA: average time per processed step times the steps still left."""
    if done_steps <= 0 or total_steps <= done_steps:
        return 0.0
    return elapsed / done_steps * (total_steps - done_steps)


def _snapshot_files(files: list[FileEntry]) -> list[FileEntry]:
    return [
        replace(f, extents=[Extent(e.vcn, e.lcn, e.length) for e in f.extents])
        for f in files
    ]


def _advance_past_locked(locked_intervals: list[tuple[int, int]], cursor: int, length: int) -> int:
    """Move cursor past every locked interval overlapping [cursor, cursor + length)."""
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


# (intervals list, its interval ends, prefix sums of lengths) for the last list seen, keyed
# by identity: _insert_merged_interval, the only in-place change, drops the entry. Rebound
# as one tuple so concurrent optimizer threads never see a mismatched pair.
_overlap_cache: tuple[object, list[int], list[int]] = (None, [], [0])


def _overlap_len(intervals: list[tuple[int, int]], start: int, end: int) -> int:
    """Clusters of [start, end) covered by the sorted, disjoint `intervals` (O(log n)).

    Summing interval by interval cost O(intervals in range): the gap check between the
    cursor and a file far ahead crossed thousands of locked files per call.
    """
    global _overlap_cache
    if end <= start or not intervals:
        return 0
    cache = _overlap_cache
    if cache[0] is intervals:
        ends, prefix = cache[1], cache[2]
    else:
        ends = [e for _, e in intervals]
        prefix = [0]
        acc = 0
        for s, e in intervals:
            acc += e - s
            prefix.append(acc)
        _overlap_cache = (intervals, ends, prefix)
    lo = bisect_right(ends, start)  # first interval ending after start
    if lo >= len(intervals) or intervals[lo][0] >= end:
        return 0
    hi = bisect_left(ends, end)  # first interval ending at or after end
    if hi >= len(intervals) or intervals[hi][0] >= end:
        hi -= 1  # it starts past the range: the last overlapping one is before it
    covered = prefix[hi + 1] - prefix[lo]
    covered -= max(0, start - intervals[lo][0])
    covered -= max(0, intervals[hi][1] - end)
    return covered


_MAX_SKIPPED_HOLES = 256


def _free_parts(locked: list[tuple[int, int]], start: int, end: int) -> list[list[int]]:
    """Parts of [start, end) not covered by the sorted, disjoint `locked` intervals."""
    out: list[list[int]] = []
    if end <= start:
        return out
    lo, hi = 0, len(locked)
    while lo < hi:
        mid = (lo + hi) // 2
        if locked[mid][1] <= start:
            lo = mid + 1
        else:
            hi = mid
    pos = start
    for idx in range(lo, len(locked)):
        ls, le = locked[idx]
        if ls >= end:
            break
        if ls > pos:
            out.append([pos, ls])
        pos = max(pos, le)
        if pos >= end:
            break
    if pos < end:
        out.append([pos, end])
    return out


def _first_fitting_hole(holes: list[list[int]], length: int) -> int:
    for i, (hs, he) in enumerate(holes):
        if he - hs >= length:
            return i
    return -1


def _register_skipped_holes(
    holes: list[list[int]], locked: list[tuple[int, int]], start: int, end: int
) -> None:
    """Remember free space the cursor jumped over (in front of a locked file) for later files."""
    if end <= start or len(holes) >= _MAX_SKIPPED_HOLES:
        return
    holes.extend(_free_parts(locked, start, end)[: _MAX_SKIPPED_HOLES - len(holes)])


def _carry_holes_to_next_group(holes: list[list[int]], row_clusters: int) -> None:
    """Keep only the whole map rows of each leftover hole when the file category changes.

    The hole's partial rows hold the previous category's files, so the next category may
    use the rest without the two sharing a row. Without this, the room a big file could not
    use in front of a locked file stayed empty for good.
    """
    if row_clusters <= 0:
        holes.clear()
        return
    kept: list[list[int]] = []
    for hs, he in holes:
        s2 = -(-hs // row_clusters) * row_clusters
        e2 = (he // row_clusters) * row_clusters
        if e2 > s2:
            kept.append([s2, e2])
    holes[:] = kept


_IV_START = itemgetter(0)
_EXT_VCN = attrgetter("vcn")


def _zone_slice_params(bytes_per_cluster: int) -> tuple[int, int]:
    """(slice_min, min_run) in clusters: files of 64 MB or more may be laid out in pieces of
    at least 16 MB between locked files."""
    bpc = max(1, bytes_per_cluster)
    return (max(256, (64 << 20) // bpc), max(64, (16 << 20) // bpc))


def _zone_slices(
    locked: list[tuple[int, int]],
    cursor: int,
    cl: int,
    total_clusters: int,
    slicing: tuple[int, int] | None,
) -> list[tuple[int, int]] | None:
    """Pieces (lcn, length) for a big file laid out from cursor on between locked files.

    None when the whole file fits at the cursor, leaves a hole smaller than itself in front
    of a locked file, or is too small to split: the whole-file packer handles those. A
    multi-GB file on a disk with locked files every few hundred MB has no whole window at
    all; skipping ahead for one left a hole bigger than the file before every locked file,
    and the last big files ran off the end of the disk.
    """
    if slicing is None or cl < slicing[0]:
        return None
    min_run = slicing[1]
    advanced = _advance_past_locked(locked, cursor, cl)
    if advanced == cursor:
        return None
    skipped = (advanced - cursor) - _overlap_len(locked, cursor, advanced)
    if advanced + cl <= total_clusters and skipped < max(min_run, cl):
        return None
    runs: list[tuple[int, int]] = []
    pos = cursor
    need = cl
    while need > 0:
        piece = min(need, min_run)
        start = _advance_past_locked(locked, pos, piece)
        if start + piece > total_clusters:
            return None
        i = bisect_right(locked, start, key=_IV_START)
        stop = locked[i][0] if i < len(locked) else total_clusters
        take = min(need, stop - start)
        runs.append((start, take))
        need -= take
        pos = start + take
    return runs


def _register_run_gaps(
    holes: list[list[int]], locked: list[tuple[int, int]], cursor: int, runs: list[tuple[int, int]]
) -> None:
    """Remember the free bits a sliced layout stepped over (too small for a piece) as holes."""
    prev = cursor
    for start, length in runs:
        _register_skipped_holes(holes, locked, prev, start)
        prev = start + length


def _matches_layout(f: FileEntry, runs: list[tuple[int, int]]) -> bool:
    """True when f already occupies exactly these pieces, in VCN order."""
    exts = sorted((e for e in f.extents if e.lcn >= 0 and e.length > 0), key=_EXT_VCN)
    merged: list[list[int]] = []
    for e in exts:
        if merged and merged[-1][0] + merged[-1][1] == e.lcn and merged[-1][2] + merged[-1][1] == e.vcn:
            merged[-1][1] += e.length
        else:
            merged.append([e.lcn, e.length, e.vcn])
    return len(merged) == len(runs) and all(
        m[0] == start and m[1] == length for m, (start, length) in zip(merged, runs)
    )


def _packer_run(
    order: list[FileEntry],
    j: int,
    acc: int,
    cursor: int,
    holes: list[list[int]],
    prev_key: object,
    key_of: Callable[[FileEntry], object],
    locked: list[tuple[int, int]],
    suffix: list[int],
    total_clusters: int,
    row_clusters: int,
    need: int,
    slicing: tuple[int, int] | None = None,
) -> int:
    """Clusters of order[j:] the whole-file packer would leave exactly where they are.

    Walks the packer from the given state (cursor, holes: consumed) and stops at the first
    file that would move or once acc reaches need. Files refilled into holes sit out of disk
    order, which a plain "next file starts where the last one ended" check cannot follow.
    """
    n = len(order)
    while acc < need and j < n:
        g = order[j]
        key = key_of(g)
        if key != prev_key:
            _carry_holes_to_next_group(holes, row_clusters)
            if row_clusters > 0 and cursor % row_clusters != 0:
                next_row = ((cursor // row_clusters) + 1) * row_clusters
                if next_row + suffix[j] <= total_clusters:
                    cursor = next_row
            prev_key = key
        cl = g.cluster_count
        hi = _first_fitting_hole(holes, cl)
        if hi >= 0:
            if not _is_contiguous(g) or g.extents[0].lcn != holes[hi][0]:
                break
            holes[hi][0] += cl
            if holes[hi][0] >= holes[hi][1]:
                holes.pop(hi)
        else:
            runs = _zone_slices(locked, cursor, cl, total_clusters, slicing)
            if runs is not None:
                if not _matches_layout(g, runs):
                    break
                _register_run_gaps(holes, locked, cursor, runs)
                cursor = runs[-1][0] + runs[-1][1]
            else:
                if not _is_contiguous(g):
                    break
                advanced = _advance_past_locked(locked, cursor, cl)
                if g.extents[0].lcn != advanced:
                    break
                _register_skipped_holes(holes, locked, cursor, advanced)
                cursor = advanced + cl
        acc += cl
        j += 1
    return acc


def _hole_packer_run_fn(
    order: list[FileEntry],
    idx: int,
    cursor: int,
    holes: list[list[int]],
    hole_i: int,
    key_of: Callable[[FileEntry], object],
    locked: list[tuple[int, int]],
    suffix: list[int],
    total_clusters: int,
    row_clusters: int,
    slicing: tuple[int, int] | None = None,
) -> Callable[[int, int], int]:
    """run_fn for _GapTolerance: the packer run behind order[idx] if it is kept, ending at end."""

    def run(end: int, need: int) -> int:
        hs = [list(h) for h in holes]
        cur = cursor
        if hole_i >= 0:
            hs[hole_i][0] = end
            if hs[hole_i][0] >= hs[hole_i][1]:
                hs.pop(hole_i)
        else:
            cur = end
        f = order[idx]
        return _packer_run(
            order, idx + 1, f.cluster_count, cur, hs, key_of(f), key_of,
            locked, suffix, total_clusters, row_clusters, need, slicing,
        )

    return run


def _is_contiguous(f: FileEntry) -> bool:
    return (
        len(f.extents) == 1
        and f.extents[0].lcn >= 0
        and f.extents[0].length == f.cluster_count
    )


_SPAN_GAP_MAX = 2048


def _ordered_span(f: FileEntry, locked: list[tuple[int, int]]) -> tuple[int, int] | None:
    """(start, end) when f is laid out forward with little but locked clusters between its parts.

    Phase 2 splits big files around locked files and the $MFT zone; such a file is still
    "in order" for the gap tolerance. So is one with a few stray clusters (tiny files, free
    bits) between its pieces: each such gap at most _SPAN_GAP_MAX clusters and all of them
    together at most 1/64 of the file. Demanding locked-only gaps made a big, neatly laid
    out file count as scrambled, and Phase 2 rewrote all of it.
    """
    exts = f.extents
    if not exts:
        return None
    if len(exts) == 1:
        e = exts[0]
        return (e.lcn, e.lcn + e.length) if e.lcn >= 0 and e.length == f.cluster_count else None
    total = 0
    prev_end = -1
    slack = 0
    slack_max = max(_SPAN_GAP_MAX, f.cluster_count // 64)
    for e in exts:
        if e.lcn < 0 or e.length <= 0:
            return None
        if prev_end >= 0:
            if e.lcn < prev_end:
                return None
            if e.lcn > prev_end:
                stray = (e.lcn - prev_end) - _overlap_len(locked, prev_end, e.lcn)
                if stray > _SPAN_GAP_MAX:
                    return None
                slack += stray
                if slack > slack_max:
                    return None
        total += e.length
        prev_end = e.lcn + e.length
    if total != f.cluster_count:
        return None
    return (exts[0].lcn, prev_end)


class _GapTolerance:
    """Keeps an already ordered run of files in place behind a small gap instead of shifting it.

    The cursor packers put every file exactly at the cursor, so one deleted file near the front
    made the next run rewrite everything behind it. Closing a gap of g clusters in front of an
    ordered, contiguous run costs a rewrite of the whole run; leaving it costs nothing, and
    _backfill_gaps later fills it with files taken from the end of the order. A gap is accepted
    only in front of a run at least RUN_FACTOR times its size, so a scrambled disk still gets
    fully sorted. Files inside accepted gaps are kept there only when every later file of the
    order is too (the backfilled tail), which makes a re-run after backfilling a no-op.
    """

    RUN_FACTOR = 4

    def __init__(self, total_clusters: int, row_clusters: int) -> None:
        self.per_gap = max(256, total_clusters // 50)
        self.budget = max(self.per_gap, total_clusters // 20)
        self.row = max(0, row_clusters)
        self.used = 0
        self.gaps: list[tuple[int, int]] = []
        self.gap_keys: list[object] = []
        self._gap_starts: list[int] = []
        self._tail_ok: dict[int, int] = {}
        self._tail_fail: dict[int, int] = {}

    def contains(self, start: int, end: int) -> bool:
        i = bisect_right(self._gap_starts, start) - 1
        return i >= 0 and self.gaps[i][1] >= end

    def _ordered_run(
        self, order: list[FileEntry], idx: int, locked: list[tuple[int, int]], need: int
    ) -> int:
        """Clusters of the contiguous, in-order run starting at order[idx] (stops at `need`)."""
        acc = 0
        prev_end = -1
        for j in range(idx, len(order)):
            span = _ordered_span(order[j], locked)
            if span is None:
                break
            s, e = span
            if prev_end >= 0:
                if s < prev_end:
                    break
                slack = s - prev_end
                if slack > self.row and slack - _overlap_len(locked, prev_end, s) > self.row:
                    break
            acc += order[j].cluster_count
            if acc >= need:
                break
            prev_end = e
        return acc

    def try_accept(
        self,
        order: list[FileEntry],
        idx: int,
        cursor: int,
        locked: list[tuple[int, int]],
        key: object = None,
        within: int | None = None,
        run_fn: Callable[[int, int], int] | None = None,
    ) -> int | None:
        """Keep order[idx] where it is, leaving the gap [cursor, its start), if that pays off.

        within: the file must also end at or before it (a refilled hole's end).
        run_fn(end, need): length of the in-place run behind the kept file, for packers whose
        layout is not plain disk order (zone mode's hole refill).
        Returns the cursor after the kept file, or None.
        """
        span = _ordered_span(order[idx], locked)
        if span is None:
            return None
        p, end = span
        if within is not None and end > within:
            return None
        if p == cursor:
            return end  # starts right at the cursor, ordered pieces: already in place
        if p < cursor:
            return None
        gap = (p - cursor) - _overlap_len(locked, cursor, p)
        if gap <= 0 or gap > self.per_gap or self.used + gap > self.budget:
            return None
        need = gap * self.RUN_FACTOR
        run = run_fn(end, need) if run_fn is not None else self._ordered_run(order, idx, locked, need)
        if run < need:
            return None
        self.used += gap
        # Gaps inside holes lie behind the main cursor: keep the lists sorted by start
        i = bisect_left(self._gap_starts, cursor)
        self.gaps.insert(i, (cursor, p))
        self.gap_keys.insert(i, key)
        self._gap_starts.insert(i, cursor)
        return end

    def tail_settled(self, order: list[FileEntry], idx: int) -> bool:
        """True when order[idx:] all sit, contiguous, inside accepted gaps."""
        key = id(order)
        ok_from = self._tail_ok.get(key)
        if ok_from is not None and idx >= ok_from:
            return True
        fail = self._tail_fail.get(key)
        if fail is not None and fail >= idx:
            g = order[fail]
            if not (_is_contiguous(g) and self.contains(g.extents[0].lcn, g.extents[0].lcn + g.cluster_count)):
                return False
        for j in range(idx, len(order)):
            g = order[j]
            if not (_is_contiguous(g) and self.contains(g.extents[0].lcn, g.extents[0].lcn + g.cluster_count)):
                self._tail_fail[key] = j
                return False
        self._tail_ok[key] = idx
        return True

    def keep_whole(
        self,
        order: list[FileEntry],
        idx: int,
        cursor: int,
        locked: list[tuple[int, int]],
        key: object = None,
        within: int | None = None,
        run_fn: Callable[[int, int], int] | None = None,
    ) -> int | None:
        """The new cursor if order[idx] may stay put (its exact spot is checked by the caller)."""
        f = order[idx]
        if _is_contiguous(f):
            p = f.extents[0].lcn
            if (
                (within is None or (cursor <= p and p + f.cluster_count <= within))
                and self.contains(p, p + f.cluster_count)
                and self.tail_settled(order, idx)
            ):
                return cursor
        return self.try_accept(order, idx, cursor, locked, key, within, run_fn)

    def keep_sliced(
        self,
        order: list[FileEntry],
        idx: int,
        cursor: int,
        locked: list[tuple[int, int]],
        total_clusters: int,
        slice_clusters: int,
    ) -> int | None:
        """Phase 2 (64 MB slices): the new cursor if order[idx] may stay put, else None."""
        f = order[idx]
        if _is_contiguous(f):
            p = f.extents[0].lcn
            cl = f.cluster_count
            want = min(slice_clusters, cl)
            min_slice = min(want, max(1, min(slice_clusters // 16, 256)))
            win_start, _ = _find_next_obstacle_free_span(locked, cursor, min_slice, want, total_clusters)
            if win_start == p and _overlap_len(locked, p, p + cl) == 0:
                return p + cl
        return self.keep_whole(order, idx, cursor, locked)


@dataclass(slots=True)
class _LayoutPlan:
    """Where every file is expected to end up, computed before anything moves.

    Used to send a file that is in the way straight to its own final slot when that slot is
    already free (one move instead of two), and to park the others just past the end of the
    packed area instead of at the slow, far inner end of the disk.
    """

    targets: dict[int, int] = field(default_factory=dict)
    displaced: set[int] = field(default_factory=set)
    phase2_end: int = 0
    final_end: int = 0

    def direct_target(
        self, f: FileEntry, min_lcn: int, total_clusters: int, free_idx: FreeSpaceIndex
    ) -> int:
        t = self.targets.get(f.file_id, -1)
        cl = f.cluster_count
        if t >= min_lcn and cl > 0 and t + cl <= total_clusters and free_idx.is_range_free(t, t + cl):
            return t
        return -1

    def parking_spot(
        self,
        f: FileEntry,
        min_lcn: int,
        total_clusters: int,
        free_idx: FreeSpaceIndex,
        allow_direct: bool = True,
    ) -> int:
        """Destination for moving f out of the way: its own final slot when free, else the free
        space just past the packed area, else (as before) the gap nearest the disk's end."""
        cl = f.cluster_count
        if allow_direct:
            t = self.direct_target(f, min_lcn, total_clusters, free_idx)
            if t >= 0:
                return t
        floor = max(self.final_end, min_lcn)
        if floor + cl <= total_clusters:
            gap = free_idx.find_nearest_gap(cl, floor, forbidden_range=(0, floor))
            if gap >= 0:
                return gap
        return free_idx.find_nearest_gap(cl, max(0, total_clusters - cl), forbidden_range=(0, min_lcn))


def _plan_mark_displaced(
    plan: _LayoutPlan, extent_idx: ExtentIndex, start: int, end: int, f: FileEntry, processed: set[int]
) -> None:
    for occ in extent_idx.find_overlapping(start, end, exclude_id=f.file_id):
        if occ.file_id not in processed:
            plan.displaced.add(occ.file_id)


def _plan_whole_file_pass(
    order: list[FileEntry],
    start_cursor: int,
    key_of: Callable[[FileEntry], object],
    suffix: list[int],
    locked: list[tuple[int, int]],
    total_clusters: int,
    row_clusters: int,
    tol: _GapTolerance,
    extent_idx: ExtentIndex,
    plan: _LayoutPlan,
    processed: set[int],
    fill_holes: bool = False,
    slicing: tuple[int, int] | None = None,
) -> int:
    """Dry walk of the whole-file cursor packer (zone mode, 3-phase Phase 3)."""
    cursor = start_cursor
    prev_key: object = None
    holes: list[list[int]] = []
    for idx, f in enumerate(order):
        key = key_of(f)
        if prev_key is not None and key != prev_key:
            _carry_holes_to_next_group(holes, row_clusters)
            if row_clusters > 0 and cursor % row_clusters != 0:
                next_row = ((cursor // row_clusters) + 1) * row_clusters
                if next_row + suffix[idx] <= total_clusters:
                    cursor = next_row
        prev_key = key
        processed.add(f.file_id)
        cl = f.cluster_count
        hole_i = _first_fitting_hole(holes, cl) if fill_holes else -1
        if hole_i >= 0:
            t = holes[hole_i][0]
            if f.file_id in plan.displaced or not (len(f.extents) == 1 and f.extents[0].lcn == t):
                kept = (
                    tol.keep_whole(
                        order, idx, t, locked, key, within=holes[hole_i][1],
                        run_fn=_hole_packer_run_fn(
                            order, idx, cursor, holes, hole_i, key_of, locked, suffix,
                            total_clusters, row_clusters, slicing,
                        ),
                    )
                    if f.file_id not in plan.displaced
                    else None
                )
                if kept is not None:
                    holes[hole_i][0] = max(t, kept)
                    if holes[hole_i][0] >= holes[hole_i][1]:
                        holes.pop(hole_i)
                    continue
                plan.targets[f.file_id] = t
                _plan_mark_displaced(plan, extent_idx, t, t + cl, f, processed)
            holes[hole_i][0] += cl
            if holes[hole_i][0] >= holes[hole_i][1]:
                holes.pop(hole_i)
            continue
        runs = _zone_slices(locked, cursor, cl, total_clusters, slicing)
        if runs is not None:
            end = runs[-1][0] + runs[-1][1]
            if f.file_id not in plan.displaced:
                if _matches_layout(f, runs):
                    if fill_holes:
                        _register_run_gaps(holes, locked, cursor, runs)
                    cursor = end
                    continue
                run_fn = (
                    _hole_packer_run_fn(
                        order, idx, cursor, holes, -1, key_of, locked, suffix, total_clusters,
                        row_clusters, slicing,
                    )
                    if fill_holes
                    else None
                )
                kept = tol.keep_whole(order, idx, cursor, locked, key, run_fn=run_fn)
                if kept is not None:
                    cursor = kept
                    continue
            if fill_holes:
                _register_run_gaps(holes, locked, cursor, runs)
            plan.targets[f.file_id] = runs[0][0]
            for r_start, r_len in runs:
                _plan_mark_displaced(plan, extent_idx, r_start, r_start + r_len, f, processed)
            cursor = end
            continue
        advanced = _advance_past_locked(locked, cursor, cl)
        if fill_holes:
            _register_skipped_holes(holes, locked, cursor, advanced)
        cursor = advanced
        if cursor + cl > total_clusters:
            continue
        if f.file_id not in plan.displaced:
            if len(f.extents) == 1 and f.extents[0].lcn == cursor:
                cursor += cl
                continue
            run_fn = (
                _hole_packer_run_fn(
                    order, idx, cursor, holes, -1, key_of, locked, suffix, total_clusters,
                    row_clusters, slicing,
                )
                if fill_holes
                else None
            )
            kept = tol.keep_whole(order, idx, cursor, locked, key, run_fn=run_fn)
            if kept is not None:
                cursor = kept
                continue
        plan.targets[f.file_id] = cursor
        _plan_mark_displaced(plan, extent_idx, cursor, cursor + cl, f, processed)
        cursor += cl
    return cursor


def _plan_sliced_pass(
    order: list[FileEntry],
    key_of: Callable[[FileEntry], object],
    suffix: list[int],
    locked: list[tuple[int, int]],
    total_clusters: int,
    row_clusters: int,
    slice_clusters: int,
    tol: _GapTolerance,
    extent_idx: ExtentIndex,
    plan: _LayoutPlan,
    processed: set[int],
) -> int:
    """Dry walk of the 3-phase Phase 2 slice packer."""
    cursor = 0
    prev_key: object = None
    for idx, f in enumerate(order):
        key = key_of(f)
        if key != prev_key:
            if prev_key is not None and row_clusters > 0 and cursor % row_clusters != 0:
                next_row = ((cursor // row_clusters) + 1) * row_clusters
                if next_row + suffix[idx] <= total_clusters:
                    cursor = next_row
        prev_key = key
        processed.add(f.file_id)
        if f.file_id not in plan.displaced:
            kept = tol.keep_sliced(order, idx, cursor, locked, total_clusters, slice_clusters)
            if kept is not None:
                cursor = max(cursor, kept)
                continue
        spans = get_allocated_vcn_spans(f.extents) or [(0, f.cluster_count)]
        segs: list[tuple[int, int]] = []
        complete = True
        for span_vcn, span_len in spans:
            vcn = span_vcn
            span_end = span_vcn + span_len
            while vcn < span_end:
                want = min(slice_clusters, span_end - vcn)
                min_slice = min(want, max(1, min(slice_clusters // 16, 256)))
                win_start, chunk = _find_next_obstacle_free_span(locked, cursor, min_slice, want, total_clusters)
                if win_start < 0 and min_slice > 1:
                    win_start, chunk = _find_next_obstacle_free_span(locked, cursor, 1, want, total_clusters)
                if win_start < 0:
                    complete = False
                    break
                segs.append((win_start, chunk))
                _plan_mark_displaced(plan, extent_idx, win_start, win_start + chunk, f, processed)
                cursor = win_start + chunk
                vcn += chunk
            if not complete:
                break
        if (
            complete
            and len(spans) == 1
            and segs
            and all(segs[i][0] + segs[i][1] == segs[i + 1][0] for i in range(len(segs) - 1))
            and sum(n for _, n in segs) == f.cluster_count
        ):
            plan.targets[f.file_id] = segs[0][0]
    return cursor


def _backfill_gaps(
    backend: DiskBackend,
    order: list[FileEntry],
    tol: _GapTolerance,
    free_idx: FreeSpaceIndex,
    extent_idx: ExtentIndex,
    zone: tuple[int, int] | None,
    on_moved: Callable[[FileEntry, list[Extent], int], None],
    cancel_event: threading.Event | None,
    key_of: Callable[[FileEntry], object] | None = None,
) -> tuple[list[ProblematicFile], bool]:
    """Fill free space left in accepted gaps with files taken from the end of the order.

    Moves an unbroken suffix of the order only (stops at the first file that does not fit), so
    the next run finds every one of them inside a gap and leaves them alone. With key_of, a
    gap only takes files of the same key (zone mode keeps every category on its own rows).
    Returns (errors, disconnected).
    """
    holes: list[list] = []
    for (gs, ge), gkey in zip(tol.gaps, tol.gap_keys):
        holes.extend([s, e, gkey] for s, e in free_idx.free_intervals_in(gs, ge))
    errors: list[ProblematicFile] = []
    j = len(order) - 1
    while holes and j >= 0:
        if cancel_event and cancel_event.is_set():
            break
        z = order[j]
        if not _is_contiguous(z):
            break
        zs = z.extents[0].lcn
        cl = z.cluster_count
        if tol.contains(zs, zs + cl):
            j -= 1
            continue
        zkey = key_of(z) if key_of is not None else None
        hole_i = next(
            (
                i
                for i, (s, e, hkey) in enumerate(holes)
                if e - s >= cl and e <= zs and (key_of is None or hkey == zkey)
            ),
            -1,
        )
        if hole_i < 0:
            break
        target = holes[hole_i][0]
        old = _copy_extents(z.extents)
        ok, prob = backend.move_file_to_lcn(z, target)
        _apply_extent_change(free_idx, extent_idx, z, old, zone)
        if not ok:
            if prob is not None and win32_api.is_drive_disconnect_error(prob.win32_error):
                errors.append(prob)
                return (errors, True)
            if prob is not None and _is_target_collision_error(prob.win32_error):
                free_idx.mark_allocated(target, cl)
                holes.pop(hole_i)
                continue
            if prob is not None:
                errors.append(prob)
            break
        holes[hole_i][0] += cl
        if holes[hole_i][0] >= holes[hole_i][1]:
            holes.pop(hole_i)
        on_moved(z, old, target)
        j -= 1
    return (errors, False)


def _evacuate_self_overlap(
    backend: DiskBackend,
    f: FileEntry,
    win_start: int,
    win_end: int,
    free_idx: FreeSpaceIndex,
    extent_idx: ExtentIndex,
    total_clusters: int,
    zone: tuple[int, int] | None,
    parking_floor: int,
) -> tuple[bool, list[ProblematicFile], bool]:
    """Park just the parts of f that overlap its own target window, so f can then move there.

    Parking the whole file needed one free gap as big as the file (often none for a large,
    fragmented file, which then made the cursor skip and leave a hole) and moved the
    non-overlapping parts twice for nothing. Returns (ok, errors, disconnected).
    """
    for ov_vcn, ov_len in get_overlapping_vcn_slices(f.extents, win_start, win_end):
        ok, errs, disc = _evacuate_vcn_range_chunked(
            backend,
            f,
            ov_vcn,
            ov_len,
            free_idx,
            extent_idx,
            total_clusters,
            forbidden_range=(0, win_end),
            prefer_lcn=max(0, total_clusters - ov_len),
            zone=zone,
            parking_floor=parking_floor,
        )
        if disc or not ok:
            return (False, errs, disc)
    return (True, [], False)


_EVAC_OK, _EVAC_RETRY, _EVAC_NO_SPACE, _EVAC_FAILED, _EVAC_DISCONNECTED = range(5)


def _evacuate_occupant(
    backend: DiskBackend,
    occ: FileEntry,
    win_start: int,
    win_end: int,
    plan: _LayoutPlan,
    free_idx: FreeSpaceIndex,
    extent_idx: ExtentIndex,
    total_clusters: int,
    zone: tuple[int, int] | None,
) -> tuple[int, list[Extent], int, ProblematicFile | None]:
    """Move a movable occupant out of [win_start, win_end).

    Straight to its planned slot when that is free, else whole into the parking area; when no
    single gap holds it, only its overlapping slices are evacuated in chunks.
    Returns (status, old_extents, destination_lcn, problem).
    """
    old = _copy_extents(occ.extents)
    dst = plan.parking_spot(occ, win_end, total_clusters, free_idx)
    if dst >= 0:
        ok, prob = backend.move_file_to_lcn(occ, dst)
        _apply_extent_change(free_idx, extent_idx, occ, old, zone)
        if ok:
            return (_EVAC_OK, old, dst, None)
        if prob is not None and win32_api.is_drive_disconnect_error(prob.win32_error):
            return (_EVAC_DISCONNECTED, old, dst, prob)
        if prob is not None and _is_target_collision_error(prob.win32_error):
            free_idx.mark_allocated(dst, occ.cluster_count)
            return (_EVAC_RETRY, old, dst, prob)
        return (_EVAC_FAILED, old, dst, prob)

    for ov_vcn, ov_len in get_overlapping_vcn_slices(occ.extents, win_start, win_end):
        ok, errs, disc = _evacuate_vcn_range_chunked(
            backend,
            occ,
            ov_vcn,
            ov_len,
            free_idx,
            extent_idx,
            total_clusters,
            forbidden_range=(0, win_end),
            prefer_lcn=max(0, total_clusters - ov_len),
            zone=zone,
            parking_floor=plan.final_end,
        )
        last = errs[-1] if errs else None
        if disc:
            return (_EVAC_DISCONNECTED, old, -1, last)
        if not ok:
            space_only = bool(errs) and all(e.win32_error == 112 for e in errs)
            return (_EVAC_NO_SPACE if space_only else _EVAC_FAILED, old, -1, last)
    return (_EVAC_OK, old, occ.start_lcn, None)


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
        cancel_event: threading.Event | None = None,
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

        def cancelled() -> bool:
            return bool(cancel_event and cancel_event.is_set())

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
                cancel_event=cancel_event,
            )

        prev_snapshot = _snapshot_files(movable)
        total_clusters = vinfo.total_clusters
        needed = sum(f.cluster_count for f in movable)
        clamped_target = max(0, min(target_lcn, max(0, total_clusters - needed)))

        free_idx = FreeSpaceIndex.from_bitmap_bytes(self.backend.get_bitmap_bytes(), total_clusters)
        _reserve_mft_zone(free_idx, vinfo)
        zone = _mft_zone_bounds(vinfo)
        disconnected = False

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
            # Locked/system files, unmapped NTFS metadata clusters and the $MFT zone can never be
            # evacuated, so the target window must avoid all of them.
            immovable = _build_immovable_intervals(free_idx, self.backend.files, vinfo)
            actual_lcn = _find_unblocked_window(immovable, clamped_target, needed, total_clusters)
            if actual_lcn < 0:
                report.errors.append(
                    ProblematicFile(
                        path=movable[0].path,
                        size_bytes=sum(f.size_bytes for f in movable),
                        fragments=sum(f.fragment_count for f in movable),
                        win32_error=183,
                        reason_code="KILITLI_ENGEL",
                        reason_detail=(
                            "Seçili bölgede kilitli/sistem dosyası, eşlenmemiş NTFS kümesi veya $MFT "
                            "bölgesi engelinden dolayı yer açılamadı."
                        ),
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
                            f"Hedef LCN {clamped_target:,} bölgesinde kilitli/sistem dosyası, eşlenmemiş "
                            f"NTFS kümesi veya $MFT bölgesi bulunduğu için en yakın açık pencere "
                            f"LCN {actual_lcn:,} seçildi."
                        ),
                        lcn_start=clamped_target,
                    )
                )

            window_start = actual_lcn
            window_end = actual_lcn + needed
            moving_ids = {f.file_id for f in movable}
            extent_idx = ExtentIndex(self.backend.files)
            evac_hint = min(total_clusters - 1, max(window_end, int(total_clusters * 0.55)))

            # 1) Evacuate foreign occupants out of the whole target window
            for occ in extent_idx.find_overlapping(window_start, window_end):
                if occ.file_id in moving_ids:
                    continue
                if cancelled() or disconnected:
                    break
                if progress_cb:
                    progress_cb(f"Tahliye ediliyor: {occ.name}")
                ok_e, disconnected = self._evacuate_from_window(
                    occ, window_start, window_end, free_idx, extent_idx, zone, evac_hint, report.errors
                )
                if ok_e:
                    report.evacuated_files.append(occ)

            # 2) Members of the set that sit inside the window but not on their own final slot
            #    (e.g. member A targets the spot of member B, or a file overlaps its own slot)
            #    are moved out first, so the sequential placement below never collides with them.
            slot = window_start
            final_slot: dict[int, int] = {}
            for f in movable:
                final_slot[f.file_id] = slot
                slot += f.cluster_count
            for f in movable:
                if cancelled() or disconnected:
                    break
                if _is_at_lcn(f, final_slot[f.file_id]) or not _overlaps_window(f, window_start, window_end):
                    continue
                if progress_cb:
                    progress_cb(f"Yer açılıyor: {f.name}")
                _, disconnected = self._evacuate_from_window(
                    f, window_start, window_end, free_idx, extent_idx, zone, evac_hint, report.errors
                )

        # 3) Sequential placement
        cursor = actual_lcn
        for f in movable:
            if cancelled() or disconnected:
                break
            if progress_cb:
                progress_cb(f"Yerleştiriliyor: {f.name}")
            if _is_at_lcn(f, cursor):
                report.placed_files.append(f)
                cursor += f.cluster_count
                continue

            old_exts = _copy_extents(f.extents)
            ok, prob = self.backend.move_file_to_lcn(f, cursor)
            _apply_extent_change(free_idx, None, f, old_exts, zone)
            if ok:
                report.placed_files.append(f)
            elif prob is not None:
                report.errors.append(prob)
                if win32_api.is_drive_disconnect_error(prob.win32_error):
                    disconnected = True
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

    def _evacuate_from_window(
        self,
        f: FileEntry,
        win_start: int,
        win_end: int,
        free_idx: FreeSpaceIndex,
        extent_idx: "ExtentIndex",
        zone: tuple[int, int] | None,
        evac_hint: int,
        errors: list[ProblematicFile],
    ) -> tuple[bool, bool]:
        """Move every cluster of `f` out of [win_start, win_end). Returns (ok, disconnected).

        Prefers one contiguous gap for the whole file (keeps it unfragmented) and falls back to
        evacuating only the overlapping VCN slices into the largest remaining gaps.
        """
        vinfo = self.backend.volume_info
        total_clusters = vinfo.total_clusters if vinfo is not None else free_idx.total_clusters
        forbidden = (win_start, win_end)
        for _attempt in range(3):
            gap = free_idx.find_nearest_gap(f.cluster_count, evac_hint, forbidden_range=forbidden)
            if gap < 0:
                gap = free_idx.find_nearest_gap(f.cluster_count, 0, forbidden_range=forbidden)
            if gap < 0:
                break
            old_exts = _copy_extents(f.extents)
            ok, prob = self.backend.move_file_to_lcn(f, gap)
            _apply_extent_change(free_idx, extent_idx, f, old_exts, zone)
            if ok:
                return (True, False)
            if prob is None:
                break
            if win32_api.is_drive_disconnect_error(prob.win32_error):
                errors.append(prob)
                return (False, True)
            if not _is_target_collision_error(prob.win32_error):
                errors.append(prob)
                return (False, False)
            # Stale bitmap: never offer this gap again
            free_idx.mark_allocated(gap, f.cluster_count)

        for ov_vcn, ov_len in get_overlapping_vcn_slices(f.extents, win_start, win_end):
            ok_s, errs_s, disc_s = _evacuate_vcn_range_chunked(
                self.backend,
                f,
                ov_vcn,
                ov_len,
                free_idx,
                extent_idx,
                total_clusters,
                forbidden_range=forbidden,
                prefer_lcn=evac_hint,
                zone=zone,
            )
            errors.extend(errs_s)
            if disc_s:
                return (False, True)
            if not ok_s:
                return (False, False)
        return (not _overlaps_window(f, win_start, win_end), False)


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
        zone = _mft_zone_bounds(vinfo)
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
            orig_exts = _copy_extents(f.extents)

            # Contiguous move into the nearest gap. If NTFS reports the gap as in use (our bitmap
            # snapshot is stale), mark it allocated and retry the same file with the next gap.
            ok = False
            gap = -1
            last_prob: ProblematicFile | None = None
            for _attempt in range(4):
                gap = free_idx.find_nearest_gap(f.cluster_count, preferred)
                if gap < 0:
                    break
                prev_exts = _copy_extents(f.extents)
                ok, prob = self.backend.move_file_to_lcn(f, gap)
                _apply_extent_change(free_idx, None, f, prev_exts, zone)
                if ok:
                    last_prob = None
                    break
                last_prob = prob
                if (
                    prob is None
                    or win32_api.is_drive_disconnect_error(prob.win32_error)
                    or not _is_target_collision_error(prob.win32_error)
                ):
                    break
                free_idx.mark_allocated(gap, f.cluster_count)

            hard_failure = (
                not ok
                and last_prob is not None
                and (
                    win32_api.is_drive_disconnect_error(last_prob.win32_error)
                    or not _is_target_collision_error(last_prob.win32_error)
                )
            )
            if hard_failure and last_prob is not None:
                # Locked file / disconnect: report it, never fall through to consolidation
                errors.append(last_prob)
                if win32_api.is_drive_disconnect_error(last_prob.win32_error):
                    disconnected = True

            if not ok and gap < 0 and not hard_failure and not disconnected:
                # Consolidate fragmented giant files into the largest available free gaps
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
                        prev_exts = _copy_extents(f.extents)
                        ok_s, prob_s = self.backend.move_file_vcn_slice(f, vcn, move_len, lg_gap)
                        _apply_extent_change(free_idx, None, f, prev_exts, zone)
                        if ok_s:
                            consolidated_any = True
                            vcn += move_len
                            rem -= move_len
                        else:
                            if prob_s is not None:
                                if win32_api.is_drive_disconnect_error(prob_s.win32_error):
                                    errors.append(prob_s)
                                    disconnected = True
                                    break
                                if _is_target_collision_error(prob_s.win32_error):
                                    free_idx.mark_allocated(lg_gap, move_len)
                                    continue
                                errors.append(prob_s)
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
                eta_s = _eta_seconds(elapsed, idx + 1, total_files)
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
                            old_extents=orig_exts if consolidated_any else None,
                        )
                    )
                continue

            if ok:
                moved_count += 1
                bytes_moved += f.size_bytes
            elif last_prob is not None and not hard_failure:
                # Every retry collided: report the last collision
                errors.append(last_prob)

            # progress_min_interval > 0 is only used by the zero-I/O preview, which needs no
            # per-move events; live runs pass 0 and therefore receive every move.
            if progress_cb and (
                progress_min_interval <= 0.0
                or idx == total_files - 1
                or (time.perf_counter() - last_prog_ts) >= progress_min_interval
            ):
                last_prog_ts = time.perf_counter()
                elapsed = max(0.05, last_prog_ts - t_start)
                speed_mb_s = (bytes_moved / (1024 * 1024)) / elapsed
                eta_s = _eta_seconds(elapsed, idx + 1, total_files)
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
                        old_extents=orig_exts if ok else None,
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

    def _recompute_block_meta(self, b: int, exact: bool = False) -> None:
        """Refresh block b after a change; drop it when empty.

        _block_max_end only prunes overlap queries, so after a removal it is kept as an upper
        bound instead of rescanning the whole block (that rescan was most of the planner's CPU).
        """
        blk = self._blocks[b]
        if not blk:
            self._blocks.pop(b)
            self._block_starts.pop(b)
            self._block_mins.pop(b)
            self._block_max_end.pop(b)
            return
        self._block_mins[b] = self._block_starts[b][0]
        if exact:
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
        self.add_extents(file_entry, file_entry.extents)

    def add_extents(self, file_entry: FileEntry, extents: list[Extent]) -> None:
        fid = file_entry.file_id
        for ext in extents:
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
                self._recompute_block_meta(b, exact=True)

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

        def group_key(f: FileEntry) -> object:
            return f.group

        moved_count = 0
        errors: list[ProblematicFile] = []

        # Suffix cluster sums so row alignment never pushes remaining files past total_clusters
        suffix_clusters = [0] * (total_files + 1)
        for i in range(total_files - 1, -1, -1):
            suffix_clusters[i] = suffix_clusters[i + 1] + movable[i].cluster_count

        total_clusters = vinfo.total_clusters
        free_idx = FreeSpaceIndex.from_bitmap_bytes(self.backend.get_bitmap_bytes(), total_clusters)
        _reserve_mft_zone(free_idx, vinfo)
        zone = _mft_zone_bounds(vinfo)
        locked_intervals = _build_immovable_intervals(free_idx, self.backend.files, vinfo)
        extent_idx = ExtentIndex(self.backend.files)

        slicing = _zone_slice_params(vinfo.bytes_per_cluster)

        # Plan the final layout before any I/O: occupants can then go straight to their own slot
        plan = _LayoutPlan()
        plan.final_end = _plan_whole_file_pass(
            movable,
            0,
            lambda f: f.group,
            suffix_clusters,
            locked_intervals,
            total_clusters,
            clusters_per_row,
            _GapTolerance(total_clusters, clusters_per_row),
            extent_idx,
            plan,
            set(),
            fill_holes=True,
            slicing=slicing,
        )
        tol = _GapTolerance(total_clusters, clusters_per_row)
        evac_reported: set[int] = set()
        # Free space the cursor jumped over in front of locked files, refilled first-fit by the
        # files that follow (at a category change only its whole rows carry over, so categories
        # never share a map row): whole-file packing otherwise left a hole before every locked
        # file a big file could not fit in front of, and the cursor ran off the end of the disk.
        holes: list[list[int]] = []

        t_start = time.perf_counter()
        last_prog_ts = 0.0
        cursor = 0
        prev_group: FileGroup | None = None
        disconnected = False
        moved_ids: set[int] = set()

        def emit_side_move(
            idx: int, cur: FileEntry, moved_f: FileEntry, old_exts: list[Extent], dst: int
        ) -> None:
            """Report an evacuation/temporary move so the live map stays in sync.

            current_file stays the file being placed: the occupant is not an optimization target.
            """
            nonlocal last_prog_ts
            if not progress_cb:
                return
            now = time.perf_counter()
            if progress_min_interval > 0.0 and (now - last_prog_ts) < progress_min_interval:
                return
            last_prog_ts = now
            elapsed = max(0.05, now - t_start)
            progress_cb(
                DefragProgress(
                    total_files=total_files,
                    processed_files=idx,
                    moved_files=len(moved_ids),
                    failed_files=len(errors),
                    bytes_moved=bytes_moved,
                    total_bytes_to_move=total_bytes,
                    current_file=cur.path,
                    source_lcn=old_exts[0].lcn if old_exts else -1,
                    target_lcn=dst,
                    speed_mb_s=(bytes_moved / (1024 * 1024)) / elapsed,
                    eta_seconds=_eta_seconds(elapsed, idx, total_files),
                    is_paused=False,
                    moved_file=moved_f,
                    old_extents=old_exts,
                )
            )

        def place_sliced(idx: int, f: FileEntry) -> str:
            """Lay a big file out in pieces between locked files from the cursor on.

            Returns "placed", "skip", "disc", or "whole" when no sliced layout applies (the
            caller then uses the whole-file path).
            """
            nonlocal cursor, moved_count, bytes_moved
            cl = f.cluster_count
            placed_end = cursor
            moved_any = False
            for attempt in range(8):
                runs = _zone_slices(locked_intervals, cursor, cl, total_clusters, slicing)
                if runs is None:
                    return "whole"
                end = runs[-1][0] + runs[-1][1]
                if attempt == 0:
                    if _matches_layout(f, runs):
                        _register_run_gaps(holes, locked_intervals, cursor, runs)
                        cursor = end
                        return "placed"
                    kept = tol.keep_whole(
                        movable, idx, cursor, locked_intervals, f.group,
                        run_fn=_hole_packer_run_fn(
                            movable, idx, cursor, holes, -1, group_key, locked_intervals,
                            suffix_clusters, total_clusters, clusters_per_row, slicing,
                        ),
                    )
                    if kept is not None:
                        cursor = kept
                        return "placed"
                again = False
                vcn = 0
                for r_start, r_len in runs:
                    if cancel_event and cancel_event.is_set():
                        cursor = max(cursor, placed_end)
                        return "skip"
                    r_end = r_start + r_len
                    if extract_vcn_slice_lcns(f.extents, vcn, r_len) == [(r_start, r_len)]:
                        vcn += r_len
                        placed_end = r_end
                        continue
                    # Other parts of f in this piece's window are parked first
                    if any(e.lcn >= 0 and e.lcn < r_end and e.lcn + e.length > r_start for e in f.extents):
                        old_self = _copy_extents(f.extents)
                        ok_s, errs_s, disc_s = _evacuate_self_overlap(
                            self.backend, f, r_start, r_end, free_idx, extent_idx,
                            total_clusters, zone, plan.final_end,
                        )
                        if _allocated_intervals(old_self) != _allocated_intervals(f.extents):
                            moved_any = True
                            emit_side_move(idx, f, f, old_self, f.start_lcn)
                        if disc_s:
                            errors.extend(errs_s)
                            return "disc"
                        if not ok_s:
                            errors.extend(errs_s)
                            cursor = max(cursor, placed_end)
                            return "skip"
                    for occ in extent_idx.find_overlapping(r_start, r_end, exclude_id=f.file_id):
                        status, old_occ, dst, prob_occ = _evacuate_occupant(
                            self.backend, occ, r_start, r_end, plan, free_idx, extent_idx,
                            total_clusters, zone,
                        )
                        if status == _EVAC_OK:
                            moved_ids.add(occ.file_id)
                            moved_count = len(moved_ids)
                            bytes_moved += occ.size_bytes
                            emit_side_move(idx, f, occ, old_occ, dst)
                            continue
                        if _allocated_intervals(old_occ) != _allocated_intervals(occ.extents):
                            emit_side_move(idx, f, occ, old_occ, occ.start_lcn)
                        if status == _EVAC_DISCONNECTED:
                            if prob_occ is not None:
                                errors.append(prob_occ)
                            return "disc"
                        if status == _EVAC_NO_SPACE and occ.file_id not in evac_reported:
                            evac_reported.add(occ.file_id)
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
                        elif status == _EVAC_FAILED and prob_occ is not None:
                            errors.append(prob_occ)
                        if status != _EVAC_RETRY:
                            # It stays where it is: lay the file out again around it
                            for e in occ.extents:
                                if e.lcn >= 0 and e.length > 0:
                                    _insert_merged_interval(locked_intervals, e.lcn, e.lcn + e.length)
                        again = True
                        break
                    if again:
                        break
                    if not free_idx.is_range_free(r_start, r_end):
                        occ_iv = free_idx.first_occupied_in(r_start, r_end)
                        blocked = occ_iv if occ_iv is not None else (r_start, r_end)
                        _insert_merged_interval(locked_intervals, blocked[0], blocked[1])
                        again = True
                        break
                    old_exts = _copy_extents(f.extents)
                    ok, prob = self.backend.move_file_vcn_slice(f, vcn, r_len, r_start)
                    _apply_extent_change(free_idx, extent_idx, f, old_exts, zone)
                    if ok:
                        moved_any = True
                        moved_ids.add(f.file_id)
                        moved_count = len(moved_ids)
                        emit_side_move(idx, f, f, old_exts, r_start)
                        vcn += r_len
                        placed_end = r_end
                        continue
                    if prob is not None and win32_api.is_drive_disconnect_error(prob.win32_error):
                        errors.append(prob)
                        return "disc"
                    if prob is not None and _is_target_collision_error(prob.win32_error):
                        free_idx.mark_allocated(r_start, r_len)
                        _insert_merged_interval(locked_intervals, r_start, r_end)
                        again = True
                        break
                    if prob is not None:
                        errors.append(prob)
                    cursor = max(cursor, placed_end)
                    return "skip"
                if again:
                    continue
                if moved_any:
                    bytes_moved += f.size_bytes
                _register_run_gaps(holes, locked_intervals, cursor, runs)
                cursor = end
                return "placed"
            cursor = max(cursor, placed_end)
            return "skip"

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
            if prev_group is not None and f.group != prev_group:
                _carry_holes_to_next_group(holes, clusters_per_row)
                if clusters_per_row > 0 and cursor % clusters_per_row != 0:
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

                # A hole skipped earlier in this group that fits f comes first
                hole_i = _first_fitting_hole(holes, cl)
                if hole_i >= 0 and _overlap_len(locked_intervals, holes[hole_i][0], holes[hole_i][0] + cl) > 0:
                    holes.pop(hole_i)  # an occupant turned out immovable since
                    continue
                in_hole = hole_i >= 0
                if in_hole:
                    win_start = holes[hole_i][0]
                else:
                    if cl >= slicing[0]:
                        sliced = place_sliced(idx, f)
                        if sliced == "placed":
                            placed_ok = True
                            break
                        if sliced == "disc":
                            disconnected = True
                            break
                        if sliced == "skip":
                            skip_file = True
                            break
                    # Advance cursor past any locked/system intervals
                    advanced = _advance_past_locked(locked_intervals, cursor, cl)
                    _register_skipped_holes(holes, locked_intervals, cursor, advanced)
                    cursor = advanced
                    if cursor + cl > total_clusters:
                        skip_file = True
                        break
                    win_start = cursor
                win_end = win_start + cl

                # Already in exact optimal contiguous position
                if len(f.extents) == 1 and f.extents[0].lcn == win_start:
                    if in_hole:
                        holes[hole_i][0] += cl
                        if holes[hole_i][0] >= holes[hole_i][1]:
                            holes.pop(hole_i)
                    else:
                        cursor += cl
                    placed_ok = True
                    break

                # Already ordered behind a small gap (e.g. a file in front was deleted): keep it
                if in_hole:
                    kept = tol.keep_whole(
                        movable, idx, win_start, locked_intervals, f.group, within=holes[hole_i][1],
                        run_fn=_hole_packer_run_fn(
                            movable, idx, cursor, holes, hole_i, group_key, locked_intervals,
                            suffix_clusters, total_clusters, clusters_per_row, slicing,
                        ),
                    )
                    if kept is not None:
                        holes[hole_i][0] = max(win_start, kept)
                        if holes[hole_i][0] >= holes[hole_i][1]:
                            holes.pop(hole_i)
                        placed_ok = True
                        break
                else:
                    kept = tol.keep_whole(
                        movable, idx, cursor, locked_intervals, f.group,
                        run_fn=_hole_packer_run_fn(
                            movable, idx, cursor, holes, -1, group_key, locked_intervals,
                            suffix_clusters, total_clusters, clusters_per_row, slicing,
                        ),
                    )
                    if kept is not None:
                        cursor = kept
                        placed_ok = True
                        break

                # Self-overlap guard: park only the parts of f that overlap its own target window
                if any(ext.lcn < win_end and (ext.lcn + ext.length) > win_start for ext in f.extents):
                    old_self = _copy_extents(f.extents)
                    ok_self, errs_self, disc_self = _evacuate_self_overlap(
                        self.backend, f, win_start, win_end, free_idx, extent_idx,
                        total_clusters, zone, plan.final_end,
                    )
                    if _allocated_intervals(old_self) != _allocated_intervals(f.extents):
                        moved_ids.add(f.file_id)
                        moved_count = len(moved_ids)
                        emit_side_move(idx, f, f, old_self, f.start_lcn)
                    if disc_self:
                        errors.extend(errs_self)
                        disconnected = True
                        break
                    if not ok_self:
                        hard = [e for e in errs_self if e.win32_error != 112]
                        if hard:
                            errors.extend(hard)
                            locked_intervals = _merge_intervals(
                                locked_intervals + [(e.lcn, e.lcn + e.length) for e in f.extents if e.lcn >= 0]
                            )
                            skip_file = True
                            break
                        if in_hole:
                            holes.pop(hole_i)
                            continue
                        # No room to park it: advance past self's overlapping extents
                        overlap_ends = [
                            ext.lcn + ext.length
                            for ext in f.extents
                            if ext.lcn >= 0 and ext.lcn < win_end and (ext.lcn + ext.length) > win_start
                        ]
                        cursor = max(overlap_ends) if overlap_ends else win_end
                        continue

                # Move movable occupants out of [win_start, win_end): to their own planned slot
                # when free, else past the packed area, else in chunks
                occupants = extent_idx.find_overlapping(win_start, win_end, exclude_id=f.file_id)
                blocked_retry = False
                for occ in occupants:
                    if cancel_event and cancel_event.is_set():
                        break
                    status, old_occ, dst, prob_occ = _evacuate_occupant(
                        self.backend, occ, win_start, win_end, plan, free_idx, extent_idx,
                        total_clusters, zone,
                    )
                    if status == _EVAC_OK:
                        moved_ids.add(occ.file_id)
                        moved_count = len(moved_ids)
                        bytes_moved += occ.size_bytes
                        emit_side_move(idx, f, occ, old_occ, dst)
                        continue
                    if _allocated_intervals(old_occ) != _allocated_intervals(occ.extents):
                        # Part of it did move before the failure: keep the live map truthful
                        emit_side_move(idx, f, occ, old_occ, occ.start_lcn)
                    if status == _EVAC_DISCONNECTED:
                        if prob_occ is not None:
                            errors.append(prob_occ)
                        disconnected = True
                        break
                    if status == _EVAC_RETRY:
                        # Stale bitmap at the evacuation target: retry the window with another gap
                        retries += 1
                        blocked_retry = True
                        break
                    if in_hole and status == _EVAC_NO_SPACE:
                        holes.pop(hole_i)
                        blocked_retry = True
                        break
                    if status == _EVAC_NO_SPACE:
                        if occ.file_id not in evac_reported:
                            evac_reported.add(occ.file_id)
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
                        overlap_ends = [
                            e.lcn + e.length
                            for e in occ.extents
                            if e.lcn >= 0 and e.lcn < win_end and (e.lcn + e.length) > win_start
                        ]
                        cursor = max(overlap_ends) if overlap_ends else win_end
                        blocked_retry = True
                        break
                    if prob_occ is not None:
                        errors.append(prob_occ)
                    # Treat immovable occupant as locked obstacle and advance cursor past it
                    for occ_s, occ_e in ((e.lcn, e.lcn + e.length) for e in occ.extents if e.lcn >= 0):
                        _insert_merged_interval(locked_intervals, occ_s, occ_e)
                    if in_hole:
                        holes.pop(hole_i)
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
                    if in_hole:
                        holes.pop(hole_i)
                    elif occ_iv is not None:
                        cursor = occ_iv[1]
                    else:
                        cursor = win_end
                    retries += 1
                    continue

                # Window [win_start, win_end) is now clear; place f!
                src_lcn = f.start_lcn
                old_exts = _copy_extents(f.extents)
                ok, prob = self.backend.move_file_to_lcn(f, win_start)
                _apply_extent_change(free_idx, extent_idx, f, old_exts, zone)
                if ok:
                    moved_ids.add(f.file_id)
                    moved_count = len(moved_ids)
                    bytes_moved += f.size_bytes
                    if in_hole:
                        holes[hole_i][0] += cl
                        if holes[hole_i][0] >= holes[hole_i][1]:
                            holes.pop(hole_i)
                    else:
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
                        eta_s = _eta_seconds(elapsed, idx + 1, total_files)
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
                        if in_hole:
                            holes.pop(hole_i)
                        else:
                            cursor = win_end
                        retries += 1
                        continue
                    if prob is not None:
                        errors.append(prob)
                    if in_hole:
                        holes.pop(hole_i)
                    else:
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
                        eta_seconds=_eta_seconds(elapsed, idx + 1, total_files),
                        is_paused=False,
                    )
                )

        # Fill the gaps left in front of kept runs with files from the end of the order
        backfilled = 0
        if tol.gaps and not disconnected and not (cancel_event and cancel_event.is_set()):

            def on_backfill(z: FileEntry, old: list[Extent], dst: int) -> None:
                nonlocal moved_count, bytes_moved, backfilled
                backfilled += 1
                moved_ids.add(z.file_id)
                moved_count = len(moved_ids)
                bytes_moved += z.size_bytes
                emit_side_move(total_files, z, z, old, dst)

            bf_errs, _ = _backfill_gaps(
                self.backend, movable, tol, free_idx, extent_idx, zone, on_backfill, cancel_event,
                key_of=lambda z: z.group,
            )
            errors.extend(bf_errs)

        if log_enabled:
            get_session_logger().info(
                "ZONE_OPT",
                f"Done moved={moved_count:,}/{total_files:,} bytes_gb={bytes_moved / (1024**3):.2f} "
                f"errors={len(errors)} kept_gaps={len(tol.gaps)} gap_cl={tol.used:,} backfilled={backfilled}",
            )
        return (moved_count, errors)

    @staticmethod
    def _advance_past_locked(
        locked_intervals: list[tuple[int, int]], cursor: int, length: int
    ) -> int:
        return _advance_past_locked(locked_intervals, cursor, length)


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
        zone = _mft_zone_bounds(vinfo)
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
        moved_place_ids: set[int] = set()
        evac_set: set[int] = set()
        disconnected = False

        def emit_side_move(cur: FileEntry, moved_f: FileEntry, old_exts: list[Extent]) -> None:
            """Report an evacuation (occupant or own overlapping slice) for the live map."""
            if not progress_cb:
                return
            elapsed = max(0.05, time.perf_counter() - t0)
            progress_cb(
                DefragProgress(
                    total_files=total_slices,
                    processed_files=processed_slices,
                    moved_files=len(moved_place_ids),
                    failed_files=len(report.errors),
                    bytes_moved=bytes_moved,
                    total_bytes_to_move=total_bytes,
                    current_file=cur.path,
                    source_lcn=old_exts[0].lcn if old_exts else -1,
                    target_lcn=moved_f.start_lcn,
                    speed_mb_s=(bytes_moved / (1024 * 1024)) / elapsed,
                    eta_seconds=_eta_seconds(elapsed, processed_slices, total_slices),
                    is_paused=False,
                    moved_file=moved_f,
                    old_extents=old_exts,
                )
            )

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
                                    moved_files=len(moved_place_ids),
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
                            prev_self = _copy_extents(f.extents)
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
                                zone=zone,
                            )
                            if ok_s:
                                emit_side_move(f, f, prev_self)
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
                                prev_occ = _copy_extents(occ.extents)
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
                                    zone=zone,
                                )
                                if errs_o:
                                    report.errors.extend(errs_o)
                                if disc_o:
                                    disconnected = True
                                    break
                                if ok_o:
                                    evac_set.add(occ.file_id)
                                    emit_side_move(f, occ, prev_occ)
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
                        old_exts_snapshot = _copy_extents(f.extents)
                        old_segs = extract_vcn_slice_lcns(f.extents, vcn, chunk_len)
                        src_lcn = old_segs[0][0] if old_segs else f.start_lcn
                        ok, prob = self.backend.move_file_vcn_slice(f, vcn, chunk_len, win_start)
                        _apply_extent_change(free_idx, extent_idx, f, old_exts_snapshot, zone)
                        if ok:
                            if first_placed_lcn is None:
                                first_placed_lcn = win_start
                            placed_set.add(f.file_id)
                            moved_place_ids.add(f.file_id)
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
                                        moved_files=len(moved_place_ids),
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

                    if (
                        not slice_done
                        and not disconnected
                        and not file_aborted
                        and not (cancel_event and cancel_event.is_set())
                    ):
                        report.errors.append(_slice_unplaced_error(f, vcn, want, cursor, last_prob))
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
            f"Done placed={len(report.placed_files)} slices={moved_slices} evac={len(report.evacuated_files)} "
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

        free_idx = FreeSpaceIndex.from_bitmap_bytes(self.backend.get_bitmap_bytes(), total_clusters)
        _reserve_mft_zone(free_idx, vinfo)
        zone = _mft_zone_bounds(vinfo)
        locked_intervals = _build_immovable_intervals(free_idx, self.backend.files, vinfo)
        extent_idx = ExtentIndex(self.backend.files)

        suffix_large = [0] * (len(large_files) + 1)
        for i in range(len(large_files) - 1, -1, -1):
            suffix_large[i] = suffix_large[i + 1] + large_files[i].cluster_count
        suffix_small = [0] * (len(small_files) + 1)
        for i in range(len(small_files) - 1, -1, -1):
            suffix_small[i] = suffix_small[i + 1] + small_files[i].cluster_count

        def _folder_key(f: FileEntry) -> str:
            return file_top[f.file_id] or file_sub[f.file_id]

        def _phase3_start(cur: int) -> int:
            if clusters_per_row > 0 and cur % clusters_per_row != 0 and small_files:
                next_row = ((cur // clusters_per_row) + 1) * clusters_per_row
                if next_row + suffix_small[0] <= total_clusters:
                    return next_row
            return cur

        # Plan all three phases before any I/O: where every file ends up, which small files are in
        # Phase 2's way (Phase 1 moves exactly those), and where the packed area will end
        plan = _LayoutPlan()
        plan_tol = _GapTolerance(total_clusters, clusters_per_row)
        planned: set[int] = set()
        plan.phase2_end = _plan_sliced_pass(
            large_files, _folder_key, suffix_large, locked_intervals, total_clusters,
            clusters_per_row, slice_clusters, plan_tol, extent_idx, plan, planned,
        )
        plan.final_end = _plan_whole_file_pass(
            small_files, _phase3_start(plan.phase2_end), _folder_key, suffix_small, locked_intervals,
            total_clusters, clusters_per_row, plan_tol, extent_idx, plan, planned,
        )
        big_zone_end = plan.phase2_end
        tol = _GapTolerance(total_clusters, clusters_per_row)

        small_to_evac = [f for f in small_files if f.file_id in plan.displaced]

        total_steps = len(small_to_evac) + len(large_files) + len(small_files)
        total_work_bytes = (
            sum(f.size_bytes for f in small_to_evac)
            + sum(f.size_bytes for f in large_files)
            + sum(f.size_bytes for f in small_files)
        )

        slog = get_session_logger()
        obs_clusters = sum(e - s for s, e in locked_intervals)
        max_gap_cl = free_idx.max_gap_length
        if log_enabled:
            slog.info(
                "3PHASE_PLAN",
                f"Drive={vinfo.drive_letter} total_cl={total_clusters:,} slice_cl={slice_clusters:,} "
                f"large_thresh={large_thresh_bytes // (1024*1024)}MB large_files={len(large_files):,} "
                f"small_files={len(small_files):,} small_evac={len(small_to_evac):,} "
                f"big_zone_end={big_zone_end:,} final_end={plan.final_end:,} planned_moves={len(plan.targets):,} "
                f"locked_iv={len(locked_intervals):,} (obs_cl={obs_clusters:,}) "
                f"free_gaps={free_idx.interval_count:,} max_gap_cl={max_gap_cl:,}",
            )

        t_start = time.perf_counter()
        last_log_ts = t_start
        last_prog_ts = 0.0
        processed_steps = 0
        moved_count = 0
        moved_ids: set[int] = set()
        bytes_moved = 0
        errors: list[ProblematicFile] = []
        disconnected = False

        def note_moved(file_entry: FileEntry) -> None:
            nonlocal moved_count
            moved_ids.add(file_entry.file_id)
            moved_count = len(moved_ids)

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
            eta_s = _eta_seconds(elapsed, processed_steps, total_steps)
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
            # Straight to its Phase 3 slot when free, else just past the planned packed area
            gap = plan.parking_spot(f, big_zone_end, total_clusters, free_idx)
            if gap >= 0:
                src_lcn = f.start_lcn
                old_exts = _copy_extents(f.extents)
                ok, prob = self.backend.move_file_to_lcn(f, gap)
                _apply_extent_change(free_idx, extent_idx, f, old_exts, zone)
                if ok:
                    note_moved(f)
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

            # Already in place, or ordered behind a small gap (a file in front was deleted): keep it
            kept = tol.keep_sliced(large_files, idx, cursor, locked_intervals, total_clusters, slice_clusters)
            if kept is not None:
                cursor = max(cursor, kept)
                processed_steps += 1
                continue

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
                        if self_ov:
                            # f sits a little behind its slot: move only as much as is free at
                            # the window start (a slide) instead of parking its own data at the
                            # far end of the disk and bringing it back
                            free_head = free_idx.free_intervals_in(win_start, win_end)
                            if free_head and free_head[0][0] == win_start and free_head[0][1] - win_start >= min_slice:
                                chunk_len = free_head[0][1] - win_start
                                win_end = win_start + chunk_len
                                self_ov = []
                        self_blocked = False
                        for ov_vcn, ov_len in self_ov:
                            prev_self = _copy_extents(f.extents)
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
                                zone=zone,
                                parking_floor=plan.final_end,
                            )
                            if ok_s:
                                note_moved(f)
                                emit_prog(f.path, prev_self[0].lcn if prev_self else -1, f.start_lcn, phase2,
                                          moved_f=f, old_exts=prev_self)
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
                            # Its own planned slot is free: one move instead of park-then-place
                            direct = plan.direct_target(occ, win_end, total_clusters, free_idx)
                            if direct >= 0:
                                prev_occ_exts = _copy_extents(occ.extents)
                                ok_d, prob_d = self.backend.move_file_to_lcn(occ, direct)
                                _apply_extent_change(free_idx, extent_idx, occ, prev_occ_exts, zone)
                                if ok_d:
                                    note_moved(occ)
                                    emit_prog(
                                        occ.path,
                                        prev_occ_exts[0].lcn if prev_occ_exts else -1,
                                        direct,
                                        phase2,
                                        moved_f=occ,
                                        old_exts=prev_occ_exts,
                                    )
                                    continue
                                if prob_d is not None and win32_api.is_drive_disconnect_error(prob_d.win32_error):
                                    errors.append(prob_d)
                                    disconnected = True
                                    break
                                if prob_d is not None and _is_target_collision_error(prob_d.win32_error):
                                    free_idx.mark_allocated(direct, occ.cluster_count)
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
                                    zone=zone,
                                    parking_floor=plan.final_end,
                                )
                                if errs_o:
                                    errors.extend(errs_o)
                                if disc_o:
                                    disconnected = True
                                    break
                                if ok_o:
                                    note_moved(occ)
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
                        old_exts_snap = _copy_extents(f.extents)
                        old_segs = extract_vcn_slice_lcns(f.extents, vcn, chunk_len)
                        src_lcn = old_segs[0][0] if old_segs else f.start_lcn
                        ok, prob = self.backend.move_file_vcn_slice(f, vcn, chunk_len, win_start)
                        _apply_extent_change(free_idx, extent_idx, f, old_exts_snap, zone)
                        if ok:
                            note_moved(f)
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

                    if (
                        not slice_done
                        and not disconnected
                        and not file_aborted
                        and not (cancel_event and cancel_event.is_set())
                    ):
                        errors.append(_slice_unplaced_error(f, vcn, want, cursor, last_prob))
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
        cursor = _phase3_start(cursor)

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
                cursor = _advance_past_locked(locked_intervals, cursor, cl)
                if cursor + cl > total_clusters:
                    skip_file = True
                    break

                if len(f.extents) == 1 and f.extents[0].lcn == cursor:
                    cursor += cl
                    placed_ok = True
                    processed_steps += 1
                    break

                # Ordered behind a small gap (a file in front was deleted) or backfilled tail: keep it
                kept = tol.keep_whole(small_files, idx, cursor, locked_intervals, cur_top)
                if kept is not None:
                    cursor = kept
                    placed_ok = True
                    processed_steps += 1
                    break

                win_start = cursor
                win_end = cursor + cl

                # Park only the parts of f that overlap its own target window
                if any(ext.lcn < win_end and (ext.lcn + ext.length) > win_start for ext in f.extents):
                    old_self = _copy_extents(f.extents)
                    ok_self, errs_self, disc_self = _evacuate_self_overlap(
                        self.backend, f, win_start, win_end, free_idx, extent_idx,
                        total_clusters, zone, plan.final_end,
                    )
                    if _allocated_intervals(old_self) != _allocated_intervals(f.extents):
                        note_moved(f)
                        emit_prog(f.path, old_self[0].lcn if old_self else -1, f.start_lcn, phase3,
                                  moved_f=f, old_exts=old_self)
                    if disc_self:
                        errors.extend(errs_self)
                        disconnected = True
                        break
                    if not ok_self:
                        hard = [e for e in errs_self if e.win32_error != 112]
                        if hard:
                            errors.extend(hard)
                            skip_file = True
                            break
                        overlap_ends = [
                            ext.lcn + ext.length
                            for ext in f.extents
                            if ext.lcn >= 0 and ext.lcn < win_end and (ext.lcn + ext.length) > win_start
                        ]
                        cursor = max(overlap_ends) if overlap_ends else win_end
                        continue

                # Occupants: to their own planned slot when free, else past the packed area,
                # else (no single gap fits) only their overlapping parts in chunks
                occupants = extent_idx.find_overlapping(win_start, win_end, exclude_id=f.file_id)
                blocked_retry = False
                for occ in occupants:
                    status, old_occ, dst, prob_o = _evacuate_occupant(
                        self.backend, occ, win_start, win_end, plan, free_idx, extent_idx,
                        total_clusters, zone,
                    )
                    if status == _EVAC_OK:
                        note_moved(occ)
                        emit_prog(occ.path, old_occ[0].lcn if old_occ else -1, dst, phase3, moved_f=occ, old_exts=old_occ)
                        continue
                    if _allocated_intervals(old_occ) != _allocated_intervals(occ.extents):
                        emit_prog(occ.path, old_occ[0].lcn if old_occ else -1, occ.start_lcn, phase3,
                                  moved_f=occ, old_exts=old_occ)
                    if status == _EVAC_DISCONNECTED:
                        if prob_o is not None:
                            errors.append(prob_o)
                        disconnected = True
                        break
                    if status == _EVAC_RETRY:
                        # Stale bitmap at the evacuation target: retry the window with another gap
                        retries += 1
                        blocked_retry = True
                        break
                    if status == _EVAC_NO_SPACE:
                        overlap_ends = [
                            e.lcn + e.length
                            for e in occ.extents
                            if e.lcn >= 0 and e.lcn < win_end and (e.lcn + e.length) > win_start
                        ]
                        cursor = max(overlap_ends) if overlap_ends else win_end
                        blocked_retry = True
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
                old_exts = _copy_extents(f.extents)
                ok, prob = self.backend.move_file_to_lcn(f, cursor)
                _apply_extent_change(free_idx, extent_idx, f, old_exts, zone)
                if ok:
                    note_moved(f)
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
                    old_exts = _copy_extents(f.extents)
                    ok_fb, prob_fb = self.backend.move_file_to_lcn(f, gap)
                    _apply_extent_change(free_idx, extent_idx, f, old_exts, zone)
                    if ok_fb:
                        note_moved(f)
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

        # Fill the gaps kept in front of in-place runs (Phase 2's too) with the last files of the
        # whole order: backfilling a Phase 2 gap with the last large files would only move the
        # hole to where Phase 3 starts, and closing that rewrote every small file behind it
        if tol.gaps and not disconnected and not (cancel_event and cancel_event.is_set()):

            def on_backfill(z: FileEntry, old: list[Extent], dst: int) -> None:
                nonlocal bytes_moved
                note_moved(z)
                bytes_moved += z.size_bytes
                emit_prog(z.path, old[0].lcn if old else -1, dst, phase3, moved_f=z, old_exts=old)

            bf_errs, _ = _backfill_gaps(
                self.backend, small_files if small_files else large_files, tol, free_idx, extent_idx,
                zone, on_backfill, cancel_event,
            )
            errors.extend(bf_errs)

        err_summary = dict(Counter(e.reason_code for e in errors).most_common(8))
        if log_enabled:
            slog.info(
                "3PHASE_DONE",
                f"moved={moved_count:,} bytes_gb={bytes_moved / (1024**3):.2f} "
                f"errors={len(errors):,} breakdown={err_summary} kept_gaps={len(tol.gaps)} gap_cl={tol.used:,} "
                f"elapsed={time.perf_counter() - t_start:.2f}s",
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


class _ProgressBatcher:
    """Coalesces engine progress into at most one Qt signal per interval without losing moves.

    Engines call it for every move; flooding the UI thread with one queued signal per file
    (hundreds of thousands on a real disk) freezes the window. Moves are accumulated with a
    snapshot of the new extents and delivered together in `DefragProgress.moved_batch`.
    """

    def __init__(self, emit: Callable[[DefragProgress], None], interval_s: float = 0.05) -> None:
        self._emit = emit
        self._interval = interval_s
        self._pending: list[tuple[FileEntry, list[Extent], list[Extent]]] = []
        self._latest: DefragProgress | None = None
        self._last_emit = 0.0

    def __call__(self, p: DefragProgress) -> None:
        if p.moved_file is not None and p.old_extents is not None:
            self._pending.append(
                (p.moved_file, p.old_extents, [Extent(e.vcn, e.lcn, e.length) for e in p.moved_file.extents])
            )
        self._latest = p
        now = time.perf_counter()
        if p.is_paused or (now - self._last_emit) >= self._interval:
            self._flush(now)

    def flush(self) -> None:
        self._flush(time.perf_counter())

    def _flush(self, now: float) -> None:
        p = self._latest
        if p is None:
            return
        batch = self._pending
        self._pending = []
        self._latest = None
        self._last_emit = now
        self._emit(replace(p, moved_file=None, old_extents=None, moved_batch=batch or None))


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
    finished_scan = Signal(object, bool)  # (VolumeInfo, cancelled -> file list is incomplete)
    failed = Signal(str)

    def __init__(self, backend: DiskBackend) -> None:
        super().__init__()
        self.backend = backend
        self.cancel_event = threading.Event()

    def cancel(self) -> None:
        self.cancel_event.set()

    def run(self) -> None:
        try:
            vinfo = self.backend.scan(
                progress_cb=lambda cur, tot, path, vi, bm: self.progress.emit(cur, tot, path, vi, bm),
                cancel_event=self.cancel_event,
            )
            self.finished_scan.emit(vinfo, self.cancel_event.is_set())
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
        self.cancel_event = threading.Event()

    def cancel(self) -> None:
        self.cancel_event.set()

    def run(self) -> None:
        try:
            planner = PlacementPlanner(self.backend, self.speed_model)
            last_status = [0.0]

            def on_status(txt: str) -> None:
                now = time.perf_counter()
                if now - last_status[0] >= 0.05:
                    last_status[0] = now
                    self.status_text.emit(txt)

            report = planner.place_files_at_lcn(
                label=self.label,
                files_to_place=self.files_to_place,
                target_lcn=self.target_lcn,
                target_row=self.target_row,
                target_col=self.target_col,
                mode=self.mode,
                progress_cb=on_status,
                cancel_event=self.cancel_event,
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
        batcher = _ProgressBatcher(self.progress.emit)
        try:
            if self.mode == DefragMode.SMART_3PHASE and self.target_files is None:
                moved, errs = SmartThreePhaseOptimizer(self.backend).run(
                    progress_cb=batcher,
                    pause_event=self.pause_event,
                    cancel_event=self.cancel_event,
                    clusters_per_row=self.clusters_per_row,
                )
            elif self.mode == DefragMode.ZONE_PACK_GROUPS and self.target_files is None:
                moved, errs = ZoneOptimizerExecutor(self.backend).run(
                    progress_cb=batcher,
                    pause_event=self.pause_event,
                    cancel_event=self.cancel_event,
                    clusters_per_row=self.clusters_per_row,
                )
            else:
                moved, errs = DefragExecutor(self.backend).run(
                    target_files=self.target_files,
                    progress_cb=batcher,
                    pause_event=self.pause_event,
                    cancel_event=self.cancel_event,
                    clusters_per_row=self.clusters_per_row,
                )
            batcher.flush()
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
        batcher = _ProgressBatcher(self.progress.emit)
        try:
            placer = SlidingWindowPlacer(self.backend, self.speed_model)
            report = placer.place_set_contiguously(
                label=self.label,
                files_to_place=self.files_to_place,
                target_lcn=self.target_lcn,
                target_row=self.target_row,
                target_col=self.target_col,
                progress_cb=batcher,
                pause_event=self.pause_event,
                cancel_event=self.cancel_event,
            )
            batcher.flush()
            try:
                bm: bytes | None = self.backend.get_bitmap_bytes()
            except Exception:
                bm = None
            self.finished_place.emit(report, bm)
        except Exception as exc:
            self.failed.emit(str(exc))


class MeasureWorker(QThread):
    """Runs an unbuffered read-speed test off the UI thread (a large file can take seconds)."""

    finished_measure = Signal(object, object)  # (FileEntry, float | None)
    failed = Signal(str)

    def __init__(self, backend: DiskBackend, file_entry: FileEntry) -> None:
        super().__init__()
        self.backend = backend
        self.file_entry = file_entry

    def run(self) -> None:
        try:
            self.finished_measure.emit(self.file_entry, self.backend.measure_read_speed(self.file_entry))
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
