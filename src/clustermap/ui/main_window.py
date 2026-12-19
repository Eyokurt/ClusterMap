"""Main application window for ClusterMap."""

from __future__ import annotations

from collections import Counter
import datetime
import ntpath
import subprocess
import sys
import time

import numpy as np
from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSplitter,
    QToolBar,
    QVBoxLayout,
    QWidget,
)

from clustermap import win32_api
from clustermap.session_log import get_session_logger
from clustermap.defrag_engine import (
    DefragWorker,
    LiveWatcherWorker,
    PlacementWorker,
    PreviewWorker,
    ScanWorker,
    SlidingPlacementWorker,
)
from clustermap.disk_backend import DiskBackend, SimulatedHddBackend, WindowsNtfsBackend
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
from clustermap.speed_model import HddSpeedModel
from clustermap.ui.bottom_tabs import BottomTabs
from clustermap.ui.disk_map_widget import DiskMapWidget
from clustermap.ui.group_legend_panel import GroupLegendPanel
from clustermap.ui.icons import make_icon
from clustermap.ui.speed_panel import SpeedPanel
from clustermap.ui.theme import (
    ACCENT,
    BG_ELEVATED,
    BORDER_SUBTLE,
    DANGER,
    MONO_FONT,
    SUCCESS,
    TEXT_PRIMARY,
    TEXT_SECONDARY,
    WARNING,
    format_bytes,
    format_duration,
)


