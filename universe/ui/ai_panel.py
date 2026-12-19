"""Study pane: Practice, Guide, Tutor, Progress, Search and the Claude round trip.

The tabs follow the learning loop: recall first (Practice), then read up on what was missed
(Guide), ask about what is still unclear (Tutor), see where you stand (Progress). Claude, the
chore that feeds all of them, comes last.

It binds to the subject, not to a lecture: everything here works with no lecture open.
"""

from __future__ import annotations

import re
from pathlib import Path

from PySide6.QtCore import QFileSystemWatcher, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ..professors import ProfessorStore
from ..services.timestamps import TIMESTAMP_RE, stamp_seconds
from ..services.vector_index import Hit
from ..storage import Lecture, Subject
from ..config import Settings
from .claude_panel import ClaudePanel
from .guide_panel import GuidePanel
from .practice_panel import PracticePanel
from .progress_panel import ProgressPanel
from .segmented import SegmentedTabs
from .tutor_panel import TutorPanel

ROLE = Qt.ItemDataRole.UserRole
DOCUMENT_SOURCES = ("slides", "exams", "exercises")  # a hit's source is the folder of its PDF



WATCHED_FILES = ("events.jsonl", "knowledge.json")
EXTERNAL_SETTLE_MS = 600  # a reply writes several times; refresh once it is quiet

