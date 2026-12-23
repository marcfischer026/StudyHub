"""Workspace sidebar: subjects and their lectures."""

from __future__ import annotations

import re
import subprocess

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..recently_deleted import KEEP_DAYS
from ..storage import Lecture, Subject, Workspace
from . import icons
from .platform import floating
from .audio import recordings_from_mime
from .style import ACCENT

ROLE = Qt.ItemDataRole.UserRole
ARCHIVE = "archive"  # ROLE of the Archive header row
DROP_BG = QColor(ACCENT)
GLASS_ROOM = 54  # under the list, for the floating add buttons
DROP_BG.setAlpha(60)  # translucent accent: works in light and dark mode


class _LectureTree(QTreeWidget):
    """Subject/lecture tree that takes recordings dragged from the Recordings panel."""

    recordingsDropped = Signal(list, object)  # list[Path], target Lecture

    def __init__(self):
        super().__init__()
        self.setAcceptDrops(True)
        self._hover: QTreeWidgetItem | None = None

    def _target(self, event) -> Lecture | None:
        paths = recordings_from_mime(event.mimeData())
        item = self.itemAt(event.position().toPoint())
        lecture = item.data(0, ROLE) if item is not None else None
        if not paths or not isinstance(lecture, Lecture):
            return None
        if all(p.parent.parent == lecture.path for p in paths):
            return None  # already there
        return lecture

    def _highlight(self, item: QTreeWidgetItem | None) -> None:
        if self._hover is not None and self._hover is not item:
            self._hover.setBackground(0, QBrush())
        self._hover = item
        if item is not None:
            item.setBackground(0, QBrush(DROP_BG))

    def dragEnterEvent(self, event) -> None:
        if recordings_from_mime(event.mimeData()):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event) -> None:
        target = self._target(event)
        self._highlight(self.itemAt(event.position().toPoint()) if target else None)
        if target is None:
            event.ignore()
        else:
            event.setDropAction(Qt.DropAction.MoveAction)
            event.accept()

    def dragLeaveEvent(self, event) -> None:
        self._highlight(None)

    def dropEvent(self, event) -> None:
        target = self._target(event)
        self._highlight(None)
        if target is None:
            event.ignore()
            return
        paths = recordings_from_mime(event.mimeData())
        event.setDropAction(Qt.DropAction.MoveAction)
        event.accept()
        # Move once the drag has finished: the source list must not be rebuilt mid-drag.
        QTimer.singleShot(0, lambda: self.recordingsDropped.emit(paths, target))


