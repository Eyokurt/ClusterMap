"""Core domain models for ClusterMap."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from enum import Enum
from operator import attrgetter
from pathlib import PureWindowsPath


class FileGroup(str, Enum):
    """Logical and physical classification of disk clusters and files."""

    FREE = "FREE"
    SYSTEM_MFT = "SYSTEM_MFT"
    LOCKED_UNMOVABLE = "LOCKED_UNMOVABLE"
    FRAGMENTED = "FRAGMENTED"
    EXECUTABLE = "EXECUTABLE"
    GAME_ARCHIVE = "GAME_ARCHIVE"
    VIDEO_MEDIA = "VIDEO_MEDIA"
    IMAGE_DESIGN = "IMAGE_DESIGN"
    DOCUMENT_CODE = "DOCUMENT_CODE"
    OTHER = "OTHER"


@dataclass(frozen=True)
class GroupMeta:
    """Display metadata and map rendering priority for a FileGroup."""

    label_tr: str
    rgb: tuple[int, int, int]
    hex_color: str
    priority: int


GROUP_META: dict[FileGroup, GroupMeta] = {
    FileGroup.FREE: GroupMeta("Boş Alan", (21, 27, 36), "#151b24", 0),
    FileGroup.OTHER: GroupMeta("Diğer Dolu", (71, 85, 105), "#475569", 1),
    FileGroup.DOCUMENT_CODE: GroupMeta("Belge & Kod", (234, 179, 8), "#eab308", 2),
    FileGroup.IMAGE_DESIGN: GroupMeta("Görsel & Tasarım", (236, 72, 153), "#ec4899", 3),
    FileGroup.VIDEO_MEDIA: GroupMeta("Video & Medya", (16, 185, 129), "#10b981", 4),
    FileGroup.GAME_ARCHIVE: GroupMeta("Oyun & Arşiv", (168, 85, 247), "#a855f7", 5),
    FileGroup.EXECUTABLE: GroupMeta("Uygulama & EXE", (56, 189, 248), "#38bdf8", 6),
    FileGroup.FRAGMENTED: GroupMeta("Parçalı / Sorunlu", (249, 115, 22), "#f97316", 7),
    FileGroup.SYSTEM_MFT: GroupMeta("Sistem & MFT", (148, 163, 184), "#94a3b8", 8),
    FileGroup.LOCKED_UNMOVABLE: GroupMeta("Kilitli / Taşınamaz", (225, 29, 72), "#e11d48", 9),
}

DISPLAY_GROUPS: list[FileGroup] = [
    FileGroup.EXECUTABLE,
    FileGroup.GAME_ARCHIVE,
    FileGroup.VIDEO_MEDIA,
    FileGroup.IMAGE_DESIGN,
    FileGroup.DOCUMENT_CODE,
    FileGroup.FRAGMENTED,
    FileGroup.SYSTEM_MFT,
    FileGroup.LOCKED_UNMOVABLE,
    FileGroup.OTHER,
    FileGroup.FREE,
]

OPTIMAL_ZONE_ORDER: list[FileGroup] = [
    FileGroup.EXECUTABLE,
    FileGroup.DOCUMENT_CODE,
    FileGroup.GAME_ARCHIVE,
    FileGroup.IMAGE_DESIGN,
    FileGroup.VIDEO_MEDIA,
    FileGroup.OTHER,
]

_EXT_MAP: dict[str, FileGroup] = {
    # Executables & system binaries
    ".exe": FileGroup.EXECUTABLE,
    ".dll": FileGroup.EXECUTABLE,
    ".sys": FileGroup.EXECUTABLE,
    ".msi": FileGroup.EXECUTABLE,
    ".ocx": FileGroup.EXECUTABLE,
    ".drv": FileGroup.EXECUTABLE,
    # Games & large archives
    ".iso": FileGroup.GAME_ARCHIVE,
    ".pak": FileGroup.GAME_ARCHIVE,
    ".vpk": FileGroup.GAME_ARCHIVE,
    ".zip": FileGroup.GAME_ARCHIVE,
    ".7z": FileGroup.GAME_ARCHIVE,
    ".rar": FileGroup.GAME_ARCHIVE,
    ".bin": FileGroup.GAME_ARCHIVE,
    ".wad": FileGroup.GAME_ARCHIVE,
    ".tar": FileGroup.GAME_ARCHIVE,
    ".gz": FileGroup.GAME_ARCHIVE,
    ".cab": FileGroup.GAME_ARCHIVE,
    # Video & audio media
    ".mp4": FileGroup.VIDEO_MEDIA,
    ".mkv": FileGroup.VIDEO_MEDIA,
    ".avi": FileGroup.VIDEO_MEDIA,
    ".mov": FileGroup.VIDEO_MEDIA,
    ".webm": FileGroup.VIDEO_MEDIA,
    ".wmv": FileGroup.VIDEO_MEDIA,
    ".flac": FileGroup.VIDEO_MEDIA,
    ".mp3": FileGroup.VIDEO_MEDIA,
    ".wav": FileGroup.VIDEO_MEDIA,
    ".aac": FileGroup.VIDEO_MEDIA,
    # Images & design
    ".png": FileGroup.IMAGE_DESIGN,
    ".jpg": FileGroup.IMAGE_DESIGN,
    ".jpeg": FileGroup.IMAGE_DESIGN,
    ".webp": FileGroup.IMAGE_DESIGN,
    ".psd": FileGroup.IMAGE_DESIGN,
    ".raw": FileGroup.IMAGE_DESIGN,
    ".cr2": FileGroup.IMAGE_DESIGN,
    ".svg": FileGroup.IMAGE_DESIGN,
    ".blend": FileGroup.IMAGE_DESIGN,
    ".tiff": FileGroup.IMAGE_DESIGN,
    # Documents & source code
    ".pdf": FileGroup.DOCUMENT_CODE,
    ".docx": FileGroup.DOCUMENT_CODE,
    ".doc": FileGroup.DOCUMENT_CODE,
    ".xlsx": FileGroup.DOCUMENT_CODE,
    ".pptx": FileGroup.DOCUMENT_CODE,
    ".py": FileGroup.DOCUMENT_CODE,
    ".ts": FileGroup.DOCUMENT_CODE,
    ".tsx": FileGroup.DOCUMENT_CODE,
    ".js": FileGroup.DOCUMENT_CODE,
    ".cpp": FileGroup.DOCUMENT_CODE,
    ".c": FileGroup.DOCUMENT_CODE,
    ".h": FileGroup.DOCUMENT_CODE,
    ".cs": FileGroup.DOCUMENT_CODE,
    ".json": FileGroup.DOCUMENT_CODE,
    ".md": FileGroup.DOCUMENT_CODE,
    ".txt": FileGroup.DOCUMENT_CODE,
    ".xml": FileGroup.DOCUMENT_CODE,
    ".csv": FileGroup.DOCUMENT_CODE,
}

_SYSTEM_NAMES = {
    "$mft",
    "$mftmirr",
    "$logfile",
    "$volume",
    "$bitmap",
    "$boot",
    "$badclus",
    "pagefile.sys",
    "hiberfil.sys",
    "swapfile.sys",
}


def is_recycle_bin_path(path: str) -> bool:
    """Return True if path resides inside the Windows Recycle Bin ($RECYCLE.BIN / RECYCLER)."""
    lower = path.lower()
    return (
        "\\$recycle.bin\\" in lower
        or lower.endswith("\\$recycle.bin")
        or "\\recycler\\" in lower
        or lower.endswith("\\recycler")
    )


# "/./" marks where the scanned mount ends (a no-op in POSIX paths), so the top-level folder
# of "/home/./user/x" is "user" rather than "home".
POSIX_VOLUME_ROOT_MARK = "/./"


def posix_volume_path(mountpoint: str, relative: str) -> str:
    """Build the path a Linux backend stores for `relative` (no leading '/') on `mountpoint`."""
    if mountpoint == "/":
        return "/" + relative
    return mountpoint.rstrip("/") + POSIX_VOLUME_ROOT_MARK + relative


def display_path(path: str) -> str:
    """The path as the user knows it: drops the Linux volume-root marker."""
    if path.startswith("/"):
        return path.replace(POSIX_VOLUME_ROOT_MARK, "/", 1)
    return path


def _volume_parts(path: str) -> list[str]:
    """Split a volume path into [volume root, component, ...] for Windows and POSIX paths."""
    if path.startswith("/"):
        root, mark, rest = path.partition(POSIX_VOLUME_ROOT_MARK)
        if not mark:
            root, rest = "/", path[1:]
        return [root, *(p for p in rest.split("/") if p)]
    return [p for p in path.replace("/", "\\").split("\\") if p]


def get_top_level_folder(path: str) -> str:
    """Return normalized drive top-level folder (e.g. 'd:\\gta6') or '' for root-level files."""
    parts = _volume_parts(path)
    if len(parts) < 3:
        return ""
    if path.startswith("/"):
        # POSIX names are case-sensitive: do not fold case
        return f"{parts[0].rstrip('/')}/{parts[1]}"
    return f"{parts[0]}\\{parts[1]}".lower()


def get_top_level_display_name(path: str) -> str:
    """Return original-case top-level folder name (e.g. 'GTA6') or '(Kök Dosyalar)'."""
    parts = _volume_parts(path)
    if len(parts) >= 3:
        return parts[1]
    return "(Kök Dosyalar)"


FOLDER_PALETTE_RGB: list[tuple[int, int, int]] = [
    (56, 189, 248),   # Sky
    (16, 185, 129),   # Emerald
    (168, 85, 247),   # Violet
    (236, 72, 153),   # Pink
    (234, 179, 8),    # Yellow
    (20, 184, 166),   # Teal
    (99, 102, 241),   # Indigo
    (132, 204, 22),   # Lime
    (6, 182, 212),    # Cyan
    (217, 70, 239),   # Fuchsia
    (245, 158, 11),   # Amber Gold
    (59, 130, 246),   # Blue
    (52, 211, 153),   # Mint
    (192, 132, 252),  # Soft Purple
    (251, 113, 133),  # Soft Rose
    (96, 165, 250),   # Steel Blue
]


@dataclass(slots=True)
class TopFolderStat:
    """TreeSize-style aggregate statistics for a drive's top-level folder."""

    key: str
    display_name: str
    file_count: int
    total_bytes: int
    fragmented_count: int
    share_percent: float
    rgb: tuple[int, int, int]
    hex_color: str
    movable_ids: list[int]
    is_special: bool = False


