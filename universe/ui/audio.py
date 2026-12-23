"""Audio: one controller (recorder + player state) and the widgets that show it.

* :class:`RecordControls` — the big Record button, timer, level meter and mic
  picker in the main toolbar. Always usable; the main window creates a lecture
  on the fly if none is open.
* :class:`PlayerBar` — playback under the notes, so timestamps and audio sit
  together.
* :class:`RecordingsPanel` — the "Recordings" pane: file list, import,
  transcription, auto-transcribe.
"""

from __future__ import annotations

import subprocess
import time
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QMimeData, QObject, Qt, QThreadPool, QTimer, Signal
from PySide6.QtGui import QAction, QActionGroup, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QProgressBar,
    QPushButton,
    QSlider,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ..config import LANGUAGES, Settings, installed_models
from ..services.audio_player import AudioPlayer, PlaybackUnavailable, duration, playable_path, ready_playable_path
from ..services.audio_recorder import AudioRecorder
from ..services import live_check
from ..services.live_check import LiveMonitor, LiveStatus
from ..services.stop_reminder import StopReminder
from ..services.timestamps import format_seconds
from ..storage import Lecture, clock_time, write_slide_marks, write_timeline
from . import icons, style
from .workers import Worker

MIC_PRIVACY_URL = "x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone"
SILENCE_AFTER_S = 4.0
MAX_REOPENS = 2  # fresh streams tried when the microphone stops delivering, before telling the student
ROLE = Qt.ItemDataRole.UserRole


# One conversion at a time: picking lectures quickly must not start a pile of afconverts.
playback_pool = QThreadPool()
playback_pool.setMaxThreadCount(1)


def open_mic_privacy_settings() -> None:
    subprocess.run(["open", MIC_PRIVACY_URL])


