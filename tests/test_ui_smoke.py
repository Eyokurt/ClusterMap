"""Offscreen PySide6 UI smoke test and visual screenshot capture."""

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", r"C:\Windows\Fonts")

from PySide6.QtWidgets import QApplication

from clustermap.defrag_engine import PlacementPlanner
from clustermap.disk_backend import SimulatedHddBackend
from clustermap.models import DefragMode, FileGroup, MoveMode
from clustermap.ui.main_window import MainWindow
from clustermap.ui.theme import APP_QSS


def test_ui_smoke_and_screenshot(tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setStyleSheet(APP_QSS)

    win = MainWindow()
    win.resize(1380, 860)
    win.show()

    # Run synchronous simulated scan & populate UI
    backend = SimulatedHddBackend()
    vinfo = backend.scan()
    win._backend = backend
    win._on_scan_finished(vinfo)

    # Simulate dropping VIDEO_MEDIA group onto Row 3, Col 12 (outer fast zone)
    video_files = [f for f in backend.files if f.group == FileGroup.VIDEO_MEDIA and not f.is_locked][:4]
    assert len(video_files) > 0
    assert win._grid is not None
    target_lcn, _ = win._grid.row_col_to_lcn_range(3, 12)

    planner = PlacementPlanner(backend, win._speed_model)
    report = planner.place_files_at_lcn(
        label="Video & Medya (4 dosya)",
        files_to_place=video_files,
        target_lcn=target_lcn,
        target_row=3,
        target_col=12,
        mode=MoveMode.EVACUATE_AND_PLACE,
    )
    win._on_place_finished(report)

    assert win._last_placed_estimate is not None
    assert win._last_placed_estimate.estimated_mb_s > 100.0
    assert "MB/s" in win._speed_panel._speed_lbl.text()

    app.processEvents()

    out_path = tmp_path / "ui_preview.png"
    pixmap = win.grab()
    assert pixmap.save(str(out_path))
    assert out_path.exists() and out_path.stat().st_size > 10_000

    win.close()


def test_combo_enum_selection_resolves_all_defrag_and_move_modes() -> None:
    app = QApplication.instance() or QApplication([])
    win = MainWindow()

    for idx in range(win._defrag_mode_combo.count()):
        win._defrag_mode_combo.setCurrentIndex(idx)
        expected = DefragMode(str(win._defrag_mode_combo.currentData()))
        assert win._selected_defrag_mode() == expected

    win._defrag_mode_combo.setCurrentIndex(0)
    assert win._selected_defrag_mode() == DefragMode.SMART_3PHASE
    win._defrag_mode_combo.setCurrentIndex(1)
    assert win._selected_defrag_mode() == DefragMode.ZONE_PACK_GROUPS
    win._defrag_mode_combo.setCurrentIndex(2)
    assert win._selected_defrag_mode() == DefragMode.FRAGMENTED_ONLY

    for idx in range(win._mode_combo.count()):
        win._mode_combo.setCurrentIndex(idx)
        expected_m = MoveMode(str(win._mode_combo.currentData()))
        assert win._selected_move_mode() == expected_m

    win.close()
    app.processEvents()