@dataclass(slots=True)
class _FolderBucket:
    display_name: str
    is_special: bool
    file_count: int = 0
    total_bytes: int = 0
    fragmented_count: int = 0
    movable_ids: list[int] = field(default_factory=list)


def build_top_folder_stats(files: list[FileEntry]) -> list[TopFolderStat]:
    """Aggregate files by drive top-level folder in descending size order (TreeSize style)."""
    buckets: dict[str, _FolderBucket] = {}
    total_used_bytes = 0

    for f in files:
        total_used_bytes += f.size_bytes
        if f.is_locked or f.is_system:
            key = "__system__"
            disp = "Sistem & Kilitli"
            special = True
        elif is_recycle_bin_path(f.path):
            key = "__recycle__"
            disp = "$RECYCLE.BIN"
            special = True
        else:
            key = get_top_level_folder(f.path)
            disp = get_top_level_display_name(f.path) if key else "(Kök Dosyalar)"
            special = False

        b = buckets.get(key)
        if b is None:
            b = _FolderBucket(display_name=disp, is_special=special)
            buckets[key] = b
        b.file_count += 1
        b.total_bytes += f.size_bytes
        if f.is_fragmented:
            b.fragmented_count += 1
        if not f.is_locked and not f.is_system:
            b.movable_ids.append(f.file_id)

    def _order(kv: tuple[str, _FolderBucket]) -> tuple[int, str]:
        return (-kv[1].total_bytes, kv[1].display_name.lower())

    normal_items = sorted(((k, b) for k, b in buckets.items() if not b.is_special), key=_order)
    special_items = sorted(((k, b) for k, b in buckets.items() if b.is_special), key=_order)

    denom = max(1, total_used_bytes)
    stats: list[TopFolderStat] = []
    for idx, (k, b) in enumerate(normal_items):
        rgb = FOLDER_PALETTE_RGB[idx % len(FOLDER_PALETTE_RGB)]
        stats.append(_folder_stat(k, b, rgb, denom))
    for k, b in special_items:
        rgb = (225, 29, 72) if k == "__system__" else (100, 116, 139)
        stats.append(_folder_stat(k, b, rgb, denom))
    return stats


