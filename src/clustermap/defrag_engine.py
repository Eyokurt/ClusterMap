"""Placement planner, transparent defragmenter, live bitmap watcher, and Qt workers."""

from __future__ import annotations

from dataclasses import replace
import threading
import time
from typing import Callable

import numpy as np
from PySide6.QtCore import QThread, Signal

from clustermap.disk_backend import DiskBackend, SimulatedHddBackend
from clustermap.models import (
    DefragProgress,
    Extent,
    FileEntry,
    MoveMode,
    MoveOperationReport,
    ProblematicFile,
    VolumeInfo,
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


def find_free_runs(bitmap: np.ndarray, min_length: int) -> list[tuple[int, int]]:
    """Return list of (start_lcn, length) for all contiguous free runs >= min_length."""
    if min_length <= 0 or len(bitmap) < min_length:
        return []
    free_mask = bitmap == 0
    padded = np.concatenate(([False], free_mask, [False]))
    diffs = np.diff(padded.astype(np.int8))
    starts = np.where(diffs == 1)[0]
    ends = np.where(diffs == -1)[0]
    runs: list[tuple[int, int]] = []
    for s, e in zip(starts, ends):
        length = int(e - s)
        if length >= min_length:
            runs.append((int(s), length))
    return runs


def find_nearest_free_gap(
    bitmap: np.ndarray,
    length: int,
    preferred_lcn: int,
    forbidden_range: tuple[int, int] | None = None,
) -> int:
    """Find contiguous free gap of `length` clusters closest to `preferred_lcn`."""
    runs = find_free_runs(bitmap, length)
    if not runs:
        return -1

    best_lcn = -1
    best_dist = 10**18
    for s, run_len in runs:
        e = s + run_len
        if forbidden_range is not None:
            f_start, f_end = forbidden_range
            # Check segments outside forbidden_range
            candidates: list[int] = []
            left_end = min(e, f_start)
            if left_end - s >= length:
                max_cand = left_end - length
                cand = max(s, min(preferred_lcn, max_cand))
                candidates.append(cand)
            right_start = max(s, f_end)
            if e - right_start >= length:
                min_cand = right_start
                max_cand = e - length
                cand = max(min_cand, min(preferred_lcn, max_cand))
                candidates.append(cand)
        else:
            max_cand = e - length
            candidates = [max(s, min(preferred_lcn, max_cand))]

        for cand in candidates:
            dist = abs(cand - preferred_lcn)
            if dist < best_dist:
                best_dist = dist
                best_lcn = cand

    return best_lcn


def _build_locked_mask(files: list[FileEntry], total_clusters: int) -> np.ndarray:
    """Mark all clusters belonging to locked or system files."""
    locked = np.zeros(total_clusters, dtype=np.uint8)
    for f in files:
        if f.is_locked or f.is_system:
            for ext in f.extents:
                if ext.lcn >= 0 and ext.length > 0:
                    end = min(total_clusters, ext.lcn + ext.length)
                    locked[ext.lcn : end] = 1
    return locked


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

        prev_snapshot = _snapshot_files(movable)
        total_clusters = vinfo.total_clusters
        needed = sum(f.cluster_count for f in movable)
        clamped_target = max(0, min(target_lcn, max(0, total_clusters - needed)))

        bitmap = _unpack_bitmap_array(self.backend.get_bitmap_bytes(), total_clusters)
        locked_mask = _build_locked_mask(self.backend.files, total_clusters)

        if mode == MoveMode.NEAREST_FREE_GAP:
            # Treat clusters of files being moved as freeable? Only search existing free runs
            actual_lcn = find_nearest_free_gap(bitmap, needed, clamped_target)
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
            # EVACUATE_AND_PLACE: find closest window without locked/system obstacles
            actual_lcn = self._find_unblocked_window(locked_mask, clamped_target, needed, total_clusters)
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

            # Find all movable occupants overlapping [window_start, window_end)
            occupants: list[FileEntry] = []
            for f in self.backend.files:
                if f.file_id in moving_ids:
                    continue
                for ext in f.extents:
                    if ext.lcn < window_end and (ext.lcn + ext.length) > window_start:
                        occupants.append(f)
                        break

            # Reserve window visually in working bitmap so occupants don't get placed inside it
            evac_hint = min(total_clusters - 1, max(window_end, int(total_clusters * 0.55)))
            for occ in occupants:
                if progress_cb:
                    progress_cb(f"Tahliye ediliyor: {occ.name}")
                gap = find_nearest_free_gap(
                    bitmap,
                    occ.cluster_count,
                    evac_hint,
                    forbidden_range=(window_start, window_end),
                )
                if gap < 0:
                    # Try anywhere outside forbidden_range
                    gap = find_nearest_free_gap(
                        bitmap,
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
                        bitmap[e.lcn : e.lcn + e.length] = 0
                    bitmap[gap : gap + occ.cluster_count] = 1
                    report.evacuated_files.append(occ)
                elif prob is not None:
                    report.errors.append(prob)

        # Now place each movable file sequentially starting at actual_lcn
        cursor = actual_lcn
        for f in movable:
            if progress_cb:
                progress_cb(f"Yerleştiriliyor: {f.name}")
            # If file is already at exact contiguous position, skip move
            if len(f.extents) == 1 and f.extents[0].lcn == cursor:
                report.placed_files.append(f)
                cursor += f.cluster_count
                continue

            # Clear file's own current bits before checking/moving in case target overlaps self
            old_exts = [Extent(e.vcn, e.lcn, e.length) for e in f.extents]
            ok, prob = self.backend.move_file_to_lcn(f, cursor)
            if ok:
                for e in old_exts:
                    bitmap[e.lcn : e.lcn + e.length] = 0
                bitmap[cursor : cursor + f.cluster_count] = 1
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

    @staticmethod
    def _find_unblocked_window(
        locked_mask: np.ndarray, preferred_lcn: int, length: int, total_clusters: int
    ) -> int:
        if length <= 0 or length > total_clusters:
            return -1
        if not np.any(locked_mask[preferred_lcn : preferred_lcn + length]):
            return preferred_lcn
        # Search free runs in (locked_mask == 0)
        return find_nearest_free_gap(locked_mask, length, preferred_lcn)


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
    ) -> tuple[int, list[ProblematicFile]]:
        vinfo = self.backend.volume_info
        if vinfo is None:
            return (0, [])

        candidates = target_files if target_files is not None else self.backend.files
        frag_files = [
            f for f in candidates if f.is_fragmented and not f.is_locked and not f.is_system and f.cluster_count > 0
        ]
        # Defragment smaller files first for quick wins and opening larger gaps
        frag_files.sort(key=lambda f: f.cluster_count)

        total_files = len(frag_files)
        total_bytes = sum(f.size_bytes for f in frag_files)
        bytes_moved = 0
        moved_count = 0
        errors: list[ProblematicFile] = []

        bitmap = _unpack_bitmap_array(self.backend.get_bitmap_bytes(), vinfo.total_clusters)
        t_start = time.perf_counter()

        for idx, f in enumerate(frag_files):
            if cancel_event and cancel_event.is_set():
                break
            while pause_event and pause_event.is_set():
                if cancel_event and cancel_event.is_set():
                    break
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
                time.sleep(0.15)

            if cancel_event and cancel_event.is_set():
                break

            src_lcn = f.start_lcn
            # Prefer outer zone for executables/docs, mid zone for others
            gap = find_nearest_free_gap(bitmap, f.cluster_count, 0)
            if gap < 0:
                prob = ProblematicFile(
                    path=f.path,
                    size_bytes=f.size_bytes,
                    fragments=f.fragment_count,
                    win32_error=112,
                    reason_code="YETERSIZ_BOS_ALAN",
                    reason_detail="Dosyayı tek parça birleştirmek için yeterli bitişik boş alan yok.",
                    lcn_start=src_lcn,
                )
                errors.append(prob)
                continue

            old_exts = [Extent(e.vcn, e.lcn, e.length) for e in f.extents]
            ok, prob = self.backend.move_file_to_lcn(f, gap)
            if ok:
                for e in old_exts:
                    bitmap[e.lcn : e.lcn + e.length] = 0
                bitmap[gap : gap + f.cluster_count] = 1
                moved_count += 1
                bytes_moved += f.size_bytes
            elif prob is not None:
                errors.append(prob)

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
                        target_lcn=gap if ok else -1,
                        speed_mb_s=speed_mb_s,
                        eta_seconds=eta_s,
                        is_paused=False,
                    )
                )

        return (moved_count, errors)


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
    finished_place = Signal(object)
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
            self.finished_place.emit(report)
        except Exception as exc:
            self.failed.emit(str(exc))


