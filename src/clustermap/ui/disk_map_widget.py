"""Interactive 2D sector/cluster map canvas with rulers, drag-and-drop preview, and zoom/pan."""

from __future__ import annotations

import json
import time

import numpy as np
from PySide6.QtCore import QMimeData, QPoint, QPointF, QRect, QRectF, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QDrag,
    QImage,
    QLinearGradient,
    QPainter,
    QPen,
)
from PySide6.QtWidgets import QToolTip, QWidget

from clustermap.map_projection import DiskMapGrid
from clustermap.models import (
    FileEntry,
    FileGroup,
    GROUP_META,
    PlacementSpeedEstimate,
    VolumeInfo,
)
from clustermap.speed_model import HddSpeedModel
from clustermap.ui.group_legend_panel import MIME_SELECTION
from clustermap.ui.theme import ACCENT, BG_BASE, BG_ELEVATED, BORDER_SUBTLE, MONO_FONT, SUCCESS, TEXT_SECONDARY, format_bytes

LEFT_RULER_W = 54
TOP_RULER_H = 22


class DiskMapWidget(QWidget):
    """High-density interactive cluster map with exact row/column drag-and-drop."""

    cell_clicked = Signal(int, int, int)  # (row, col, lcn_start)
    drag_preview_changed = Signal(object)  # PlacementSpeedEstimate | None
    drop_requested = Signal(dict, int, int, int)  # (payload, target_lcn, row, col)
    zoom_changed = Signal(float)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAcceptDrops(True)
        self.setMouseTracking(True)
        self.setMinimumSize(460, 320)

        self._grid: DiskMapGrid | None = None
        self._volume_info: VolumeInfo | None = None
        self._speed_model = HddSpeedModel()
        self._focused_group: FileGroup | None = None
        self._selected_files: list[FileEntry] = []
        self._file_by_id: dict[int, FileEntry] = {}

        self._image: QImage | None = None
        self._rgba_buf: np.ndarray | None = None  # keep backing buffer alive for QImage

        self._zoom: float = 1.0
        self._pan = QPointF(0.0, 0.0)
        self._panning = False
        self._pan_last = QPoint()
        self._drag_start_pos = QPoint()
        self._drag_candidate_file: FileEntry | None = None

        # Active transfer overlay
        self._active_src_lcn: int | None = None
        self._active_dst_lcn: int | None = None

        # Live watcher pulse cells: cell_idx -> expire_timestamp
        self._watcher_added: dict[int, float] = {}
        self._watcher_freed: dict[int, float] = {}

        # Drag-over ghost span preview
        self._ghost_payload: dict | None = None
        self._ghost_files: list[FileEntry] = []
        self._ghost_row: int = 0
        self._ghost_col: int = 0
        self._ghost_lcn: int = 0
        self._ghost_clusters: int = 0
        self._ghost_estimate: PlacementSpeedEstimate | None = None

    def set_speed_model(self, model: HddSpeedModel) -> None:
        self._speed_model = model

    def set_grid_data(
        self,
        grid: DiskMapGrid,
        volume_info: VolumeInfo,
        files: list[FileEntry],
    ) -> None:
        self._grid = grid
        self._volume_info = volume_info
        self._file_by_id = {f.file_id: f for f in files}
        self.rebuild_image()

    def set_focused_group(self, group: FileGroup | None) -> None:
        self._focused_group = group
        self.rebuild_image()

    def set_selected_files(self, files: list[FileEntry]) -> None:
        self._selected_files = list(files)
        self.update()

    def set_active_transfer(self, src_lcn: int | None, dst_lcn: int | None) -> None:
        self._active_src_lcn = src_lcn
        self._active_dst_lcn = dst_lcn
        self.update()

    def push_watcher_pulse(self, added_lcns: np.ndarray, freed_lcns: np.ndarray) -> None:
        if self._grid is None:
            return
        now = time.monotonic()
        expire = now + 2.0
        for lcn in added_lcns[:2000]:
            self._watcher_added[self._grid.lcn_to_cell(int(lcn))] = expire
        for lcn in freed_lcns[:2000]:
            self._watcher_freed[self._grid.lcn_to_cell(int(lcn))] = expire
        self.rebuild_image()

    def tick_watcher_fade(self) -> None:
        if not self._watcher_added and not self._watcher_freed:
            return
        now = time.monotonic()
        self._watcher_added = {k: v for k, v in self._watcher_added.items() if v > now}
        self._watcher_freed = {k: v for k, v in self._watcher_freed.items() if v > now}
        self.rebuild_image()

    def set_zoom(self, zoom: float) -> None:
        self._zoom = max(1.0, min(12.0, zoom))
        if self._zoom <= 1.01:
            self._pan = QPointF(0.0, 0.0)
        self.zoom_changed.emit(self._zoom)
        self.update()

    def reset_view(self) -> None:
        self._zoom = 1.0
        self._pan = QPointF(0.0, 0.0)
        self.zoom_changed.emit(self._zoom)
        self.update()

    def rebuild_image(self) -> None:
        if self._grid is None:
            self._image = None
            self.update()
            return
        now = time.monotonic()
        added_alpha = {c: max(0.0, min(1.0, (exp - now) / 2.0)) for c, exp in self._watcher_added.items()}
        freed_alpha = {c: max(0.0, min(1.0, (exp - now) / 2.0)) for c, exp in self._watcher_freed.items()}
        rgba = self._grid.render_rgba(
            focused_group=self._focused_group,
            watcher_added_cells=added_alpha if added_alpha else None,
            watcher_freed_cells=freed_alpha if freed_alpha else None,
        )
        self._rgba_buf = np.ascontiguousarray(rgba)
        h, w, _ = self._rgba_buf.shape
        self._image = QImage(
            self._rgba_buf.data,
            w,
            h,
            w * 4,
            QImage.Format.Format_RGBA8888,
        )
        self.update()

    def _canvas_rect(self) -> QRectF:
        return QRectF(
            LEFT_RULER_W,
            TOP_RULER_H,
            max(10.0, self.width() - LEFT_RULER_W - 4),
            max(10.0, self.height() - TOP_RULER_H - 4),
        )

    def _target_image_rect(self) -> QRectF:
        cr = self._canvas_rect()
        w = cr.width() * self._zoom
        h = cr.height() * self._zoom
        min_x = cr.right() - w
        min_y = cr.bottom() - h
        px = max(min_x, min(cr.left(), cr.left() + self._pan.x()))
        py = max(min_y, min(cr.top(), cr.top() + self._pan.y()))
        self._pan = QPointF(px - cr.left(), py - cr.top())
        return QRectF(px, py, w, h)

    def _pos_to_row_col(self, pos: QPointF) -> tuple[int, int] | None:
        if self._grid is None:
            return None
        ir = self._target_image_rect()
        if not ir.contains(pos):
            return None
        fx = (pos.x() - ir.left()) / max(1.0, ir.width())
        fy = (pos.y() - ir.top()) / max(1.0, ir.height())
        col = max(0, min(self._grid.cols - 1, int(fx * self._grid.cols)))
        row = max(0, min(self._grid.rows - 1, int(fy * self._grid.rows)))
        return (row, col)

    def _cell_rect(self, row: int, col: int, ir: QRectF) -> QRectF:
        assert self._grid is not None
        cw = ir.width() / self._grid.cols
        ch = ir.height() / self._grid.rows
        return QRectF(ir.left() + col * cw, ir.top() + row * ch, cw, ch)

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(BG_BASE))

        cr = self._canvas_rect()
        if self._grid is None or self._image is None:
            painter.setPen(QColor(TEXT_SECONDARY))
            painter.drawText(
                cr,
                Qt.AlignmentFlag.AlignCenter,
                "Disk sektör haritasını görmek için yukarıdan bir sürücü seçip 'Diski Tara'ya basın.",
            )
            return

        ir = self._target_image_rect()

        # Draw Top Column Ruler
        self._draw_top_ruler(painter, cr, ir)
        # Draw Left Zone Speed Strip + Row Ruler
        self._draw_left_ruler(painter, cr, ir)

        # Clip to canvas area for zoomed map + overlays
        painter.save()
        painter.setClipRect(cr)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
        painter.drawImage(ir, self._image)

        # Subtle grid row lines when zoomed in
        if self._zoom >= 2.2:
            painter.setPen(QPen(QColor(255, 255, 255, 18), 1))
            ch = ir.height() / self._grid.rows
            for r in range(self._grid.rows + 1):
                y = ir.top() + r * ch
                if cr.top() <= y <= cr.bottom():
                    painter.drawLine(QPointF(cr.left(), y), QPointF(cr.right(), y))

        # Selected files & fragment connector lines
        if self._selected_files:
            self._draw_selection_overlay(painter, ir)

        # Active defrag / move transfer arrow
        if self._active_src_lcn is not None and self._active_dst_lcn is not None:
            self._draw_transfer_overlay(painter, ir, self._active_src_lcn, self._active_dst_lcn)

        # Drag-and-drop Ghost Span Preview + HUD pill
        if self._ghost_payload is not None and self._ghost_clusters > 0:
            self._draw_ghost_preview(painter, cr, ir)

        painter.restore()

        # Canvas border
        painter.setPen(QPen(QColor(BORDER_SUBTLE), 1))
        painter.drawRect(cr)

    def _draw_top_ruler(self, painter: QPainter, cr: QRectF, ir: QRectF) -> None:
        assert self._grid is not None
        painter.fillRect(QRectF(cr.left(), 0, cr.width(), TOP_RULER_H), QColor(BG_ELEVATED))
        painter.setPen(QColor(TEXT_SECONDARY))
        font = painter.font()
        font.setFamily("Consolas")
        font.setPointSize(8)
        painter.setFont(font)

        step = max(8, self._grid.cols // 8)
        for col in range(0, self._grid.cols, step):
            x = ir.left() + (col / self._grid.cols) * ir.width()
            if cr.left() - 2 <= x <= cr.right() - 12:
                pct = int((col / self._grid.cols) * 100)
                painter.drawLine(QPointF(x, TOP_RULER_H - 5), QPointF(x, TOP_RULER_H))
                painter.drawText(QPointF(x + 3, TOP_RULER_H - 7), f"{col} (%{pct})")

    def _draw_left_ruler(self, painter: QPainter, cr: QRectF, ir: QRectF) -> None:
        assert self._grid is not None
        painter.fillRect(QRectF(0, cr.top(), LEFT_RULER_W, cr.height()), QColor(BG_ELEVATED))

        # Zone speed strip (Outer fast -> Inner slow)
        grad = QLinearGradient(0, cr.top(), 0, cr.bottom())
        grad.setColorAt(0.0, QColor("#10b981"))
        grad.setColorAt(0.45, QColor("#38bdf8"))
        grad.setColorAt(1.0, QColor("#f97316"))
        painter.fillRect(QRectF(2, cr.top(), 5, cr.height()), grad)

        painter.setPen(QColor(TEXT_SECONDARY))
        font = painter.font()
        font.setFamily("Consolas")
        font.setPointSize(8)
        painter.setFont(font)

        row_step = max(4, self._grid.rows // 12)
        for r in range(0, self._grid.rows, row_step):
            y = ir.top() + (r / self._grid.rows) * ir.height()
            if cr.top() <= y <= cr.bottom() - 8:
                painter.drawLine(QPointF(LEFT_RULER_W - 5, y), QPointF(LEFT_RULER_W, y))
                painter.drawText(QPointF(10, y + 9), f"S{r}")

    def _draw_selection_overlay(self, painter: QPainter, ir: QRectF) -> None:
        assert self._grid is not None
        pen_box = QPen(QColor("#ffffff"), 1.5)
        pen_link = QPen(QColor(ACCENT), 1.0, Qt.PenStyle.DashLine)

        for f in self._selected_files[:40]:
            centers: list[QPointF] = []
            for ext in f.extents[:64]:
                c_start = self._grid.lcn_to_cell(ext.lcn)
                c_end = self._grid.lcn_to_cell(ext.lcn + ext.length - 1)
                for c in range(c_start, min(c_end + 1, c_start + 512)):
                    r = c // self._grid.cols
                    col = c % self._grid.cols
                    rect = self._cell_rect(r, col, ir)
                    painter.setPen(pen_box)
                    painter.drawRect(rect)
                    if c == c_start:
                        centers.append(rect.center())
            if len(centers) > 1:
                painter.setPen(pen_link)
                for i in range(len(centers) - 1):
                    painter.drawLine(centers[i], centers[i + 1])

    def _draw_transfer_overlay(self, painter: QPainter, ir: QRectF, src_lcn: int, dst_lcn: int) -> None:
        assert self._grid is not None
        sr, sc = self._grid.lcn_to_row_col(src_lcn)
        dr, dc = self._grid.lcn_to_row_col(dst_lcn)
        s_rect = self._cell_rect(sr, sc, ir).adjusted(-2, -2, 2, 2)
        d_rect = self._cell_rect(dr, dc, ir).adjusted(-2, -2, 2, 2)

        painter.setPen(QPen(QColor("#f97316"), 2))
        painter.drawRect(s_rect)
        painter.setPen(QPen(QColor(SUCCESS), 2))
        painter.drawRect(d_rect)
        painter.setPen(QPen(QColor("#e6edf5"), 1.5, Qt.PenStyle.DotLine))
        painter.drawLine(s_rect.center(), d_rect.center())

    def _draw_ghost_preview(self, painter: QPainter, cr: QRectF, ir: QRectF) -> None:
        assert self._grid is not None
        start_cell = self._grid.lcn_to_cell(self._ghost_lcn)
        span_cells = max(1, (self._ghost_clusters + self._grid.clusters_per_cell - 1) // self._grid.clusters_per_cell)
        end_cell = min(self._grid.total_cells - 1, start_cell + span_cells - 1)

        locked_idx = list(FileGroup).index(FileGroup.LOCKED_UNMOVABLE)
        sys_idx = list(FileGroup).index(FileGroup.SYSTEM_MFT)

        for c in range(start_cell, min(end_cell + 1, start_cell + 2048)):
            r = c // self._grid.cols
            col = c % self._grid.cols
            rect = self._cell_rect(r, col, ir)
            grp_idx = int(self._grid.cell_group[c])
            if grp_idx in (locked_idx, sys_idx):
                painter.fillRect(rect, QColor(225, 29, 72, 175))
                painter.setPen(QPen(QColor("#fb7185"), 1))
                painter.drawRect(rect)
            else:
                painter.fillRect(rect, QColor(56, 189, 248, 120))
                painter.setPen(QPen(QColor("#7dd3fc"), 1))
                painter.drawRect(rect)

        # On-canvas HUD pill
        if self._ghost_estimate is not None:
            est = self._ghost_estimate
            hud_text = (
                f"Satır {est.target_row}, Sütun {est.target_col} | "
                f"{est.zone_name} | Tahmini: {est.estimated_mb_s:.1f} MB/s"
            )
            pill_w = min(cr.width() - 20, len(hud_text) * 7 + 20)
            pill_rect = QRectF(cr.left() + 10, cr.top() + 10, pill_w, 26)
            painter.fillRect(pill_rect, QColor(12, 15, 20, 225))
            painter.setPen(QPen(QColor(ACCENT), 1))
            painter.drawRoundedRect(pill_rect, 4, 4)
            painter.setPen(QColor("#e6edf5"))
            font = painter.font()
            font.setFamily("Consolas")
            font.setPointSize(9)
            painter.setFont(font)
            painter.drawText(pill_rect, Qt.AlignmentFlag.AlignCenter, hud_text)

    # --- Mouse & Wheel interaction ---

    def wheelEvent(self, event) -> None:  # noqa: N802
        delta = event.angleDelta().y()
        if delta > 0:
            self.set_zoom(self._zoom * 1.25)
        elif delta < 0:
            self.set_zoom(self._zoom / 1.25)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() in (Qt.MouseButton.MiddleButton, Qt.MouseButton.RightButton):
            self._panning = True
            self._pan_last = event.pos()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            return

        if event.button() == Qt.MouseButton.LeftButton and self._grid is not None:
            self._drag_start_pos = event.pos()
            rc = self._pos_to_row_col(event.position())
            self._drag_candidate_file = None
            if rc is not None:
                row, col = rc
                lcn_start, _ = self._grid.row_col_to_lcn_range(row, col)
                files = self._grid.files_at_row_col(row, col)
                movable = [f for f in files if not f.is_locked and not f.is_system]
                if movable:
                    self._drag_candidate_file = movable[0]
                self.cell_clicked.emit(row, col, lcn_start)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._panning:
            delta = event.pos() - self._pan_last
            self._pan_last = event.pos()
            self._pan += QPointF(delta.x(), delta.y())
            self.update()
            return

        # Initiate internal map drag if user drags a movable file cell
        if (
            (event.buttons() & Qt.MouseButton.LeftButton)
            and self._drag_candidate_file is not None
            and (event.pos() - self._drag_start_pos).manhattanLength() >= 10
        ):
            f = self._drag_candidate_file
            self._drag_candidate_file = None
            payload = {"kind": "files", "label": f.name, "file_ids": [f.file_id]}
            mime = QMimeData()
            mime.setData(MIME_SELECTION, json.dumps(payload).encode("utf-8"))
            drag = QDrag(self)
            drag.setMimeData(mime)
            drag.exec(Qt.DropAction.MoveAction)
            return

        # Hover tooltip
        if self._grid is not None and self._volume_info is not None:
            rc = self._pos_to_row_col(event.position())
            if rc is not None:
                row, col = rc
                lcn_s, lcn_e = self._grid.row_col_to_lcn_range(row, col)
                zone_pct = lcn_s / max(1, self._volume_info.total_clusters)
                mb_s = self._speed_model.raw_mb_s_at_zone(zone_pct)
                files = self._grid.files_at_row_col(row, col)
                if files:
                    top_f = files[0]
                    grp_label = GROUP_META[top_f.effective_map_group].label_tr
                    extra = f" (+{len(files) - 1} dosya)" if len(files) > 1 else ""
                    tip = (
                        f"Satır {row} · Sütun {col} | LCN {lcn_s:,}–{lcn_e:,}\n"
                        f"{top_f.name}{extra}\n"
                        f"Grup: {grp_label} · {top_f.fragment_count} parça · {format_bytes(top_f.size_bytes)}\n"
                        f"Bölge Hızı: ~{mb_s:.1f} MB/s"
                    )
                else:
                    tip = (
                        f"Satır {row} · Sütun {col} | LCN {lcn_s:,}–{lcn_e:,}\n"
                        f"Boş Alan · Bölge Hızı: ~{mb_s:.1f} MB/s"
                    )
                QToolTip.showText(event.globalPosition().toPoint(), tip, self)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if self._panning:
            self._panning = False
            self.setCursor(Qt.CursorShape.ArrowCursor)

    # --- Drag & Drop onto exact row/col ---

    def _parse_mime(self, mime: QMimeData) -> tuple[dict, list[FileEntry]] | None:
        if not mime.hasFormat(MIME_SELECTION):
            return None
        try:
            payload = json.loads(bytes(mime.data(MIME_SELECTION)).decode("utf-8"))
        except Exception:
            return None
        file_ids = payload.get("file_ids", [])
        files = [self._file_by_id[fid] for fid in file_ids if fid in self._file_by_id]
        if not files:
            return None
        return (payload, files)

    def dragEnterEvent(self, event) -> None:  # noqa: N802
        if self._grid is None or self._volume_info is None:
            event.ignore()
            return
        parsed = self._parse_mime(event.mimeData())
        if parsed is None:
            event.ignore()
            return
        payload, files = parsed
        self._ghost_payload = payload
        self._ghost_files = files
        self._ghost_clusters = sum(max(1, f.cluster_count) for f in files)
        event.acceptProposedAction()

    def dragMoveEvent(self, event) -> None:  # noqa: N802
        if self._grid is None or self._volume_info is None or self._ghost_payload is None:
            event.ignore()
            return
        rc = self._pos_to_row_col(event.position())
        if rc is None:
            event.ignore()
            return
        row, col = rc
        lcn_start, _ = self._grid.row_col_to_lcn_range(row, col)
        self._ghost_row = row
        self._ghost_col = col
        self._ghost_lcn = lcn_start

        est = self._speed_model.estimate_placement(
            label=str(self._ghost_payload.get("label", "Seçim")),
            files=self._ghost_files,
            target_lcn=lcn_start,
            target_row=row,
            target_col=col,
            total_clusters=self._volume_info.total_clusters,
            bytes_per_cluster=self._volume_info.bytes_per_cluster,
            is_preview=True,
        )
        self._ghost_estimate = est
        self.drag_preview_changed.emit(est)
        self.update()
        event.acceptProposedAction()

    def dragLeaveEvent(self, event) -> None:  # noqa: N802
        self._clear_ghost()
        self.drag_preview_changed.emit(None)

    def dropEvent(self, event) -> None:  # noqa: N802
        if self._grid is None or self._ghost_payload is None:
            event.ignore()
            return
        rc = self._pos_to_row_col(event.position())
        if rc is None:
            self._clear_ghost()
            event.ignore()
            return
        row, col = rc
        lcn_start, _ = self._grid.row_col_to_lcn_range(row, col)
        payload = dict(self._ghost_payload)
        self._clear_ghost()
        event.acceptProposedAction()
        self.drop_requested.emit(payload, lcn_start, row, col)

    def _clear_ghost(self) -> None:
        self._ghost_payload = None
        self._ghost_files = []
        self._ghost_clusters = 0
        self._ghost_estimate = None
        self.update()
