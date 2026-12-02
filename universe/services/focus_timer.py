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

With the camera check on (attention.py), two more signs bring the break early: the eyes stay
closed longer than the student's usual (PERCLOS) or they yawn again and again ("tired"), or
they look away from the screen much of the time ("drifting"). The plan the Tutor tab shows
follows these signs: a tiring student sees the break come at the ten-minute mark and grow to ten
minutes (fatigue needs more rest than a lapse of attention); a drifting one keeps the short
break, with the phone left behind. Five minutes without a face in
front of the camera count as a break already taken.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

FOCUS_START, FOCUS_MIN, FOCUS_MAX, STEP = 25, 15, 50, 5
SHORT_BREAK, LONG_BREAK, BLOCKS_PER_LONG = 5, 20, 4
TIRED_BREAK = 10  # minutes: tired eyes or slipping answers need more rest than the usual five
SNOOZE = 5  # minutes "a bit longer" adds
IDLE = 10 * 60  # seconds without a message: the student is away, that is a break of its own
EARLY_AFTER = 10 * 60  # an early break never comes before this many seconds of a block
GONE_BREAK = 5 * 60  # seconds without a face in front of the camera during a block: a break was taken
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
    reason: str = ""  # why a break is due: "time", "tired" (answers or eyes) or "drifting" (looking away)
    started: float = 0.0  # when the current phase began (monotonic seconds)
    last_active: float = 0.0
    blocks: int = 0  # focus blocks finished in this sitting
    extra: int = 0  # minutes added to this block by "a bit longer"
    results: list[bool] = field(default_factory=list)  # this block's answers, right or wrong
    scores: list[float] = field(default_factory=list)  # accuracy of each finished block
    break_minutes: int = SHORT_BREAK
    eyes_tired: bool = False  # the camera sees fatigue right now (attention.AttentionMeter.fatigued)
    drifting: bool = False  # the camera or the app check sees attention going elsewhere
    drift_why: str = ""  # "phone", "away", or the name of the app pulling focus away
    break_why: str = ""  # why the running break is as long as it is: "tired", "drifting", "long" or ""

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
        self.break_minutes, self.break_why = self.next_break(), self.signs()
        if self.break_minutes == LONG_BREAK:
            self.break_why = "long"
        self._adapt()
        self.blocks += 1
        if self.results:
            self.scores.append(self._accuracy(self.results))
        self.state, self.started, self.reason = "break", now, ""

    def snooze(self, now: float) -> None:
        """A bit longer: the break comes again in five minutes."""
        if self.state == "due":
            elapsed = (now - self.started) / 60
            self.extra = max(0, int(elapsed + SNOOZE - self.focus_minutes + 0.999))
            self.state, self.reason = "focus", self.reason if self.reason in ("tired", "drifting") else ""

    def observe(self, now: float, tired: bool, drifting: bool, gone: float | None, why: str = "") -> None:
        """What the camera and the app check see: fatigue, drifting off and why, seconds without a face (None: not known)."""
        self.eyes_tired, self.drifting = tired, drifting
        if drifting and why:
            self.drift_why = why
        if self.state not in ("focus", "due") or gone is None:
            return
        if gone >= GONE_BREAK:
            self.state = "idle"  # up and away for long: that rest already happened
        elif gone < 60:
            self.last_active = now  # in front of the screen, reading: that is learning too, typed or not

    def present(self, now: float) -> None:
        """Learning without typing, e.g. reading the slides in a PDF app: the block goes on."""
        if self.state in ("focus", "due"):
            self.last_active = now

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
            elif now - self.started >= EARLY_AFTER and self.extra == 0 and self.drifting:
                self.state, self.reason = "due", "drifting"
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

    # --- the plan the Tutor tab shows ------------------------------------------

    def signs(self) -> str:
        """What the camera, the app check and the answers say about this block: "tired", "drifting" or ""."""
        if self.reason in ("tired", "drifting"):
            return self.reason
        if self.tired():
            return "tired"
        return "drifting" if self.drifting else ""

    def next_break(self) -> int:
        """Minutes the coming break should last: long after every fourth block, longer when tired."""
        if (self.blocks + 1) % BLOCKS_PER_LONG == 0:
            return LONG_BREAK
        return TIRED_BREAK if self.signs() == "tired" else SHORT_BREAK

    def plan(self, now: float) -> dict:
        """When the next break comes and how long it is, fitted to the signs of this block.

        in: seconds until it is suggested (0 once due) · minutes: its length · why: "time",
        "tired" or "drifting" · early: it comes before the planned end of the block."""
        why = self.signs()
        if self.state == "due":
            return {"in": 0, "minutes": self.next_break(), "why": self.reason or "time", "early": self.reason in ("tired", "drifting")}
        left = self.left(now) if self.state == "focus" else 0
        if self.state == "focus" and why and self.extra == 0:
            soon = max(0, math.ceil(EARLY_AFTER - (now - self.started)))
            if soon < left:
                return {"in": soon, "minutes": self.next_break(), "why": why, "early": True}
        return {"in": left, "minutes": self.next_break(), "why": "time", "early": False}

    def break_tip(self) -> str:
        """The tip for the running break, fitted to why it was needed."""
        if self.break_why == "tired":
            return TIPS[3]  # rest with closed eyes restores alertness
        if self.break_why == "drifting" and self.drift_why == "phone":
            return TIPS[2]
        return TIPS[self.blocks % len(TIPS)]

    def tired(self) -> bool:
        """Answers are getting worse (below the student's usual level, or three of the last four wrong), or the camera sees tired eyes."""
        if self.eyes_tired:
            return True
        recent = self.results[-4:]
        if len(recent) == 4 and recent.count(False) >= 3:
            return True
        if self.scores and len(self.results) >= 4:
            usual = sum(self.scores) / len(self.scores)
            return self._accuracy(self.results) < usual - DROP
        return False

    # --- inside ---------------------------------------------------------------

    def _focus(self, now: float) -> None:
        self.eyes_tired = self.drifting = False
        self.drift_why = ""
        self.state, self.started, self.reason, self.extra, self.results = "focus", now, "", 0, []

    def _adapt(self) -> None:
        """Fit the next blocks to how this one went."""
        if self.reason in ("tired", "drifting") or self.tired():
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


