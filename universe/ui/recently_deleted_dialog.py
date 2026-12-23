"""File → Recently Deleted: what was deleted in the last weeks, to restore or let go."""

from __future__ import annotations

from PySide6.QtCore import QFile, Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
)

from .. import recently_deleted as bin_
from ..storage import Workspace

ROLE = Qt.ItemDataRole.UserRole


def move_to_trash(path: str) -> bool:
    return bool(QFile.moveToTrash(path))


class RecentlyDeletedDialog(QDialog):
    restored = Signal(list)  # [(Entry, the Subject or Lecture it is in now, or None)]

    def __init__(self, workspace: Workspace, parent=None):
        super().__init__(parent)
        self.workspace = workspace
        self.setWindowTitle("Recently Deleted")
        self.resize(720, 420)
        self.intro = QLabel(wordWrap=True)
        self.list = QTreeWidget(rootIsDecorated=False, uniformRowHeights=True)
        self.list.setHeaderLabels(["Name", "Kind", "From", "Deleted", "Days left"])
        self.list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.list.header().setStretchLastSection(False)
        for column in range(5):
            stretch = column in (0, 2)
            self.list.header().setSectionResizeMode(
                column, QHeaderView.ResizeMode.Stretch if stretch else QHeaderView.ResizeMode.ResizeToContents)
        self.list.itemSelectionChanged.connect(self._update_buttons)
        self.list.itemDoubleClicked.connect(lambda *_: self.restore_selected())
        self.restore_btn = QPushButton("Restore", objectName="primaryButton")
        self.restore_btn.clicked.connect(self.restore_selected)
        self.trash_btn = QPushButton("Move to macOS Trash")
        self.trash_btn.setToolTip("Frees nothing yet: the space is free once you empty the Trash in Finder")
        self.trash_btn.clicked.connect(self.discard_selected)
        close = QPushButton("Close")
        close.clicked.connect(self.reject)
        for button in (self.restore_btn, self.trash_btn, close):
            button.setAutoDefault(False)
        buttons = QHBoxLayout()
        buttons.addWidget(self.trash_btn)
        buttons.addStretch(1)
        buttons.addWidget(close)
        buttons.addWidget(self.restore_btn)
        layout = QVBoxLayout(self)
        layout.addWidget(self.intro)
        layout.addWidget(self.list, 1)
        layout.addLayout(buttons)
        self.refresh()

    def refresh(self) -> None:
        self.list.clear()
        for entry in bin_.entries(self.workspace.root):
            item = QTreeWidgetItem(
                [entry.name, entry.kind.capitalize(), entry.where, f"{entry.deleted:%d.%m.%Y %H:%M}", str(entry.days_left())])
            item.setData(0, ROLE, entry)
            item.setToolTip(0, entry.name)
            item.setToolTip(2, entry.where)
            self.list.addTopLevelItem(item)
        kept = f"for {bin_.KEEP_DAYS} days, then it moves to the macOS Trash."
        self.intro.setText(f"What you delete stays here {kept}" if self.list.topLevelItemCount()
                           else f"Nothing deleted lately. What you delete will stay here {kept}")
        self._update_buttons()

    def _update_buttons(self) -> None:
        some = bool(self.list.selectedItems())
        self.restore_btn.setEnabled(some)
        self.trash_btn.setEnabled(some)

    def _selected(self) -> list[bin_.Entry]:
        # Subjects before lectures before files: what is inside finds its place again.
        order = (bin_.PROFESSOR, bin_.SUBJECT, bin_.LECTURE)
        found = [item.data(0, ROLE) for item in self.list.selectedItems()]
        return sorted(found, key=lambda e: order.index(e.kind) if e.kind in order else len(order))

    def restore_selected(self) -> None:
        done, problems = [], []
        for entry in self._selected():
            try:
                done.append((entry, bin_.restore(entry, self.workspace)))
            except (bin_.RestoreError, OSError) as exc:
                problems.append(str(exc))
        self.refresh()
        if done:
            self.restored.emit(done)
        if problems:
            QMessageBox.warning(self, "Recently Deleted", "\n\n".join(problems))

    def discard_selected(self) -> None:
        refused = [entry.name for entry in self._selected() if not bin_.discard(entry, move_to_trash)]
        self.refresh()
        if refused:
            QMessageBox.warning(self, "Recently Deleted", "Could not move to the Trash:\n" + "\n".join(refused))
