"""Attention and fatigue from the camera, as numbers per minute. Never images.

The camera half (camera_attention.py) hands in one ``Sample`` every half second or so: is a
face there, where does it point, how open are the eyes and the mouth. This file turns those
into what the break timer and the Claude export can use:

* **Where you look:** at the screen, down, away, or gone. Down is split by what the camera
  sees in the frame (Vision's image classifier, only while looking down): a phone counts as
  distraction, paper, a pen or handwriting as note-taking, which is fine. Down with nothing
  recognised is given the benefit of the doubt for DOWN_UNSURE seconds, then counts as away.
* **PERCLOS:** the share of time the eyes are at least about 80 % closed, over a minute. The
  most reliable camera sign of fatigue (Wierwille & Ellsworth 1994; Dinges et al. 1998).
  Only slow closures count: the eyes shut on two looks in a row (about 0.8 s and more).
  Normal blinks last 0.1–0.3 s and never count; tired eyes stay shut longer.
  Eyes are only measured while the face points at the screen: looking down at notes or the
  keyboard lowers the lids, which is not tiredness.
* **Yawns:** the mouth wide open, far wider than this face's resting mouth, for 2.5 s or more.

Nothing is judged before it can be: the first CALIBRATE looks at the screen learn how open
this face's eyes are, and fatigue needs MIN_EYES looks (about a minute at the screen) in the
last three minutes. Until then the meter says "calibrating", not "tired".

While the tutor (the local AI) is writing its reply, and a moment (WAIT_GRACE) after, the
student has nothing to do but wait: looking away, the phone or nobody in front of the camera
then count as "waiting", never as drifting. Fatigue still counts: the eyes are only measured
at the screen anyway.

Everything is measured against the student's own level, not fixed limits: how open "open" is
depends on the face, the camera angle and glasses. The usual PERCLOS is learned across
sessions and kept in the settings.

Pure logic, no camera and no Qt, so it can be tested and runs anywhere.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field

SCREEN_YAW, SCREEN_PITCH = 25.0, 20.0  # degrees: inside this the face points at the screen
DOWN_PITCH = SCREEN_PITCH  # head tilted further than this: writing or reading on paper
CLOSED = 0.55  # eye openness below this share of the student's own "open" counts as closed
YAWN_MOUTH = 0.55  # mouth height / width above this is a wide-open mouth
YAWN_REST = 2.5  # and this many times the face's own resting mouth (laughing or talking stays below)
YAWN_SECONDS = 2.5
YAWN_LIMIT = 3  # yawns in five minutes that count as tired
CALIBRATE = 50  # looks at the screen (about 20 s) before "open" is known for this face
MIN_EYES = 150  # looks at the screen in the window before PERCLOS says anything (about a minute)
SLOW_CLOSURE = 2  # closed on this many looks in a row: a slow closure, not a blink
RUN_GAP = 1.0  # seconds: a longer gap between looks breaks a run of closed looks
PERCLOS_SECONDS = 3 * 60
WINDOW = 60.0  # seconds one minute row covers
USUAL_PERCLOS = 0.03  # until the student's own level is known (slow closures only)
TIRED_FLOOR = 0.15  # PERCLOS above this is tired whatever the usual level
TIRED_FACTOR = 1.8  # or this many times the usual level
AWAY_SHARE = 0.4  # looking away or gone this much of the last minutes: focus drifts
GONE_BREAK = 5 * 60  # seconds without a face during a focus block: that was a break
DOWN_UNSURE = 3 * 60  # looking down this long with no paper or pen in sight counts as away
PHONE_SECONDS = 10  # this much phone in the last five minutes: focus is broken
WAIT_GRACE = 5.0  # seconds after the tutor's reply that still count as waiting (the reply is quick: a moment to look back)


@dataclass
class Sample:
    t: float  # monotonic seconds
    face: bool
    yaw: float = 0.0  # degrees, 0 = straight at the camera
    pitch: float = 0.0  # degrees, positive = head down
    eyes: float | None = None  # eye openness, height / width of the eye contour
    mouth: float | None = None  # mouth openness, height / width of the lips
    held: str = ""  # while looking down, what the frame shows: "phone", "paper" or "" (not looked or nothing found)


@dataclass
class Minute:
    """One minute of samples, summed up."""

    start: float
    samples: int = 0
    screen: int = 0
    down: int = 0
    away: int = 0
    gone: int = 0
    phone: int = 0
    wait: int = 0  # off the screen while waiting for the tutor: not counted against focus
    seconds: float = 0.0  # time the samples cover (the camera may run in bursts)
    phone_seconds: float = 0.0
    closed: int = 0
    eyes_seen: int = 0
    yawns: int = 0

    @property
    def perclos(self) -> float | None:
        return self.closed / self.eyes_seen if self.eyes_seen >= 10 else None

    def share(self, part: str) -> float:
        return getattr(self, part) / self.samples if self.samples else 0.0


@dataclass
class AttentionMeter:
    usual_perclos: float = USUAL_PERCLOS  # learned across sessions (settings.attention_perclos)
    minutes: deque = field(default_factory=lambda: deque(maxlen=120))
    open_level: float | None = None  # how open the eyes are when open, for this face
    _open_window: deque = field(default_factory=lambda: deque(maxlen=240))
    _mouth_window: deque = field(default_factory=lambda: deque(maxlen=240))
    _closed_run: int = 0  # looks in a row with the eyes shut
    _closed_last: float | None = None
    last: Sample | None = None  # the newest reading, for the Attention page
    last_kind: str = ""
    eyes_now: float | None = None  # the newest eye openness against this face's open level (1 = fully open)
    _mouth_since: float | None = None
    _yawned: bool = False
    last_face: float | None = None
    started: float | None = None
    _down_since: float | None = None
    _down_kind: str = ""  # what this stretch of looking down was found to be
    _last_t: float | None = None
    _waiting: bool = False  # the tutor is writing its reply
    _waited_until: float | None = None  # when it last finished

    # --- input ------------------------------------------------------------------

    def add(self, s: Sample) -> None:
        if self.started is None:
            self.started = s.t
        if s.face:
            self.last_face = s.t
        step = min(2.0, s.t - self._last_t) if self._last_t is not None else 0.0  # gaps between bursts are not time seen
        self._last_t = s.t
        minute = self._minute(s.t)
        minute.samples += 1
        minute.seconds += step
        kind = self._kind(s)
        if kind in ("away", "gone", "phone") and self.waiting_at(s.t):
            kind = "wait"
        setattr(minute, kind, getattr(minute, kind) + 1)
        self.last, self.last_kind = s, kind
        if kind == "phone":
            minute.phone_seconds += step
        self._watch_eyes(s, kind, minute)
        self._watch_mouth(s, minute)

    def _watch_eyes(self, s: Sample, kind: str, minute: Minute) -> None:
        """PERCLOS from slow closures, only while the face points at the screen."""
        if kind != "screen" or s.eyes is None:
            self.eyes_now = None
            self._closed_run = 0  # looking down or away breaks a run: lowered lids are not closed eyes
            return
        self._open_window.append(s.eyes)
        self.open_level = _quantile(self._open_window, 0.8)
        self.eyes_now = s.eyes / self.open_level if self.open_level else None
        if not self.calibrated:
            return
        minute.eyes_seen += 1
        if s.eyes >= self.open_level * CLOSED:
            self._closed_run = 0
            return
        if self._closed_last is None or s.t - self._closed_last > RUN_GAP:
            self._closed_run = 0
        self._closed_last = s.t
        self._closed_run += 1
        if self._closed_run == SLOW_CLOSURE:
            minute.closed += SLOW_CLOSURE  # the first look of the run counts too, now that it is not a blink
        elif self._closed_run > SLOW_CLOSURE:
            minute.closed += 1

    @property
    def calibrated(self) -> bool:
        return len(self._open_window) >= CALIBRATE

    def _kind(self, s: Sample) -> str:
        """Where the sample counts, with looking down judged by what the frame showed in this stretch."""
        kind = where(s)
        if kind != "down":
            self._down_since, self._down_kind = None, ""
            return kind
        if self._down_since is None:
            self._down_since = s.t
        if s.held:
            self._down_kind = s.held  # the latest look wins: the phone may be put away again
        if self._down_kind == "phone":
            return "phone"
        if self._down_kind != "paper" and s.t - self._down_since > DOWN_UNSURE:
            return "away"
        return "down"

    def set_waiting(self, on: bool, t: float) -> None:
        """The tutor starts (True) or finishes (False) a reply."""
        if self._waiting and not on:
            self._waited_until = t
        self._waiting = on

    def waiting_at(self, t: float) -> bool:
        return self._waiting or (self._waited_until is not None and t - self._waited_until < WAIT_GRACE)

    @property
    def looking_down(self) -> bool:
        return self._down_since is not None

    def _minute(self, t: float) -> Minute:
        if not self.minutes or t - self.minutes[-1].start >= WINDOW:
            self.minutes.append(Minute(start=t))
        return self.minutes[-1]

    def _watch_mouth(self, s: Sample, minute: Minute) -> None:
        if s.face and s.mouth is not None:
            self._mouth_window.append(s.mouth)
        rest = _quantile(self._mouth_window, 0.5) if len(self._mouth_window) >= CALIBRATE else None
        wide = s.face and s.mouth is not None and s.mouth > max(YAWN_MOUTH, (rest or 0.0) * YAWN_REST)
        if not wide:
            self._mouth_since, self._yawned = None, False
            return
        if self._mouth_since is None:
            self._mouth_since = s.t
        if not self._yawned and s.t - self._mouth_since >= YAWN_SECONDS:
            minute.yawns += 1
            self._yawned = True  # one yawn per wide-open stretch

    # --- what it means -------------------------------------------------------------

    def recent(self, now: float, seconds: float) -> list[Minute]:
        return [m for m in self.minutes if now - m.start < seconds + WINDOW and m.samples]

    def eyes_seen(self, now: float, seconds: float = PERCLOS_SECONDS) -> int:
        return sum(m.eyes_seen for m in self.recent(now, seconds))

    def perclos(self, now: float, seconds: float = PERCLOS_SECONDS) -> float | None:
        rows = [m for m in self.recent(now, seconds) if m.eyes_seen]
        closed, seen = sum(m.closed for m in rows), sum(m.eyes_seen for m in rows)
        return closed / seen if seen >= MIN_EYES else None

    @property
    def tired_limit(self) -> float:
        """PERCLOS above this is tired: the floor, or well above this student's usual level."""
        return max(TIRED_FLOOR, self.usual_perclos * TIRED_FACTOR)

    def yawns(self, now: float) -> int:
        return sum(m.yawns for m in self.recent(now, 5 * 60))

    def fatigued(self, now: float) -> bool:
        """Eyes closing for longer than usual, or yawning again and again."""
        return bool(self.fatigue_reason(now))

    def fatigue_reason(self, now: float) -> str:
        """'eyes', 'yawns' or '': which sign says tired."""
        value = self.perclos(now)
        if value is not None and value > self.tired_limit:
            return "eyes"
        return "yawns" if self.yawns(now) >= YAWN_LIMIT else ""

    def shares(self, now: float, seconds: float = 5 * 60) -> dict:
        """Where the face pointed in the last minutes, as shares of the readings."""
        rows = self.recent(now, seconds)
        samples = sum(m.samples for m in rows)
        if not samples:
            return {}
        return {
            "screen": sum(m.screen for m in rows) / samples,
            "down": sum(m.down for m in rows) / samples,
            "phone": sum(m.phone for m in rows) / samples,
            "away": sum(m.away + m.gone for m in rows) / samples,
            "wait": sum(m.wait for m in rows) / samples,
            "samples": samples,
            "judged": samples - sum(m.wait for m in rows),
            "phone_seconds": sum(m.phone_seconds for m in rows),
        }

    def drifting(self, now: float) -> bool:
        """The phone, or looking away for a large share of the last five minutes (see drift_reason)."""
        return bool(self.drift_reason(now))

    def drift_reason(self, now: float) -> str:
        """'phone' when the phone keeps coming out, 'away' when the eyes are off the screen, else ''."""
        rows = self.recent(now, 5 * 60)
        if sum(m.phone_seconds for m in rows) >= PHONE_SECONDS:
            return "phone"
        samples = sum(m.samples - m.wait for m in rows)  # waiting for the tutor is not learning time to judge
        if samples < 120:  # about a minute of readings
            return ""
        return "away" if sum(m.away + m.gone + m.phone for m in rows) / samples > AWAY_SHARE else ""

    def gone_for(self, now: float) -> float:
        """Seconds since a face was last seen (0 while one is there)."""
        if self.last_face is None:
            return now - self.started if self.started is not None else 0.0
        return max(0.0, now - self.last_face)

    def report(self, now: float) -> dict:
        """Everything behind the verdict, for the Attention page: what was measured, against which limit."""
        seen = self.eyes_seen(now)
        perclos = self.perclos(now)
        tired_why = self.fatigue_reason(now)
        drift = self.drift_reason(now)
        if self.last is None:
            state = "waiting"
        elif not self.calibrated or perclos is None:
            state = "tired" if tired_why else "calibrating"
        else:
            state = "tired" if tired_why else "drifting" if drift else "focused"
        timeline = []
        for m in list(self.minutes)[-30:]:
            if not m.samples:
                continue
            timeline.append(
                {
                    "ago": max(0.0, now - m.start),
                    "screen": m.share("screen"),
                    "down": m.share("down"),
                    "phone": m.share("phone"),
                    "away": (m.away + m.gone) / m.samples,
                    "wait": m.wait / m.samples,
                    "perclos": m.perclos,
                    "yawns": m.yawns,
                }
            )
        return {
            "state": state,
            "tired_why": tired_why,
            "drift": drift,
            "calibration": min(1.0, len(self._open_window) / CALIBRATE),
            "evidence": min(1.0, seen / MIN_EYES),
            "eyes_seen": seen,
            "perclos": perclos,
            "limit": self.tired_limit,
            "usual": self.usual_perclos,
            "yawns": self.yawns(now),
            "yawn_limit": YAWN_LIMIT,
            "shares": self.shares(now),
            "away_limit": AWAY_SHARE,
            "phone_limit": PHONE_SECONDS,
            "now": self.last_kind if self.last is not None else "",
            "eyes_now": self.eyes_now,
            "waiting": self.waiting_at(now),
            "timeline": timeline,
        }

    def summary(self, since: float) -> dict:
        """Numbers for one focus block, for the events file and the Claude export."""
        rows = [m for m in self.minutes if m.start >= since - WINDOW and m.samples]
        samples = sum(m.samples for m in rows)
        if not samples:
            return {}
        seen = sum(m.eyes_seen for m in rows)
        out = {
            "screen": round(sum(m.screen for m in rows) / samples, 2),
            "down": round(sum(m.down for m in rows) / samples, 2),
            "away": round(sum(m.away + m.gone for m in rows) / samples, 2),
            "waiting": round(sum(m.wait for m in rows) / samples, 2),
            "yawns": sum(m.yawns for m in rows),
        }
        phone = sum(m.phone_seconds for m in rows)
        if phone >= 5:
            out["phone_min"] = round(phone / 60, 1)
        if seen >= 20:
            out["perclos"] = round(sum(m.closed for m in rows) / seen, 3)
        return out

    def learn_usual(self, block_perclos: float | None) -> float:
        """After a block that did not end tired: move the usual level a little towards it."""
        if block_perclos is not None and block_perclos < TIRED_FLOOR:
            self.usual_perclos = round(0.8 * self.usual_perclos + 0.2 * block_perclos, 4)
        return self.usual_perclos

    def reset(self) -> None:
        self.minutes.clear()
        self._mouth_since, self._yawned = None, False
        self._closed_run, self._closed_last = 0, None
        self.last, self.last_kind, self.eyes_now = None, "", None
        self.last_face = self.started = self._last_t = None
        self._down_since, self._down_kind = None, ""


