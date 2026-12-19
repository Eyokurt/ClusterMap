"""Main application window for ClusterMap."""

from __future__ import annotations

import datetime
import ntpath
import os
import subprocess
import sys
import time
from collections import Counter

import numpy as np
from PySide6.QtCore import Qt, QThread, QTimer
from PySide6.QtGui import QKeySequence, QShortcut, QStandardItemModel
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from clustermap import win32_api
from clustermap.defrag_engine import (
    DefragWorker,
    LiveWatcherWorker,
    MeasureWorker,
    PlacementWorker,
    PreviewWorker,
    ScanWorker,
    SlidingPlacementWorker,
)
from clustermap.disk_backend import DiskBackend, SimulatedHddBackend, WindowsNtfsBackend
from clustermap.linux_backend import READ_ONLY_REASON, LinuxReadOnlyBackend, list_linux_drives
from clustermap.map_projection import DiskMapGrid
from clustermap.models import (
    DefragMode,
    DefragProgress,
    DriveSummary,
    FileEntry,
    MoveMode,
    MoveOperationReport,
    OptimizationPreviewResult,
    PlacementSpeedEstimate,
    ProblematicFile,
    VolumeInfo,
    is_recycle_bin_path,
)
from clustermap.session_log import get_session_logger
from clustermap.speed_model import HddSpeedModel
from clustermap.ui.bottom_tabs import BottomTabs
from clustermap.ui.disk_map_widget import DiskMapWidget
from clustermap.ui.group_legend_panel import GroupLegendPanel
from clustermap.ui.icons import make_icon
from clustermap.ui.speed_panel import SpeedPanel
from clustermap.ui.theme import (
    ACCENT,
    SUCCESS,
    SUCCESS_SOFT,
    TEXT_PRIMARY,
    WARNING,
    WARNING_SOFT,
    format_bytes,
    format_duration,
)
from clustermap.ui.widgets import ElidedLabel, StatChip, ZoneLegend, section_label, vseparator

_PRIMARY_ICON_COLOR = "#04121c"


def _count_fragmented(files: list[FileEntry]) -> tuple[int, int]:
    """(movable, total) fragmented files. "Movable" matches the optimizer's own metric
    (locked, system and recycle-bin files excluded) so the header agrees with previews."""
    total = movable = 0
    for f in files:
        if f.is_fragmented:
            total += 1
            if not f.is_locked and not f.is_system and not is_recycle_bin_path(f.path):
                movable += 1
    return movable, total

_DEFRAG_MODE_HINTS: dict[DefragMode, str] = {
    DefragMode.SMART_3PHASE: (
        "Büyük klasörler 64 MB dilimlerle dış halkaya, küçükler boyut sırasıyla iç bölgeye dizilir."
    ),
    DefragMode.ZONE_PACK_GROUPS: "Tüm dosyalar gruplarına göre dıştan içe boşluksuz sıkıştırılır.",
    DefragMode.FRAGMENTED_ONLY: "Yalnızca parçalı dosyalar birleştirilir; diğerlerine dokunulmaz.",
}


