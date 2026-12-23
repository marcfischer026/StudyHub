"""Main window: toolbar with Record (native Liquid Glass on macOS), then sidebar | notes beside slides | inspector."""

from __future__ import annotations

import os

import base64
import json
import subprocess
import sys
import time
import warnings
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QByteArray, QEvent, QRectF, Qt, QTimer
from PySide6.QtGui import QAction, QActionGroup, QKeySequence, QPainter, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QHBoxLayout,
    QInputDialog,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QStatusBar,
    QStyle,
    QStyleOption,
    QStylePainter,
    QToolBar,
    QToolButton,
    QWidget,
)

from .. import __version__, recently_deleted
from shiboken6 import isValid

from ..config import Settings
from ..professors import ProfessorStore
from ..services import backlog, local_conversion, local_llm, moodle_ical, pdf_conversion, relevance, transcriber, updater
from ..services.subject_model import load_subject, locate
from ..services.vector_index import SubjectIndex, get_embedder
from ..storage import AUDIO_SUFFIXES, DOC_TYPES, Document, Lecture, Subject, Workspace, clock_time
from . import icons, style, workers
from .ai_panel import AIPanel, hit_target
from .audio import AudioController, PlayerBar, RecordControls, RecordingsPanel, playback_pool
from .claude_panel import study_pool
from .documents_panel import DocumentsPanel
from .note_editor import NoteEditor
from .platform import floating
from .platform import toolbar as native_toolbar
from .professor_dialog import AssignProfessorDialog, ProfessorManager
from .progress_panel import ExamDialog
from .recently_deleted_dialog import RecentlyDeletedDialog, move_to_trash
from .settings_dialog import SettingsDialog
from .work_overview import WorkOverview
from .sidebar import Sidebar
from .transcript_panel import TranscriptPanel
from .jobs import ActivityIndicator, JobManager, poll_pool
from .welcome import LectureView, WelcomePage
from .workbench import MODES, Workbench
from .workers import Worker

DRAG_EVENTS = (QEvent.Type.DragEnter, QEvent.Type.DragMove, QEvent.Type.Drop)
RESTORE_HINT = "File → Recently Deleted brings it back."
CATCH_UP_AFTER_START_MS = 4000  # the window is up and the last lecture open before the folders are searched
UPDATE_AFTER_START_MS = 8000  # stable only: look for a released update once the app is up
CATCH_UP_EVERY_MS = 10 * 60 * 1000
QUIT_WAIT_S = 10  # after the window closed: at most this long for search-index writes to finish
QUIT_GRACE_S = 2  # and this long for cancelled jobs to end on their own
CATCH_UP_TRIES = {"transcribe": 1, "classify": 3, "convert": 1}  # automatic tries per file and session; by hand always works
COMPACT_TOOLBAR_BELOW = 1200  # window width at which the mode switcher drops its labels
# View menu: (part, title, shortcut). ⌥⌘ keeps ⌘1–⌘4 free for workspace modes.
PART_ACTIONS = (
    ("sidebar", "Sidebar", "Ctrl+Alt+S"),
    ("notes", "Notes", "Ctrl+Alt+N"),
    ("documents", "Documents", "Ctrl+Alt+P"),
    ("inspector", "Inspector", "Ctrl+Alt+I"),
)


class StatusBar(QStatusBar):
    """The status bar, kept clear of the window's rounded corners: Qt paints a message 6 px
    from the edge whatever the margins say, so the message is painted here."""

    INSET = style.SPACE[2]

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setContentsMargins(self.INSET, 0, self.INSET, 0)  # the widgets on the right
        self.setSizeGripEnabled(False)
        self.messageChanged.connect(lambda _text: self.update())

    def paintEvent(self, event) -> None:
        painter = QStylePainter(self)
        option = QStyleOption()
        option.initFrom(self)
        painter.drawPrimitive(QStyle.PrimitiveElement.PE_PanelStatusBar, option)
        text = self.currentMessage()
        if text:
            room = self.rect().adjusted(self.INSET, 0, -self.INSET, 0)
            text = self.fontMetrics().elidedText(text, Qt.TextElideMode.ElideRight, room.width())
            painter.setPen(style.status_text_colour())  # white on the glass backdrop, deep down here
            painter.drawText(room, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextSingleLine, text)