class AudioController(QObject):
    filesChanged = Signal()
    filesImported = Signal()  # audio came in from outside: it may want a transcript
    currentChanged = Signal()
    recordingChanged = Signal(bool)
    recordingFinished = Signal(object)  # Path
    transcribeRequested = Signal(object)  # Path
    silenceDetected = Signal()
    stopSuggested = Signal(str, int)  # "silence" | "paused", minutes it has lasted: forgotten to stop?
    error = Signal(str)
    status = Signal(str)  # a short note for the status bar
    tick = Signal()

    def __init__(self, settings: Settings, parent=None):
        super().__init__(parent)
        self.settings = settings
        self.recorder = AudioRecorder(sample_rate=settings.sample_rate)
        self.player = AudioPlayer()
        self.lecture: Lecture | None = None
        self.recording_lecture: Lecture | None = None
        self._timeline: list = []  # (offset, clock time) of the running recording, see storage.read_timeline
        self._slide_marks: list[dict] = []  # page turns of the running recording
        self.live: LiveMonitor | None = None
        self._silence_warned = False
        self._reopens = 0  # fresh streams opened for the running recording since audio last flowed
        self._frames_at_reopen = 0
        self._stall_warned = False
        self._stop_reminder = StopReminder(settings.stop_reminder_minutes * 60)
        self._preparing: dict[Path, Worker] = {}  # playback copies being made in the background
        self._play_when_ready: float | None = None  # play was pressed before the copy was ready

        self.timer = QTimer(self, interval=100)
        self.timer.timeout.connect(self._on_tick)
        self.timer.start()

    # --- lecture / files ----------------------------------------------------

    def set_lecture(self, lecture: Lecture | None) -> None:
        self.player.stop()
        self.lecture = lecture
        # newest recording names sort last; the one still being written isn't playable yet
        files = [p for p in self.files() if not (self.recording and p == self.recorder.path)]
        self._load(files[-1] if files else None)
        self.filesChanged.emit()

    def files(self) -> list[Path]:
        return self.lecture.audio_files() if self.lecture and self.lecture.path.exists() else []

    @property
    def current(self) -> Path | None:
        return self.player.path

    def select(self, path: Path | None) -> None:
        if path != self.player.path:
            self._load(path)

    def select_stem(self, stem: str) -> bool:
        for path in self.files():
            if path.stem == stem:
                self.select(path)
                return True
        return False

    def _load(self, path: Path | None) -> None:
        self._play_when_ready = None
        if path is None or not AudioPlayer.available():
            if AudioPlayer.available():
                self.player.unload()
        else:
            try:
                source = ready_playable_path(path)
                if source is not None:
                    self.player.load(path, source)
                else:
                    # .m4a and similar need a WAV copy (a few seconds per hour of audio): made in the
                    # background, so opening a lecture never waits for it.
                    self.player.load_pending(path)
                    self._prepare(path)
            except Exception as exc:
                self.error.emit(f"Cannot play {path.name}: {exc}")
                self.player.unload()
        self.currentChanged.emit()

    def _prepare(self, path: Path) -> None:
        for other, waiting in list(self._preparing.items()):
            if other != path and playback_pool.tryTake(waiting):  # not started yet: no longer wanted
                self._preparing.pop(other)
        if path in self._preparing:
            return
        worker = Worker(playable_path, path)
        worker.setAutoDelete(False)
        self._preparing[path] = worker

        def done(source) -> None:
            self._preparing.pop(path, None)
            if self.player.path != path or not self.player.pending:
                return  # another file was picked meanwhile; the copy stays cached for later
            self.player.set_source(source)
            self.currentChanged.emit()
            start, self._play_when_ready = self._play_when_ready, None
            if start is not None:
                self._playing(lambda: self.player.play(start))

        def failed(message: str) -> None:
            self._preparing.pop(path, None)
            if self.player.path == path and self.player.pending:
                self._play_when_ready = None
                self.error.emit(f"Cannot play {path.name}: {message}")

        worker.signals.finished.connect(done)
        worker.signals.failed.connect(failed)
        playback_pool.start(worker)

    def import_files(self, paths: list[Path]) -> None:
        if self.lecture is None or not paths:
            return
        last = None
        for path in paths:
            last = self.lecture.import_file(path, "audio")
        self.filesChanged.emit()
        self.select(last)
        self.filesImported.emit()

    def release(self) -> None:
        """Let go of open files (before the sidebar renames/deletes folders)."""
        self.player.unload()
        self.currentChanged.emit()

    # --- recording ----------------------------------------------------------

    @property
    def recording(self) -> bool:
        return self.recorder.recording

    def start_recording(self, lecture: Lecture) -> bool:
        self.player.pause()
        path = lecture.new_recording_path()
        try:
            self.recorder.start(path, self.settings.input_device)
        except Exception as exc:
            self.error.emit(f"Could not start recording: {exc}")
            return False
        self.recording_lecture = lecture
        self._timeline = [(0.0, datetime.now())]
        self._slide_marks = []
        write_timeline(path, self._timeline)
        self._silence_warned = False
        self._reopens, self._frames_at_reopen, self._stall_warned = 0, 0, False
        self._stop_reminder.restart()
        language = lecture.subject.meta.get("language") or self.settings.whisper_language
        self.live = LiveMonitor(self.settings, language=language)
        self.recorder.monitor = self.live
        self.live.start()
        self.recordingChanged.emit(True)
        return True

    def stop_recording(self) -> None:
        if not self.recorder.recording:
            return
        if self.live is not None:
            self.live.stop()
        self.recorder.monitor = self.live = None  # detach first: the audio callback stays minimal while stopping
        path = self.recorder.stop()
        lecture, self.recording_lecture = self.recording_lecture, None
        self.recordingChanged.emit(False)
        if path is None or not path.exists():
            return
        if len(self._slide_marks) == 1:  # no page was turned, so the page open at the start is not on file yet
            write_slide_marks(path, self._slide_marks)
        if lecture is not None and self.lecture is not None and lecture.path == self.lecture.path:
            self.filesChanged.emit()
            self.select(path)
        self.recordingFinished.emit(path)
        if self.recorder.frames_written == 0:
            self.error.emit(
                f"Nothing was recorded in {path.name}: the microphone delivered no audio. "
                "Pick another microphone under Audio → Microphone and record again."
            )
            return
        if self.settings.auto_transcribe:
            self.transcribeRequested.emit(path)

    def _recording_open_lecture(self) -> bool:
        return bool(self.recording and self.recording_lecture and self.lecture and self.recording_lecture.path == self.lecture.path)

    def start_slide_marks(self, doc: str, pdf: str, page: int) -> None:
        """The page open as recording starts: goes on file with the first turn, which dates it."""
        self._slide_marks = [{"offset": 0.0, "doc": doc, "pdf": pdf, "page": page}]

    def mark_slide(self, doc: str, pdf: str, page: int) -> None:
        """A page turn. Only then is anything written, so a slide timeline costs no battery."""
        if not self._recording_open_lecture():
            return
        mark = {"offset": round(self.recorder.elapsed(), 1), "doc": doc, "pdf": pdf, "page": page}
        if self._slide_marks and all(self._slide_marks[-1][key] == mark[key] for key in ("doc", "pdf", "page")):
            return
        self._slide_marks.append(mark)
        write_slide_marks(self.recorder.path, self._slide_marks)

    def toggle_pause(self) -> None:
        if self.recorder.paused:
            self.recorder.resume()
            if self.recorder.path is not None:
                self._timeline.append((self.recorder.elapsed(), datetime.now()))
                write_timeline(self.recorder.path, self._timeline)
        else:
            self.recorder.pause()

    def set_device(self, name: str) -> None:
        self.settings.input_device = name
        self.settings.save()

    def time_source(self) -> float | None:
        """Position for note timestamps: live recording of this lecture first, then playback."""
        position = self.audio_position()
        return position[1] if position else None

    def clock(self) -> datetime | None:
        """Time of day at the current recording/playback position."""
        position = self.audio_position()
        return clock_time(*position) if position else None

    def audio_position(self) -> tuple[Path, float] | None:
        """The audio file ``time_source`` refers to, with the position in it."""
        if self.recording and self.recording_lecture and self.lecture and self.recording_lecture.path == self.lecture.path:
            return self.recorder.path, self.recorder.elapsed()
        if self.player.path is not None:
            return self.player.path, self.player.position()
        return None

    # --- playback -----------------------------------------------------------

    def toggle_play(self) -> None:
        if self.player.pending:
            if self._play_when_ready is None:
                self._play_when_ready = self.player.position()
                self.status.emit(f"Preparing {self.player.path.name} for playback — it starts in a moment.")
            else:
                self._play_when_ready = None  # pressed again: don't start after all
        elif self.player.path is not None:
            self._playing(self.player.toggle)

    def seek(self, seconds: float, play: bool = True) -> None:
        if self.player.path is None:
            return
        if self.player.pending:
            self.player.seek(seconds)
            if play or self._play_when_ready is not None:
                self._play_when_ready = max(0.0, seconds)
                self.status.emit(f"Preparing {self.player.path.name} for playback — it starts in a moment.")
            return
        if play:
            self._playing(lambda: self.player.play(max(0.0, seconds)))
        else:
            self._playing(lambda: self.player.seek(seconds))

    def _playing(self, action) -> None:
        """Run a play/seek action; a busy output device becomes a message, not a crash."""
        try:
            action()
        except PlaybackUnavailable as exc:
            self.error.emit(f"Cannot play {self.player.path.name}: {exc}")

    def _check_stall(self) -> None:
        """A microphone that stops delivering blocks (Bluetooth/Continuity hiccup, default input
        switched) would leave an empty file: reopen it, and say so if that does not help."""
        recorder = self.recorder
        if recorder.frames_written > self._frames_at_reopen:  # audio flowed since: start counting afresh
            self._reopens, self._frames_at_reopen = 0, recorder.frames_written
        if not recorder.stalled():
            return
        if self._reopens < MAX_REOPENS:
            self._reopens += 1
            self._frames_at_reopen = recorder.frames_written
            recorder.reopen()
            self.status.emit("No sound came from the microphone — reconnecting it.")
        elif not self._stall_warned:
            self._stall_warned = True
            self.error.emit(
                "No audio is arriving from the microphone, so nothing is being recorded. "
                "Pick another microphone under Audio → Microphone."
            )

    def _on_tick(self) -> None:
        if self.recorder.recording:
            self._check_stall()
        if (
            self.recorder.recording
            and not self._silence_warned
            and not self.recorder.paused
            and self.recorder.elapsed() > SILENCE_AFTER_S
            and self.recorder.peak_level < 0.01
        ):
            self._silence_warned = True
            self.silenceDetected.emit()
        if self.recorder.recording and self.settings.stop_reminder:
            reminder = self._stop_reminder
            reminder.quiet_seconds = self.settings.stop_reminder_minutes * 60  # may change in Settings meanwhile
            now = time.monotonic()
            state = self.live.status.state if self.live is not None else "listening"
            reason = reminder.update(now, state, self.recorder.paused)
            if reason:
                self.stopSuggested.emit(reason, round(reminder.quiet_for(now) / 60))
        self.tick.emit()

    def keep_recording(self) -> None:
        """Answer to the stop reminder: carry on, and ask again only after as much quiet again."""
        self._stop_reminder.restart()

    def shutdown(self) -> None:
        self.stop_recording()
        self.recorder.wait_closed()
        self.player.stop()