class DefragWorker(QThread):
    """Background worker for transparent defragmentation."""

    progress = Signal(object)
    finished_defrag = Signal(int, object)
    failed = Signal(str)

    def __init__(self, backend: DiskBackend, target_files: list[FileEntry] | None = None) -> None:
        super().__init__()
        self.backend = backend
        self.target_files = target_files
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
            executor = DefragExecutor(self.backend)
            moved, errs = executor.run(
                target_files=self.target_files,
                progress_cb=lambda p: self.progress.emit(p),
                pause_event=self.pause_event,
                cancel_event=self.cancel_event,
            )
            self.finished_defrag.emit(moved, errs)
        except Exception as exc:
            self.failed.emit(str(exc))


class LiveWatcherWorker(QThread):
    """Polls volume bitmap periodically to visualize external (e.g., Windows Defrag) cluster changes."""

    bitmap_changed = Signal(bytes, object, object, float)  # (raw_bitmap, added_lcns, freed_lcns, mb_per_sec)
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
            prev_bits = _unpack_bitmap_array(self.backend.get_bitmap_bytes(), vinfo.total_clusters)
        except Exception as exc:
            self.status_error.emit(str(exc))
            return

        while not self.stop_event.wait(self.poll_interval_s):
            try:
                if isinstance(self.backend, SimulatedHddBackend):
                    self.backend.simulate_background_defrag_tick()
                raw = self.backend.get_bitmap_bytes()
                curr_bits = _unpack_bitmap_array(raw, vinfo.total_clusters)
                added_idx = np.where((prev_bits == 0) & (curr_bits == 1))[0]
                freed_idx = np.where((prev_bits == 1) & (curr_bits == 0))[0]
                changed_clusters = len(added_idx) + len(freed_idx)
                mb_s = (changed_clusters * vinfo.bytes_per_cluster / (1024 * 1024)) / self.poll_interval_s
                if changed_clusters > 0:
                    self.bitmap_changed.emit(raw, added_idx, freed_idx, mb_s)
                prev_bits = curr_bits
            except Exception as exc:
                self.status_error.emit(str(exc))
                break
