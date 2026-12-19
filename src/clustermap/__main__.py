"""Application entry point for ClusterMap."""

from __future__ import annotations

import sys

from PySide6.QtWidgets import QApplication

from clustermap.ui.main_window import MainWindow
from clustermap.ui.icons import make_icon
from clustermap.ui.theme import ACCENT, apply_theme, install_turkish_qt_translations


def main() -> int:
    """Launch the ClusterMap desktop application."""
    app = QApplication(sys.argv)
    app.setApplicationName("ClusterMap")
    apply_theme(app)
    install_turkish_qt_translations(app)
    app.setWindowIcon(make_icon("disk", ACCENT, 64))

    win = MainWindow()
    win.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
