"""Side-panel read speed estimator and CAV disk speed curve widget."""

from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QLinearGradient, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from clustermap.models import PlacementSpeedEstimate
from clustermap.ui.icons import make_icon
from clustermap.ui.theme import (
    ACCENT,
    ACCENT_SOFT,
    BG_ELEVATED,
    BORDER_SUBTLE,
    MONO_FONT,
    SUCCESS,
    SUCCESS_SOFT,
    TEXT_MUTED,
    TEXT_PRIMARY,
    TEXT_SECONDARY,
    WARNING,
    WARNING_SOFT,
    format_bytes,
    format_duration,
)


def _pill_style(fg: str, bg: str, border: str) -> str:
    return (
        f"background-color: {bg}; color: {fg}; border: 1px solid {border}; "
        f"border-radius: 9px; padding: 1px 8px; font-size: 10px; font-weight: 600;"
    )


class SpeedCurveWidget(QWidget):
    """Plots outer-to-inner HDD CAV read throughput with before/after markers."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMinimumHeight(96)
        self.setMaximumHeight(112)
        self._points: list[tuple[float, float]] = []
        self._prev_zone_pct: float | None = None
        self._prev_mb_s: float | None = None
        self._new_zone_pct: float | None = None
        self._new_mb_s: float | None = None

    def set_data(
        self,
        points: list[tuple[float, float]],
        prev_zone_pct: float | None = None,
        prev_mb_s: float | None = None,
        new_zone_pct: float | None = None,
        new_mb_s: float | None = None,
    ) -> None:
        self._points = points
        self._prev_zone_pct = prev_zone_pct
        self._prev_mb_s = prev_mb_s
        self._new_zone_pct = new_zone_pct
        self._new_mb_s = new_mb_s
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        frame = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        painter.setPen(QPen(QColor(BORDER_SUBTLE), 1))
        painter.setBrush(QColor(BG_ELEVATED))
        painter.drawRoundedRect(frame, 6, 6)

        rect = QRectF(self.rect()).adjusted(34, 10, -10, -18)
        if not self._points or rect.width() < 20 or rect.height() < 20:
            painter.setPen(QColor(TEXT_SECONDARY))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "Hız eğrisi için konum seçin")
            return

        max_y = max(p[1] for p in self._points) * 1.12

        def to_xy(z_pct: float, mb_s: float) -> QPointF:
            x = rect.left() + max(0.0, min(1.0, z_pct)) * rect.width()
            norm_y = mb_s / max(1.0, max_y)
            y = rect.bottom() - max(0.0, min(1.0, norm_y)) * rect.height()
            return QPointF(x, y)

        font = painter.font()
        font.setPointSizeF(7.5)
        painter.setFont(font)

        # Horizontal guides with MB/s labels
        for frac in (0.0, 0.5, 1.0):
            val = max_y * frac
            gy = rect.bottom() - rect.height() * frac
            painter.setPen(QPen(QColor("#223042"), 1, Qt.PenStyle.DashLine))
            painter.drawLine(QPointF(rect.left(), gy), QPointF(rect.right(), gy))
            painter.setPen(QColor(TEXT_MUTED))
            painter.drawText(
                QRectF(2, gy - 7, rect.left() - 6, 14),
                int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
                f"{val:.0f}",
            )

        # Curve with a soft area fill underneath
        path = QPainterPath()
        for idx, (z, mb) in enumerate(self._points):
            pt = to_xy(z, mb)
            if idx == 0:
                path.moveTo(pt)
            else:
                path.lineTo(pt)
        area = QPainterPath(path)
        area.lineTo(QPointF(to_xy(self._points[-1][0], 0).x(), rect.bottom()))
        area.lineTo(QPointF(to_xy(self._points[0][0], 0).x(), rect.bottom()))
        area.closeSubpath()
        fill = QLinearGradient(0, rect.top(), 0, rect.bottom())
        fill.setColorAt(0.0, QColor(56, 189, 248, 70))
        fill.setColorAt(1.0, QColor(56, 189, 248, 0))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(fill)
        painter.drawPath(area)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(QColor("#6b8fb5"), 1.8))
        painter.drawPath(path)

        # Before marker (hollow) -> after marker (solid), joined by a dashed arrow line
        prev_pt = new_pt = None
        if self._prev_zone_pct is not None and self._prev_mb_s is not None:
            prev_pt = to_xy(self._prev_zone_pct / 100.0, self._prev_mb_s)
        if self._new_zone_pct is not None and self._new_mb_s is not None:
            new_pt = to_xy(self._new_zone_pct / 100.0, self._new_mb_s)
        if prev_pt is not None and new_pt is not None:
            painter.setPen(QPen(QColor(TEXT_MUTED), 1, Qt.PenStyle.DashLine))
            painter.drawLine(prev_pt, new_pt)
        if prev_pt is not None:
            painter.setPen(QPen(QColor(TEXT_SECONDARY), 2))
            painter.setBrush(QColor(BG_ELEVATED))
            painter.drawEllipse(prev_pt, 4, 4)
        if new_pt is not None:
            painter.setPen(QPen(QColor("#061018"), 1.5))
            painter.setBrush(QColor(SUCCESS))
            painter.drawEllipse(new_pt, 5, 5)

        # X axis captions
        painter.setPen(QColor(TEXT_MUTED))
        painter.drawText(
            QRectF(rect.left(), rect.bottom() + 3, rect.width(), 14),
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            "Dış halka · hızlı",
        )
        painter.drawText(
            QRectF(rect.left(), rect.bottom() + 3, rect.width(), 14),
            int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
            "iç halka · yavaş",
        )
        painter.drawText(
            QRectF(rect.left() + 4, rect.top() - 9, 60, 12),
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            "MB/s",
        )


class SpeedPanel(QFrame):
    """Right-sidebar panel showing estimated and measured read speed of placed/hovered group."""

    rpm_changed = Signal(int)
    measure_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("PanelCard")
        self._current_estimate: PlacementSpeedEstimate | None = None
        self._base_points: list[tuple[float, float]] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 10, 12, 12)
        root.setSpacing(8)

        # Header: icon, title, state pill
        header_row = QHBoxLayout()
        header_row.setSpacing(6)
        icon_lbl = QLabel()
        icon_lbl.setPixmap(make_icon("gauge", ACCENT, 16).pixmap(16, 16))
        title = QLabel("Okuma Hızı")
        title.setObjectName("PanelTitle")
        title.setToolTip("Son yerleştirilen (veya sürüklenen) dosya grubunun tahmini sıralı okuma hızı")
        self._state_badge = QLabel()
        header_row.addWidget(icon_lbl)
        header_row.addWidget(title)
        header_row.addStretch()
        header_row.addWidget(self._state_badge)
        root.addLayout(header_row)

        # Group/file name & coordinate
        self._target_label = QLabel()
        self._target_label.setWordWrap(True)
        root.addWidget(self._target_label)
        self._coord_label = QLabel()
        self._coord_label.setStyleSheet(f"color: {TEXT_MUTED}; font-family: {MONO_FONT}; font-size: 11px;")
        root.addWidget(self._coord_label)

        # Main speed readout + delta pill
        metric_row = QHBoxLayout()
        self._speed_lbl = QLabel("— MB/s")
        self._speed_lbl.setObjectName("MonoMetric")
        self._delta_lbl = QLabel("")
        metric_row.addWidget(self._speed_lbl)
        metric_row.addStretch()
        metric_row.addWidget(self._delta_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
        root.addLayout(metric_row)

        # Details: key / value grid
        details_frame = QFrame()
        details_frame.setObjectName("ElevatedCard")
        grid = QGridLayout(details_frame)
        grid.setContentsMargins(10, 7, 10, 7)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(3)
        self._zone_lbl = QLabel("—")
        self._frag_lbl = QLabel("—")
        self._time_lbl = QLabel("—")
        self._measured_lbl = QLabel("—")
        rows = (
            ("Bölge", self._zone_lbl),
            ("Parçalanma", self._frag_lbl),
            ("Tahmini okuma", self._time_lbl),
            ("Gerçek ölçüm", self._measured_lbl),
        )
        for r, (key, val) in enumerate(rows):
            key_lbl = QLabel(key)
            key_lbl.setObjectName("KeyLabel")
            val.setObjectName("ValueLabel")
            grid.addWidget(key_lbl, r, 0)
            grid.addWidget(val, r, 1)
        grid.setColumnStretch(1, 1)
        root.addWidget(details_frame)

        # CAV Speed Curve
        self._curve = SpeedCurveWidget()
        root.addWidget(self._curve)

        # Controls: RPM selector + Measure button
        ctrl_row = QHBoxLayout()
        rpm_lbl = QLabel("Disk")
        rpm_lbl.setObjectName("MutedLabel")
        self._rpm_combo = QComboBox()
        self._rpm_combo.addItem("5400 RPM", 5400)
        self._rpm_combo.addItem("7200 RPM", 7200)
        self._rpm_combo.addItem("10000 RPM", 10000)
        self._rpm_combo.setCurrentIndex(1)
        self._rpm_combo.setToolTip("Hız modelinin kullandığı disk devri")
        self._rpm_combo.currentIndexChanged.connect(self._on_rpm_changed)

        self._measure_btn = QPushButton("Gerçek Hızı Ölç")
        self._measure_btn.setIcon(make_icon("gauge", TEXT_PRIMARY, 14))
        self._measure_btn.setEnabled(False)
        self._measure_btn.setToolTip("Yerleştirilen dosyayı önbelleksiz okuyarak gerçek MB/s hızını ölçer")
        self._measure_btn.clicked.connect(self.measure_requested.emit)

        ctrl_row.addWidget(rpm_lbl)
        ctrl_row.addWidget(self._rpm_combo)
        ctrl_row.addWidget(self._measure_btn, 1)
        root.addLayout(ctrl_row)

        self.update_estimate(None)

    def _on_rpm_changed(self) -> None:
        rpm = self._rpm_combo.currentData()
        if isinstance(rpm, int):
            self.rpm_changed.emit(rpm)

    def current_rpm(self) -> int:
        val = self._rpm_combo.currentData()
        return int(val) if isinstance(val, int) else 7200

    def set_base_curve(self, points: list[tuple[float, float]]) -> None:
        """Disk speed profile shown while no placement is selected."""
        self._base_points = list(points)
        if self._current_estimate is None:
            self._curve.set_data(self._base_points)

    def _set_state(self, text: str, fg: str, bg: str, border: str) -> None:
        self._state_badge.setText(text)
        self._state_badge.setStyleSheet(_pill_style(fg, bg, border))

    def update_estimate(self, est: PlacementSpeedEstimate | None) -> None:
        self._current_estimate = est
        if est is None:
            self._set_state("Bekliyor", TEXT_SECONDARY, BG_ELEVATED, BORDER_SUBTLE)
            self._target_label.setText("Haritaya bir dosya, klasör veya grup sürükleyin")
            self._target_label.setStyleSheet(f"color: {TEXT_SECONDARY};")
            self._coord_label.setText("Bırakılacak konumun tahmini hızı burada görünür")
            self._speed_lbl.setText("— MB/s")
            self._delta_lbl.setText("")
            self._delta_lbl.setStyleSheet("")
            for lbl in (self._zone_lbl, self._frag_lbl, self._time_lbl):
                lbl.setText("—")
            self._measured_lbl.setText("Henüz ölçülmedi")
            self._measured_lbl.setStyleSheet(f"color: {TEXT_SECONDARY};")
            self._measure_btn.setEnabled(False)
            self._curve.set_data(self._base_points)
            return

        if est.is_preview:
            self._set_state("Önizleme", ACCENT, ACCENT_SOFT, ACCENT)
            self._measure_btn.setEnabled(False)
        else:
            self._set_state("Yerleştirildi", SUCCESS, SUCCESS_SOFT, "#14532d")
            self._measure_btn.setEnabled(est.file_count > 0)

        size_str = format_bytes(est.total_bytes)
        self._target_label.setText(f"{est.label}  ·  {est.file_count:,} dosya · {size_str}")
        self._target_label.setStyleSheet(f"color: {TEXT_PRIMARY}; font-weight: 600;")
        self._coord_label.setText(
            f"Satır {est.target_row} · Sütun {est.target_col} · LCN {est.target_lcn:,}"
        )
        self._speed_lbl.setText(f"{est.estimated_mb_s:.1f} MB/s")

        gain = est.delta_percent >= 0
        sign = "+" if gain else ""
        self._delta_lbl.setStyleSheet(
            _pill_style(SUCCESS, SUCCESS_SOFT, "#14532d") if gain else _pill_style(WARNING, WARNING_SOFT, "#5a3413")
        )
        self._delta_lbl.setText(f"{sign}{est.delta_percent:.1f}%  ·  önce {est.prev_estimated_mb_s:.1f}")

        self._zone_lbl.setText(f"{est.zone_name} (%{est.zone_percent:.1f})")
        self._frag_lbl.setText(f"{est.prev_fragments} → {est.new_fragments} parça")
        self._time_lbl.setText(
            f"{format_duration(est.estimated_read_seconds)} (önce {format_duration(est.prev_read_seconds)})"
        )
        if est.measured_mb_s is not None:
            self._measured_lbl.setText(f"{est.measured_mb_s:.1f} MB/s")
            self._measured_lbl.setStyleSheet(f"color: {SUCCESS}; font-weight: 600;")
        else:
            self._measured_lbl.setText("Ölçmek için butona basın")
            self._measured_lbl.setStyleSheet(f"color: {TEXT_SECONDARY};")

        self._curve.set_data(
            est.speed_curve_points or self._base_points,
            prev_zone_pct=est.prev_avg_zone_percent,
            prev_mb_s=est.prev_estimated_mb_s,
            new_zone_pct=est.zone_percent,
            new_mb_s=est.estimated_mb_s,
        )

    def set_measured_speed(self, mb_s: float | None) -> None:
        if mb_s is None:
            self._measured_lbl.setText("Okunamadı (kilitli veya erişim yok)")
            self._measured_lbl.setStyleSheet(f"color: {WARNING};")
        else:
            self._measured_lbl.setText(f"{mb_s:.1f} MB/s")
            self._measured_lbl.setStyleSheet(f"color: {SUCCESS}; font-weight: 600;")