# --- the record for Claude -----------------------------------------------------------

ENDINGS = {"time": "on time", "tired": "tired", "drifting": "drifting off (phone, other apps or looking away)", "break": "break taken early", "idle": "stopped", "away": "walked away"}
PARTS_OF_DAY = ((5, "morning"), (12, "afternoon"), (17, "evening"), (22, "night"))


def _part_of_day(hour: int) -> str:
    name = "night"
    for start, label in PARTS_OF_DAY:
        if hour >= start:
            name = label
    return name


def focus_report(events: list[dict]) -> list[str]:
    """Lines for the Claude export: how long focus holds, when the student learns best, what
    the camera saw. Built from the "focus" events the Tutor writes after each block."""
    from datetime import datetime

    from .app_focus import describe as describe_apps
    from .attention import describe

    blocks = []
    for event in events:
        if event.get("type") != "focus":
            continue
        try:
            at = datetime.fromisoformat(str(event.get("at", "")).replace("Z", "+00:00")).astimezone()
        except ValueError:
            continue
        blocks.append((at, event))
    if not blocks:
        return []
    blocks.sort(key=lambda b: b[0])
    lines = []
    days = len({at.date() for at, _ in blocks})
    minutes = [float(e.get("minutes") or 0) for _, e in blocks]
    lines.append(f"- {len(blocks)} focus blocks over {days} days, {sum(minutes) / 60:.1f} hours, on average {sum(minutes) / len(minutes):.0f} minutes each.")
    endings: dict[str, int] = {}
    for _, e in blocks:
        endings[e.get("ended", "")] = endings.get(e.get("ended", ""), 0) + 1
    lines.append("- How blocks ended: " + ", ".join(f"{ENDINGS.get(k, k or 'unknown')} {n}" for k, n in sorted(endings.items(), key=lambda kv: -kv[1])) + ".")

    def accuracy(rows) -> str:
        answers = sum(int(e.get("answers") or 0) for _, e in rows)
        right = sum(int(e.get("right") or 0) for _, e in rows)
        return f"{right / answers:.0%} right of {answers}" if answers else "no answers"

    by_part: dict[str, list] = {}
    for at, e in blocks:
        by_part.setdefault(_part_of_day(at.hour), []).append((at, e))
    rows = []
    for _start, part in PARTS_OF_DAY:
        if part in by_part:
            group = by_part[part]
            tired = sum(1 for _, e in group if e.get("ended") in ("tired", "drifting"))
            rows.append(f"{part}: {len(group)} blocks, {accuracy(group)}, {tired} ended tired or drifting")
    lines.append("- By time of day: " + "; ".join(rows) + ".")

    by_order: dict[str, list] = {}
    for at, e in blocks:
        n = int(e.get("block") or 0)
        if n:
            by_order.setdefault("1st" if n == 1 else "2nd" if n == 2 else "3rd and later", []).append((at, e))
    if len(by_order) > 1:
        lines.append("- By block within a sitting: " + "; ".join(f"{k}: {accuracy(v)}" for k, v in by_order.items()) + ".")

    seen = [e["camera"] for _, e in blocks if isinstance(e.get("camera"), dict) and e["camera"]]
    if seen:
        screen = sum(c.get("screen", 0) for c in seen) / len(seen)
        perclos = [c["perclos"] for c in seen if "perclos" in c]
        yawns = sum(int(c.get("yawns") or 0) for c in seen)
        text = f"- Camera check in {len(seen)} blocks: at the screen {screen:.0%} on average"
        if perclos:
            text += f", eyes closed {sum(perclos) / len(perclos):.0%} on average (above about 15 % means tired)"
        lines.append(text + f", {yawns} yawns in all.")

    elsewhere = [e["apps"] for _, e in blocks if isinstance(e.get("apps"), dict) and e["apps"]]
    if elsewhere:
        totals: dict[str, float] = {}
        for apps in elsewhere:
            for name, minutes_there in apps.get("apps") or ():
                totals[name] = totals.get(name, 0) + float(minutes_there)
        share = sum(a.get("elsewhere", 0) for a in elsewhere) / len(elsewhere)
        top = ", ".join(f"{name} {m:.0f} min" for name, m in sorted(totals.items(), key=lambda kv: -kv[1])[:4])
        lines.append(f"- Other apps during focus blocks: {share:.0%} of the time on average" + (f"; most: {top}" if top else "") + ".")
    phone = sum(float((e.get("camera") or {}).get("phone_min") or 0) for _, e in blocks)
    if phone:
        lines.append(f"- Phone in hand during focus blocks (camera): {phone:.0f} min in all.")

    lines.append("- Latest blocks:")
    for at, e in blocks[-8:][::-1]:
        camera = "; ".join(x for x in (describe(e.get("camera") or {}), describe_apps(e.get("apps") or {})) if x)
        answers = f", {e.get('right', 0)}/{e.get('answers', 0)} right" if e.get("answers") else ""
        lines.append(f"  - {at:%a %d %b %H:%M}: {float(e.get('minutes') or 0):.0f} min{answers}, {ENDINGS.get(e.get('ended', ''), e.get('ended', ''))}" + (f"; {camera}" if camera else ""))
    return lines
