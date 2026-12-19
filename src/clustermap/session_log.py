"""Structured session diagnostic logger writing to logs/clustermap_latest.log."""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from clustermap.models import (
    FileEntry,
    ProblematicFile,
    VolumeInfo,
    build_top_folder_stats,
    get_top_level_display_name,
    get_top_level_folder,
    is_recycle_bin_path,
)

_MAX_LOG_BYTES = 5 * 1024 * 1024
_NO_LCN = 10**18


@dataclass(slots=True)
class _FolderSpan:
    """Per top-level folder size and LCN span, for the layout summary."""

    disp: str
    total_bytes: int = 0
    files: int = 0
    frags: int = 0
    min_lcn: int = _NO_LCN
    max_lcn: int = -1


def _default_log_path() -> Path:
    cur = Path(__file__).resolve()
    for parent in cur.parents:
        if (parent / "pyproject.toml").exists():
            return parent / "logs" / "clustermap_latest.log"
    return Path.cwd() / "logs" / "clustermap_latest.log"


class SessionLogger:
    """Thread-safe diagnostic logger for scan, optimization plan, and layout verification."""

    def __init__(self, log_path: Path | None = None, enabled: bool | None = None) -> None:
        self._lock = threading.Lock()
        if enabled is None:
            # Never clobber the user's real log file during pytest runs unless explicit log_path is passed
            self._enabled = (log_path is not None) or ("PYTEST_CURRENT_TEST" not in os.environ)
        else:
            self._enabled = enabled
        self._path = log_path or _default_log_path()
        self._fh = None
        self._written_bytes = 0
        if self._enabled:
            self._open_fresh()

    @property
    def log_path(self) -> Path:
        return self._path

    def _open_fresh(self) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._fh = self._path.open("w", encoding="utf-8", buffering=1)
            self._written_bytes = 0
            self._write_line("SESSION", f"ClusterMap diagnostic log started ({datetime.now().isoformat(timespec='seconds')})")
        except OSError:
            self._fh = None
            self._enabled = False

    def _write_line(self, tag: str, message: str) -> None:
        if not self._enabled or self._fh is None:
            return
        if self._written_bytes >= _MAX_LOG_BYTES:
            return
        ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
        line = f"[{ts}] [{tag}] {message}\n"
        try:
            self._fh.write(line)
            self._written_bytes += len(line.encode("utf-8", errors="ignore"))
        except OSError:
            pass

    def info(self, tag: str, message: str) -> None:
        with self._lock:
            self._write_line(tag, message)

    def log_scan_summary(
        self,
        vinfo: VolumeInfo,
        files: list[FileEntry],
        problematic: list[ProblematicFile],
    ) -> None:
        frag_cnt = sum(1 for f in files if f.is_fragmented)
        locked_cnt = sum(1 for f in files if f.is_locked or f.is_system)
        rb_cnt = sum(1 for f in files if is_recycle_bin_path(f.path))
        total_gb = vinfo.total_bytes / (1024**3)
        free_gb = vinfo.free_bytes / (1024**3)
        stats = build_top_folder_stats(files)
        with self._lock:
            self._write_line(
                "SCAN",
                f"Drive={vinfo.drive_letter} FS={vinfo.filesystem} Total={total_gb:.2f}GB "
                f"Free={free_gb:.2f}GB Clusters={vinfo.total_clusters:,} BPC={vinfo.bytes_per_cluster} "
                f"MFT=[{vinfo.mft_start_lcn:,}] MFTZone=[{vinfo.mft_zone_start:,}..{vinfo.mft_zone_end:,}) "
                f"Files={len(files):,} Frag={frag_cnt:,} Locked={locked_cnt:,} Recycle={rb_cnt:,} Probs={len(problematic):,}",
            )
            for idx, st in enumerate(stats[:15], start=1):
                gb = st.total_bytes / (1024**3)
                self._write_line(
                    "SCAN_TOP",
                    f"#{idx:02d} {st.display_name}: {gb:.2f}GB ({st.share_percent:.1f}%) "
                    f"files={st.file_count:,} frag={st.fragmented_count:,}",
                )

    def log_layout_summary(self, tag: str, files: list[FileEntry], total_clusters: int) -> None:
        """Log min/max LCN, zone span, and fragment totals for the top 12 top-level folders."""
        agg: dict[str, _FolderSpan] = {}
        for f in files:
            if f.is_locked or f.is_system or is_recycle_bin_path(f.path) or not f.extents:
                continue
            key = get_top_level_folder(f.path)
            b = agg.get(key)
            if b is None:
                disp = get_top_level_display_name(f.path) if key else "(Kök Dosyalar)"
                b = _FolderSpan(disp=disp)
                agg[key] = b
            b.total_bytes += f.size_bytes
            b.files += 1
            b.frags += f.fragment_count
            for ext in f.extents:
                if ext.lcn >= 0 and ext.length > 0:
                    b.min_lcn = min(b.min_lcn, ext.lcn)
                    b.max_lcn = max(b.max_lcn, ext.lcn + ext.length)

        top = sorted(agg.values(), key=lambda item: -item.total_bytes)[:12]
        denom = max(1, total_clusters)
        with self._lock:
            for idx, b in enumerate(top, start=1):
                mn, mx = b.min_lcn, b.max_lcn
                if mx <= 0 or mn >= _NO_LCN:
                    continue
                p_start = (mn / denom) * 100.0
                p_end = (mx / denom) * 100.0
                gb = b.total_bytes / (1024**3)
                self._write_line(
                    tag,
                    f"#{idx:02d} {b.disp}: {gb:.2f}GB files={b.files:,} exts={b.frags:,} "
                    f"LCN=[{mn:,}..{mx:,}) zone=[{p_start:.1f}%..{p_end:.1f}%]",
                )

    def close(self) -> None:
        with self._lock:
            if self._fh is not None:
                try:
                    self._fh.flush()
                    self._fh.close()
                except OSError:
                    pass
                self._fh = None


_DEFAULT_LOGGER: SessionLogger | None = None
_LOGGER_LOCK = threading.Lock()


def get_session_logger() -> SessionLogger:
    global _DEFAULT_LOGGER
    with _LOGGER_LOCK:
        if _DEFAULT_LOGGER is None:
            _DEFAULT_LOGGER = SessionLogger()
        return _DEFAULT_LOGGER
