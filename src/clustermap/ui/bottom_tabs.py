"""Bottom tabbed workspace: Files (with drag-out), Problematic/Locked, Cell Inspector, Audit Log."""

from __future__ import annotations

import heapq
import json
import ntpath

from PySide6.QtCore import QMimeData, QPoint, Qt, Signal
from PySide6.QtGui import QColor, QDrag
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from clustermap.models import FileEntry, GROUP_META, ProblematicFile
from clustermap.ui.group_legend_panel import MIME_SELECTION
from clustermap.ui.theme import DANGER, MONO_FONT, TEXT_SECONDARY, WARNING, format_bytes


class _DraggableFileTable(QTableWidget):
    """QTableWidget supporting dragging selected file rows onto the disk map."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setDragEnabled(True)
        self._drag_start = QPoint()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_start = event.pos()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if not (event.buttons() & Qt.MouseButton.LeftButton):
            return
        if (event.pos() - self._drag_start).manhattanLength() < 8:
            return
        selected_rows = sorted({idx.row() for idx in self.selectionModel().selectedRows()})
        if not selected_rows:
            return

        file_ids: list[int] = []
        names: list[str] = []
        for r in selected_rows:
            item = self.item(r, 0)
            if item is None:
                continue
            fid = item.data(Qt.ItemDataRole.UserRole)
            is_locked = bool(item.data(Qt.ItemDataRole.UserRole + 1))
            if fid is not None and not is_locked:
                file_ids.append(int(fid))
                names.append(item.text())
        if not file_ids:
            return

        label = names[0] if len(names) == 1 else f"{len(names)} Seçili Dosya"
        payload = {"kind": "files", "label": label, "file_ids": file_ids}
        mime = QMimeData()
        mime.setData(MIME_SELECTION, json.dumps(payload).encode("utf-8"))
        drag = QDrag(self)
        drag.setMimeData(mime)
        drag.exec(Qt.DropAction.MoveAction)


class BottomTabs(QTabWidget):
    """Bottom inspector tabs with file search, problematic diagnostics, cell inspector, and log."""

    files_selected = Signal(list)  # list[int] file_ids
    defrag_selected_requested = Signal(list)  # list[int] file_ids
    pack_set_requested = Signal(list)  # list[int] file_ids
    pack_folder_requested = Signal(str)  # folder path

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._all_files: list[FileEntry] = []
        self._file_by_id: dict[int, FileEntry] = {}

        # Tab 1: Files
        files_tab = QWidget()
        ft_layout = QVBoxLayout(files_tab)
        ft_layout.setContentsMargins(6, 6, 6, 6)
        ft_layout.setSpacing(6)

        filter_row = QHBoxLayout()
        self._search_edit = QLineEdit()
        self._search_edit.setPlaceholderText("Dosya adı veya yol ile filtrele...")
        self._search_edit.textChanged.connect(self._refresh_file_table)

        self._only_frag_cb = QCheckBox("Sadece Parçalı Dosyalar")
        self._only_frag_cb.toggled.connect(self._refresh_file_table)

        self._defrag_sel_btn = QPushButton("Seçileni Birleştir")
        self._defrag_sel_btn.clicked.connect(self._on_defrag_selected)

        self._pack_set_btn = QPushButton("Seçili Seti Dış Halkaya Diz")
        self._pack_set_btn.setToolTip(
            "Seçili dosyaları (ör. 80+60+40 GB) 64 MB dilimler halinde dış hızlı halkaya art arda dizer"
        )
        self._pack_set_btn.clicked.connect(self._on_pack_set)

        self._pack_folder_btn = QPushButton("Klasörü Birlikte Diz")
        self._pack_folder_btn.setToolTip(
            "Seçili dosyanın bulunduğu klasördeki tüm dosyaları dış halkaya art arda tek blok olarak dizer"
        )
        self._pack_folder_btn.clicked.connect(self._on_pack_folder)

        filter_row.addWidget(self._search_edit, 2)
        filter_row.addWidget(self._only_frag_cb)
        filter_row.addWidget(self._defrag_sel_btn)
        filter_row.addWidget(self._pack_set_btn)
        filter_row.addWidget(self._pack_folder_btn)
        ft_layout.addLayout(filter_row)

        self._file_table = _DraggableFileTable()
        self._setup_table(
            self._file_table,
            ["Dosya Adı", "Grup", "Boyut", "Parça", "Başlangıç LCN", "Durum", "Tam Yol"],
        )
        self._file_table.itemSelectionChanged.connect(self._on_file_selection_changed)
        ft_layout.addWidget(self._file_table, 1)
        self.addTab(files_tab, "Dosyalar (0)")

        # Tab 2: Problematic & Locked
        prob_tab = QWidget()
        pt_layout = QVBoxLayout(prob_tab)
        pt_layout.setContentsMargins(6, 6, 6, 6)
        self._prob_table = QTableWidget()
        self._setup_table(
            self._prob_table,
            ["Dosya Yolu", "Boyut", "Parça", "Win32 Kod", "Neden", "Açıklama"],
        )
        pt_layout.addWidget(self._prob_table, 1)
        self.addTab(prob_tab, "Sorunlu & Kilitli (0)")

        # Tab 3: Cell / Row Inspector
        insp_tab = QWidget()
        it_layout = QVBoxLayout(insp_tab)
        it_layout.setContentsMargins(6, 6, 6, 6)
        self._insp_header = QLabel("Haritada bir hücreye veya satıra tıklayın.")
        self._insp_header.setStyleSheet(f"color: {TEXT_SECONDARY}; font-family: {MONO_FONT};")
        self._insp_table = _DraggableFileTable()
        self._setup_table(
            self._insp_table,
            ["Dosya Adı", "Grup", "Boyut", "Parça", "LCN Aralığı", "Tam Yol"],
        )
        self._insp_table.itemSelectionChanged.connect(self._on_insp_selection_changed)
        it_layout.addWidget(self._insp_header)
        it_layout.addWidget(self._insp_table, 1)
        self.addTab(insp_tab, "Hücre & Satır İnceleyici")

        # Tab 4: Audit Log
        log_tab = QWidget()
        lt_layout = QVBoxLayout(log_tab)
        lt_layout.setContentsMargins(6, 6, 6, 6)
        self._log_edit = QPlainTextEdit()
        self._log_edit.setReadOnly(True)
        self._log_edit.setStyleSheet(f"font-family: {MONO_FONT}; font-size: 11px;")
        lt_layout.addWidget(self._log_edit, 1)
        self.addTab(log_tab, "İşlem Günlüğü")

    @staticmethod
    def _setup_table(table: QTableWidget, headers: list[str]) -> None:
        table.setColumnCount(len(headers))
        table.setHorizontalHeaderLabels(headers)
        table.setAlternatingRowColors(True)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.verticalHeader().setVisible(False)
        table.horizontalHeader().setStretchLastSection(True)
        table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)

    def set_files(self, files: list[FileEntry]) -> None:
        self._all_files = files
        self._file_by_id = {f.file_id: f for f in files}
        self.setTabText(0, f"Dosyalar ({len(files):,})")
        self._refresh_file_table()

    def _refresh_file_table(self) -> None:
        query = self._search_edit.text().strip().lower()
        only_frag = self._only_frag_cb.isChecked()

        filtered: list[FileEntry] = []
        for f in self._all_files:
            if only_frag and not f.is_fragmented:
                continue
            if query and query not in f.path.lower():
                continue
            filtered.append(f)

        # Pick top 1500 fragmented and largest files in O(N log K)
        capped = heapq.nsmallest(
            1500,
            filtered,
            key=lambda x: (not x.is_fragmented, -x.fragment_count, -x.size_bytes),
        )

        self._file_table.setRowCount(len(capped))
        for r, f in enumerate(capped):
            eff_group = f.effective_map_group
            meta = GROUP_META[eff_group]

            name_item = QTableWidgetItem(f.name)
            name_item.setData(Qt.ItemDataRole.UserRole, f.file_id)
            name_item.setData(Qt.ItemDataRole.UserRole + 1, f.is_locked or f.is_system)

            grp_item = QTableWidgetItem(meta.label_tr)
            grp_item.setForeground(QColor(meta.hex_color))

            size_item = QTableWidgetItem(format_bytes(f.size_bytes))
            size_item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

            frag_item = QTableWidgetItem(str(f.fragment_count))
            frag_item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            if f.is_fragmented:
                frag_item.setForeground(QColor(WARNING))

            lcn_item = QTableWidgetItem(f"{f.start_lcn:,}" if f.start_lcn >= 0 else "—")
            lcn_item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

            status_text = "Kilitli" if (f.is_locked or f.is_system) else ("Parçalı" if f.is_fragmented else "Bitişik")
            status_item = QTableWidgetItem(status_text)
            if f.is_locked or f.is_system:
                status_item.setForeground(QColor(DANGER))

            path_item = QTableWidgetItem(f.path)

            for col, it in enumerate(
                (name_item, grp_item, size_item, frag_item, lcn_item, status_item, path_item)
            ):
                self._file_table.setItem(r, col, it)

        self._file_table.resizeColumnsToContents()

    def set_problematic_files(self, items: list[ProblematicFile]) -> None:
        self.setTabText(1, f"Sorunlu & Kilitli ({len(items):,})")
        self._prob_table.setRowCount(len(items))
        for r, p in enumerate(items):
            path_item = QTableWidgetItem(p.path)
            size_item = QTableWidgetItem(format_bytes(p.size_bytes))
            frag_item = QTableWidgetItem(str(p.fragments))
            code_item = QTableWidgetItem(str(p.win32_error))
            code_item.setForeground(QColor(DANGER))
            reason_item = QTableWidgetItem(p.reason_code)
            detail_item = QTableWidgetItem(p.reason_detail)
            for col, it in enumerate((path_item, size_item, frag_item, code_item, reason_item, detail_item)):
                self._prob_table.setItem(r, col, it)
        self._prob_table.resizeColumnsToContents()

    def inspect_cell(self, row: int, col: int, lcn_start: int, lcn_end: int, files: list[FileEntry]) -> None:
        self._insp_header.setText(
            f"Satır {row} · Sütun {col} | LCN {lcn_start:,}–{lcn_end:,} | {len(files)} dosya"
        )
        self._insp_table.setRowCount(len(files))
        for r, f in enumerate(files):
            meta = GROUP_META[f.effective_map_group]
            name_item = QTableWidgetItem(f.name)
            name_item.setData(Qt.ItemDataRole.UserRole, f.file_id)
            name_item.setData(Qt.ItemDataRole.UserRole + 1, f.is_locked or f.is_system)

            grp_item = QTableWidgetItem(meta.label_tr)
            grp_item.setForeground(QColor(meta.hex_color))
            size_item = QTableWidgetItem(format_bytes(f.size_bytes))
            frag_item = QTableWidgetItem(str(f.fragment_count))
            lcn_item = QTableWidgetItem(f"{f.start_lcn:,}–{f.end_lcn:,}")
            path_item = QTableWidgetItem(f.path)
            for c_idx, it in enumerate((name_item, grp_item, size_item, frag_item, lcn_item, path_item)):
                self._insp_table.setItem(r, c_idx, it)
        self._insp_table.resizeColumnsToContents()

    def append_log(self, line: str) -> None:
        self._log_edit.appendPlainText(line)

    def _on_file_selection_changed(self) -> None:
        ids: list[int] = []
        for idx in self._file_table.selectionModel().selectedRows():
            item = self._file_table.item(idx.row(), 0)
            if item is not None:
                fid = item.data(Qt.ItemDataRole.UserRole)
                if fid is not None:
                    ids.append(int(fid))
        self.files_selected.emit(ids)

    def _on_insp_selection_changed(self) -> None:
        ids: list[int] = []
        for idx in self._insp_table.selectionModel().selectedRows():
            item = self._insp_table.item(idx.row(), 0)
            if item is not None:
                fid = item.data(Qt.ItemDataRole.UserRole)
                if fid is not None:
                    ids.append(int(fid))
        if ids:
            self.files_selected.emit(ids)

    def _selected_table_file_ids(self) -> list[int]:
        ids: list[int] = []
        for idx in self._file_table.selectionModel().selectedRows():
            item = self._file_table.item(idx.row(), 0)
            if item is not None:
                fid = item.data(Qt.ItemDataRole.UserRole)
                if fid is not None:
                    ids.append(int(fid))
        return ids

    def _on_defrag_selected(self) -> None:
        ids = self._selected_table_file_ids()
        if ids:
            self.defrag_selected_requested.emit(ids)

    def _on_pack_set(self) -> None:
        ids = self._selected_table_file_ids()
        if ids:
            self.pack_set_requested.emit(ids)

    def _on_pack_folder(self) -> None:
        ids = self._selected_table_file_ids()
        if not ids:
            return
        first = self._file_by_id.get(ids[0])
        if first is None:
            return
        folder = ntpath.dirname(first.path)
        if folder:
            self.pack_folder_requested.emit(folder)