def _folder_stat(key: str, b: _FolderBucket, rgb: tuple[int, int, int], denom: int) -> TopFolderStat:
    return TopFolderStat(
        key=key,
        display_name=b.display_name,
        file_count=b.file_count,
        total_bytes=b.total_bytes,
        fragmented_count=b.fragmented_count,
        share_percent=(b.total_bytes / denom) * 100.0,
        rgb=rgb,
        hex_color=f"#{rgb[0]:02x}{rgb[1]:02x}{rgb[2]:02x}",
        movable_ids=list(b.movable_ids),
        is_special=b.is_special,
    )


def classify_file(path: str, is_system: bool = False, is_locked: bool = False) -> FileGroup:
    """Classify a file into a FileGroup based on path, system flags, and extension."""
    lower = path.lower()
    name = PureWindowsPath(lower).name
    if name in _SYSTEM_NAMES or "\\$extend" in lower or "\\system volume information\\" in lower:
        return FileGroup.SYSTEM_MFT
    if is_system:
        return FileGroup.SYSTEM_MFT
    if is_locked:
        return FileGroup.LOCKED_UNMOVABLE
    ext = PureWindowsPath(lower).suffix
    return _EXT_MAP.get(ext, FileGroup.OTHER)


@dataclass(slots=True)
class Extent:
    """Contiguous run of clusters belonging to a file."""

    vcn: int
    lcn: int
    length: int


