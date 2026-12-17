"""Side-panel read speed estimator and CAV disk speed curve widget."""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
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
    BG_ELEVATED,
    BORDER_SUBTLE,
    MONO_FONT,
    SUCCESS,
    TEXT_PRIMARY,
    TEXT_SECONDARY,
    WARNING,
    format_bytes,
    format_duration,
)


class SpeedCurveWidget(QWidget):
    """Plots outer-to-inner HDD CAV read throughput with before/after markers."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMinimumHeight(88)
        self.setMaximumHeight(104)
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

        rect = self.rect().adjusted(4, 6, -4, -14)
        painter.fillRect(self.rect(), QColor(BG_ELEVATED))
        painter.setPen(QPen(QColor(BORDER_SUBTLE), 1))
        painter.drawRect(self.rect().adjusted(0, 0, -1, -1))

        if not self._points or rect.width() < 20 or rect.height() < 20:
            painter.setPen(QColor(TEXT_SECONDARY))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "Hız eğrisi için konum seçin")
            return

        max_y = max(p[1] for p in self._points) * 1.1
        min_y = 0.0

        def to_xy(z_pct: float, mb_s: float) -> tuple[float, float]:
            x = rect.left() + max(0.0, min(1.0, z_pct)) * rect.width()
            norm_y = (mb_s - min_y) / max(1.0, max_y - min_y)
            y = rect.bottom() - max(0.0, min(1.0, norm_y)) * rect.height()
            return (x, y)

        # Subtle horizontal guide lines
        painter.setPen(QPen(QColor("#232d3d"), 1, Qt.PenStyle.DashLine))
        for frac in (0.33, 0.66):
            gy = rect.top() + rect.height() * frac
            painter.drawLine(int(rect.left()), int(gy), int(rect.right()), int(gy))

        # Curve path
        path = QPainterPath()
        for idx, (z, mb) in enumerate(self._points):
            px, py = to_xy(z, mb)
            if idx == 0:
                path.moveTo(px, py)
            else:
                path.lineTo(px, py)

        painter.setPen(QPen(QColor("#5b7494"), 2))
        painter.drawPath(path)

        # Before marker (hollow gray circle)
        if self._prev_zone_pct is not None and self._prev_mb_s is not None:
            bx, by = to_xy(self._prev_zone_pct / 100.0, self._prev_mb_s)
            painter.setPen(QPen(QColor(TEXT_SECONDARY), 2))
            painter.setBrush(QColor(BG_ELEVATED))
            painter.drawEllipse(int(bx - 4), int(by - 4), 8, 8)

        # After/target marker (solid accent/emerald circle)
        if self._new_zone_pct is not None and self._new_mb_s is not None:
            nx, ny = to_xy(self._new_zone_pct / 100.0, self._new_mb_s)
            painter.setPen(QPen(QColor("#061018"), 1.5))
            painter.setBrush(QColor(SUCCESS))
            painter.drawEllipse(int(nx - 5), int(ny - 5), 10, 10)

        # Axis labels
        painter.setPen(QColor(TEXT_SECONDARY))
        font = painter.font()
        font.setPointSize(8)
        painter.setFont(font)
        painter.drawText(rect.left() + 2, self.height() - 3, "Dış (Hızlı)")
        painter.drawText(rect.right() - 54, self.height() - 3, "İç (Yavaş)")


class SpeedPanel(QFrame):
    """Right-sidebar panel showing estimated and measured read speed of placed/hovered group."""

    rpm_changed = Signal(int)
    measure_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("PanelCard")
        self._current_estimate: PlacementSpeedEstimate | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)

        # Header
        header_row = QHBoxLayout()
        icon_lbl = QLabel()
        icon_lbl.setPixmap(make_icon("gauge", ACCENT, 16).pixmap(16, 16))
        title = QLabel("Son Yerleştirilen Grup — Okuma Hızı")
        title.setObjectName("PanelTitle")
        header_row.addWidget(icon_lbl)
        header_row.addWidget(title)
        header_row.addStretch()
        root.addLayout(header_row)

        # Mode badge (empty / preview / placed)
        self._state_badge = QLabel("Haritaya dosya veya grup sürükleyin")
        self._state_badge.setStyleSheet(
            f"background-color: {BG_ELEVATED}; color: {TEXT_SECONDARY}; "
            f"border: 1px solid {BORDER_SUBTLE}; border-radius: 3px; padding: 3px 6px; font-size: 11px;"
        )
        root.addWidget(self._state_badge)

        # Group/file name & coordinate
        self._target_label = QLabel("Henüz yerleştirme yapılmadı")
        self._target_label.setWordWrap(True)
        self._target_label.setStyleSheet(f"color: {TEXT_PRIMARY}; font-weight: 600;")
        root.addWidget(self._target_label)

        self._coord_label = QLabel("Konum: —")
        self._coord_label.setStyleSheet(f"color: {TEXT_SECONDARY}; font-family: {MONO_FONT}; font-size: 11px;")
        root.addWidget(self._coord_label)

        # Main speed readout + delta badge
        metric_row = QHBoxLayout()
        self._speed_lbl = QLabel("— MB/s")
        self._speed_lbl.setObjectName("MonoMetric")
        self._delta_lbl = QLabel("")
        self._delta_lbl.setStyleSheet(f"font-family: {MONO_FONT}; font-weight: 700; font-size: 12px;")
        metric_row.addWidget(self._speed_lbl)
        metric_row.addStretch()
        metric_row.addWidget(self._delta_lbl)
        root.addLayout(metric_row)

        # Details box (fragments & read duration)
        details_frame = QFrame()
        details_frame.setObjectName("ElevatedCard")
        details_layout = QVBoxLayout(details_frame)
        details_layout.setContentsMargins(8, 6, 8, 6)
        details_layout.setSpacing(3)

        self._zone_lbl = QLabel("Bölge: —")
        self._frag_lbl = QLabel("Parçalanma: —")
        self._time_lbl = QLabel("Tahmini Okuma Süresi: —")
        self._measured_lbl = QLabel("Gerçek Ölçüm: Henüz ölçülmedi")
        for lbl in (self._zone_lbl, self._frag_lbl, self._time_lbl, self._measured_lbl):
            lbl.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 11px;")
            details_layout.addWidget(lbl)
        root.addWidget(details_frame)

        # CAV Speed Curve
        self._curve = SpeedCurveWidget()
        root.addWidget(self._curve)

        # Controls: RPM selector + Measure button
        ctrl_row = QHBoxLayout()
        rpm_lbl = QLabel("Disk:")
        rpm_lbl.setObjectName("MutedLabel")
        self._rpm_combo = QComboBox()
        self._rpm_combo.addItem("5400 RPM", 5400)
        self._rpm_combo.addItem("7200 RPM", 7200)
        self._rpm_combo.addItem("10000 RPM", 10000)
        self._rpm_combo.setCurrentIndex(1)
        self._rpm_combo.currentIndexChanged.connect(self._on_rpm_changed)

        self._measure_btn = QPushButton("Gerçek Hızı Ölç")
        self._measure_btn.setEnabled(False)
        self._measure_btn.setToolTip("Yerleştirilen dosyayı önbelleksiz okuyarak gerçek MB/s hızını ölçer")
        self._measure_btn.clicked.connect(self.measure_requested.emit)

        ctrl_row.addWidget(rpm_lbl)
        ctrl_row.addWidget(self._rpm_combo)
        ctrl_row.addWidget(self._measure_btn, 1)
        root.addLayout(ctrl_row)

    def _on_rpm_changed(self) -> None:
        rpm = self._rpm_combo.currentData()
        if isinstance(rpm, int):
            self.rpm_changed.emit(rpm)

    def current_rpm(self) -> int:
        val = self._rpm_combo.currentData()
        return int(val) if isinstance(val, int) else 7200

    def update_estimate(self, est: PlacementSpeedEstimate | None) -> None:
        self._current_estimate = est
        if est is None:
            self._state_badge.setText("Haritaya dosya veya grup sürükleyin")
            self._target_label.setText("Henüz yerleştirme yapılmadı")
            self._coord_label.setText("Konum: —")
            self._speed_lbl.setText("— MB/s")
            self._delta_lbl.setText("")
            self._zone_lbl.setText("Bölge: —")
            self._frag_lbl.setText("Parçalanma: —")
            self._time_lbl.setText("Tahmini Okuma Süresi: —")
            self._measured_lbl.setText("Gerçek Ölçüm: Henüz ölçülmedi")
            self._measure_btn.setEnabled(False)
            self._curve.set_data([])
            return

        if est.is_preview:
            self._state_badge.setText("Önizleme — Bırakılacak Konum")
            self._state_badge.setStyleSheet(
                f"background-color: #172a3a; color: {ACCENT}; "
                f"border: 1px solid {ACCENT}; border-radius: 3px; padding: 3px 6px; font-size: 11px; font-weight: 600;"
            )
            self._measure_btn.setEnabled(False)
        else:
            self._state_badge.setText("Yerleştirildi — Aktif Konum")
            self._state_badge.setStyleSheet(
                f"background-color: #0e2920; color: {SUCCESS}; "
                f"border: 1px solid {SUCCESS}; border-radius: 3px; padding: 3px 6px; font-size: 11px; font-weight: 600;"
            )
            self._measure_btn.setEnabled(est.file_count > 0)

        size_str = format_bytes(est.total_bytes)
        self._target_label.setText(f"{est.label} ({est.file_count} dosya · {size_str})")
        self._coord_label.setText(
            f"Satır {est.target_row} · Sütun {est.target_col} · LCN {est.target_lcn:,}"
        )
        self._speed_lbl.setText(f"{est.estimated_mb_s:.1f} MB/s")

        sign = "+" if est.delta_percent >= 0 else ""
        delta_color = SUCCESS if est.delta_percent >= 0 else WARNING
        self._delta_lbl.setStyleSheet(
            f"color: {delta_color}; font-family: {MONO_FONT}; font-weight: 700; font-size: 12px;"
        )
        self._delta_lbl.setText(f"{sign}{est.delta_percent:.1f}% (önce: {est.prev_estimated_mb_s:.1f})")

        self._zone_lbl.setText(f"Bölge: {est.zone_name} (%{est.zone_percent:.1f})")
        self._frag_lbl.setText(
            f"Parçalanma: {est.prev_fragments} parça -> {est.new_fragments} parça"
        )
        self._time_lbl.setText(
            f"Tahmini Okuma: {format_duration(est.estimated_read_seconds)} "
            f"(önce: {format_duration(est.prev_read_seconds)})"
        )
        if est.measured_mb_s is not None:
            self._measured_lbl.setText(f"Gerçek Ölçüm: {est.measured_mb_s:.1f} MB/s")
            self._measured_lbl.setStyleSheet(f"color: {SUCCESS}; font-size: 11px; font-weight: 600;")
        else:
            self._measured_lbl.setText("Gerçek Ölçüm: Ölçüm için butona basın")
            self._measured_lbl.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 11px;")

        self._curve.set_data(
            est.speed_curve_points,
            prev_zone_pct=est.prev_avg_zone_percent,
            prev_mb_s=est.prev_estimated_mb_s,
            new_zone_pct=est.zone_percent,
            new_mb_s=est.estimated_mb_s,
        )

    def set_measured_speed(self, mb_s: float | None) -> None:
        if mb_s is None:
            self._measured_lbl.setText("Gerçek Ölçüm: Okunamadı (kilitli veya erişim yok)")
            self._measured_lbl.setStyleSheet(f"color: {WARNING}; font-size: 11px;")
        else:
            self._measured_lbl.setText(f"Gerçek Ölçüm: {mb_s:.1f} MB/s")
            self._measured_lbl.setStyleSheet(f"color: {SUCCESS}; font-size: 11px; font-weight: 600;")