class RecordControls(QWidget):
    """Toolbar cluster: Record / Stop, pause, timer, level meter, mic menu."""

    recordClicked = Signal()

    def __init__(self, audio: AudioController, parent=None):
        super().__init__(parent)
        self.audio = audio

        self.record_btn = QPushButton("Record")
        self.record_btn.setObjectName("recordButton")
        self.record_btn.setIcon(icons.dot("white"))
        self.record_btn.setToolTip("Start / stop recording (⌘R)")
        self.record_btn.clicked.connect(self.recordClicked)
        self.pause_btn = QToolButton()
        self.pause_btn.setIcon(icons.icon("pause"))
        self.pause_btn.setToolTip("Pause / resume recording")
        self.pause_btn.clicked.connect(audio.toggle_pause)
        self.time = QLabel("00:00:00")
        self.time.setObjectName("recordTime")
        self.level = QProgressBar(maximum=100, textVisible=False)
        self.level.setObjectName("levelMeter")
        self.level.setFixedSize(90, 8)

        self.mic_btn = QToolButton()
        self.mic_btn.setIcon(icons.icon("mic"))
        self.mic_btn.setObjectName("micButton")
        self.mic_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.mic_menu = QMenu(self)
        self.mic_menu.aboutToShow.connect(self._fill_mic_menu)
        self.mic_btn.setMenu(self.mic_menu)

        self.live = QToolButton()
        self.live.setObjectName("liveCheck")
        self.live.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.live.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.live_menu = QMenu(self)
        self.live_menu.aboutToShow.connect(self._fill_live_menu)
        self.live.setMenu(self.live_menu)
        # The same verdict in a few words, for the field beside Record in the native toolbar.
        self.live_action = QAction(self)
        self.live_action.setVisible(False)
        self.live_state = "listening"

        self.warning = QPushButton("No sound — fix microphone")
        self.warning.setObjectName("warningButton")
        self.warning.setIcon(icons.icon("triangle-alert", style.WARNING))
        self.warning.clicked.connect(self._show_mic_help)
        self.warning.hide()
        self._live_in_toolbar = False

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        self.record_btn.setFixedWidth(118)
        for w in (self.record_btn, self.pause_btn, self.time, self.level, self.live, self.mic_btn, self.warning):
            layout.addWidget(w)
        layout.addStretch()

        audio.recordingChanged.connect(self._on_recording_changed)
        audio.silenceDetected.connect(self.warning.show)
        audio.tick.connect(self._on_tick)
        self._on_recording_changed(False)
        if not AudioRecorder.available():
            self.record_btn.setEnabled(False)
            self.record_btn.setToolTip("Recording unavailable: sounddevice/PortAudio could not be loaded.")
        self._update_mic_tooltip()

    def _on_recording_changed(self, recording: bool) -> None:
        if recording:
            self.record_btn.setText("Stop")
            self.record_btn.setIcon(icons.icon("square", "white"))
        else:
            self.record_btn.setText("Record")
            self.record_btn.setIcon(icons.dot("white"))
        self.record_btn.setProperty("recording", recording)
        self.record_btn.style().unpolish(self.record_btn)
        self.record_btn.style().polish(self.record_btn)
        self.pause_btn.setVisible(recording)
        self.time.setVisible(recording)
        self.level.setVisible(recording)
        self.live.setVisible(recording and not self._live_in_toolbar)
        self.live.setText("Listening…")
        self.live.setIcon(icons.dot(LIVE_COLORS.get("listening", style.NEUTRAL)))
        self._show_live("listening", "Listening…")
        self.live_action.setVisible(recording)
        if not recording:
            self.warning.hide()
            self.level.setValue(0)

    def _on_tick(self) -> None:
        rec = self.audio.recorder
        if rec.recording:
            self.time.setText(format_seconds(rec.elapsed()) + ("  paused" if rec.paused else ""))
            self.level.setValue(int(rec.level * 100))
            self.pause_btn.setIcon(icons.icon("play") if rec.paused else icons.icon("pause"))
            if self.audio.live is not None and not rec.paused:
                status = self.audio.live.status
                self.live.setText(live_summary(status, rec.elapsed()))
                self.live.setIcon(icons.dot(LIVE_COLORS.get(status.state, style.NEUTRAL)))
                details = live_details(status, rec.elapsed()) + "\n\nClick for what the computer heard."
                self.live.setToolTip(details)
                self._show_live(status.state, details)

    def _show_live(self, state: str, details: str) -> None:
        self.live_state = state
        self.live_action.setText(LIVE_SHORT.get(state, "Listening…"))
        self.live_action.setToolTip(details)

    def live_color(self) -> str:
        return LIVE_COLORS.get(self.live_state, style.NEUTRAL)

    def move_live_to_toolbar(self) -> None:
        """The native toolbar shows the verdict beside Record; the status bar keeps time, level and microphone."""
        self._live_in_toolbar = True
        self.live.hide()

    def _fill_live_menu(self) -> None:
        self.live_menu.clear()
        live = self.audio.live
        if live is None:
            return
        status = live.status
        for line in live_details(status, self.audio.recorder.elapsed()).splitlines():
            self.live_menu.addAction(line).setEnabled(False)
        if status.history:
            self.live_menu.addSeparator()
            self.live_menu.addAction("What the computer heard (compare with your ears):").setEnabled(False)
            for heard in reversed(status.history[-8:]):
                text = _clip(heard.text) or "(nothing recognised)"
                if heard.text and heard.state in ("silence", "listening"):
                    text += "  — no clear speech then, probably made up"
                action = self.live_menu.addAction(f"{format_seconds(heard.at)}  {text}")
                action.setEnabled(False)
                action.setIcon(icons.dot(LIVE_COLORS.get(heard.state, style.NEUTRAL)))
        elif not self.audio.settings.live_check:
            self.live_menu.addSeparator()
            self.live_menu.addAction("Live transcription check is off (Settings).").setEnabled(False)

    def _fill_mic_menu(self, menu: QMenu | None = None) -> None:
        """Fill a microphone picker; the toolbar button and Audio → Microphone share it."""
        menu = menu if isinstance(menu, QMenu) else self.mic_menu
        menu.clear()
        current = self.audio.settings.input_device
        names = self.audio.recorder.input_devices(refresh=True)
        group = QActionGroup(menu)
        default = QAction(f"System default ({AudioRecorder.default_input_name() or 'none'})", menu, checkable=True)
        default.setChecked(current == "" or current not in names)
        default.triggered.connect(lambda: self._choose(""))
        group.addAction(default)
        menu.addAction(default)
        menu.addSeparator()
        for name in names:
            action = QAction(name, menu, checkable=True)
            action.setChecked(name == current)
            action.triggered.connect(lambda _=False, n=name: self._choose(n))
            group.addAction(action)
            menu.addAction(action)
        if current and current not in names:  # chosen phone/headset is away: say so instead of hiding it
            menu.addAction(f"{current} (not connected)").setEnabled(False)
        menu.addSeparator()
        if self.audio.recording:  # can't switch mid-recording
            for action in group.actions():
                action.setEnabled(False)
            menu.addAction("Stop the recording to switch microphones.").setEnabled(False)
        menu.addAction(
            "Phone missing? Unlock your iPhone near the Mac (same Apple ID, Wi-Fi and Bluetooth on)"
        ).setEnabled(False)
        menu.addAction("Microphone permissions…", open_mic_privacy_settings)

    def _choose(self, name: str) -> None:
        self.audio.set_device(name)
        self._update_mic_tooltip()

    def _update_mic_tooltip(self) -> None:
        name = self.audio.settings.input_device or f"System default ({AudioRecorder.default_input_name() or 'none'})"
        self.mic_btn.setToolTip(f"Microphone: {name}")

    def _show_mic_help(self) -> None:
        from PySide6.QtWidgets import QMessageBox

        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("No sound is being recorded")
        box.setText("UniVerse is recording, but the microphone delivers silence.")
        box.setInformativeText(
            "• Pick another microphone from the microphone menu (an iPhone or headset mic may be selected but not nearby).\n"
            "• Or allow microphone access for UniVerse (started from its icon) or for the app you launched it from "
            "(Terminal, iTerm, VS Code, Claude) "
            "in System Settings → Privacy & Security → Microphone, then restart UniVerse."
        )
        open_btn = box.addButton("Open Privacy Settings", QMessageBox.ButtonRole.ActionRole)
        box.addButton(QMessageBox.StandardButton.Close)
        box.exec()
        if box.clickedButton() is open_btn:
            open_mic_privacy_settings()


