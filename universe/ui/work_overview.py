"""Work overview: what runs, what waits and what is still open, all in one place, and editable.

Three parts: the queue (cancel, do next), everything still open across all subjects (run now,
leave out, open the lecture) and who handles each kind of work (Settings → Automation).
"Leave out" puts an item into ``Settings.work_ignored``: no automatic run and no MCP request
touches it until it is included again.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QProgressBar,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
)

from ..config import Settings
from ..services import backlog, local_conversion
from ..storage import Lecture, Subject, Workspace
from .jobs import JobManager, _fmt_time
from .workers import Worker, run

KINDS = {"transcribe": "Transcribe", "sort": "Filter chatter", "pdf": "PDF → Markdown"}


@dataclass
class OpenItem:
    kind: str  # "transcribe" | "sort" | "pdf"
    subject: Subject
    label: str
    key: str  # backlog.*_key, what Settings.work_ignored holds
    job_key: tuple  # the JobManager key while it is queued
    lecture: Lecture | None = None
    payload: Any = None  # audio Path, stem or PdfWork


def handler(settings: Settings, kind: str) -> str:
    """Who takes care of ``kind`` of work, in words."""
    if kind == "transcribe":
        return "This Mac, automatically" if settings.auto_transcribe else "Manual"
    mode = settings.sort_handler if kind == "sort" else settings.pdf_handler
    if kind == "pdf" and mode == "local" and not local_conversion.installed():
        return "Claude (MCP) — converters not installed"
    return {"local": "This Mac, automatically" if kind == "pdf" else "Local AI, automatically", "mcp": "Claude (MCP)", "manual": "Manual"}[mode]


def find_open(workspace: Workspace) -> list[OpenItem]:
    """Every recording, transcript and PDF still waiting, in all subjects. Blocking: call off the UI thread."""
    items: list[OpenItem] = []
    work = backlog.find(workspace)
    for path in work.untranscribed:
        lecture = Lecture(Subject(path.parents[3]), path.parents[1])
        items.append(OpenItem("transcribe", lecture.subject, f"{lecture.name} › {path.stem}", backlog.transcribe_key(path), ("transcribe", str(path)), lecture, path))
    for lecture, stem in work.unsorted:
        items.append(OpenItem("sort", lecture.subject, f"{lecture.name} › {stem}", backlog.sort_key(lecture, stem), ("classify", str(lecture.path), stem), lecture, stem))
    for pdf in backlog.unconverted_pdfs(workspace):
        pages = pdf.missing + len(pdf.recheck)
        items.append(OpenItem("pdf", pdf.subject, f"{pdf.title} ({pages} page{'s' * (pages != 1)})", backlog.pdf_key(pdf.subject, pdf.key), ("convert", str(pdf.subject.path), pdf.key), None, pdf))
    return items


class WorkOverview(QDialog):
    def __init__(
        self,
        jobs: JobManager,
        settings: Settings,
        workspace: Workspace,
        run_item: Callable[[OpenItem], bool],
        open_item: Callable[[OpenItem], None],
        parent=None,
    ):
        super().__init__(parent)
        self.setWindowTitle("Work overview")
        self.setMinimumSize(760, 560)
        self.jobs, self.settings, self.workspace = jobs, settings, workspace
        self._run_item, self._open_item = run_item, open_item
        self.items: list[OpenItem] = []
        self._scan: Worker | None = None
        self._finished_seen = None

        self.status = QLabel(wordWrap=True)
        self.pause_btn = QPushButton("Pause all", autoDefault=False)
        self.pause_btn.clicked.connect(self._toggle_pause)
        self.bar = QProgressBar(maximum=100)
        head = QHBoxLayout()
        head.addWidget(self.status, 1)
        head.addWidget(self.pause_btn)

        queue_title = QLabel("Running and waiting")
        queue_title.setObjectName("cardTitle")
        self.queue = QTreeWidget(columnCount=3, rootIsDecorated=False)
        self.queue.setHeaderLabels(["Job", "State", "Progress"])
        self.queue.setSelectionMode(QTreeWidget.SelectionMode.ExtendedSelection)
        self.queue.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.queue.setMaximumHeight(170)
        self.queue.itemSelectionChanged.connect(self._update_buttons)
        self.cancel_btn = QPushButton("Cancel", autoDefault=False)
        self.cancel_btn.clicked.connect(self._cancel)
        self.next_btn = QPushButton("Do next", autoDefault=False)
        self.next_btn.setToolTip("Move the selected waiting job to the front of the queue")
        self.next_btn.clicked.connect(self._do_next)
        queue_buttons = QHBoxLayout()
        queue_buttons.addWidget(self.next_btn)
        queue_buttons.addWidget(self.cancel_btn)
        queue_buttons.addStretch()

        open_title = QLabel("Still open")
        open_title.setObjectName("cardTitle")
        self.open_summary = QLabel()
        self.open_summary.setObjectName("muted")
        self.tree = QTreeWidget(columnCount=4, rootIsDecorated=False)
        self.tree.setHeaderLabels(["Task", "Subject", "Item", "Handled by"])
        self.tree.setSelectionMode(QTreeWidget.SelectionMode.ExtendedSelection)
        self.tree.header().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.tree.setAlternatingRowColors(True)
        self.tree.itemSelectionChanged.connect(self._update_buttons)
        self.tree.itemDoubleClicked.connect(lambda *_: self._open())
        self.run_btn = QPushButton("Run now on this Mac", autoDefault=False)
        self.run_btn.clicked.connect(self._run_selected)
        self.ignore_btn = QPushButton("Leave out", autoDefault=False)
        self.ignore_btn.setToolTip("Skip the selected items: no automatic run and no request to Claude, until you include them again")
        self.ignore_btn.clicked.connect(lambda: self._set_ignored(True))
        self.include_btn = QPushButton("Include again", autoDefault=False)
        self.include_btn.clicked.connect(lambda: self._set_ignored(False))
        self.open_btn = QPushButton("Open lecture", autoDefault=False)
        self.open_btn.setToolTip("Go to the lecture, e.g. to sort the transcript by hand in the Transcript panel")
        self.open_btn.clicked.connect(self._open)
        self.rescan_btn = QPushButton("Look again", autoDefault=False)
        self.rescan_btn.clicked.connect(self.scan)
        open_buttons = QHBoxLayout()
        for button in (self.run_btn, self.ignore_btn, self.include_btn, self.open_btn):
            open_buttons.addWidget(button)
        open_buttons.addStretch()
        open_buttons.addWidget(self.rescan_btn)

        self.history = QLabel(wordWrap=True)
        self.history.setObjectName("muted")
        hint = QLabel("Who handles what is set in Settings → Automation.", wordWrap=True)
        hint.setObjectName("muted")

        layout = QVBoxLayout(self)
        layout.addLayout(head)
        layout.addWidget(self.bar)
        layout.addWidget(queue_title)
        layout.addWidget(self.queue)
        layout.addLayout(queue_buttons)
        layout.addWidget(open_title)
        layout.addWidget(self.open_summary)
        layout.addWidget(self.tree, 1)
        layout.addLayout(open_buttons)
        layout.addWidget(self.history)
        layout.addWidget(hint)

        jobs.changed.connect(self.refresh_queue)
        self.refresh_queue()
        self.scan()

    # --- queue ----------------------------------------------------------------

    def _selected_jobs(self):
        return [i.data(0, Qt.ItemDataRole.UserRole) for i in self.queue.selectedItems()]

    def refresh_queue(self) -> None:
        jobs = self.jobs
        selected = {id(j) for j in self._selected_jobs()}
        self.queue.clear()
        for job in [j for j in (jobs.current, *jobs.queue) if j is not None]:
            state = job.status if job is jobs.current else "waiting"
            if job is jobs.current:
                pct = f"{job.progress}%" + (f" · about {_fmt_time(job.eta())} left" if job.eta() else "")
            else:
                pct = ""
            row = QTreeWidgetItem([job.title, state, pct])
            row.setData(0, Qt.ItemDataRole.UserRole, job)
            self.queue.addTopLevelItem(row)
            row.setSelected(id(job) in selected)
        if jobs.paused:
            self.status.setText({"manual": "Paused by you.", "battery": "Paused: battery low.", "unplugged": "Paused: on battery."}.get(jobs.pause_reason, "Paused."))
        elif jobs.current:
            self.status.setText(f"Working on: {jobs.current.title}")
        else:
            self.status.setText("Nothing running.")
        self.bar.setVisible(jobs.current is not None)
        self.bar.setValue(jobs.current.progress if jobs.current else 0)
        self.pause_btn.setText("Resume" if jobs.paused else "Pause all")
        done = [f"{'✓' if j.status == 'done' else '✗' if j.status == 'failed' else '–'} {j.title}" for j in jobs.history]
        self.history.setText("Recent: " + " · ".join(done) if done else "")
        self.history.setVisible(bool(done))
        newest = jobs.history[0].id if jobs.history else None
        if newest != self._finished_seen:  # a job ended: what is open has changed
            first = self._finished_seen is None
            self._finished_seen = newest
            if not first:
                QTimer.singleShot(1500, self, self.scan)
        self._mark_queued()
        self._update_buttons()

    def _toggle_pause(self) -> None:
        self.jobs.resume() if self.jobs.paused else self.jobs.pause("manual")

    def _cancel(self) -> None:
        for job in self._selected_jobs():
            self.jobs.cancel(job)

    def _do_next(self) -> None:
        for job in reversed(self._selected_jobs()):
            self.jobs.prioritize(job)

    # --- open work -------------------------------------------------------------

    def scan(self) -> None:
        if self._scan is not None:
            return
        self.open_summary.setText("Looking through all subjects…")
        self.rescan_btn.setEnabled(False)
        worker = self._scan = Worker(find_open, self.workspace)
        worker.setAutoDelete(False)
        worker.signals.finished.connect(self._scanned)
        worker.signals.failed.connect(lambda message: self._scanned([], message))
        run(worker)

    def _scanned(self, items: list[OpenItem], error: str = "") -> None:
        self._scan = None
        self.rescan_btn.setEnabled(True)
        self.items = items
        self._fill(error)

    def _fill(self, error: str = "") -> None:
        ignored = set(self.settings.work_ignored)
        self.tree.clear()
        for item in self.items:
            row = QTreeWidgetItem([KINDS[item.kind], item.subject.name, item.label, handler(self.settings, item.kind)])
            row.setData(0, Qt.ItemDataRole.UserRole, item)
            if item.key in ignored:
                row.setText(3, "Left out")
                for column in range(4):
                    row.setForeground(column, self.palette().mid())
            self.tree.addTopLevelItem(row)
        for column in (0, 1, 3):
            self.tree.resizeColumnToContents(column)
        waiting = sum(1 for i in self.items if i.key not in ignored)
        left_out = len(self.items) - waiting
        if error:
            self.open_summary.setText(f"Could not look: {error}")
        elif not self.items:
            self.open_summary.setText("Nothing open: everything is transcribed, sorted and converted.")
        else:
            self.open_summary.setText(f"{waiting} open" + (f", {left_out} left out" if left_out else "") + ".")
        self._mark_queued()
        self._update_buttons()

    def _mark_queued(self) -> None:
        ignored = set(self.settings.work_ignored)
        for index in range(self.tree.topLevelItemCount()):
            row = self.tree.topLevelItem(index)
            item: OpenItem = row.data(0, Qt.ItemDataRole.UserRole)
            if item.key not in ignored:
                row.setText(3, "In the queue now" if self.jobs.find(item.job_key) else handler(self.settings, item.kind))

    def _selected_items(self) -> list[OpenItem]:
        return [i.data(0, Qt.ItemDataRole.UserRole) for i in self.tree.selectedItems()]

    def _run_selected(self) -> None:
        ignored = set(self.settings.work_ignored)
        for item in self._selected_items():
            if item.key in ignored:
                self._ignore(item.key, False)  # asking for it by hand means it is wanted
            self._run_item(item)
        self._fill()

    def _ignore(self, key: str, on: bool) -> None:
        ignored = [k for k in self.settings.work_ignored if k != key]
        self.settings.work_ignored = ignored + [key] if on else ignored

    def _set_ignored(self, on: bool) -> None:
        for item in self._selected_items():
            self._ignore(item.key, on)
        self.settings.save()
        self._fill()

    def _open(self) -> None:
        selected = self._selected_items()
        if selected:
            self._open_item(selected[0])

    def _update_buttons(self) -> None:
        ignored = set(self.settings.work_ignored)
        picked = self._selected_items()
        self.run_btn.setEnabled(bool(picked))
        self.ignore_btn.setEnabled(any(i.key not in ignored for i in picked))
        self.include_btn.setEnabled(any(i.key in ignored for i in picked))
        self.open_btn.setEnabled(len(picked) >= 1)
        jobs = self._selected_jobs()
        self.cancel_btn.setEnabled(bool(jobs))
        self.next_btn.setEnabled(any(j in self.jobs.queue for j in jobs))

    def closeEvent(self, event) -> None:
        try:
            self.jobs.changed.disconnect(self.refresh_queue)
        except (RuntimeError, TypeError):
            pass
        super().closeEvent(event)