def where(s: Sample) -> str:
    if not s.face:
        return "gone"
    if abs(s.yaw) <= SCREEN_YAW and abs(s.pitch) <= SCREEN_PITCH:
        return "screen"
    # Vision's pitch sign differs between revisions; looking up for long is rare, so any big tilt with the face still
    # turned to the desk counts as looking down. Writing on paper must never count as drifting off.
    if abs(s.pitch) > DOWN_PITCH and abs(s.yaw) <= SCREEN_YAW * 1.5:
        return "down"
    return "away"


def openness(points: list[tuple[float, float]]) -> float | None:
    """Height / width of a contour (an eye or the lips); None for too few points."""
    if len(points) < 4:
        return None
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    width = max(xs) - min(xs)
    return (max(ys) - min(ys)) / width if width > 0 else None


def _quantile(values, q: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(q * len(ordered)))]


def describe(summary: dict) -> str:
    """One readable line for the export, e.g. 'at the screen 82 %, eyes closed 4 %, 1 yawn'."""
    if not summary:
        return ""
    parts = [f"at the screen {summary['screen']:.0%}"]
    if summary.get("down"):
        parts.append(f"looking down at notes {summary['down']:.0%}")
    if summary.get("away"):
        parts.append(f"away {summary['away']:.0%}")
    if summary.get("waiting"):
        parts.append(f"waiting for the tutor {summary['waiting']:.0%}")
    if summary.get("phone_min"):
        parts.append(f"on the phone {summary['phone_min']:g} min")
    if "perclos" in summary:
        parts.append(f"eyes closed {summary['perclos']:.0%}")
    if summary.get("yawns"):
        parts.append(f"{summary['yawns']} yawn" + ("s" if summary["yawns"] != 1 else ""))
    return ", ".join(parts)
