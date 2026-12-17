"""Draggable file group legend panel for filtering and group-level placement."""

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
    QVBoxLayout,
    QWidget,
)

from clustermap.models import DISPLAY_GROUPS, FileEntry, FileGroup, GROUP_META
from clustermap.ui.icons import make_icon
from clustermap.ui.theme import ACCENT, BG_ELEVATED, BORDER_SUBTLE, MONO_FONT, TEXT_PRIMARY, TEXT_SECONDARY, format_bytes

MIME_SELECTION = "application/x-clustermap-selection"


class _DraggableGroupList(QListWidget):
    """QListWidget supporting dragging an entire file group onto the disk map."""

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
        grp_val = item.data(Qt.ItemDataRole.UserRole)
        file_ids = item.data(Qt.ItemDataRole.UserRole + 1) or []
        if not file_ids:
            return
        grp = FileGroup(grp_val)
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
    """Displays color-coded file groups with counts, focus toggle, and drag-to-map."""

    group_focused = Signal(object)  # FileGroup | None

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("PanelCard")
        self._focused_group: FileGroup | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(6)

        header = QHBoxLayout()
        icon_lbl = QLabel()
        icon_lbl.setPixmap(make_icon("layers", ACCENT, 16).pixmap(16, 16))
        title = QLabel("Dosya Grupları (Haritaya Sürükle)")
        title.setObjectName("PanelTitle")
        header.addWidget(icon_lbl)
        header.addWidget(title)
        header.addStretch()
        root.addLayout(header)

        hint = QLabel("Tıklayarak vurgula veya grubu tutup haritada istediğin satıra bırak.")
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

    def update_groups(self, files: list[FileEntry], free_bytes: int) -> None:
        self._list.clear()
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
            self._list.addItem(list_item)
            self._list.setItemWidget(list_item, row_widget)

    def _on_item_clicked(self, item: QListWidgetItem) -> None:
        grp = FileGroup(item.data(Qt.ItemDataRole.UserRole))
        if self._focused_group == grp:
            self._focused_group = None
            self._list.clearSelection()
        else:
            self._focused_group = grp
        self.group_focused.emit(self._focused_group)
