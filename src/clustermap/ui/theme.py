"""Industrial precision dark theme, color tokens, and Turkish formatting helpers."""

from __future__ import annotations

BG_BASE = "#0c0f14"
BG_PANEL = "#12171f"
BG_ELEVATED = "#181f2a"
BORDER_SUBTLE = "#263040"
TEXT_PRIMARY = "#e6edf5"
TEXT_SECONDARY = "#8b9ab0"
ACCENT = "#38bdf8"
SUCCESS = "#10b981"
WARNING = "#f97316"
DANGER = "#e11d48"

MONO_FONT = "Consolas, 'Cascadia Mono', monospace"

APP_QSS = f"""
QMainWindow, QWidget {{
    background-color: {BG_BASE};
    color: {TEXT_PRIMARY};
    font-family: "Segoe UI", system-ui, sans-serif;
    font-size: 12px;
}}

QToolBar {{
    background-color: {BG_PANEL};
    border-bottom: 1px solid {BORDER_SUBTLE};
    spacing: 6px;
    padding: 4px 8px;
}}

QFrame#PanelCard {{
    background-color: {BG_PANEL};
    border: 1px solid {BORDER_SUBTLE};
    border-radius: 6px;
}}

QFrame#ElevatedCard {{
    background-color: {BG_ELEVATED};
    border: 1px solid {BORDER_SUBTLE};
    border-radius: 4px;
}}

QLabel#PanelTitle {{
    color: {TEXT_PRIMARY};
    font-size: 12px;
    font-weight: 600;
    letter-spacing: 0.3px;
}}

QLabel#MutedLabel {{
    color: {TEXT_SECONDARY};
    font-size: 11px;
}}

QLabel#MonoMetric {{
    font-family: {MONO_FONT};
    font-size: 22px;
    font-weight: 700;
    color: {ACCENT};
}}

QPushButton {{
    background-color: {BG_ELEVATED};
    color: {TEXT_PRIMARY};
    border: 1px solid {BORDER_SUBTLE};
    border-radius: 4px;
    padding: 5px 10px;
    font-weight: 500;
}}

QPushButton:hover {{
    background-color: #212b3a;
    border-color: #3a4a62;
}}

QPushButton:pressed {{
    background-color: #141a24;
}}

QPushButton:disabled {{
    color: #516075;
    background-color: #10141b;
    border-color: #1c2430;
}}

QPushButton:checked {{
    background-color: #0e2920;
    color: {SUCCESS};
    border-color: {SUCCESS};
}}

QPushButton#ReadOnlyButton:!checked {{
    background-color: #2b1d0e;
    color: {WARNING};
    border-color: {WARNING};
}}

QPushButton#PrimaryButton {{
    background-color: #0ea5e9;
    color: #061018;
    border: 1px solid #38bdf8;
    font-weight: 600;
}}

QPushButton#PrimaryButton:hover {{
    background-color: #38bdf8;
}}

QPushButton#PrimaryButton:disabled {{
    background-color: #193040;
    color: #5b798c;
    border-color: #1e3a4d;
}}

QComboBox, QLineEdit {{
    background-color: {BG_ELEVATED};
    color: {TEXT_PRIMARY};
    border: 1px solid {BORDER_SUBTLE};
    border-radius: 4px;
    padding: 4px 8px;
}}

QComboBox:focus, QLineEdit:focus {{
    border-color: {ACCENT};
}}

QComboBox QAbstractItemView {{
    background-color: {BG_ELEVATED};
    color: {TEXT_PRIMARY};
    border: 1px solid {BORDER_SUBTLE};
    selection-background-color: #1e3a52;
}}

QTabWidget::pane {{
    border: 1px solid {BORDER_SUBTLE};
    background-color: {BG_PANEL};
    border-radius: 4px;
}}

QTabBar::tab {{
    background-color: {BG_BASE};
    color: {TEXT_SECONDARY};
    border: 1px solid {BORDER_SUBTLE};
    border-bottom: none;
    padding: 6px 12px;
    margin-right: 2px;
    border-top-left-radius: 4px;
    border-top-right-radius: 4px;
}}

QTabBar::tab:selected {{
    background-color: {BG_PANEL};
    color: {TEXT_PRIMARY};
    border-bottom: 2px solid {ACCENT};
}}

QTableWidget {{
    background-color: {BG_PANEL};
    alternate-background-color: #151b25;
    color: {TEXT_PRIMARY};
    gridline-color: #1e2633;
    border: none;
    selection-background-color: #1b364d;
}}

QHeaderView::section {{
    background-color: {BG_ELEVATED};
    color: {TEXT_SECONDARY};
    border: none;
    border-bottom: 1px solid {BORDER_SUBTLE};
    border-right: 1px solid #1e2633;
    padding: 5px 8px;
    font-weight: 600;
    font-size: 11px;
}}

QProgressBar {{
    background-color: {BG_ELEVATED};
    border: 1px solid {BORDER_SUBTLE};
    border-radius: 4px;
    text-align: center;
    color: {TEXT_PRIMARY};
    font-family: {MONO_FONT};
    font-size: 11px;
    min-height: 16px;
}}

QProgressBar::chunk {{
    background-color: {ACCENT};
    border-radius: 3px;
}}

QStatusBar {{
    background-color: {BG_PANEL};
    border-top: 1px solid {BORDER_SUBTLE};
    color: {TEXT_SECONDARY};
    font-size: 11px;
}}

QSplitter::handle {{
    background-color: {BORDER_SUBTLE};
}}
"""


def format_bytes(num_bytes: int) -> str:
    """Format byte count into human-readable Turkish units."""
    if num_bytes < 1024:
        return f"{num_bytes} B"
    for unit in ("KB", "MB", "GB", "TB"):
        num_bytes_f = num_bytes / 1024.0
        if num_bytes_f < 1024.0 or unit == "TB":
            return f"{num_bytes_f:.1f} {unit}"
        num_bytes = int(num_bytes_f) if unit == "B" else num_bytes
        return _format_bytes_rec(num_bytes / 1024.0, ["KB", "MB", "GB", "TB"])
    return f"{num_bytes} B"


def _format_bytes_rec(val: float, units: list[str]) -> str:
    idx = 0
    while val >= 1024.0 and idx < len(units) - 1:
        val /= 1024.0
        idx += 1
    return f"{val:.1f} {units[idx]}"


def format_duration(seconds: float) -> str:
    """Format seconds into concise Turkish duration."""
    if seconds <= 0:
        return "0 sn"
    if seconds < 60:
        return f"{seconds:.1f} sn"
    mins = int(seconds // 60)
    secs = int(seconds % 60)
    if mins < 60:
        return f"{mins} dk {secs:02d} sn"
    hours = mins // 60
    mins = mins % 60
    return f"{hours} sa {mins:02d} dk"
