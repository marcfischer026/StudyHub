"""Background AI work: one queue, a status-bar indicator and a detail popup.

Transcription (whisper.cpp) and sorting (local LLM) run one job at a time so
they never compete for the GPU. Everything can be paused — by hand, or
automatically on low battery / when unplugged.
"""

from __future__ import annotations

import itertools
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable

from PySide6.QtCore import QEvent, QObject, QPoint, QRect, Qt, QThreadPool, QTimer, Signal
from PySide6.QtGui import QPainter, QPalette
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QToolButton,
    QVBoxLayout,
    QWidget,
)
from shiboken6 import isValid

from ..config import Settings
from ..services import efficiency, lmstudio, local_llm
from ..services.jobcontrol import JobControl
from ..services.system_monitor import Snapshot, SystemMonitor
from . import icons
from .attention_panel import AttentionPanel
from .efficiency_panel import EfficiencyPanel, Group, Stepper, section, setting_row
from .switch import Switch
from .style import WARNING
from .workers import Worker

AUTO_REASONS = ("battery", "unplugged")
_ids = itertools.count(1)


@dataclass
class Job:
    kind: str  # "transcribe" | "classify" | "convert"
    title: str
    fn: Callable[[Callable[[int], None], JobControl], Any]
    on_done: Callable[[Any], None] | None = None
    on_fail: Callable[[str], None] | None = None
    key: Any = None  # identical keys are not queued twice
    id: int = field(default_factory=lambda: next(_ids))
    status: str = "queued"  # queued | running | paused | done | failed | cancelled
    progress: int = 0
    started: float = 0.0
    finished: float = 0.0
    error: str = ""
    control: JobControl | None = None

    def elapsed(self) -> float:
        if not self.started:
            return 0.0
        return (self.finished or time.monotonic()) - self.started

    def eta(self) -> float | None:
        if self.status != "running" or self.progress < 3:
            return None
        return self.elapsed() * (100 - self.progress) / self.progress


class JobManager(QObject):
    changed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.queue: list[Job] = []
        self.current: Job | None = None
        self.history: deque[Job] = deque(maxlen=6)
        self.pause_reason = ""  # "" = running; "manual" | "battery" | "unplugged"
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(1)
        self._worker: Worker | None = None

    # --- queue --------------------------------------------------------------

    @property
    def paused(self) -> bool:
        return bool(self.pause_reason)

    @property
    def busy(self) -> bool:
        return self.current is not None or bool(self.queue)

    def find(self, key) -> Job | None:
        return next((j for j in [self.current, *self.queue] if j is not None and j.key == key), None)

    def submit(self, kind: str, title: str, fn, on_done=None, on_fail=None, key=None) -> Job | None:
        if key is not None and self.find(key):
            return None
        job = Job(kind, title, fn, on_done, on_fail, key)
        self.queue.append(job)
        self.changed.emit()
        self._start_next()
        return job

    def _start_next(self) -> None:
        if self.current is not None or not self.queue or self.paused:
            return
        job = self.current = self.queue.pop(0)
        job.status, job.started, job.control = "running", time.monotonic(), JobControl()

        def run(progress):
            return job.fn(progress, job.control)

        worker = self._worker = Worker(run, with_progress=True)
        worker.setAutoDelete(False)
        worker.signals.progress.connect(lambda pct: self._progress(job, pct))
        worker.signals.finished.connect(lambda result: self._finish(job, result, ""))
        worker.signals.failed.connect(lambda message: self._finish(job, None, message))
        self._pool.start(worker)
        self.changed.emit()

    def _progress(self, job: Job, pct: int) -> None:
        job.progress = max(job.progress, min(100, pct))
        self.changed.emit()

    def _finish(self, job: Job, result, error: str) -> None:
        job.finished = time.monotonic()
        if job.control and job.control.cancelled:
            job.status = "cancelled"
        else:
            job.status, job.error = ("failed", error) if error else ("done", "")
            if not error:
                job.progress = 100
        self.current, self._worker = None, None
        self.history.appendleft(job)
        if job.status == "done" and job.on_done:
            job.on_done(result)
        elif job.status == "failed" and job.on_fail:
            job.on_fail(error)
        self.changed.emit()
        self._start_next()

    # --- control ------------------------------------------------------------

    def pause(self, reason: str = "manual") -> None:
        if self.pause_reason == "manual" and reason in AUTO_REASONS:
            return  # the user's own pause wins
        self.pause_reason = reason
        if self.current and self.current.control:
            self.current.control.pause()
            self.current.status = "paused"
        self.changed.emit()

    def resume(self) -> None:
        self.pause_reason = ""
        if self.current and self.current.control:
            self.current.control.resume()
            self.current.status = "running"
        self.changed.emit()
        self._start_next()

    def cancel(self, job: Job) -> None:
        if job in self.queue:
            self.queue.remove(job)
            job.status = "cancelled"
            self.history.appendleft(job)
        elif job is self.current and job.control:
            job.control.cancel()  # the worker finishes with Cancelled → _finish
        self.changed.emit()

    def prioritize(self, job: Job) -> None:
        """Move a waiting job to the front of the queue."""
        if job in self.queue:
            self.queue.remove(job)
            self.queue.insert(0, job)
            self.changed.emit()

    def shutdown(self, wait_ms: int = 3000) -> None:
        for job in list(self.queue):
            self.cancel(job)
        if self.current:
            self.cancel(self.current)
        self._pool.waitForDone(wait_ms)


