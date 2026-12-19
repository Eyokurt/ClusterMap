"""Industrial precision dark theme, color tokens, and Turkish formatting helpers."""

from __future__ import annotations

# Surfaces: window < panel (cards) < elevated (inputs, list rows) < hover
BG_BASE = "#0b0e13"
BG_PANEL = "#11161e"
BG_ELEVATED = "#171e28"
BG_HOVER = "#1f2834"
BORDER_SUBTLE = "#232d3a"
BORDER_STRONG = "#33414f"

TEXT_PRIMARY = "#e6edf5"
TEXT_SECONDARY = "#8b9ab0"
TEXT_MUTED = "#5f6d80"

ACCENT = "#38bdf8"
ACCENT_STRONG = "#0ea5e9"
ACCENT_SOFT = "#11324a"
SUCCESS = "#10b981"
SUCCESS_SOFT = "#0c2a21"
WARNING = "#f97316"
WARNING_SOFT = "#2d1b0d"
DANGER = "#e11d48"
DANGER_SOFT = "#2e0f18"

MONO_FONT = "Consolas, 'Cascadia Mono', monospace"
UI_FONT = "'Segoe UI Variable Text', 'Segoe UI', system-ui, sans-serif"

APP_QSS = f"""
/* ---------- base: text everywhere, backgrounds only where a surface is meant ---------- */
QWidget {{
    color: {TEXT_PRIMARY};
    font-family: {UI_FONT};
    font-size: 12px;
}}
QMainWindow, QDialog, QMessageBox {{
    background-color: {BG_BASE};
}}
QLabel, QCheckBox, QRadioButton {{
    background: transparent;
}}

/* ---------- application chrome ---------- */
QFrame#AppHeader {{
    background-color: {BG_PANEL};
    border-bottom: 1px solid {BORDER_SUBTLE};
}}
QFrame#CommandBar {{
    background-color: {BG_BASE};
    border-bottom: 1px solid {BORDER_SUBTLE};
}}
QLabel#BrandTitle {{
    font-size: 15px;
    font-weight: 700;
    letter-spacing: 0.2px;
}}
QLabel#BrandSubtitle {{
    color: {TEXT_MUTED};
    font-size: 10px;
}}
QLabel#SectionLabel {{
    color: {TEXT_MUTED};
    font-size: 10px;
    font-weight: 700;
    letter-spacing: 1px;
}}
QFrame#VSeparator {{
    background-color: {BORDER_SUBTLE};
    border: none;
}}

/* ---------- cards ---------- */
QFrame#PanelCard {{
    background-color: {BG_PANEL};
    border: 1px solid {BORDER_SUBTLE};
    border-radius: 8px;
}}
QFrame#ElevatedCard {{
    background-color: {BG_ELEVATED};
    border: 1px solid {BORDER_SUBTLE};
    border-radius: 6px;
}}
QLabel#PanelTitle {{
    font-size: 12px;
    font-weight: 600;
    letter-spacing: 0.2px;
}}
QLabel#PanelSubtitle {{
    color: {TEXT_SECONDARY};
    font-family: {MONO_FONT};
    font-size: 11px;
}}
QLabel#MutedLabel {{
    color: {TEXT_SECONDARY};
    font-size: 11px;
}}
QLabel#KeyLabel {{
    color: {TEXT_MUTED};
    font-size: 11px;
}}
QLabel#ValueLabel {{
    color: {TEXT_PRIMARY};
    font-size: 11px;
}}
QLabel#MonoMetric {{
    font-family: {MONO_FONT};
    font-size: 24px;
    font-weight: 700;
    color: {ACCENT};
}}

/* ---------- header stat chips ---------- */
QFrame#StatChip {{
    background-color: {BG_ELEVATED};
    border: 1px solid {BORDER_SUBTLE};
    border-radius: 6px;
}}
QLabel#StatCaption {{
    color: {TEXT_MUTED};
    font-size: 10px;
    font-weight: 600;
    letter-spacing: 0.6px;
}}
QLabel#StatValue {{
    font-family: {MONO_FONT};
    font-size: 13px;
    font-weight: 700;
}}
QProgressBar#UsageBar {{
    background-color: {BG_BASE};
    border: none;
    border-radius: 2px;
    min-height: 4px;
    max-height: 4px;
}}
QProgressBar#UsageBar::chunk {{
    background-color: {ACCENT};
    border-radius: 2px;
}}

/* ---------- buttons ---------- */
QPushButton {{
    background-color: {BG_ELEVATED};
    color: {TEXT_PRIMARY};
    border: 1px solid {BORDER_SUBTLE};
    border-radius: 6px;
    padding: 5px 12px;
    font-weight: 500;
}}
QPushButton:hover {{
    background-color: {BG_HOVER};
    border-color: {BORDER_STRONG};
}}
QPushButton:pressed {{
    background-color: #131a23;
}}
QPushButton:checked {{
    background-color: {ACCENT_SOFT};
    border: 1px solid {ACCENT};
    font-weight: 600;
}}
QPushButton#ReadOnlyButton:!checked {{
    background-color: {WARNING_SOFT};
    color: {WARNING};
    border-color: {WARNING};
}}
QPushButton:checked {{
    background-color: {ACCENT_SOFT};
    border: 1px solid {ACCENT};
    font-weight: 600;
}}
QPushButton:disabled {{
    color: {TEXT_MUTED};
    background-color: {BG_PANEL};
    border-color: {BORDER_SUBTLE};
}}
QPushButton#PrimaryButton {{
    background-color: {ACCENT_STRONG};
    color: #04121c;
    border: 1px solid {ACCENT};
    font-weight: 700;
}}
QPushButton#PrimaryButton:hover {{
    background-color: {ACCENT};
}}
QPushButton#PrimaryButton:disabled {{
    background-color: #132a3a;
    color: #4f7088;
    border-color: #1a3547;
}}
QPushButton#DangerButton:enabled {{
    color: #fda4af;
    border-color: #5b1f2e;
}}
QPushButton#DangerButton:enabled:hover {{
    background-color: {DANGER_SOFT};
    border-color: {DANGER};
}}
QPushButton#GhostButton {{
    background-color: transparent;
    border: 1px solid transparent;
    padding: 4px 8px;
}}
QPushButton#GhostButton:hover {{
    background-color: {BG_HOVER};
    border-color: {BORDER_SUBTLE};
}}
QPushButton#GhostButton:checked {{
    background-color: {ACCENT_SOFT};
    border-color: {ACCENT};
}}
QPushButton#GhostButton:disabled {{
    background-color: transparent;
    border-color: transparent;
}}
QPushButton#SegmentButton {{
    background-color: transparent;
    color: {TEXT_SECONDARY};
    border: 1px solid transparent;
    border-radius: 5px;
    padding: 4px 8px;
    font-size: 11px;
}}
QPushButton#SegmentButton:hover {{
    color: {TEXT_PRIMARY};
}}
QPushButton#SegmentButton:checked {{
    background-color: {BG_HOVER};
    color: {TEXT_PRIMARY};
    border: 1px solid {BORDER_STRONG};
    font-weight: 600;
}}
QFrame#SegmentGroup {{
    background-color: {BG_BASE};
    border: 1px solid {BORDER_SUBTLE};
    border-radius: 7px;
}}

/* ---------- inputs ---------- */
QComboBox, QLineEdit {{
    background-color: {BG_ELEVATED};
    color: {TEXT_PRIMARY};
    border: 1px solid {BORDER_SUBTLE};
    border-radius: 6px;
    padding: 4px 8px;
    min-height: 18px;
}}
QComboBox:hover, QLineEdit:hover {{
    border-color: {BORDER_STRONG};
}}
QComboBox:focus, QLineEdit:focus {{
    border-color: {ACCENT};
}}
QComboBox:disabled, QLineEdit:disabled {{
    color: {TEXT_MUTED};
    background-color: {BG_PANEL};
}}
QComboBox::drop-down {{
    border: none;
    width: 18px;
}}
QComboBox QAbstractItemView {{
    background-color: {BG_ELEVATED};
    color: {TEXT_PRIMARY};
    border: 1px solid {BORDER_STRONG};
    outline: none;
    padding: 2px;
    selection-background-color: {ACCENT_SOFT};
    selection-color: {TEXT_PRIMARY};
}}
QCheckBox {{
    spacing: 6px;
    color: {TEXT_SECONDARY};
}}
QCheckBox:hover {{
    color: {TEXT_PRIMARY};
}}
QCheckBox::indicator {{
    width: 13px;
    height: 13px;
    border: 1px solid {BORDER_STRONG};
    border-radius: 3px;
    background-color: {BG_ELEVATED};
}}
QCheckBox::indicator:hover {{
    border-color: {ACCENT};
}}
QCheckBox::indicator:checked {{
    background-color: {ACCENT};
    border: 3px solid {BG_ELEVATED};
    outline: 1px solid {ACCENT};
}}

/* ---------- tabs ---------- */
QTabWidget::pane {{
    border: 1px solid {BORDER_SUBTLE};
    background-color: {BG_PANEL};
    border-radius: 8px;
    top: -1px;
}}
QTabBar {{
    qproperty-drawBase: 0;
}}
QTabBar::tab {{
    background: transparent;
    color: {TEXT_SECONDARY};
    border: none;
    border-bottom: 2px solid transparent;
    padding: 7px 14px;
    margin-right: 2px;
    font-weight: 500;
}}
QTabBar::tab:hover {{
    color: {TEXT_PRIMARY};
}}
QTabBar::tab:selected {{
    color: {TEXT_PRIMARY};
    border-bottom: 2px solid {ACCENT};
    font-weight: 600;
}}

/* ---------- tables, lists, text ---------- */
QTableWidget, QTableView {{
    background-color: {BG_PANEL};
    alternate-background-color: #141a23;
    color: {TEXT_PRIMARY};
    gridline-color: {BORDER_SUBTLE};
    border: 1px solid {BORDER_SUBTLE};
    border-radius: 6px;
    selection-background-color: {ACCENT_SOFT};
    selection-color: {TEXT_PRIMARY};
    outline: none;
}}
QTableWidget::item {{
    padding: 0px 6px;
}}
QHeaderView {{
    background-color: {BG_ELEVATED};
}}
QHeaderView::section {{
    background-color: {BG_ELEVATED};
    color: {TEXT_SECONDARY};
    border: none;
    border-bottom: 1px solid {BORDER_SUBTLE};
    border-right: 1px solid {BORDER_SUBTLE};
    padding: 5px 8px;
    font-weight: 600;
    font-size: 11px;
}}
QTableCornerButton::section {{
    background-color: {BG_ELEVATED};
    border: none;
}}
QListWidget {{
    background-color: {BG_ELEVATED};
    border: 1px solid {BORDER_SUBTLE};
    border-radius: 6px;
    outline: none;
}}
QListWidget::item {{
    border-bottom: 1px solid {BORDER_SUBTLE};
    padding: 2px 4px;
}}
QListWidget::item:hover {{
    background-color: {BG_HOVER};
}}
QListWidget::item:selected {{
    background-color: {ACCENT_SOFT};
}}
QPlainTextEdit {{
    background-color: {BG_PANEL};
    color: {TEXT_SECONDARY};
    border: 1px solid {BORDER_SUBTLE};
    border-radius: 6px;
    font-family: {MONO_FONT};
    font-size: 11px;
    selection-background-color: {ACCENT_SOFT};
}}

/* ---------- scrollbars ---------- */
QScrollBar:vertical {{
    background: transparent;
    width: 10px;
    margin: 2px;
}}
QScrollBar:horizontal {{
    background: transparent;
    height: 10px;
    margin: 2px;
}}
QScrollBar::handle:vertical {{
    background: {BORDER_STRONG};
    border-radius: 3px;
    min-height: 28px;
}}
QScrollBar::handle:horizontal {{
    background: {BORDER_STRONG};
    border-radius: 3px;
    min-width: 28px;
}}
QScrollBar::handle:hover {{
    background: #4a5a6c;
}}
QScrollBar::add-line, QScrollBar::sub-line {{
    width: 0px;
    height: 0px;
    border: none;
}}
QScrollBar::add-page, QScrollBar::sub-page {{
    background: transparent;
}}

/* ---------- progress, status, splitter, tooltips, menus ---------- */
QProgressBar {{
    background-color: {BG_ELEVATED};
    border: 1px solid {BORDER_SUBTLE};
    border-radius: 5px;
    text-align: center;
    color: {TEXT_PRIMARY};
    font-family: {MONO_FONT};
    font-size: 10px;
    min-height: 14px;
    max-height: 14px;
}}
QProgressBar::chunk {{
    background-color: {ACCENT_STRONG};
    border-radius: 4px;
}}
QStatusBar {{
    background-color: {BG_PANEL};
    border-top: 1px solid {BORDER_SUBTLE};
    color: {TEXT_SECONDARY};
    font-size: 11px;
    min-height: 26px;
}}
QStatusBar::item {{
    border: none;
}}
QLabel#StatusText {{
    color: {TEXT_PRIMARY};
    padding-left: 4px;
}}
QLabel#Telemetry {{
    color: {ACCENT};
    font-family: {MONO_FONT};
    font-size: 11px;
    padding: 0 6px;
}}
QSplitter::handle {{
    background-color: transparent;
}}
QSplitter::handle:hover {{
    background-color: {BORDER_STRONG};
}}
QToolTip {{
    background-color: {BG_ELEVATED};
    color: {TEXT_PRIMARY};
    border: 1px solid {BORDER_STRONG};
    border-radius: 4px;
    padding: 6px 8px;
}}
QMenu {{
    background-color: {BG_ELEVATED};
    border: 1px solid {BORDER_STRONG};
    padding: 4px;
}}
QMenu::item {{
    padding: 5px 18px;
    border-radius: 4px;
}}
QMenu::item:selected {{
    background-color: {ACCENT_SOFT};
}}
QMessageBox QLabel {{
    color: {TEXT_PRIMARY};
}}
QMessageBox QPushButton {{
    min-width: 72px;
}}
"""