class Sidebar(QWidget):
    lectureSelected = Signal(object)  # Lecture
    subjectSelected = Signal(object)  # Subject
    assignProfessorRequested = Signal(object)  # Subject | Lecture
    lectureDeleted = Signal(object, str)  # Subject, lecture name
    lectureRenamed = Signal(str, object)  # old name, renamed Lecture
    aboutToChange = Signal()  # before a rename/delete moves files on disk
    subjectChanged = Signal(object)  # Subject metadata edited (e.g. abbreviation)
    recordingsDropped = Signal(list, object)  # list[Path], target Lecture
    examDateRequested = Signal(object)  # Subject
    archivedChanged = Signal(object)  # Subject | Lecture just archived or brought back

    def __init__(self, workspace: Workspace, parent=None):
        super().__init__(parent)
        self.workspace = workspace

        self.filter = QLineEdit(placeholderText="Search", objectName="sidebarSearch")
        self.filter.setToolTip("Search subjects & lectures")
        self.filter.addAction(icons.icon("search"), QLineEdit.ActionPosition.LeadingPosition)
        self.filter.setClearButtonEnabled(True)
        self.filter.textChanged.connect(self._apply_filter)

        self.tree = _LectureTree()
        self.tree.recordingsDropped.connect(self.recordingsDropped)
        self.tree.setObjectName("subjectTree")
        self.tree.setHeaderHidden(True)
        self.tree.setIndentation(16)
        self.tree.setRootIsDecorated(False)  # subjects stay expanded; no arrow column
        self.tree.setItemsExpandable(False)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._context_menu)
        self.tree.currentItemChanged.connect(self._on_current_changed)
        self.tree.itemClicked.connect(self._on_clicked)
        self._show_archive = False  # the Archive opens on a click and stays open until closed

        self.empty = QLabel("No subjects yet.\nCreate one for each course you take.", wordWrap=True)
        self.empty.setObjectName("muted")
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)

        # Flat, like the add buttons under a macOS sidebar: push buttons would widen it past half a screen.
        add_subject = QToolButton(objectName="sidebarAction", text="Subject", toolTip="New subject (⌘⇧N)")
        add_subject.clicked.connect(self.new_subject)
        add_lecture = QToolButton(objectName="sidebarAction", text="Lecture", toolTip="New lecture in the selected subject (⌘N)")
        add_lecture.clicked.connect(self.new_lecture)
        for button in (add_subject, add_lecture):
            button.setIcon(icons.icon("plus"))
            button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)

        buttons = QHBoxLayout()
        buttons.addWidget(add_subject)
        buttons.addWidget(add_lecture)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.addWidget(self.filter)
        layout.addWidget(self.tree, 1)
        layout.addWidget(self.empty, 1)
        layout.addLayout(buttons)
        self._glass = None
        if floating.available():
            # macOS 26: the add buttons float in a Liquid Glass capsule, like the players' controls.
            for button in (add_subject, add_lecture):
                button.hide()
            layout.addSpacing(GLASS_ROOM)  # the list ends above the capsule: its last row stays reachable
            self._glass = floating.attach(
                self,
                [
                    floating.Button("plus", add_subject, keep=floating.MUST, label="Subject"),
                    floating.DIVIDER,
                    floating.Button("plus", add_lecture, keep=floating.MUST, label="Lecture"),
                ],
            )

        self.refresh()

    # --- tree ---------------------------------------------------------------

    def refresh(self, select: Subject | Lecture | None = None) -> None:
        self.tree.blockSignals(True)
        self.tree.clear()
        subjects = self.workspace.subjects()
        self.empty.setVisible(not subjects)
        self.tree.setVisible(bool(subjects))
        if select is not None and (select.archived or isinstance(select, Lecture) and select.subject.archived):
            self._show_archive = True  # what is to be selected must be in sight
        archived: list[Subject | Lecture] = []
        items: list[QTreeWidgetItem] = []
        for subject in subjects:
            if subject.archived:
                archived.append(subject)
                continue
            lectures = subject.lectures()
            s_item = self._subject_item(subject, [lec for lec in lectures if not lec.archived])
            self.tree.addTopLevelItem(s_item)
            items.append(s_item)
            archived += [lec for lec in lectures if lec.archived]
        self.tree.expandAll()
        self._archive_item = None
        if archived:
            header = QTreeWidgetItem([f"Archive ({len(archived)})"])
            header.setData(0, ROLE, ARCHIVE)
            header.setToolTip(0, "Archived subjects and lectures: kept on disk and in exports, out of the way. Click to show or hide.")
            header.setFlags(Qt.ItemFlag.ItemIsEnabled)  # a header, not something to open
            header.setForeground(0, self.palette().placeholderText())
            self.tree.addTopLevelItem(header)
            for obj in archived:
                if isinstance(obj, Subject):
                    child = self._subject_item(obj, obj.lectures())
                else:
                    child = self._lecture_item(obj, self._lecture_text(obj, True))
                header.addChild(child)
                items.append(child)
                child.setExpanded(True)
            self._archive_item = header
        self.tree.blockSignals(False)
        self._apply_filter(self.filter.text())
        target = self._find(items, select) if select is not None else None
        if target is not None:
            self.tree.setCurrentItem(target)

    def _subject_item(self, subject: Subject, lectures: list[Lecture]) -> QTreeWidgetItem:
        item = QTreeWidgetItem([subject.name])
        item.setToolTip(0, subject.name)  # long names end in "…" in the tree
        item.setIcon(0, icons.icon("archive" if subject.archived else "library"))
        item.setData(0, ROLE, subject)
        font = item.font(0)
        font.setBold(True)
        item.setFont(0, font)
        for lecture in lectures:
            item.addChild(self._lecture_item(lecture))
        return item

    @staticmethod
    def _lecture_text(lecture: Lecture, alone_in_archive: bool) -> str:
        """In the Archive a lecture whose subject is still in use says which subject it is from."""
        return f"{lecture.name} · {lecture.subject.name}" if alone_in_archive else lecture.name

    @staticmethod
    def _lecture_item(lecture: Lecture, text: str = "") -> QTreeWidgetItem:
        item = QTreeWidgetItem([text or lecture.name])
        item.setToolTip(0, text or lecture.name)
        item.setIcon(0, icons.icon("audio-lines") if lecture.audio_files() else icons.icon("notebook-pen"))
        item.setData(0, ROLE, lecture)
        return item

    @staticmethod
    def _find(items: list[QTreeWidgetItem], select: Subject | Lecture) -> QTreeWidgetItem | None:
        stack = list(items)
        while stack:
            item = stack.pop()
            obj = item.data(0, ROLE)
            if type(obj) is type(select) and obj.path == select.path:
                return item
            stack += [item.child(i) for i in range(item.childCount())]
        return None

    def _all_items(self) -> list[QTreeWidgetItem]:
        found, stack = [], [self.tree.topLevelItem(i) for i in range(self.tree.topLevelItemCount())]
        while stack:
            item = stack.pop()
            found.append(item)
            stack += [item.child(i) for i in range(item.childCount())]
        return found

    def _on_clicked(self, item: QTreeWidgetItem, _column: int) -> None:
        if item is self._archive_item:
            self._show_archive = not self._show_archive
            self._apply_filter(self.filter.text())

    def update_icons(self) -> None:
        """Lecture icons again after recordings moved: a waveform with recordings, a notebook without."""
        for item in self._all_items():
            lecture = item.data(0, ROLE)
            if isinstance(lecture, Lecture) and lecture.path.exists():
                text = self._lecture_text(lecture, item.parent() is not None and item.parent() is self._archive_item)
                item.setText(0, text)
                item.setToolTip(0, text)
                item.setIcon(0, icons.icon("audio-lines") if lecture.audio_files() else icons.icon("notebook-pen"))

    def select_by_name(self, subject_name: str, lecture_name: str) -> None:
        subject = self.workspace.subject(subject_name) if subject_name else None
        lecture = subject.lecture(lecture_name) if subject and lecture_name else None
        if lecture or subject:
            self.refresh(select=lecture or subject)

    def current_subject(self) -> Subject | None:
        item = self.tree.currentItem()
        if item is None:
            return None
        obj = item.data(0, ROLE)
        return obj.subject if isinstance(obj, Lecture) else obj if isinstance(obj, Subject) else None

    def _on_current_changed(self, current: QTreeWidgetItem | None, _previous) -> None:
        if current is None:
            return
        obj = current.data(0, ROLE)
        if obj == ARCHIVE:
            return
        if isinstance(obj, Lecture):
            self.lectureSelected.emit(obj)
        else:
            self.subjectSelected.emit(obj)

    def _apply_filter(self, text: str) -> None:
        needle = text.lower().strip()

        def visit(item: QTreeWidgetItem, parent_hit: bool) -> bool:
            hit = parent_hit or needle in item.text(0).lower()
            children = [visit(item.child(i), hit) for i in range(item.childCount())]  # every child, no short cut
            visible = not needle or hit or any(children)
            item.setHidden(not visible)
            return visible

        for i in range(self.tree.topLevelItemCount()):
            item = self.tree.topLevelItem(i)
            if item is self._archive_item:
                hits = [visit(item.child(j), False) for j in range(item.childCount())]
                item.setHidden(bool(needle) and not any(hits))
                opened = self._show_archive or bool(needle)  # a search looks in the Archive too
                item.setExpanded(opened)
                item.setIcon(0, icons.icon("chevron-down" if opened else "chevron-right"))
            else:
                visit(item, False)

    # --- actions ------------------------------------------------------------

    def new_subject(self) -> Subject | None:
        name, ok = QInputDialog.getText(self, "New Subject", "Subject name (e.g. Corporate Finance):")
        if ok and name.strip():
            try:
                subject = self.workspace.create_subject(name.strip())
            except (FileExistsError, ValueError) as exc:
                QMessageBox.warning(self, "New Subject", str(exc))
                return None
            self.refresh(select=subject)
            return subject
        return None

    def new_lecture(self) -> None:
        subject = self.current_subject() or self._only_subject() or self.new_subject()
        if subject is None:
            return
        default = f"Lecture {len(subject.lectures()) + 1}"
        name, ok = QInputDialog.getText(self, "New Lecture", f"Lecture name in {subject.name}:", text=default)
        if ok and name.strip():
            try:
                lecture = subject.create_lecture(name.strip())
            except (FileExistsError, ValueError) as exc:
                QMessageBox.warning(self, "New Lecture", str(exc))
                return
            self.refresh(select=lecture)

    def _only_subject(self) -> Subject | None:
        subjects = self.workspace.active_subjects()
        return subjects[0] if len(subjects) == 1 else None

    def _context_menu(self, pos) -> None:
        item = self.tree.itemAt(pos)
        menu = QMenu(self)
        if item is None or item is self._archive_item:
            menu.addAction("New Subject…", self.new_subject)
        else:
            obj = item.data(0, ROLE)
            if isinstance(obj, Subject):
                menu.addAction("New Lecture…", self.new_lecture)
            menu.addAction("Rename…", lambda: self._rename(obj))
            if isinstance(obj, Subject):
                menu.addAction(f"Abbreviation ({obj.short_name})…", lambda: self._set_abbreviation(obj))
                menu.addAction("Exam date…", lambda: self.examDateRequested.emit(obj))
            menu.addAction("Assign Professor…", lambda: self.assignProfessorRequested.emit(obj))
            menu.addAction("Reveal in Finder", lambda: subprocess.run(["open", str(obj.path)]))
            menu.addSeparator()
            if obj.archived:
                menu.addAction(icons.icon("archive"), "Restore from Archive", lambda: self._set_archived(obj, False))
            elif not (isinstance(obj, Lecture) and obj.subject.archived):  # its subject is in the Archive already
                menu.addAction(icons.icon("archive"), "Archive", lambda: self._set_archived(obj, True))
            menu.addAction("Delete…", lambda: self._delete(obj))
        menu.exec(self.tree.viewport().mapToGlobal(pos))

    def _set_archived(self, obj: Subject | Lecture, archived: bool) -> None:
        """Only a flag in its JSON: files, notes and study data stay where they are."""
        try:
            obj.set_archived(archived)
        except OSError as exc:
            QMessageBox.warning(self, "Archive", str(exc))
            return
        self.refresh(select=None if archived else obj)
        self.archivedChanged.emit(obj)

    def _set_abbreviation(self, subject: Subject) -> None:
        text, ok = QInputDialog.getText(
            self,
            "Abbreviation",
            f"Short code for “{subject.name}”, used to name recordings\n(e.g. BWL → “BWL 2026-10-28 15.30”):",
            text=subject.short_name,
        )
        if ok:
            code = re.sub(r"[^\w-]", "", text.strip())[:12]
            subject.update_meta(short_name=code)  # empty → derived from the name again
            self.subjectChanged.emit(subject)

    def _rename(self, obj: Subject | Lecture) -> None:
        name, ok = QInputDialog.getText(self, "Rename", "New name:", text=obj.name)
        if not ok or not name.strip() or name.strip() == obj.name:
            return
        self.aboutToChange.emit()
        try:
            if isinstance(obj, Lecture):
                old_name = obj.name
                renamed = obj.subject.rename_lecture(obj, name.strip())
                self.lectureRenamed.emit(old_name, renamed)
            else:
                renamed = self.workspace.rename_subject(obj, name.strip())
        except (FileExistsError, ValueError, OSError) as exc:
            QMessageBox.warning(self, "Rename", str(exc))
            return
        self.refresh(select=renamed)

    def _delete(self, obj: Subject | Lecture) -> None:
        kind = "lecture" if isinstance(obj, Lecture) else "subject and all its lectures"
        answer = QMessageBox.question(
            self,
            "Delete",
            f"Delete the {kind} “{obj.name}”?\nIt stays in File → Recently Deleted for {KEEP_DAYS} days.",
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self.aboutToChange.emit()
        if isinstance(obj, Lecture):
            obj.subject.delete_lecture(obj)
            self.lectureDeleted.emit(obj.subject, obj.name)
        else:
            self.workspace.delete_subject(obj)
            self.lectureDeleted.emit(obj, "")  # the window must let go of an open lecture in it
        self.refresh()