# Outlives every window: a pool owned by one would wait for its poll in its destructor while
# holding the GIL that the poll needs, and hang the app.
poll_pool = QThreadPool()
poll_pool.setMaxThreadCount(1)


class ModelKeeper(QObject):
    """Watches LM Studio: which model instances are loaded, and unloads the one
    UniVerse used once no AI work has happened for ``local_llm_unload_after`` s.

    LM Studio keeps hand-loaded models in memory forever; on-demand (JIT) loads
    get the same TTL through the ``ttl`` field UniVerse sends with each request.
    """

    changed = Signal()
    message = Signal(str)

    def __init__(self, jobs: JobManager, settings: Settings, parent=None):
        super().__init__(parent)
        self.jobs, self.settings = jobs, settings
        self.root: str | None = None  # LM Studio server, e.g. http://localhost:8080
        self.instances: list[lmstudio.Instance] | None = None  # None = no LM Studio reachable
        self.used: dict[str, float] = {}  # instance id → last time UniVerse used it
        self.busy_unloading: set[str] = set()
        self._polling = False
        self._mark_pending = False  # a classify job ran since the last poll
        self._keep: set[Worker] = set()
        jobs.changed.connect(self._on_jobs_changed)
        self.timer = QTimer(self, interval=10_000)
        self.timer.timeout.connect(self.poll)
        self.timer.start()
        QTimer.singleShot(0, self, self.poll)  # tied to self: skipped if the keeper is gone

    @property
    def loaded_gb(self) -> float:
        return sum(i.size_gb for i in self.instances or [])

    def _on_jobs_changed(self) -> None:
        job = self.jobs.current
        if job is not None and job.kind == "classify":
            if not self._mark_pending:
                self._mark_pending = True
                self.poll()

    def poll(self) -> None:
        """Refresh the instance list in the background, then unload idle models."""
        if self._polling:
            return
        self._polling = True
        settings = self.settings

        def fetch():
            try:
                url, model = local_llm.find_server(settings)
            except local_llm.LocalLLMUnavailable:
                return None, None, None
            root = lmstudio.server_root(url)
            return root, model, lmstudio.loaded_instances(root)

        worker = Worker(fetch)
        worker.setAutoDelete(False)
        self._keep.add(worker)

        def done(result):
            self._keep.discard(worker)
            if not isValid(self):  # the window went away during the poll
                return
            self._polling = False
            root, model, instances = result
            self.root = root if instances is not None else None
            self.instances = instances
            classifying = self.jobs.current is not None and self.jobs.current.kind == "classify"
            if model and (self._mark_pending or classifying):
                self.used[model] = time.monotonic()  # UniVerse is (or just was) using this model
                self._mark_pending = classifying
            self._unload_idle()
            self.changed.emit()

        def failed(_message):
            self._keep.discard(worker)
            self._polling = False

        worker.signals.finished.connect(done)
        worker.signals.failed.connect(failed)
        poll_pool.start(worker)

    def _unload_idle(self) -> None:
        after = self.settings.local_llm_unload_after
        if not after or self.jobs.busy or not self.instances:
            return
        loaded = {i.instance_id for i in self.instances}
        now = time.monotonic()
        for instance_id, last in list(self.used.items()):
            if instance_id not in loaded:
                del self.used[instance_id]  # already unloaded (by LM Studio's own TTL or the user)
            elif now - last >= after:
                self.unload(instance_id, reason=f"idle for {after // 60} min")

    def unload(self, instance_id: str, reason: str = "") -> None:
        if not self.root or instance_id in self.busy_unloading:
            return
        if self.jobs.current is not None and self.jobs.current.kind == "classify":
            self.message.emit("The local AI is busy — pause or cancel the job before unloading its model.")
            return
        root = self.root
        size = next((i.size_gb for i in self.instances or [] if i.instance_id == instance_id), 0)
        self.busy_unloading.add(instance_id)
        worker = Worker(lmstudio.unload, root, instance_id)
        worker.setAutoDelete(False)
        self._keep.add(worker)

        def finished(_result=None, error: str = ""):
            self._keep.discard(worker)
            if not isValid(self):
                return
            self.busy_unloading.discard(instance_id)
            self.used.pop(instance_id, None)
            if error:
                self.message.emit(error)
            else:
                why = f" ({reason})" if reason else ""
                self.message.emit(f"Unloaded {instance_id} from LM Studio{why} — {size:.1f} GB memory freed.")
            self.poll()

        worker.signals.finished.connect(finished)
        worker.signals.failed.connect(lambda error: finished(error=error))
        poll_pool.start(worker)
        self.changed.emit()

    def unload_all(self) -> None:
        for instance in self.instances or []:
            self.unload(instance.instance_id, reason="unloaded by you")


