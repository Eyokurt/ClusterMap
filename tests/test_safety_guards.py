"""Write-safety gates: read-only mode, SSD warnings, NTFS-only drives, non-Windows hosts."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication, QMessageBox

from clustermap import win32_api
from clustermap.disk_backend import SimulatedHddBackend
from clustermap.models import DriveSummary
from clustermap.ui.main_window import MainWindow
from conftest import linux_only


@pytest.fixture()
def win():
    app = QApplication.instance() or QApplication([])
    w = MainWindow()
    w._scan_complete = True  # gates run after the scan-complete guard
    yield w
    w.close()
    app.processEvents()


def _real_volume_backend(is_ssd: bool | None) -> SimulatedHddBackend:
    """A simulated backend whose volume claims to be a real disk, so the gates apply."""
    backend = SimulatedHddBackend()
    vinfo = backend.scan()
    vinfo.is_simulated = False
    vinfo.is_ssd = is_ssd
    return backend


class _Dialogs:
    def __init__(self, monkeypatch, answer=QMessageBox.StandardButton.No) -> None:
        self.warnings: list[str] = []
        self.infos: list[str] = []

        def fake_warning(_parent, _title, text, *args, **kwargs):
            self.warnings.append(text)
            return answer

        def fake_info(_parent, _title, text, *args, **kwargs):
            self.infos.append(text)
            return QMessageBox.StandardButton.Ok

        monkeypatch.setattr(QMessageBox, "warning", fake_warning)
        monkeypatch.setattr(QMessageBox, "information", fake_info)


def test_read_only_is_default_and_blocks_real_disk_writes(win, monkeypatch) -> None:
    dialogs = _Dialogs(monkeypatch)
    win._backend = _real_volume_backend(is_ssd=False)
    assert win._readonly_btn.isChecked()

    win.start_defrag(None)
    win.start_sliding_placement("test", list(win._backend.files[:2]))
    win._on_empty_recycle_bin()

    assert win._defrag_worker is None
    assert win._sliding_worker is None
    assert len(dialogs.infos) == 3
    assert dialogs.warnings == []


def test_simulated_volume_is_never_gated(win, monkeypatch) -> None:
    dialogs = _Dialogs(monkeypatch)
    backend = SimulatedHddBackend()
    backend.scan()
    win._backend = backend
    assert win._write_allowed("test") is True
    assert dialogs.infos == [] and dialogs.warnings == []


@pytest.mark.parametrize(
    ("is_ssd", "needle"),
    [(True, "SSD"), (None, "belirlenemedi"), (False, None)],
)
def test_confirmation_warns_by_disk_type(win, monkeypatch, is_ssd, needle) -> None:
    dialogs = _Dialogs(monkeypatch, answer=QMessageBox.StandardButton.No)
    win._backend = _real_volume_backend(is_ssd=is_ssd)
    win._readonly_btn.setChecked(False)

    assert win._write_allowed("Optimizasyon") is False  # user said No
    assert len(dialogs.warnings) == 1
    text = dialogs.warnings[0]
    if needle is None:
        assert "UYARI" not in text
    else:
        assert "UYARI" in text and needle in text


def test_confirmation_yes_allows_write(win, monkeypatch) -> None:
    _Dialogs(monkeypatch, answer=QMessageBox.StandardButton.Yes)
    win._backend = _real_volume_backend(is_ssd=False)
    win._readonly_btn.setChecked(False)
    assert win._write_allowed("Optimizasyon") is True


def test_non_ntfs_drives_are_listed_disabled(win, monkeypatch) -> None:
    drives = [
        DriveSummary("D:", "Data", "NTFS", 10**9, 10**8, is_ssd=False),
        DriveSummary("E:", "Stick", "exFAT", 10**9, 10**8, is_ssd=None),
    ]
    monkeypatch.setattr(win32_api, "list_real_drives", lambda: drives)
    win._populate_drives()

    model = win._drive_combo.model()
    by_letter = {}
    for i in range(win._drive_combo.count()):
        data = win._drive_combo.itemData(i)
        if isinstance(data, DriveSummary):
            by_letter[data.drive_letter] = (model.item(i).isEnabled(), win._drive_combo.itemText(i))

    assert by_letter["D:"][0] is True and "HDD" in by_letter["D:"][1]
    assert by_letter["E:"][0] is False and "NTFS değil" in by_letter["E:"][1]
    assert "Tür bilinmiyor" in by_letter["E:"][1]


def test_scan_refuses_non_ntfs(win, monkeypatch) -> None:
    dialogs = _Dialogs(monkeypatch)
    win._drive_combo.clear()
    win._drive_combo.addItem("E:", DriveSummary("E:", "Stick", "FAT32", 10**9, 10**8, is_ssd=None))
    win.start_scan()
    assert win._scan_worker is None
    assert any("NTFS" in t for t in dialogs.warnings)


def test_drive_summary_kind_label() -> None:
    assert DriveSummary("C:", "", "NTFS", 1, 1, is_ssd=True).kind_label == "SSD"
    assert DriveSummary("C:", "", "NTFS", 1, 1, is_ssd=False).kind_label == "HDD"
    assert DriveSummary("C:", "", "NTFS", 1, 1, is_ssd=None).kind_label == "Tür bilinmiyor"
    assert DriveSummary("C:", "", "ntfs ", 1, 1, is_ssd=None).is_ntfs


@linux_only
def test_linux_host_has_no_real_disk_access() -> None:
    assert win32_api.list_real_drives() == []
    assert win32_api.is_admin() is False
    assert win32_api.empty_recycle_bin("C:") == (False, -1)
    with pytest.raises(OSError):
        win32_api.open_volume("C:")


@linux_only
def test_linux_ui_without_ext4_or_xfs_is_simulation_only(win, monkeypatch) -> None:
    from clustermap.ui import main_window

    monkeypatch.setattr(main_window, "list_linux_drives", lambda: [])
    win._populate_drives()
    items = [win._drive_combo.itemData(i) for i in range(win._drive_combo.count())]
    summaries = [d for d in items if isinstance(d, DriveSummary)]
    assert [d.drive_letter for d in summaries] == ["SIM:"]

    model = win._drive_combo.model()
    last = win._drive_combo.count() - 1
    assert "ext4/XFS" in win._drive_combo.itemText(last)
    assert not model.item(last).isEnabled()

    assert "yalnızca görüntüleme" in win._admin_badge.text()
    assert not win._elevate_btn.isVisible()


@linux_only
def test_linux_real_disk_calls_fail_cleanly() -> None:
    assert win32_api.kernel32 is None and win32_api.shell32 is None
    assert win32_api.measure_file_read_speed_mb_s("C:\\x.bin") is None
    assert win32_api.relaunch_elevated("python", "-m clustermap") is False
    with pytest.raises(OSError, match="yalnızca Windows"):
        win32_api.get_file_extents("C:\\x.bin")
    with pytest.raises(OSError, match="yalnızca Windows"):
        win32_api.move_file_extents(0, "C:\\x.bin", 0, 0, 1)