class AIPanel(QWidget):
    searchRequested = Signal(str, bool)  # query, this lecture only
    hitActivated = Signal(object)  # Hit
    sourceActivated = Signal(dict)  # a durable source to jump to
    status = Signal(str)  # for the status bar
    replyImported = Signal()
    conversionsImported = Signal()

    def __init__(self, professors: ProfessorStore, parent=None, settings: Settings | None = None):
        super().__init__(parent)
        self.subject: Subject | None = None
        self.lecture: Lecture | None = None
        self.professors = professors

        self.claude = ClaudePanel(professors, settings=settings)
        self.practice = PracticePanel(settings=settings)
        self.guide = GuidePanel(professors)
        self.progress = ProgressPanel(professors)
        self.tutor = TutorPanel(settings=settings)
        self.tabs = QTabWidget()
        for widget, title, tip in (
            (self.practice, "Practice", "Answer questions picked for today: recalling beats rereading"),
            (self.guide, "Guide", "Read up: what each topic and lecture asks of you, with sources"),
            (self.tutor, "Tutor", "Ask the local AI about anything still unclear"),
            (self.progress, "Progress", "Where you stand, topic by topic"),
            (self._build_search_tab(), "Search", "Find a passage in transcripts, slides and notes"),
            (self.claude, "Claude", "Send the subject to Claude and bring its reply back in"),
        ):
            self.tabs.setTabToolTip(self.tabs.addTab(widget, title), tip)

        for panel in (self.tutor, self.claude, self.practice, self.guide, self.progress):
            panel.status.connect(self.status)
        self.tutor.hitActivated.connect(self.hitActivated)
        for panel in (self.claude, self.practice, self.guide):
            panel.sourceActivated.connect(self.sourceActivated)
        self.claude.replyImported.connect(self._on_reply_imported)
        self.claude.conversionsImported.connect(self.conversionsImported)
        self.practice.answered.connect(self._on_answered)
        # One break rhythm for all learning: practice answers count for the Tutor's focus timer too.
        self.practice.attempted.connect(self.tutor.note_practice)
        self.practice.active.connect(self.tutor.note_active)
        # The focus bar's answer count and attention follow each practice answer (connected after the tutor).
        self.practice.attempted.connect(lambda _right: self._render_break_strip())
        self.practice.active.connect(self._render_break_strip)
        self.practice.setupRequested.connect(self.show_export)
        self.guide.changed.connect(self.refresh)
        self.progress.examChanged.connect(self.refresh_except_progress)
        self.progress.practiseTopic.connect(self.practise_topic)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 8, 4, 4)
        self.tab_bar = SegmentedTabs(self.tabs)
        self.break_strip = self._build_break_strip()
        layout.addWidget(self.tab_bar)
        layout.addWidget(self.break_strip)
        layout.addWidget(self.tabs)
        self.tutor.focusChanged.connect(self._render_break_strip)
        self.tutor._clock.timeout.connect(self._render_break_strip)  # the countdown of a break
        self.tabs.currentChanged.connect(lambda _i: self._render_break_strip())
        self.set_scope(None, None)

    def _build_break_strip(self) -> QFrame:
        """The Tutor's break, shown above the other tabs: the rhythm holds wherever the student learns.
        On the Practice tab it is the whole focus bar, for the whole sitting: block, break and attention."""
        strip = QFrame(objectName="tutorFocus")
        self.break_label = QLabel(wordWrap=True)
        self.break_label.setTextFormat(Qt.TextFormat.RichText)
        self.strip_take = QPushButton("Take a break")
        self.strip_take.clicked.connect(self.tutor.take_break)
        self.strip_snooze = QPushButton("5 more minutes")
        self.strip_snooze.clicked.connect(self.tutor.snooze_break)
        self.strip_back = QPushButton("I'm back", objectName="primaryButton")
        self.strip_back.clicked.connect(self.tutor.back_quietly)
        row = QHBoxLayout(strip)
        row.setContentsMargins(10, 4, 10, 4)
        row.addWidget(self.break_label, 1)
        for button in (self.strip_take, self.strip_snooze, self.strip_back):
            row.addWidget(button)
        strip.setVisible(False)
        return strip

    def _render_break_strip(self) -> None:
        state = self.tutor.timer.state
        current = self.tabs.currentWidget()
        practising = current is self.practice and self.tutor.focus_visible()
        show = practising or (current is not self.tutor and state in ("due", "break", "back"))
        self.break_strip.setVisible(show)
        if not show:
            return
        self.break_label.setText(self.tutor.strip_text() if practising else self.tutor.break_text())
        self.strip_take.setVisible(state == "due" or (practising and state == "focus"))
        self.strip_snooze.setVisible(state == "due")
        self.strip_back.setVisible(state in ("break", "back"))

    def _build_search_tab(self) -> QWidget:
        tab = QWidget()
        self.query = QLineEdit(placeholderText="Ask or search across transcripts, slides and notes…", objectName="searchField")
        self.query.returnPressed.connect(self._search)
        self.scope = QComboBox()
        self.scope.addItems(["Whole subject", "This lecture"])
        go = QPushButton("Search")
        go.clicked.connect(self._search)
        self.results = QListWidget()
        self.results.setWordWrap(True)
        self.results.itemActivated.connect(lambda item: self.hitActivated.emit(item.data(ROLE)))
        self.results.itemDoubleClicked.connect(lambda item: self.hitActivated.emit(item.data(ROLE)))

        row = QHBoxLayout()
        row.addWidget(self.scope, 1)
        row.addWidget(go)
        layout = QVBoxLayout(tab)
        layout.addWidget(self.query)
        layout.addLayout(row)
        layout.addWidget(self.results, 1)
        layout.addWidget(QLabel("<span style='color:gray'>Double-click a result to jump to the slide or audio.</span>", wordWrap=True))
        return tab

    # --- binding ------------------------------------------------------------

    def _watch(self, subject: Subject | None) -> None:
        """Claude saves over MCP from another process: follow the subject's study files, so new
        answers and objectives show without closing and reopening the subject."""
        if not hasattr(self, "_watcher"):
            self._watcher = QFileSystemWatcher(self)
            self._settle = QTimer(self, singleShot=True, interval=EXTERNAL_SETTLE_MS)
            self._settle.timeout.connect(self._on_external_change)
            self._watcher.fileChanged.connect(lambda _path: self._settle.start())
            self._watcher.directoryChanged.connect(lambda _path: self._settle.start())
        old = self._watcher.files() + self._watcher.directories()
        if old:
            self._watcher.removePaths(old)
        if subject is None:
            return
        folder = Path(subject.study_dir)
        paths = [str(folder)] if folder.is_dir() else []
        paths += [str(folder / name) for name in WATCHED_FILES if (folder / name).exists()]
        if paths:
            self._watcher.addPaths(paths)

    def _on_external_change(self) -> None:
        if self.subject is None:
            return
        self._watch(self.subject)  # a file replaced on save drops out of the watcher: add it again
        self.refresh()

    def set_scope(self, subject: Subject | None, lecture: Lecture | None) -> None:
        if (subject.path if subject else None) != (self.subject.path if self.subject else None):
            self.results.clear()
            self._watch(subject)
        self.subject, self.lecture = subject, lecture
        self.tabs.setEnabled(subject is not None)
        self.tab_bar.setEnabled(subject is not None)
        for panel in (self.tutor, self.claude, self.practice, self.guide, self.progress):
            panel.set_scope(subject, lecture)

    def refresh(self) -> None:
        """Something the tabs read changed; each re-reads once it is on screen."""
        for panel in (self.tutor, self.claude, self.practice, self.guide, self.progress):
            panel.mark_changed()

    def mark_stale(self) -> None:
        """Notes were saved: the tabs re-read once they are looked at again, not right now."""
        for panel in (self.tutor, self.claude, self.practice, self.guide, self.progress):
            panel.mark_stale()

    def refresh_except_progress(self) -> None:
        for panel in (self.tutor, self.claude, self.practice, self.guide):
            panel.mark_changed()

    def set_events(self, events: list) -> None:
        self.progress.set_events(events)

    def _on_reply_imported(self) -> None:
        for panel in (self.tutor, self.practice, self.guide, self.progress):
            panel.mark_changed()
        self.replyImported.emit()

    def _on_answered(self) -> None:
        for panel in (self.guide, self.progress):
            panel.mark_changed()

    def practise_today(self) -> None:
        self.tabs.setCurrentWidget(self.practice)
        if not self.practice.in_session:
            self.practice.start("today")

    def practise_topic(self, topic: str) -> None:
        self.tabs.setCurrentWidget(self.practice)
        self.practice.start("topic", topic=topic)

    def show_export(self) -> None:
        self.tabs.setCurrentWidget(self.claude)

    def show_import(self) -> None:
        self.tabs.setCurrentWidget(self.claude)
        self.claude.show_import()

    # --- search -------------------------------------------------------------

    def _search(self) -> None:
        if self.query.text().strip():
            self.results.clear()
            self.results.addItem("Searching…")
            self.searchRequested.emit(self.query.text().strip(), self.scope.currentIndex() == 1)

    def show_results(self, hits: list[Hit]) -> None:
        self.results.clear()
        if not hits:
            self.results.addItem("No results. (Tools → Rebuild Search Index if you just added material.)")
            return
        for hit in hits:
            snippet = re.sub(r"\s+", " ", hit.text)[:240]
            item = QListWidgetItem(f"[{hit.lecture or 'Whole subject'} · {hit.source} · {hit.ref}]  {hit.score:.2f}\n{snippet}")
            item.setData(ROLE, hit)
            self.results.addItem(item)


def hit_target(hit: Hit) -> tuple[str, str, float] | None:
    """For a transcript hit: (kind, audio stem, seconds); for a PDF: (its folder, pdf, page)."""
    if hit.source == "transcript":
        match = TIMESTAMP_RE.search(hit.ref)
        if match:
            return "audio", hit.ref[: match.start()].strip(), float(stamp_seconds(match))
    if hit.source in DOCUMENT_SOURCES:
        match = re.match(r"(.+) p\.(\d+)$", hit.ref)
        if match:
            return hit.source, match.group(1), float(match.group(2))
    return None
