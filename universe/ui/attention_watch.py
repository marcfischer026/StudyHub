"""Runs the camera check while the student learns, and only then.

The Tutor's break timer asks for it (``want(True)``) during a focus block and lets go in a
break or when idle, so the camera is never on while nobody is learning. Readings arrive on a
background queue and reach the Qt thread through a queued signal; the meter there turns them
into "tired" and "drifting".

In short-burst mode (``settings.camera_pulsed``) the camera runs PULSE_ON seconds out of every
PULSE_EVERY: about a fifth of the power, at the cost of slower and rougher readings.
"""

from __future__ import annotations

import threading
import time

from PySide6.QtCore import QObject, QTimer, Signal

from ..config import Settings
from ..services import camera_attention
from ..services.attention import AttentionMeter, Sample

PULSE_ON, PULSE_EVERY = 6, 30  # seconds


class AttentionWatch(QObject):
    sampled = Signal(object)  # Sample, emitted from the camera's queue: Qt queues it over
    changed = Signal()  # running or not, or a new reading
    problem = Signal(str)  # "denied", "unavailable": the UI says what to do

    def __init__(self, settings: Settings, parent=None):
        super().__init__(parent)
        self.settings = settings
        self.meter = AttentionMeter(usual_perclos=getattr(settings, "attention_perclos", 0.06) or 0.06)
        self.camera = None
        self.wanted = False
        self._wants: dict[str, bool] = {}  # who asks for the camera: the tutor's break timer, the presence log
        self.state = ""  # "" off · "on" · "asking" · "denied" · "unavailable" · "outdated" (the launcher cannot ask)
        self.sampled.connect(self._on_sample)
        self._pulse = QTimer(self, timeout=self._pulse_tick)
        self._pulse_started = 0.0

    @staticmethod
    def available() -> bool:
        return camera_attention.available()

    @property
    def enabled(self) -> bool:
        return bool(getattr(self.settings, "camera_focus", False))

    # --- on and off -----------------------------------------------------------

    def want(self, on: bool, owner: str = "tutor") -> None:
        """The break timer (or the presence log) says whether the student is learning right now;
        the camera runs while any of them asks for it."""
        self._wants[owner] = bool(on)
        on = any(self._wants.values()) and self.enabled
        if on == self.wanted and (not on or self.state in ("on", "asking", "denied", "unavailable", "outdated")):
            if on:
                self._follow_mode()
            return
        self.wanted = on
        if on:
            self._start()
        else:
            self._stop()

    def settings_changed(self) -> None:
        """The efficiency menu switched the camera or its mode."""
        if not self.enabled:
            self.want(False)
            self.state = ""
            self.changed.emit()
        elif self.wanted:
            self._follow_mode()

    def _start(self) -> None:
        if not camera_attention.available():
            self._set_state("unavailable")
            return
        state = camera_attention.permission()
        if state == camera_attention.NO_REASON:
            self._set_state("outdated")
            self.problem.emit("outdated")
            return
        if state == camera_attention.NOT_ASKED:
            self._set_state("asking")
            camera_attention.ask_permission(lambda granted: self.sampled.emit(("permission", granted)))
            return
        if state != camera_attention.ALLOWED:
            self._set_state("denied")
            return
        if self.camera is None:
            self.camera = camera_attention.Camera(self.sampled.emit)
        self._set_state("on")
        self._follow_mode()

    def _follow_mode(self) -> None:
        if self.state != "on":
            return
        if getattr(self.settings, "camera_pulsed", False):
            if not self._pulse.isActive():
                self._pulse.start(1000)
                self._pulse_started = time.monotonic()
                self._run(True)
        else:
            self._pulse.stop()
            self._run(True)

    def _pulse_tick(self) -> None:
        phase = (time.monotonic() - self._pulse_started) % PULSE_EVERY
        self._run(phase < PULSE_ON)

    def _run(self, on: bool) -> None:
        """startRunning blocks for a moment: off the UI thread."""
        camera = self.camera
        if camera is None or camera.running == on:
            return
        threading.Thread(target=camera.start if on else camera.stop, daemon=True).start()

    def _stop(self) -> None:
        self._pulse.stop()
        if self.camera is not None:
            camera = self.camera
            threading.Thread(target=camera.stop, daemon=True).start()
        if self.state == "on":
            self._set_state("")

    def close(self) -> None:
        self._pulse.stop()
        if self.camera is not None:
            self.camera.close()
            self.camera = None

    def _set_state(self, state: str) -> None:
        self.state = state
        if state in ("denied", "unavailable"):
            self.problem.emit(state)
        self.changed.emit()

    # --- readings ---------------------------------------------------------------

    def _on_sample(self, sample) -> None:
        if isinstance(sample, tuple):  # the answer to macOS's camera question
            granted = sample[1]
            if not self.wanted:
                self.state = ""
            elif granted:
                self.state = ""
                self._start()
            else:
                self._set_state("denied")
            return
        if self.wanted and isinstance(sample, Sample):
            self.meter.add(sample)

    def tutor_waiting(self, on: bool) -> None:
        """The tutor starts or finishes a reply: time spent waiting for it is never drifting."""
        self.meter.set_waiting(on, time.monotonic())

    def waiting(self, now: float | None = None) -> bool:
        return self.meter.waiting_at(time.monotonic() if now is None else now)

    def reading(self, now: float | None = None) -> tuple[bool, str, float | None]:
        """(tired, why focus drifts or '', seconds without a face) for the break timer; calm and unknown while off."""
        if self.state != "on":
            return False, "", None
        now = time.monotonic() if now is None else now
        # in bursts the gaps between looks are not absences; and the first readings take a moment to come
        known = not getattr(self.settings, "camera_pulsed", False) and self.meter.started is not None
        gone = self.meter.gone_for(now) if known else None
        return self.meter.fatigued(now), self.meter.drift_reason(now), gone

    def finish_block(self, since: float) -> dict:
        """The numbers of the block that just ended; the usual level learns from calm blocks."""
        summary = self.meter.summary(since)
        if summary and not self.meter.fatigued(time.monotonic()):
            usual = self.meter.learn_usual(summary.get("perclos"))
            if abs(usual - getattr(self.settings, "attention_perclos", usual)) > 1e-4:
                self.settings.attention_perclos = usual
                try:
                    self.settings.save()
                except OSError:
                    pass
        self.meter.reset()  # the next block starts fresh: a tired minute before the break says nothing after it
        return summary
