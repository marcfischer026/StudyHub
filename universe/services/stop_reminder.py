"""Forgotten to stop the recording? Notices when a running recording has gone quiet.

The lecture is over, the laptop goes into the bag, and the recording runs on for
hours. :class:`StopReminder` watches what the live check already measures: once
no speech has been heard for the set time (or the recording has sat paused that
long), it says so, once. Answered with "keep recording", it waits the same time
again. It never stops anything itself: a recording cut off by mistake is worse
than one that ran too long.

No Qt here; ``AudioController`` feeds it on its timer.
"""

from __future__ import annotations

# Live-check verdicts (LiveStatus.state) that mean someone is being recorded.
SPEECH_STATES = ("clear", "okay", "quiet", "neighbours")


class StopReminder:
    def __init__(self, quiet_seconds: float):
        self.quiet_seconds = quiet_seconds
        self._since: float | None = None  # when the current quiet stretch began
        self._paused = False
        self._told = False

    def restart(self) -> None:
        """A new recording, or "keep recording": count the quiet time from now."""
        self._since, self._told = None, False

    def update(self, now: float, state: str, paused: bool) -> str:
        """Call regularly with a monotonic time, the live-check state and whether the
        recording is paused. Returns the reason to ask once the quiet has lasted long
        enough ("silence" or "paused"), otherwise ""."""
        if paused != self._paused:  # pausing or resuming starts a new stretch
            self._paused, self._since, self._told = paused, None, False
        if not paused and state in SPEECH_STATES:
            self._since, self._told = None, False
            return ""
        if self._since is None:
            self._since = now
        if self._told or self.quiet_seconds <= 0 or now - self._since < self.quiet_seconds:
            return ""
        self._told = True
        return "paused" if paused else "silence"

    def quiet_for(self, now: float) -> float:
        return now - self._since if self._since is not None else 0.0
