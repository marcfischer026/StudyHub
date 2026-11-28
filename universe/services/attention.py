"""Attention and fatigue from the camera, as numbers per minute. Never images.

The camera half (camera_attention.py) hands in one ``Sample`` every half second or so: is a
face there, where does it point, how open are the eyes and the mouth. This file turns those
into what the break timer and the Claude export can use:

* **Where you look:** at the screen, down (writing on paper, which is fine), away, or gone.
* **PERCLOS:** the share of time the eyes are at least about 80 % closed, over a minute. The
  most reliable camera sign of fatigue (Wierwille & Ellsworth 1994; Dinges et al. 1998).
  Normal blinks last 0.1–0.3 s and barely count; tired eyes stay shut longer.
* **Yawns:** the mouth wide open for two seconds or more.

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
YAWN_SECONDS = 2.0
WINDOW = 60.0  # seconds one minute row covers
USUAL_PERCLOS = 0.06  # until the student's own level is known
TIRED_FLOOR = 0.15  # PERCLOS above this is tired whatever the usual level
TIRED_FACTOR = 1.8  # or this many times the usual level
AWAY_SHARE = 0.4  # looking away or gone this much of the last minutes: focus drifts
GONE_BREAK = 5 * 60  # seconds without a face during a focus block: that was a break


@dataclass
class Sample:
    t: float  # monotonic seconds
    face: bool
    yaw: float = 0.0  # degrees, 0 = straight at the camera
    pitch: float = 0.0  # degrees, positive = head down
    eyes: float | None = None  # eye openness, height / width of the eye contour
    mouth: float | None = None  # mouth openness, height / width of the lips


@dataclass
class Minute:
    """One minute of samples, summed up."""

    start: float
    samples: int = 0
    screen: int = 0
    down: int = 0
    away: int = 0
    gone: int = 0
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
    _mouth_since: float | None = None
    _yawned: bool = False
    last_face: float | None = None
    started: float | None = None

    # --- input ------------------------------------------------------------------

    def add(self, s: Sample) -> None:
        if self.started is None:
            self.started = s.t
        if s.face:
            self.last_face = s.t
        minute = self._minute(s.t)
        minute.samples += 1
        setattr(minute, where(s), getattr(minute, where(s)) + 1)
        if s.face and s.eyes is not None and abs(s.yaw) < SCREEN_YAW * 1.5:
            self._open_window.append(s.eyes)
            self.open_level = _quantile(self._open_window, 0.8)
            minute.eyes_seen += 1
            if self.open_level and s.eyes < self.open_level * CLOSED:
                minute.closed += 1
        self._watch_mouth(s, minute)

    def _minute(self, t: float) -> Minute:
        if not self.minutes or t - self.minutes[-1].start >= WINDOW:
            self.minutes.append(Minute(start=t))
        return self.minutes[-1]

    def _watch_mouth(self, s: Sample, minute: Minute) -> None:
        wide = s.face and s.mouth is not None and s.mouth > YAWN_MOUTH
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

    def perclos(self, now: float, seconds: float = 3 * 60) -> float | None:
        rows = [m for m in self.recent(now, seconds) if m.eyes_seen]
        closed, seen = sum(m.closed for m in rows), sum(m.eyes_seen for m in rows)
        return closed / seen if seen >= 20 else None

    def fatigued(self, now: float) -> bool:
        """Eyes closing for longer than usual, or yawning again and again."""
        value = self.perclos(now)
        if value is not None and value > max(TIRED_FLOOR, self.usual_perclos * TIRED_FACTOR):
            return True
        return sum(m.yawns for m in self.recent(now, 5 * 60)) >= 3

    def drifting(self, now: float) -> bool:
        """Looking away or gone for a large share of the last five minutes (looking down is writing, not drifting)."""
        rows = self.recent(now, 5 * 60)
        samples = sum(m.samples for m in rows)
        if samples < 120:  # about a minute of readings
            return False
        return sum(m.away + m.gone for m in rows) / samples > AWAY_SHARE

    def gone_for(self, now: float) -> float:
        """Seconds since a face was last seen (0 while one is there)."""
        if self.last_face is None:
            return now - self.started if self.started is not None else 0.0
        return max(0.0, now - self.last_face)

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
            "yawns": sum(m.yawns for m in rows),
        }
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
        self.last_face = self.started = None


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
        parts.append(f"looking down (notes) {summary['down']:.0%}")
    if summary.get("away"):
        parts.append(f"away {summary['away']:.0%}")
    if "perclos" in summary:
        parts.append(f"eyes closed {summary['perclos']:.0%}")
    if summary.get("yawns"):
        parts.append(f"{summary['yawns']} yawn" + ("s" if summary["yawns"] != 1 else ""))
    return ", ".join(parts)