class PlayerBar(QWidget):
    """Playback strip under the notes: ▶, ±10 s, slider, time, file picker."""

    def __init__(self, audio: AudioController, parent=None):
        super().__init__(parent)
        self.setObjectName("playerBar")
        self.audio = audio
        self._dragging = False
        self.floats = False  # True: the controls float over the notes in glass; only the hint stays here

        self.play_btn = QToolButton()
        self.play_btn.setIcon(icons.icon("play"))
        self.play_btn.setObjectName("playButton")
        self.play_btn.setToolTip("Play / pause (⌘⇧Space)")
        self.play_btn.clicked.connect(audio.toggle_play)
        back = QToolButton(text="10")
        back.setIcon(icons.icon("rotate-ccw"))
        back.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        back.setToolTip("Back 10 seconds")
        back.clicked.connect(lambda: audio.seek(audio.player.position() - 10, play=audio.player.playing))
        fwd = QToolButton(text="10")
        fwd.setIcon(icons.icon("rotate-cw"))
        fwd.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        fwd.setToolTip("Forward 10 seconds")
        fwd.clicked.connect(lambda: audio.seek(audio.player.position() + 10, play=audio.player.playing))
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.sliderPressed.connect(lambda: setattr(self, "_dragging", True))
        self.slider.sliderReleased.connect(self._released)
        self.time = QLabel("0:00 / 0:00")
        self.time.setObjectName("muted")
        self.files = QComboBox()
        self.files.setMinimumContentsLength(8)
        self.files.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.files.activated.connect(lambda i: audio.select(Path(self.files.itemData(i))))
        self.empty = QLabel(wordWrap=True)  # text in _refresh
        self.empty.setObjectName("muted")

        self.back_btn, self.fwd_btn = back, fwd
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 4, 12, 4)
        for w in (self.play_btn, back, fwd):
            layout.addWidget(w)
        layout.addWidget(self.slider, 1)
        layout.addWidget(self.time)
        layout.addWidget(self.files)
        layout.addWidget(self.empty, 1)
        self._controls = (self.play_btn, back, fwd, self.slider, self.time, self.files)

        audio.filesChanged.connect(self._refresh)
        audio.currentChanged.connect(self._refresh)
        audio.recordingChanged.connect(lambda _rec: self._refresh())
        audio.tick.connect(self._on_tick)
        self._refresh()

    def _refresh(self) -> None:
        files = self.audio.files()
        has = bool(files)
        for w in self._controls:
            w.setVisible(has and not self.floats)
        self.empty.setVisible(not has)
        self.setVisible(not (has and self.floats))
        self.empty.setText(
            "Recording… it will appear here when you press Stop."
            if self.audio.recording
            else "No recordings yet — press Record in the toolbar, or drop an audio file anywhere in the window."
        )
        self.files.blockSignals(True)
        self.files.clear()
        for path in files:
            self.files.addItem(_short_name(path), str(path))
        if self.audio.current is not None:
            self.files.setCurrentIndex(max(0, self.files.findData(str(self.audio.current))))
        self.files.blockSignals(False)
        self.slider.setRange(0, int(self.audio.player.duration * 10))

    def has_files(self) -> bool:
        return self.files.count() > 0

    def seek_to(self, value: int) -> None:
        """Seek to a slider value (tenths of a second), e.g. from the glass slider."""
        self.slider.setValue(value)
        self._released()

    def files_menu(self) -> QMenu:
        """The recordings to play, as a menu (the glass capsule has no combo box)."""
        menu = QMenu(self)
        for i in range(self.files.count()):
            action = menu.addAction(self.files.itemText(i))
            action.setCheckable(True)
            action.setChecked(i == self.files.currentIndex())
            path = Path(self.files.itemData(i))
            action.triggered.connect(lambda _=False, p=path: self.audio.select(p))
        return menu

    def _released(self) -> None:
        self._dragging = False
        self.audio.seek(self.slider.value() / 10, play=self.audio.player.playing)

    def _on_tick(self) -> None:
        player = self.audio.player
        if player.path is None:
            return
        pos = player.position()
        self.play_btn.setIcon(icons.icon("pause") if player.playing else icons.icon("play"))
        self.time.setText(f"{_clock(pos)} / {_clock(player.duration)}")
        if not self._dragging:
            self.slider.setValue(int(pos * 10))


