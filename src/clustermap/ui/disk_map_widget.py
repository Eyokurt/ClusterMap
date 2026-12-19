"""Interactive 2D sector/cluster map canvas with rulers, drag-and-drop preview, and zoom/pan."""

from __future__ import annotations

import json
import math
import time

import numpy as np
from PySide6.QtCore import QMimeData, QPoint, QPointF, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QBrush,
    QColor,
    QDrag,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPolygonF,
)
from PySide6.QtWidgets import QToolTip, QWidget

from clustermap.map_projection import DiskMapGrid
from clustermap.models import (
    FileEntry,
    FileGroup,
    GROUP_META,
    PlacementSpeedEstimate,
    VolumeInfo,
    get_top_level_display_name,
)
from clustermap.speed_model import HddSpeedModel
from clustermap.ui.group_legend_panel import MIME_SELECTION
from clustermap.ui.icons import make_icon
from clustermap.ui.theme import (
    ACCENT,
    BG_BASE,
    BG_PANEL,
    BORDER_SUBTLE,
    TEXT_MUTED,
    TEXT_PRIMARY,
    TEXT_SECONDARY,
    format_bytes,
)

LEFT_RULER_W = 64
TOP_RULER_H = 22

_DEFAULT_EMPTY_TITLE = "Henüz bir disk taranmadı"
_DEFAULT_EMPTY_HINT = (
    "Üstten bir sürücü seçip 'Diski Tara'ya (F5) basın. Yönetici yetkisi olmadan "
    "'SIM: Simülasyon HDD' ile her özelliği güvenle deneyebilirsiniz."
)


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
        self.setMinimumSize(420, 240)

        self._grid: DiskMapGrid | None = None
        self._volume_info: VolumeInfo | None = None
        self._speed_model = HddSpeedModel()
        self._color_mode: str = "folders"
        self._focused_group: FileGroup | None = None
        self._focused_folder: str | None = None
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

        # Active transfer overlay & animation state
        self._active_src_lcn: int | None = None
        self._active_dst_lcn: int | None = None
        self._active_label: str = ""
        self._active_clusters: int = 0
        self._active_speed_mb_s: float = 0.0
        self._transfer_phase: float = 0.0
        self._transfer_trails: list[tuple[int, int, float]] = []
        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(33)
        self._anim_timer.timeout.connect(self._on_anim_tick)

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
        self._ghost_baseline: tuple[float, float, int, float] | None = None
        self._ghost_cell: tuple[int, int] | None = None

        # Hovered cell outline (row, col) and the empty-state texts
        self._hover_cell: tuple[int, int] | None = None
        self._empty_title = _DEFAULT_EMPTY_TITLE
        self._empty_hint = _DEFAULT_EMPTY_HINT
        self._empty_icon = make_icon("disk", TEXT_MUTED, 40)

        # Optimization preview mode (read-only)
        self._preview_mode: bool = False
        self._preview_banner_text: str = ""
        # Drops/drag starts are refused while another job is running or the scan is incomplete
        self._drop_enabled: bool = True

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

    def set_empty_message(self, title: str | None = None, hint: str | None = None) -> None:
        """Texts shown while there is no map (default: the "scan a drive" invitation)."""
        self._empty_title = title or _DEFAULT_EMPTY_TITLE
        self._empty_hint = _DEFAULT_EMPTY_HINT if hint is None else hint
        self.update()

    def clear_grid(self) -> None:
        """Forget the current map (new scan started): no stale cells, files or overlays."""
        self._grid = None
        self._volume_info = None
        self._file_by_id = {}
        self._selected_files = []
        self._hover_cell = None
        self._empty_title = _DEFAULT_EMPTY_TITLE
        self._empty_hint = _DEFAULT_EMPTY_HINT
        self._watcher_added.clear()
        self._watcher_freed.clear()
        self._drag_candidate_file = None
        self._clear_ghost()
        self.set_active_transfer(None, None)
        self.rebuild_image()

    def set_drop_enabled(self, enabled: bool) -> None:
        self._drop_enabled = enabled
        if not enabled:
            self._drag_candidate_file = None

    def set_color_mode(self, mode: str) -> None:
        if mode in ("folders", "types"):
            self._color_mode = mode
            self.rebuild_image()

    def set_focused_group(self, group: FileGroup | None) -> None:
        self._focused_group = group
        self.rebuild_image()

    def set_focused_folder(self, folder_key: str | None) -> None:
        self._focused_folder = folder_key
        self.rebuild_image()

    def set_selected_files(self, files: list[FileEntry]) -> None:
        self._selected_files = list(files)
        self.update()

    def set_preview_mode(self, active: bool, banner_text: str = "") -> None:
        self._preview_mode = active
        self._preview_banner_text = banner_text
        if active:
            self._ghost_payload = None
            self._ghost_files = []
            self._ghost_clusters = 0
            self._ghost_estimate = None
            self._drag_candidate_file = None
        self.update()

    def set_active_transfer(
        self,
        src_lcn: int | None,
        dst_lcn: int | None,
        label: str = "",
        cluster_count: int = 0,
        speed_mb_s: float = 0.0,
    ) -> None:
        now = time.monotonic()
        if (
            self._active_src_lcn is not None
            and self._active_dst_lcn is not None
            and (self._active_src_lcn != src_lcn or self._active_dst_lcn != dst_lcn)
        ):
            self._transfer_trails.append((self._active_src_lcn, self._active_dst_lcn, now + 1.4))
            if len(self._transfer_trails) > 6:
                self._transfer_trails = self._transfer_trails[-6:]

        self._active_src_lcn = src_lcn
        self._active_dst_lcn = dst_lcn
        self._active_label = label
        self._active_clusters = max(0, cluster_count)
        self._active_speed_mb_s = max(0.0, speed_mb_s)

        has_active = src_lcn is not None and dst_lcn is not None
        if has_active or self._transfer_trails:
            if not self._anim_timer.isActive():
                self._anim_timer.start()
        elif self._anim_timer.isActive():
            self._anim_timer.stop()
        self.update()

    def _on_anim_tick(self) -> None:
        now = time.monotonic()
        if self._transfer_trails:
            self._transfer_trails = [t for t in self._transfer_trails if t[2] > now]
        self._transfer_phase = (self._transfer_phase + 0.045) % 1.0
        has_active = self._active_src_lcn is not None and self._active_dst_lcn is not None
        if not has_active and not self._transfer_trails:
            self._anim_timer.stop()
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

    def zoom_by(self, factor: float) -> None:
        self.set_zoom(self._zoom * factor)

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
            color_mode=self._color_mode,
            focused_folder_key=self._focused_folder,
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
            self._draw_empty_state(painter)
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

        # Hovered cell outline (skipped while dragging: the ghost span shows the target)
        if self._hover_cell is not None and self._ghost_payload is None:
            hr, hc = self._hover_cell
            if hr < self._grid.rows and hc < self._grid.cols:
                painter.setPen(QPen(QColor(255, 255, 255, 150), 1))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRect(self._cell_rect(hr, hc, ir).adjusted(0, 0, -1, -1))

        # Active defrag / move transfer arc & trails
        if (self._active_src_lcn is not None and self._active_dst_lcn is not None) or self._transfer_trails:
            self._draw_transfer_overlay(painter, cr, ir)

        # Drag-and-drop Ghost Span Preview + HUD pill
        if self._ghost_payload is not None and self._ghost_clusters > 0:
            self._draw_ghost_preview(painter, cr, ir)

        painter.restore()

        # Canvas border
        if self._preview_mode:
            painter.setPen(QPen(QColor(ACCENT), 2))
            painter.drawRect(cr)
            self._draw_preview_banner(painter, cr)
        else:
            painter.setPen(QPen(QColor(BORDER_SUBTLE), 1))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(cr)

    def _draw_empty_state(self, painter: QPainter) -> None:
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        area = QRectF(self.rect()).adjusted(12, 12, -12, -12)
        painter.setPen(QPen(QColor(BORDER_SUBTLE), 1, Qt.PenStyle.DashLine))
        painter.setBrush(QColor(BG_PANEL))
        painter.drawRoundedRect(area, 8, 8)

        block_w = min(area.width() - 40, 460.0)
        icon_sz = 40
        cx = area.center().x()
        top = area.center().y() - 62
        painter.drawPixmap(int(cx - icon_sz / 2), int(top), self._empty_icon.pixmap(icon_sz, icon_sz))

        font = painter.font()
        font.setPointSizeF(11.5)
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(QColor(TEXT_PRIMARY))
        title_rect = QRectF(cx - block_w / 2, top + icon_sz + 12, block_w, 24)
        painter.drawText(title_rect, Qt.AlignmentFlag.AlignCenter, self._empty_title)

        font.setPointSizeF(9.0)
        font.setBold(False)
        painter.setFont(font)
        painter.setPen(QColor(TEXT_SECONDARY))
        hint_rect = QRectF(cx - block_w / 2, title_rect.bottom() + 6, block_w, 60)
        painter.drawText(
            hint_rect,
            int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop) | int(Qt.TextFlag.TextWordWrap),
            self._empty_hint,
        )
        painter.restore()

    def _draw_preview_banner(self, painter: QPainter, cr: QRectF) -> None:
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        text = self._preview_banner_text or "ÖNİZLEME MODU — DİSK DEĞİŞTİRİLMEDİ"
        font = painter.font()
        font.setFamily("Consolas")
        font.setPointSize(9)
        font.setBold(True)
        painter.setFont(font)
        fm = painter.fontMetrics()
        pill_w = min(cr.width() - 20.0, fm.horizontalAdvance(text) + 22.0)
        pill_h = 26.0
        pill_rect = QRectF(cr.right() - pill_w - 10.0, cr.top() + 10.0, pill_w, pill_h)
        painter.setPen(QPen(QColor(ACCENT), 1.4))
        painter.setBrush(QBrush(QColor(12, 15, 20, 232)))
        painter.drawRoundedRect(pill_rect, 4.0, 4.0)
        painter.setPen(QColor("#e6edf5"))
        painter.drawText(pill_rect, Qt.AlignmentFlag.AlignCenter, text)
        painter.restore()

    def _draw_top_ruler(self, painter: QPainter, cr: QRectF, ir: QRectF) -> None:
        """Column numbers (the position *within* a row; disk position is on the left ruler)."""
        assert self._grid is not None
        painter.fillRect(QRectF(cr.left(), 0, cr.width(), TOP_RULER_H), QColor(BG_PANEL))
        font = painter.font()
        font.setFamily("Consolas")
        font.setPointSize(8)
        painter.setFont(font)

        # Corner caption above the left ruler
        painter.setPen(QColor(TEXT_MUTED))
        painter.drawText(
            QRectF(0, 0, LEFT_RULER_W - 4, TOP_RULER_H),
            int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
            "satır · %",
        )

        step = max(8, self._grid.cols // 8)
        painter.setPen(QColor(TEXT_SECONDARY))
        for col in range(0, self._grid.cols, step):
            x = ir.left() + (col / self._grid.cols) * ir.width()
            if cr.left() - 2 <= x <= cr.right() - 12:
                painter.drawLine(QPointF(x, TOP_RULER_H - 5), QPointF(x, TOP_RULER_H))
                painter.drawText(QPointF(x + 3, TOP_RULER_H - 7), f"{col}")

    def _draw_left_ruler(self, painter: QPainter, cr: QRectF, ir: QRectF) -> None:
        """Row number and disk position (% from the fast outer edge) beside a speed strip."""
        assert self._grid is not None
        painter.fillRect(QRectF(0, cr.top(), LEFT_RULER_W, cr.height()), QColor(BG_PANEL))

        # Zone speed strip (Outer fast -> Inner slow), follows zoom/pan of the map
        strip_top = max(cr.top(), ir.top())
        strip_bottom = min(cr.bottom(), ir.bottom())
        grad = QLinearGradient(0, ir.top(), 0, ir.bottom())
        grad.setColorAt(0.0, QColor("#10b981"))
        grad.setColorAt(0.45, QColor("#38bdf8"))
        grad.setColorAt(1.0, QColor("#f97316"))
        painter.fillRect(QRectF(3, strip_top, 4, max(0.0, strip_bottom - strip_top)), grad)

        font = painter.font()
        font.setFamily("Consolas")
        font.setPointSize(8)
        painter.setFont(font)

        rows = self._grid.rows
        # Keep labels at least ~26 px apart whatever the zoom level
        px_per_row = ir.height() / max(1, rows)
        row_step = max(1, math.ceil(26.0 / max(0.01, px_per_row)))
        nice = next((n for n in (1, 2, 4, 5, 8, 10, 16, 20, 25, 32, 50, 64, 100) if n >= row_step), row_step)
        for r in range(0, rows, nice):
            y = ir.top() + (r / rows) * ir.height()
            if cr.top() <= y <= cr.bottom() - 8:
                painter.setPen(QColor(BORDER_SUBTLE))
                painter.drawLine(QPointF(LEFT_RULER_W - 5, y), QPointF(LEFT_RULER_W, y))
                painter.setPen(QColor(TEXT_SECONDARY))
                painter.drawText(QPointF(11, y + 10), f"{r}")
                painter.setPen(QColor(TEXT_MUTED))
                pct = r / rows * 100.0
                label = f"%{pct:.0f}"
                fm = painter.fontMetrics()
                painter.drawText(QPointF(LEFT_RULER_W - 7 - fm.horizontalAdvance(label), y + 10), label)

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

    @staticmethod
    def _bezier_arc_points(p0: QPointF, p2: QPointF, cr: QRectF) -> tuple[QPointF, QPainterPath]:
        """Compute quadratic Bezier control point & path curving gently inward inside `cr`."""
        dx = p2.x() - p0.x()
        dy = p2.y() - p0.y()
        dist = math.hypot(dx, dy)
        mid = QPointF((p0.x() + p2.x()) * 0.5, (p0.y() + p2.y()) * 0.5)
        if dist < 1e-3:
            p1 = QPointF(mid.x(), max(cr.top() + 8.0, mid.y() - 22.0))
        else:
            nx = -dy / dist
            ny = dx / dist
            # Choose normal direction pointing toward canvas center so arc stays inside viewport
            c_center = cr.center()
            if (c_center.x() - mid.x()) * nx + (c_center.y() - mid.y()) * ny < 0:
                nx, ny = -nx, -ny
            bend = max(18.0, min(95.0, dist * 0.22))
            p1 = QPointF(
                max(cr.left() + 8.0, min(cr.right() - 8.0, mid.x() + nx * bend)),
                max(cr.top() + 8.0, min(cr.bottom() - 8.0, mid.y() + ny * bend)),
            )
        path = QPainterPath(p0)
        path.quadTo(p1, p2)
        return (p1, path)

    @staticmethod
    def _quad_bezier_eval(p0: QPointF, p1: QPointF, p2: QPointF, t: float) -> tuple[QPointF, QPointF]:
        """Evaluate quadratic Bezier point and tangent vector at parameter t in [0, 1]."""
        u = 1.0 - t
        px = (u * u) * p0.x() + (2.0 * u * t) * p1.x() + (t * t) * p2.x()
        py = (u * u) * p0.y() + (2.0 * u * t) * p1.y() + (t * t) * p2.y()
        tx = 2.0 * u * (p1.x() - p0.x()) + 2.0 * t * (p2.x() - p1.x())
        ty = 2.0 * u * (p1.y() - p0.y()) + 2.0 * t * (p2.y() - p1.y())
        return (QPointF(px, py), QPointF(tx, ty))

    @staticmethod
    def _draw_corner_brackets(
        painter: QPainter, rect: QRectF, color: QColor, arm: float = 5.0, width: float = 1.8
    ) -> None:
        """Draw crisp L-shaped tactical reticle corner brackets around `rect`."""
        painter.setPen(QPen(color, width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.SquareCap))
        l, t, r, b = rect.left(), rect.top(), rect.right(), rect.bottom()
        a = min(arm, rect.width() * 0.45, rect.height() * 0.45)
        # Top-left
        painter.drawLine(QPointF(l, t + a), QPointF(l, t))
        painter.drawLine(QPointF(l, t), QPointF(l + a, t))
        # Top-right
        painter.drawLine(QPointF(r - a, t), QPointF(r, t))
        painter.drawLine(QPointF(r, t), QPointF(r, t + a))
        # Bottom-left
        painter.drawLine(QPointF(l, b - a), QPointF(l, b))
        painter.drawLine(QPointF(l, b), QPointF(l + a, b))
        # Bottom-right
        painter.drawLine(QPointF(r - a, b), QPointF(r, b))
        painter.drawLine(QPointF(r, b), QPointF(r, b - a))

    def _draw_transfer_overlay(self, painter: QPainter, cr: QRectF, ir: QRectF) -> None:
        assert self._grid is not None
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        now = time.monotonic()

        # 1) Fading recent-transfer trails
        for t_src, t_dst, exp in self._transfer_trails:
            alpha = max(0.0, min(1.0, (exp - now) / 1.4))
            if alpha <= 0.01:
                continue
            tsr, tsc = self._grid.lcn_to_row_col(t_src)
            tdr, tdc = self._grid.lcn_to_row_col(t_dst)
            p0 = self._cell_rect(tsr, tsc, ir).center()
            p2 = self._cell_rect(tdr, tdc, ir).center()
            _, t_path = self._bezier_arc_points(p0, p2, cr)
            trail_col = QColor(56, 189, 248, int(alpha * 105))
            painter.setPen(QPen(trail_col, 1.3, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawPath(t_path)
            flash_col = QColor(16, 185, 129, int(alpha * 145))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(flash_col))
            painter.drawEllipse(p2, 2.5 + (1.0 - alpha) * 4.0, 2.5 + (1.0 - alpha) * 4.0)

        if self._active_src_lcn is None or self._active_dst_lcn is None:
            painter.restore()
            return

        sr, sc = self._grid.lcn_to_row_col(self._active_src_lcn)
        dr, dc = self._grid.lcn_to_row_col(self._active_dst_lcn)
        s_rect = self._cell_rect(sr, sc, ir).adjusted(-2.5, -2.5, 2.5, 2.5)
        d_rect = self._cell_rect(dr, dc, ir).adjusted(-2.5, -2.5, 2.5, 2.5)

        # Optional span highlight for multi-cell moves (up to 16 cells)
        if self._active_clusters > 0:
            span_cells = min(
                16,
                max(1, (self._active_clusters + self._grid.clusters_per_cell - 1) // self._grid.clusters_per_cell),
            )
            s_cell0 = self._grid.lcn_to_cell(self._active_src_lcn)
            d_cell0 = self._grid.lcn_to_cell(self._active_dst_lcn)
            for k in range(span_cells):
                sc_k = min(self._grid.total_cells - 1, s_cell0 + k)
                dc_k = min(self._grid.total_cells - 1, d_cell0 + k)
                painter.fillRect(
                    self._cell_rect(sc_k // self._grid.cols, sc_k % self._grid.cols, ir),
                    QColor(249, 115, 22, 75),
                )
                painter.fillRect(
                    self._cell_rect(dc_k // self._grid.cols, dc_k % self._grid.cols, ir),
                    QColor(16, 185, 129, 85),
                )

        p0 = s_rect.center()
        p2 = d_rect.center()
        p1, arc_path = self._bezier_arc_points(p0, p2, cr)

        # 2) Outer soft glow along trajectory
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(QColor(56, 189, 248, 48), 6.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.drawPath(arc_path)

        # 3) Main gradient trajectory arc (Source Amber -> Sky -> Target Emerald)
        arc_grad = QLinearGradient(p0, p2)
        arc_grad.setColorAt(0.0, QColor("#f97316"))
        arc_grad.setColorAt(0.5, QColor("#38bdf8"))
        arc_grad.setColorAt(1.0, QColor("#10b981"))
        painter.setPen(QPen(QBrush(arc_grad), 2.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.drawPath(arc_path)

        # 4) 3 staggered comet packets flowing from source to destination
        for k in range(3):
            t = (self._transfer_phase + k / 3.0) % 1.0
            tail_t = max(0.0, t - 0.08)
            tail_pt, _ = self._quad_bezier_eval(p0, p1, p2, tail_t)
            head_pt, _ = self._quad_bezier_eval(p0, p1, p2, t)
            painter.setPen(QPen(QColor(56, 189, 248, 175), 3.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            painter.drawLine(tail_pt, head_pt)
            halo_col = QColor(16, 185, 129, 140) if t > 0.65 else QColor(56, 189, 248, 150)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(halo_col))
            painter.drawEllipse(head_pt, 5.2, 5.2)
            painter.setBrush(QBrush(QColor("#f8fafc")))
            painter.drawEllipse(head_pt, 2.4, 2.4)

        # 5) Directional chevron arrowhead at destination tip
        tip_pt, tip_tan = self._quad_bezier_eval(p0, p1, p2, 0.96)
        t_len = math.hypot(tip_tan.x(), tip_tan.y())
        if t_len > 1e-3:
            ux, uy = tip_tan.x() / t_len, tip_tan.y() / t_len
            px, py = -uy, ux
            arr_base = QPointF(p2.x() - ux * 9.0, p2.y() - uy * 9.0)
            wing1 = QPointF(arr_base.x() + px * 4.5, arr_base.y() + py * 4.5)
            wing2 = QPointF(arr_base.x() - px * 4.5, arr_base.y() - py * 4.5)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(QColor("#10b981")))
            painter.drawPolygon(QPolygonF([p2, wing1, wing2]))

        # 6) Source & Destination tactical corner brackets + sonar rings
        self._draw_corner_brackets(painter, s_rect, QColor("#f97316"), arm=5.5, width=2.0)
        self._draw_corner_brackets(painter, d_rect, QColor("#10b981"), arm=5.5, width=2.0)

        src_r = 6.0 + (1.0 - self._transfer_phase) * 9.0
        src_alpha = int(self._transfer_phase * 170)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(QColor(249, 115, 22, src_alpha), 1.4))
        painter.drawEllipse(p0, src_r, src_r)

        dst_r = 5.0 + self._transfer_phase * 13.0
        dst_alpha = int((1.0 - self._transfer_phase) * 200)
        painter.setPen(QPen(QColor(16, 185, 129, dst_alpha), 1.6))
        painter.drawEllipse(p2, dst_r, dst_r)

        # 7) Compact floating telemetry HUD pill near arc midpoint
        mid_pt, _ = self._quad_bezier_eval(p0, p1, p2, 0.5)
        hud_parts = [f"S{sr}:{sc} -> S{dr}:{dc}"]
        if self._active_speed_mb_s > 0.05:
            hud_parts.append(f"{self._active_speed_mb_s:.1f} MB/s")
        if self._active_label:
            short_name = self._active_label if len(self._active_label) <= 22 else f"{self._active_label[:19]}..."
            hud_parts.append(short_name)
        hud_text = " · ".join(hud_parts)

        font = painter.font()
        font.setFamily("Consolas")
        font.setPointSize(8)
        painter.setFont(font)
        fm = painter.fontMetrics()
        pill_w = fm.horizontalAdvance(hud_text) + 16
        pill_h = 20.0
        px_pill = max(cr.left() + 8.0, min(cr.right() - pill_w - 8.0, mid_pt.x() - pill_w * 0.5))
        py_pill = max(cr.top() + 8.0, min(cr.bottom() - pill_h - 8.0, mid_pt.y() - pill_h - 6.0))
        pill_rect = QRectF(px_pill, py_pill, pill_w, pill_h)

        painter.setPen(QPen(QColor("#38bdf8"), 1.0))
        painter.setBrush(QBrush(QColor(12, 15, 20, 224)))
        painter.drawRoundedRect(pill_rect, 4.0, 4.0)
        painter.setPen(QColor("#e6edf5"))
        painter.drawText(pill_rect, Qt.AlignmentFlag.AlignCenter, hud_text)

        painter.restore()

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
            font = painter.font()
            font.setFamily("Consolas")
            font.setPointSize(9)
            painter.setFont(font)
            pill_w = min(cr.width() - 20, painter.fontMetrics().horizontalAdvance(hud_text) + 24)
            pill_rect = QRectF(cr.left() + 10, cr.top() + 10, pill_w, 26)
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setPen(QPen(QColor(ACCENT), 1))
            painter.setBrush(QColor(12, 15, 20, 232))
            painter.drawRoundedRect(pill_rect, 5, 5)
            painter.restore()
            painter.setPen(QColor("#e6edf5"))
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
            not self._preview_mode
            and self._drop_enabled
            and (event.buttons() & Qt.MouseButton.LeftButton)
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

        # Hover outline + tooltip
        if self._grid is not None and self._volume_info is not None:
            rc = self._pos_to_row_col(event.position())
            if rc != self._hover_cell:
                self._hover_cell = rc
                self.update()
            if rc is None:
                QToolTip.hideText()
            if rc is not None:
                row, col = rc
                lcn_s, lcn_e = self._grid.row_col_to_lcn_range(row, col)
                zone_pct = lcn_s / max(1, self._volume_info.total_clusters)
                mb_s = self._speed_model.raw_mb_s_at_zone(zone_pct)
                files = self._grid.files_at_row_col(row, col)
                if files:
                    top_f = files[0]
                    grp_label = GROUP_META[top_f.effective_map_group].label_tr
                    top_dir_name = get_top_level_display_name(top_f.path)
                    extra = f" (+{len(files) - 1} dosya)" if len(files) > 1 else ""
                    tip = (
                        f"Satır {row} · Sütun {col} | LCN {lcn_s:,}–{lcn_e:,}\n"
                        f"{top_f.name}{extra}\n"
                        f"Üst Klasör: {top_dir_name} · {grp_label} · {top_f.fragment_count} parça · {format_bytes(top_f.size_bytes)}\n"
                        f"Bölge Hızı: ~{mb_s:.1f} MB/s"
                    )
                else:
                    tip = (
                        f"Satır {row} · Sütun {col} | LCN {lcn_s:,}–{lcn_e:,}\n"
                        f"Boş Alan · Bölge Hızı: ~{mb_s:.1f} MB/s"
                    )
                QToolTip.showText(event.globalPosition().toPoint(), tip, self)

    def leaveEvent(self, event) -> None:  # noqa: N802
        if self._hover_cell is not None:
            self._hover_cell = None
            self.update()
        super().leaveEvent(event)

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
        if (
            self._preview_mode
            or not self._drop_enabled
            or self._grid is None
            or self._volume_info is None
        ):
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
        # The "before" side of the estimate does not depend on the cursor: compute it once
        self._ghost_baseline = self._speed_model.estimate_files_read_speed(
            files, self._volume_info.total_clusters, self._volume_info.bytes_per_cluster
        )
        self._ghost_cell = None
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
        if self._ghost_cell == (row, col):
            # Same cell as the previous mouse move: nothing to recompute or repaint
            event.acceptProposedAction()
            return
        self._ghost_cell = (row, col)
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
            baseline=self._ghost_baseline,
        )
        self._ghost_estimate = est
        self.drag_preview_changed.emit(est)
        self.update()
        event.acceptProposedAction()

    def dragLeaveEvent(self, event) -> None:  # noqa: N802
        self._clear_ghost()
        self.drag_preview_changed.emit(None)

    def dropEvent(self, event) -> None:  # noqa: N802
        if self._grid is None or self._ghost_payload is None or not self._drop_enabled:
            self._clear_ghost()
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
        self._ghost_baseline = None
        self._ghost_cell = None
        self.update()