def extract_vcn_slice_lcns(
    extents: list[Extent], start_vcn: int, cluster_count: int
) -> list[tuple[int, int]]:
    """Return physical (lcn, length) segments belonging to [start_vcn, start_vcn + cluster_count)."""
    if cluster_count <= 0:
        return []
    end_vcn = start_vcn + cluster_count
    segs: list[tuple[int, int]] = []
    for ext in extents:
        ext_end = ext.vcn + ext.length
        if ext_end <= start_vcn or ext.vcn >= end_vcn:
            continue
        ov_start = max(start_vcn, ext.vcn)
        ov_end = min(end_vcn, ext_end)
        if ext.lcn >= 0 and ov_end > ov_start:
            segs.append((ext.lcn + (ov_start - ext.vcn), ov_end - ov_start))
    return segs


_EXTENT_VCN = attrgetter("vcn")


def apply_slice_move_to_extents(
    extents: list[Extent], start_vcn: int, cluster_count: int, target_lcn: int
) -> list[Extent]:
    """Update extents after moving VCN slice [start_vcn, start_vcn + cluster_count) to target_lcn.

    Extents are values (never changed in place), so the untouched ones are shared with the
    input: only the extents the slice cuts are rebuilt, and coalescing happens at the two
    seams. Rebuilding every extent made moving a big file slice by slice quadratic.
    """
    if cluster_count <= 0:
        return list(extents)
    end_vcn = start_vcn + cluster_count
    exts = sorted(extents, key=_EXTENT_VCN)  # VCN order already: a linear C-level pass
    i = bisect_right(exts, start_vcn, key=_EXTENT_VCN) - 1
    if i < 0 or exts[i].vcn + exts[i].length <= start_vcn:
        i += 1
    j = bisect_left(exts, end_vcn, key=_EXTENT_VCN)

    mid: list[Extent] = []
    right: Extent | None = None
    for ext in exts[i:j]:
        ext_end = ext.vcn + ext.length
        if ext.vcn < start_vcn:
            mid.append(Extent(ext.vcn, ext.lcn, start_vcn - ext.vcn))
        if ext_end > end_vcn:
            right_lcn = ext.lcn + (end_vcn - ext.vcn) if ext.lcn >= 0 else ext.lcn
            right = Extent(end_vcn, right_lcn, ext_end - end_vcn)
    mid.append(Extent(start_vcn, target_lcn, cluster_count))
    if right is not None:
        mid.append(right)

    lo = max(0, i - 1)
    window = exts[lo:i] + mid + exts[j : j + 1]
    coalesced: list[Extent] = []
    for ext in window:
        last = coalesced[-1] if coalesced else None
        if (
            last is not None
            and last.vcn + last.length == ext.vcn
            and last.lcn >= 0
            and ext.lcn >= 0
            and last.lcn + last.length == ext.lcn
        ):
            coalesced[-1] = Extent(last.vcn, last.lcn, last.length + ext.length)
        else:
            coalesced.append(ext)
    return exts[:lo] + coalesced + exts[j + 1 :]


