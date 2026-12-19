"""Small reusable chrome widgets: elided labels, header stat chips, separators."""

from __future__ import annotations

from PySide6.QtCore import QRectF, QSize, Qt
from PySide6.QtGui import QColor, QLinearGradient, QPainter
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from clustermap.ui.theme import ACCENT, DANGER, SUCCESS, TEXT_MUTED, TEXT_PRIMARY, WARNING


class ElidedLabel(QLabel):
    """Single-line label that shrinks freely and elides long text ("…") instead of
    forcing the window wider; the full text is always available as a tooltip."""

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setMinimumWidth(40)
        self.setToolTip(text)

    def setText(self, text: str) -> None:  # noqa: N802
        super().setText(text)
        self.setToolTip(text)

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return QSize(40, super().minimumSizeHint().height())

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setPen(self.palette().color(self.foregroundRole()))
        rect = self.contentsRect()
        elided = self.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideRight, rect.width())
        painter.drawText(rect, int(self.alignment()) | int(Qt.AlignmentFlag.AlignVCenter), elided)


def vseparator(height: int = 22) -> QFrame:
    """Thin vertical divider between toolbar groups."""
    sep = QFrame()
    sep.setObjectName("VSeparator")
    sep.setFixedSize(1, height)
    return sep


def section_label(text: str) -> QLabel:
    """Small all-caps caption that names a group of controls."""
    lbl = QLabel(text)
    lbl.setObjectName("SectionLabel")
    return lbl


class StatChip(QFrame):
    """Compact caption + value tile shown in the application header."""

    def __init__(
        self,
        caption: str,
        tooltip: str = "",
        min_width: int = 78,
        with_bar: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("StatChip")
        self.setMinimumWidth(min_width)
        self.setToolTip(tooltip)

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 4, 10, 5)
        root.setSpacing(1)

        self._caption = QLabel(caption)
        self._caption.setObjectName("StatCaption")
        self._value = QLabel("—")
        self._value.setObjectName("StatValue")
        root.addWidget(self._caption)

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        row.addWidget(self._value)
        row.addStretch()
        root.addLayout(row)

        self._bar: QProgressBar | None = None
        if with_bar:
            self._bar = QProgressBar()
            self._bar.setObjectName("UsageBar")
            self._bar.setRange(0, 1000)
            self._bar.setTextVisible(False)
            root.addWidget(self._bar)

    def set_value(self, text: str, tone: str | None = None, tooltip: str | None = None) -> None:
        """tone: None (neutral), "accent", "warning" or "danger"."""
        color = {"accent": ACCENT, "warning": WARNING, "danger": DANGER}.get(tone or "", TEXT_PRIMARY)
        self._value.setStyleSheet(f"color: {color};")
        self._value.setText(text)
        if tooltip is not None:
            self.setToolTip(tooltip)

    def set_fraction(self, fraction: float | None) -> None:
        if self._bar is None:
            return
        if fraction is None:
            self._bar.setValue(0)
            return
        frac = max(0.0, min(1.0, fraction))
        self._bar.setValue(int(frac * 1000))
        # Nearly full volumes leave the defragmenter little room to work: warn early
        color = DANGER if frac >= 0.92 else (WARNING if frac >= 0.8 else ACCENT)
        self._bar.setStyleSheet(f"QProgressBar#UsageBar::chunk {{ background-color: {color}; }}")

    def caption_text(self) -> str:
        return self._caption.text()

    def value_text(self) -> str:
        return self._value.text()


class ZoneLegend(QWidget):
    """Tiny "outer = fast -> inner = slow" legend matching the map's left ruler strip."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedSize(128, 20)
        self.setToolTip(
            "Haritanın üstü diskin dış halkasıdır (en hızlı), altı iç halkadır (en yavaş).\n"
            "Sol cetveldeki renk şeridi aynı hız geçişini gösterir."
        )

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        font = painter.font()
        font.setPointSizeF(7.5)
        font.setBold(True)
        painter.setFont(font)
        fm = painter.fontMetrics()
        left_txt, right_txt = "HIZLI", "YAVAŞ"
        lw = fm.horizontalAdvance(left_txt)
        rw = fm.horizontalAdvance(right_txt)
        h = self.height()
        painter.setPen(QColor(TEXT_MUTED))
        painter.drawText(QRectF(0, 0, lw, h), int(Qt.AlignmentFlag.AlignVCenter), left_txt)
        painter.drawText(
            QRectF(self.width() - rw, 0, rw, h), int(Qt.AlignmentFlag.AlignVCenter), right_txt
        )
        bar = QRectF(lw + 8, h / 2 - 3, self.width() - lw - rw - 16, 6)
        grad = QLinearGradient(bar.left(), 0, bar.right(), 0)
        grad.setColorAt(0.0, QColor(SUCCESS))
        grad.setColorAt(0.45, QColor(ACCENT))
        grad.setColorAt(1.0, QColor(WARNING))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(grad)
        painter.drawRoundedRect(bar, 3, 3)
