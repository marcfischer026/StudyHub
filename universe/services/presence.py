"""Real learning time (A1): one status per minute, also while the student learns with Claude.

Claude sees no clock between two messages: a long pause before an answer looked like learning.
The Mac app (when the student switched it on; off by default) writes one line per minute with
what it saw, never an image:

* ``active_screen``: at the screen, or typing and clicking;
* ``active_paper``: the head down at the desk, writing on paper (that is learning: the student
  takes notes on paper);
* ``away``: no face, or no input for long with no camera to tell;
* ``distracted``: a distracting app in front (messengers, games), or the phone in the camera.

Without the camera, a quiet minute (no key, no mouse) cannot tell paper from absence: up to
QUIET_GRACE minutes in a row count as active, after that as away.

Learning time is the active minutes between a question (``asked``) and its answer (``attempt``).
When the student was away for long before answering, the tutor starts with a short recap.

Stored in ``<data root>/presence/<day>.jsonl``: global, the student is one person in all subjects.
Pure logic plus file reads; the app's watcher (ui/presence_watch.py) feeds it.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

from ..config import data_root

STATUSES = ("active_screen", "active_paper", "away", "distracted", "quiet")
ACTIVE = ("active_screen", "active_paper")
QUIET_GRACE = 10  # quiet minutes in a row (no input, no camera) still counted as active
IDLE_ACTIVE = 60.0  # seconds: input within the minute means at the screen
DISTRACTED_SECONDS = 20.0  # seconds of a distracting app in a minute
PHONE_SECONDS = 10.0
RECAP_MINUTES = 10  # away at least this long before an answer: start with a short recap
LOOKBACK = timedelta(hours=3)  # a gap older than this is a new day's start, not an interruption


def folder() -> Path:
    return data_root() / "presence"


def _minute(at: datetime) -> datetime:
    return at.replace(second=0, microsecond=0)


def classify(camera: dict | None = None, app_seconds: dict | None = None, idle: float | None = None) -> str:
    """One minute's status.

    ``camera``: shares of the minute's readings as ``AttentionMeter.shares`` gives them (screen, down,
    phone, away), plus ``phone_seconds``; None when the camera is off. ``app_seconds``: seconds per kind of
    front app (learning, distracting, other). ``idle``: seconds since the last key or mouse input.
    """
    apps = app_seconds or {}
    if float(apps.get("distracting", 0)) >= DISTRACTED_SECONDS:
        return "distracted"
    if camera and camera.get("samples"):
        if float(camera.get("phone_seconds", 0)) >= PHONE_SECONDS or camera.get("phone", 0) >= 0.3:
            return "distracted"
        screen, down, away = (float(camera.get(k, 0)) for k in ("screen", "down", "away"))
        if idle is not None and idle < IDLE_ACTIVE and screen >= away:
            return "active_screen"
        best = max((screen, "active_screen"), (down, "active_paper"), (away, "away"))
        return best[1]
    if idle is not None and idle < IDLE_ACTIVE:
        return "active_screen"
    return "quiet"


def record(status: str, at: datetime | None = None, source: str = "") -> None:
    if status not in STATUSES:
        raise ValueError(f"status is one of {', '.join(STATUSES)}")
    at = _minute(at or datetime.now())
    path = folder() / f"{at:%Y-%m-%d}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    line = {"m": at.isoformat(timespec="minutes"), "s": status}
    if source:
        line["src"] = source
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(line) + "\n")


def minutes(start: datetime, end: datetime) -> dict[datetime, str]:
    """Minute → status between start and end (inclusive of the start minute). Later lines win."""
    found: dict[datetime, str] = {}
    day = start.date()
    while day <= end.date():
        path = folder() / f"{day:%Y-%m-%d}.jsonl"
        if path.exists():
            for raw in path.read_text(encoding="utf-8").splitlines():
                try:
                    row = json.loads(raw)
                    at = datetime.fromisoformat(row["m"])
                except (ValueError, KeyError, TypeError):
                    continue
                if _minute(start) <= at <= end and row.get("s") in STATUSES:
                    found[at] = row["s"]
        day += timedelta(days=1)
    return found


def _effective(rows: dict[datetime, str]) -> dict[datetime, str]:
    """Quiet minutes become active, or away after QUIET_GRACE of them in a row."""
    out, run, last = {}, 0, None
    for at in sorted(rows):
        status = rows[at]
        if status == "quiet":
            run = run + 1 if last is not None and at - last <= timedelta(minutes=1) and rows.get(last) == "quiet" else 1
            status = "active_screen" if run <= QUIET_GRACE else "away"
        else:
            run = 0
        out[at], last = status, at
    return out


def span(start: datetime, end: datetime) -> dict | None:
    """Active, away and distracted seconds between two moments; None when nothing was recorded."""
    rows = _effective(minutes(start - timedelta(minutes=QUIET_GRACE), end))  # a quiet run may have begun before
    rows = {at: s for at, s in rows.items() if at >= _minute(start)}
    if not rows:
        return None
    count = {k: 0 for k in ("active", "paper", "away", "distracted")}
    for status in rows.values():
        if status in ACTIVE:
            count["active"] += 1
            count["paper"] += status == "active_paper"
        else:
            count[status] += 1
    total = max(0.0, (end - start).total_seconds())
    return {
        "active_s": int(min(count["active"] * 60, total)),  # the first and last minute are partial
        "paper_s": count["paper"] * 60,
        "away_s": count["away"] * 60,
        "distracted_s": count["distracted"] * 60,
        "minutes": len(rows),
    }


def _when(value) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value)).replace(tzinfo=None)
    except (TypeError, ValueError):
        return None


def last_contact(events, now: datetime) -> datetime | None:
    """When the tutor last asked or the student last answered, within LOOKBACK."""
    for event in reversed(list(events)):
        if event.get("type") in ("asked", "attempt") and (at := _when(event.get("at"))) and now - at <= LOOKBACK:
            return at
    return None


def gap_note(events, now: datetime | None = None) -> str:
    """'The student was away 14 min …' when that is so since the last question or answer, else ''."""
    now = now or datetime.now()
    since = last_contact(events, now)
    if since is None:
        return ""
    found = span(since, now)
    if not found:
        return ""
    off = (found["away_s"] + found["distracted_s"]) // 60
    if off < RECAP_MINUTES:
        return ""
    what = "away" if found["away_s"] >= found["distracted_s"] else "in other apps"
    return (f"The student was {what} for {off} min since the last question (the app's presence log). "
            "Start with a short recap of the last point (two sentences or one quick question), then go on.")


def learning_seconds(events, since: datetime | None = None) -> tuple[int, int]:
    """(active seconds measured, answers measured) over attempts that carry ``active_s``."""
    total = counted = 0
    for event in events:
        if event.get("type") != "attempt" or "active_s" not in event:
            continue
        if since is not None and ((at := _when(event.get("at"))) is None or at < since):
            continue
        total += int(event.get("active_s") or 0)
        counted += 1
    return total, counted


def answer_fields(events, objective: str, now: datetime | None = None) -> dict:
    """``active_s`` and ``away_s`` for an answer now: from its question (or the last contact) to now."""
    now = now or datetime.now()
    start = None
    for event in reversed(list(events)):
        if event.get("type") == "attempt":
            break
        if event.get("type") == "asked" and event.get("o") == objective:
            start = _when(event.get("at"))
            break
    start = start or last_contact(events, now)
    if start is None:
        return {}
    found = span(start, now)
    if not found:
        return {}
    return {"active_s": found["active_s"], "away_s": found["away_s"] + found["distracted_s"]}
