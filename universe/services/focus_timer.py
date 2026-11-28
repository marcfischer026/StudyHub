"""Study breaks in the Tutor tab, fitted to the student as they learn.

What it rests on:

* Focus fades after roughly 25–50 minutes of effortful work. Short breaks bring it back
  (Pomodoro-style blocks; Ariga & Lleras 2011 on vigilance decrement).
* A break works best without new input: move, drink, look into the distance, no phone or
  feeds. Quiet rest even helps the brain consolidate what was just learned (Dewar et al. 2012).
* After every fourth block a longer break.
* Coming back with one recall question about what came before is retrieval practice, the
  strongest single way to make it stick (Roediger & Karpicke 2006).

Fitted to the person: the block length starts at 25 minutes and moves in 5-minute steps
between 15 and 50. When answers get noticeably worse within a block, the break comes early and
the next blocks get shorter. When the student keeps going past the break and stays right,
they get longer. The learned length is kept in the settings.

Only time the student is actually learning counts: the clock starts with the first message,
and ten minutes without any message count as a break already taken.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

FOCUS_START, FOCUS_MIN, FOCUS_MAX, STEP = 25, 15, 50, 5
SHORT_BREAK, LONG_BREAK, BLOCKS_PER_LONG = 5, 20, 4
SNOOZE = 5  # minutes "a bit longer" adds
IDLE = 10 * 60  # seconds without a message: the student is away, that is a break of its own
EARLY_AFTER = 10 * 60  # an early break never comes before this many seconds of a block
DROP = 0.25  # accuracy this far below the student's usual level means focus is fading

TIPS = (
    "Stand up and move: a few steps, stretch, open the window.",
    "Drink some water and look into the distance for a moment.",
    "Leave the phone and feeds alone: new input pushes out what you just learned.",
    "Close your eyes for a minute and let it settle; quiet rest helps it stick.",
)


@dataclass
class FocusTimer:
    focus_minutes: int = FOCUS_START  # the learned block length
    state: str = "idle"  # idle · focus · due (break suggested) · break · back (break is over)
    reason: str = ""  # why a break is due: "time" or "tired"
    started: float = 0.0  # when the current phase began (monotonic seconds)
    last_active: float = 0.0
    blocks: int = 0  # focus blocks finished in this sitting
    extra: int = 0  # minutes added to this block by "a bit longer"
    results: list[bool] = field(default_factory=list)  # this block's answers, right or wrong
    scores: list[float] = field(default_factory=list)  # accuracy of each finished block
    break_minutes: int = SHORT_BREAK

    # --- what the student does ---------------------------------------------

    def activity(self, now: float) -> None:
        """The student wrote something: learning is on."""
        if self.state in ("idle", "back") or (self.state in ("focus", "due") and now - self.last_active > IDLE):
            self._focus(now)
        elif self.state == "break":  # back early: the break counts as taken
            self._focus(now)
        self.last_active = now

    def answer(self, right: bool) -> None:
        """The tutor marked an answer right or wrong."""
        if self.state in ("focus", "due"):
            self.results.append(right)

    def take_break(self, now: float) -> None:
        if self.state not in ("focus", "due"):
            return
        self._adapt()
        self.blocks += 1
        if self.results:
            self.scores.append(self._accuracy(self.results))
        self.break_minutes = LONG_BREAK if self.blocks % BLOCKS_PER_LONG == 0 else SHORT_BREAK
        self.state, self.started, self.reason = "break", now, ""

    def snooze(self, now: float) -> None:
        """A bit longer: the break comes again in five minutes."""
        if self.state == "due":
            elapsed = (now - self.started) / 60
            self.extra = max(0, int(elapsed + SNOOZE - self.focus_minutes + 0.999))
            self.state, self.reason = "focus", self.reason if self.reason == "tired" else ""

    def back(self, now: float) -> None:
        self._focus(now)
        self.last_active = now

    # --- the clock ------------------------------------------------------------

    def tick(self, now: float) -> str:
        """Move on by the clock; returns the state."""
        if self.state == "focus":
            if now - self.last_active > IDLE:  # away for long: rest already happened
                self.state = "idle"
            elif now - self.started >= (self.focus_minutes + self.extra) * 60:
                self.state, self.reason = "due", "time"
            elif now - self.started >= EARLY_AFTER and self.extra == 0 and self.tired():
                self.state, self.reason = "due", "tired"
        elif self.state == "break" and now - self.started >= self.break_minutes * 60:
            self.state = "back"
        return self.state

    def left(self, now: float) -> int:
        """Seconds left in the current block or break."""
        if self.state == "focus":
            return max(0, math.ceil((self.focus_minutes + self.extra) * 60 - (now - self.started)))
        if self.state == "break":
            return max(0, math.ceil(self.break_minutes * 60 - (now - self.started)))
        return 0

    def tired(self) -> bool:
        """Answers are getting worse: below the student's usual level, or three of the last four wrong."""
        recent = self.results[-4:]
        if len(recent) == 4 and recent.count(False) >= 3:
            return True
        if self.scores and len(self.results) >= 4:
            usual = sum(self.scores) / len(self.scores)
            return self._accuracy(self.results) < usual - DROP
        return False

    # --- inside ---------------------------------------------------------------

    def _focus(self, now: float) -> None:
        self.state, self.started, self.reason, self.extra, self.results = "focus", now, "", 0, []

    def _adapt(self) -> None:
        """Fit the next blocks to how this one went."""
        if self.reason == "tired" or self.tired():
            self.focus_minutes = max(FOCUS_MIN, self.focus_minutes - STEP)
        elif self.extra and (not self.results or self._accuracy(self.results) >= 0.7):
            self.focus_minutes = min(FOCUS_MAX, self.focus_minutes + STEP)

    @staticmethod
    def _accuracy(results: list[bool]) -> float:
        return sum(results) / len(results) if results else 1.0


def recall_prompt(german: bool) -> str:
    """What the app says for the student after a break: one question about what came before."""
    if german:
        return "Ich bin zurück aus der Pause. Stell mir eine kurze Frage zu dem, was wir gerade gemacht haben, bevor wir weitermachen."
    return "I'm back from the break. Ask me one short question about what we just did before we go on."