def build_palette():
    """Dark QPalette so Fusion-drawn parts (dialogs, arrows, focus rings) match the theme."""
    from PySide6.QtGui import QColor, QPalette

    pal = QPalette()
    roles = QPalette.ColorRole
    pal.setColor(roles.Window, QColor(BG_BASE))
    pal.setColor(roles.WindowText, QColor(TEXT_PRIMARY))
    pal.setColor(roles.Base, QColor(BG_PANEL))
    pal.setColor(roles.AlternateBase, QColor(BG_ELEVATED))
    pal.setColor(roles.ToolTipBase, QColor(BG_ELEVATED))
    pal.setColor(roles.ToolTipText, QColor(TEXT_PRIMARY))
    pal.setColor(roles.PlaceholderText, QColor(TEXT_MUTED))
    pal.setColor(roles.Text, QColor(TEXT_PRIMARY))
    pal.setColor(roles.Button, QColor(BG_ELEVATED))
    pal.setColor(roles.ButtonText, QColor(TEXT_PRIMARY))
    pal.setColor(roles.BrightText, QColor("#ffffff"))
    pal.setColor(roles.Highlight, QColor(ACCENT_SOFT))
    pal.setColor(roles.HighlightedText, QColor(TEXT_PRIMARY))
    pal.setColor(roles.Link, QColor(ACCENT))
    pal.setColor(roles.Light, QColor(BORDER_STRONG))
    pal.setColor(roles.Midlight, QColor(BORDER_SUBTLE))
    pal.setColor(roles.Mid, QColor(BORDER_SUBTLE))
    pal.setColor(roles.Dark, QColor(BG_BASE))
    pal.setColor(roles.Shadow, QColor("#000000"))
    disabled = QPalette.ColorGroup.Disabled
    for role in (roles.WindowText, roles.Text, roles.ButtonText):
        pal.setColor(disabled, role, QColor(TEXT_MUTED))
    return pal


def apply_theme(app) -> None:
    """Fusion style + dark palette + application stylesheet."""
    app.setStyle("Fusion")
    app.setPalette(build_palette())
    app.setStyleSheet(APP_QSS)


def install_turkish_qt_translations(app) -> bool:
    """Turkish texts for Qt's own widgets (dialog buttons "Evet/Hayır", context menus)."""
    from PySide6.QtCore import QLibraryInfo, QLocale, QTranslator

    translator = QTranslator(app)
    ok = translator.load(
        QLocale(QLocale.Language.Turkish, QLocale.Country.Turkey),
        "qtbase",
        "_",
        QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath),
    )
    if ok:
        app.installTranslator(translator)
    return ok


def format_bytes(num_bytes: int) -> str:
    """Format byte count into human-readable Turkish units."""
    if num_bytes < 1024:
        return f"{num_bytes} B"
    val = num_bytes / 1024.0
    for unit in ("KB", "MB", "GB"):
        if val < 1024.0:
            return f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{val:.1f} TB"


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