# --- widgets ------------------------------------------------------------------


def _fmt_time(seconds: float) -> str:
    seconds = int(seconds)
    return f"{seconds // 60}:{seconds % 60:02d}" if seconds < 3600 else f"{seconds // 3600}h{seconds % 3600 // 60:02d}"


class ActivityIndicator(QWidget):
    """Status-bar field: what the local AI is doing, battery, pause."""

    overviewRequested = Signal()
    efficiencyChanged = Signal()  # the Efficiency page or the automatic saver switched features
    message = Signal(str)  # for the status bar

    def __init__(self, jobs: JobManager, settings: Settings, parent=None):
        super().__init__(parent)
        self.jobs, self.settings = jobs, settings
        self.page = 0  # the popover's page last shown: 0 Activity, 1 Efficiency, 2 Attention
        self.tutor = None  # set by the main window: the Tutor panel, whose focus check the Attention page explains
        self.models = ModelKeeper(jobs, settings, self)
        self.models.changed.connect(self.refresh)
        self.monitor = SystemMonitor()
        self.snapshot = Snapshot()
        self.popup: ActivityPopup | None = None
        self.workspace = None  # set by the main window: where the dashboard counts open work

        self.label = QToolButton()
        self.label.setObjectName("activityLabel")
        self.label.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        self.label.setToolTip("Local AI activity and efficiency — click for details")
        self.label.setMaximumWidth(480)  # never widen the window beyond the screen
        self.label.clicked.connect(self.toggle_popup)
        self.mini = QProgressBar(maximum=100, textVisible=False)
        self.mini.setObjectName("activityBar")
        self.mini.setFixedSize(60, 6)
        self.pause_btn = QToolButton()
        self.pause_btn.setIcon(icons.icon("pause"))
        self.pause_btn.setObjectName("activityPause")
        self.pause_btn.clicked.connect(self.toggle_pause)
        self._shown_paused: bool | None = None

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 8, 0)
        layout.setSpacing(4)
        layout.addWidget(self.label)
        layout.addWidget(self.mini)
        layout.addWidget(self.pause_btn)

        jobs.changed.connect(self.refresh)
        self.timer = QTimer(self, interval=2000)
        self.timer.timeout.connect(self._sample)
        self.timer.start()
        self._sample()

    def toggle_pause(self) -> None:
        if self.jobs.paused:
            self.jobs.resume()
        else:
            self.jobs.pause("manual")

    def toggle_popup(self) -> None:
        if self.popup and self.popup.isVisible():
            self.popup.close()
            return
        if self.popup is None or not isValid(self.popup):
            self.popup = ActivityPopup(self)  # built once, then kept: building it anew made every opening slow
        else:
            self.popup.sync()
        self.popup.refresh()
        anchor = self.mapTo(self.window(), QPoint(self.width(), 0))
        self.popup.move(anchor.x() - self.popup.width() - 6, anchor.y() - self.popup.height() - 6)
        self.popup.show()
        self.popup.raise_()

    def _sample(self) -> None:
        self.snapshot = self._battery_only()  # only the battery rules need a reading
        self._apply_battery_rules()
        self.refresh()

    def _battery_only(self) -> Snapshot:
        snap = Snapshot()
        snap.battery, snap.plugged = self.monitor.battery()
        return snap

    def _apply_battery_rules(self) -> None:
        pct, plugged = self.snapshot.battery, self.snapshot.plugged
        if pct is None or plugged is None:
            return  # desktop Mac: nothing to protect
        switched = efficiency.auto_saver(self.settings, pct, plugged)
        if switched:
            try:
                self.settings.save()
            except OSError:
                pass
            self.message.emit(
                f"Battery {pct} %: Battery saver is on. Plugging in brings everything back."
                if switched == "on"
                else "Power is back: the features Battery saver switched off are on again."
            )
            self.efficiencyChanged.emit()
            if self.popup is not None and isValid(self.popup):
                self.popup.efficiency.refresh()
        reason = ""
        if not plugged and self.settings.only_when_charging:
            reason = "unplugged"
        elif not plugged and self.settings.battery_pause_below and pct < self.settings.battery_pause_below:
            reason = "battery"
        if reason and self.jobs.pause_reason != reason:
            self.jobs.pause(reason)
        elif not reason and self.jobs.pause_reason in AUTO_REASONS:
            self.jobs.resume()

    def refresh(self) -> None:
        job, jobs = self.jobs.current, self.jobs
        snap = self.snapshot
        if jobs.paused:
            why = {"manual": "Paused", "battery": f"Paused — battery {snap.battery}%", "unplugged": "Paused — on battery"}
            text = why.get(jobs.pause_reason, "Paused")
            if jobs.busy:
                text += f" · {len(jobs.queue) + (job is not None)} waiting"
        elif job:
            title = job.title if len(job.title) <= 30 else job.title[:29] + "…"
            text = f"{title} · {job.progress}%"
            if jobs.queue:
                text += f" (+{len(jobs.queue)})"
        else:
            text = "AI idle"
        if self.models.instances:
            text += f"  ·  {self.models.loaded_gb:.1f} GB loaded"
        if snap.battery is not None:
            text += f"  ·  Battery {snap.battery}%" + (" charging" if snap.plugged else "")
        self.label.setText(text)
        self.mini.setVisible(job is not None)
        self.mini.setValue(job.progress if job else 0)
        if self._shown_paused is not jobs.paused:  # setIcon relayouts the status bar: only on a change
            self._shown_paused = jobs.paused
            self.pause_btn.setIcon(icons.icon("play" if jobs.paused else "pause"))
            self.pause_btn.setToolTip("Resume background AI work" if jobs.paused else "Pause background AI work")
        if self.popup and self.popup.isVisible():
            self.popup.refresh()


