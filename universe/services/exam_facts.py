"""Exam facts with where they come from (D6), the lecturer's way of writing up a solution (D7)
and sources left out of exam practice, such as another lecturer's old exams (D5).

Stored in ``study/exam_facts.json``; the app's own exam settings (date, length, aids) stay where
they are and are shown first. A fact the student confirmed is never asked again.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from ..storage import read_json, write_json

FILE = "exam_facts.json"
STATUSES = ("confirmed_by_student", "from_material", "guessed")
# Keys Claude is pointed to; any other key is kept as well.
KNOWN = {
    "calculator": "Taschenrechner erlaubt?",
    "formula_sheet": "Formelsammlung erlaubt?",
    "cheat_sheet": "Spickzettel (how many pages)",
    "structure": "parts and points, e.g. Teil A Matrizen 30 P",
    "points": "total points",
    "rounding": "how to round",
    "definitions": "tested or not_tested",
    "solution_style": "how the lecturer wants a solution written up (a list of rules)",
    "excluded_sources": "sources that are no guide to this exam, e.g. another lecturer's old exam",
}


def path(subject) -> Path:
    return Path(subject.study_dir) / FILE


def stored(subject) -> dict[str, dict]:
    raw = read_json(path(subject))
    facts = (raw or {}).get("facts") if isinstance(raw, dict) else None
    return {str(k): v for k, v in (facts or {}).items() if isinstance(v, dict) and "value" in v}


def value(subject, key: str, default=None):
    fact = stored(subject).get(key)
    return fact["value"] if fact else default


def excluded_sources(subject) -> set[str]:
    """Document refs (EX14) or page ids (EX14.p3) left out of exam practice."""
    found = value(subject, "excluded_sources", []) or []
    return {str(x).strip() for x in (found if isinstance(found, list) else [found]) if str(x).strip()}


def is_excluded(ref: str, excluded: set[str]) -> bool:
    """``EX14.p3`` is out when ``EX14`` or ``EX14.p3`` is."""
    ref = str(ref or "")
    return bool(ref) and (ref in excluded or ref.split(".")[0] in excluded)


def update(subject, facts: dict, source: str = "", status: str = "confirmed_by_student", now: datetime | None = None) -> str:
    now = now or datetime.now()
    if status not in STATUSES:
        raise ValueError(f"status is one of {', '.join(STATUSES)}")
    if not isinstance(facts, dict) or not facts:
        raise ValueError('facts is an object, e.g. {"calculator": true}')
    data = stored(subject)
    for key, fact in facts.items():
        key = str(key).strip()
        if not key:
            continue
        if fact is None:
            data.pop(key, None)
            continue
        old = data.get(key)
        if old and old.get("status") == "confirmed_by_student" and status != "confirmed_by_student":
            continue  # what the student said is not overwritten by a guess
        data[key] = {"value": fact, "source": source.strip(), "status": status, "at": now.isoformat(timespec="seconds")}
    write_json(path(subject), {"facts": data})
    return "Saved: " + ", ".join(f"{k} = {data[k]['value']}" for k in facts if k in data) + ". Never ask for these again."


def _shown(fact) -> str:
    return "; ".join(map(str, fact)) if isinstance(fact, list) else str(fact)


def render(subject, view=None) -> str:
    """The facts for a brief, with what follows from them for teaching."""
    facts = stored(subject)
    lines = []
    exam = (getattr(view, "exam", None) or {}) if view is not None else {}
    app = [f"date {exam['date']}" if exam.get("date") else "", f"{exam['duration_min']} minutes" if exam.get("duration_min") else "",
           f"aids: {exam['aids']}" if exam.get("aids") else ""]
    if any(app):
        lines.append("From the app's exam settings (confirmed): " + "; ".join(a for a in app if a) + ".")
    for key, fact in facts.items():
        lines.append(f"- {key}: {_shown(fact['value'])} ({fact['status']}{', ' + fact['source'] if fact.get('source') else ''})")
    rules = []
    if str(value(subject, "definitions", "")).lower() in ("not_tested", "no", "false", "keine"):
        rules.append("Definitions are not tested in this exam: never ask for one; ask for understanding and calculation.")
    style = value(subject, "solution_style")
    if style:
        rules.append("Write up solutions the lecturer's way, and grade a breach as error_types struktur: " + _shown(style))
    excluded = excluded_sources(subject)
    if excluded:
        rules.append(f"No guide to this exam (another lecturer's or out of date): {', '.join(sorted(excluded))}. Do not train their style.")
    asked = ("structure",) if exam.get("aids") else ("calculator", "formula_sheet", "structure")  # the app's aids answer the rest
    missing = [k for k in asked if k not in facts]
    if missing and not exam.get("aids"):
        rules.append("Not known yet, ask once when it matters, then set_exam_facts: " + ", ".join(f"{k} ({KNOWN[k]})" for k in missing) + ".")
    elif missing:
        rules.append("Not known yet: " + ", ".join(missing) + ". Ask once only if it matters, then set_exam_facts.")
    rules.append("Never ask again for a fact listed above.")
    return "\n".join(lines + rules)