class MainWindow(QMainWindow):
    """Primary ClusterMap window."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("ClusterMap — Şeffaf Disk Haritası ve Defrag Motoru")
        self.setWindowIcon(make_icon("disk", ACCENT, 32))
        self.resize(1380, 860)
        screen = self.screen()
        if screen is not None:
            avail = screen.availableGeometry()
            self.resize(
                max(1100, min(1680, int(avail.width() * 0.92))),
                max(640, min(1000, int(avail.height() * 0.92))),
            )

        self._backend: DiskBackend | None = None
        self._grid: DiskMapGrid | None = None
        self._speed_model = HddSpeedModel(rpm=7200)
        self._last_placed_estimate: PlacementSpeedEstimate | None = None
        self._last_placed_files: list[FileEntry] = []
        # Engine errors keyed by (path, reason_code) so repeated runs never duplicate rows
        self._problematic_all: dict[tuple[str, str], ProblematicFile] = {}
        self._last_map_repaint_ts: float = 0.0

        self._scan_worker: ScanWorker | None = None
        self._place_worker: PlacementWorker | None = None
        self._defrag_worker: DefragWorker | None = None
        self._sliding_worker: SlidingPlacementWorker | None = None
        self._watcher_worker: LiveWatcherWorker | None = None
        self._preview_worker: PreviewWorker | None = None
        self._measure_worker: MeasureWorker | None = None
        # Still-running threads we stopped tracking (kept referenced so Qt never destroys them)
        self._retired_workers: list[QThread] = []

        # Exactly one job ("scan", "place", "defrag", "sliding", "preview", "measure",
        # "recycle") may use the backend at a time; None when idle.
        self._active_job: str | None = None
        # False until a scan completed without cancellation: disk-writing actions need a full
        # file list (unknown files would look like free space)
        self._scan_complete: bool = False
        self._close_pending: bool = False
        self._closed: bool = False

        self._preview_result: OptimizationPreviewResult | None = None
        self._preview_grid: DiskMapGrid | None = None
        self._preview_active: bool = False

        self._watcher_timer = QTimer(self)
        self._watcher_timer.setInterval(250)
        self._watcher_timer.timeout.connect(self._on_watcher_fade_tick)

        self._icon_pause = make_icon("pause", TEXT_PRIMARY, 15)
        self._icon_play = make_icon("play", TEXT_PRIMARY, 15)

        self._build_central_ui()
        self._build_shortcuts()
        self._populate_drives()
        self._update_admin_badge()
        self._speed_panel.set_base_curve(self._speed_model.speed_curve_points(40))
        self._on_defrag_mode_hint()
        self._update_overview()
        self._update_controls()
        self._log(f"Teşhis günlük dosyası: {get_session_logger().log_path}")

    # ------------------------------------------------------------------ layout

    def _build_header(self) -> QFrame:
        """Brand, drive selection, scan and the at-a-glance volume statistics."""
        header = QFrame()
        header.setObjectName("AppHeader")
        lay = QHBoxLayout(header)
        lay.setContentsMargins(14, 8, 14, 8)
        lay.setSpacing(10)

        brand_icon = QLabel()
        brand_icon.setPixmap(make_icon("disk", ACCENT, 22).pixmap(22, 22))
        brand = QLabel("ClusterMap")
        brand.setObjectName("BrandTitle")
        brand.setToolTip("Şeffaf NTFS disk haritası ve defrag motoru")
        lay.addWidget(brand_icon)
        lay.addWidget(brand)
        lay.addSpacing(4)
        lay.addWidget(vseparator(30))

        self._drive_combo = QComboBox()
        self._drive_combo.setToolTip("Taranacak sürücü")
        self._drive_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self._drive_combo.setMinimumContentsLength(26)
        self._drive_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._drive_combo.setMaximumWidth(380)
        lay.addWidget(self._drive_combo, 2)

        self._scan_btn = QPushButton("Diski Tara")
        self._scan_btn.setProperty("icon_name", "scan")
        self._scan_btn.setObjectName("PrimaryButton")
        self._scan_btn.setIcon(make_icon("scan", _PRIMARY_ICON_COLOR, 15))
        self._scan_btn.setToolTip("Seçili sürücüyü tara (F5)")
        self._scan_btn.clicked.connect(self.start_scan)
        lay.addWidget(self._scan_btn)
        lay.addWidget(vseparator(30))

        self._cap_chip = StatChip("KAPASİTE", "Dolu / toplam alan", min_width=150, with_bar=True)
        self._files_chip = StatChip("DOSYA", "Haritadaki dosya sayısı")
        self._frag_chip = StatChip("PARÇALI", "Birden fazla parçaya bölünmüş dosyalar")
        self._prob_chip = StatChip(
            "SORUNLU", "Okunamayan, kilitli veya taşınamayan dosyalar (Sorunlu & Kilitli sekmesi)"
        )
        for chip in (self._cap_chip, self._files_chip, self._frag_chip, self._prob_chip):
            lay.addWidget(chip)
        lay.addStretch(1)
        self._readonly_btn = QPushButton("Salt Okunur: Açık")
        self._readonly_btn.setObjectName("ReadOnlyButton")
        self._readonly_btn.setCheckable(True)
        self._readonly_btn.setChecked(True)
        self._readonly_btn.setIcon(make_icon("shield", TEXT_PRIMARY, 14))
        self._readonly_btn.setToolTip(
            "Açıkken gerçek sürücülerde yalnızca tarama ve görüntüleme yapılır: optimize, "
            "sürükle-bırak yerleştirme, paketleme ve çöp temizleme engellenir.\n"
            "Simülasyon sürücüsü bu ayardan etkilenmez."
        )
        self._readonly_btn.toggled.connect(self._on_readonly_toggled)
        lay.addWidget(self._readonly_btn)

        self._admin_badge = QLabel()
        lay.addWidget(self._admin_badge)
        self._elevate_btn = QPushButton("Yönetici Olarak Aç")
        self._elevate_btn.setIcon(make_icon("shield", WARNING, 14))
        self._elevate_btn.setToolTip(
            "Uygulama standart kullanıcı yetkisiyle çalışıyor: yalnızca SIM sürücüsü taranabilir.\n"
            "Gerçek NTFS sürücülerini taramak ve düzenlemek için Yönetici olarak yeniden başlatır."
        )
        self._elevate_btn.setStyleSheet(
            f"QPushButton {{ color: {WARNING}; border-color: #5a3413; background-color: {WARNING_SOFT}; }}"
            f"QPushButton:hover {{ border-color: {WARNING}; }}"
        )
        self._elevate_btn.clicked.connect(self._relaunch_as_admin)
        lay.addWidget(self._elevate_btn)
        return header

    def _build_command_bar(self) -> QFrame:
        """Whole-disk jobs: optimization mode, preview, run / pause / stop, and tools."""
        bar = QFrame()
        bar.setObjectName("CommandBar")
        lay = QHBoxLayout(bar)
        lay.setContentsMargins(14, 6, 14, 6)
        lay.setSpacing(8)

        lay.addWidget(section_label("OPTİMİZASYON"))
        self._defrag_mode_combo = QComboBox()
        self._defrag_mode_combo.addItem("3 Fazlı Akıllı (Büyükler Dışta)", DefragMode.SMART_3PHASE)
        self._defrag_mode_combo.addItem("Grupları Diz (Optimize)", DefragMode.ZONE_PACK_GROUPS)
        self._defrag_mode_combo.addItem("Hızlı (Parçalılar)", DefragMode.FRAGMENTED_ONLY)
        self._defrag_mode_combo.setToolTip("Optimizasyon algoritması")
        self._defrag_mode_combo.currentIndexChanged.connect(self._on_defrag_mode_changed)
        self._defrag_mode_combo.currentIndexChanged.connect(self._on_defrag_mode_hint)
        lay.addWidget(self._defrag_mode_combo)

        self._preview_btn = QPushButton("Önizleme")
        self._preview_btn.setIcon(make_icon("preview", ACCENT, 15))
        self._preview_btn.setToolTip(
            "Diski değiştirmeden seçili algoritmanın bitiş düzenini 1'e 1 hesaplayıp haritada gösterir"
        )
        self._preview_btn.setCheckable(True)
        self._preview_btn.setEnabled(False)
        self._preview_btn.clicked.connect(self._on_preview_btn_clicked)
        lay.addWidget(self._preview_btn)

        self._defrag_btn = QPushButton("Optimize Et")
        self._defrag_btn.setProperty("icon_name", "play")
        self._defrag_btn.setIcon(make_icon("play", TEXT_PRIMARY, 15))
        self._defrag_btn.setToolTip("Seçili algoritmayla diski düzenle (diske yazar)")
        self._defrag_btn.setEnabled(False)
        self._defrag_btn.clicked.connect(lambda: self.start_defrag(None))
        lay.addWidget(self._defrag_btn)

        self._pause_btn = QPushButton("Duraklat")
        self._pause_btn.setIcon(self._icon_pause)
        self._pause_btn.setEnabled(False)
        self._pause_btn.clicked.connect(self.toggle_pause_defrag)
        lay.addWidget(self._pause_btn)

        self._stop_btn = QPushButton("Durdur")
        self._stop_btn.setObjectName("DangerButton")
        self._stop_btn.setIcon(make_icon("stop", "#fda4af", 15))
        self._stop_btn.setToolTip("Süren işlemi güvenle durdur (Esc)")
        self._stop_btn.setEnabled(False)
        self._stop_btn.clicked.connect(self.stop_active_jobs)
        lay.addWidget(self._stop_btn)

        lay.addWidget(vseparator())
        lay.addWidget(section_label("ARAÇLAR"))

        self._watch_btn = QPushButton("Canlı İzleyici")
        self._watch_btn.setObjectName("GhostButton")
        self._watch_btn.setToolTip(
            "Windows Defrag veya diğer işlemlerin disk üzerindeki canlı küme değişikliklerini izler"
        )
        self._watch_btn.setIcon(make_icon("eye", TEXT_PRIMARY, 15))
        self._watch_btn.setCheckable(True)
        self._watch_btn.setEnabled(False)
        self._watch_btn.toggled.connect(self.toggle_live_watcher)
        lay.addWidget(self._watch_btn)

        self._recycle_btn = QPushButton("Çöpü Temizle")
        self._recycle_btn.setObjectName("GhostButton")
        self._recycle_btn.setToolTip("Seçili sürücüdeki Windows Geri Dönüşüm Kutusunu ($RECYCLE.BIN) boşaltır")
        self._recycle_btn.setIcon(make_icon("trash", TEXT_PRIMARY, 15))
        self._recycle_btn.setEnabled(False)
        self._recycle_btn.clicked.connect(self._on_empty_recycle_bin)
        lay.addWidget(self._recycle_btn)

        lay.addSpacing(10)
        self._mode_hint_lbl = ElidedLabel("")
        self._mode_hint_lbl.setObjectName("MutedLabel")
        lay.addWidget(self._mode_hint_lbl, 1)
        return bar

    def _build_map_card(self) -> QFrame:
        """Map canvas plus its own header: title, geometry, speed legend and view controls."""
        card = QFrame()
        card.setObjectName("PanelCard")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(12, 10, 12, 12)
        lay.setSpacing(8)

        head = QHBoxLayout()
        head.setSpacing(8)
        icon = QLabel()
        icon.setPixmap(make_icon("preview", ACCENT, 16).pixmap(16, 16))
        titles = QVBoxLayout()
        titles.setSpacing(0)
        title = QLabel("Disk Haritası")
        title.setObjectName("PanelTitle")
        self._map_sub = ElidedLabel("")
        self._map_sub.setObjectName("PanelSubtitle")
        titles.addWidget(title)
        titles.addWidget(self._map_sub)
        head.addWidget(icon)
        head.addLayout(titles, 1)
        head.addWidget(ZoneLegend())
        head.addWidget(vseparator())

        mode_lbl = QLabel("Bırakma")
        mode_lbl.setObjectName("MutedLabel")
        head.addWidget(mode_lbl)
        self._mode_combo = QComboBox()
        self._mode_combo.addItem("Yer Aç ve Yerleştir", MoveMode.EVACUATE_AND_PLACE)
        self._mode_combo.addItem("En Yakın Boşluğa Koy", MoveMode.NEAREST_FREE_GAP)
        self._mode_combo.setToolTip(
            "Haritaya sürüklenen dosyalar için:\n"
            "Yer Aç ve Yerleştir: bırakılan konumdaki dosyaları kenara taşıyıp tam oraya yazar.\n"
            "En Yakın Boşluğa Koy: bırakılan konuma en yakın yeterli boşluğa yazar."
        )
        head.addWidget(self._mode_combo)

        cols_lbl = QLabel("Sütun")
        cols_lbl.setObjectName("MutedLabel")
        head.addWidget(cols_lbl)
        self._cols_combo = QComboBox()
        self._cols_combo.addItem("64", 64)
        self._cols_combo.addItem("128", 128)
        self._cols_combo.addItem("256", 256)
        self._cols_combo.setCurrentIndex(1)
        self._cols_combo.setToolTip("Harita çözünürlüğü (satır başına hücre)")
        self._cols_combo.currentIndexChanged.connect(self._on_cols_changed)
        head.addWidget(self._cols_combo)
        head.addWidget(vseparator())

        zoom_out = QPushButton()
        zoom_out.setObjectName("GhostButton")
        zoom_out.setIcon(make_icon("zoom_out", TEXT_PRIMARY, 15))
        zoom_out.setToolTip("Uzaklaştır (fare tekerleği)")
        self._zoom_reset_btn = QPushButton("1.0x")
        self._zoom_reset_btn.setObjectName("GhostButton")
        self._zoom_reset_btn.setMinimumWidth(46)
        self._zoom_reset_btn.setToolTip("Yakınlaştırmayı sıfırla · sağ/orta tuşla sürükleyerek kaydırın")
        zoom_in = QPushButton()
        zoom_in.setObjectName("GhostButton")
        zoom_in.setIcon(make_icon("zoom_in", TEXT_PRIMARY, 15))
        zoom_in.setToolTip("Yakınlaştır (fare tekerleği)")
        for btn in (zoom_out, self._zoom_reset_btn, zoom_in):
            head.addWidget(btn)
        lay.addLayout(head)

        self._map_widget = DiskMapWidget()
        self._map_widget.cell_clicked.connect(self._on_map_cell_clicked)
        self._map_widget.drag_preview_changed.connect(self._on_drag_preview)
        self._map_widget.drop_requested.connect(self._on_drop_requested)
        self._map_widget.zoom_changed.connect(lambda z: self._zoom_reset_btn.setText(f"{z:.1f}x"))
        zoom_out.clicked.connect(lambda: self._map_widget.zoom_by(1 / 1.25))
        zoom_in.clicked.connect(lambda: self._map_widget.zoom_by(1.25))
        self._zoom_reset_btn.clicked.connect(self._map_widget.reset_view)
        lay.addWidget(self._map_widget, 1)
        return card

    def _build_central_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        root.addWidget(self._build_header())
        root.addWidget(self._build_command_bar())

        body = QWidget()
        body_lay = QVBoxLayout(body)
        body_lay.setContentsMargins(10, 10, 10, 8)
        body_lay.setSpacing(0)

        # Left: map over the tabs (vertical splitter). Right: full-height sidebar, so the
        # speed card and the folder legend never fight the tabs for height.
        h_split = QSplitter(Qt.Orientation.Horizontal)
        h_split.setHandleWidth(8)
        h_split.setChildrenCollapsible(False)
        v_split = QSplitter(Qt.Orientation.Vertical)
        v_split.setHandleWidth(8)
        v_split.setChildrenCollapsible(False)

        map_card = self._build_map_card()

        # Right column scrolls instead of squeezing its cards on short screens (e.g. 1366x768)
        right_panel = QScrollArea()
        right_panel.setWidgetResizable(True)
        right_panel.setFrameShape(QFrame.Shape.NoFrame)
        right_panel.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        right_panel.setMinimumWidth(330)
        right_panel.setMaximumWidth(410)
        right_panel.setStyleSheet("QScrollArea, QScrollArea > QWidget > QWidget { background: transparent; }")
        right_inner = QWidget()
        right_panel.setWidget(right_inner)
        r_layout = QVBoxLayout(right_inner)
        r_layout.setContentsMargins(0, 0, 0, 0)
        r_layout.setSpacing(8)

        self._speed_panel = SpeedPanel()
        self._speed_panel.rpm_changed.connect(self._on_rpm_changed)
        self._speed_panel.measure_requested.connect(self._on_measure_requested)

        self._legend_panel = GroupLegendPanel()
        self._legend_panel.group_focused.connect(self._map_widget.set_focused_group)
        self._legend_panel.folder_focused.connect(self._map_widget.set_focused_folder)
        self._legend_panel.color_mode_changed.connect(self._map_widget.set_color_mode)

        r_layout.addWidget(self._speed_panel)
        r_layout.addWidget(self._legend_panel, 1)

        self._bottom_tabs = BottomTabs()
        self._bottom_tabs.files_selected.connect(self._on_table_files_selected)
        self._bottom_tabs.defrag_selected_requested.connect(self._on_defrag_selected)
        self._bottom_tabs.pack_set_requested.connect(self._on_pack_set_requested)
        self._bottom_tabs.pack_folder_requested.connect(self._on_pack_folder_requested)

        v_split.addWidget(map_card)
        v_split.addWidget(self._bottom_tabs)
        v_split.setStretchFactor(0, 1)
        v_split.setStretchFactor(1, 0)
        v_split.setSizes([700, 220])

        h_split.addWidget(v_split)
        h_split.addWidget(right_panel)
        h_split.setStretchFactor(0, 1)
        h_split.setStretchFactor(1, 0)
        body_lay.addWidget(h_split, 1)
        root.addWidget(body, 1)

        # Status bar: job message (left), live telemetry and progress (right)
        sb = self.statusBar()
        sb.setSizeGripEnabled(False)
        self._status_lbl = ElidedLabel("Hazır — Bir sürücü seçip 'Diski Tara'ya basın.")
        self._status_lbl.setObjectName("StatusText")
        self._telemetry_lbl = QLabel("")
        self._telemetry_lbl.setObjectName("Telemetry")
        self._progress_bar = QProgressBar()
        self._progress_bar.setFixedWidth(220)
        self._progress_bar.setRange(0, 100)
        self._progress_bar.setValue(0)
        self._progress_bar.setVisible(False)
        sb.addWidget(self._status_lbl, 1)
        sb.addPermanentWidget(self._telemetry_lbl)
        sb.addPermanentWidget(self._progress_bar)

    def _build_shortcuts(self) -> None:
        QShortcut(QKeySequence("F5"), self).activated.connect(self.start_scan)
        QShortcut(QKeySequence(Qt.Key.Key_Escape), self).activated.connect(self._on_escape)
        QShortcut(QKeySequence(QKeySequence.StandardKey.Find), self).activated.connect(self._bottom_tabs.focus_search)

    def _on_escape(self) -> None:
        if self._stop_btn.isEnabled():
            self.stop_active_jobs()

    def _on_defrag_mode_hint(self) -> None:
        self._mode_hint_lbl.setText(_DEFRAG_MODE_HINTS.get(self._selected_defrag_mode(), ""))

    @staticmethod
    def _set_primary(btn: QPushButton, primary: bool) -> None:
        """Highlight the next logical step (scan first, then optimize) as the primary button."""
        name = "PrimaryButton" if primary else ""
        if btn.objectName() == name:
            return
        btn.setObjectName(name)
        icon_name = str(btn.property("icon_name") or "")
        if icon_name:
            btn.setIcon(make_icon(icon_name, _PRIMARY_ICON_COLOR if primary else TEXT_PRIMARY, 15))
        btn.style().unpolish(btn)
        btn.style().polish(btn)

    def _set_pause_state(self, paused: bool) -> None:
        self._pause_btn.setText("Devam Et" if paused else "Duraklat")
        self._pause_btn.setIcon(self._icon_play if paused else self._icon_pause)

    def _update_overview(self) -> None:
        """Header stat chips and map subtitle for whatever the map currently shows."""
        preview = self._preview_active and self._preview_result is not None
        vi: VolumeInfo | None = None
        files: list[FileEntry] = []
        if preview and self._preview_result is not None:
            vi = self._preview_result.volume_info
            files = self._preview_result.files
        elif self._backend is not None and self._backend.volume_info is not None and self._grid is not None:
            vi = self._backend.volume_info
            files = self._backend.files

        if vi is None:
            for chip in (self._cap_chip, self._files_chip, self._frag_chip, self._prob_chip):
                chip.set_value("—")
            self._cap_chip.set_fraction(None)
            if self._active_job != "scan":
                self._map_sub.setText("Tarama bekleniyor")
            return

        used = max(0, vi.total_bytes - vi.free_bytes)
        frac = used / vi.total_bytes if vi.total_bytes > 0 else 0.0
        self._cap_chip.set_value(
            f"{format_bytes(used)} / {format_bytes(vi.total_bytes)}",
            tooltip=f"Dolu: {format_bytes(used)} (%{frac * 100:.1f})\nBoş: {format_bytes(vi.free_bytes)}",
        )
        self._cap_chip.set_fraction(frac)

        n_files = len(files)
        frag, frag_total = _count_fragmented(files)
        self._files_chip.set_value(f"{n_files:,}")
        frag_tip = f"Birleştirilebilir parçalı dosya: {frag:,} (%{frag / max(1, n_files) * 100:.1f})"
        if frag_total > frag:
            frag_tip += f"\nKilitli / sistem / çöp kutusu dahil tümü: {frag_total:,}"
        if preview:
            frag_tip += "\nÖnizlemedeki tahmini bitiş durumu"
        self._frag_chip.set_value(f"{frag:,}", tone="warning" if frag else None, tooltip=frag_tip)
        probs = len(self._combined_problems())
        self._prob_chip.set_value(f"{probs:,}", tone="danger" if probs else None)

        kind = "SSD" if vi.is_ssd else "HDD"
        parts = [
            f"{vi.drive_letter} {vi.label}".strip(),
            f"{vi.filesystem} {kind}",
            f"{format_bytes(vi.bytes_per_cluster)} küme",
        ]
        grid = self._active_grid()
        if grid is not None:
            parts.append(
                f"{grid.rows}×{grid.cols} hücre · 1 hücre ≈ "
                f"{format_bytes(grid.clusters_per_cell * vi.bytes_per_cluster)}"
            )
        if preview:
            parts.insert(0, "ÖNİZLEME")
        self._map_sub.setText("  ·  ".join(parts))

    def _populate_drives(self) -> None:
        self._drive_combo.clear()
        self._drive_combo.addItem(
            "SIM: Simülasyon HDD (güvenli demo)",
            DriveSummary(
                drive_letter="SIM:",
                label="Simülasyon HDD",
                filesystem="NTFS",
                total_bytes=262_144 * 65_536,
                free_bytes=0,
                is_ssd=False,
                is_simulated=True,
            ),
        )
        try:
            real_drives = win32_api.list_real_drives()
        except Exception:
            real_drives = []
        if not win32_api.IS_WINDOWS:
            real_drives += list_linux_drives()

        model = self._drive_combo.model()
        assert isinstance(model, QStandardItemModel)
        for d in real_drives:
            text = (
                f"{d.drive_letter} {d.label} ({d.filesystem} · {d.kind_label} · "
                f"{format_bytes(d.free_bytes)} boş / {format_bytes(d.total_bytes)})"
            )
            if d.unsupported_reason:
                text += f" — {d.unsupported_reason}"
            elif d.is_linux:
                text += " — yalnızca görüntüleme"
            elif not d.is_supported:
                text += " — NTFS değil, desteklenmiyor"
            self._drive_combo.addItem(text, d)
            if not d.is_supported:
                model.item(self._drive_combo.count() - 1).setEnabled(False)

        if not win32_api.IS_WINDOWS and not any(d.is_linux for d in real_drives):
            self._drive_combo.addItem("Bağlı ext4/XFS/btrfs sürücü yok (Linux'ta bunlar görüntülenir)", None)
            model.item(self._drive_combo.count() - 1).setEnabled(False)

        # The closed combo may elide long names; the popup always shows them in full
        fm = self._drive_combo.fontMetrics()
        widest = max(
            (fm.horizontalAdvance(self._drive_combo.itemText(i)) for i in range(self._drive_combo.count())),
            default=0,
        )
        self._drive_combo.view().setMinimumWidth(widest + 48)

    def _update_admin_badge(self) -> None:
        if not win32_api.IS_WINDOWS:
            self._admin_badge.setText("Linux · yalnızca görüntüleme")
            self._admin_badge.setStyleSheet(
                f"background-color: #2b1d0e; color: {WARNING}; border: 1px solid {WARNING}; "
                f"border-radius: 4px; padding: 3px 8px; font-size: 11px; font-weight: 600;"
            )
            self._admin_badge.setVisible(True)
            self._elevate_btn.setVisible(False)
            return
        admin = win32_api.is_admin()
        if admin:
            self._admin_badge.setText("●  Yönetici")
            self._admin_badge.setToolTip("Yönetici yetkisi aktif: gerçek NTFS sürücüleri taranabilir")
            self._admin_badge.setStyleSheet(
                f"background-color: {SUCCESS_SOFT}; color: {SUCCESS}; border: 1px solid #14532d; "
                f"border-radius: 11px; padding: 3px 10px; font-size: 11px; font-weight: 600;"
            )
        self._admin_badge.setVisible(admin)
        self._elevate_btn.setVisible(not admin)

    def _relaunch_as_admin(self) -> None:
        if self._is_busy():
            self.statusBar().showMessage("Önce süren işlemi bitirin veya durdurun.", 5000)
            return
        if getattr(sys, "frozen", False):
            exe, params = sys.executable, subprocess.list2cmdline(sys.argv[1:])
        else:
            exe, params = sys.executable, "-m clustermap"
        try:
            launched = win32_api.relaunch_elevated(exe, params, os.getcwd())
        except OSError as exc:
            QMessageBox.warning(self, "Yetki Yükseltme Hatası", str(exc))
            return
        if launched:
            # The elevated instance takes over; never leave two windows on the same disk
            self.close()
        else:
            self._log("Yönetici olarak yeniden başlatma iptal edildi veya başlatılamadı.")

    def _log(self, msg: str) -> None:
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        self._bottom_tabs.append_log(f"[{ts}] {msg}")
        get_session_logger().info("UI", msg)

    def _on_readonly_toggled(self, enabled: bool) -> None:
        self._readonly_btn.setText("Salt Okunur: Açık" if enabled else "Salt Okunur: Kapalı")
        if enabled:
            self._log("Salt okunur mod açıldı: gerçek sürücülerde değişiklik yapılmayacak.")
        else:
            self._log("Salt okunur mod kapatıldı: gerçek sürücülerde her taşıma öncesi onay istenecek.")

    def _write_allowed(self, action: str, confirm: bool = True) -> bool:
        """Gate every operation that changes the disk.

        Simulated volumes are always allowed. On a real volume the read-only
        switch must be off, and (unless `confirm` is False because the caller
        asks its own question) the user confirms the action, with an explicit
        warning when the disk is an SSD or its type could not be determined.
        """
        if self._backend is None or self._backend.volume_info is None:
            return False
        vi = self._backend.volume_info
        if vi.is_simulated:
            return True
        if vi.is_read_only:
            QMessageBox.information(self, "Yalnızca Görüntüleme", f"{action}: yapılamaz.\n\n{READ_ONLY_REASON}")
            self._log(f"Engellendi (yalnızca görüntüleme): {action}")
            return False
        if self._readonly_btn.isChecked():
            QMessageBox.information(
                self,
                "Salt Okunur Mod",
                f"{action} diske yazma gerektirir ve salt okunur mod açık.\n\n"
                "Değişiklik yapmak için araç çubuğundaki 'Salt Okunur' düğmesini kapatın.",
            )
            self._log(f"Engellendi (salt okunur): {action}")
            return False
        if not confirm:
            return True

        lines = [f"{vi.drive_letter} sürücüsünde şu işlem yapılacak: {action}.", ""]
        if vi.is_ssd is True:
            lines += [
                "UYARI: Bu sürücü bir SSD. SSD'lerde dosya konumu okuma hızını etkilemez; "
                "birleştirme ve yerleştirme hız kazandırmaz, yalnızca gereksiz yazma "
                "yaparak diskin ömrünü tüketir.",
                "",
            ]
        elif vi.is_ssd is None:
            lines += [
                "UYARI: Bu sürücünün türü (SSD/HDD) belirlenemedi (USB kutusu veya RAID "
                "sürücüsü olabilir). SSD ise bu işlem fayda sağlamaz, yalnızca yazma yükü getirir.",
                "",
            ]
        lines.append("Dosyalar Windows'un FSCTL_MOVE_FILE çağrısıyla taşınır. Devam edilsin mi?")
        reply = QMessageBox.warning(
            self,
            "Diske Yazma Onayı",
            "\n".join(lines),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            self._log(f"İptal edildi: {action}")
            return False
        return True

    def _make_backend(self, summary: DriveSummary) -> DiskBackend:
        if summary.is_simulated:
            return SimulatedHddBackend(summary.drive_letter)
        if summary.is_linux:
            return LinuxReadOnlyBackend(summary.drive_letter)
        return WindowsNtfsBackend(summary.drive_letter)

    # ------------------------------------------------------------------ job state

    def _job_workers(self) -> list[QThread]:
        return [
            w
            for w in (
                self._scan_worker,
                self._place_worker,
                self._defrag_worker,
                self._sliding_worker,
                self._preview_worker,
                self._measure_worker,
            )
            if w is not None
        ]

    def _all_threads(self) -> list[QThread]:
        threads = self._job_workers() + list(self._retired_workers)
        if self._watcher_worker is not None:
            threads.append(self._watcher_worker)
        return threads

    def _is_busy(self) -> bool:
        """True while any job owns the backend (only one job may touch the disk at a time)."""
        return self._active_job is not None or any(w.isRunning() for w in self._job_workers())

    def _refuse_busy(self) -> None:
        self.statusBar().showMessage(
            "Başka bir işlem sürüyor; bitmesini bekleyin veya 'Durdur'a basın.", 5000
        )

    def _begin_job(self, job: str) -> bool:
        if self._close_pending:
            return False
        if self._is_busy():
            self._refuse_busy()
            return False
        if job != "measure" and self._watcher_worker is not None:
            # The watcher polls (and in SIM mode mutates) the same backend
            self._stop_live_watcher(refresh=(job != "scan"))
        self._active_job = job
        self._update_controls()
        return True

    def _end_job(self) -> None:
        self._active_job = None
        self._update_controls()
        self._maybe_finish_close()

    def _track_thread(self, thread: QThread) -> None:
        thread.finished.connect(self._on_thread_finished)

    def _on_thread_finished(self) -> None:
        self._retired_workers = [w for w in self._retired_workers if w.isRunning()]
        self._update_controls()
        self._maybe_finish_close()

    def _maybe_finish_close(self) -> None:
        if (
            self._close_pending
            and not self._closed
            and not any(t.isRunning() for t in self._all_threads())
        ):
            QTimer.singleShot(0, self.close)

    def _update_controls(self) -> None:
        """Single place that derives every control's enabled state from the job state."""
        busy = self._is_busy()
        job = self._active_job
        has_vol = self._backend is not None and self._backend.volume_info is not None
        ready = has_vol and self._scan_complete and not busy and not self._close_pending
        vi = self._backend.volume_info if self._backend is not None else None
        read_only = vi is not None and vi.is_read_only
        writable = ready and not read_only

        self._drive_combo.setEnabled(not busy)
        self._scan_btn.setEnabled(not busy and not self._close_pending)
        self._defrag_btn.setEnabled(writable)
        self._preview_btn.setEnabled(ready)
        self._defrag_mode_combo.setEnabled(not busy)
        self._cols_combo.setEnabled(not busy)
        pausable = job in ("defrag", "sliding")
        self._pause_btn.setEnabled(pausable)
        if not pausable:
            self._set_pause_state(False)
        # Guide the user: "Diski Tara" is the primary action until a scan completed
        self._set_primary(self._scan_btn, not self._scan_complete)
        self._set_primary(self._defrag_btn, self._scan_complete and not read_only)
        self._stop_btn.setEnabled(job in ("scan", "defrag", "sliding", "place", "preview"))
        self._watch_btn.setEnabled(ready or self._watch_btn.isChecked())
        self._recycle_btn.setEnabled(writable)
        self._elevate_btn.setEnabled(not busy)
        self._bottom_tabs.set_actions_enabled(writable)
        self._map_widget.set_drop_enabled(writable)

    def _confirm_disk_write(self, description: str, bulk: bool) -> bool:
        """Ask before writing to a real disk: always on SSDs, and for bulk jobs on HDDs."""
        vi = self._backend.volume_info if self._backend is not None else None
        if vi is None:
            return False
        if vi.is_simulated:
            return True
        yes, no = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No
        if vi.is_ssd:
            reply = QMessageBox.warning(
                self,
                "SSD Algılandı",
                f"{vi.drive_letter} bir SSD olarak algılandı.\n\n"
                "SSD'lerde dosyanın fiziksel konumu okuma hızını etkilemez: birleştirme veya "
                "yerleştirme hız kazandırmaz, yalnızca gereksiz yazma yaparak SSD ömrünü tüketir.\n\n"
                f"{description}\n\nYine de devam edilsin mi?",
                yes | no,
                no,
            )
            return reply == yes
        if bulk:
            reply = QMessageBox.question(
                self,
                "Diske Yazma Onayı",
                f"{description}\n\n{vi.drive_letter} üzerindeki dosyaların fiziksel konumları "
                "değiştirilecek. İşlem 'Durdur' ile güvenle kesilebilir, ancak büyük disklerde "
                "saatler sürebilir.\n\nDevam edilsin mi?",
                yes | no,
                no,
            )
            return reply == yes
        return True

    def _add_problems(self, errors: list[ProblematicFile]) -> None:
        for e in errors:
            self._problematic_all[(e.path, e.reason_code)] = e

    def _combined_problems(self) -> list[ProblematicFile]:
        merged: dict[tuple[str, str], ProblematicFile] = {}
        if self._backend is not None:
            for e in self._backend.problematic_files:
                merged[(e.path, e.reason_code)] = e
        merged.update(self._problematic_all)
        return list(merged.values())

    def _log_errors(self, errors: list[ProblematicFile], limit: int = 50) -> None:
        for err in errors[:limit]:
            self._log(f"UYARI [{err.reason_code}]: {err.path} -> {err.reason_detail}")
        if len(errors) > limit:
            self._log(f"... ve {len(errors) - limit:,} uyarı daha (Sorunlu & Kilitli sekmesine bakın).")

    # ------------------------------------------------------------------ scan

    def _reset_scan_state(self) -> None:
        """Forget everything from the previous scan (map, tables, legend, placements)."""
        self._grid = None
        self._scan_complete = False
        self._problematic_all.clear()
        self._last_placed_estimate = None
        self._last_placed_files = []
        self._preview_result = None
        self._preview_grid = None
        self._speed_panel.update_estimate(None)
        self._map_widget.clear_grid()
        self._bottom_tabs.clear_all()
        self._legend_panel.update_groups([], 0)
        self._update_overview()
        self._recycle_btn.setToolTip("Seçili sürücüdeki Windows Geri Dönüşüm Kutusunu ($RECYCLE.BIN) boşaltır")

    def start_scan(self) -> None:
        if self._close_pending:
            return
        if self._is_busy():
            self._refuse_busy()
            return

        summary = self._drive_combo.currentData()
        if not isinstance(summary, DriveSummary):
            return

        if not summary.is_supported:
            QMessageBox.warning(
                self,
                "Desteklenmeyen Dosya Sistemi",
                f"{summary.drive_letter} sürücüsü taranamıyor ({summary.unsupported_reason or summary.filesystem}). "
                "ClusterMap Windows'ta NTFS, Linux'ta tek aygıtlı ext4, XFS ve btrfs sürücüleri tarayabilir.",
            )
            return

        if not summary.is_simulated and not summary.is_linux and not win32_api.is_admin():
            QMessageBox.warning(
                self,
                "Yönetici Yetkisi Gerekli",
                f"{summary.drive_letter} sürücüsünün NTFS bitmap ve sektör haritasını okumak için "
                "uygulamayı 'Yönetici Olarak Başlat' ile açmalısınız.\n\n"
                "Yetkisiz test için 'SIM: Simülasyon HDD' seçeneğini kullanabilirsiniz.",
            )
            return

        self._exit_preview_view(clear_cache=True)
        if not self._begin_job("scan"):
            return

        if self._backend is not None:
            self._backend.close()
        self._backend = self._make_backend(summary)
        self._reset_scan_state()
        self._update_controls()
        self._map_sub.setText(f"{summary.drive_letter} taranıyor…")
        self._map_widget.set_empty_message(
            f"{summary.drive_letter} taranıyor…",
            "Harita, sürücünün küme bitmap'i okununca burada belirecek.",
        )

        self._progress_bar.setVisible(True)
        self._progress_bar.setRange(0, 0)  # indeterminate until total known
        self._status_lbl.setText(f"{summary.drive_letter} taranıyor...")
        self._log(f"Tarama başlatıldı: {summary.drive_letter} ({summary.label})")

        self._scan_worker = ScanWorker(self._backend)
        self._scan_worker.progress.connect(self._on_scan_progress)
        self._scan_worker.finished_scan.connect(self._on_scan_finished)
        self._scan_worker.failed.connect(self._on_worker_failed)
        self._track_thread(self._scan_worker)
        self._scan_worker.start()

    def _on_scan_progress(
        self, cur: int, total: int, path: str, vinfo: VolumeInfo | None, bm_bytes: bytes | None
    ) -> None:
        if vinfo is not None and self._grid is None:
            cols = int(self._cols_combo.currentData() or 128)
            self._grid = DiskMapGrid(total_clusters=vinfo.total_clusters, cols=cols)
        if vinfo is not None and self._grid is not None and bm_bytes:
            self._grid.update_from_bitmap(bm_bytes)
            self._map_widget.set_grid_data(self._grid, vinfo, self._backend.files if self._backend else [])

        if total > 0:
            self._progress_bar.setRange(0, total)
            self._progress_bar.setValue(cur)
        self._telemetry_lbl.setText(f"{cur:,} dosya")
        self._status_lbl.setText(f"Taranıyor: {path}")

    def _on_scan_finished(self, vinfo: VolumeInfo, cancelled: bool = False) -> None:
        if self._backend is None:
            self._end_job()
            return
        cols = int(self._cols_combo.currentData() or 128)
        self._grid = DiskMapGrid(total_clusters=vinfo.total_clusters, cols=cols)
        # An interrupted scan has an incomplete file list: unknown files would look like free
        # space or unmapped obstacles, so every disk-writing action stays disabled.
        self._scan_complete = not cancelled
        self._refresh_full_projection(vinfo)
        self._progress_bar.setVisible(False)
        self._end_job()

        rb_files = [f for f in self._backend.files if is_recycle_bin_path(f.path)]
        rb_bytes = sum(f.size_bytes for f in rb_files)
        self._recycle_btn.setToolTip(
            f"Geri Dönüşüm Kutusu ($RECYCLE.BIN): {len(rb_files):,} dosya ({format_bytes(rb_bytes)})"
        )

        frag_count, _ = _count_fragmented(self._backend.files)
        if cancelled:
            self._status_lbl.setText(
                f"Tarama iptal edildi (eksik veri): {len(self._backend.files):,} dosya okundu · "
                "taşıma işlemleri kapalı, lütfen yeniden tarayın."
            )
            self._telemetry_lbl.setText("")
            self._log(f"Tarama iptal edildi: {len(self._backend.files):,} dosya (eksik liste).")
            return

        self._status_lbl.setText(
            f"Tarama tamamlandı: {vinfo.drive_letter} · {len(self._backend.files):,} dosya · "
            f"{frag_count:,} parçalı · {len(self._backend.problematic_files):,} sorunlu/kilitli"
        )
        self._telemetry_lbl.setText(
            f"Boş: {format_bytes(vinfo.free_bytes)} / {format_bytes(vinfo.total_bytes)}"
        )
        self._log(
            f"Tarama tamamlandı: {len(self._backend.files)} dosya, {frag_count} parçalı, "
            f"{len(self._backend.problematic_files)} sorunlu."
        )
        if isinstance(self._backend, LinuxReadOnlyBackend):
            lb = self._backend
            self._log(
                f"Yalnızca görüntüleme: haritada okunabilen dosyalar var. Haritanın kapsamadığı kullanılan "
                f"alan (meta veri, okunamayan dosyalar) ~{format_bytes(lb.unmapped_used_bytes)}; boş görünür."
            )
            if vinfo.filesystem == "btrfs":
                self._log(
                    f"btrfs: paylaşılan bloklar (anlık görüntü/reflink) {format_bytes(lb.shared_bytes)} · "
                    f"sıkıştırılmış dosya {lb.compressed_files:,} (boyutları haritada yaklaşık) · "
                    f"atlanan bağlı olmayan iç subvolume/anlık görüntü {len(lb.skipped_subvolumes):,}"
                )
        slog = get_session_logger()
        slog.log_scan_summary(vinfo, self._backend.files, self._backend.problematic_files)
        slog.log_layout_summary("POST_SCAN", self._backend.files, vinfo.total_clusters)

    def _refresh_full_projection(
        self, vinfo: VolumeInfo | None = None, bitmap_bytes: bytes | None = None
    ) -> bool:
        if self._backend is None or self._grid is None:
            return False
        vi = vinfo or self._backend.volume_info
        if vi is None:
            return False
        if bitmap_bytes is None:
            try:
                bitmap_bytes = self._backend.get_bitmap_bytes()
            except OSError as exc:
                self._log(f"Bitmap okunamadı, harita güncellenemedi: {exc}")
                return False
        self._grid.update_from_bitmap(bitmap_bytes)
        self._grid.project_files(self._backend.files)
        self._map_widget.set_grid_data(self._grid, vi, self._backend.files)
        self._legend_panel.update_groups(self._backend.files, vi.free_bytes)
        self._bottom_tabs.set_files(self._backend.files)
        self._bottom_tabs.set_problematic_files(self._combined_problems())
        self._update_overview()
        return True

    def _on_cols_changed(self) -> None:
        if self._grid is None or self._backend is None or self._backend.volume_info is None:
            return
        if self._is_busy():
            return
        self._exit_preview_view(clear_cache=True)
        cols = int(self._cols_combo.currentData() or 128)
        self._grid.reconfigure(self._backend.volume_info.total_clusters, cols)
        self._refresh_full_projection()

    def _on_rpm_changed(self, rpm: int) -> None:
        self._speed_model = HddSpeedModel(rpm=rpm)
        self._map_widget.set_speed_model(self._speed_model)
        self._speed_panel.set_base_curve(self._speed_model.speed_curve_points(40))
        if self._last_placed_estimate is not None and self._last_placed_files and self._backend and self._backend.volume_info:
            vi = self._backend.volume_info
            est = self._speed_model.estimate_placement(
                label=self._last_placed_estimate.label,
                files=self._last_placed_files,
                target_lcn=self._last_placed_estimate.target_lcn,
                target_row=self._last_placed_estimate.target_row,
                target_col=self._last_placed_estimate.target_col,
                total_clusters=vi.total_clusters,
                bytes_per_cluster=vi.bytes_per_cluster,
                is_preview=False,
                measured_mb_s=self._last_placed_estimate.measured_mb_s,
            )
            self._last_placed_estimate = est
            self._speed_panel.update_estimate(est)

    def _on_drag_preview(self, est: PlacementSpeedEstimate | None) -> None:
        if est is not None:
            self._speed_panel.update_estimate(est)
        else:
            self._speed_panel.update_estimate(self._last_placed_estimate)

    def _selected_move_mode(self) -> MoveMode:
        raw = self._mode_combo.currentData()
        if isinstance(raw, MoveMode):
            return raw
        try:
            return MoveMode(str(raw))
        except ValueError:
            return MoveMode.EVACUATE_AND_PLACE

    def _selected_defrag_mode(self) -> DefragMode:
        raw = self._defrag_mode_combo.currentData()
        if isinstance(raw, DefragMode):
            return raw
        try:
            return DefragMode(str(raw))
        except ValueError:
            return DefragMode.SMART_3PHASE

    # ------------------------------------------------------------------ drag & drop placement

    def _on_drop_requested(self, payload: dict, target_lcn: int, row: int, col: int) -> None:
        if self._backend is None or self._backend.volume_info is None or not self._scan_complete:
            return
        if self._is_busy():
            self._refuse_busy()
            return

        file_ids = set(payload.get("file_ids", []))
        files = [f for f in self._backend.files if f.file_id in file_ids]
        if not files:
            return

        label = str(payload.get("label", "Seçim"))
        if not self._write_allowed(f"'{label}' ({len(files)} dosya) satır {row}, sütun {col} konumuna taşınacak", confirm=False):
            return
        mode = self._selected_move_mode()
        if not self._confirm_disk_write(
            f"'{label}' ({len(files):,} dosya) Satır {row}, Sütun {col} konumuna taşınacak.",
            bulk=len(files) > 1,
        ):
            return
        self._exit_preview_view(clear_cache=True)
        if not self._begin_job("place"):
            return

        self._status_lbl.setText(f"Yerleştiriliyor: {label} -> Satır {row}, Sütun {col}...")
        self._progress_bar.setVisible(True)
        self._progress_bar.setRange(0, 0)

        self._place_worker = PlacementWorker(
            backend=self._backend,
            speed_model=self._speed_model,
            label=label,
            files_to_place=files,
            target_lcn=target_lcn,
            target_row=row,
            target_col=col,
            mode=mode,
        )
        self._place_worker.status_text.connect(lambda t: self._status_lbl.setText(t))
        self._place_worker.finished_place.connect(self._on_place_finished)
        self._place_worker.failed.connect(self._on_worker_failed)
        self._track_thread(self._place_worker)
        self._place_worker.start()

    def _on_place_finished(
        self, report: MoveOperationReport, bitmap_bytes: bytes | None = None
    ) -> None:
        self._progress_bar.setVisible(False)

        if report.errors:
            self._add_problems(report.errors)
            self._log_errors(report.errors)

        self._refresh_full_projection(bitmap_bytes=bitmap_bytes)

        if report.placed_files:
            self._last_placed_files = list(report.placed_files)
            self._map_widget.set_selected_files(report.placed_files)
        if report.speed_estimate is not None:
            self._last_placed_estimate = report.speed_estimate
            self._speed_panel.update_estimate(report.speed_estimate)

        self._status_lbl.setText(
            f"Yerleştirme tamamlandı: {len(report.placed_files)} dosya taşındı, "
            f"{len(report.evacuated_files)} dosya tahliye edildi ({report.elapsed_seconds:.2f} sn)."
        )
        self._log(
            f"Yerleştirme: {len(report.placed_files)} dosya -> Satır {report.actual_row}, "
            f"Sütun {report.actual_col} (LCN {report.actual_start_lcn:,}), "
            f"{len(report.evacuated_files)} tahliye."
        )
        self._end_job()

    # ------------------------------------------------------------------ read-speed measurement

    def _on_measure_requested(self) -> None:
        if self._backend is None or not self._last_placed_files:
            return
        if not self._begin_job("measure"):
            return
        target = max(self._last_placed_files, key=lambda f: f.size_bytes)
        self._status_lbl.setText(f"Gerçek okuma hızı ölçülüyor: {target.name}...")
        self._measure_worker = MeasureWorker(self._backend, target)
        self._measure_worker.finished_measure.connect(self._on_measure_finished)
        self._measure_worker.failed.connect(self._on_worker_failed)
        self._track_thread(self._measure_worker)
        self._measure_worker.start()

    def _on_measure_finished(self, target: FileEntry, mb_s: float | None) -> None:
        self._end_job()
        if self._last_placed_estimate is not None:
            self._last_placed_estimate.measured_mb_s = mb_s
        self._speed_panel.set_measured_speed(mb_s)
        if mb_s is not None:
            self._status_lbl.setText(f"Gerçek okuma testi ({target.name}): {mb_s:.1f} MB/s")
            self._log(f"Gerçek okuma testi ({target.name}): {mb_s:.1f} MB/s")
        else:
            self._status_lbl.setText(f"Gerçek okuma testi başarısız ({target.name})")
            self._log(f"Gerçek okuma testi başarısız ({target.name})")

    # ------------------------------------------------------------------ defrag / optimize

    def start_defrag(self, target_files: list[FileEntry] | None = None) -> None:
        if self._backend is None or self._backend.volume_info is None or not self._scan_complete:
            return
        if self._is_busy():
            self._refuse_busy()
            return

        if target_files is not None:
            mode = DefragMode.FRAGMENTED_ONLY
        else:
            mode = self._selected_defrag_mode()
        if mode == DefragMode.SMART_3PHASE:
            mode_name = "3 Fazlı Akıllı Optimizasyon"
        elif mode == DefragMode.ZONE_PACK_GROUPS:
            mode_name = "Grup & Bölge Optimizasyonu"
        else:
            mode_name = "Hızlı Parça Birleştirme"

        if target_files is not None:
            desc = f"{mode_name}: seçili {len(target_files):,} dosya birleştirilecek."
        else:
            desc = f"{mode_name}: tüm disk yeniden düzenlenecek."
        if not self._write_allowed(desc, confirm=False):
            return
        if not self._confirm_disk_write(desc, bulk=target_files is None or len(target_files) > 1):
            return

        self._exit_preview_view(clear_cache=True)
        if not self._begin_job("defrag"):
            return

        self._progress_bar.setVisible(True)
        self._progress_bar.setRange(0, 100)
        self._progress_bar.setValue(0)

        clusters_per_row = (
            self._grid.cols * self._grid.clusters_per_cell if self._grid is not None else 0
        )
        self._defrag_worker = DefragWorker(
            self._backend,
            target_files=target_files,
            mode=mode,
            clusters_per_row=clusters_per_row,
        )
        self._defrag_worker.progress.connect(self._on_defrag_progress)
        self._defrag_worker.finished_defrag.connect(self._on_defrag_finished)
        self._defrag_worker.failed.connect(self._on_worker_failed)
        self._track_thread(self._defrag_worker)
        self._defrag_worker.start()
        self._log(f"{mode_name} başlatıldı.")

    def _on_defrag_progress(self, p: DefragProgress) -> None:
        # Steps processed / total: bytes are a poor measure here (evacuations and slices move
        # data that is not part of the "to move" total)
        pct = int((p.processed_files / max(1, p.total_files)) * 100)
        self._progress_bar.setValue(max(0, min(100, pct)))

        state = "Duraklatıldı" if p.is_paused else (p.phase_label or "Birleştiriliyor")
        self._status_lbl.setText(f"{state}: {p.current_file}")
        self._telemetry_lbl.setText(
            f"{format_bytes(p.bytes_moved)} taşındı · {p.processed_files:,}/{p.total_files:,} · "
            f"{p.moved_files:,} dosya · {p.speed_mb_s:.1f} MB/s · Kalan: {format_duration(p.eta_seconds)}"
        )

        last_moved: FileEntry | None = p.moved_file
        if self._grid is not None:
            if p.moved_batch:
                for moved_f, old_exts, new_exts in p.moved_batch:
                    self._grid.update_moved_file(moved_f, old_exts, new_exts)
                last_moved = p.moved_batch[-1][0]
            elif p.moved_file is not None and p.old_extents:
                self._grid.update_moved_file(p.moved_file, p.old_extents)

        now = time.monotonic()
        if now - self._last_map_repaint_ts >= 0.25 or p.processed_files == p.total_files:
            self._last_map_repaint_ts = now
            self._map_widget.rebuild_image()

        self._map_widget.set_active_transfer(
            p.source_lcn if p.source_lcn >= 0 else None,
            p.target_lcn if p.target_lcn >= 0 else None,
            label=ntpath.basename(p.current_file) if p.current_file else "",
            cluster_count=last_moved.cluster_count if last_moved is not None else 0,
            speed_mb_s=p.speed_mb_s,
        )

    def _on_defrag_finished(
        self, moved: int, errors: list[ProblematicFile], bitmap_bytes: bytes | None = None
    ) -> None:
        self._map_widget.set_active_transfer(None, None)
        self._progress_bar.setVisible(False)

        if errors:
            self._add_problems(errors)
        self._refresh_full_projection(bitmap_bytes=bitmap_bytes)
        self._end_job()

        self._status_lbl.setText(
            f"Optimizasyon bitti: {moved:,} dosya taşındı, {len(errors):,} sorunlu kayıt."
        )
        self._telemetry_lbl.setText("")
        self._log(f"Optimizasyon bitti: {moved} dosya taşındı, {len(errors)} sorunlu kayıt.")
        if errors:
            breakdown = ", ".join(
                f"{code}={cnt}" for code, cnt in Counter(e.reason_code for e in errors).most_common(6)
            )
            self._log(f"Hata dökümü: {breakdown}")

        if any(win32_api.is_drive_disconnect_error(e.win32_error) for e in errors):
            QMessageBox.warning(
                self,
                "Sürücü Bağlantısı Kesildi",
                "İşlem sırasında sürücü 'Sürücü hazır değil / bağlantı kesildi' hatası verdi ve güvenlik için durduruldu.\n\n"
                "SATA/USB kablo bağlantısını ve disk sağlığını (SMART) kontrol ettikten sonra diski yeniden tarayabilirsiniz.",
            )

    def toggle_pause_defrag(self) -> None:
        if self._sliding_worker and self._sliding_worker.isRunning():
            if self._sliding_worker.pause_event.is_set():
                self._sliding_worker.resume()
                self._set_pause_state(False)
            else:
                self._sliding_worker.pause()
                self._set_pause_state(True)
            return
        if not self._defrag_worker or not self._defrag_worker.isRunning():
            return
        if self._defrag_worker.pause_event.is_set():
            self._defrag_worker.resume()
            self._set_pause_state(False)
        else:
            self._defrag_worker.pause()
            self._set_pause_state(True)

    # ------------------------------------------------------------------ live watcher

    def toggle_live_watcher(self, enabled: bool) -> None:
        if enabled:
            if (
                self._backend is None
                or self._backend.volume_info is None
                or not self._scan_complete
                or self._is_busy()
            ):
                self._watch_btn.blockSignals(True)
                self._watch_btn.setChecked(False)
                self._watch_btn.blockSignals(False)
                return
            self._exit_preview_view(clear_cache=True)
            self._watcher_worker = LiveWatcherWorker(self._backend, poll_interval_s=1.2)
            self._watcher_worker.bitmap_changed.connect(self._on_watcher_bitmap_changed)
            self._watcher_worker.status_error.connect(lambda err: self._log(f"İzleyici Hatası: {err}"))
            self._track_thread(self._watcher_worker)
            self._watcher_worker.start()
            self._watcher_timer.start()
            self._status_lbl.setText("Canlı Windows Defrag İzleyici aktif...")
            self._log("Canlı bitmap izleyici başlatıldı.")
        else:
            self._stop_live_watcher()
            self._status_lbl.setText("Canlı izleyici durduruldu.")
        self._update_controls()

    def _stop_live_watcher(self, refresh: bool = True) -> None:
        self._watcher_timer.stop()
        worker = self._watcher_worker
        self._watcher_worker = None
        if worker is not None:
            worker.stop()
            if not worker.wait(3000):
                # Never drop the last reference to a running QThread (that crashes Qt)
                self._retired_workers.append(worker)
        if self._watch_btn.isChecked():
            self._watch_btn.blockSignals(True)
            self._watch_btn.setChecked(False)
            self._watch_btn.blockSignals(False)
        if refresh and worker is not None:
            # Files may have moved meanwhile (external defrag / SIM ticks): re-project them
            self._refresh_full_projection()

    def _on_watcher_bitmap_changed(
        self,
        raw_bm: bytes,
        added: np.ndarray,
        freed: np.ndarray,
        total_added: int,
        total_freed: int,
        mb_s: float,
    ) -> None:
        if self._grid is None or self._backend is None:
            return
        self._grid.update_from_bitmap(raw_bm)
        self._map_widget.push_watcher_pulse(added, freed)
        self._telemetry_lbl.setText(
            f"Canlı Değişim: +{total_added:,} / -{total_freed:,} cluster ({mb_s:.1f} MB/s)"
        )

    def _on_watcher_fade_tick(self) -> None:
        self._map_widget.tick_watcher_fade()

    def _active_grid(self) -> DiskMapGrid | None:
        if self._preview_active and self._preview_grid is not None:
            return self._preview_grid
        return self._grid

    def _active_files(self) -> list[FileEntry]:
        if self._preview_active and self._preview_result is not None:
            return self._preview_result.files
        return self._backend.files if self._backend is not None else []

    def _on_map_cell_clicked(self, row: int, col: int, lcn_start: int) -> None:
        grid = self._active_grid()
        if grid is None:
            return
        lcn_s, lcn_e = grid.row_col_to_lcn_range(row, col)
        files = grid.files_at_row_col(row, col)
        self._bottom_tabs.inspect_cell(row, col, lcn_s, lcn_e, files)
        self._map_widget.set_selected_files(files)

    def _on_table_files_selected(self, file_ids: list[int]) -> None:
        files = self._active_files()
        if not files:
            return
        id_set = set(file_ids)
        sel = [f for f in files if f.file_id in id_set]
        self._map_widget.set_selected_files(sel)

    # ------------------------------------------------------------------ preview

    def _on_defrag_mode_changed(self) -> None:
        self._preview_result = None
        self._preview_grid = None
        if self._preview_active:
            self._start_preview_computation()

    def _on_preview_btn_clicked(self, checked: bool) -> None:
        if not checked:
            self._exit_preview_view(clear_cache=False)
            return
        if self._backend is None or self._backend.volume_info is None or self._grid is None:
            self._preview_btn.setChecked(False)
            return
        mode = self._selected_defrag_mode()
        cols = int(self._cols_combo.currentData() or 128)
        if (
            self._preview_result is not None
            and self._preview_grid is not None
            and self._preview_result.mode == mode
            and self._preview_result.cols == cols
        ):
            self._enter_preview_view(self._preview_result, self._preview_grid)
            return
        self._start_preview_computation()

    def _start_preview_computation(self) -> None:
        if (
            self._backend is None
            or self._backend.volume_info is None
            or self._grid is None
            or not self._scan_complete
        ):
            self._preview_btn.setChecked(False)
            return
        if not self._begin_job("preview"):
            self._preview_btn.setChecked(False)
            return

        mode = self._selected_defrag_mode()
        cols = int(self._cols_combo.currentData() or 128)
        clusters_per_row = self._grid.cols * self._grid.clusters_per_cell
        vinfo = self._backend.volume_info
        try:
            bm = self._backend.get_bitmap_bytes()
        except OSError as exc:
            self._preview_btn.setChecked(False)
            self._end_job()
            self._log(f"Önizleme başlatılamadı, bitmap okunamadı: {exc}")
            return

        self._progress_bar.setVisible(True)
        self._progress_bar.setRange(0, 100)
        self._progress_bar.setValue(0)
        self._status_lbl.setText(
            f"[ÖNİZLEME · Diske yazılmıyor] Hesaplanıyor ({self._defrag_mode_combo.currentText()})..."
        )
        self._telemetry_lbl.setText("Salt okunur RAM simülasyonu")
        self._log(f"Önizleme hesaplaması başlatıldı: {self._defrag_mode_combo.currentText()}")

        self._preview_worker = PreviewWorker(
            source_vinfo=vinfo,
            source_files=self._backend.files,
            source_bitmap_bytes=bm,
            mode=mode,
            cols=cols,
            clusters_per_row=clusters_per_row,
            enforce_mft_zone=True,
        )
        self._preview_worker.progress.connect(self._on_preview_progress)
        self._preview_worker.finished_preview.connect(self._on_preview_finished)
        self._preview_worker.failed.connect(self._on_worker_failed)
        self._track_thread(self._preview_worker)
        self._preview_worker.start()

    def _on_preview_progress(self, pct: int, msg: str) -> None:
        self._progress_bar.setValue(max(0, min(100, pct)))
        self._status_lbl.setText(msg)

    def _on_preview_finished(
        self, result: OptimizationPreviewResult, preview_grid: DiskMapGrid | None
    ) -> None:
        self._progress_bar.setVisible(False)
        self._end_job()

        if result.cancelled or preview_grid is None:
            self._preview_btn.setChecked(False)
            self._preview_active = False
            self._status_lbl.setText("Önizleme hesaplaması iptal edildi.")
            self._telemetry_lbl.setText("")
            self._log("Önizleme hesaplaması iptal edildi.")
            return

        self._preview_result = result
        self._preview_grid = preview_grid
        self._enter_preview_view(result, preview_grid)
        self._log(
            f"Önizleme hazır: {result.moved_operations:,} dosya taşınır, "
            f"parçalı {result.fragmented_before:,} -> {result.fragmented_after:,} "
            f"({result.elapsed_seconds:.2f} sn)"
        )

    def _enter_preview_view(
        self, result: OptimizationPreviewResult, preview_grid: DiskMapGrid
    ) -> None:
        self._preview_active = True
        self._preview_btn.setChecked(True)
        self._preview_btn.setText("Gerçek Harita")
        banner = (
            f"ÖNİZLEME ({self._defrag_mode_combo.currentText()}) · "
            f"Parçalı: {result.fragmented_before:,} -> {result.fragmented_after:,} · DİSK DEĞİŞTİRİLMEDİ"
        )
        self._map_widget.set_grid_data(preview_grid, result.volume_info, result.files)
        self._map_widget.set_preview_mode(True, banner)
        self._legend_panel.update_groups(result.files, result.volume_info.free_bytes)
        self._bottom_tabs.set_files(result.files)
        self._status_lbl.setText(
            f"Önizleme Modu (Salt Okunur): {result.moved_operations:,} dosya taşınır · "
            f"Parçalı: {result.fragmented_before:,} -> {result.fragmented_after:,}"
        )
        self._telemetry_lbl.setText(
            f"Hesaplama: {result.elapsed_seconds:.2f} sn · Hata/Engel: {result.error_count:,}"
        )
        self._update_overview()

    def _exit_preview_view(self, clear_cache: bool = False) -> None:
        was_active = self._preview_active
        self._preview_active = False
        self._preview_btn.setChecked(False)
        self._preview_btn.setText("Önizleme")
        self._map_widget.set_preview_mode(False)
        if clear_cache:
            self._preview_result = None
            self._preview_grid = None
        if was_active and self._backend is not None and self._backend.volume_info is not None and self._grid is not None:
            vi = self._backend.volume_info
            self._map_widget.set_grid_data(self._grid, vi, self._backend.files)
            self._legend_panel.update_groups(self._backend.files, vi.free_bytes)
            self._bottom_tabs.set_files(self._backend.files)
            frag_count, _ = _count_fragmented(self._backend.files)
            self._status_lbl.setText(
                f"Gerçek disk haritasına dönüldü: {vi.drive_letter} · "
                f"{len(self._backend.files):,} dosya · {frag_count:,} parçalı"
            )
            self._telemetry_lbl.setText(
                f"Boş: {format_bytes(vi.free_bytes)} / {format_bytes(vi.total_bytes)}"
            )
        if was_active:
            self._update_overview()

    # ------------------------------------------------------------------ table actions

    def _on_defrag_selected(self, file_ids: list[int]) -> None:
        if self._backend is None:
            return
        id_set = set(file_ids)
        sel = [f for f in self._backend.files if f.file_id in id_set]
        if sel:
            self.start_defrag(sel)

    def _on_pack_set_requested(self, file_ids: list[int]) -> None:
        if self._backend is None:
            return
        id_set = set(file_ids)
        sel = [f for f in self._backend.files if f.file_id in id_set]
        if sel:
            self.start_sliding_placement(f"Seçili Set ({len(sel)} dosya)", sel)

    def _on_pack_folder_requested(self, folder: str) -> None:
        if self._backend is None:
            return
        norm_folder = folder.rstrip("\\").lower()
        files = [
            f
            for f in self._backend.files
            if ntpath.dirname(f.path).rstrip("\\").lower() == norm_folder
            and not is_recycle_bin_path(f.path)
        ]
        if files:
            folder_name = ntpath.basename(folder.rstrip("\\")) or folder
            self.start_sliding_placement(f"Klasör: {folder_name} ({len(files)} dosya)", files)

    def start_sliding_placement(
        self,
        label: str,
        files: list[FileEntry],
        target_lcn: int = 0,
        target_row: int = 0,
        target_col: int = 0,
    ) -> None:
        if self._backend is None or self._backend.volume_info is None or not self._scan_complete:
            return
        if self._is_busy():
            self._refuse_busy()
            return
        if not self._write_allowed(f"{label} bitişik olarak paketlenecek", confirm=False):
            return
        if not self._confirm_disk_write(
            f"{label}: dosyalar 64 MB dilimler halinde dış halkaya art arda dizilecek.", bulk=True
        ):
            return
        self._exit_preview_view(clear_cache=True)
        if not self._begin_job("sliding"):
            return

        self._progress_bar.setVisible(True)
        self._progress_bar.setRange(0, 100)
        self._progress_bar.setValue(0)
        self._status_lbl.setText(f"64 MB dilimli yerleştirme başlatılıyor: {label}...")

        self._sliding_worker = SlidingPlacementWorker(
            backend=self._backend,
            speed_model=self._speed_model,
            label=label,
            files_to_place=files,
            target_lcn=target_lcn,
            target_row=target_row,
            target_col=target_col,
        )
        self._sliding_worker.progress.connect(self._on_defrag_progress)
        self._sliding_worker.finished_place.connect(self._on_sliding_finished)
        self._sliding_worker.failed.connect(self._on_worker_failed)
        self._track_thread(self._sliding_worker)
        self._sliding_worker.start()
        self._log(f"64 MB kayar pencere yerleştirme başlatıldı: {label}")

    def _on_sliding_finished(
        self, report: MoveOperationReport, bitmap_bytes: bytes | None = None
    ) -> None:
        self._map_widget.set_active_transfer(None, None)
        self._on_place_finished(report, bitmap_bytes=bitmap_bytes)

    # ------------------------------------------------------------------ recycle bin

    def _on_empty_recycle_bin(self) -> None:
        if self._backend is None or self._backend.volume_info is None:
            return
        if self._is_busy():
            self._refuse_busy()
            return
        vi = self._backend.volume_info
        if not self._write_allowed("Geri Dönüşüm Kutusu kalıcı olarak boşaltılacak", confirm=False):
            return
        rb_files = [f for f in self._backend.files if is_recycle_bin_path(f.path)]
        rb_bytes = sum(f.size_bytes for f in rb_files)
        msg = (
            f"{vi.drive_letter} sürücüsündeki Geri Dönüşüm Kutusu ($RECYCLE.BIN) kalıcı olarak boşaltılsın mı?\n\n"
            f"Bulunan dosya: {len(rb_files):,}\n"
            f"Açılacak alan: ~{format_bytes(rb_bytes)}"
        )
        reply = QMessageBox.question(
            self,
            "Çöp Kutusunu Temizle",
            msg,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        self._exit_preview_view(clear_cache=True)
        if not self._begin_job("recycle"):
            return
        try:
            ok, detail = self._backend.empty_recycle_bin()
        finally:
            self._end_job()
        self._log(detail)
        if not ok:
            QMessageBox.warning(self, "Çöp Kutusu Temizlenemedi", detail)
            return

        self._status_lbl.setText(detail)
        if vi.is_simulated:
            self._refresh_full_projection()
            self._recycle_btn.setToolTip("Geri Dönüşüm Kutusu ($RECYCLE.BIN): 0 dosya (0 B)")
        else:
            self.start_scan()

    # ------------------------------------------------------------------ errors, stop, close

    def _on_worker_failed(self, err: str) -> None:
        failed_job = self._active_job
        self._progress_bar.setVisible(False)
        self._map_widget.set_active_transfer(None, None)
        if failed_job == "scan":
            self._scan_complete = False
            self._map_widget.set_empty_message()
        if failed_job == "preview":
            self._preview_btn.setChecked(False)
        self._end_job()
        if failed_job in ("place", "defrag", "sliding"):
            # Some files may already have moved before the failure
            self._refresh_full_projection()
        self._update_overview()
        self._status_lbl.setText(f"Hata: {err}")
        self._log(f"HATA: {err}")
        if not self._close_pending:
            QMessageBox.critical(self, "İşlem Hatası", err)

    def stop_active_jobs(self) -> None:
        """Request every job to stop; never blocks the UI waiting for the disk.

        Each worker finishes its current (atomic) move, emits its finished signal, and the
        normal completion path re-enables the controls.
        """
        requested = False
        for worker in (
            self._scan_worker,
            self._preview_worker,
            self._defrag_worker,
            self._sliding_worker,
            self._place_worker,
        ):
            if worker is not None and worker.isRunning():
                worker.cancel()
                requested = True
        if self._watcher_worker is not None:
            self._stop_live_watcher()
        self._stop_btn.setEnabled(False)
        if requested:
            self._status_lbl.setText("Durduruluyor... (süren taşıma tamamlanınca güvenle duracak)")

    def closeEvent(self, event) -> None:
        if self._closed:
            event.accept()
            return
        running = [t for t in self._all_threads() if t.isRunning()]
        if running:
            if self._close_pending:
                yes, no = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No
                reply = QMessageBox.question(
                    self,
                    "Kapatma Bekleniyor",
                    "Arka plan işlemleri hâlâ duruyor (süren taşıma bitince duracaklar).\n\n"
                    "Zorla çıkılsın mı? Süren tek taşıma Windows tarafından sonlandırılır; "
                    "uygulamanın günlüğü ve haritası yarım kalabilir.",
                    yes | no,
                    no,
                )
                if reply == yes:
                    get_session_logger().close()
                    os._exit(1)
                event.ignore()
                return
            # Closing the backend under a running worker would invalidate its volume handle
            # mid-move: stop everything first and close once the threads have finished.
            self._close_pending = True
            self.stop_active_jobs()
            self._update_controls()
            self._status_lbl.setText("Kapatılıyor: arka plan işlemlerinin güvenle durması bekleniyor...")
            event.ignore()
            return

        self._closed = True
        self._map_widget.set_active_transfer(None, None)
        self._map_widget._anim_timer.stop()
        self._watcher_timer.stop()
        if self._backend is not None:
            self._backend.close()
        get_session_logger().close()
        super().closeEvent(event)