class ActivityPopup(QFrame):
    """Details: current job with progress and time left, queue, models, battery rules.

    A panel inside the main window, not a popup window of its own: in a full-screen
    window on macOS a separate popup window can switch Spaces, and every resize of one
    redraws natively, which made it flicker. It still closes like a popover: Esc, or
    a click anywhere outside it.
    """

    def __init__(self, indicator: ActivityIndicator):
        super().__init__(indicator.window())
        self.setObjectName("activityPopup")
        self.indicator = indicator
        self.jobs, self.settings = indicator.jobs, indicator.settings
        self.setMinimumWidth(380)

        title = self.title = QLabel("Local AI")
        title.setObjectName("cardTitle")
        self.pause_btn = QPushButton()
        self.pause_btn.clicked.connect(lambda: (indicator.toggle_pause(), self.refresh()))
        self.overview_btn = QPushButton("Overview…")
        self.overview_btn.setToolTip("Everything running, waiting and still open, with controls to change it")
        self.overview_btn.clicked.connect(lambda: (self.close(), indicator.overviewRequested.emit()))
        title.setObjectName("effHeadline")
        self.overview_btn.setObjectName("effAdd")
        head = QHBoxLayout()
        head.addWidget(title, 1)
        head.addWidget(self.pause_btn)

        self.compute = QVBoxLayout()  # one row per line: name on the left, what it is on the right
        self.compute.setContentsMargins(0, 0, 0, 0)
        self.compute.setSpacing(0)
        self._compute_rows: list[tuple[str, str, str]] = []
        self._open_counts: dict[str, int] | None = None
        self._scan: Worker | None = None
        self._scanned = 0.0

        self.job_label = QLabel(wordWrap=True, objectName="effTitle")
        self.job_bar = QProgressBar(maximum=100, textVisible=False, objectName="activityBar")
        self.job_bar.setFixedHeight(6)
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.clicked.connect(lambda: self.jobs.current and self.jobs.cancel(self.jobs.current))
        job_row = QHBoxLayout()
        job_row.addWidget(self.job_bar, 1)
        job_row.addWidget(self.cancel_btn)
        self.queue_label = QLabel(wordWrap=True, objectName="effCaption")
        self.history = QLabel(wordWrap=True, objectName="effCaption")

        self.unload_all_btn = QPushButton("Unload all", objectName="effAdd")
        self.unload_all_btn.clicked.connect(lambda: (indicator.models.unload_all(), self.refresh()))
        self.lm_rows = QVBoxLayout()
        self.lm_rows.setContentsMargins(0, 0, 0, 0)
        self.lm_rows.setSpacing(0)
        self.auto_unload = Switch(checked=self.settings.local_llm_unload_after > 0)
        self.unload_minutes = Stepper([1, 5, 10, 15, 30, 60], "{} min", (self.settings.local_llm_unload_after or 300) // 60)
        self.auto_unload.toggled.connect(self._save_unload)
        self.unload_minutes.valueChanged.connect(self._save_unload)
        self._lm_signature = None
        self._shown_paused: bool | None = None
        self._shown: tuple | None = None

        self.low_battery = Switch(checked=self.settings.battery_pause_below > 0)
        self.threshold = Stepper([10, 15, 20, 25, 30, 40, 50], "{} %", self.settings.battery_pause_below or 20)
        self.only_charging = Switch(checked=self.settings.only_when_charging)
        for widget in (self.low_battery, self.only_charging):
            widget.toggled.connect(self._save_rules)
        self.threshold.valueChanged.connect(self._save_rules)

        # Two pages: what runs now, and what may use the battery (efficiency_panel.py).
        self.page_activity = QWidget()
        self.efficiency = EfficiencyPanel(self.settings)
        self.efficiency.changed.connect(indicator.efficiencyChanged)
        self.efficiency.changed.connect(self._fit)
        self.efficiency.changed_size.connect(self._fit)
        # The Efficiency page scrolls when the window is too low for it; only the shown page takes room.
        self.efficiency_scroll = QScrollArea(widgetResizable=True, frameShape=QFrame.Shape.NoFrame)
        self.efficiency_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.efficiency_scroll.setWidget(self.efficiency)
        self.efficiency_scroll.viewport().setAutoFillBackground(False)
        self.efficiency.setAutoFillBackground(False)
        # The Attention page: what the camera focus check sees and why it says tired (attention_panel.py).
        self.attention = AttentionPanel()
        self.attention_scroll = QScrollArea(widgetResizable=True, frameShape=QFrame.Shape.NoFrame)
        self.attention_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.attention_scroll.setWidget(self.attention)
        self.attention_scroll.viewport().setAutoFillBackground(False)
        self.attention.setAutoFillBackground(False)
        self.pages = (self.page_activity, self.efficiency_scroll, self.attention_scroll)
        self.page_buttons = QButtonGroup(self, exclusive=True)
        track = QFrame(objectName="segmentTrack")
        track_row = QHBoxLayout(track)
        track_row.setContentsMargins(2, 2, 2, 2)
        track_row.setSpacing(2)
        for index, (name, tip) in enumerate((
                ("Activity", "What the local AI is doing"),
                ("Efficiency", "What may use the battery"),
                ("Attention", "What the focus check measures, and why"),
            )):
            button = QToolButton(objectName="segmentItem", text=name, checkable=True)
            button.setToolTip(tip)
            self.page_buttons.addButton(button, index)
            track_row.addWidget(button)
        self.page_buttons.button(indicator.page).setChecked(True)
        self.page_buttons.idClicked.connect(self.show_page)
        switch_row = QHBoxLayout()
        switch_row.addStretch()
        switch_row.addWidget(track)
        switch_row.addStretch()
        self.head = QWidget()
        head.setContentsMargins(0, 0, 0, 0)
        self.head.setLayout(head)

        # Everything sits on an opaque body, inset just past the rounded corners. Without it
        # every hover, knob slide or new number in here also repainted the glass window
        # underneath (backdrop, frosted panels, PDF pages): that was the lag.
        body = _OpaqueBody()
        frame = QVBoxLayout(self)
        frame.setContentsMargins(BODY_INSET, BODY_INSET, BODY_INSET, BODY_INSET)
        frame.addWidget(body)
        outer = QVBoxLayout(body)
        outer.setContentsMargins(16 - BODY_INSET, 12 - BODY_INSET, 16 - BODY_INSET, 12 - BODY_INSET)
        outer.setSpacing(10)
        outer.addLayout(switch_row)
        outer.addWidget(self.head)
        for page in self.pages:
            outer.addWidget(page)

        # The Activity page in the same grouped lists as Efficiency: now, models, battery.
        now = Group()
        compute_row = QWidget(objectName="effRow")
        compute_box = QVBoxLayout(compute_row)
        compute_box.setContentsMargins(12, 4, 12, 4)
        compute_box.addLayout(self.compute)
        now.add(compute_row)
        self.job_row = QWidget(objectName="effRow")
        job_box = QVBoxLayout(self.job_row)
        job_box.setContentsMargins(12, 8, 12, 8)
        job_box.setSpacing(6)
        job_box.addWidget(self.job_label)
        bar_row = QHBoxLayout()
        bar_row.addWidget(self.job_bar, 1)
        bar_row.addWidget(self.cancel_btn)
        job_box.addLayout(bar_row)
        job_box.addWidget(self.queue_label)
        now.add(self.job_row)

        models = Group()
        lm_list = QWidget(objectName="effRow")
        lm_list.setLayout(self.lm_rows)
        models.add(lm_list)
        unload_row, line = setting_row("cpu", "#8E8E93", "Unload after idle", "Frees the model's memory after a while without AI work")
        line.addWidget(self.unload_minutes)
        line.addWidget(self.auto_unload)
        models.add(unload_row)
        models_head = QHBoxLayout()
        models_head.addWidget(section("LM Studio models"), 1)
        models_head.addWidget(self.unload_all_btn)

        battery = Group()
        pause_row, line = setting_row("battery", "#34C759", "Pause below", "Background AI work waits while the battery is low")
        line.addWidget(self.threshold)
        line.addWidget(self.low_battery)
        battery.add(pause_row)
        charging_row, line = setting_row("plug-zap", "#FF9500", "Only while charging", "Transcription and sorting run only on power")
        line.addWidget(self.only_charging)
        battery.add(charging_row)

        footer = QHBoxLayout()
        footer.addWidget(self.history, 1)
        footer.addWidget(self.overview_btn, 0, Qt.AlignmentFlag.AlignTop)

        layout = QVBoxLayout(self.page_activity)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        layout.addWidget(section("Now"))
        layout.addWidget(now)
        layout.addLayout(models_head)
        layout.addWidget(models)
        layout.addWidget(section("Battery"))
        layout.addWidget(battery)
        layout.addLayout(footer)
        self.show_page(indicator.page)

    def show_page(self, index: int) -> None:
        """Only the page on screen counts for the size, so the popover fits each page."""
        self.indicator.page = index
        for i, page in enumerate(self.pages):
            page.setVisible(i == index)
        self.setMinimumWidth({1: 400, 2: 440}.get(index, 380))
        self.head.setVisible(index == 0)  # title, Overview and Pause belong to what runs, not to the settings
        if index == 1:
            self.efficiency.refresh()
        if index == 2:
            self.attention.tutor = self.indicator.tutor
            self.attention.refresh()
        self._shown = None  # another page, another size: measure again
        self.layout().activate()  # drop the hidden page from the size hint before measuring
        self.refresh()
        QTimer.singleShot(0, self, self._fit)  # and once more when the switch has settled

    def sync(self) -> None:
        """Before showing again: take what changed elsewhere while it was closed."""
        s = self.settings
        for switch, on in (
            (self.low_battery, s.battery_pause_below > 0),
            (self.only_charging, s.only_when_charging),
            (self.auto_unload, s.local_llm_unload_after > 0),
        ):
            switch.blockSignals(True)
            switch.setChecked(on)
            switch._set(1.0 if on else 0.0)
            switch.blockSignals(False)
        self.threshold.setValue(s.battery_pause_below or 20)
        self.unload_minutes.setValue((s.local_llm_unload_after or 300) // 60)
        self.threshold.setEnabled(self.low_battery.isChecked())
        self.unload_minutes.setEnabled(self.auto_unload.isChecked())
        self.page_buttons.button(self.indicator.page).setChecked(True)
        self.show_page(self.indicator.page)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        # No setFocus() here: in a full-screen window on macOS it pulls the app forward
        # and switches Spaces. Esc reaches the app-wide filter wherever the focus is.
        QApplication.instance().installEventFilter(self)
        QTimer.singleShot(0, self, self._fit)  # fonts and styles settle once shown: measure again then (dropped if we go first)

    def hideEvent(self, event) -> None:
        QApplication.instance().removeEventFilter(self)
        super().hideEvent(event)

    def eventFilter(self, obj, event) -> bool:
        # Installed app-wide while open, so it sees every paint, hover and timer event:
        # leave all but presses at once, before any other call.
        kind = event.type()
        if kind != QEvent.Type.MouseButtonPress and kind != QEvent.Type.KeyPress:
            return False
        # A dropdown list or menu opened from inside (a value choice, Add app) is a window of its own
        # that may reach past the popover: clicks and Esc there belong to it, not to "outside".
        if QApplication.activePopupWidget() is not None or (isinstance(obj, QWidget) and obj.window() is not self.window()):
            return False
        if kind == QEvent.Type.MouseButtonPress and isinstance(obj, QWidget):
            inside = QRect(self.mapToGlobal(QPoint(0, 0)), self.size()).contains(event.globalPosition().toPoint())
            on_label = obj is self.indicator.label  # its own click toggles it shut
            if not inside and not on_label:
                self.close()
        elif kind == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape:
            self.close()
            return True
        return False

    def _save_rules(self, *_args) -> None:
        self.settings.battery_pause_below = self.threshold.value() if self.low_battery.isChecked() else 0
        self.settings.only_when_charging = self.only_charging.isChecked()
        self.threshold.setEnabled(self.low_battery.isChecked())
        self.settings.save()
        self.indicator._apply_battery_rules()
        self.indicator.refresh()

    def _save_unload(self, *_args) -> None:
        self.settings.local_llm_unload_after = self.unload_minutes.value() * 60 if self.auto_unload.isChecked() else 0
        self.unload_minutes.setEnabled(self.auto_unload.isChecked())
        self.settings.save()

    def _refresh_models(self) -> None:
        keeper = self.indicator.models
        instances = keeper.instances
        signature = (
            None
            if instances is None
            else tuple(
                (i.instance_id, i.instance_id in keeper.busy_unloading, i.ttl_left, i.instance_id in keeper.used)
                for i in instances
            )
        )
        self.unload_all_btn.setEnabled(bool(instances))
        if signature == self._lm_signature:
            return
        self._lm_signature = signature
        while self.lm_rows.count():
            item = self.lm_rows.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        if instances is None:
            self.lm_rows.addWidget(_note("LM Studio is not running."))
            return
        if not instances:
            self.lm_rows.addWidget(_note("No model loaded: no memory in use."))
            return
        for inst in instances:
            row = QWidget()
            row.setObjectName("effRow")
            line = QHBoxLayout(row)
            line.setContentsMargins(12, 6, 12, 6)
            used = " · used by UniVerse" if inst.instance_id in keeper.used else ""
            if inst.ttl_left is not None:
                stay = f"auto-unload in {_fmt_time(inst.ttl_left)}"
            elif inst.instance_id in keeper.used and self.settings.local_llm_unload_after:
                stay = "UniVerse unloads it when idle"
            else:
                stay = f"<span style='color:{WARNING}'>stays loaded (no timer)</span>"
            label = QLabel(f"<b>{inst.name}</b> · {inst.size_gb:.1f} GB{used}<br>{stay}", wordWrap=True)
            button = QPushButton("Unloading…" if inst.instance_id in keeper.busy_unloading else "Unload", objectName="effAdd")
            button.setEnabled(inst.instance_id not in keeper.busy_unloading)
            button.clicked.connect(lambda _=False, i=inst.instance_id: (keeper.unload(i, reason="unloaded by you"), self.refresh()))
            line.addWidget(label, 1)
            line.addWidget(button)
            self.lm_rows.addWidget(row)

    def _scan_open_work(self) -> None:
        """Count what is still open, off the UI thread and at most every 15 s while the dashboard is up."""
        workspace = self.indicator.workspace
        if workspace is None or self._scan is not None or time.monotonic() - self._scanned < 15:
            return
        from . import work_overview

        def count():
            counts: dict[str, int] = {}
            ignored = set(self.settings.work_ignored)
            for item in work_overview.find_open(workspace):
                if item.key not in ignored:
                    counts[item.kind] = counts.get(item.kind, 0) + 1
            return counts

        self._scanned = time.monotonic()
        worker = self._scan = Worker(count)
        worker.setAutoDelete(False)
        worker.signals.finished.connect(self._scan_done)
        worker.signals.failed.connect(lambda _m: setattr(self, "_scan", None))
        QThreadPool.globalInstance().start(worker)

    def _scan_done(self, counts: dict) -> None:
        self._scan = None
        self._open_counts = counts
        if isValid(self) and self.isVisible():
            self._refresh_compute()

    def _refresh_compute(self) -> None:
        """Who is working on what: the local AI (and how far its thinking is), Claude, you."""
        settings, job, counts = self.settings, self.jobs.current, self._open_counts
        rows = []
        off = [name for name, on in (("sorting", settings.local_ai), ("PDFs", settings.local_pdf)) if not on]
        if off:
            to = "Claude (MCP)" if settings.local_ai_fallback == "mcp" else "you"
            rows.append(("Switched off", "", f"{' and '.join(off)} → {to}"))
        if job:
            note = job.control.note if job.control else ""
            since = f" for {_fmt_time(time.monotonic() - job.control.note_since)}" if note and job.control.note_since else ""
            rows.append(("Local AI", f"{job.progress}%", f"{job.title}" + (f" — {note}{since}" if note else "")))
        else:
            rows.append(("Local AI", "", "Idle"))
        names = {"transcribe": "Recordings to transcribe", "sort": "Transcripts to sort", "pdf": "PDFs to convert"}
        if counts is None:
            rows.append(("Open work", "", "Counting…"))
        else:
            from .work_overview import handler

            for kind, label in names.items():
                n = counts.get(kind, 0)
                if not n:
                    continue
                rows.append((label, str(n), handler(settings, kind)))
            if not any(counts.values()):
                rows.append(("Open work", "", "All done"))
        # A list like System Settings: the name on the left, what it is on the right, quiet.
        if rows == self._compute_rows:
            return
        self._compute_rows = rows
        while self.compute.count():
            item = self.compute.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        for name, amount, what in rows:
            line = QHBoxLayout()
            line.setContentsMargins(0, 3, 0, 3)
            value = QLabel(f"{amount} · {what}" if amount else what, objectName="effValueText", wordWrap=True)
            value.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            line.addWidget(QLabel(name, objectName="effTitle"))
            line.addWidget(value, 1)
            holder = QWidget()
            holder.setLayout(line)
            self.compute.addWidget(holder)

    def compute_text(self) -> str:
        """The rows of the Now list as plain text, e.g. for tests."""
        return "\n".join(f"{a} {b} {c}" for a, b, c in self._compute_rows)

    def refresh(self) -> None:
        if self.attention_scroll.isVisibleTo(self):  # every two seconds while open: the Attention page reads live
            self.attention.tutor = self.indicator.tutor
            self.attention.refresh()
        self._refresh_models()
        self._scan_open_work()
        self._refresh_compute()
        jobs, job = self.jobs, self.jobs.current
        if self._shown_paused is not jobs.paused:
            self._shown_paused = jobs.paused
            self.pause_btn.setText("Resume" if jobs.paused else "Pause all")
            self.pause_btn.setIcon(icons.icon("play" if jobs.paused else "pause"))
        if job:
            state = {"paused": "paused", "running": "running"}.get(job.status, job.status)
            eta = job.eta()
            pause_note = ""
            if job.status == "paused" and job.kind == "classify":
                pause_note = "<br><i>Stops after the current batch.</i>"
            self.job_label.setText(
                f"<b>{job.title}</b> — {state}, {_fmt_time(job.elapsed())} elapsed"
                + (f", about {_fmt_time(eta)} left" if eta else "")
                + pause_note
            )
            self.job_bar.setValue(job.progress)
        else:
            self.job_label.setText("")
            self.job_bar.setValue(0)
        self.job_row.setVisible(job is not None or bool(jobs.queue))  # nothing to show while idle: the list above says so
        if self.job_row.separator is not None:
            self.job_row.separator.setVisible(self.job_row.isVisible())
        self.job_bar.setVisible(job is not None)
        self.cancel_btn.setVisible(job is not None)
        self.queue_label.setText("Waiting: " + ", ".join(j.title for j in jobs.queue) if jobs.queue else "")
        self.queue_label.setVisible(bool(jobs.queue))

        done = [
            f"{'✓' if j.status == 'done' else '✗' if j.status == 'failed' else '–'} {j.title} ({_fmt_time(j.elapsed())})"
            for j in jobs.history
        ]
        self.history.setText("Recent: " + " · ".join(done) if done else "")
        self.history.setVisible(bool(done))
        # Measuring the layout is the costly part of a refresh, and the reading every 2 s mostly changes nothing.
        shown = (
            self.indicator.page,
            self._compute_rows,
            self._lm_signature,
            self.job_label.text(),
            self.queue_label.text(),
            self.history.text(),
            self.job_row.isVisibleTo(self),
        )
        if shown != self._shown:
            self._shown = shown
            self._fit()

    def _fit(self) -> None:
        """Resize only when the content needs another size, growing upwards from the status bar.

        This runs on every reading, so it leaves the geometry alone unless it must change. adjustSize alone settles a line short of what
        the wrapped labels need, so the height comes from the layout at the actual width.
        """
        # Each page is laid out for its own width; a wider hint (long words, a page just hidden) must not push past the window.
        width = max(self.minimumWidth(), min(self.sizeHint().width(), self.minimumWidth() + 40))
        if self.parentWidget():
            width = min(width, self.parentWidget().width() - 12)
        room = max(200, self.parentWidget().height() - 60) if self.parentWidget() else 10_000
        scroll = next((sc for sc in (self.efficiency_scroll, self.attention_scroll) if sc.isVisibleTo(self)), None)
        if scroll is not None:
            inner = width - 32  # the popover's side margins
            content = scroll.widget().layout().totalHeightForWidth(inner)
            content = content if content > 0 else scroll.widget().sizeHint().height()
            others = 70  # page switch and margins
            scroll.setFixedHeight(max(120, min(content, room - others)))
        height = self.layout().totalHeightForWidth(width)  # wrapped labels at the real width
        # No usable height-for-width: the scroll area has none, and a layout not yet settled reports a pixel or so.
        self.layout().activate()
        if height < 80 or scroll is not None:
            height = self.sizeHint().height()
        else:  # rich-text tables under-report their height for a width: never less than the plain hint
            height = max(height, self.sizeHint().height())
        height = min(height, room)
        if (width, height) == (self.width(), self.height()):
            return
        if self.isVisible():
            bottom_right = self.geometry().bottomRight()
            x = bottom_right.x() - width + 1
            if self.parentWidget():  # never past the window's right edge
                x = max(6, min(x, self.parentWidget().width() - width - 6))
            self.setGeometry(x, bottom_right.y() - height + 1, width, height)
        else:
            self.resize(width, height)


BODY_INSET = 6  # clear of the popover's rounded corners (RADIUS_L 10: the arc leaves the inset by 3 px)


class _OpaqueBody(QWidget):
    """The popover's inside, painted in full by itself so Qt never repaints what lies beneath."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.fillRect(event.rect(), self.palette().color(QPalette.ColorRole.Window))


def _note(text: str) -> QLabel:
    label = QLabel(text, wordWrap=True, objectName="effCaption")
    label.setContentsMargins(12, 8, 12, 8)
    return label


def _muted(text: str) -> QLabel:
    label = QLabel(text, wordWrap=True)
    label.setObjectName("muted")
    return label


def _rule() -> QFrame:
    line = QFrame()
    line.setFrameShape(QFrame.Shape.HLine)
    line.setObjectName("rule")
    return line