RECORDINGS_MIME = "application/x-universe-recordings"  # newline-separated paths


def recordings_from_mime(mime: QMimeData) -> list[Path]:
    if not mime.hasFormat(RECORDINGS_MIME):
        return []
    return [Path(p) for p in bytes(mime.data(RECORDINGS_MIME)).decode("utf-8").splitlines() if p]


class _RecordingList(QListWidget):
    """Recordings can be dragged onto a lecture in the sidebar to move them there.
    Only an app-internal format is offered, so dropping on Finder does nothing."""

    def __init__(self):
        super().__init__()
        self.setDragEnabled(True)
        self.setDragDropMode(QListWidget.DragDropMode.DragOnly)
        self.setDefaultDropAction(Qt.DropAction.MoveAction)

    def mimeTypes(self) -> list[str]:
        return [RECORDINGS_MIME]

    def mimeData(self, items) -> QMimeData:
        mime = QMimeData()
        mime.setData(RECORDINGS_MIME, "\n".join(str(item.data(ROLE)) for item in items).encode("utf-8"))
        return mime

    def supportedDropActions(self) -> Qt.DropAction:
        return Qt.DropAction.MoveAction


class RecordingsPanel(QWidget):
    """Dock: list of the lecture's audio, import, delete, transcription settings."""

    deleteRequested = Signal(list)  # list[Path] the user chose to delete
    moveRequested = Signal(list, object)  # list[Path], target Lecture

    def __init__(self, audio: AudioController, ensure_lecture, lectures=None, parent=None):
        """``ensure_lecture(name_hint)`` returns the open lecture or creates one;
        ``lectures()`` lists all lectures, for the "Move to" menu."""
        super().__init__(parent)
        self.audio = audio
        self.ensure_lecture = ensure_lecture
        self.lectures = lectures or (lambda: [])
        self.list = _RecordingList()
        self.list.setToolTip("Drag recordings onto a lecture in the sidebar to move them there.")
        self.list.setSelectionMode(QListWidget.SelectionMode.ExtendedSelection)  # ⌘/⇧-click to delete several
        self.list.itemClicked.connect(lambda item: audio.select(item.data(ROLE)))
        self.list.itemDoubleClicked.connect(lambda item: (audio.select(item.data(ROLE)), audio.seek(0)))
        self.list.itemSelectionChanged.connect(self._update_delete)
        self.list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.list.customContextMenuRequested.connect(self._context_menu)
        for key in (QKeySequence.StandardKey.Delete, QKeySequence(Qt.Key.Key_Backspace)):
            shortcut = QShortcut(key, self.list, context=Qt.ShortcutContext.WidgetShortcut)
            shortcut.setAutoRepeat(False)
            shortcut.activated.connect(self._delete)

        import_btn = QPushButton("Import…")
        import_btn.setToolTip("Import audio files — or drop them anywhere in the window")
        import_btn.clicked.connect(self._import)
        self.delete_btn = QPushButton("Delete")
        self.delete_btn.setToolTip("Delete the selected recordings and their transcripts (⌫). File → Recently Deleted brings them back.")
        self.delete_btn.clicked.connect(self._delete)
        self.transcribe_btn = QPushButton("Transcribe")
        self.transcribe_btn.setObjectName("primaryButton")
        self.transcribe_btn.clicked.connect(self._transcribe)
        self.auto = QCheckBox("Auto-transcribe")
        self.auto.setToolTip(
            "Transcribe every recording by itself: right after recording, and whatever is still\n"
            "open in any subject (imported audio, work a quit interrupted) once the app runs."
        )
        self.auto.setChecked(audio.settings.auto_transcribe)
        self.auto.toggled.connect(self._set_auto)
        self.progress = QProgressBar(maximum=100)
        self.progress.hide()

        self.language = QComboBox()
        self.language.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.language.setMinimumContentsLength(8)
        for code, label in LANGUAGES:
            self.language.addItem(label, code)
        self.language.setToolTip(
            "Spoken language for this subject. Choose the main language for lectures that mix "
            "German and English — the other language's terms are still recognised."
        )
        self.language.activated.connect(self._set_language)
        self.model = QComboBox()
        self.model.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.model.setMinimumContentsLength(8)
        self.model.setToolTip("Speech model (in ~/.universe_data/models). Models ending in .en only understand English.")
        self.model.activated.connect(self._set_model)
        self.hint = QLabel(wordWrap=True)
        self.hint.setObjectName("muted")

        buttons = QHBoxLayout()
        buttons.addWidget(import_btn)
        buttons.addWidget(self.delete_btn)
        buttons.addStretch()
        buttons.addWidget(self.transcribe_btn)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.addWidget(self.list, 1)
        layout.addLayout(buttons)
        layout.addWidget(self.progress)
        layout.addWidget(self.auto)
        form = QHBoxLayout()
        form.addWidget(QLabel("Language:"))
        form.addWidget(self.language, 1)
        layout.addLayout(form)
        form = QHBoxLayout()
        form.addWidget(QLabel("Model:"))
        form.addWidget(self.model, 1)
        layout.addLayout(form)
        layout.addWidget(self.hint)

        audio.filesChanged.connect(self.refresh)
        audio.currentChanged.connect(self._highlight)
        self.refresh()

    def refresh(self) -> None:
        self.list.clear()
        lecture = self.audio.lecture
        transcribed = {p.stem for p in lecture.transcripts()} if lecture else set()
        for path in self.audio.files():
            mark = "✓ transcribed" if path.stem in transcribed else "not transcribed"
            item = QListWidgetItem(f"{_short_name(path)}\n{_clock(duration(path))} · {mark}")
            item.setData(ROLE, path)
            self.list.addItem(item)
        self.hint.setText("" if self.list.count() else "Recordings and imported audio for this lecture appear here.")
        self._fill_speech_settings()
        self._highlight()

    def _fill_speech_settings(self) -> None:
        lecture = self.audio.lecture
        code = (lecture.subject.meta.get("language") if lecture else "") or self.audio.settings.whisper_language
        self.language.setCurrentIndex(max(0, self.language.findData(code)))
        self.language.setEnabled(lecture is not None)
        self.model.clear()
        best = self.audio.settings.__class__().whisper_model_path().name  # what "automatic" resolves to
        self.model.addItem(f"Automatic — best installed ({best})", "")
        for name in installed_models():
            self.model.addItem(name, name)
        self.model.setCurrentIndex(max(0, self.model.findData(self.audio.settings.whisper_model)))

    def _set_language(self) -> None:
        if self.audio.lecture is not None:
            self.audio.lecture.subject.update_meta(language=self.language.currentData())

    def _set_model(self) -> None:
        self.audio.settings.whisper_model = self.model.currentData()
        self.audio.settings.save()

    def _highlight(self) -> None:
        for i in range(self.list.count()):
            item = self.list.item(i)
            if item.data(ROLE) == self.audio.current:
                self.list.setCurrentItem(item)
        self.transcribe_btn.setEnabled(self.audio.current is not None and self.progress.isHidden())
        self._update_delete()

    def selected_paths(self) -> list[Path]:
        return [item.data(ROLE) for item in self.list.selectedItems()]

    def _update_delete(self) -> None:
        self.delete_btn.setEnabled(bool(self.list.selectedItems()))

    def _context_menu(self, pos) -> None:
        item = self.list.itemAt(pos)
        if item is None:
            return
        if not item.isSelected():
            self.list.setCurrentItem(item)
        menu = QMenu(self)
        menu.addAction("Transcribe", lambda: self.audio.transcribeRequested.emit(item.data(ROLE)))
        self._add_move_menu(menu)
        menu.addSeparator()
        count = len(self.list.selectedItems())
        menu.addAction("Delete" if count == 1 else f"Delete {count} recordings", self._delete)
        menu.exec(self.list.viewport().mapToGlobal(pos))

    def _add_move_menu(self, menu: QMenu) -> None:
        current = self.audio.lecture
        others = [lec for lec in self.lectures() if current is None or lec.path != current.path]
        if not others:
            return
        move = menu.addMenu("Move to Lecture")
        paths = self.selected_paths()
        subject = None
        for lecture in others:
            if subject is None or lecture.subject.path != subject.path:
                if subject is not None:
                    move.addSeparator()
                subject = lecture.subject
                move.addSection(subject.name)
            move.addAction(lecture.name, lambda lec=lecture: self.moveRequested.emit(paths, lec))

    def _delete(self) -> None:
        if self.list.selectedItems():
            self.deleteRequested.emit(self.selected_paths())

    def _import(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Import audio", str(Path.home()), "Audio (*.wav *.mp3 *.m4a *.ogg *.flac)"
        )
        if paths and self.ensure_lecture(Path(paths[0]).stem) is not None:
            self.audio.import_files([Path(p) for p in paths])

    def _transcribe(self) -> None:
        if self.audio.current is not None:
            self.audio.transcribeRequested.emit(self.audio.current)

    def _set_auto(self, on: bool) -> None:
        self.audio.settings.auto_transcribe = on
        self.audio.settings.save()

    def set_transcribing(self, active: bool, percent: int = 0) -> None:
        self.progress.setVisible(active)
        self.progress.setValue(percent)
        self.progress.setFormat("Transcribing… %p%")
        self.transcribe_btn.setEnabled(not active and self.audio.current is not None)
        if not active:
            self.refresh()


