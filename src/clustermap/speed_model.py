"""Physical HDD ZBR/CAV read-speed and seek-penalty estimator."""

from __future__ import annotations

from dataclasses import dataclass

from clustermap.models import FileEntry, PlacementSpeedEstimate

_RPM_PROFILES: dict[int, tuple[float, float, float, float]] = {
    # rpm: (outer_mb_s, inner_mb_s, avg_seek_s, rot_latency_s)
    5400: (145.0, 72.0, 0.0125, 0.00556),
    7200: (210.0, 102.0, 0.0085, 0.00417),
    10000: (265.0, 132.0, 0.0055, 0.00300),
}


@dataclass
class HddSpeedModel:
    """Models Constant Angular Velocity (CAV) outer-to-inner throughput and seek overhead."""

    rpm: int = 7200
    outer_mb_s: float | None = None
    inner_mb_s: float | None = None

    def _profile(self) -> tuple[float, float, float, float]:
        base_out, base_in, seek_s, rot_s = _RPM_PROFILES.get(self.rpm, _RPM_PROFILES[7200])
        return (
            self.outer_mb_s if self.outer_mb_s is not None else base_out,
            self.inner_mb_s if self.inner_mb_s is not None else base_in,
            seek_s,
            rot_s,
        )

    def raw_mb_s_at_zone(self, zone_pct: float) -> float:
        """Return raw sequential read throughput (MB/s) at normalized track position [0..1]."""
        clamped = max(0.0, min(1.0, zone_pct))
        outer, inner, _, _ = self._profile()
        # ZBR tracks drop slightly faster in the inner third of the platter.
        curve = 1.0 - (0.72 * clamped + 0.28 * (clamped ** 1.6))
        return inner + (outer - inner) * curve

    @staticmethod
    def zone_name_tr(zone_pct: float) -> str:
        """Return Turkish human-readable platter zone label."""
        if zone_pct < 0.25:
            return "Dış Halka (En Hızlı)"
        if zone_pct < 0.55:
            return "Orta-Dış Bölge (Hızlı)"
        if zone_pct < 0.80:
            return "Orta Bölge (Dengeli)"
        return "İç Bölge (Arşiv)"

    def speed_curve_points(self, count: int = 40) -> list[tuple[float, float]]:
        """Generate (zone_pct, mb_s) samples across the platter for charting."""
        if count < 2:
            count = 2
        return [
            (i / (count - 1), self.raw_mb_s_at_zone(i / (count - 1)))
            for i in range(count)
        ]

    def estimate_files_read_speed(
        self,
        files: list[FileEntry],
        total_clusters: int,
        bytes_per_cluster: int,
    ) -> tuple[float, float, int, float]:
        """Estimate effective sequential read speed for a list of files.

        Returns (effective_mb_s, total_read_seconds, total_fragments, avg_zone_percent).
        """
        if not files or total_clusters <= 0 or bytes_per_cluster <= 0:
            return (0.0, 0.0, 0, 0.0)

        _, _, avg_seek_s, rot_s = self._profile()
        total_bytes = 0
        total_read_s = 0.0
        total_fragments = 0
        weighted_zone_sum = 0.0
        prev_end_lcn: int | None = None

        for file_entry in files:
            extents = file_entry.extents
            if not extents:
                # Fallback if file has no extents recorded
                file_mb = max(1, file_entry.size_bytes) / (1024 * 1024)
                total_bytes += file_entry.size_bytes
                total_read_s += file_mb / self.raw_mb_s_at_zone(0.5)
                weighted_zone_sum += 0.5 * file_entry.size_bytes
                total_fragments += 1
                continue

            total_fragments += len(extents)
            for ext in extents:
                ext_bytes = ext.length * bytes_per_cluster
                ext_mb = ext_bytes / (1024 * 1024)
                mid_lcn = ext.lcn + (ext.length * 0.5)
                zone_pct = max(0.0, min(1.0, mid_lcn / total_clusters))
                speed = self.raw_mb_s_at_zone(zone_pct)

                # Seek penalty if this extent is not contiguous with previous extent
                if prev_end_lcn is not None and ext.lcn != prev_end_lcn:
                    dist_frac = abs(ext.lcn - prev_end_lcn) / total_clusters
                    seek_time = avg_seek_s * (0.35 + 0.9 * (dist_frac ** 0.5)) + rot_s
                    total_read_s += seek_time
                elif prev_end_lcn is None:
                    # Initial head seek to start reading
                    total_read_s += avg_seek_s * 0.5 + rot_s

                total_read_s += ext_mb / max(1.0, speed)
                total_bytes += ext_bytes
                weighted_zone_sum += zone_pct * ext_bytes
                prev_end_lcn = ext.lcn + ext.length

        if total_bytes <= 0 or total_read_s <= 0:
            return (0.0, 0.0, total_fragments, 0.0)

        total_mb = total_bytes / (1024 * 1024)
        effective_mb_s = total_mb / total_read_s
        avg_zone = weighted_zone_sum / total_bytes
        return (effective_mb_s, total_read_s, total_fragments, avg_zone)

    def estimate_contiguous_read_speed(
        self,
        cluster_counts: list[int],
        start_lcn: int,
        total_clusters: int,
        bytes_per_cluster: int,
    ) -> tuple[float, float, int, float]:
        """Same result as estimate_files_read_speed() for files laid out back to back from
        start_lcn, without building throw-away FileEntry objects (cheap enough for drag-move)."""
        if not cluster_counts or total_clusters <= 0 or bytes_per_cluster <= 0:
            return (0.0, 0.0, 0, 0.0)
        _, _, avg_seek_s, rot_s = self._profile()
        total_bytes = 0
        total_read_s = avg_seek_s * 0.5 + rot_s  # initial head seek; contiguous => no more seeks
        weighted_zone_sum = 0.0
        lcn = start_lcn
        for cl in cluster_counts:
            ext_bytes = cl * bytes_per_cluster
            zone_pct = max(0.0, min(1.0, (lcn + (cl * 0.5)) / total_clusters))
            speed = self.raw_mb_s_at_zone(zone_pct)
            total_read_s += (ext_bytes / (1024 * 1024)) / max(1.0, speed)
            total_bytes += ext_bytes
            weighted_zone_sum += zone_pct * ext_bytes
            lcn += cl
        if total_bytes <= 0 or total_read_s <= 0:
            return (0.0, 0.0, len(cluster_counts), 0.0)
        total_mb = total_bytes / (1024 * 1024)
        return (total_mb / total_read_s, total_read_s, len(cluster_counts), weighted_zone_sum / total_bytes)

    def estimate_placement(
        self,
        label: str,
        files: list[FileEntry],
        target_lcn: int,
        target_row: int,
        target_col: int,
        total_clusters: int,
        bytes_per_cluster: int,
        prev_files_snapshot: list[FileEntry] | None = None,
        is_preview: bool = False,
        measured_mb_s: float | None = None,
        baseline: tuple[float, float, int, float] | None = None,
    ) -> PlacementSpeedEstimate:
        """Compute full before/after read-speed comparison for placing files at target_lcn.

        `baseline` (a cached estimate_files_read_speed() result for the current layout) skips
        recomputing the "before" side, e.g. on every mouse move of a drag.
        """
        if baseline is None:
            baseline_files = prev_files_snapshot if prev_files_snapshot is not None else files
            baseline = self.estimate_files_read_speed(baseline_files, total_clusters, bytes_per_cluster)
        prev_mb_s, prev_sec, prev_frags, prev_zone = baseline

        # Hypothetical contiguous placement starting at target_lcn
        counts = [max(1, f.cluster_count) for f in files]
        total_bytes = sum(f.size_bytes for f in files)
        cursor = max(0, min(target_lcn, max(0, total_clusters - sum(counts))))
        new_mb_s, new_sec, new_frags, new_zone = self.estimate_contiguous_read_speed(
            counts, cursor, total_clusters, bytes_per_cluster
        )

        delta_pct = 0.0
        if prev_mb_s > 0.01:
            delta_pct = ((new_mb_s - prev_mb_s) / prev_mb_s) * 100.0

        return PlacementSpeedEstimate(
            label=label,
            file_count=len(files),
            total_bytes=total_bytes,
            target_row=target_row,
            target_col=target_col,
            target_lcn=target_lcn,
            zone_percent=new_zone * 100.0,
            zone_name=self.zone_name_tr(new_zone),
            prev_avg_zone_percent=prev_zone * 100.0,
            estimated_mb_s=new_mb_s,
            prev_estimated_mb_s=prev_mb_s,
            delta_percent=delta_pct,
            prev_fragments=prev_frags,
            new_fragments=new_frags,
            estimated_read_seconds=new_sec,
            prev_read_seconds=prev_sec,
            measured_mb_s=measured_mb_s,
            speed_curve_points=self.speed_curve_points(40),
            is_preview=is_preview,
        )
