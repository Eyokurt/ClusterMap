"""Fast NumPy projection from cluster bitmaps & file extents onto a 2D sector grid."""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np

from clustermap.models import (
    GROUP_META,
    Extent,
    FileEntry,
    FileGroup,
    build_top_folder_stats,
    get_top_level_folder,
    is_recycle_bin_path,
)

_POPCOUNT_LUT = np.array([bin(i).count("1") for i in range(256)], dtype=np.uint16)


@dataclass
class DiskMapGrid:
    """Projects volume clusters onto a (rows x cols) RGBA grid with instant cell lookup."""

    total_clusters: int
    cols: int = 128
    target_cells: int = 16_384
    rows: int = field(init=False)
    clusters_per_cell: int = field(init=False)
    cell_occupancy: np.ndarray = field(init=False)
    cell_group: np.ndarray = field(init=False)
    cell_folder_idx: np.ndarray = field(init=False)
    cell_file_id: np.ndarray = field(init=False)
    cell_to_files: dict[int, list[FileEntry]] = field(default_factory=dict, init=False)
    file_by_id: dict[int, FileEntry] = field(default_factory=dict, init=False)
    folder_key_to_idx: dict[str, int] = field(default_factory=dict, init=False)
    folder_palette_rgb: list[tuple[int, int, int]] = field(default_factory=list, init=False)

    def __post_init__(self) -> None:
        self._recompute_geometry()

    def _recompute_geometry(self) -> None:
        self.cols = max(32, self.cols)
        if self.total_clusters <= 0:
            self.rows = 64
            self.clusters_per_cell = 1
        else:
            desired_rows = max(32, min(256, math.ceil(self.target_cells / self.cols)))
            self.clusters_per_cell = max(
                1, math.ceil(self.total_clusters / (self.cols * desired_rows))
            )
            self.rows = max(
                1, math.ceil(self.total_clusters / (self.cols * self.clusters_per_cell))
            )
        n_cells = self.rows * self.cols
        self.cell_occupancy = np.zeros(n_cells, dtype=np.float32)
        self.cell_group = np.zeros(n_cells, dtype=np.uint8)
        self.cell_folder_idx = np.zeros(n_cells, dtype=np.uint16)
        self.cell_file_id = np.full(n_cells, -1, dtype=np.int32)
        self.cell_to_files.clear()
        self.folder_key_to_idx.clear()
        self.folder_palette_rgb = [(71, 85, 105)]

    def reconfigure(self, total_clusters: int, cols: int) -> None:
        self.total_clusters = total_clusters
        self.cols = cols
        self._recompute_geometry()

    @property
    def total_cells(self) -> int:
        return self.rows * self.cols

    def lcn_to_cell(self, lcn: int) -> int:
        if lcn < 0:
            return 0
        cell = lcn // self.clusters_per_cell
        return min(self.total_cells - 1, max(0, cell))

    def lcn_to_row_col(self, lcn: int) -> tuple[int, int]:
        cell = self.lcn_to_cell(lcn)
        return (cell // self.cols, cell % self.cols)

    def row_col_to_lcn_range(self, row: int, col: int) -> tuple[int, int]:
        row = max(0, min(self.rows - 1, row))
        col = max(0, min(self.cols - 1, col))
        cell = row * self.cols + col
        start = min(self.total_clusters - 1, cell * self.clusters_per_cell)
        end = min(self.total_clusters, (cell + 1) * self.clusters_per_cell)
        return (max(0, start), max(0, end))

    def update_from_bitmap(self, bitmap_bytes: bytes) -> None:
        """Project raw NTFS volume bitmap bytes onto cell_occupancy [0.0..1.0]."""
        if not bitmap_bytes or self.total_clusters <= 0:
            return
        raw = np.frombuffer(bitmap_bytes, dtype=np.uint8)
        if self.clusters_per_cell >= 16:
            # Fast byte-level popcount for ANY clusters_per_cell without unpacking gigabytes
            byte_starts = (np.arange(self.total_cells, dtype=np.int64) * self.clusters_per_cell) // 8
            byte_ends = ((np.arange(self.total_cells, dtype=np.int64) + 1) * self.clusters_per_cell + 7) // 8
            raw_len = len(raw)
            byte_starts = np.minimum(byte_starts, raw_len)
            byte_ends = np.minimum(byte_ends, raw_len)

            if self.clusters_per_cell % 8 == 0:
                bytes_per_cell = self.clusters_per_cell // 8
                needed_bytes = self.total_cells * bytes_per_cell
                counts = _POPCOUNT_LUT[raw[:needed_bytes]]
                if len(counts) < needed_bytes:
                    padded = np.zeros(needed_bytes, dtype=np.uint16)
                    padded[: len(counts)] = counts
                    counts = padded
                cell_sums = counts.reshape((self.total_cells, bytes_per_cell)).sum(axis=1, dtype=np.float32)
                self.cell_occupancy = np.clip(cell_sums / float(self.clusters_per_cell), 0.0, 1.0)
                return

            counts = _POPCOUNT_LUT[raw]
            prefix = np.empty(raw_len + 1, dtype=np.int64)
            prefix[0] = 0
            np.cumsum(counts, out=prefix[1:])
            cell_bits = (prefix[byte_ends] - prefix[byte_starts]).astype(np.float32)
            span_bits = np.maximum(1.0, ((byte_ends - byte_starts) * 8).astype(np.float32))
            self.cell_occupancy = np.clip(cell_bits / span_bits, 0.0, 1.0)
            return

        bits = np.unpackbits(raw, bitorder="little")[: self.total_clusters]
        needed = self.total_cells * self.clusters_per_cell
        if len(bits) < needed:
            padded = np.zeros(needed, dtype=np.uint8)
            padded[: len(bits)] = bits
            bits = padded
        else:
            bits = bits[:needed]
        reshaped = bits.reshape((self.total_cells, self.clusters_per_cell))
        self.cell_occupancy = reshaped.mean(axis=1, dtype=np.float32)

    @staticmethod
    def _file_folder_key(f: FileEntry) -> str:
        if f.is_locked or f.is_system:
            return "__system__"
        if is_recycle_bin_path(f.path):
            return "__recycle__"
        return get_top_level_folder(f.path)

    def project_files(self, files: list[FileEntry]) -> None:
        """Project all file extents onto the 2D grid by dominant cluster coverage."""
        n_cells = self.total_cells
        self.cell_group.fill(0)
        self.cell_folder_idx.fill(0)
        self.cell_file_id.fill(-1)
        self.cell_to_files.clear()
        self.file_by_id = {f.file_id: f for f in files}

        stats = build_top_folder_stats(files)
        self.folder_key_to_idx = {}
        self.folder_palette_rgb = [(71, 85, 105)]
        for st in stats:
            self.folder_key_to_idx[st.key] = len(self.folder_palette_rgb)
            self.folder_palette_rgb.append(st.rgb)

        group_list = list(FileGroup)
        group_to_idx = {g: i for i, g in enumerate(group_list)}
        cpc = max(1, self.clusters_per_cell)

        # Track (is_hard_system_or_locked, cluster_weight) so locked/system always stay visible,
        # while normal/fragmented groups compete by actual cluster coverage inside each cell.
        cell_hard = np.zeros(n_cells, dtype=np.uint8)
        cell_weight = np.zeros(n_cells, dtype=np.int64)

        for f in files:
            eff_group = f.effective_map_group
            g_idx = group_to_idx[eff_group]
            f_idx = self.folder_key_to_idx.get(self._file_folder_key(f), 0)
            is_hard = 1 if eff_group in (FileGroup.LOCKED_UNMOVABLE, FileGroup.SYSTEM_MFT) else 0
            for ext in f.extents:
                if ext.length <= 0 or ext.lcn < 0:
                    continue
                ext_end = ext.lcn + ext.length
                c_start = self.lcn_to_cell(ext.lcn)
                c_end = self.lcn_to_cell(ext_end - 1)
                for c in range(c_start, c_end + 1):
                    lst = self.cell_to_files.setdefault(c, [])
                    if not lst or lst[-1].file_id != f.file_id:
                        lst.append(f)

                    cell_lcn_s = c * cpc
                    cell_lcn_e = cell_lcn_s + cpc
                    ov = min(ext_end, cell_lcn_e) - max(ext.lcn, cell_lcn_s)
                    if ov <= 0:
                        ov = 1

                    if is_hard:
                        if not cell_hard[c] or ov >= cell_weight[c]:
                            cell_hard[c] = 1
                            cell_weight[c] = ov
                            self.cell_group[c] = g_idx
                            self.cell_folder_idx[c] = f_idx
                            self.cell_file_id[c] = f.file_id
                    elif not cell_hard[c] and ov >= cell_weight[c]:
                        cell_weight[c] = ov
                        self.cell_group[c] = g_idx
                        self.cell_folder_idx[c] = f_idx
                        self.cell_file_id[c] = f.file_id

    def _adjust_occupancy(self, extents: list[Extent], sign: float) -> None:
        """Add/subtract the exact per-cell cluster coverage of `extents` to cell_occupancy."""
        cpc = max(1, self.clusters_per_cell)
        n_cells = self.total_cells
        for ext in extents:
            if ext.length <= 0 or ext.lcn < 0:
                continue
            ext_end = ext.lcn + ext.length
            c_start = self.lcn_to_cell(ext.lcn)
            c_end = self.lcn_to_cell(ext_end - 1)
            for c in range(c_start, min(c_end, n_cells - 1) + 1):
                cell_s = c * cpc
                ov = min(ext_end, cell_s + cpc) - max(ext.lcn, cell_s)
                if ov > 0:
                    self.cell_occupancy[c] += sign * (ov / cpc)

    def update_moved_file(
        self,
        file_entry: FileEntry,
        old_extents: list[Extent],
        new_extents: list[Extent] | None = None,
    ) -> None:
        """Incrementally update only the cells touched by a single moved file (< 0.1 ms).

        `new_extents` is the layout right after this move; when moves are replayed in batches the
        file may already have moved again, so file_entry.extents is only the default.
        """
        new_exts = new_extents if new_extents is not None else file_entry.extents
        fid = file_entry.file_id
        group_list = list(FileGroup)
        group_to_idx = {g: i for i, g in enumerate(group_list)}
        cpc = max(1, self.clusters_per_cell)
        touched: set[int] = set()

        for ext in old_extents:
            if ext.length <= 0 or ext.lcn < 0:
                continue
            c_start = self.lcn_to_cell(ext.lcn)
            c_end = self.lcn_to_cell(ext.lcn + ext.length - 1)
            for c in range(c_start, c_end + 1):
                touched.add(c)
                lst = self.cell_to_files.get(c)
                if lst:
                    new_lst = [item for item in lst if item.file_id != fid]
                    if new_lst:
                        self.cell_to_files[c] = new_lst
                    else:
                        self.cell_to_files.pop(c, None)

        for ext in new_exts:
            if ext.length <= 0 or ext.lcn < 0:
                continue
            c_start = self.lcn_to_cell(ext.lcn)
            c_end = self.lcn_to_cell(ext.lcn + ext.length - 1)
            for c in range(c_start, c_end + 1):
                touched.add(c)
                lst = self.cell_to_files.setdefault(c, [])
                if all(item.file_id != fid for item in lst):
                    lst.append(file_entry)

        # Exact coverage delta instead of forcing touched cells to 0 % / 100 %
        self._adjust_occupancy(old_extents, -1.0)
        self._adjust_occupancy(new_exts, 1.0)

        for c in touched:
            self.cell_occupancy[c] = min(1.0, max(0.0, float(self.cell_occupancy[c])))
            lst = self.cell_to_files.get(c)
            if not lst:
                self.cell_group[c] = 0
                self.cell_folder_idx[c] = 0
                self.cell_file_id[c] = -1
            else:
                cell_lcn_s = c * cpc
                cell_lcn_e = cell_lcn_s + cpc
                best_f = lst[0]
                best_hard = -1
                best_weight = -1
                for item in lst:
                    eff = item.effective_map_group
                    hard = 1 if eff in (FileGroup.LOCKED_UNMOVABLE, FileGroup.SYSTEM_MFT) else 0
                    ov = 0
                    for ext in (new_exts if item.file_id == fid else item.extents):
                        if ext.lcn < cell_lcn_e and (ext.lcn + ext.length) > cell_lcn_s:
                            ov += min(ext.lcn + ext.length, cell_lcn_e) - max(ext.lcn, cell_lcn_s)
                    if (hard, ov) >= (best_hard, best_weight):
                        best_hard = hard
                        best_weight = ov
                        best_f = item
                self.cell_group[c] = group_to_idx[best_f.effective_map_group]
                self.cell_folder_idx[c] = self.folder_key_to_idx.get(self._file_folder_key(best_f), 0)
                self.cell_file_id[c] = best_f.file_id

    def files_at_row_col(self, row: int, col: int) -> list[FileEntry]:
        cell = max(0, min(self.total_cells - 1, row * self.cols + col))
        return list(self.cell_to_files.get(cell, []))

    def files_in_row(self, row: int) -> list[FileEntry]:
        row = max(0, min(self.rows - 1, row))
        seen: set[int] = set()
        result: list[FileEntry] = []
        base = row * self.cols
        for c in range(base, base + self.cols):
            for f in self.cell_to_files.get(c, ()):
                if f.file_id not in seen:
                    seen.add(f.file_id)
                    result.append(f)
        return result

    def render_rgba(
        self,
        focused_group: FileGroup | None = None,
        watcher_added_cells: dict[int, float] | None = None,
        watcher_freed_cells: dict[int, float] | None = None,
        color_mode: str = "types",
        focused_folder_key: str | None = None,
    ) -> np.ndarray:
        """Render (rows, cols, 4) uint8 RGBA image for fast Qt QImage display."""
        group_list = list(FileGroup)
        lut = np.zeros((len(group_list), 4), dtype=np.uint8)
        for idx, grp in enumerate(group_list):
            r, g, b = GROUP_META[grp].rgb
            lut[idx] = [r, g, b, 255]

        # Base colors from mapped file groups
        img = lut[self.cell_group].copy()

        # In TreeSize top-level folder mode, color non-status occupied cells by their top-level folder
        if color_mode == "folders" and len(self.folder_palette_rgb) > 1:
            f_lut = np.zeros((len(self.folder_palette_rgb), 4), dtype=np.uint8)
            for f_idx, (r, g, b) in enumerate(self.folder_palette_rgb):
                f_lut[f_idx] = [r, g, b, 255]
            free_idx = group_list.index(FileGroup.FREE)
            sys_idx = group_list.index(FileGroup.SYSTEM_MFT)
            lock_idx = group_list.index(FileGroup.LOCKED_UNMOVABLE)
            frag_idx = group_list.index(FileGroup.FRAGMENTED)
            folder_mask = (
                (self.cell_folder_idx > 0)
                & (self.cell_folder_idx < len(self.folder_palette_rgb))
                & (self.cell_group != free_idx)
                & (self.cell_group != sys_idx)
                & (self.cell_group != lock_idx)
                & (self.cell_group != frag_idx)
            )
            if np.any(folder_mask):
                img[folder_mask] = f_lut[self.cell_folder_idx[folder_mask]]

        # Where bitmap reports occupied clusters but no file extent was mapped yet, show OTHER
        unmapped_used = (self.cell_group == 0) & (self.cell_occupancy > 0.02)
        if np.any(unmapped_used):
            r, g, b = GROUP_META[FileGroup.OTHER].rgb
            img[unmapped_used] = [r, g, b, 255]

        # Modulate brightness slightly by occupancy for partially filled cells
        partial = (self.cell_group != 0) & (self.cell_occupancy > 0.0) & (self.cell_occupancy < 0.85)
        if np.any(partial):
            factor = 0.55 + 0.45 * self.cell_occupancy[partial, None]
            img[partial, :3] = np.clip(img[partial, :3].astype(np.float32) * factor, 0, 255).astype(np.uint8)

        # Dim non-matching items when a legend filter is active
        if color_mode == "folders" and focused_folder_key is not None:
            target_fidx = self.folder_key_to_idx.get(focused_folder_key, -1)
            non_match = (self.cell_folder_idx != target_fidx) & (self.cell_group != 0)
            img[non_match, :3] = (img[non_match, :3].astype(np.float32) * 0.22).astype(np.uint8)
        elif focused_group is not None and focused_group != FileGroup.FREE:
            target_idx = group_list.index(focused_group)
            non_match = (self.cell_group != target_idx) & (self.cell_group != 0)
            img[non_match, :3] = (img[non_match, :3].astype(np.float32) * 0.25).astype(np.uint8)

        # Live watcher activity pulse overlays
        if watcher_added_cells:
            for cell, alpha in watcher_added_cells.items():
                if 0 <= cell < self.total_cells and alpha > 0:
                    blend = min(1.0, alpha)
                    img[cell, 0] = int(img[cell, 0] * (1 - blend) + 16 * blend)
                    img[cell, 1] = int(img[cell, 1] * (1 - blend) + 235 * blend)
                    img[cell, 2] = int(img[cell, 2] * (1 - blend) + 150 * blend)
        if watcher_freed_cells:
            for cell, alpha in watcher_freed_cells.items():
                if 0 <= cell < self.total_cells and alpha > 0:
                    blend = min(1.0, alpha)
                    img[cell, 0] = int(img[cell, 0] * (1 - blend) + 56 * blend)
                    img[cell, 1] = int(img[cell, 1] * (1 - blend) + 189 * blend)
                    img[cell, 2] = int(img[cell, 2] * (1 - blend) + 248 * blend)

        return img.reshape((self.rows, self.cols, 4))
