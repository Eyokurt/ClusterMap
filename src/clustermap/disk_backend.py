"""Disk backends: SimulatedHddBackend and WindowsNtfsBackend."""

from __future__ import annotations

from abc import ABC, abstractmethod
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import ntpath
import os
import random
import threading
import time
from typing import Callable

import numpy as np

from clustermap import mft_reader, win32_api
from clustermap.models import (
    Extent,
    FileEntry,
    FileGroup,
    ProblematicFile,
    VolumeInfo,
    apply_slice_move_to_extents,
    classify_file,
    extract_vcn_slice_lcns,
    get_allocated_vcn_spans,
    is_recycle_bin_path,
)
from clustermap.speed_model import HddSpeedModel

ScanProgressCallback = Callable[[int, int, str, VolumeInfo | None, bytes | None], None]

# Win32 errors that mean "the file is in use / not accessible" (a real lock), as opposed to
# errors such as ERROR_FILE_NOT_FOUND where the file simply vanished during the scan.
_LOCK_ERRORS = frozenset({5, 32, 33, 1314})
_ERROR_ACCESS_DENIED = 5
_ERROR_ALREADY_EXISTS = 183


class DiskBackend(ABC):
    """Abstract interface for scanning, inspecting, and relocating disk clusters."""

    @property
    @abstractmethod
    def volume_info(self) -> VolumeInfo | None:
        ...

    @property
    @abstractmethod
    def files(self) -> list[FileEntry]:
        ...

    @property
    @abstractmethod
    def problematic_files(self) -> list[ProblematicFile]:
        ...

    @abstractmethod
    def scan(
        self,
        progress_cb: ScanProgressCallback | None = None,
        cancel_event: threading.Event | None = None,
    ) -> VolumeInfo:
        ...

    @abstractmethod
    def get_bitmap_bytes(self) -> bytes:
        ...

    @abstractmethod
    def move_file_to_lcn(
        self, file_entry: FileEntry, target_lcn: int
    ) -> tuple[bool, ProblematicFile | None]:
        ...

    def move_file_vcn_slice(
        self,
        file_entry: FileEntry,
        start_vcn: int,
        cluster_count: int,
        target_lcn: int,
    ) -> tuple[bool, ProblematicFile | None]:
        """Move a single VCN slice [start_vcn, start_vcn + cluster_count) to target_lcn."""
        if start_vcn == 0 and cluster_count == file_entry.cluster_count:
            return self.move_file_to_lcn(file_entry, target_lcn)
        return (False, None)

    @abstractmethod
    def measure_read_speed(self, file_entry: FileEntry) -> float | None:
        ...

    def empty_recycle_bin(self) -> tuple[bool, str]:
        """Empty the Recycle Bin on this volume."""
        return (False, "Bu sürücü türünde çöp kutusu temizleme desteklenmiyor.")

    def close(self) -> None:
        """Release any open OS handles."""
        return None