class MainWindow(QMainWindow):
    """Primary ClusterMap window."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("ClusterMap — Şeffaf Disk Haritası ve Defrag Motoru")
        self.resize(1380, 860)

        self._backend: DiskBackend | None = None
        self._grid: DiskMapGrid | None = None
        self._speed_model = HddSpeedModel(rpm=7200)
        self._last_placed_estimate: PlacementSpeedEstimate | None = None
        self._last_placed_files: list[FileEntry] = []
        self._problematic_all: list[ProblematicFile] = []
        self._last_map_repaint_ts: float = 0.0

        self._scan_worker: ScanWorker | None = None
        self._place_worker: PlacementWorker | None = None
        self._defrag_worker: DefragWorker | None = None
        self._sliding_worker: SlidingPlacementWorker | None = None
        self._watcher_worker: LiveWatcherWorker | None = None
        self._preview_worker: PreviewWorker | None = None

        self._preview_result: OptimizationPreviewResult | None = None
        self._preview_grid: DiskMapGrid | None = None
        self._preview_active: bool = False

        self._watcher_timer = QTimer(self)
        self._watcher_timer.setInterval(250)
        self._watcher_timer.timeout.connect(self._on_watcher_fade_tick)

        self._build_toolbar()
        self._build_central_ui()
        self._populate_drives()
        self._update_admin_badge()
        self._log(f"Teşhis günlük dosyası: {get_session_logger().log_path}")

    def _build_toolbar(self) -> None:
        tb = QToolBar("Ana Araç Çubuğu")
        tb.setMovable(False)
        self.addToolBar(tb)

        drive_lbl = QLabel("Sürücü:")
        drive_lbl.setStyleSheet(f"color: {TEXT_SECONDARY}; margin-right: 4px;")
        tb.addWidget(drive_lbl)

        self._drive_combo = QComboBox()
        self._drive_combo.setMinimumWidth(180)
        self._drive_combo.setMaximumWidth(220)
        tb.addWidget(self._drive_combo)

        self._scan_btn = QPushButton("Diski Tara")
        self._scan_btn.setObjectName("PrimaryButton")
        self._scan_btn.setIcon(make_icon("scan", "#061018", 15))
        self._scan_btn.clicked.connect(self.start_scan)
        tb.addWidget(self._scan_btn)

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
        tb.addWidget(self._readonly_btn)

        tb.addSeparator()

        self._defrag_mode_combo = QComboBox()
        self._defrag_mode_combo.addItem("3 Fazlı Akıllı (Büyükler Dışta)", DefragMode.SMART_3PHASE)
        self._defrag_mode_combo.addItem("Grupları Diz (Optimize)", DefragMode.ZONE_PACK_GROUPS)
        self._defrag_mode_combo.addItem("Hızlı (Parçalılar)", DefragMode.FRAGMENTED_ONLY)
        self._defrag_mode_combo.setToolTip(
            "3 Fazlı Akıllı: Büyük üst klasörleri 64 MB dilimlerle dış halkaya yazar, küçük üst klasörleri ise TreeSize boyut sırasıyla iç bölgede yan yana dizerek birleştirir.\n"
            "Grupları Diz: Tüm dosyaları gruplarına göre dış halkadan içeriye sıkıştırır.\n"
            "Hızlı: Yalnızca parçalı dosyaları tek parça haline getirir."
        )
        self._defrag_mode_combo.currentIndexChanged.connect(self._on_defrag_mode_changed)
        tb.addWidget(self._defrag_mode_combo)

        self._defrag_btn = QPushButton("Optimize Et")
        self._defrag_btn.setIcon(make_icon("play", TEXT_PRIMARY, 15))
        self._defrag_btn.setEnabled(False)
        self._defrag_btn.clicked.connect(lambda: self.start_defrag(None))
        tb.addWidget(self._defrag_btn)

        self._preview_btn = QPushButton("Önizleme")
        self._preview_btn.setIcon(make_icon("preview", ACCENT, 15))
        self._preview_btn.setToolTip(
            "Diski değiştirmeden seçili algoritmanın bitiş düzenini 1'e 1 hesaplayıp haritada gösterir"
        )
        self._preview_btn.setCheckable(True)
        self._preview_btn.setEnabled(False)
        self._preview_btn.setStyleSheet(
            f"QPushButton:checked {{ background-color: #1b364d; color: {TEXT_PRIMARY}; "
            f"border: 1px solid {ACCENT}; font-weight: 600; }}"
        )
        self._preview_btn.clicked.connect(self._on_preview_btn_clicked)
        tb.addWidget(self._preview_btn)

        self._pause_btn = QPushButton("Duraklat")
        self._pause_btn.setIcon(make_icon("pause", TEXT_PRIMARY, 15))
        self._pause_btn.setEnabled(False)
        self._pause_btn.clicked.connect(self.toggle_pause_defrag)
        tb.addWidget(self._pause_btn)

        self._stop_btn = QPushButton("Durdur")
        self._stop_btn.setIcon(make_icon("stop", TEXT_PRIMARY, 15))
        self._stop_btn.setEnabled(False)
        self._stop_btn.clicked.connect(self.stop_active_jobs)
        tb.addWidget(self._stop_btn)

        tb.addSeparator()

        self._watch_btn = QPushButton("Canlı İzleyici")
        self._watch_btn.setToolTip("Windows Defrag veya diğer işlemlerin disk üzerindeki canlı küme değişikliklerini izler")
        self._watch_btn.setIcon(make_icon("eye", TEXT_PRIMARY, 15))
        self._watch_btn.setCheckable(True)
        self._watch_btn.setEnabled(False)
        self._watch_btn.toggled.connect(self.toggle_live_watcher)
        tb.addWidget(self._watch_btn)

        self._recycle_btn = QPushButton("Çöpü Temizle")
        self._recycle_btn.setToolTip("Seçili sürücüdeki Windows Geri Dönüşüm Kutusunu ($RECYCLE.BIN) boşaltır")
        self._recycle_btn.setIcon(make_icon("trash", TEXT_PRIMARY, 15))
        self._recycle_btn.setEnabled(False)
        self._recycle_btn.clicked.connect(self._on_empty_recycle_bin)
        tb.addWidget(self._recycle_btn)

        tb.addSeparator()

        mode_lbl = QLabel("Bırakma Modu:")
        mode_lbl.setStyleSheet(f"color: {TEXT_SECONDARY}; margin-right: 4px;")
        tb.addWidget(mode_lbl)

        self._mode_combo = QComboBox()
        self._mode_combo.addItem("Yer Aç ve Yerleştir", MoveMode.EVACUATE_AND_PLACE)
        self._mode_combo.addItem("En Yakın Boşluğa Koy", MoveMode.NEAREST_FREE_GAP)
        tb.addWidget(self._mode_combo)

        cols_lbl = QLabel("Sütun:")
        cols_lbl.setStyleSheet(f"color: {TEXT_SECONDARY}; margin-left: 6px; margin-right: 4px;")
        tb.addWidget(cols_lbl)

        self._cols_combo = QComboBox()
        self._cols_combo.addItem("64", 64)
        self._cols_combo.addItem("128", 128)
        self._cols_combo.addItem("256", 256)
        self._cols_combo.setCurrentIndex(1)
        self._cols_combo.currentIndexChanged.connect(self._on_cols_changed)
        tb.addWidget(self._cols_combo)

        self._zoom_reset_btn = QPushButton("1x")
        self._zoom_reset_btn.setToolTip("Harita yakınlaştırmasını sıfırla")
        self._zoom_reset_btn.clicked.connect(lambda: self._map_widget.reset_view())
        tb.addWidget(self._zoom_reset_btn)

        spacer = QWidget()
        spacer.setMinimumWidth(8)
        tb.addWidget(spacer)

        self._admin_badge = QLabel()
        tb.addWidget(self._admin_badge)

        self._elevate_btn = QPushButton("Yönetici Modu")
        self._elevate_btn.setToolTip("Gerçek NTFS sürücülerini taramak ve taşımak için Yönetici olarak yeniden başlat")
        self._elevate_btn.setIcon(make_icon("shield", WARNING, 14))
        self._elevate_btn.clicked.connect(self._relaunch_as_admin)
        self._elevate_action = tb.addWidget(self._elevate_btn)

    def _build_central_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        main_layout = QVBoxLayout(central)
        main_layout.setContentsMargins(8, 8, 8, 8)
        main_layout.setSpacing(6)

        # Progress & Telemetry Banner
        banner = QFrame()
        banner.setObjectName("PanelCard")
        b_layout = QHBoxLayout(banner)
        b_layout.setContentsMargins(10, 6, 10, 6)
        b_layout.setSpacing(10)

        self._status_lbl = QLabel("Hazır — Bir sürücü seçip 'Diski Tara'ya basın.")
        self._status_lbl.setStyleSheet(f"color: {TEXT_PRIMARY}; font-weight: 500;")
        self._telemetry_lbl = QLabel("")
        self._telemetry_lbl.setStyleSheet(
            f"color: {ACCENT}; font-family: {MONO_FONT}; font-size: 11px;"
        )
        self._progress_bar = QProgressBar()
        self._progress_bar.setMaximumWidth(280)
        self._progress_bar.setRange(0, 100)
        self._progress_bar.setValue(0)
        self._progress_bar.setVisible(False)

        b_layout.addWidget(self._status_lbl, 1)
        b_layout.addWidget(self._telemetry_lbl)
        b_layout.addWidget(self._progress_bar)
        main_layout.addWidget(banner)

        # Vertical splitter: Top (Map + Right Sidebar) / Bottom (Tabs)
        v_split = QSplitter(Qt.Orientation.Vertical)

        h_split = QSplitter(Qt.Orientation.Horizontal)
        self._map_widget = DiskMapWidget()
        self._map_widget.cell_clicked.connect(self._on_map_cell_clicked)
        self._map_widget.drag_preview_changed.connect(self._on_drag_preview)
        self._map_widget.drop_requested.connect(self._on_drop_requested)
        self._map_widget.zoom_changed.connect(
            lambda z: self._zoom_reset_btn.setText(f"{z:.1f}x")
        )

        # Right sidebar
        right_panel = QWidget()
        right_panel.setMinimumWidth(320)
        right_panel.setMaximumWidth(400)
        r_layout = QVBoxLayout(right_panel)
        r_layout.setContentsMargins(0, 0, 0, 0)
        r_layout.setSpacing(6)

        self._speed_panel = SpeedPanel()
        self._speed_panel.rpm_changed.connect(self._on_rpm_changed)
        self._speed_panel.measure_requested.connect(self._on_measure_requested)

        self._legend_panel = GroupLegendPanel()
        self._legend_panel.group_focused.connect(self._map_widget.set_focused_group)
        self._legend_panel.folder_focused.connect(self._map_widget.set_focused_folder)
        self._legend_panel.color_mode_changed.connect(self._map_widget.set_color_mode)

        r_layout.addWidget(self._speed_panel)
        r_layout.addWidget(self._legend_panel, 1)

        h_split.addWidget(self._map_widget)
        h_split.addWidget(right_panel)
        h_split.setStretchFactor(0, 3)
        h_split.setStretchFactor(1, 1)

        self._bottom_tabs = BottomTabs()
        self._bottom_tabs.files_selected.connect(self._on_table_files_selected)
        self._bottom_tabs.defrag_selected_requested.connect(self._on_defrag_selected)
        self._bottom_tabs.pack_set_requested.connect(self._on_pack_set_requested)
        self._bottom_tabs.pack_folder_requested.connect(self._on_pack_folder_requested)

        v_split.addWidget(h_split)
        v_split.addWidget(self._bottom_tabs)
        v_split.setStretchFactor(0, 3)
        v_split.setStretchFactor(1, 1)

        main_layout.addWidget(v_split, 1)
        self.statusBar().showMessage("ClusterMap hazır.")

    def _populate_drives(self) -> None:
        self._drive_combo.clear()
        self._drive_combo.addItem(
            "SIM: Simülasyon HDD (Demo — Güvenli Test)",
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

        model = self._drive_combo.model()
        for d in real_drives:
            text = (
                f"{d.drive_letter} {d.label} ({d.filesystem} · {d.kind_label} · "
                f"{format_bytes(d.free_bytes)} boş / {format_bytes(d.total_bytes)})"
            )
            if not d.is_ntfs:
                text += " — NTFS değil, desteklenmiyor"
            self._drive_combo.addItem(text, d)
            if not d.is_ntfs:
                model.item(self._drive_combo.count() - 1).setEnabled(False)

        if not win32_api.IS_WINDOWS:
            self._drive_combo.addItem("Gerçek diskler yalnızca Windows'ta desteklenir", None)
            model.item(self._drive_combo.count() - 1).setEnabled(False)

    def _update_admin_badge(self) -> None:
        if not win32_api.IS_WINDOWS:
            self._admin_badge.setText("Yalnızca Simülasyon (Windows dışı)")
            self._admin_badge.setStyleSheet(
                f"background-color: #2b1d0e; color: {WARNING}; border: 1px solid {WARNING}; "
                f"border-radius: 4px; padding: 3px 8px; font-size: 11px; font-weight: 600;"
            )
            self._elevate_action.setVisible(False)
            return
        admin = win32_api.is_admin()
        if admin:
            self._admin_badge.setText("Yönetici Yetkisi: Aktif")
            self._admin_badge.setStyleSheet(
                f"background-color: #0e2920; color: {SUCCESS}; border: 1px solid {SUCCESS}; "
                f"border-radius: 4px; padding: 3px 8px; font-size: 11px; font-weight: 600;"
            )
            self._elevate_action.setVisible(False)
        else:
            self._admin_badge.setText("Yönetici Değil (Simülasyon Hazır)")
            self._admin_badge.setStyleSheet(
                f"background-color: #2b1d0e; color: {WARNING}; border: 1px solid {WARNING}; "
                f"border-radius: 4px; padding: 3px 8px; font-size: 11px; font-weight: 600;"
            )
            self._elevate_action.setVisible(True)

    def _relaunch_as_admin(self) -> None:
        try:
            subprocess.Popen(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    f'Start-Process -FilePath "{sys.executable}" -ArgumentList \'-m clustermap\' -Verb RunAs',
                ]
            )
        except Exception as exc:
            QMessageBox.warning(self, "Yetki Yükseltme Hatası", str(exc))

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
        return WindowsNtfsBackend(summary.drive_letter)

    def start_scan(self) -> None:
        if self._scan_worker and self._scan_worker.isRunning():
            return
        self._exit_preview_view(clear_cache=True)
        self.stop_active_jobs()

        summary = self._drive_combo.currentData()
        if not isinstance(summary, DriveSummary):
            return

        if not summary.is_simulated and not summary.is_ntfs:
            QMessageBox.warning(
                self,
                "Desteklenmeyen Dosya Sistemi",
                f"{summary.drive_letter} sürücüsü {summary.filesystem} biçimli. "
                "ClusterMap yalnızca NTFS sürücüleri tarayabilir.",
            )
            return

        if not summary.is_simulated and not win32_api.is_admin():
            QMessageBox.warning(
                self,
                "Yönetici Yetkisi Gerekli",
                f"{summary.drive_letter} sürücüsünün NTFS bitmap ve sektör haritasını okumak için "
                "uygulamayı 'Yönetici Olarak Başlat' ile açmalısınız.\n\n"
                "Yetkisiz test için 'SIM: Simülasyon HDD' seçeneğini kullanabilirsiniz.",
            )
            return

        if self._backend is not None:
            self._backend.close()
        self._backend = self._make_backend(summary)
        self._problematic_all.clear()
        self._last_placed_estimate = None
        self._speed_panel.update_estimate(None)

        self._scan_btn.setEnabled(False)
        self._defrag_btn.setEnabled(False)
        self._preview_btn.setEnabled(False)
        self._watch_btn.setEnabled(False)
        self._recycle_btn.setEnabled(False)
        self._stop_btn.setEnabled(True)
        self._progress_bar.setVisible(True)
        self._progress_bar.setRange(0, 0)  # indeterminate until total known
        self._status_lbl.setText(f"{summary.drive_letter} taranıyor...")
        self._log(f"Tarama başlatıldı: {summary.drive_letter} ({summary.label})")

        self._scan_worker = ScanWorker(self._backend)
        self._scan_worker.progress.connect(self._on_scan_progress)
        self._scan_worker.finished_scan.connect(self._on_scan_finished)
        self._scan_worker.failed.connect(self._on_worker_failed)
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

    def _on_scan_finished(self, vinfo: VolumeInfo) -> None:
        assert self._backend is not None
        cols = int(self._cols_combo.currentData() or 128)
        self._grid = DiskMapGrid(total_clusters=vinfo.total_clusters, cols=cols)
        self._refresh_full_projection(vinfo)

        self._scan_btn.setEnabled(True)
        self._defrag_btn.setEnabled(True)
        self._preview_btn.setEnabled(True)
        self._watch_btn.setEnabled(True)
        self._recycle_btn.setEnabled(True)
        self._stop_btn.setEnabled(False)
        self._progress_bar.setVisible(False)

        rb_files = [f for f in self._backend.files if is_recycle_bin_path(f.path)]
        rb_bytes = sum(f.size_bytes for f in rb_files)
        self._recycle_btn.setToolTip(
            f"Geri Dönüşüm Kutusu ($RECYCLE.BIN): {len(rb_files):,} dosya ({format_bytes(rb_bytes)})"
        )

        frag_count = sum(1 for f in self._backend.files if f.is_fragmented)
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
        slog = get_session_logger()
        slog.log_scan_summary(vinfo, self._backend.files, self._backend.problematic_files)
        slog.log_layout_summary("POST_SCAN", self._backend.files, vinfo.total_clusters)

    def _refresh_full_projection(
        self, vinfo: VolumeInfo | None = None, bitmap_bytes: bytes | None = None
    ) -> None:
        if self._backend is None or self._grid is None:
            return
        vi = vinfo or self._backend.volume_info
        if vi is None:
            return
        bm = bitmap_bytes if bitmap_bytes is not None else self._backend.get_bitmap_bytes()
        self._grid.update_from_bitmap(bm)
        self._grid.project_files(self._backend.files)
        self._map_widget.set_grid_data(self._grid, vi, self._backend.files)
        self._legend_panel.update_groups(self._backend.files, vi.free_bytes)
        self._bottom_tabs.set_files(self._backend.files)
        combined_probs = list(self._backend.problematic_files) + self._problematic_all
        self._bottom_tabs.set_problematic_files(combined_probs)

    def _on_cols_changed(self) -> None:
        if self._grid is None or self._backend is None or self._backend.volume_info is None:
            return
        self._exit_preview_view(clear_cache=True)
        cols = int(self._cols_combo.currentData() or 128)
        self._grid.reconfigure(self._backend.volume_info.total_clusters, cols)
        self._refresh_full_projection()

    def _on_rpm_changed(self, rpm: int) -> None:
        self._speed_model = HddSpeedModel(rpm=rpm)
        self._map_widget.set_speed_model(self._speed_model)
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

    def _on_drop_requested(self, payload: dict, target_lcn: int, row: int, col: int) -> None:
        if self._backend is None or self._backend.volume_info is None:
            return
        if self._place_worker and self._place_worker.isRunning():
            return
        self._exit_preview_view(clear_cache=True)

        file_ids = set(payload.get("file_ids", []))
        files = [f for f in self._backend.files if f.file_id in file_ids]
        if not files:
            return

        label = str(payload.get("label", "Seçim"))
        if not self._write_allowed(f"'{label}' ({len(files)} dosya) satır {row}, sütun {col} konumuna taşınacak"):
            return
        mode = self._selected_move_mode()

        self._status_lbl.setText(f"Yerleştiriliyor: {label} -> Satır {row}, Sütun {col}...")
        self._progress_bar.setVisible(True)
        self._progress_bar.setRange(0, 0)
        self._scan_btn.setEnabled(False)
        self._defrag_btn.setEnabled(False)
        self._preview_btn.setEnabled(False)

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
        self._place_worker.start()

    def _on_place_finished(
        self, report: MoveOperationReport, bitmap_bytes: bytes | None = None
    ) -> None:
        self._progress_bar.setVisible(False)
        self._scan_btn.setEnabled(True)
        self._defrag_btn.setEnabled(True)
        self._preview_btn.setEnabled(True)

        if report.errors:
            self._problematic_all.extend(report.errors)
            for err in report.errors:
                self._log(f"UYARI [{err.reason_code}]: {err.path} -> {err.reason_detail}")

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

    def _on_measure_requested(self) -> None:
        if self._backend is None or not self._last_placed_files:
            return
        target = max(self._last_placed_files, key=lambda f: f.size_bytes)
        mb_s = self._backend.measure_read_speed(target)
        if self._last_placed_estimate is not None:
            self._last_placed_estimate.measured_mb_s = mb_s
        self._speed_panel.set_measured_speed(mb_s)
        if mb_s is not None:
            self._log(f"Gerçek okuma testi ({target.name}): {mb_s:.1f} MB/s")
        else:
            self._log(f"Gerçek okuma testi başarısız ({target.name})")

    def start_defrag(self, target_files: list[FileEntry] | None = None) -> None:
        if self._backend is None or self._backend.volume_info is None:
            return
        if self._defrag_worker and self._defrag_worker.isRunning():
            return
        what = (
            f"{len(target_files)} seçili dosya birleştirilecek"
            if target_files is not None
            else f"Optimizasyon ({self._defrag_mode_combo.currentText()})"
        )
        if not self._write_allowed(what):
            return
        if self._preview_worker and self._preview_worker.isRunning():
            self._preview_worker.cancel()
            self._preview_worker.wait(2000)
        self._exit_preview_view(clear_cache=True)

        self._scan_btn.setEnabled(False)
        self._defrag_btn.setEnabled(False)
        self._preview_btn.setEnabled(False)
        self._defrag_mode_combo.setEnabled(False)
        self._pause_btn.setEnabled(True)
        self._stop_btn.setEnabled(True)
        self._progress_bar.setVisible(True)
        self._progress_bar.setRange(0, 100)
        self._progress_bar.setValue(0)

        if target_files is not None:
            mode = DefragMode.FRAGMENTED_ONLY
        else:
            mode = self._selected_defrag_mode()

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
        self._defrag_worker.start()
        if mode == DefragMode.SMART_3PHASE:
            mode_name = "3 Fazlı Akıllı Optimizasyon"
        elif mode == DefragMode.ZONE_PACK_GROUPS:
            mode_name = "Grup & Bölge Optimizasyonu"
        else:
            mode_name = "Hızlı Parça Birleştirme"
        self._log(f"{mode_name} başlatıldı.")

    def _on_defrag_progress(self, p: DefragProgress) -> None:
        if p.total_bytes_to_move > 0:
            pct = min(100, int((p.bytes_moved / p.total_bytes_to_move) * 100))
        else:
            pct = int((p.processed_files / max(1, p.total_files)) * 100)
        self._progress_bar.setValue(pct)

        state = "Duraklatıldı" if p.is_paused else (p.phase_label or "Birleştiriliyor")
        self._status_lbl.setText(f"{state}: {p.current_file}")
        self._telemetry_lbl.setText(
            f"{format_bytes(p.bytes_moved)} / {format_bytes(p.total_bytes_to_move)} · "
            f"{p.processed_files:,}/{p.total_files:,} · {p.speed_mb_s:.1f} MB/s · "
            f"Kalan: {format_duration(p.eta_seconds)}"
        )
        if p.moved_file is not None and p.old_extents and self._grid is not None:
            self._grid.update_moved_file(p.moved_file, p.old_extents)

        now = time.monotonic()
        if now - self._last_map_repaint_ts >= 0.25 or p.processed_files == p.total_files:
            self._last_map_repaint_ts = now
            self._map_widget.rebuild_image()

        self._map_widget.set_active_transfer(
            p.source_lcn if p.source_lcn >= 0 else None,
            p.target_lcn if p.target_lcn >= 0 else None,
            label=ntpath.basename(p.current_file) if p.current_file else "",
            cluster_count=p.moved_file.cluster_count if p.moved_file is not None else 0,
            speed_mb_s=p.speed_mb_s,
        )

    def _on_defrag_finished(
        self, moved: int, errors: list[ProblematicFile], bitmap_bytes: bytes | None = None
    ) -> None:
        self._map_widget.set_active_transfer(None, None)
        self._scan_btn.setEnabled(True)
        self._defrag_btn.setEnabled(True)
        self._preview_btn.setEnabled(True)
        self._defrag_mode_combo.setEnabled(True)
        self._pause_btn.setEnabled(False)
        self._pause_btn.setText("Duraklat")
        self._stop_btn.setEnabled(False)
        self._progress_bar.setVisible(False)

        if errors:
            self._problematic_all.extend(errors)
        if bitmap_bytes is not None:
            self._refresh_full_projection(bitmap_bytes=bitmap_bytes)
        else:
            try:
                self._refresh_full_projection()
            except OSError:
                pass

        self._status_lbl.setText(
            f"Defragmantasyon bitti: {moved} dosya birleştirildi, {len(errors)} sorunlu dosya."
        )
        self._telemetry_lbl.setText("")
        self._log(f"Defrag bitti: {moved} başarılı, {len(errors)} başarısız.")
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
                self._pause_btn.setText("Duraklat")
            else:
                self._sliding_worker.pause()
                self._pause_btn.setText("Devam Et")
            return
        if not self._defrag_worker or not self._defrag_worker.isRunning():
            return
        if self._defrag_worker.pause_event.is_set():
            self._defrag_worker.resume()
            self._pause_btn.setText("Duraklat")
        else:
            self._defrag_worker.pause()
            self._pause_btn.setText("Devam Et")

    def toggle_live_watcher(self, enabled: bool) -> None:
        if enabled:
            if self._backend is None or self._backend.volume_info is None:
                self._watch_btn.setChecked(False)
                return
            self._exit_preview_view(clear_cache=True)
            self._watcher_worker = LiveWatcherWorker(self._backend, poll_interval_s=1.2)
            self._watcher_worker.bitmap_changed.connect(self._on_watcher_bitmap_changed)
            self._watcher_worker.status_error.connect(lambda err: self._log(f"İzleyici Hatası: {err}"))
            self._watcher_worker.start()
            self._watcher_timer.start()
            self._status_lbl.setText("Canlı Windows Defrag İzleyici aktif...")
            self._log("Canlı bitmap izleyici başlatıldı.")
        else:
            self._watcher_timer.stop()
            if self._watcher_worker:
                self._watcher_worker.stop()
                self._watcher_worker.wait(1500)
                self._watcher_worker = None
            self._status_lbl.setText("Canlı izleyici durduruldu.")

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
        if self._backend is None or self._backend.volume_info is None or self._grid is None:
            self._preview_btn.setChecked(False)
            return
        if self._preview_worker and self._preview_worker.isRunning():
            return
        if (
            (self._defrag_worker and self._defrag_worker.isRunning())
            or (self._sliding_worker and self._sliding_worker.isRunning())
            or (self._place_worker and self._place_worker.isRunning())
        ):
            self._preview_btn.setChecked(False)
            return
        if self._watch_btn.isChecked():
            self._watch_btn.setChecked(False)

        mode = self._selected_defrag_mode()
        cols = int(self._cols_combo.currentData() or 128)
        clusters_per_row = self._grid.cols * self._grid.clusters_per_cell
        vinfo = self._backend.volume_info
        bm = self._backend.get_bitmap_bytes()

        self._scan_btn.setEnabled(False)
        self._defrag_btn.setEnabled(False)
        self._preview_btn.setEnabled(False)
        self._defrag_mode_combo.setEnabled(False)
        self._stop_btn.setEnabled(True)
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
        self._preview_worker.start()

    def _on_preview_progress(self, pct: int, msg: str) -> None:
        self._progress_bar.setValue(max(0, min(100, pct)))
        self._status_lbl.setText(msg)

    def _on_preview_finished(
        self, result: OptimizationPreviewResult, preview_grid: DiskMapGrid | None
    ) -> None:
        self._progress_bar.setVisible(False)
        self._stop_btn.setEnabled(False)
        self._scan_btn.setEnabled(True)
        self._defrag_btn.setEnabled(True)
        self._preview_btn.setEnabled(True)
        self._defrag_mode_combo.setEnabled(True)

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
            f"Önizleme hazır: {result.moved_operations:,} taşıma, "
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
            f"Önizleme Modu (Salt Okunur): {result.moved_operations:,} taşıma · "
            f"Parçalı: {result.fragmented_before:,} -> {result.fragmented_after:,}"
        )
        self._telemetry_lbl.setText(
            f"Hesaplama: {result.elapsed_seconds:.2f} sn · Hata/Engel: {result.error_count:,}"
        )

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
            frag_count = sum(1 for f in self._backend.files if f.is_fragmented)
            self._status_lbl.setText(
                f"Gerçek disk haritasına dönüldü: {vi.drive_letter} · "
                f"{len(self._backend.files):,} dosya · {frag_count:,} parçalı"
            )
            self._telemetry_lbl.setText(
                f"Boş: {format_bytes(vi.free_bytes)} / {format_bytes(vi.total_bytes)}"
            )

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
        if self._backend is None or self._backend.volume_info is None:
            return
        if self._sliding_worker and self._sliding_worker.isRunning():
            return
        if self._defrag_worker and self._defrag_worker.isRunning():
            return
        if not self._write_allowed(f"{label} bitişik olarak paketlenecek"):
            return
        self._exit_preview_view(clear_cache=True)

        self._scan_btn.setEnabled(False)
        self._defrag_btn.setEnabled(False)
        self._preview_btn.setEnabled(False)
        self._defrag_mode_combo.setEnabled(False)
        self._pause_btn.setEnabled(True)
        self._stop_btn.setEnabled(True)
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
        self._sliding_worker.start()
        self._log(f"64 MB kayar pencere yerleştirme başlatıldı: {label}")

    def _on_sliding_finished(
        self, report: MoveOperationReport, bitmap_bytes: bytes | None = None
    ) -> None:
        self._map_widget.set_active_transfer(None, None)
        self._scan_btn.setEnabled(True)
        self._defrag_btn.setEnabled(True)
        self._defrag_mode_combo.setEnabled(True)
        self._pause_btn.setEnabled(False)
        self._pause_btn.setText("Duraklat")
        self._stop_btn.setEnabled(False)
        self._on_place_finished(report, bitmap_bytes=bitmap_bytes)

    def _on_empty_recycle_bin(self) -> None:
        if self._backend is None or self._backend.volume_info is None:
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
        self.stop_active_jobs()
        ok, detail = self._backend.empty_recycle_bin()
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

    def _on_worker_failed(self, err: str) -> None:
        self._progress_bar.setVisible(False)
        self._scan_btn.setEnabled(True)
        has_vol = self._backend is not None and self._backend.volume_info is not None
        self._defrag_btn.setEnabled(has_vol)
        self._preview_btn.setEnabled(has_vol)
        self._preview_btn.setChecked(False)
        self._defrag_mode_combo.setEnabled(True)
        self._pause_btn.setEnabled(False)
        self._stop_btn.setEnabled(False)
        self._status_lbl.setText(f"Hata: {err}")
        self._log(f"HATA: {err}")
        QMessageBox.critical(self, "İşlem Hatası", err)

    def stop_active_jobs(self) -> None:
        if self._scan_worker and self._scan_worker.isRunning():
            self._scan_worker.cancel_event.set()
            self._scan_worker.wait(2000)
        if self._preview_worker and self._preview_worker.isRunning():
            self._preview_worker.cancel()
            self._preview_worker.wait(2000)
        if self._defrag_worker and self._defrag_worker.isRunning():
            self._defrag_worker.cancel()
            self._defrag_worker.wait(2000)
        if self._sliding_worker and self._sliding_worker.isRunning():
            self._sliding_worker.cancel()
            self._sliding_worker.wait(2000)
        if self._watcher_worker and self._watcher_worker.isRunning():
            self._watch_btn.setChecked(False)
            self._watcher_worker.stop()
            self._watcher_worker.wait(2000)
        self._watcher_timer.stop()
        self._stop_btn.setEnabled(False)
        self._pause_btn.setEnabled(False)
        self._scan_btn.setEnabled(True)
        has_vol = self._backend is not None and self._backend.volume_info is not None
        self._defrag_btn.setEnabled(has_vol)
        self._preview_btn.setEnabled(has_vol)
        if not self._preview_active:
            self._preview_btn.setChecked(False)
        self._defrag_mode_combo.setEnabled(True)

    def closeEvent(self, event) -> None:  # noqa: N802
        self._map_widget.set_active_transfer(None, None)
        self._map_widget._anim_timer.stop()
        self.stop_active_jobs()
        if self._place_worker and self._place_worker.isRunning():
            self._place_worker.wait(2000)
        if self._backend is not None:
            self._backend.close()
        get_session_logger().close()
        super().closeEvent(event)
