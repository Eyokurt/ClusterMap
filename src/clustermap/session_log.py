"""Structured session diagnostic logger writing to logs/clustermap_latest.log."""

from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
import threading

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
        agg: dict[str, dict[str, object]] = {}
        for f in files:
            if f.is_locked or f.is_system or is_recycle_bin_path(f.path) or not f.extents:
                continue
            key = get_top_level_folder(f.path)
            disp = get_top_level_display_name(f.path) if key else "(Kök Dosyalar)"
            b = agg.get(key)
            if b is None:
                b = {
                    "disp": disp,
                    "bytes": 0,
                    "files": 0,
                    "frags": 0,
                    "min_lcn": 10**18,
                    "max_lcn": -1,
                }
                agg[key] = b
            b["bytes"] = int(b["bytes"]) + f.size_bytes
            b["files"] = int(b["files"]) + 1
            b["frags"] = int(b["frags"]) + f.fragment_count
            for ext in f.extents:
                if ext.lcn >= 0 and ext.length > 0:
                    if ext.lcn < int(b["min_lcn"]):
                        b["min_lcn"] = ext.lcn
                    if ext.lcn + ext.length > int(b["max_lcn"]):
                        b["max_lcn"] = ext.lcn + ext.length

        top = sorted(agg.values(), key=lambda item: -int(item["bytes"]))[:12]
        denom = max(1, total_clusters)
        with self._lock:
            for idx, b in enumerate(top, start=1):
                mn = int(b["min_lcn"])
                mx = int(b["max_lcn"])
                if mx <= 0 or mn >= 10**18:
                    continue
                p_start = (mn / denom) * 100.0
                p_end = (mx / denom) * 100.0
                gb = int(b["bytes"]) / (1024**3)
                self._write_line(
                    tag,
                    f"#{idx:02d} {b['disp']}: {gb:.2f}GB files={b['files']:,} exts={b['frags']:,} "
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