class SimulatedHddBackend(DiskBackend):
    """Deterministic simulated 7200 RPM HDD with real cluster bitmap and collision tracking."""

    def __init__(self, drive_letter: str = "SIM:", seed: int = 42) -> None:
        self._drive_letter = drive_letter
        self._seed = seed
        self._total_clusters = 262_144
        self._bytes_per_cluster = 65_536  # 64 KB -> ~17.18 GB exact cluster math
        self._bitmap = np.zeros(self._total_clusters, dtype=np.uint8)
        self._owner = np.full(self._total_clusters, -1, dtype=np.int32)
        self._files: list[FileEntry] = []
        self._file_by_id: dict[int, FileEntry] = {}
        self._problematic: list[ProblematicFile] = []
        self._volume_info: VolumeInfo | None = None
        self._rng = random.Random(seed)
        # Re-entrant: scan() reports progress (incl. get_bitmap_bytes()) while holding the lock
        self._lock = threading.RLock()
        self._enforce_mft_zone: bool = False

    @property
    def volume_info(self) -> VolumeInfo | None:
        return self._volume_info

    @property
    def files(self) -> list[FileEntry]:
        return self._files

    @property
    def problematic_files(self) -> list[ProblematicFile]:
        return self._problematic

    def _allocate_range(self, file_id: int, lcn: int, length: int) -> bool:
        if lcn < 0 or lcn + length > self._total_clusters:
            return False
        if np.any(self._bitmap[lcn : lcn + length]):
            return False
        self._bitmap[lcn : lcn + length] = 1
        self._owner[lcn : lcn + length] = file_id
        return True

    def seed_unmapped_clusters(self, start_lcn: int, length: int) -> None:
        """Mark [start_lcn, start_lcn + length) occupied in bitmap without a FileEntry owner."""
        with self._lock:
            end_lcn = min(self._total_clusters, max(0, start_lcn + length))
            s = max(0, start_lcn)
            if end_lcn <= s:
                return
            self._bitmap[s:end_lcn] = 1
            self._owner[s:end_lcn] = -1
            if self._volume_info is not None:
                used_cl = int(np.count_nonzero(self._bitmap))
                self._volume_info.free_bytes = (
                    self._total_clusters - used_cl
                ) * self._bytes_per_cluster

    def _check_target_obstacles(
        self, file_entry: FileEntry, target_lcn: int, cl: int
    ) -> ProblematicFile | None:
        """Reject moves into unmapped occupied bitmap clusters or enforced $MFT zone."""
        t_end = target_lcn + cl
        if self._enforce_mft_zone and self._volume_info is not None:
            mz_s = self._volume_info.mft_zone_start
            mz_e = self._volume_info.mft_zone_end
            if 0 <= mz_s < mz_e and target_lcn < mz_e and t_end > mz_s:
                code_str, detail = win32_api.describe_win32_error(87)
                return ProblematicFile(
                    path=file_entry.path,
                    size_bytes=file_entry.size_bytes,
                    fragments=file_entry.fragment_count,
                    win32_error=87,
                    reason_code=code_str,
                    reason_detail=f"Hedef $MFT bölgesi [{mz_s}, {mz_e}) ile çakışıyor: {detail}",
                    lcn_start=target_lcn,
                )
        bm_slice = self._bitmap[target_lcn:t_end]
        own_slice = self._owner[target_lcn:t_end]
        if np.any((bm_slice == 1) & (own_slice == -1)):
            code_str, detail = win32_api.describe_win32_error(183)
            return ProblematicFile(
                path=file_entry.path,
                size_bytes=file_entry.size_bytes,
                fragments=file_entry.fragment_count,
                win32_error=183,
                reason_code=code_str,
                reason_detail=f"Hedef bölgede eşlenmemiş NTFS meta/dizin kümesi var: {detail}",
                lcn_start=target_lcn,
            )
        return None

    def _check_target_allocated(
        self, file_entry: FileEntry, target_lcn: int, cl: int
    ) -> ProblematicFile | None:
        """Reject targets containing any allocated cluster, including the file's own clusters.

        FSCTL_MOVE_FILE requires a completely free destination, so a move that overlaps the
        file's current location fails on real NTFS as well.
        """
        if cl <= 0 or not np.any(self._bitmap[target_lcn : target_lcn + cl]):
            return None
        owners = self._owner[target_lcn : target_lcn + cl]
        own = bool(np.any(owners == file_entry.file_id))
        code_str, detail = win32_api.describe_win32_error(183)
        reason = (
            f"Hedef bölge dosyanın kendi kümeleriyle çakışıyor: {detail}"
            if own
            else detail
        )
        return ProblematicFile(
            path=file_entry.path,
            size_bytes=file_entry.size_bytes,
            fragments=file_entry.fragment_count,
            win32_error=183,
            reason_code=code_str,
            reason_detail=reason,
            lcn_start=target_lcn,
        )

    def _find_free_gap(self, length: int, start_hint: int = 0) -> int:
        """Find first contiguous free run of `length` clusters starting at `start_hint`."""
        free = self._bitmap == 0
        if start_hint > 0:
            idx = self._find_gap_in_slice(free[start_hint:], length)
            if idx >= 0:
                return start_hint + idx
        return self._find_gap_in_slice(free, length)

    @staticmethod
    def _find_gap_in_slice(free_mask: np.ndarray, length: int) -> int:
        if length <= 0 or len(free_mask) < length:
            return -1
        # Fast run-length scan using padded diff
        padded = np.concatenate(([False], free_mask, [False]))
        diffs = np.diff(padded.astype(np.int8))
        starts = np.where(diffs == 1)[0]
        ends = np.where(diffs == -1)[0]
        lengths = ends - starts
        valid = np.where(lengths >= length)[0]
        if len(valid) == 0:
            return -1
        return int(starts[valid[0]])

    def scan(
        self,
        progress_cb: ScanProgressCallback | None = None,
        cancel_event: threading.Event | None = None,
    ) -> VolumeInfo:
        with self._lock:
            self._rng = random.Random(self._seed)
            self._bitmap.fill(0)
            self._owner.fill(-1)
            self._files.clear()
            self._file_by_id.clear()
            self._problematic.clear()

            total_bytes = self._total_clusters * self._bytes_per_cluster
            mft_start = int(self._total_clusters * 0.12)
            mft_end = int(self._total_clusters * 0.15)
            vinfo = VolumeInfo(
                drive_letter=self._drive_letter,
                label="Simülasyon HDD (Demo)",
                filesystem="NTFS",
                total_bytes=total_bytes,
                free_bytes=total_bytes,
                bytes_per_cluster=self._bytes_per_cluster,
                total_clusters=self._total_clusters,
                mft_start_lcn=mft_start,
                mft_zone_start=mft_start,
                mft_zone_end=mft_end,
                is_ssd=False,
                is_simulated=True,
                rpm_estimate=7200,
            )
            self._volume_info = vinfo

            next_id = 1

            def add_fixed_file(
                path: str,
                lcn: int,
                clusters: int,
                is_system: bool = False,
                is_locked: bool = False,
                lock_reason: str = "",
            ) -> None:
                nonlocal next_id
                if not self._allocate_range(next_id, lcn, clusters):
                    return
                grp = classify_file(path, is_system=is_system, is_locked=is_locked)
                entry = FileEntry(
                    file_id=next_id,
                    path=path,
                    name=ntpath.basename(path),
                    size_bytes=clusters * self._bytes_per_cluster,
                    cluster_count=clusters,
                    extents=[Extent(vcn=0, lcn=lcn, length=clusters)],
                    group=grp,
                    is_locked=is_locked,
                    is_system=is_system,
                    lock_reason=lock_reason,
                )
                self._files.append(entry)
                self._file_by_id[next_id] = entry
                if is_locked:
                    self._problematic.append(
                        ProblematicFile(
                            path=path,
                            size_bytes=entry.size_bytes,
                            fragments=1,
                            win32_error=32 if not is_system else 5,
                            reason_code="SISTEM_KILIDI" if is_system else "DOSYA_KULLANIMDA",
                            reason_detail=lock_reason or "Dosya sistem tarafından kilitli.",
                            lcn_start=lcn,
                        )
                    )
                next_id += 1

            # Seed MFT & locked system files
            add_fixed_file(
                "SIM:\\$MFT",
                mft_start,
                2800,
                is_system=True,
                is_locked=True,
                lock_reason="NTFS Ana Dosya Tablosu ($MFT) taşınamaz.",
            )
            add_fixed_file(
                "SIM:\\pagefile.sys",
                int(self._total_clusters * 0.04),
                6400,
                is_system=True,
                is_locked=True,
                lock_reason="Windows sanal bellek dosyası aktif kullanımda.",
            )
            add_fixed_file(
                "SIM:\\hiberfil.sys",
                int(self._total_clusters * 0.45),
                4800,
                is_system=True,
                is_locked=True,
                lock_reason="Hazırda bekletme dosyası çekirdek tarafından kilitli.",
            )
            add_fixed_file(
                "SIM:\\Windows\\System32\\ntoskrnl.exe",
                int(self._total_clusters * 0.08),
                420,
                is_system=False,
                is_locked=True,
                lock_reason="Çekirdek yürütülebilir dosyası kullanımda (Win32 Hata 32).",
            )

            templates: list[tuple[str, tuple[int, int], float]] = [
                # (dir_prefix_and_ext, (min_cl, max_cl), zone_hint)
                ("SIM:\\Apps\\DevSuite\\bin\\app_{i}.exe", (60, 260), 0.06),
                ("SIM:\\Apps\\Engine\\core_{i}.dll", (40, 200), 0.16),
                ("SIM:\\Games\\StarField\\data_{i}.pak", (350, 1600), 0.28),
                ("SIM:\\Games\\Archive\\backup_{i}.7z", (280, 1100), 0.55),
                ("SIM:\\Media\\4K_Footage\\clip_{i}.mkv", (380, 1700), 0.48),
                ("SIM:\\Media\\Music\\master_{i}.flac", (80, 300), 0.62),
                ("SIM:\\Design\\RawPhotos\\shot_{i}.psd", (120, 520), 0.35),
                ("SIM:\\Projects\\Repo\\module_{i}.py", (20, 100), 0.20),
                ("SIM:\\Docs\\Reports\\report_{i}.pdf", (25, 180), 0.68),
                ("SIM:\\Temp\\Cache\\blob_{i}.dat", (30, 180), 0.72),
            ]

            total_seed = 320
            for idx in range(total_seed):
                if cancel_event and cancel_event.is_set():
                    break
                tmpl, (cmin, cmax), zone_hint = templates[idx % len(templates)]
                path = tmpl.format(i=idx + 1)
                total_cl = self._rng.randint(cmin, cmax)

                # Make ~55 files noticeably fragmented (2 to 12 fragments)
                is_frag = idx % 8 == 0
                extents: list[Extent] = []
                if not is_frag:
                    hint_lcn = int(self._total_clusters * min(0.92, max(0.01, zone_hint + self._rng.uniform(-0.08, 0.12))))
                    lcn = self._find_free_gap(total_cl, hint_lcn)
                    if lcn >= 0 and self._allocate_range(next_id, lcn, total_cl):
                        extents.append(Extent(vcn=0, lcn=lcn, length=total_cl))
                else:
                    n_frags = self._rng.randint(3, 10)
                    remaining = total_cl
                    vcn = 0
                    for f_i in range(n_frags):
                        part = remaining if f_i == n_frags - 1 else max(8, remaining // (n_frags - f_i))
                        if part <= 0:
                            break
                        scatter_hint = int(self._total_clusters * self._rng.uniform(0.02, 0.88))
                        lcn = self._find_free_gap(part, scatter_hint)
                        if lcn >= 0 and self._allocate_range(next_id, lcn, part):
                            extents.append(Extent(vcn=vcn, lcn=lcn, length=part))
                            vcn += part
                            remaining -= part
                        else:
                            break

                if extents:
                    actual_cl = sum(e.length for e in extents)
                    entry = FileEntry(
                        file_id=next_id,
                        path=path,
                        name=ntpath.basename(path),
                        size_bytes=actual_cl * self._bytes_per_cluster,
                        cluster_count=actual_cl,
                        extents=extents,
                        group=classify_file(path),
                        is_locked=False,
                        is_system=False,
                    )
                    self._files.append(entry)
                    self._file_by_id[next_id] = entry
                    next_id += 1

                if progress_cb and (idx % 45 == 0 or idx == total_seed - 1):
                    used_cl = int(np.count_nonzero(self._bitmap))
                    vinfo.free_bytes = (self._total_clusters - used_cl) * self._bytes_per_cluster
                    progress_cb(idx + 1, total_seed, path, vinfo, self.get_bitmap_bytes())

            # Seed 6 realistic Recycle Bin files
            for r_idx in range(6):
                r_path = f"SIM:\\$RECYCLE.BIN\\S-1-5-21-demo\\$R_old_{r_idx + 1}.zip"
                r_cl = 180 + r_idx * 45
                r_lcn = self._find_free_gap(r_cl, int(self._total_clusters * (0.30 + r_idx * 0.08)))
                if r_lcn >= 0 and self._allocate_range(next_id, r_lcn, r_cl):
                    r_entry = FileEntry(
                        file_id=next_id,
                        path=r_path,
                        name=ntpath.basename(r_path),
                        size_bytes=r_cl * self._bytes_per_cluster,
                        cluster_count=r_cl,
                        extents=[Extent(vcn=0, lcn=r_lcn, length=r_cl)],
                        group=classify_file(r_path),
                        is_locked=False,
                        is_system=False,
                    )
                    self._files.append(r_entry)
                    self._file_by_id[next_id] = r_entry
                    next_id += 1

            used_cl = int(np.count_nonzero(self._bitmap))
            vinfo.free_bytes = (self._total_clusters - used_cl) * self._bytes_per_cluster
            return vinfo

    def get_bitmap_bytes(self) -> bytes:
        with self._lock:
            return np.packbits(self._bitmap, bitorder="little").tobytes()

    def get_cluster_owners_snapshot(self) -> np.ndarray:
        with self._lock:
            return self._owner.copy()

    def move_file_to_lcn(
        self, file_entry: FileEntry, target_lcn: int
    ) -> tuple[bool, ProblematicFile | None]:
        with self._lock:
            if file_entry.is_locked or file_entry.is_system:
                err_code = 5 if file_entry.is_system else 32
                code_str, detail = win32_api.describe_win32_error(err_code)
                prob = ProblematicFile(
                    path=file_entry.path,
                    size_bytes=file_entry.size_bytes,
                    fragments=file_entry.fragment_count,
                    win32_error=err_code,
                    reason_code=code_str,
                    reason_detail=file_entry.lock_reason or detail,
                    lcn_start=file_entry.start_lcn,
                )
                return (False, prob)

            cl = file_entry.cluster_count
            if target_lcn < 0 or target_lcn + cl > self._total_clusters:
                code_str, detail = win32_api.describe_win32_error(87)
                return (
                    False,
                    ProblematicFile(
                        path=file_entry.path,
                        size_bytes=file_entry.size_bytes,
                        fragments=file_entry.fragment_count,
                        win32_error=87,
                        reason_code=code_str,
                        reason_detail=detail,
                        lcn_start=file_entry.start_lcn,
                    ),
                )

            # Same order as DryRunBackend: MFT zone, unmapped clusters, then any allocated cluster
            obs_err = self._check_target_obstacles(file_entry, target_lcn, cl)
            if obs_err is None:
                obs_err = self._check_target_allocated(file_entry, target_lcn, cl)
            if obs_err is not None:
                return (False, obs_err)

            # Clear old extents and assign new contiguous extent
            for ext in file_entry.extents:
                self._bitmap[ext.lcn : ext.lcn + ext.length] = 0
                self._owner[ext.lcn : ext.lcn + ext.length] = -1

            self._bitmap[target_lcn : target_lcn + cl] = 1
            self._owner[target_lcn : target_lcn + cl] = file_entry.file_id
            file_entry.extents = [Extent(vcn=0, lcn=target_lcn, length=cl)]
            return (True, None)

    def move_file_vcn_slice(
        self,
        file_entry: FileEntry,
        start_vcn: int,
        cluster_count: int,
        target_lcn: int,
    ) -> tuple[bool, ProblematicFile | None]:
        if (
            start_vcn == 0
            and len(file_entry.extents) == 1
            and file_entry.extents[0].vcn == 0
            and file_entry.extents[0].lcn >= 0
            and cluster_count == file_entry.extents[0].length
        ):
            return self.move_file_to_lcn(file_entry, target_lcn)

        with self._lock:
            if file_entry.is_locked or file_entry.is_system:
                err_code = 5 if file_entry.is_system else 32
                code_str, detail = win32_api.describe_win32_error(err_code)
                return (
                    False,
                    ProblematicFile(
                        path=file_entry.path,
                        size_bytes=file_entry.size_bytes,
                        fragments=file_entry.fragment_count,
                        win32_error=err_code,
                        reason_code=code_str,
                        reason_detail=file_entry.lock_reason or detail,
                        lcn_start=file_entry.start_lcn,
                    ),
                )

            if cluster_count <= 0 or target_lcn < 0 or target_lcn + cluster_count > self._total_clusters:
                code_str, detail = win32_api.describe_win32_error(87)
                return (
                    False,
                    ProblematicFile(
                        path=file_entry.path,
                        size_bytes=file_entry.size_bytes,
                        fragments=file_entry.fragment_count,
                        win32_error=87,
                        reason_code=code_str,
                        reason_detail=detail,
                        lcn_start=target_lcn,
                    ),
                )

            old_segs = extract_vcn_slice_lcns(file_entry.extents, start_vcn, cluster_count)

            # NTFS only moves into free clusters: the slice's own clusters count as allocated too
            obs_err = self._check_target_obstacles(file_entry, target_lcn, cluster_count)
            if obs_err is None:
                obs_err = self._check_target_allocated(file_entry, target_lcn, cluster_count)
            if obs_err is not None:
                return (False, obs_err)

            for olcn, olen in old_segs:
                self._bitmap[olcn : olcn + olen] = 0
                self._owner[olcn : olcn + olen] = -1

            self._bitmap[target_lcn : target_lcn + cluster_count] = 1
            self._owner[target_lcn : target_lcn + cluster_count] = file_entry.file_id
            file_entry.extents = apply_slice_move_to_extents(
                file_entry.extents, start_vcn, cluster_count, target_lcn
            )
            return (True, None)

    def measure_read_speed(self, file_entry: FileEntry) -> float | None:
        if not self._volume_info:
            return None
        model = HddSpeedModel(rpm=self._volume_info.rpm_estimate)
        mb_s, _, _, _ = model.estimate_files_read_speed(
            [file_entry], self._total_clusters, self._bytes_per_cluster
        )
        # Small realistic variance (+/- 1.5%)
        jitter = self._rng.uniform(-0.015, 0.015)
        return max(1.0, mb_s * (1.0 + jitter))

    def empty_recycle_bin(self) -> tuple[bool, str]:
        with self._lock:
            removed = 0
            freed_cl = 0
            kept: list[FileEntry] = []
            for f in self._files:
                if is_recycle_bin_path(f.path):
                    for ext in f.extents:
                        self._bitmap[ext.lcn : ext.lcn + ext.length] = 0
                        self._owner[ext.lcn : ext.lcn + ext.length] = -1
                    freed_cl += f.cluster_count
                    self._file_by_id.pop(f.file_id, None)
                    removed += 1
                else:
                    kept.append(f)
            self._files = kept
            if self._volume_info is not None:
                used_cl = int(np.count_nonzero(self._bitmap))
                self._volume_info.free_bytes = (self._total_clusters - used_cl) * self._bytes_per_cluster
            return (True, f"Çöp kutusundan {removed} dosya silindi ({freed_cl:,} cluster boşaltıldı).")

    def simulate_background_defrag_tick(self) -> FileEntry | None:
        """Move one fragmented file to a contiguous gap to demonstrate live bitmap watching."""
        with self._lock:
            frag_files = [
                f for f in self._files if f.is_fragmented and not f.is_locked and not f.is_system
            ]
            if not frag_files:
                return None
            target = frag_files[0]
            gap = self._find_free_gap(target.cluster_count, 0)
            if gap < 0:
                return None
            for ext in target.extents:
                self._bitmap[ext.lcn : ext.lcn + ext.length] = 0
                self._owner[ext.lcn : ext.lcn + ext.length] = -1
            self._bitmap[gap : gap + target.cluster_count] = 1
            self._owner[gap : gap + target.cluster_count] = target.file_id
            target.extents = [Extent(vcn=0, lcn=gap, length=target.cluster_count)]
            return target


class WindowsNtfsBackend(DiskBackend):
    """Real Windows NTFS backend using official Kernel32 FSCTLs."""

    def __init__(self, drive_letter: str) -> None:
        self._drive_letter = drive_letter.rstrip("\\")
        self._vol_handle: int | None = None
        self._bitmap_handle: int | None = None
        self._vol_lock = threading.Lock()
        self._bitmap_lock = threading.Lock()
        self._volume_info: VolumeInfo | None = None
        self._files: list[FileEntry] = []
        self._problematic: list[ProblematicFile] = []
        self._bytes_moved_since_breath: int = 0
        self._closed = False

    @property
    def volume_info(self) -> VolumeInfo | None:
        return self._volume_info

    @property
    def files(self) -> list[FileEntry]:
        return self._files

    @property
    def problematic_files(self) -> list[ProblematicFile]:
        return self._problematic

    def _raise_if_closed(self) -> None:
        if self._closed:
            # ERROR_INVALID_HANDLE: never silently reopen the volume after close()
            raise OSError(6, f"{self._drive_letter} birimi kapatıldı; işlem iptal edildi.")

    def _ensure_handle(self) -> int:
        self._raise_if_closed()
        if self._vol_handle is None:
            self._vol_handle = win32_api.open_volume(self._drive_letter)
        return self._vol_handle

    def _ensure_bitmap_handle(self) -> int:
        self._raise_if_closed()
        if self._bitmap_handle is None:
            self._bitmap_handle = win32_api.open_volume(self._drive_letter)
        return self._bitmap_handle

    def close(self) -> None:
        self._closed = True
        with self._vol_lock:
            win32_api.close_handle(self._vol_handle)
            self._vol_handle = None
        with self._bitmap_lock:
            win32_api.close_handle(self._bitmap_handle)
            self._bitmap_handle = None

    def scan(
        self,
        progress_cb: ScanProgressCallback | None = None,
        cancel_event: threading.Event | None = None,
    ) -> VolumeInfo:
        # Build into local lists and publish at the end: the old lists stay intact (and
        # consistent) for anyone still holding them while the scan runs.
        handle = self._ensure_handle()
        ntfs = win32_api.get_ntfs_volume_data(handle)
        total_clusters = ntfs["total_clusters"]
        bytes_per_cluster = ntfs["bytes_per_cluster"]
        free_clusters = ntfs["free_clusters"]

        drives = {d.drive_letter.upper(): d for d in win32_api.list_real_drives()}
        summary = drives.get(self._drive_letter.upper())

        vinfo = VolumeInfo(
            drive_letter=self._drive_letter,
            label=summary.label if summary else "Yerel Disk",
            filesystem=summary.filesystem if summary else "NTFS",
            total_bytes=total_clusters * bytes_per_cluster,
            free_bytes=free_clusters * bytes_per_cluster,
            bytes_per_cluster=bytes_per_cluster,
            total_clusters=total_clusters,
            mft_start_lcn=ntfs["mft_start_lcn"],
            mft_zone_start=ntfs["mft_zone_start"],
            mft_zone_end=ntfs["mft_zone_end"],
            is_ssd=summary.is_ssd if summary else False,
            is_simulated=False,
            rpm_estimate=7200,
        )
        self._volume_info = vinfo

        _, _, bitmap_bytes = win32_api.get_volume_bitmap(handle, total_clusters)
        if progress_cb:
            progress_cb(0, 0, f"{self._drive_letter}\\ (Bitmap okundu, $MFT başlatılıyor...)", vinfo, bitmap_bytes)

        # Fast path: sequential read-only $MFT parsing (50-100x faster on NTFS)
        try:
            mft_files, mft_probs = mft_reader.read_mft_volume(
                handle,
                self._drive_letter,
                ntfs,
                progress_cb=progress_cb,
                cancel_event=cancel_event,
            )
            if mft_files or (cancel_event and cancel_event.is_set()):
                self._files = mft_files
                self._problematic = mft_probs
                if progress_cb and not (cancel_event and cancel_event.is_set()):
                    progress_cb(
                        len(mft_files),
                        len(mft_files),
                        f"{self._drive_letter}\\ ($MFT taraması tamamlandı)",
                        vinfo,
                        self.get_bitmap_bytes(),
                    )
                return vinfo
        except Exception as mft_exc:
            if progress_cb:
                progress_cb(
                    0,
                    0,
                    f"$MFT okunamadı ({mft_exc}), klasör taramasına geçiliyor...",
                    None,
                    None,
                )

        # Fallback path: multi-threaded scandir + FSCTL_GET_RETRIEVAL_POINTERS.
        # The extended-length root (\\?\X:\) lets scandir descend past MAX_PATH.
        files: list[FileEntry] = []
        problematic: list[ProblematicFile] = []
        root = win32_api.to_win32_path(f"{self._drive_letter}\\")
        stack = [root]
        pending_files: list[tuple[str, str, int]] = []

        def _record_os_error(path: str, exc: OSError, size_bytes: int = 0) -> None:
            err_no = getattr(exc, "winerror", None) or 5
            code_str, detail = win32_api.describe_win32_error(err_no)
            problematic.append(
                ProblematicFile(
                    path=win32_api.strip_extended_prefix(path),
                    size_bytes=size_bytes,
                    fragments=0,
                    win32_error=err_no,
                    reason_code=code_str,
                    reason_detail=detail,
                )
            )

        while stack:
            if cancel_event and cancel_event.is_set():
                break
            cur_dir = stack.pop()
            try:
                with os.scandir(cur_dir) as it:
                    for entry in it:
                        if cancel_event and cancel_event.is_set():
                            break
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                stack.append(entry.path)
                            elif entry.is_file(follow_symlinks=False):
                                sz = entry.stat(follow_symlinks=False).st_size
                                if sz > 0:
                                    pending_files.append(
                                        (win32_api.strip_extended_prefix(entry.path), entry.name, sz)
                                    )
                        except OSError as exc:
                            _record_os_error(entry.path, exc)
            except OSError as exc:
                _record_os_error(cur_dir, exc)

        total_pending = len(pending_files)
        next_id = 1
        scanned = 0

        def _query_one(item: tuple[str, str, int]) -> tuple[str, str, int, list[Extent], int | None]:
            fpath, fname, sz = item
            exts, err = win32_api.get_file_extents(fpath)
            return (fpath, fname, sz, exts, err)

        # Managed manually so a cancel drops queued queries instead of waiting for all of them
        pool = ThreadPoolExecutor(max_workers=8)
        try:
            for fpath, fname, size_bytes, extents, err in pool.map(_query_one, pending_files, chunksize=64):
                if cancel_event and cancel_event.is_set():
                    break
                scanned += 1
                if progress_cb and scanned % 250 == 0:
                    progress_cb(scanned, total_pending, fpath, None, None)
                is_locked = err is not None and err in _LOCK_ERRORS
                lock_reason = ""
                if err is not None:
                    code_str, detail = win32_api.describe_win32_error(err)
                    problematic.append(
                        ProblematicFile(
                            path=fpath,
                            size_bytes=size_bytes,
                            fragments=0,
                            win32_error=err,
                            reason_code=code_str,
                            reason_detail=detail,
                        )
                    )
                    if not is_locked:
                        # File vanished / unreadable for a non-lock reason: its clusters (if any)
                        # stay unmapped in the bitmap and are treated as immovable obstacles.
                        continue
                    lock_reason = detail
                cl_count = sum(e.length for e in extents)
                if cl_count == 0 and not is_locked:
                    continue
                lower_p = fpath.lower()
                is_sys = "\\windows\\" in lower_p or "\\system volume information\\" in lower_p
                files.append(
                    FileEntry(
                        file_id=next_id,
                        path=fpath,
                        name=fname,
                        size_bytes=size_bytes,
                        cluster_count=max(cl_count, (size_bytes + bytes_per_cluster - 1) // bytes_per_cluster),
                        extents=extents,
                        group=classify_file(fpath, is_system=is_sys, is_locked=is_locked),
                        is_locked=is_locked,
                        is_system=is_sys,
                        lock_reason=lock_reason,
                    )
                )
                next_id += 1
        finally:
            pool.shutdown(wait=True, cancel_futures=True)

        self._files = files
        self._problematic = problematic
        if progress_cb and not (cancel_event and cancel_event.is_set()):
            progress_cb(scanned, total_pending, f"{self._drive_letter}\\ Tarama tamamlandı", vinfo, self.get_bitmap_bytes())
        return vinfo

    def _pace_hdd_io(self, moved_clusters: int) -> None:
        """Yield briefly after every 256 MB moved on spinning HDDs to prevent controller saturation."""
        if self._volume_info is None or self._volume_info.is_ssd:
            return
        self._bytes_moved_since_breath += moved_clusters * self._volume_info.bytes_per_cluster
        if self._bytes_moved_since_breath >= 256 * 1024 * 1024:
            self._bytes_moved_since_breath = 0
            time.sleep(0.025)

    def get_bitmap_bytes(self) -> bytes:
        with self._bitmap_lock:
            self._raise_if_closed()
            hint = self._volume_info.total_clusters if self._volume_info else 1_000_000
            last_exc: Exception | None = None
            for attempt in range(3):
                try:
                    handle = self._ensure_bitmap_handle()
                    _, _, raw = win32_api.get_volume_bitmap(handle, hint)
                    return raw
                except OSError as exc:
                    last_exc = exc
                    if exc.errno in (6, 21) and attempt < 2 and not self._closed:
                        win32_api.close_handle(self._bitmap_handle)
                        self._bitmap_handle = None
                        time.sleep(0.5)
                        continue
                    raise
            if last_exc is not None:
                raise last_exc
            return b""

    def _move_failure(
        self, handle: int, file_entry: FileEntry, err: int, target_lcn: int, length: int
    ) -> ProblematicFile:
        """Build the ProblematicFile for a failed FSCTL_MOVE_FILE.

        NTFS reports an occupied destination as STATUS_ALREADY_COMMITTED, which Win32 maps to
        ERROR_ACCESS_DENIED (5) — indistinguishable from a real lock. Read the bitmap of just the
        destination range: if it is in use, report a target collision (183) so the engines pick
        another destination instead of skipping the file as locked.
        """
        if err == _ERROR_ACCESS_DENIED and win32_api.is_cluster_range_allocated(handle, target_lcn, length):
            code_str, detail = win32_api.describe_win32_error(_ERROR_ALREADY_EXISTS)
            return ProblematicFile(
                path=file_entry.path,
                size_bytes=file_entry.size_bytes,
                fragments=file_entry.fragment_count,
                win32_error=_ERROR_ALREADY_EXISTS,
                reason_code=code_str,
                reason_detail=(
                    f"NTFS hedef kümeleri [{target_lcn:,}, {target_lcn + length:,}) dolu bildirdi "
                    f"(erişim reddi olarak döndü): {detail}"
                ),
                lcn_start=target_lcn,
            )
        code_str, detail = win32_api.describe_win32_error(err)
        return ProblematicFile(
            path=file_entry.path,
            size_bytes=file_entry.size_bytes,
            fragments=file_entry.fragment_count,
            win32_error=err,
            reason_code=code_str,
            reason_detail=detail,
            lcn_start=target_lcn,
        )

    @staticmethod
    def _refresh_extents(
        file_entry: FileEntry, planned: list[Extent], file_handle: int | None = None
    ) -> None:
        """Re-query the real extents after a move; fall back to the planned layout on failure."""
        new_exts, q_err = win32_api.get_file_extents(file_entry.path, file_handle=file_handle)
        if q_err is None and new_exts:
            file_entry.extents = new_exts
        else:
            file_entry.extents = planned

    def move_file_to_lcn(
        self, file_entry: FileEntry, target_lcn: int
    ) -> tuple[bool, ProblematicFile | None]:
        with self._vol_lock:
            handle = self._ensure_handle()
            bpc = self._volume_info.bytes_per_cluster if self._volume_info else 4096
            max_chunk = max(1, (64 * 1024 * 1024) // max(1, bpc))
            spans = get_allocated_vcn_spans(file_entry.extents)
            if not spans and file_entry.cluster_count > 0:
                spans = [(0, file_entry.cluster_count)]

            planned = [Extent(e.vcn, e.lcn, e.length) for e in file_entry.extents]
            # One handle for every 64 MB chunk and the final re-query (was one open per call)
            fh, open_err = win32_api.open_file_for_defrag(file_entry.path)
            if fh is None:
                return (False, self._move_failure(handle, file_entry, open_err, target_lcn, file_entry.cluster_count))
            try:
                cursor_lcn = target_lcn
                moved_any = False
                for span_vcn, span_len in spans:
                    vcn = span_vcn
                    remaining = span_len
                    while remaining > 0:
                        chunk = min(max_chunk, remaining)
                        ok, err = win32_api.move_file_extents(
                            handle,
                            file_entry.path,
                            starting_vcn=vcn,
                            target_lcn=cursor_lcn,
                            cluster_count=chunk,
                            file_handle=fh,
                        )
                        if not ok:
                            prob = self._move_failure(handle, file_entry, err, cursor_lcn, chunk)
                            if moved_any:
                                # Earlier chunks did move: keep the in-memory layout truthful
                                self._refresh_extents(file_entry, planned, fh)
                            return (False, prob)
                        moved_any = True
                        planned = apply_slice_move_to_extents(planned, vcn, chunk, cursor_lcn)
                        vcn += chunk
                        cursor_lcn += chunk
                        remaining -= chunk

                # Re-query NTFS to verify exact post-move extents
                self._refresh_extents(file_entry, planned, fh)
            finally:
                win32_api.close_file_handle(fh)
            self._pace_hdd_io(file_entry.cluster_count)
            return (True, None)

    def move_file_vcn_slice(
        self,
        file_entry: FileEntry,
        start_vcn: int,
        cluster_count: int,
        target_lcn: int,
    ) -> tuple[bool, ProblematicFile | None]:
        with self._vol_lock:
            handle = self._ensure_handle()
            fh, open_err = win32_api.open_file_for_defrag(file_entry.path)
            if fh is None:
                return (False, self._move_failure(handle, file_entry, open_err, target_lcn, cluster_count))
            try:
                ok, err = win32_api.move_file_extents(
                    handle,
                    file_entry.path,
                    starting_vcn=start_vcn,
                    target_lcn=target_lcn,
                    cluster_count=cluster_count,
                    file_handle=fh,
                )
                if not ok:
                    return (False, self._move_failure(handle, file_entry, err, target_lcn, cluster_count))
                planned = apply_slice_move_to_extents(
                    file_entry.extents, start_vcn, cluster_count, target_lcn
                )
                self._refresh_extents(file_entry, planned, fh)
            finally:
                win32_api.close_file_handle(fh)
            self._pace_hdd_io(cluster_count)
            return (True, None)

    def measure_read_speed(self, file_entry: FileEntry) -> float | None:
        return win32_api.measure_file_read_speed_mb_s(file_entry.path)

    def empty_recycle_bin(self) -> tuple[bool, str]:
        ok, hr = win32_api.empty_recycle_bin(self._drive_letter)
        if ok:
            return (True, f"{self._drive_letter} çöp kutusu başarıyla boşaltıldı.")
        return (False, f"Çöp kutusu boşaltılamadı (HRESULT: {hr}).")


def _set_bitmap_bits(bm: bytearray, start: int, length: int, value: int) -> None:
    """Set or clear [start, start + length) bits in a little-endian packed NTFS bitmap."""
    if length <= 0 or start < 0:
        return
    end = start + length
    b0 = start >> 3
    bit0 = start & 7
    last = end - 1
    b1 = last >> 3
    bit1 = last & 7

    if b0 == b1:
        mask = ((1 << length) - 1) << bit0
        if value:
            bm[b0] |= mask
        else:
            bm[b0] &= ~mask & 0xFF
        return

    head_mask = (0xFF << bit0) & 0xFF
    tail_mask = (1 << (bit1 + 1)) - 1
    mid_s = b0 + 1
    mid_e = b1
    mid_n = mid_e - mid_s

    if value:
        bm[b0] |= head_mask
        if mid_n > 0:
            bm[mid_s:mid_e] = b"\xff" * mid_n
        bm[b1] |= tail_mask
    else:
        bm[b0] &= ~head_mask & 0xFF
        if mid_n > 0:
            bm[mid_s:mid_e] = b"\x00" * mid_n
        bm[b1] &= ~tail_mask & 0xFF


def _range_has_set_bits(bm: bytearray, start: int, length: int) -> bool:
    """Return True if any bit in [start, start + length) is set in `bm`."""
    if length <= 0 or start < 0:
        return False
    end = start + length
    b0 = start >> 3
    bit0 = start & 7
    last = end - 1
    b1 = last >> 3
    bit1 = last & 7

    if b0 == b1:
        mask = ((1 << length) - 1) << bit0
        return (bm[b0] & mask) != 0

    head_mask = (0xFF << bit0) & 0xFF
    if (bm[b0] & head_mask) != 0:
        return True
    tail_mask = (1 << (bit1 + 1)) - 1
    if (bm[b1] & tail_mask) != 0:
        return True
    mid_s = b0 + 1
    mid_e = b1
    mid_n = mid_e - mid_s
    return mid_n > 0 and bm.count(0, mid_s, mid_e) != mid_n


def clone_files_snapshot(files: list[FileEntry]) -> list[FileEntry]:
    """Deep-copy FileEntry list without dataclass reflection overhead."""
    return [
        FileEntry(
            file_id=f.file_id,
            path=f.path,
            name=f.name,
            size_bytes=f.size_bytes,
            cluster_count=f.cluster_count,
            extents=[Extent(e.vcn, e.lcn, e.length) for e in f.extents],
            group=f.group,
            is_locked=f.is_locked,
            is_system=f.is_system,
            lock_reason=f.lock_reason,
        )
        for f in files
    ]


class DryRunBackend(DiskBackend):
    """Bit-exact, zero-I/O in-memory DiskBackend snapshot for exact optimization previews."""

    def __init__(
        self,
        source_vinfo: VolumeInfo,
        source_files: list[FileEntry],
        source_bitmap_bytes: bytes,
        enforce_mft_zone: bool = True,
    ) -> None:
        self._volume_info: VolumeInfo = replace(source_vinfo)
        self._files: list[FileEntry] = clone_files_snapshot(source_files)
        self._problematic: list[ProblematicFile] = []
        self._enforce_mft_zone = enforce_mft_zone
        self._lock = threading.Lock()
        needed_bytes = (max(0, source_vinfo.total_clusters) + 7) // 8
        self._bitmap = bytearray(source_bitmap_bytes)
        if len(self._bitmap) < needed_bytes:
            self._bitmap.extend(b"\x00" * (needed_bytes - len(self._bitmap)))

    @property
    def volume_info(self) -> VolumeInfo:
        return self._volume_info

    @property
    def files(self) -> list[FileEntry]:
        return self._files

    @property
    def problematic_files(self) -> list[ProblematicFile]:
        return self._problematic

    def scan(
        self,
        progress_cb: ScanProgressCallback | None = None,
        cancel_event: threading.Event | None = None,
    ) -> VolumeInfo:
        return self._volume_info

    def get_bitmap_bytes(self) -> bytes:
        with self._lock:
            return bytes(self._bitmap)

    def _mft_zone_conflict(
        self, file_entry: FileEntry, target_lcn: int, length: int
    ) -> ProblematicFile | None:
        if not self._enforce_mft_zone:
            return None
        total = self._volume_info.total_clusters
        mz_s = self._volume_info.mft_zone_start
        mz_e = self._volume_info.mft_zone_end
        if 0 <= mz_s < mz_e <= total and (mz_e - mz_s) < (total // 2):
            if target_lcn < mz_e and (target_lcn + length) > mz_s:
                code_str, detail = win32_api.describe_win32_error(87)
                return ProblematicFile(
                    path=file_entry.path,
                    size_bytes=file_entry.size_bytes,
                    fragments=file_entry.fragment_count,
                    win32_error=87,
                    reason_code=code_str,
                    reason_detail=f"Hedef $MFT bölgesi [{mz_s}, {mz_e}) ile çakışıyor: {detail}",
                    lcn_start=target_lcn,
                )
        return None

    def move_file_to_lcn(
        self, file_entry: FileEntry, target_lcn: int
    ) -> tuple[bool, ProblematicFile | None]:
        with self._lock:
            if file_entry.is_locked or file_entry.is_system:
                err_code = 5 if file_entry.is_system else 32
                code_str, detail = win32_api.describe_win32_error(err_code)
                return (
                    False,
                    ProblematicFile(
                        path=file_entry.path,
                        size_bytes=file_entry.size_bytes,
                        fragments=file_entry.fragment_count,
                        win32_error=err_code,
                        reason_code=code_str,
                        reason_detail=file_entry.lock_reason or detail,
                        lcn_start=file_entry.start_lcn,
                    ),
                )

            cl = file_entry.cluster_count
            total = self._volume_info.total_clusters
            if target_lcn < 0 or target_lcn + cl > total:
                code_str, detail = win32_api.describe_win32_error(87)
                return (
                    False,
                    ProblematicFile(
                        path=file_entry.path,
                        size_bytes=file_entry.size_bytes,
                        fragments=file_entry.fragment_count,
                        win32_error=87,
                        reason_code=code_str,
                        reason_detail=detail,
                        lcn_start=file_entry.start_lcn,
                    ),
                )

            mft_err = self._mft_zone_conflict(file_entry, target_lcn, cl)
            if mft_err is not None:
                return (False, mft_err)

            # Destination must be completely free, the file's own clusters included (FSCTL_MOVE_FILE)
            if cl > 0 and _range_has_set_bits(self._bitmap, target_lcn, cl):
                code_str, detail = win32_api.describe_win32_error(183)
                return (
                    False,
                    ProblematicFile(
                        path=file_entry.path,
                        size_bytes=file_entry.size_bytes,
                        fragments=file_entry.fragment_count,
                        win32_error=183,
                        reason_code=code_str,
                        reason_detail=detail,
                        lcn_start=target_lcn,
                    ),
                )

            for e in file_entry.extents:
                if e.lcn >= 0 and e.length > 0:
                    _set_bitmap_bits(self._bitmap, e.lcn, e.length, 0)
            _set_bitmap_bits(self._bitmap, target_lcn, cl, 1)
            file_entry.extents = [Extent(vcn=0, lcn=target_lcn, length=cl)]
            return (True, None)

    def move_file_vcn_slice(
        self,
        file_entry: FileEntry,
        start_vcn: int,
        cluster_count: int,
        target_lcn: int,
    ) -> tuple[bool, ProblematicFile | None]:
        if (
            start_vcn == 0
            and len(file_entry.extents) == 1
            and file_entry.extents[0].vcn == 0
            and file_entry.extents[0].lcn >= 0
            and cluster_count == file_entry.extents[0].length
        ):
            return self.move_file_to_lcn(file_entry, target_lcn)

        with self._lock:
            if file_entry.is_locked or file_entry.is_system:
                err_code = 5 if file_entry.is_system else 32
                code_str, detail = win32_api.describe_win32_error(err_code)
                return (
                    False,
                    ProblematicFile(
                        path=file_entry.path,
                        size_bytes=file_entry.size_bytes,
                        fragments=file_entry.fragment_count,
                        win32_error=err_code,
                        reason_code=code_str,
                        reason_detail=file_entry.lock_reason or detail,
                        lcn_start=file_entry.start_lcn,
                    ),
                )

            total = self._volume_info.total_clusters
            if cluster_count <= 0 or target_lcn < 0 or target_lcn + cluster_count > total:
                code_str, detail = win32_api.describe_win32_error(87)
                return (
                    False,
                    ProblematicFile(
                        path=file_entry.path,
                        size_bytes=file_entry.size_bytes,
                        fragments=file_entry.fragment_count,
                        win32_error=87,
                        reason_code=code_str,
                        reason_detail=detail,
                        lcn_start=target_lcn,
                    ),
                )

            mft_err = self._mft_zone_conflict(file_entry, target_lcn, cluster_count)
            if mft_err is not None:
                return (False, mft_err)

            old_segs = extract_vcn_slice_lcns(file_entry.extents, start_vcn, cluster_count)
            # Destination must be completely free, the slice's own clusters included
            if _range_has_set_bits(self._bitmap, target_lcn, cluster_count):
                code_str, detail = win32_api.describe_win32_error(183)
                return (
                    False,
                    ProblematicFile(
                        path=file_entry.path,
                        size_bytes=file_entry.size_bytes,
                        fragments=file_entry.fragment_count,
                        win32_error=183,
                        reason_code=code_str,
                        reason_detail=detail,
                        lcn_start=target_lcn,
                    ),
                )

            for olcn, olen in old_segs:
                _set_bitmap_bits(self._bitmap, olcn, olen, 0)
            _set_bitmap_bits(self._bitmap, target_lcn, cluster_count, 1)
            file_entry.extents = apply_slice_move_to_extents(
                file_entry.extents, start_vcn, cluster_count, target_lcn
            )
            return (True, None)

    def measure_read_speed(self, file_entry: FileEntry) -> float | None:
        return None
