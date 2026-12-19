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
    assert isinstance(app, QApplication)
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


def test_transfer_animation_renders_arcs_trails_and_stops_when_idle(tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    win = MainWindow()
    win.resize(1280, 800)
    win.show()

    backend = SimulatedHddBackend()
    vinfo = backend.scan()
    win._backend = backend
    win._on_scan_finished(vinfo)

    mw = win._map_widget
    # Trigger two transfers so a fading trail is created alongside the active arc
    mw.set_active_transfer(180_000, 12_000, label="old_chunk.bin", cluster_count=1024, speed_mb_s=112.4)
    mw.set_active_transfer(210_000, 15_000, label="elamigos-1.bin", cluster_count=2048, speed_mb_s=148.7)
    assert mw._anim_timer.isActive()
    assert len(mw._transfer_trails) == 1

    for _ in range(5):
        mw._on_anim_tick()
    assert mw._transfer_phase > 0.0

    # Render full widget with Bezier arc, comet packets, reticles, trails, and HUD pill
    pix = win.grab()
    out_file = tmp_path / "transfer_anim.png"
    assert pix.save(str(out_file))
    assert out_file.exists() and out_file.stat().st_size > 10_000

    # Clear active transfer, expire trails, and verify timer stops cleanly (zero idle overhead)
    mw.set_active_transfer(None, None)
    mw._transfer_trails = [(s, d, 0.0) for s, d, _ in mw._transfer_trails]
    mw._on_anim_tick()
    assert mw._transfer_trails == []
    assert not mw._anim_timer.isActive()

    # Verify TreeSize top-level folder legend & mode toggle
    lp = win._legend_panel
    assert lp._mode == "folders"
    assert lp._list.count() >= 4
    first_item = lp._list.item(0)
    assert first_item is not None
    lp._on_item_clicked(first_item)
    assert mw._focused_folder is not None

    lp.set_view_mode("types")
    assert lp._mode == "types"
    assert mw._color_mode == "types"
    assert mw._focused_folder is None

    win.close()
    app.processEvents()
