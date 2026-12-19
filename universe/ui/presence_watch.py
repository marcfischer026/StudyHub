"""Writes one presence status per minute (A1), also while the student learns with Claude.

Off by default (``settings.presence_log``). Every few seconds it looks at which app is in front
and how long ago a key or the mouse was touched; once a minute it writes one status line. With
the camera switched on in the Efficiency menu too, the camera runs while a learning app is in
front (Claude, UniVerse, Preview …), and only then; the menu bar item shows when it does. No
image is kept, ever: only the status per minute (services/presence.py).
"""

from __future__ import annotations

import time
from collections import Counter

from PySide6.QtCore import QObject, QTimer, Signal

from ..config import Settings
from ..services import app_focus, presence

LOOK_EVERY = 5  # seconds
OWNER = "presence"


def idle_seconds() -> float | None:
    """Seconds since the last key or mouse input on this Mac; None off macOS."""
    try:
        from Quartz import CGEventSourceSecondsSinceLastEventType, kCGAnyInputEventType, kCGEventSourceStateHIDSystemState
    except ImportError:
        return None
    try:
        return float(CGEventSourceSecondsSinceLastEventType(kCGEventSourceStateHIDSystemState, kCGAnyInputEventType))
    except Exception:  # an odd system answer must never stop the app
        return None


class PresenceWatch(QObject):
    changed = Signal()  # the camera went on or off for the presence log

    def __init__(self, settings: Settings, attention=None, parent=None):
        super().__init__(parent)
        self.settings = settings
        self.attention = attention  # the tutor's AttentionWatch: one camera for both
        self.kinds: Counter = Counter()
        self.minute_start = time.monotonic()
        self.camera_on = False
        self._clock = QTimer(self, interval=LOOK_EVERY * 1000, timeout=self._look)
        self.follow_settings()

    @property
    def enabled(self) -> bool:
        return bool(getattr(self.settings, "presence_log", False))

    def follow_settings(self) -> None:
        if self.enabled and not self._clock.isActive():
            self.kinds.clear()
            self.minute_start = time.monotonic()
            self._clock.start()
        elif not self.enabled:
            self._clock.stop()
            self._camera(False)

    def _camera(self, on: bool) -> None:
        on = on and bool(getattr(self.settings, "camera_focus", False)) and self.attention is not None
        if self.attention is not None:
            self.attention.want(on, owner=OWNER)
        if on != self.camera_on:
            self.camera_on = on
            self.changed.emit()

    def camera_running(self) -> bool:
        return self.camera_on and self.attention is not None and self.attention.state == "on"

    def _look(self) -> None:
        front = app_focus.frontmost()
        if front is not None:
            name, own = front
            what = app_focus.kind(name, own, self.settings.learning_apps, self.settings.distracting_apps)
            self.kinds[what] += LOOK_EVERY
            self._camera(what == "learning")
        if time.monotonic() - self.minute_start >= 60:
            self._write()

    def _write(self) -> None:
        now = time.monotonic()
        camera = None
        if self.camera_running():
            camera = self.attention.meter.shares(now, seconds=60) or None
        idle = idle_seconds()
        status = presence.classify(camera, dict(self.kinds), idle)
        try:
            presence.record(status, source="camera" if camera else "input")
        except OSError:
            pass  # a full disk costs a minute of the log, nothing else
        self.kinds.clear()
        self.minute_start = now

    def close(self) -> None:
        self._clock.stop()
        self._camera(False)
