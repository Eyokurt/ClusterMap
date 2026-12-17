"""Draggable TreeSize top-level folder & file group legend panel."""

from __future__ import annotations

import json

from PySide6.QtCore import QMimeData, QPoint, Qt, Signal
from PySide6.QtGui import QDrag
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from clustermap.models import (
    DISPLAY_GROUPS,
    FileEntry,
    FileGroup,
    GROUP_META,
    build_top_folder_stats,
)
from clustermap.ui.icons import make_icon
from clustermap.ui.theme import (
    ACCENT,
    BG_ELEVATED,
    BORDER_SUBTLE,
    MONO_FONT,
    TEXT_PRIMARY,
    TEXT_SECONDARY,
    format_bytes,
)

MIME_SELECTION = "application/x-clustermap-selection"


class _DraggableGroupList(QListWidget):
    """QListWidget supporting dragging an entire top-level folder or file group onto the disk map."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setDragEnabled(True)
        self._drag_start_pos = QPoint()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_start_pos = event.pos()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if not (event.buttons() & Qt.MouseButton.LeftButton):
            return
        if (event.pos() - self._drag_start_pos).manhattanLength() < 8:
            return
        item = self.currentItem()
        if item is None:
            return
        key_val = item.data(Qt.ItemDataRole.UserRole)
        file_ids = item.data(Qt.ItemDataRole.UserRole + 1) or []
        disp_label = str(item.data(Qt.ItemDataRole.UserRole + 2) or "")
        item_kind = str(item.data(Qt.ItemDataRole.UserRole + 3) or "group")
        if not file_ids:
            return

        if item_kind == "folder":
            if key_val in ("__free__", "__system__", "__recycle__"):
                return
            payload = {
                "kind": "folder",
                "label": f"Klasör: {disp_label}",
                "file_ids": file_ids,
            }
        else:
            grp = FileGroup(key_val)
            if grp in (FileGroup.FREE, FileGroup.SYSTEM_MFT, FileGroup.LOCKED_UNMOVABLE):
                return
            payload = {
                "kind": "group",
                "label": GROUP_META[grp].label_tr,
                "file_ids": file_ids,
            }

        mime = QMimeData()
        mime.setData(MIME_SELECTION, json.dumps(payload).encode("utf-8"))

        drag = QDrag(self)
        drag.setMimeData(mime)
        drag.exec(Qt.DropAction.MoveAction)


class GroupLegendPanel(QFrame):
    """Displays TreeSize-style top-level folders or color-coded file groups with focus & drag-to-map."""

    group_focused = Signal(object)  # FileGroup | None
    folder_focused = Signal(object)  # str | None
    color_mode_changed = Signal(str)  # "folders" | "types"

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("PanelCard")
        self._mode: str = "folders"
        self._focused_group: FileGroup | None = None
        self._focused_folder: str | None = None
        self._last_files: list[FileEntry] = []
        self._last_free_bytes: int = 0

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(6)

        header = QHBoxLayout()
        icon_lbl = QLabel()
        icon_lbl.setPixmap(make_icon("layers", ACCENT, 16).pixmap(16, 16))
        self._title_lbl = QLabel("Üst Klasörler (TreeSize)")
        self._title_lbl.setObjectName("PanelTitle")
        header.addWidget(icon_lbl)
        header.addWidget(self._title_lbl)
        header.addStretch()
        root.addLayout(header)

        # Compact segmented toggle: Üst Klasörler | Dosya Türleri
        toggle_row = QHBoxLayout()
        toggle_row.setSpacing(4)
        self._btn_folders = QPushButton("Üst Klasörler")
        self._btn_folders.setCheckable(True)
        self._btn_folders.setChecked(True)
        self._btn_types = QPushButton("Dosya Türleri")
        self._btn_types.setCheckable(True)
        toggle_style = (
            f"QPushButton {{ background-color: {BG_ELEVATED}; color: {TEXT_SECONDARY}; "
            f"border: 1px solid {BORDER_SUBTLE}; border-radius: 4px; padding: 3px 8px; font-size: 11px; }}"
            f"QPushButton:checked {{ background-color: #1b364d; color: {TEXT_PRIMARY}; "
            f"border: 1px solid {ACCENT}; font-weight: 600; }}"
        )
        self._btn_folders.setStyleSheet(toggle_style)
        self._btn_types.setStyleSheet(toggle_style)
        self._btn_folders.clicked.connect(lambda: self.set_view_mode("folders"))
        self._btn_types.clicked.connect(lambda: self.set_view_mode("types"))
        toggle_row.addWidget(self._btn_folders, 1)
        toggle_row.addWidget(self._btn_types, 1)
        root.addLayout(toggle_row)

        hint = QLabel("Tıklayarak vurgula veya klasörü tutup haritada istediğin satıra bırak.")
        hint.setWordWrap(True)
        hint.setObjectName("MutedLabel")
        root.addWidget(hint)

        self._list = _DraggableGroupList()
        self._list.setStyleSheet(
            f"QListWidget {{ background-color: {BG_ELEVATED}; border: 1px solid {BORDER_SUBTLE}; border-radius: 4px; }}"
            f"QListWidget::item {{ padding: 4px 6px; border-bottom: 1px solid #1e2633; }}"
            f"QListWidget::item:selected {{ background-color: #1b364d; }}"
        )
        self._list.itemClicked.connect(self._on_item_clicked)
        root.addWidget(self._list, 1)

    def set_view_mode(self, mode: str) -> None:
        if mode not in ("folders", "types"):
            return
        self._mode = mode
        self._btn_folders.setChecked(mode == "folders")
        self._btn_types.setChecked(mode == "types")
        self._title_lbl.setText(
            "Üst Klasörler (TreeSize)" if mode == "folders" else "Dosya Grupları (Haritaya Sürükle)"
        )
        self._focused_group = None
        self._focused_folder = None
        self._list.clearSelection()
        self.group_focused.emit(None)
        self.folder_focused.emit(None)
        self.color_mode_changed.emit(mode)
        self._rebuild_list()

    def update_groups(self, files: list[FileEntry], free_bytes: int) -> None:
        self._last_files = files
        self._last_free_bytes = free_bytes
        self._rebuild_list()

    def _rebuild_list(self) -> None:
        self._list.clear()
        if self._mode == "folders":
            self._populate_folder_rows(self._last_files, self._last_free_bytes)
        else:
            self._populate_type_rows(self._last_files, self._last_free_bytes)

    def _populate_folder_rows(self, files: list[FileEntry], free_bytes: int) -> None:
        stats = build_top_folder_stats(files)
        shown = stats[:80]
        for st in shown:
            row_widget = QWidget()
            outer = QVBoxLayout(row_widget)
            outer.setContentsMargins(2, 2, 2, 2)
            outer.setSpacing(2)

            top_line = QHBoxLayout()
            top_line.setContentsMargins(0, 0, 0, 0)
            top_line.setSpacing(6)

            swatch = QLabel()
            swatch.setFixedSize(12, 12)
            swatch.setStyleSheet(
                f"background-color: {st.hex_color}; border: 1px solid #334155; border-radius: 2px;"
            )
            disp = st.display_name if len(st.display_name) <= 20 else f"{st.display_name[:17]}..."
            name_lbl = QLabel(disp)
            name_lbl.setStyleSheet(f"color: {TEXT_PRIMARY}; font-size: 11px;")

            stats_lbl = QLabel(f"{format_bytes(st.total_bytes)} · %{st.share_percent:.1f}")
            stats_lbl.setStyleSheet(
                f"color: {TEXT_SECONDARY}; font-family: {MONO_FONT}; font-size: 10px;"
            )

            top_line.addWidget(swatch)
            top_line.addWidget(name_lbl)
            top_line.addStretch()
            top_line.addWidget(stats_lbl)
            outer.addLayout(top_line)

            bar = QProgressBar()
            bar.setRange(0, 1000)
            bar.setValue(max(8, min(1000, int(st.share_percent * 10))))
            bar.setTextVisible(False)
            bar.setFixedHeight(3)
            bar.setStyleSheet(
                "QProgressBar { background-color: #0c0f14; border: none; border-radius: 1px; }"
                f"QProgressBar::chunk {{ background-color: {st.hex_color}; border-radius: 1px; }}"
            )
            outer.addWidget(bar)

            list_item = QListWidgetItem()
            list_item.setSizeHint(row_widget.sizeHint())
            list_item.setToolTip(
                f"{st.display_name}\n"
                f"Boyut: {format_bytes(st.total_bytes)} (%{st.share_percent:.1f})\n"
                f"Dosya: {st.file_count:,} · Parçalı: {st.fragmented_count:,}"
            )
            list_item.setData(Qt.ItemDataRole.UserRole, st.key)
            list_item.setData(Qt.ItemDataRole.UserRole + 1, st.movable_ids)
            list_item.setData(Qt.ItemDataRole.UserRole + 2, st.display_name)
            list_item.setData(Qt.ItemDataRole.UserRole + 3, "folder")
            self._list.addItem(list_item)
            self._list.setItemWidget(list_item, row_widget)

        # Append Free Space summary row at bottom
        free_meta = GROUP_META[FileGroup.FREE]
        free_row = QWidget()
        f_layout = QHBoxLayout(free_row)
        f_layout.setContentsMargins(2, 2, 2, 2)
        f_layout.setSpacing(6)
        swatch = QLabel()
        swatch.setFixedSize(12, 12)
        swatch.setStyleSheet(
            f"background-color: {free_meta.hex_color}; border: 1px solid #334155; border-radius: 2px;"
        )
        name_lbl = QLabel(free_meta.label_tr)
        name_lbl.setStyleSheet(f"color: {TEXT_PRIMARY}; font-size: 11px;")
        stats_lbl = QLabel(f"— · {format_bytes(free_bytes)}")
        stats_lbl.setStyleSheet(
            f"color: {TEXT_SECONDARY}; font-family: {MONO_FONT}; font-size: 10px;"
        )
        f_layout.addWidget(swatch)
        f_layout.addWidget(name_lbl)
        f_layout.addStretch()
        f_layout.addWidget(stats_lbl)
        free_item = QListWidgetItem()
        free_item.setSizeHint(free_row.sizeHint())
        free_item.setData(Qt.ItemDataRole.UserRole, "__free__")
        free_item.setData(Qt.ItemDataRole.UserRole + 1, [])
        free_item.setData(Qt.ItemDataRole.UserRole + 2, free_meta.label_tr)
        free_item.setData(Qt.ItemDataRole.UserRole + 3, "folder")
        self._list.addItem(free_item)
        self._list.setItemWidget(free_item, free_row)

    def _populate_type_rows(self, files: list[FileEntry], free_bytes: int) -> None:
        grouped: dict[FileGroup, list[FileEntry]] = {g: [] for g in DISPLAY_GROUPS}
        for f in files:
            g = f.effective_map_group
            grouped.setdefault(g, []).append(f)

        for grp in DISPLAY_GROUPS:
            meta = GROUP_META[grp]
            items = grouped.get(grp, [])
            movable_ids = [f.file_id for f in items if not f.is_locked and not f.is_system]
            total_sz = free_bytes if grp == FileGroup.FREE else sum(f.size_bytes for f in items)
            count_text = "—" if grp == FileGroup.FREE else f"{len(items)}"

            row_widget = QWidget()
            row_layout = QHBoxLayout(row_widget)
            row_layout.setContentsMargins(2, 2, 2, 2)
            row_layout.setSpacing(6)

            swatch = QLabel()
            swatch.setFixedSize(12, 12)
            swatch.setStyleSheet(
                f"background-color: {meta.hex_color}; border: 1px solid #334155; border-radius: 2px;"
            )
            name_lbl = QLabel(meta.label_tr)
            name_lbl.setStyleSheet(f"color: {TEXT_PRIMARY}; font-size: 11px;")

            stats_lbl = QLabel(f"{count_text} · {format_bytes(total_sz)}")
            stats_lbl.setStyleSheet(
                f"color: {TEXT_SECONDARY}; font-family: {MONO_FONT}; font-size: 10px;"
            )

            row_layout.addWidget(swatch)
            row_layout.addWidget(name_lbl)
            row_layout.addStretch()
            row_layout.addWidget(stats_lbl)

            list_item = QListWidgetItem()
            list_item.setSizeHint(row_widget.sizeHint())
            list_item.setData(Qt.ItemDataRole.UserRole, grp.value)
            list_item.setData(Qt.ItemDataRole.UserRole + 1, movable_ids)
            list_item.setData(Qt.ItemDataRole.UserRole + 2, meta.label_tr)
            list_item.setData(Qt.ItemDataRole.UserRole + 3, "group")
            self._list.addItem(list_item)
            self._list.setItemWidget(list_item, row_widget)

    def _on_item_clicked(self, item: QListWidgetItem) -> None:
        item_kind = str(item.data(Qt.ItemDataRole.UserRole + 3) or "group")
        key_val = item.data(Qt.ItemDataRole.UserRole)
        if item_kind == "folder":
            if key_val == "__free__" or self._focused_folder == key_val:
                self._focused_folder = None
                self._list.clearSelection()
            else:
                self._focused_folder = str(key_val)
            self.folder_focused.emit(self._focused_folder)
        else:
            grp = FileGroup(key_val)
            if self._focused_group == grp:
                self._focused_group = None
                self._list.clearSelection()
            else:
                self._focused_group = grp
            self.group_focused.emit(self._focused_group)