LIVE_COLORS = {
    "listening": style.NEUTRAL,
    "silence": style.NEUTRAL,
    "no_lecturer": style.NEUTRAL,
    "clear": style.SUCCESS,
    "okay": style.WARNING,
    "quiet": style.DANGER,
    "neighbours": style.ATTENTION,
}
# For the field beside Record: the verdict in two or three words, details in its tooltip and menu.
LIVE_SHORT = {
    "listening": "Listening…",
    "silence": "No speech",
    "no_lecturer": "Lecturer not heard",
    "clear": "Voice clear",
    "okay": "Voice a bit quiet",
    "quiet": "Voice too quiet",
    "neighbours": "Neighbours louder",
}
HEARD_FRESH_S = 90  # older live checks no longer describe the room


def live_summary(status: LiveStatus, now: float) -> str:
    """Toolbar text: the status message (the state shows as a coloured dot)."""
    return status.message


def live_details(status: LiveStatus, now: float) -> str:
    lines = [status.message]
    if status.snr_db is not None:
        who = "Lecturer" if status.voices else "Speech"
        lines.append(f"{who} {status.snr_db:.0f} dB above the room background (clear ≥ {live_check.CLEAR_DB:.0f} dB)")
    if status.neighbour_db is not None and status.voice_db is not None:
        lines.append(f"Other voices {status.neighbour_db - status.voice_db:+.0f} dB compared with the lecturer")
    if not status.voices:
        lines.append("Install the speaker model to tell the lecturer from neighbours (README → Speaker recognition).")
    heard = status.heard
    if heard is not None and now - heard.at <= HEARD_FRESH_S:
        made_up = " (no clear speech then, probably made up)" if heard.text and heard.state in ("silence", "listening") else ""
        lines.append(f"Heard {max(0, round(now - heard.at))} s ago: “{_clip(heard.text) or '…'}”{made_up}")
    return "\n".join(lines)


def _clip(text: str, limit: int = 110) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _short_name(path: Path) -> str:
    """Display name: the file name without extension, e.g. 'BWL 2026-10-28 15.30'."""
    return path.stem


def _clock(seconds: float) -> str:
    text = format_seconds(seconds)
    return text[3:] if text.startswith("00:") else text