def notify(title: str, text: str) -> None:
    """A macOS notification, for when the window is not in front. Best effort."""
    if sys.platform != "darwin":
        return
    script = f"display notification {json.dumps(text, ensure_ascii=False)} with title {json.dumps(title, ensure_ascii=False)}"
    try:
        subprocess.Popen(["osascript", "-e", script], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass


def dropped_files(mime) -> list[Path]:
    """The PDFs and audio files in a drag from Finder; nothing for anything else."""
    paths = [Path(url.toLocalFile()) for url in mime.urls() if url.isLocalFile()] if mime.hasUrls() else []
    return [p for p in paths if p.suffix.lower() in AUDIO_SUFFIXES | {".pdf"} and p.is_file()]


class MainWindow(QMainWindow):
    def __init__(self, settings: Settings):
        super().__init__()
        self.settings = settings
        self.workspace = Workspace()
        self.professors = ProfessorStore()
        self.lecture: Lecture | None = None
        self.subject: Subject | None = None
        self._keep_alive: set[Worker] = set()
        self._events: list[moodle_ical.Event] = []
        self._ready = False
        self._stop_box: QMessageBox | None = None  # "still recording?", while it is up
        self._updating = False  # an update check is on its way
        self._catching_up = False  # a sweep for open work is looking through the folders
        self._catch_up_again = False  # something came in during a sweep: look once more when it ends
        self._catch_up_failures: dict[tuple, int] = {}  # job key -> failed automatic tries this session

        self.setWindowTitle("UniVerse")
        self.resize(1440, 900)
        # macOS: an NSToolbar replaces the Qt one once the window exists (see showEvent). The content
        # runs up under the title bar; Qt keeps it below the toolbar through the safe area.
        self._native = native_toolbar.available()
        self._native_toolbar = None
        if self._native:
            with warnings.catch_warnings():  # Qt flags the hint's shared value as deprecated
                warnings.simplefilter("ignore", DeprecationWarning)
                self.setWindowFlag(Qt.WindowType.ExpandedClientAreaHint, True)
            self.setWindowFlag(Qt.WindowType.NoTitleBarBackgroundHint, True)

        self.setStatusBar(StatusBar())
        self.jobs = JobManager(self)  # transcription + local AI, one at a time, pausable

        # notes: welcome page or the open lecture (header, notes, player)
        self.audio = AudioController(settings, self)
        self.notes = NoteEditor(
            time_source=self.audio.time_source, context_source=lambda: self._note_context(), clock_source=self.audio.clock
        )
        self.player_bar = PlayerBar(self.audio)
        self.lecture_view = LectureView(self.notes, self.player_bar, self.professors)
        self.welcome = WelcomePage(self.workspace)
        self.center = QStackedWidget()
        self.center.addWidget(self.welcome)
        self.center.addWidget(self.lecture_view)

        self.sidebar = Sidebar(self.workspace)
        self.documents = DocumentsPanel(self._import_folder)
        self.documents.viewer.positions = {
            str(k): v for k, v in settings.slide_positions.items() if isinstance(v, int)
        }  # each PDF opens on the page it was left on
        self.documents.viewer.figureClipped.connect(self._add_figure)
        self.documents.viewer.linkRequested.connect(self._link_page)
        self.transcript = TranscriptPanel()
        self.ai = AIPanel(self.professors, settings=self.settings)
        self.recordings = RecordingsPanel(
            self.audio,
            ensure_lecture=self.ensure_lecture,
            lectures=lambda: [lec for subject in self.workspace.active_subjects() for lec in subject.active_lectures()],
        )
        self.workbench = Workbench(self.sidebar, self.center, self.documents)
        for key, title, widget, icon in (
            ("transcript", "Transcript", self.transcript, "file-text"),
            ("recordings", "Recordings", self.recordings, "mic"),
            ("ai", "Study", self.ai, "graduation-cap"),
        ):
            self.workbench.inspector.add_pane(key, title, widget, icon)
        self.setCentralWidget(self.workbench)

        self._build_toolbar()
        self.activity = ActivityIndicator(self.jobs, settings)
        self.activity.workspace = self.workspace  # the compute dashboard counts open work in it
        self.activity.tutor = self.ai.tutor  # the Attention page explains its focus check
        self.statusBar().addPermanentWidget(self.activity)
        self.activity.models.message.connect(lambda text: self.statusBar().showMessage(text, 10000))
        self.jobs.changed.connect(self._on_jobs_changed)
        self.activity.overviewRequested.connect(self.show_overview)
        self.activity.message.connect(lambda text: self.statusBar().showMessage(text, 10000))
        self.activity.efficiencyChanged.connect(self._efficiency_changed)
        from .presence_watch import PresenceWatch  # A1: real learning time, also while learning with Claude

        self.presence = PresenceWatch(self.settings, self.ai.tutor.attention, self)
        self.presence_badge = QPushButton("● Camera on", flat=True)
        self.presence_badge.setToolTip("The camera checks presence for the learning-time log. No image is kept. Click to switch the log off.")
        self.presence_badge.setStyleSheet("color: #d9822b; border: none;")
        self.presence_badge.clicked.connect(lambda: self._set_presence_log(False))
        self.presence_badge.setVisible(False)
        self.statusBar().insertPermanentWidget(0, self.presence_badge)
        self.presence.changed.connect(lambda: self.presence_badge.setVisible(self.presence.camera_on))
        self.ai.claude.background_job = self._conversion_job
        self._build_menus()
        self._connect()

        self._restore_state()
        # PDFs and audio can be dropped anywhere in the window, panels included. Not by an app-wide
        # filter: that runs Python for every event of every widget and made the window lag while
        # background work held the interpreter. Drops reach the window itself (dragEnterEvent
        # below) unless a panel takes drops of its own; those panels get the filter.
        self.setAcceptDrops(True)
        self._drop_watched: set[int] = set()
        self._watch_drops()
        self.open_lecture(None)
        self.sidebar.select_by_name(settings.last_subject, settings.last_lecture)
        QTimer.singleShot(0, lambda: setattr(self, "_ready", True))
        if settings.moodle_calendar_url:
            self._set_events(moodle_ical.parse(moodle_ical.cached()))  # until the download below is done
        self.refresh_moodle()
        self._moodle_timer = QTimer(self, interval=60 * 60 * 1000)  # Moodle's export changes rarely
        self._moodle_timer.timeout.connect(self.refresh_moodle)
        self._moodle_timer.start()
        if transcriber.check_setup(settings):
            self.statusBar().showMessage("Transcription not set up — see Tools → Check Transcription Setup.", 8000)
        self._catch_up_timer = QTimer(self, interval=CATCH_UP_EVERY_MS)  # runs once start_catching_up() is called
        self._catch_up_timer.timeout.connect(self.catch_up)

    # --- layout -------------------------------------------------------------

    def _build_toolbar(self) -> None:
        bar = QToolBar("Main")
        bar.setObjectName("mainToolbar")
        # An unmovable QToolBar loses its overflow menu and forces the window to
        # fit every button; keep it "movable" and hide the grip in the stylesheet.
        bar.setMovable(True)
        bar.setFloatable(False)
        bar.setAllowedAreas(Qt.ToolBarArea.TopToolBarArea)
        self.addToolBar(Qt.ToolBarArea.TopToolBarArea, bar)
        self.toolbar = bar

        # One checkable action per part: the toolbar toggles and the View menu share them.
        self.part_actions: dict[str, QAction] = {}
        for part, title, shortcut in PART_ACTIONS:
            action = QAction(title, self, checkable=True, checked=True)
            action.setShortcut(QKeySequence(shortcut))
            action.toggled.connect(lambda visible, p=part: self.workbench.set_shown(p, visible))
            self.part_actions[part] = action
        self.notes_action = self.part_actions["notes"]
        self.workbench.visibilityChanged.connect(self._on_part_toggled)

        sidebar_btn = self._toggle_button("sidebar", "panel-left", "Show or hide the sidebar")
        bar.addWidget(sidebar_btn)
        # Where you are lives in the window title; the toolbar keeps its room for actions.
        self.record_controls = RecordControls(self.audio)
        self.record_controls.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        bar.addWidget(self.record_controls)
        # Actions shared by the Qt toolbar, the native one and the menus.
        self.record_action = QAction("Record", self, checkable=True)
        self.record_action.setShortcut(QKeySequence("Ctrl+R"))
        self.record_action.setToolTip("Start / stop recording (⌘R)")
        self.record_action.setEnabled(self.record_controls.record_btn.isEnabled())
        self.record_action.triggered.connect(self.toggle_recording)
        self.stamp_action = QAction("Timestamp", self)
        self.stamp_action.setToolTip("Insert [▶ HH:MM:SS] at the current recording/playback time (⌘T)")
        self.stamp_action.triggered.connect(self.notes.insert_timestamp)
        self.scan_action = QAction("Scan Notes with iPhone", self)
        self.scan_action.setToolTip("Open the scanner on your iPhone; the pages are filed with this lecture (⇧⌘S)")
        self.scan_action.setShortcut(QKeySequence("Ctrl+Shift+S"))
        self.scan_action.triggered.connect(self._scan_notes)
        self._phone_scan = None  # the iphone_scan.Scan under way
        self._phone_scan_timer = QTimer(self, interval=300, timeout=self._poll_phone_scan)

        self.export_action = QAction("Export for Claude", self)
        self.export_action.setToolTip("Write this subject as .md files for Claude, with the prompt on the clipboard (⌘E)")
        self.export_action.triggered.connect(self._export_for_claude)
        self.import_action = QAction("Import Reply", self)
        self.import_action.setToolTip("Bring Claude's reply back in")
        self.import_action.triggered.connect(self._focus_import)

        stamp = QPushButton(" Timestamp", icon=icons.icon("timer"))
        stamp.setToolTip(self.stamp_action.toolTip())
        stamp.clicked.connect(self.stamp_action.trigger)
        bar.addWidget(stamp)

        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        bar.addWidget(spacer)
        bar.addWidget(self._build_mode_switcher())
        gap = QWidget()
        gap.setFixedWidth(style.SPACE[3])
        bar.addWidget(gap)

        export = QPushButton(" Export for Claude", icon=icons.icon("upload", "white"))
        export.setObjectName("primaryButton")
        export.setToolTip(self.export_action.toolTip())
        export.clicked.connect(self.export_action.trigger)
        import_btn = QPushButton(" Import reply", icon=icons.icon("download"))
        import_btn.setToolTip(self.import_action.toolTip())
        import_btn.clicked.connect(self.import_action.trigger)
        self.lecture_buttons = (stamp,)
        self._shrinking_labels = ((stamp, stamp.text()), (import_btn, import_btn.text()))  # icon only when narrow
        self.subject_buttons = (export, import_btn)  # work with no lecture open
        for button in self.subject_buttons:
            bar.addWidget(button)
        bar.addWidget(self._toggle_button("inspector", "panel-right", "Show or hide the inspector"))

    def _watch_drops(self) -> None:
        """The filter on each widget that takes drops itself, so files still land in the lecture there."""
        for widget in self.findChildren(QWidget):
            if widget.acceptDrops() and widget.window() is self and id(widget) not in self._drop_watched:
                self._drop_watched.add(id(widget))
                widget.installEventFilter(self)
                widget.destroyed.connect(lambda _=None, key=id(widget): self._drop_watched.discard(key))

    def dragEnterEvent(self, event) -> None:
        self._watch_drops()  # panels built since: watch them for the next drag
        if not self.eventFilter(self, event):
            super().dragEnterEvent(event)

    def dragMoveEvent(self, event) -> None:
        if not self.eventFilter(self, event):
            super().dragMoveEvent(event)

    def dropEvent(self, event) -> None:
        if not self.eventFilter(self, event):
            super().dropEvent(event)

    def mousePressEvent(self, event) -> None:
        # Presses nothing else took bubble up here: empty space, e.g. in the title strip.
        if not self._drag_window_from_title_strip(self, event):
            super().mousePressEvent(event)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        QTimer.singleShot(0, self, self._watch_drops)
        if self._native and self._native_toolbar is None:
            self._install_native_toolbar()

    def _install_native_toolbar(self) -> None:
        """macOS 26: Liquid Glass toolbar with SF Symbols; the Qt toolbar steps out of the way."""
        T, controls = native_toolbar, self.record_controls
        modes = {"lecture": "note.text", "read": "book", "review": "clock.arrow.circlepath", "exam": "checklist"}
        self._native_toolbar = T.install(
            self,
            [
                T.Button("sidebar", "sidebar.left", self.part_actions["sidebar"]),
                T.Button("record", "record.circle", self.record_action, symbol_when_checked="stop.circle.fill", tint="red"),
                T.Status("live", controls.live_action, controls.live_color, lambda: controls.live_menu),
                T.Button("stamp", "timer", self.stamp_action),
                T.SPACE,
                T.Group("modes", [(modes.get(key, "circle"), action) for key, action in self.mode_actions.items()]),
                T.SPACE,
                T.Button("export", "square.and.arrow.up", self.export_action, prominent=True),
                T.Button("import", "square.and.arrow.down", self.import_action),
                T.Button("inspector", "sidebar.right", self.part_actions["inspector"]),
            ],
        )
        self.toolbar.hide()
        self.toolbar.toggleViewAction().setVisible(False)
        # Record and how well the lecturer is heard sit in the toolbar; timer, level and
        # microphone move to the status bar.
        self.record_controls.record_btn.hide()
        self.record_controls.move_live_to_toolbar()
        self.statusBar().insertPermanentWidget(0, self.record_controls)

    def _build_mode_switcher(self) -> QWidget:
        """Lecture · Read · Review · Exam, ⌘1–⌘4; also in the View menu."""
        self.mode_group = QActionGroup(self, exclusive=True)
        self.mode_actions: dict[str, QAction] = {}
        self.mode_buttons: list[QToolButton] = []
        switcher = QWidget(objectName="modeSwitcher")
        row = QHBoxLayout(switcher)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(style.SPACE[0] // 2)
        for number, (key, mode) in enumerate(MODES.items(), start=1):
            action = QAction(mode.title, self.mode_group, checkable=True)
            action.setShortcut(QKeySequence(f"Ctrl+{number}"))
            action.setIcon(icons.icon(mode.icon, on_color=icons.ACCENT))
            action.setIconVisibleInMenu(False)
            shortcut = action.shortcut().toString(QKeySequence.SequenceFormat.NativeText)
            action.setToolTip(f"{mode.title}: {mode.hint} ({shortcut})")
            action.triggered.connect(lambda _=False, k=key: self._set_mode(k))
            self.mode_actions[key] = action
            button = QToolButton(objectName="segment")
            button.setDefaultAction(action)
            button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
            row.addWidget(button)
            self.mode_buttons.append(button)
        self.mode_actions[self.workbench.mode].setChecked(True)
        self.workbench.modeChanged.connect(self._on_mode_changed)
        return switcher

    def _set_mode(self, key: str) -> None:
        ready, self._ready = self._ready, False  # parts a mode hides are not "closed by you"
        self.workbench.set_mode(key)
        self._ready = ready

    def _on_mode_changed(self, key: str, fresh: bool) -> None:
        self.mode_actions[key].setChecked(True)
        if fresh and key == "exam":  # straight to practising; later visits keep the tab you left
            self.ai.tabs.setCurrentWidget(self.ai.practice)

    def _practise_today(self) -> None:
        """From the subject page straight into today's questions: Exam mode, Practice in front."""
        self._set_mode("exam")
        self.workbench.show_pane("ai")
        self.ai.practise_today()

    def _reset_mode(self) -> None:
        ready, self._ready = self._ready, False
        self.workbench.reset_mode()
        self._ready = ready

    def paintEvent(self, event) -> None:
        """The backdrop behind the panels, toolbar and status bar. Kept as a picture: gradients
        this wide are slow to draw again for every blink of a cursor."""
        t = style.tokens()
        ratio = self.devicePixelRatioF()
        key = (self.size(), ratio, t.dark, t.heritage)
        if getattr(self, "_backdrop_key", None) != key:
            self._backdrop_key = key
            self._backdrop = QPixmap(self.size() * ratio)
            self._backdrop.setDevicePixelRatio(ratio)
            painter = QPainter(self._backdrop)
            style.paint_backdrop(painter, QRectF(self.rect()), t)
            painter.end()
        QPainter(self).drawPixmap(0, 0, self._backdrop)

    def resizeEvent(self, event) -> None:
        # Mode labels need room; at half a screen the icons (with tooltips) stay.
        compact = event.size().width() < COMPACT_TOOLBAR_BELOW
        mode = Qt.ToolButtonStyle.ToolButtonIconOnly if compact else Qt.ToolButtonStyle.ToolButtonTextBesideIcon
        for button in getattr(self, "mode_buttons", ()):
            button.setToolButtonStyle(mode)
        for button, label in getattr(self, "_shrinking_labels", ()):
            button.setText("" if compact else label)
        super().resizeEvent(event)

    def _toggle_button(self, part: str, icon: str, tip: str) -> QToolButton:
        # Icon and tooltip on the action: the button copies them back from it on every toggle.
        action = self.part_actions[part]
        action.setIcon(icons.icon(icon))
        action.setIconVisibleInMenu(False)
        shortcut = action.shortcut().toString(QKeySequence.SequenceFormat.NativeText)
        action.setToolTip(f"{tip} ({shortcut})")
        button = QToolButton(objectName="chromeToggle")
        button.setDefaultAction(action)
        button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        return button

    def _on_part_toggled(self, part: str, visible: bool) -> None:
        action = self.part_actions[part]
        if action.isChecked() != visible:
            action.blockSignals(True)  # the workbench already changed; just mirror it
            action.setChecked(visible)
            action.blockSignals(False)
        if not self._ready:  # restoring the saved layout also toggles parts
            return
        if visible and part == "notes":
            self.notes.edit.setFocus()
        elif not visible and not self.workbench.wanted[part]:  # not when it only stepped aside for room
            shortcut = action.shortcut().toString(QKeySequence.SequenceFormat.NativeText)
            self.statusBar().showMessage(f"“{action.text()}” hidden — bring it back from View or with {shortcut}.", 10000)

    def _default_layout(self) -> None:
        ready, self._ready = self._ready, False  # no "hidden" hints while rearranging
        self.workbench.reset()
        self.mode_actions[self.workbench.mode].setChecked(True)
        self.inspector_left_action.setChecked(False)
        self.stacked_action.setChecked(False)
        self._ready = ready

    def _build_menus(self) -> None:
        bar = self.menuBar()

        def add(menu, text, slot, shortcut=None):
            action = QAction(text, self)
            if shortcut:
                action.setShortcut(QKeySequence(shortcut))
            action.triggered.connect(slot)
            menu.addAction(action)
            return action

        file_menu = bar.addMenu("&File")
        add(file_menu, "New Subject…", self.sidebar.new_subject, "Ctrl+Shift+N")
        add(file_menu, "New Lecture…", self.sidebar.new_lecture, "Ctrl+N")
        file_menu.addSeparator()
        add(file_menu, "Import Document (PDF)…", self._import_pdf, "Ctrl+Shift+I")
        add(file_menu, "Import Audio…", self.recordings._import)
        file_menu.addSeparator()
        add(file_menu, "Recently Deleted…", self.show_recently_deleted)
        add(file_menu, "Reveal in Finder", self._reveal)
        add(file_menu, "Settings…", self._open_settings, QKeySequence.StandardKey.Preferences)
        add(file_menu, "Quit", self.close, QKeySequence.StandardKey.Quit)

        notes_menu = bar.addMenu("&Notes")
        self.stamp_action.setShortcut(QKeySequence("Ctrl+T"))
        notes_menu.addAction(self.stamp_action)
        add(notes_menu, "Save Notes", self.notes.save, QKeySequence.StandardKey.Save)
        notes_menu.addSeparator()
        notes_menu.addAction(self.scan_action)
        add(notes_menu, "Choose iPhone for Scans…", self._choose_scan_iphone)
        add(notes_menu, "Upload Notes from Phone (QR Code)…", self._phone_upload)

        audio_menu = bar.addMenu("&Audio")
        audio_menu.addAction(self.record_action)
        add(audio_menu, "Pause / Resume Recording", self.audio.toggle_pause)
        add(audio_menu, "Play / Pause", self.audio.toggle_play, "Ctrl+Shift+Space")
        add(audio_menu, "Transcribe Selected Audio", self.recordings._transcribe)
        audio_menu.addSeparator()
        # Pick the input here too, e.g. an iPhone's mic (Continuity) instead of the MacBook's.
        mic_menu = audio_menu.addMenu("Microphone")
        mic_menu.aboutToShow.connect(lambda: self.record_controls._fill_mic_menu(mic_menu))
        self.record_controls._fill_mic_menu(mic_menu)  # macOS only shows a submenu that has items

        prof_menu = bar.addMenu("&Professors")
        add(prof_menu, "Manage Profiles…", self._manage_professors)
        add(prof_menu, "Assign to Current Lecture…", lambda: self.lecture and self._assign_professor(self.lecture))
        add(prof_menu, "Assign to Current Subject…", lambda: self.subject and self._assign_professor(self.subject))

        ai_menu = bar.addMenu("A&I")
        self.export_action.setShortcut(QKeySequence("Ctrl+E"))
        ai_menu.addAction(self.export_action)
        ai_menu.addAction(self.import_action)

        tools = bar.addMenu("&Tools")
        add(tools, "Rebuild Search Index (Subject)", self._rebuild_index)
        add(tools, "Check Transcription Setup", self._check_whisper)
        add(tools, "Work Overview…", self.show_overview).setToolTip(
            "What runs, what waits and what is still open in all subjects: cancel, reorder, run or leave out"
        )
        self.presence_action = add(tools, "Log Real Learning Time", lambda checked=False: self._set_presence_log(checked))
        self.presence_action.setCheckable(True)
        self.presence_action.setChecked(bool(self.settings.presence_log))
        self.presence_action.setToolTip("One status per minute (at the screen, on paper, away, distracted), also while you learn with "
                                        "Claude. With the camera on in the Efficiency menu, it runs only while a learning app is in front. "
                                        "No image is kept.")
        tools.addSeparator()
        add(tools, "Export Course Package…", self._export_package)
        add(tools, "Import Course Package…", self._import_package)
        add(tools, "Sharing of Sources…", self._edit_sharing)
        tools.addSeparator()
        add(tools, "Check for Updates…", lambda: self.check_for_updates(manual=True))
        catch_up = add(tools, "Transcribe and Sort Everything Open", lambda: self.catch_up(manual=True))
        catch_up.setToolTip(
            "Every recording without a transcript, every unsorted transcript and every PDF page without Markdown, in all subjects"
        )

        view = bar.addMenu("&View")
        for action in self.part_actions.values():
            view.addAction(action)
        view.addSeparator()
        for key in self.workbench.inspector.keys:
            add(view, f"Show {self.workbench.inspector.titles[key]}", lambda _=False, k=key: self.workbench.show_pane(k))
        view.addSeparator()
        for action in self.mode_actions.values():
            view.addAction(action)
        add(view, "Reset This Mode", self._reset_mode)
        view.addSeparator()
        self.inspector_left_action = QAction("Inspector on the Left", self, checkable=True)
        self.inspector_left_action.toggled.connect(self.workbench.set_inspector_left)
        self.stacked_action = QAction("Slides Below Notes", self, checkable=True)
        self.stacked_action.toggled.connect(self.workbench.set_stacked)
        view.addAction(self.inspector_left_action)
        view.addAction(self.stacked_action)
        # The same choice, where you'd look for it: right-click the inspector's header.
        header = self.workbench.inspector.header
        header.setContextMenuPolicy(Qt.ContextMenuPolicy.ActionsContextMenu)
        header.addAction(self.inspector_left_action)
        view.addSeparator()
        appearance = view.addMenu("Appearance")
        if updater.channel() == "dev":  # Dev only: the design before glass, to compare side by side
            appearance.addSection("Design")
            self.design_group = QActionGroup(self, exclusive=True)
            for key, title in (("glass", "New"), ("heritage", "Heritage")):
                choice = appearance.addAction(title)
                choice.setCheckable(True)
                choice.setChecked(self.settings.design == key)
                choice.triggered.connect(lambda _=False, k=key: self._set_design(k))
                self.design_group.addAction(choice)
            appearance.addSection("Mode")
        self.appearance_group = QActionGroup(self, exclusive=True)
        for key, title in (("dark", "Dark"), ("light", "Light"), ("system", "Same as macOS")):
            choice = appearance.addAction(title)
            choice.setCheckable(True)
            choice.setChecked(self.settings.appearance == key)
            choice.triggered.connect(lambda _=False, k=key: self._set_appearance(k))
            self.appearance_group.addAction(choice)
        view.addSeparator()
        add(view, "Reset All Modes", self._default_layout)

    def _set_design(self, name: str) -> None:
        """New (glass) or Heritage: only the look changes, at once, without a restart."""
        self.settings.design = name
        self.settings.save()
        style.set_design(name)
        style.restyle()
        for frame in self.workbench.frames.values():
            frame.restyle()
        floating.restyle_all()
        self.update()

    def _set_appearance(self, mode: str) -> None:
        self.settings.appearance = mode
        self.settings.save()
        style.set_appearance(mode)

    def _connect(self) -> None:
        self.sidebar.lectureSelected.connect(self.open_lecture)
        self.sidebar.subjectSelected.connect(self._open_subject)
        self.sidebar.assignProfessorRequested.connect(self._assign_professor)
        self.sidebar.aboutToChange.connect(self._release_files)
        self.sidebar.lectureDeleted.connect(self._lecture_deleted)
        self.sidebar.lectureRenamed.connect(self._lecture_renamed)
        self.sidebar.subjectChanged.connect(lambda _s: self.lecture and self.lecture_view.show_lecture(self.lecture))
        self.sidebar.examDateRequested.connect(self._edit_exam)
        self.sidebar.archivedChanged.connect(lambda _obj: self.lecture is None and self.welcome.show_subject(self.subject))

        self.welcome.createSubject.connect(self.sidebar.new_subject)
        self.welcome.createLecture.connect(self.sidebar.new_lecture)
        self.welcome.quickRecord.connect(self.toggle_recording)
        self.welcome.practiseRequested.connect(self._practise_today)
        self.welcome.openLecture.connect(lambda lecture: self.sidebar.refresh(select=lecture))
        self.lecture_view.closeRequested.connect(lambda: self.notes_action.setChecked(False))
        self.lecture_view.assignProfessor.connect(lambda: self.lecture and self._assign_professor(self.lecture))

        self.record_controls.recordClicked.connect(self.toggle_recording)
        self.audio.recordingChanged.connect(self._on_recording_changed)
        self.audio.recordingFinished.connect(self._on_recording_finished)
        self.audio.transcribeRequested.connect(self.transcribe)
        self.audio.filesImported.connect(self.catch_up)
        self.recordings.auto.toggled.connect(lambda on: on and self.catch_up())
        self.recordings.deleteRequested.connect(self.delete_recordings)
        self.recordings.moveRequested.connect(self.move_recordings)
        self.sidebar.recordingsDropped.connect(self.move_recordings)
        self.audio.silenceDetected.connect(
            lambda: self.statusBar().showMessage("The microphone is silent — click the warning in the toolbar for help.")
        )
        self.audio.error.connect(lambda msg: QMessageBox.warning(self, "Audio", msg))
        self.audio.status.connect(lambda text: self.statusBar().showMessage(text, 8000))
        self.audio.stopSuggested.connect(self._suggest_stop)

        self.notes.saved.connect(self.ai.mark_stale)  # the Guide and Progress tabs read the notes
        self.notes.seekRequested.connect(self._seek_from_notes)
        self.notes.anchorActivated.connect(self._jump_to_anchor)
        self.transcript.seekRequested.connect(self._seek_audio)
        self.transcript.labelsChanged.connect(self.schedule_index)
        self.transcript.classifyRequested.connect(self.classify)
        self.transcript.status.connect(lambda text: self.statusBar().showMessage(text, 8000))
        self.documents.pdfImported.connect(self._on_pdf_imported)
        self.documents.documentsDeleted.connect(self._on_documents_deleted)
        self.documents.viewer.pageChanged.connect(self._on_page_turned)

        self.ai.searchRequested.connect(self.search)
        self.ai.hitActivated.connect(self._open_hit)
        self.ai.sourceActivated.connect(self._jump_to_source)
        self.ai.status.connect(lambda text: self.statusBar().showMessage(text, 8000))
        self.ai.replyImported.connect(self._on_reply_imported)
        self.ai.practice.answered.connect(self._refresh_welcome)  # "N today" on the subject page
        self.ai.conversionsImported.connect(self._reindex_subject)

    # --- lecture switching --------------------------------------------------

    def open_lecture(self, lecture: Lecture | None) -> None:
        previous = self.lecture
        if previous is not None and previous.path.exists() and self.notes.save():
            self.schedule_index(previous)
        self.lecture = lecture
        if lecture is not None:
            self.subject = lecture.subject
            if not self.audio.recording and lecture.migrate_recording_names():
                self.schedule_index(lecture)  # transcript refs carry the file name
            self.lecture_view.show_lecture(lecture)
            self.center.setCurrentWidget(self.lecture_view)
        else:
            self.welcome.show_subject(self.subject)
            self.center.setCurrentWidget(self.welcome)
        self.notes.set_lecture(lecture)
        self.documents.set_scope(self.subject, lecture)
        self.audio.set_lecture(lecture)
        self.transcript.set_lecture(lecture)
        self.ai.set_scope(self.subject, lecture)
        for button in self.lecture_buttons:
            button.setEnabled(lecture is not None)
        for button in self.subject_buttons:
            button.setEnabled(self.subject is not None)
        self.stamp_action.setEnabled(lecture is not None)
        self.export_action.setEnabled(self.subject is not None)
        self.import_action.setEnabled(self.subject is not None)
        where = f"{lecture.subject.name} › {lecture.name}" if lecture else (self.subject.name if self.subject else "")
        self.setWindowTitle(f"UniVerse — {where}" if where else "UniVerse")

    def _open_subject(self, subject: Subject) -> None:
        if self.audio.recording and self.lecture is not None:
            # The overview page would take the notes away in the middle of a recording.
            self.statusBar().showMessage("Still recording — your notes stay open. Pick a lecture to switch.", 6000)
            return
        self.subject = subject
        self.open_lecture(None)

    def _release_files(self) -> None:
        """Called before the sidebar renames or deletes folders on disk."""
        self.notes.save()
        self.audio.stop_recording()
        self.audio.release()

    def _lecture_deleted(self, subject: Subject, name: str) -> None:
        if self.lecture is not None and not self.lecture.path.exists():
            self.lecture = None
        if self.subject is not None and not self.subject.path.exists():
            self.subject = None
        if self.lecture is None:
            self.open_lecture(None)
        if subject.path.exists():
            self._run_index(lambda: SubjectIndex(subject, self._embedder()).remove_lecture(name))

    def _lecture_renamed(self, old_name: str, lecture: Lecture) -> None:
        self.lecture = None  # old path is gone; don't try to save it
        self._lecture_deleted(lecture.subject, old_name)
        self.schedule_index(lecture)

    # --- recording ----------------------------------------------------------

    def toggle_recording(self) -> None:
        if self.audio.recording:
            self.audio.stop_recording()
        else:
            lecture = self.ensure_lecture()
            if lecture is not None:
                self.audio.start_recording(lecture)
        self.record_action.setChecked(self.audio.recording)  # a cancelled start leaves it unchecked

    def _import_folder(self, kind: str, name_hint: str) -> Path | None:
        """Where a PDF of this type goes: slides to the open lecture (a new one if none
        is open), past exams and tasks to the whole subject."""
        if kind == "slides":
            lecture = self.ensure_lecture(name_hint)
            return lecture.dir("slides") if lecture else None
        subject = self.subject or self.sidebar.current_subject()
        if subject is None:
            QMessageBox.information(self, "Import", "Pick or create a subject in Subjects first.")
            return None
        return subject.dir(kind)

    def _title_strip_height(self) -> int:
        """Height of the title bar / native toolbar band that the content runs up under (macOS)."""
        toolbar = self._native_toolbar
        if toolbar is None:
            return 0
        window = toolbar.nswindow
        return max(0, round(window.frame().size.height - window.contentLayoutRect().size.height))

    def _drag_window_from_title_strip(self, obj, event) -> bool:
        """The content covers the title bar, so Qt swallows the press and the window cannot be
        moved. A press on empty space in that band starts a system move instead."""
        if not isinstance(obj, QWidget) or obj.window() is not self:
            return False
        if event.button() != Qt.MouseButton.LeftButton:
            return False
        strip = self._title_strip_height()
        if strip <= 0 or self.mapFromGlobal(event.globalPosition().toPoint()).y() >= strip:
            return False
        handle = self.windowHandle()
        return bool(handle and handle.startSystemMove())

    def eventFilter(self, obj, event) -> bool:
        if event.type() == QEvent.Type.MouseButtonPress and self._drag_window_from_title_strip(obj, event):
            return True
        if event.type() not in DRAG_EVENTS or not isinstance(obj, QWidget):
            return False
        window = obj.window()
        if window is not self:  # dialogs of their own
            return False
        paths = dropped_files(event.mimeData())
        if not paths:
            return False  # e.g. recordings dragged onto the sidebar
        event.setDropAction(Qt.DropAction.CopyAction)
        event.accept()
        if event.type() == QEvent.Type.DragEnter:
            where = f"“{self.lecture.name}”" if self.lecture else "a new lecture"
            self.statusBar().showMessage(f"Drop to add to {where} — for each PDF you pick slides, past exam or task.", 3000)
        elif event.type() == QEvent.Type.Drop:
            # Not inside the drop: dialogs would block Finder, which the file came from.
            QTimer.singleShot(0, lambda: self.import_dropped(paths))
        return True

    def import_dropped(self, paths: list[Path]) -> None:
        """Sort dropped files into the open lecture (a new one if none is open): audio to
        its recordings; PDFs as slides, past exams or tasks, picked while seeing each one."""
        audio = [p for p in paths if p.suffix.lower() in AUDIO_SUFFIXES]
        pdfs = [p for p in paths if p.suffix.lower() == ".pdf"]
        lecture = self.ensure_lecture(paths[0].stem) if audio else self.lecture
        if audio and lecture is None:
            return
        added = []  # (what, where)
        if audio:
            self.audio.import_files(audio)
            self.workbench.set_shown("inspector", True)
            added.append((f"{len(audio)} recording{'s' * (len(audio) != 1)}", f"{lecture.subject.name} › {lecture.name}"))
        # Asks what each PDF is while showing it, and before importing one that is there already.
        imported = self.documents.import_paths(pdfs) if pdfs else []
        counts: dict[str, int] = {}
        for target in imported:  # the folder says the type: slides/, exams/, exercises/
            counts[target.parent.name] = counts.get(target.parent.name, 0) + 1
        for kind, count in counts.items():
            if kind == "slides" and self.lecture is not None:  # a new lecture may have been made for them
                where = f"{self.lecture.subject.name} › {self.lecture.name}"
            else:  # past exams and tasks belong to the whole subject
                subject = self.subject or self.sidebar.current_subject()
                where = subject.name if subject else ""
            added.append((f"{count} × {DOC_TYPES.get(kind, 'Document')}", where))
        if imported:
            self.workbench.set_shown("documents", True)
        elif audio:
            self.workbench.show_pane("recordings")
        if added:
            self.statusBar().showMessage("Added " + "; ".join(f"{what} to {where}" for what, where in added) + ".", 8000)

    def ensure_lecture(self, name_hint: str = "") -> Lecture | None:
        """The open lecture — or, when none is open, a new one so a recording or
        import is never lost. Named after ``name_hint`` (e.g. the PDF) or the date."""
        if self.lecture is not None:
            return self.lecture
        subject = self.subject or self.sidebar.current_subject()
        if subject is None:
            subjects = self.workspace.active_subjects()
            if len(subjects) == 1:
                subject = subjects[0]
            elif subjects:
                names = [s.name for s in subjects] + ["New subject…"]
                choice, ok = QInputDialog.getItem(self, "New lecture", "Which subject is this lecture for?", names, 0, False)
                if not ok:
                    return None
                subject = self.workspace.subject(choice) if choice != names[-1] else self.sidebar.new_subject()
            else:
                name, ok = QInputDialog.getText(
                    self, "New lecture", "Which course is this lecture for?\n(e.g. Corporate Finance)", text="My Course"
                )
                if not ok or not name.strip():
                    return None
                try:
                    subject = self.workspace.create_subject(name.strip())
                except (FileExistsError, ValueError) as exc:
                    QMessageBox.warning(self, "New lecture", str(exc))
                    return None
        if subject is None:
            return None
        base = name_hint.replace("_", " ").strip() or f"Lecture {datetime.now():%d %b, %H.%M}"
        name, n = base, 2
        while subject.lecture(name) is not None:
            name, n = f"{base} ({n})", n + 1
        try:
            lecture = subject.create_lecture(name)
        except ValueError as exc:
            QMessageBox.warning(self, "New lecture", str(exc))
            return None
        self.sidebar.refresh(select=lecture)  # opens it via lectureSelected
        self.statusBar().showMessage(f"Created lecture “{name}” in {subject.name} — rename it any time (right-click).", 8000)
        return lecture

    def delete_recordings(self, paths: list[Path]) -> None:
        """Delete recordings with their transcripts. No question: they stay in Recently Deleted for a while."""
        lecture = self.lecture
        if lecture is None or not paths:
            return
        if self.audio.recording and self.audio.recorder.path in paths:
            QMessageBox.information(self, "Delete recording", "Stop the recording before deleting it.")
            return
        for path in paths:
            job = self.jobs.find(("transcribe", str(path)))
            if job is not None:
                self.jobs.cancel(job)
        if self.audio.current in paths:
            self.audio.release()
        failed = []
        for path in paths:
            try:
                recently_deleted.delete_recording(lecture, path)
            except OSError as exc:
                failed.append(f"{path.name}: {exc.strerror or exc}")
        if failed:
            QMessageBox.warning(self, "Delete recording", "Could not delete:\n" + "\n".join(failed))
        self.audio.filesChanged.emit()
        self.recordings.list.clearSelection()  # a second ⌫ must not take the next recording along
        self.transcript.refresh()
        self.schedule_index(lecture)
        moved = sum(not p.exists() for p in paths)
        self.statusBar().showMessage(f"Deleted {moved} recording{'s' * (moved != 1)}. {RESTORE_HINT}", 6000)

    def move_recordings(self, paths: list[Path], target: Lecture) -> None:
        """Move recordings (with transcripts and labels) to another lecture, e.g. one
        recorded while the wrong lecture was open. They slot in by recording time."""
        lecture = self.lecture
        paths = [p for p in paths if lecture is not None and p.parent == lecture.dir("audio") and p.exists()]
        if not paths or target.path == lecture.path:
            self.recordings.refresh()
            return
        if self.audio.recording and self.audio.recorder.path in paths:
            QMessageBox.information(self, "Move recording", "Stop the recording before moving it.")
            self.recordings.refresh()
            return
        busy = [p.stem for p in paths if self.jobs.find(("transcribe", str(p)))]
        if busy:
            QMessageBox.information(
                self, "Move recording", "Wait until transcribing has finished:\n" + "\n".join(f"• {s}" for s in busy)
            )
            self.recordings.refresh()
            return
        if self.audio.current in paths:
            self.audio.release()
        moved, failed = [], []
        for path in paths:
            try:
                moved.append(lecture.move_audio(path, target))
            except OSError as exc:
                failed.append(f"{path.name}: {exc}")
        if failed:
            QMessageBox.warning(self, "Move recording", "Could not move:\n" + "\n".join(failed))
        self.audio.set_lecture(lecture)  # reload the list and player
        self.transcript.refresh()
        self.sidebar.update_icons()
        self.schedule_index(lecture)
        self.schedule_index(target)
        if moved:
            count = f"{len(moved)} recording{'s' * (len(moved) != 1)}"
            renamed = [p.stem for p, m in zip(paths, moved) if p.stem != m.stem]
            note = f" (renamed to {', '.join(m.stem for m in moved)})" if renamed else ""
            self.statusBar().showMessage(f"Moved {count} to {target.subject.name} › {target.name}{note}.", 8000)

    def _on_recording_changed(self, recording: bool) -> None:
        self.record_action.setChecked(recording)
        self.record_action.setText("Stop" if recording else "Record")
        if recording:
            self.statusBar().showMessage("Recording… ⌘T adds a timestamp to your notes.")
            self.notes.edit.setFocus()
            document, shown = self.documents.current_document(), self.documents.viewer.current()
            if document and shown:
                self.audio.start_slide_marks(document.folder, document.path.name, shown[1])

    def _suggest_stop(self, reason: str, minutes: int) -> None:
        """The recording has gone quiet for a while: ask, never stop it unasked."""
        if self._stop_box is not None or not self.audio.recording:
            return
        what = (
            f"The recording has been paused for {minutes} minutes."
            if reason == "paused"
            else f"No speech for {minutes} minutes — is the lecture over?"
        )
        box = self._stop_box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle("Still recording?")
        box.setText(f"Still recording. {what}")
        box.setInformativeText(
            "Nothing stops by itself. If you keep recording, UniVerse asks again after the same time "
            "without speech. Switch the reminder off in Settings → Recording."
        )
        stop = box.addButton("Stop Recording", QMessageBox.ButtonRole.AcceptRole)
        box.setDefaultButton(box.addButton("Keep Recording", QMessageBox.ButtonRole.RejectRole))
        box.setWindowModality(Qt.WindowModality.NonModal)  # notes stay usable while it waits

        def answered(_result=None) -> None:
            self._stop_box = None
            if not self.audio.recording:
                return
            if box.clickedButton() is stop:
                self.toggle_recording()
            else:
                self.audio.keep_recording()

        box.finished.connect(answered)
        box.show()
        QApplication.alert(self)  # the Dock icon bounces if you are in another app
        if not self.isActiveWindow():
            notify("UniVerse is still recording", what)

    def _on_recording_finished(self, path: Path) -> None:
        if self._stop_box is not None:  # stopped some other way: the question is moot
            self._stop_box.close()
        self.statusBar().showMessage(f"Saved {path.name}.", 6000)
        self.recordings.refresh()

    # --- audio / notes ------------------------------------------------------

    def _seek_from_notes(self, seconds: int) -> None:
        if self.audio.player.path is None:
            self.statusBar().showMessage("No audio in this lecture yet.", 4000)
            return
        self.audio.seek(seconds)

    def _note_context(self) -> dict:
        """What a paragraph started now should remember: audio position and the PDF page in view."""
        context = {}
        position = self.audio.audio_position()
        if position is not None:
            context.update(audio=position[0].stem, t=round(position[1], 1), clock=f"{clock_time(*position):%H:%M}")
        viewer, document = self.documents.viewer, self.documents.current_document()
        if document and viewer.current() and viewer.isVisible() and not viewer.visibleRegion().isEmpty():
            types = document.types
            context.update(doc=document.folder, pdf=document.path.name, page=viewer.current()[1], type=types[0] if types else "")
        return context

    def _on_page_turned(self, page: int) -> None:
        document = self.documents.current_document()
        if document is not None:
            self.audio.mark_slide(document.folder, document.path.name, page)

    def _add_figure(self, data: dict) -> None:
        """A snip from the PDF viewer: store it with the lecture and put it into the notes."""
        document = self.documents.current_document()
        lecture = self.ensure_lecture(Path(data["pdf"]).stem)
        if lecture is None:
            return
        prefix = "" if document.unit == "slide" else f"{document.type_label}: "
        caption = f"{prefix}{data['pdf']}, {document.unit} {data['page']}"
        source = {k: data[k] for k in ("pdf", "page", "text", "tables")} | {"doc": document.folder, "caption": caption}
        png = lecture.add_figure(data["png"], source)
        self.notes_action.setChecked(True)
        self.notes.insert_figure(png, caption, data["tables"])
        found = f" with {len(data['tables'])} table(s) as text" if data["tables"] else ""
        self.statusBar().showMessage(f"Added figure from {caption} to your notes{found}.", 6000)

    def _link_page(self, target: dict) -> None:
        document = self.documents.current_document()
        if self.ensure_lecture(Path(target["pdf"]).stem) is not None:
            self.notes_action.setChecked(True)
            types = document.types
            self.notes.insert_slide_link({"doc": document.folder, "type": types[0] if types else "", **target})

    def _jump_to_anchor(self, context: dict) -> None:
        if "t" in context:
            if context.get("audio"):
                self._seek_audio(context["audio"], context["t"])
            else:
                self._seek_from_notes(int(context["t"]))
        if context.get("doc") and context.get("pdf"):
            self.workbench.set_shown("documents", True)
            if not self.documents.open_page(context["doc"], context["pdf"], context.get("page", 1)):
                self.statusBar().showMessage(f"“{context['pdf']}” is no longer there.", 4000)

    def _seek_audio(self, stem: str, seconds: float) -> None:
        if not self.audio.select_stem(stem):
            self.statusBar().showMessage(f"Audio file for '{stem}' not found.", 4000)
            return
        self.audio.seek(seconds)

    def _still_recording(self, target: Lecture) -> bool:
        """A jump must not take the notes away in the middle of a recording."""
        if not self.audio.recording or self._is_open(target):
            return False
        self.statusBar().showMessage(f"Still recording: this is in “{target.name}”. Your open lecture stays; look it up after you stop.", 8000)
        return True

    def _jump_to_source(self, source: dict) -> None:
        """A stored source, from a guide, a question or the documents list, to the page or moment it means."""
        subject = self.subject
        if subject is None:
            return
        if source.get("kind") in ("own", "prof"):
            self.statusBar().showMessage(f"{source.get('label')} is not in your material: nothing to open.", 6000)
            return
        view = load_subject(subject, self.professors, pages=False)
        target = locate(view, source)
        if target is None and source.get("kind") == "figure":
            lecture = view.lecture(source.get("lecture", ""))
            target = {"lecture": lecture.lecture} if lecture else None
        if target is None:
            self.statusBar().showMessage(f"{source.get('label') or 'That source'} is no longer there.", 6000)
            return
        if "pdf" in target:
            document = view.document(source.get("doc", ""))
            listed = {d.path: d for d in self.documents.documents}
            here = next((listed[o.path] for o in document.occurrences if o.path in listed), None) if document else None
            if here is not None:  # also a deck shared with the open lecture: no reason to leave it
                self._open_document_page(here.folder, here.path.name, target["page"], source.get("label", ""))
                return
        lecture = target.get("lecture")
        if lecture is not None and not self._is_open(lecture):
            if self._still_recording(lecture):
                return
            self.sidebar.refresh(select=lecture)  # opens it via lectureSelected
        if "audio" in target:
            self._seek_audio(target["audio"], target["t"])
        elif "pdf" in target:
            self._open_document_page(target["doc"], target["pdf"], target["page"], source.get("label", ""))
        else:
            self.notes_action.setChecked(True)

    def _open_document_page(self, folder: str, pdf: str, page: int, label: str = "") -> None:
        self.workbench.set_shown("documents", True)
        if not self.documents.open_page(folder, pdf, page):
            self.statusBar().showMessage(f"{label or pdf} is not in this lecture's documents.", 6000)

    def transcribe(self, audio_path: Path, automatic: bool = False) -> bool:
        """Queue a whisper.cpp transcription (see the activity indicator, bottom right).
        ``automatic``: queued by :meth:`catch_up`, so nothing pops up and no pane is switched.
        Returns whether a job was queued."""
        problems = transcriber.check_setup(self.settings)
        if problems:
            if not automatic:
                QMessageBox.warning(self, "Transcription", "\n\n".join(problems))
            return False
        key = ("transcribe", str(audio_path))
        # The file may belong to a lecture other than the open one (recording kept
        # running while switching), so derive it from the path: <Subject>/Lectures/<Lecture>/audio/<file>.
        lecture = Lecture(Subject(audio_path.parents[3]), audio_path.parents[1])
        language = lecture.subject.meta.get("language") or self.settings.whisper_language
        prompt = f"{lecture.subject.name}."  # primes subject vocabulary

        def job(progress, control):
            result = transcriber.transcribe(
                audio_path, self.settings, progress=progress, language=language, prompt=prompt, control=control
            )
            relevance.apply_exam_cues(result)  # stage 1: instant, offline
            folder = lecture.dir("transcripts")
            old = folder / f"{Path(result.audio).stem}.json"
            if old.exists():  # transcribing again must not lose the recording's id or labels set by hand
                try:
                    result.carry_over(transcriber.Transcript.load(old))
                except (OSError, ValueError, TypeError) as exc:
                    print(f"Could not read the old transcript {old.name}: {exc}")
            result.save(folder)
            return result

        def done(result):
            self.statusBar().showMessage(f"Transcribed {audio_path.name}: {len(result.segments)} segments.", 8000)
            self.ai.refresh()
            if self._is_open(lecture):
                self.transcript.refresh(select_stem=audio_path.stem)
                self.recordings.refresh()
                if not automatic:
                    self.workbench.inspector.show_pane("transcript")
            if self.settings.sort_handler == "local":
                self.classify(lecture, only=audio_path.stem, automatic=True)  # stage 3; re-indexes when done
            else:
                self.schedule_index(lecture)

        def failed(message):
            if automatic:
                self._catch_up_failures[key] = self._catch_up_failures.get(key, 0) + 1
                self.statusBar().showMessage(
                    f"Could not transcribe {audio_path.name}: {message.splitlines()[0] if message else 'unknown error'} "
                    "— try “Transcribe” in the Recordings panel.",
                    12000,
                )
            else:
                QMessageBox.warning(self, "Transcription failed", message)

        queued = self.jobs.submit("transcribe", f"Transcribing {audio_path.stem}", job, done, failed, key=key)
        if queued is None and not automatic:
            self.statusBar().showMessage(f"{audio_path.name} is already being transcribed.", 4000)
        return queued is not None

    # --- catching up: everything not transcribed or not sorted yet ----------

    # --- updates: the everyday (stable) app keeps itself current -------------

    def check_for_updates(self, manual: bool = False) -> None:
        """Stable only: fetch what was released and install it; it is used from the next start.
        By itself this runs once after start (Settings → General); ``manual`` is the menu command."""
        if updater.channel() != "stable":
            if manual:
                QMessageBox.information(
                    self,
                    "Updates",
                    "This is UniVerse Dev: it runs your working copy and never updates itself.\n\n"
                    "The everyday app, UniVerse, follows the stable branch (tools/release.sh moves it).",
                )
            return
        if self._updating or not (manual or self.settings.auto_update):
            return
        self._updating = True

        def done(found) -> None:
            self._updating = False
            if found is None:
                if manual:
                    QMessageBox.information(self, "Updates", f"UniVerse {__version__} is up to date.")
                return
            what = f"UniVerse {found.version}" if found.version and found.version != __version__ else "An update"
            self.statusBar().showMessage(f"{what} is installed — quit and open UniVerse again to use it.")
            self._offer_restart(what)
            if manual:
                notes = "\n".join(f"• {line}" for line in found.notes)
                QMessageBox.information(
                    self, "Updates", f"{what} is installed. Quit and open UniVerse again to use it.\n\n{notes}"
                )
            elif not self.isActiveWindow():
                notify("UniVerse was updated", "Quit and open it again to use the new version.")

        def failed(message: str) -> None:
            self._updating = False
            if manual:
                QMessageBox.warning(self, "Updates", f"Could not update:\n{message}")
            else:  # offline in the lecture hall is normal: say it quietly, try again next start
                self.statusBar().showMessage(f"No update check: {message}", 6000)

        self._start(Worker(updater.update), done, failed)

    def _offer_restart(self, what: str) -> None:
        """A button that stays in the status bar: a message alone is gone with the next one, and the
        new version only runs after a restart."""
        if getattr(self, "_restart_btn", None) is not None:
            return
        self._restart_btn = QPushButton("Restart to update")
        self._restart_btn.setObjectName("primaryButton")
        self._restart_btn.setToolTip(f"{what} is installed. Quit UniVerse and open it again with the new version.")
        self._restart_btn.clicked.connect(self.restart_app)
        self.statusBar().addPermanentWidget(self._restart_btn)

    def restart_app(self) -> None:
        """Quit (with the usual questions about a running recording) and open the app again."""
        bundle = updater.app_bundle(QApplication.applicationFilePath())
        if bundle is None:
            QMessageBox.information(self, "Updates", "Quit UniVerse and open it again to use the new version.")
            return
        if not self.close():  # a running recording or AI job, and the student said no
            return
        updater.reopen_after_exit(bundle, os.getpid())
        QApplication.quit()

    def start_catching_up(self) -> None:
        """Whatever was left open (imported audio, a quit in mid-queue, the local AI not running
        then) is picked up shortly after start and looked for again every few minutes. Called by
        the app's entry point, so a window built elsewhere (tests) starts no work on its own."""
        self._catch_up_timer.start()
        QTimer.singleShot(CATCH_UP_AFTER_START_MS, self.catch_up)
        QTimer.singleShot(UPDATE_AFTER_START_MS, self.check_for_updates)
        QTimer.singleShot(CATCH_UP_AFTER_START_MS, lambda: recently_deleted.discard_expired(self.workspace.root, move_to_trash))

    def catch_up(self, manual: bool = False) -> None:
        """Queue every recording without a transcript and every transcript the local AI has
        not sorted, in all subjects. Runs by itself (Settings: auto-transcribe, sort with the
        local AI); ``manual`` is the menu command, which also retries what failed before."""
        if manual:
            self._catch_up_failures.clear()
        elif not self._catch_up_timer.isActive():
            return  # not switched on (see start_catching_up)
        if self._catching_up:
            self._catch_up_again = True
            return
        settings = self.settings
        ready = not transcriber.check_setup(settings)
        want_transcripts = ready and (manual or settings.auto_transcribe)
        # Work handed to Claude (or switched off) never runs here, not even from the menu.
        want_sorting = settings.sort_handler == "local" or (manual and settings.local_ai and settings.sort_handler == "manual")
        want_pdfs = local_conversion.installed() and (  # Marker and MinerU on this Mac: offline
            settings.pdf_handler == "local" or (manual and settings.local_pdf and settings.pdf_handler == "manual")
        )
        if not (want_transcripts or want_sorting or want_pdfs):
            if manual:
                self.statusBar().showMessage("Transcription is not set up — see Tools → Check Transcription Setup.", 8000)
            return
        recorder = self.audio.recorder
        skip = frozenset({recorder.path}) if self.audio.recording and recorder.path else frozenset()

        def look():
            ai_running = False
            if want_sorting:
                try:
                    local_llm.find_server(settings)
                    ai_running = True
                except local_llm.LocalLLMUnavailable:
                    pass  # sorting waits until the local AI runs; the next sweep asks again
            pdfs = backlog.unconverted_pdfs(self.workspace) if want_pdfs else []
            return backlog.find(self.workspace, want_transcripts, ai_running, skip), ai_running, pdfs

        def found(result) -> None:
            self._catching_up = False
            open_work, ai_running, pdfs = result
            tried = self._catch_up_failures
            queued = 0
            ignored = set(settings.work_ignored)  # left out in the work overview
            for path in open_work.untranscribed:
                if backlog.transcribe_key(path) in ignored:
                    continue
                if tried.get(("transcribe", str(path)), 0) < CATCH_UP_TRIES["transcribe"] and path.exists():
                    queued += self.transcribe(path, automatic=True)
            for lecture, stem in open_work.unsorted:
                key = ("classify", str(lecture.path), stem)
                if backlog.sort_key(lecture, stem) in ignored:
                    continue
                if tried.get(key, 0) < CATCH_UP_TRIES["classify"] and lecture.path.exists():
                    queued += self.classify(lecture, only=stem, automatic=True)
            # The open subject's PDFs first: those are the ones about to be studied.
            here = self.subject.path if self.subject is not None else None
            converting = 0
            for work in sorted(pdfs, key=lambda w: w.subject.path != here):
                if backlog.pdf_key(work.subject, work.key) in ignored:
                    continue
                if tried.get(("convert", str(work.subject.path), work.key), 0) < CATCH_UP_TRIES["convert"]:
                    converting += self.convert_pdf(work)
            if queued or converting:
                parts = [f"{queued} recording{'s' * (queued != 1)} to transcribe or sort"] if queued else []
                parts += [f"{converting} PDF{'s' * (converting != 1)} to convert"] if converting else []
                self.statusBar().showMessage(f"Catching up: {' and '.join(parts)} queued (progress: bottom right).", 8000)
            elif manual:
                waiting = "" if ai_running or not want_sorting else " Sorting waits for the local AI (start LM Studio)."
                self.statusBar().showMessage(f"Nothing left to transcribe.{waiting}", 8000)
            self._look_again()

        def lost(_message: str) -> None:
            self._catching_up = False
            self._look_again()

        self._catching_up = True
        self._start(Worker(look), found, lost)

    def _look_again(self) -> None:
        if self._catch_up_again:
            self._catch_up_again = False
            QTimer.singleShot(0, self.catch_up)

    def show_overview(self) -> None:
        """The work overview: queue, everything still open, and controls for both."""
        existing = getattr(self, "_overview", None)
        if existing is not None and isValid(existing) and existing.isVisible():
            existing.raise_()
            existing.activateWindow()
            return
        dialog = self._overview = WorkOverview(self.jobs, self.settings, self.workspace, self._run_open_item, self._open_open_item, self)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.setWindowModality(Qt.WindowModality.NonModal)
        dialog.show()

    def _run_open_item(self, item) -> bool:
        if item.kind == "transcribe":
            return self.transcribe(item.payload, automatic=True)
        if item.kind == "sort":
            return self.classify(item.lecture, only=item.payload, automatic=True)
        return self.convert_pdf(item.payload)

    def _open_open_item(self, item) -> None:
        self.sidebar.select_by_name(item.subject.name, item.lecture.name if item.lecture else "")

    def stop_local_work_switched_off(self) -> int:
        """Cancel sorting and conversion jobs whose work is no longer this Mac's (Settings → Automation)."""
        off = {"classify": self.settings.sort_handler != "local", "convert": self.settings.pdf_handler != "local"}
        jobs = [j for j in [self.jobs.current, *self.jobs.queue] if j is not None and off.get(j.kind)]
        for job in jobs:
            self.jobs.cancel(job)
        return len(jobs)

    def convert_pdf(self, work: backlog.PdfWork) -> bool:
        """Queue Marker and MinerU for one document's pages without Markdown (one try per
        session; Tools → Transcribe and Sort Everything Open tries again). Returns whether queued."""
        subject = work.subject
        key = ("convert", str(subject.path), work.key)

        def job(progress, control):
            view = load_subject(subject, self.professors, recordings=False)
            return local_conversion.convert_subject(
                view, control, lambda status: progress(round(status.fraction * 100)), work.redo, only=frozenset({work.key})
            )

        def done(report):
            pages = report.imported_pages
            self.statusBar().showMessage(f"Converted {work.title} on this Mac: {pages} page{'s' * (pages != 1)} to Markdown.", 8000)
            self.ai.refresh()
            self._run_index(lambda: SubjectIndex(subject, self._embedder()).index_documents())

        def failed(message):
            self.ai.refresh()  # the pages finished before the error are saved
            first = message.splitlines()[0] if message else "unknown error"
            self.statusBar().showMessage(f"Could not convert {work.title}: {first} — try “Convert now” in Claude → Slides & PDFs.", 12000)

        pages = work.missing + len(work.recheck)
        verb = "Converting" if work.missing else "Rechecking"
        title = f"{verb} {work.title} ({pages} page{'s' * (pages != 1)})"
        queued = self.jobs.submit("convert", title, job, done, failed, key=key) is not None
        if queued:  # counted when queued: a run that fails, is stopped or leaves pages over waits for the menu
            self._catch_up_failures[key] = self._catch_up_failures.get(key, 0) + 1
            if work.recheck:  # one more local read per page; what still fails goes to Claude
                pdf_conversion.mark_retried(subject, work.key, work.recheck)
        return queued

    def _conversion_job(self, subject) -> object | None:
        """The background conversion running or waiting for ``subject``, for the Claude tab to show."""
        if subject is None:
            return None
        jobs = [j for j in (self.jobs.current, *self.jobs.queue) if j is not None]
        return next((j for j in jobs if isinstance(j.key, tuple) and j.key[:2] == ("convert", str(subject.path))), None)

    # --- relevance: what is lecture content, what is side talk -------------

    def classify(self, lecture: Lecture, only: str = "", automatic: bool = False) -> bool:
        """Queue sorting of transcript segments with the local LLM (lecture / question /
        answer / off_topic, exam hints). ``only`` limits it to one audio stem.
        Returns whether a job was queued."""
        key = ("classify", str(lecture.path), only)
        if self.jobs.find(key):
            if not automatic:
                self.statusBar().showMessage("This transcript is already being sorted.", 4000)
            return False

        def job(progress, control):
            context = relevance.course_context(lecture)  # reads the slides: not on the UI thread
            paths = lecture.transcripts()
            targets = [(n, p) for n, p in enumerate(paths, start=1) if not only or p.stem == only]
            for done_count, (t_no, path) in enumerate(targets):
                transcript = transcriber.Transcript.load(path)
                audio = lecture.dir("audio") / transcript.audio
                found_speakers = transcriber.identify_speakers_in(transcript, audio, self.settings, control)
                if found_speakers:
                    recognised, transcript = transcript, transcriber.Transcript.load(path)
                    transcript.take_speakers(recognised)
                if relevance.apply_exam_cues(transcript) or found_speakers:
                    transcript.save(path.parent)

                def step(pct, k=done_count):
                    progress(int((k * 100 + pct) / len(targets)))

                labels = local_llm.classify(
                    transcript, t_no, lecture.subject.name, context, self.settings, step, control=control
                )
                relevance.apply_labels(lecture, labels, "local")
            return relevance.summary(lecture)

        def done(counts):
            if self._is_open(lecture):
                self.transcript.refresh()
            self.statusBar().showMessage(
                f"Sorted: {counts['exam']} exam-relevant · {counts['question']} questions · "
                f"{counts['off_topic']} private (left out of export & search).",
                10000,
            )
            self.schedule_index(lecture)

        def failed(message):
            self.schedule_index(lecture)
            if automatic:
                self._catch_up_failures[key] = self._catch_up_failures.get(key, 0) + 1
                self.statusBar().showMessage(
                    "Local AI not reachable — transcript not sorted. Start LM Studio, then use "
                    "“Sort with local AI” in the Transcript panel (or let Claude do it via Export).",
                    12000,
                )
            else:
                QMessageBox.warning(self, "Sort with local AI", message)

        return self.jobs.submit("classify", f"Sorting {only or lecture.name}", job, done, failed, key=key) is not None

    def _on_jobs_changed(self) -> None:
        """Mirror the running job in the Recordings and Transcript panels."""
        job = self.jobs.current
        transcribing = job is not None and job.kind == "transcribe"
        classifying = job is not None and job.kind == "classify"
        if transcribing or self.recordings.progress.isVisible():
            self.recordings.set_transcribing(transcribing, job.progress if transcribing else 0)
        if classifying or self.transcript.progress.isVisible():
            self.transcript.set_classifying(classifying, job.progress if classifying else 0)
        self.ai.claude.show_background()

    def _is_open(self, lecture: Lecture) -> bool:
        return self.lecture is not None and self.lecture.path == lecture.path

    def _on_reply_imported(self) -> None:
        """Claude's labels may reach any lecture of the subject."""
        if self.lecture is not None:
            self.transcript.refresh()
        self._reindex_subject()
        self._refresh_welcome()

    def _on_pdf_imported(self, _path: Path) -> None:
        self.catch_up()  # converts it to Markdown in the background, if the converters are installed
        if self.lecture is not None:
            self.schedule_index(self.lecture)
        subject = self.subject
        if subject is not None:  # past exams and tasks belong to no lecture
            self._run_index(lambda: SubjectIndex(subject, self._embedder()).index_documents())
        self.ai.refresh()

    def _on_documents_deleted(self, docs: list[Document]) -> None:
        subject = self.subject  # search must not find them any more
        if self.lecture is not None and any(doc.lecture for doc in docs):
            self.schedule_index(self.lecture)
        if subject is not None and any(not doc.lecture for doc in docs):
            self._run_index(lambda: SubjectIndex(subject, self._embedder()).index_documents())
        self.ai.refresh()
        what = f"“{docs[0].path.name}”" if len(docs) == 1 else f"{len(docs)} documents"
        self.statusBar().showMessage(f"Deleted {what}. {RESTORE_HINT}", 6000)

    def show_recently_deleted(self) -> None:
        recently_deleted.discard_expired(self.workspace.root, move_to_trash)
        dialog = RecentlyDeletedDialog(self.workspace, self)
        dialog.restored.connect(self._on_restored)
        dialog.exec()
        dialog.deleteLater()

    def _on_restored(self, restored: list) -> None:
        """Show what came back, and let search find it again."""
        for entry, owner in restored:
            if isinstance(owner, Lecture):
                self.schedule_index(owner)
            elif entry.kind == recently_deleted.DOCUMENT:
                self._run_index(lambda subject=owner: SubjectIndex(subject, self._embedder()).index_documents())
        self.sidebar.refresh(select=self.lecture or self.subject)
        self.documents.refresh()
        self.audio.filesChanged.emit()
        self.transcript.refresh()
        self.ai.refresh()
        self._refresh_welcome()
        what = f"“{restored[0][0].name}”" if len(restored) == 1 else f"{len(restored)} items"
        self.statusBar().showMessage(f"Restored {what}.", 6000)

    def _reindex_subject(self) -> None:
        subject = self.subject
        if subject is not None:
            self._run_index(lambda: SubjectIndex(subject, self._embedder()).index_all())

    def _refresh_welcome(self) -> None:
        if self.lecture is None:
            self.welcome.show_subject(self.subject)

    # --- search index -------------------------------------------------------

    def _embedder(self):
        return get_embedder(self.settings.embedding_model)

    def _run_index(self, fn, on_done=None) -> None:
        self._start(
            Worker(fn),
            on_done,
            lambda msg: self.statusBar().showMessage(f"Indexing failed: {msg}", 8000),
            pool=workers.index_pool,
        )

    def schedule_index(self, lecture: Lecture) -> None:
        self._run_index(lambda: SubjectIndex(lecture.subject, self._embedder()).index_lecture(lecture))

    def _rebuild_index(self) -> None:
        subject = self.subject
        if subject is None:
            return
        self.statusBar().showMessage(f"Rebuilding search index for {subject.name}…")
        self.notes.save()
        self._run_index(
            lambda: SubjectIndex(subject, self._embedder()).index_all(),
            lambda n: self.statusBar().showMessage(f"{subject.name}: indexed {n} chunks.", 8000),
        )

    def search(self, query: str, lecture_only: bool) -> None:
        subject = self.subject
        if subject is None:
            self.ai.show_results([])
            return
        lecture_name = self.lecture.name if lecture_only and self.lecture else None
        wanted = subject.path

        def done(hits) -> None:
            if self.subject is None or self.subject.path != wanted:
                return
            self.ai.show_results(hits)

        self._start(
            Worker(lambda: SubjectIndex(subject, self._embedder()).search(query, limit=12, lecture=lecture_name)),
            done,
            lambda msg: QMessageBox.warning(self, "Search", msg),
            pool=workers.index_pool,
        )

    def _open_hit(self, hit) -> None:
        if hit is None or self.subject is None:
            return
        if hit.lecture and (self.lecture is None or hit.lecture != self.lecture.name):  # past exams and tasks have none
            lecture = self.subject.lecture(hit.lecture)
            if lecture is not None and self._still_recording(lecture):
                return
            self.sidebar.select_by_name(self.subject.name, hit.lecture)
        target = hit_target(hit)
        if target is None:
            return
        kind, name, value = target
        if kind == "audio":
            self._seek_audio(name, value)
        else:
            self.documents.open_page(kind, name, int(value))
            self.workbench.set_shown("documents", True)

    # --- professors ---------------------------------------------------------

    def _manage_professors(self) -> None:
        ProfessorManager(self.professors, self).exec()
        self._refresh_professor()

    def _assign_professor(self, target: Subject | Lecture) -> None:
        current = target.meta.get("professor_id", "")
        dialog = AssignProfessorDialog(self.professors, target.name, current, self)
        if dialog.exec():
            target.update_meta(professor_id=dialog.selected_id())
            self._refresh_professor()

    def _refresh_professor(self) -> None:
        self.ai.refresh()
        if self.lecture is not None:
            self.lecture_view.show_lecture(self.lecture)

    # --- misc ---------------------------------------------------------------

    def _import_pdf(self) -> None:
        self.workbench.set_shown("documents", True)
        self.documents.import_pdf()

    def _export_for_claude(self) -> None:
        """With the choices on the Claude tab, whatever they are right now."""
        if self.subject is None:
            self.statusBar().showMessage("Pick a subject first.", 4000)
            return
        self.workbench.show_pane("ai")
        self.ai.show_export()
        self.notes.save()
        self.ai.claude.export()

    def _focus_import(self) -> None:
        if self.subject is None:
            self.statusBar().showMessage("Pick a subject first.", 4000)
            return
        self.workbench.show_pane("ai")
        self.ai.show_import()

    def _edit_exam(self, subject: Subject) -> None:
        ExamDialog(subject, self._events, self).exec()
        self.ai.refresh()
        self._refresh_welcome()

    def _scan_iphone_name(self, choose: bool = False) -> str:
        """The iPhone to scan with: the remembered one, the only one, or the one picked now."""
        from ..services import iphone_scan

        names = iphone_scan.devices()
        saved = self.settings.scan_iphone
        if not names or (saved in names and not choose):
            return saved if names else ""
        if len(names) == 1 and not saved:
            return names[0]
        current = names.index(saved) if saved in names else 0
        away = f"{saved} is out of reach. " if saved and saved not in names else ""  # never switch phones unasked
        question = away + "Which iPhone scans your notes?"
        name, ok = QInputDialog.getItem(self, "Scan with iPhone", question, names, current, False)
        if not ok:
            return ""
        self.settings.scan_iphone = name
        self.settings.save()
        return name

    def _choose_scan_iphone(self) -> None:
        from ..services import iphone_scan

        if not iphone_scan.devices():
            self.statusBar().showMessage("No iPhone found: same Apple account, Wi-Fi and Bluetooth on?", 8000)
        elif name := self._scan_iphone_name(choose=True):
            self.statusBar().showMessage(f"Notes are scanned with {name}.", 6000)

    def _scan_notes(self) -> None:
        """H1, way 1: opens the document scanner on the iPhone; its pages are filed as "Handwritten
        notes" with the open lecture (or the one that ran last). A second click starts over."""
        from ..services import iphone_scan, note_scans

        if self._phone_scan is not None:
            self._end_phone_scan(cancel=True)
        if not iphone_scan.devices():
            self._phone_upload()  # no iPhone this Mac can reach: any phone can still send photos
            return
        name = self._scan_iphone_name()
        if not name:
            return
        lecture = self.lecture or (note_scans.target_lecture(self.subject) if self.subject else None) or self.ensure_lecture()
        if lecture is None:
            return
        try:
            self._phone_scan = iphone_scan.Scan(name)
        except iphone_scan.ScanError as exc:
            self.statusBar().showMessage(f"Could not start the scan ({exc}): use the QR code instead.", 8000)
            self._phone_upload()
            return
        self._phone_scan_lecture, self._phone_scan_until = lecture, time.monotonic() + 15 * 60
        self.statusBar().showMessage(
            f"Scan on {name}, then tap Save: the pages go to “{lecture.name}”. Nothing opens? Unlock the iPhone and click again."
        )
        self._phone_scan_timer.start()

    def _end_phone_scan(self, cancel: bool = False) -> None:
        self._phone_scan_timer.stop()
        scan, self._phone_scan = self._phone_scan, None
        if cancel and scan is not None:
            scan.cancel()

    def _poll_phone_scan(self) -> None:
        from ..services import iphone_scan, note_scans

        scan, lecture = self._phone_scan, self._phone_scan_lecture
        state = scan.poll()
        if state == iphone_scan.WAITING:
            if time.monotonic() > self._phone_scan_until:
                self._end_phone_scan(cancel=True)
                self.statusBar().showMessage("The iPhone sent no scan: click Scan to try again.", 8000)
            return
        self._end_phone_scan()
        if state == iphone_scan.CANCELLED:
            self.statusBar().showMessage("Scan cancelled.", 4000)
            return
        if state == iphone_scan.FAILED:
            self.statusBar().showMessage(
                f"The scan failed: {scan.error} Unlock the iPhone and click Scan again, or use Notes → Upload Notes from Phone.", 12000
            )
            return
        try:
            filed = note_scans.receive(lecture.subject, lecture, scan.files())
        except Exception as exc:  # a broken scan must not take the app down; the pages stay in the inbox
            self.statusBar().showMessage(f"Scan could not be filed: {exc}", 12000)
            return
        if not filed:
            self.statusBar().showMessage("The iPhone sent no pages.", 8000)
            return
        self.statusBar().showMessage("Filed: " + "; ".join(filed), 8000)
        if self.lecture is not None and self.lecture.path == lecture.path:
            newest = max((d.path for d in lecture.documents()), key=lambda p: p.stat().st_ctime)
            self.documents.active_tags.clear()  # the new scan must show up
            self.documents.refresh(select=newest)
        self.schedule_index(lecture)
        self.ai.refresh()

    def _phone_upload(self) -> None:
        """H1, way 2: any phone in the same Wi-Fi, through a web page behind a QR code."""
        from .phone_upload_dialog import PhoneUploadDialog

        if self.subject is None:
            QMessageBox.information(self, "Upload Notes from Phone", "Open a subject first.")
            return
        subject, lecture = self.subject, self.lecture
        self._scan_target, self._scan_until = (subject, lecture), time.monotonic() + 20 * 60
        timer = getattr(self, "_scan_timer", None)
        if timer is None:
            timer = self._scan_timer = QTimer(self, interval=2000)
            timer.timeout.connect(lambda: self._collect_scans())
        timer.start()
        try:
            dialog = PhoneUploadDialog(subject, lecture, self)
        except OSError as exc:
            QMessageBox.warning(self, "Upload Notes from Phone", f"Could not start the upload page: {exc}")
            return
        dialog.exec()

    def _collect_scans(self) -> None:
        from ..services import note_scans

        subject, lecture = self._scan_target
        if time.monotonic() > self._scan_until:
            self._scan_timer.stop()
        try:
            filed = note_scans.collect(subject, lecture)
        except Exception as exc:  # a broken photo must not take the app down
            self.statusBar().showMessage(f"Scan could not be filed: {exc}", 8000)
            return
        if filed:
            self.statusBar().showMessage("Filed: " + "; ".join(filed), 8000)
            self.sidebar.refresh(select=lecture or self.lecture)

    def _reveal(self) -> None:
        target = self.lecture.path if self.lecture else self.subject.path if self.subject else self.workspace.root
        subprocess.run(["open", str(target)])

    def _open_settings(self) -> None:
        if SettingsDialog(self.settings, self).exec():
            # panels that show a setting read it once; bring them up to date
            self.recordings.auto.setChecked(self.settings.auto_transcribe)
            self.recordings._fill_speech_settings()
            self.record_controls._update_mic_tooltip()
            self.activity._apply_battery_rules()
            self.activity.refresh()
            self.ai.claude.show_api_mode()
            self.stop_local_work_switched_off()
            self.catch_up()  # auto-transcribe or the local AI may just have been switched on
            overview = getattr(self, "_overview", None)
            if overview is not None and isValid(overview) and overview.isVisible():
                overview._fill()  # an open work overview shows who does what: bring it up to date
            if not self.settings.moodle_calendar_url:
                self._set_events([])
            self.refresh_moodle()

    def _set_presence_log(self, on: bool) -> None:
        self.settings.presence_log = bool(on)
        try:
            self.settings.save()
        except OSError as exc:
            self.statusBar().showMessage(f"Could not save the setting: {exc}", 8000)
        self.presence_action.setChecked(bool(on))
        self.presence.follow_settings()
        self.statusBar().showMessage("Learning time is logged per minute; no image is kept." if on else "Learning-time log is off.", 6000)

    def _export_package(self) -> None:
        from ..services import course_package
        from ..services.study_store import StudyStore

        if self.subject is None:
            QMessageBox.information(self, "Export Course Package", "Open a subject first.")
            return
        view = load_subject(self.subject, self.professors)
        start = str(Path.home() / "Desktop" / course_package.default_name(view))
        path, _ = QFileDialog.getSaveFileName(self, "Export Course Package", start, "UniVerse package (*.universe)")
        if not path:
            return
        try:
            manifest = course_package.export(self.subject, view, StudyStore(self.subject).knowledge(), Path(path), self.professors)
        except OSError as exc:
            QMessageBox.warning(self, "Export Course Package", f"Could not write the package: {exc}")
            return
        QMessageBox.information(
            self, "Export Course Package",
            course_package.summary(manifest) + "\n\nYour answers, notes, scans, profile and chats are never in a package. "
            "Share slide text and transcripts only where the lecturer agreed (Tools → Sharing of Sources).",
        )

    def _import_package(self) -> None:
        from ..services import course_package
        from ..services.study_store import StudyStore

        path, _ = QFileDialog.getOpenFileName(self, "Import Course Package", str(Path.home() / "Downloads"), "UniVerse package (*.universe)")
        if not path:
            return
        try:
            result = course_package.install(Path(path), self.workspace, StudyStore, self.professors)
        except (course_package.PackageError, OSError) as exc:
            QMessageBox.warning(self, "Import Course Package", str(exc))
            return
        self.sidebar.refresh()
        QMessageBox.information(self, "Import Course Package", course_package.describe_import(result))

    def _edit_sharing(self) -> None:
        if self.subject is None:
            QMessageBox.information(self, "Sharing of Sources", "Open a subject first.")
            return
        from .sharing_dialog import SharingDialog

        SharingDialog(self.subject, load_subject(self.subject, self.professors), self).exec()

    def _efficiency_changed(self) -> None:
        """The Efficiency menu or the automatic Battery saver switched features: everything that shows or uses one follows."""
        self.recordings.auto.setChecked(self.settings.auto_transcribe)
        self.ai.tutor.attention.settings_changed()
        self.presence.follow_settings()
        self.ai.tutor._mark_spelling()
        self.stop_local_work_switched_off()
        self.catch_up()  # something heavy may just have been switched back on
        overview = getattr(self, "_overview", None)
        if overview is not None and isValid(overview) and overview.isVisible():
            overview._fill()

    def _set_events(self, events: list) -> None:
        self._events = events
        self.welcome.set_events(events)
        self.ai.set_events(events)

    def refresh_moodle(self) -> None:
        url = self.settings.moodle_calendar_url
        if not url:
            return

        def failed(message: str) -> None:
            self.statusBar().showMessage(f"Moodle calendar not updated: {message}", 8000)

        self._start(
            Worker(lambda: moodle_ical.parse(moodle_ical.fetch(url))),
            on_done=self._set_events,
            on_fail=failed,
        )

    def _check_whisper(self) -> None:
        problems = transcriber.check_setup(self.settings)
        if problems:
            QMessageBox.warning(self, "Transcription Setup", "\n\n".join(problems))
        else:
            QMessageBox.information(
                self,
                "Transcription Setup",
                f"Ready.\nBinary: {self.settings.whisper_binary}\nModel: {self.settings.whisper_model_path()}",
            )

    def _start(self, worker: Worker, on_done=None, on_fail=None, pool=None) -> None:
        # Keep a Python reference until the job finishes so its signals stay alive.
        self._keep_alive.add(worker)
        worker.setAutoDelete(False)

        def finished(result):
            self._keep_alive.discard(worker)
            if on_done:
                on_done(result)

        def failed(message):
            self._keep_alive.discard(worker)
            if on_fail:
                on_fail(message)

        worker.signals.finished.connect(finished)
        worker.signals.failed.connect(failed)
        workers.run(worker, pool)

    def _restore_state(self) -> None:
        if self.settings.window_geometry:
            self.restoreGeometry(QByteArray(base64.b64decode(self.settings.window_geometry)))
        if self.settings.layout:
            self.workbench.restore(self.settings.layout)
        self.inspector_left_action.setChecked(self.workbench.inspector_left())
        self.stacked_action.setChecked(self.workbench.stacked())

    def closeEvent(self, event) -> None:
        if self.audio.recording:
            answer = QMessageBox.question(self, "Quit", "A recording is running. Stop it and quit?")
            if answer != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
        if self.jobs.busy and not self.audio.recording:
            answer = QMessageBox.question(
                self,
                "Quit",
                f"Background AI work is still running ({self.jobs.current.title if self.jobs.current else 'queued'}).\n"
                "Quit anyway? It will be cancelled — you can start it again later with Transcribe / Sort.",
            )
            if answer != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
        # Gone from the screen at once; what follows only finishes up in the background.
        self.presence.close()
        self.hide()
        QApplication.processEvents()
        self._end_phone_scan(cancel=True)  # the scanner on the iPhone closes too
        for timer in (self._moodle_timer, self._catch_up_timer):
            timer.stop()
        for pool in (workers.index_pool, study_pool, poll_pool, playback_pool):
            pool.clear()  # queued, not started: dropped
        self.ai.claude.stop_local()
        self.jobs.shutdown(wait_ms=0)  # cancels; whisper and the converters get SIGTERM
        self.audio.shutdown()
        lecture = self.lecture if self.lecture is not None and self.notes.save() else None
        # Settings first: whatever happens to the work below, the window comes back as it was.
        self.settings.window_geometry = base64.b64encode(bytes(self.saveGeometry())).decode()
        self.settings.layout = self.workbench.state()
        self.settings.last_subject = self.subject.name if self.subject else ""
        self.settings.last_lecture = self.lecture.name if self.lecture else ""
        self.settings.slide_positions = self.documents.viewer.saved_positions()
        self.settings.save()
        if lecture is not None:  # the latest notes searchable next time; after any index write still running
            self._run_index(lambda: SubjectIndex(lecture.subject, self._embedder()).index_lecture(lecture))
        workers.index_pool.waitForDone(QUIT_WAIT_S * 1000)  # a half-written search index is worse than a wait
        deadline = time.monotonic() + QUIT_GRACE_S  # cancelled work: a moment to end cleanly, then the process ends
        for pool in (self.jobs._pool, study_pool, poll_pool, playback_pool):
            pool.waitForDone(max(0, int((deadline - time.monotonic()) * 1000)))
        super().closeEvent(event)