def get_overlapping_vcn_slices(
    extents: list[Extent], win_start: int, win_end: int
) -> list[tuple[int, int]]:
    """Return (vcn, length) sub-slices of `extents` whose physical LCNs intersect [win_start, win_end)."""
    if win_end <= win_start:
        return []
    slices: list[tuple[int, int]] = []
    for ext in extents:
        if ext.lcn < 0 or ext.length <= 0:
            continue
        ext_lcn_end = ext.lcn + ext.length
        if ext_lcn_end <= win_start or ext.lcn >= win_end:
            continue
        ov_lcn_start = max(win_start, ext.lcn)
        ov_lcn_end = min(win_end, ext_lcn_end)
        vcn_start = ext.vcn + (ov_lcn_start - ext.lcn)
        slices.append((vcn_start, ov_lcn_end - ov_lcn_start))
    return slices


def get_allocated_vcn_spans(extents: list[Extent]) -> list[tuple[int, int]]:
    """Return coalesced contiguous (start_vcn, total_len) runs for allocated extents."""
    valid = sorted(
        (ext for ext in extents if ext.lcn >= 0 and ext.length > 0),
        key=lambda e: e.vcn,
    )
    if not valid:
        return []
    spans: list[tuple[int, int]] = []
    cur_vcn = valid[0].vcn
    cur_len = valid[0].length
    for ext in valid[1:]:
        if ext.vcn == cur_vcn + cur_len:
            cur_len += ext.length
        else:
            spans.append((cur_vcn, cur_len))
            cur_vcn = ext.vcn
            cur_len = ext.length
    spans.append((cur_vcn, cur_len))
    return spans


@dataclass(slots=True)
class FileEntry:
    """Tracked file on an NTFS or simulated volume."""

    file_id: int
    path: str
    name: str
    size_bytes: int
    cluster_count: int
    extents: list[Extent]
    group: FileGroup
    is_locked: bool = False
    is_system: bool = False
    lock_reason: str = ""
    # Fewest extents the filesystem can hold this file in (btrfs caps the size of one extent)
    min_fragments: int = 1

    @property
    def fragment_count(self) -> int:
        return len(self.extents)

    @property
    def is_fragmented(self) -> bool:
        return len(self.extents) > max(1, self.min_fragments)

    @property
    def start_lcn(self) -> int:
        return self.extents[0].lcn if self.extents else -1

    @property
    def end_lcn(self) -> int:
        if not self.extents:
            return -1
        last = self.extents[-1]
        return last.lcn + last.length

    @property
    def effective_map_group(self) -> FileGroup:
        """Group used for map visualization (highlights locked/fragmented status)."""
        if self.is_locked:
            return FileGroup.LOCKED_UNMOVABLE
        if self.is_system:
            return FileGroup.SYSTEM_MFT
        if self.is_fragmented:
            return FileGroup.FRAGMENTED
        return self.group


@dataclass(frozen=True, slots=True)
class DriveSummary:
    """Lightweight drive descriptor for the drive selector."""

    drive_letter: str
    label: str
    filesystem: str
    total_bytes: int
    free_bytes: int
    is_ssd: bool | None  # None: the device did not report its type
    is_simulated: bool = False
    # "ntfs": Windows NTFS volume (FSCTL backend); "linux": ext4/XFS/btrfs mount, view only
    backend_kind: str = "ntfs"
    unsupported_reason: str = ""  # set when the drive is listed but cannot be scanned

    @property
    def is_ntfs(self) -> bool:
        return self.filesystem.strip().upper() == "NTFS"

    @property
    def is_linux(self) -> bool:
        return self.backend_kind == "linux"

    @property
    def is_supported(self) -> bool:
        """Whether ClusterMap has a backend that can scan this drive."""
        if self.unsupported_reason:
            return False
        return self.is_simulated or self.is_linux or self.is_ntfs

    @property
    def kind_label(self) -> str:
        if self.is_simulated:
            return "Simülasyon HDD"
        if self.is_ssd is None:
            return "Tür bilinmiyor"
        return "SSD" if self.is_ssd else "HDD"


