"""Application entry point for ClusterMap."""

from __future__ import annotations

import sys

from PySide6.QtWidgets import QApplication

from clustermap.ui.main_window import MainWindow
from clustermap.ui.theme import APP_QSS


def main() -> int:
    """Launch the ClusterMap desktop application."""
    app = QApplication(sys.argv)
    app.setApplicationName("ClusterMap")
    app.setStyle("Fusion")
    app.setStyleSheet(APP_QSS)

    win = MainWindow()
    win.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