@dataclass(slots=True)
class VolumeInfo:
    """Detailed volume geometry and NTFS metadata."""

    drive_letter: str
    label: str
    filesystem: str
    total_bytes: int
    free_bytes: int
    bytes_per_cluster: int
    total_clusters: int
    mft_start_lcn: int = 0
    mft_zone_start: int = 0
    mft_zone_end: int = 0
    is_ssd: bool | None = False  # None: unknown, treated as a spinning disk for pacing
    is_simulated: bool = False
    rpm_estimate: int = 7200
    # True when the backend can only view the volume (Linux ext4/XFS/btrfs): every write is refused
    is_read_only: bool = False


@dataclass(slots=True)
class ProblematicFile:
    """File that failed scanning, reading, or relocation with an explicit reason."""

    path: str
    size_bytes: int
    fragments: int
    win32_error: int
    reason_code: str
    reason_detail: str
    lcn_start: int = -1


@dataclass(slots=True)
class PlacementSpeedEstimate:
    """Before/after sequential read speed estimate for a placement target."""

    label: str
    file_count: int
    total_bytes: int
    target_row: int
    target_col: int
    target_lcn: int
    zone_percent: float
    zone_name: str
    prev_avg_zone_percent: float
    estimated_mb_s: float
    prev_estimated_mb_s: float
    delta_percent: float
    prev_fragments: int
    new_fragments: int
    estimated_read_seconds: float
    prev_read_seconds: float
    measured_mb_s: float | None = None
    speed_curve_points: list[tuple[float, float]] = field(default_factory=list)
    is_preview: bool = False


class MoveMode(str, Enum):
    """Strategy when dropping files onto an occupied disk region."""

    EVACUATE_AND_PLACE = "EVACUATE_AND_PLACE"
    NEAREST_FREE_GAP = "NEAREST_FREE_GAP"


class DefragMode(str, Enum):
    """Full disk optimization strategy."""

    SMART_3PHASE = "SMART_3PHASE"
    ZONE_PACK_GROUPS = "ZONE_PACK_GROUPS"
    FRAGMENTED_ONLY = "FRAGMENTED_ONLY"


@dataclass(slots=True)
class MoveOperationReport:
    """Result summary of a drag-and-drop placement operation."""

    placed_files: list[FileEntry] = field(default_factory=list)
    evacuated_files: list[FileEntry] = field(default_factory=list)
    errors: list[ProblematicFile] = field(default_factory=list)
    actual_start_lcn: int = 0
    actual_row: int = 0
    actual_col: int = 0
    speed_estimate: PlacementSpeedEstimate | None = None
    elapsed_seconds: float = 0.0


@dataclass(slots=True)
class DefragProgress:
    """Live telemetry snapshot emitted during defragmentation."""

    total_files: int
    processed_files: int
    moved_files: int
    failed_files: int
    bytes_moved: int
    total_bytes_to_move: int
    current_file: str
    source_lcn: int
    target_lcn: int
    speed_mb_s: float
    eta_seconds: float
    is_paused: bool = False
    moved_file: FileEntry | None = None
    old_extents: list[Extent] | None = None
    phase_label: str = ""
    # Coalesced moves since the previous emitted snapshot: (file, old_extents, new_extents).
    # new_extents is copied at move time, so a file moved twice is replayed step by step.
    moved_batch: list[tuple[FileEntry, list[Extent], list[Extent]]] | None = None


@dataclass(slots=True)
class OptimizationPreviewResult:
    """Result of an exact, zero-I/O dry-run optimization preview."""

    mode: DefragMode
    cols: int
    volume_info: VolumeInfo
    files: list[FileEntry]
    bitmap_bytes: bytes
    moved_operations: int
    error_count: int
    fragmented_before: int
    fragmented_after: int
    elapsed_seconds: float
    cancelled: bool = False
