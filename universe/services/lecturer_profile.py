"""The lecturer's rules, per lecturer (F1): how definitions are graded, how strict terms are,
notation, how a solution is written up, rounding, question types, aids and emphasis.

Per lecturer, not per subject: one subject can have two lecturers with different rules. Each
value carries the id that says so (R22@7520, EX15.p1). Claude derives values from the material
as proposals; the student confirms or corrects them. A field without a value is unknown, and
the tutor asks once. What the lecturer demands wins over the student's own taste in grading;
the student's profile still decides how things are explained.

Stored in ``study/lecturer_profiles.json``, keyed by the professor's id, or ``subject`` when the
subject has no lecturer set.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from ..storage import read_json, write_json

FILE = "lecturer_profiles.json"
SUBJECT_KEY = "subject"
FIELDS: dict[str, str] = {
    "definitions": "verbatim | meaning | not_tested",
    "terms_strictness": "strict | normal",
    "notation": "writing rules, LaTeX macros (e.g. matrices underlined: \\underline{A})",
    "solution_style": "how a model solution is built (one step per line, name the rule, answer sentence)",
    "rounding": "e.g. 2 decimals; small rounding errors cost nothing",
    "units": "how units are expected",
    "question_types": "calculation, understanding, case, definition, label a diagram …",
    "aids": "calculator, cheat sheet, open book",
    "emphasis": "what the lecturer stresses or rules out, with the transcript id",
}
CHOICES = {"definitions": ("verbatim", "meaning", "not_tested"), "terms_strictness": ("strict", "normal")}
EFFECTS = {
    ("definitions", "verbatim"): "Demand the definition's exact wording.",
    ("definitions", "meaning"): "For definitions the meaning counts, not the wording.",
    ("definitions", "not_tested"): "Definitions are not tested: never ask for one.",
    ("terms_strictness", "strict"): "Exact slide terms cost points: demand them.",
}


def path(subject) -> Path:
    return Path(subject.study_dir) / FILE


def _read(subject) -> dict:
    raw = read_json(path(subject))
    return {k: v for k, v in raw.items() if isinstance(v, dict)} if isinstance(raw, dict) else {}


def lecturers(view) -> dict[str, str]:
    """Key → name of each lecturer of the subject; ``subject`` when none is set for a lecture."""
    names = {p.ref: p.profile for p in getattr(view, "professors", ()) or ()}
    found: dict[str, str] = {}
    for lecture in getattr(view, "lectures", ()) or ():
        profile = names.get(lecture.professor_ref)
        if profile is not None:
            found[profile.id] = profile.name
        else:
            found.setdefault(SUBJECT_KEY, "the lecturer (none set in the app)")
    return found or {SUBJECT_KEY: "the lecturer (none set in the app)"}


def resolve(view, lecturer: str) -> str:
    """A professor's name, PR ref or id; empty or ``subject`` for the subject's own."""
    wanted = (lecturer or "").strip()
    if not wanted or wanted == SUBJECT_KEY:
        return SUBJECT_KEY
    for professor in getattr(view, "professors", ()) or ():
        if wanted in (professor.ref, professor.profile.id) or wanted.casefold() in professor.profile.name.casefold():
            return professor.profile.id
    raise ValueError(f'No lecturer "{lecturer}". Lecturers: {", ".join(lecturers(view).values())}')


def of_lecture(view, lecture_uid: str) -> str:
    names = {p.ref: p.profile.id for p in getattr(view, "professors", ()) or ()}
    lecture = next((lv for lv in getattr(view, "lectures", ()) or () if lv.uid == lecture_uid), None)
    return names.get(lecture.professor_ref, SUBJECT_KEY) if lecture else SUBJECT_KEY


def update(subject, view, lecturer: str, values: dict, evidence: str = "", proposed_by: str = "student",
           confirm: list | None = None, reject: list | None = None, now: datetime | None = None) -> str:
    now = now or datetime.now()
    key = resolve(view, lecturer)
    data = _read(subject)
    entry = data.setdefault(key, {"name": lecturers(view).get(key, key), "fields": {}})
    fields = entry.setdefault("fields", {})
    done = []
    for name, value in (values or {}).items():
        if name not in FIELDS:
            raise ValueError(f"field is one of {', '.join(FIELDS)}")
        if value is None:
            fields.pop(name, None)
            done.append(f"{name} removed")
            continue
        if name in CHOICES and value not in CHOICES[name]:
            raise ValueError(f"{name} is one of {', '.join(CHOICES[name])}")
        if proposed_by == "claude" and not evidence.strip():
            raise ValueError("A value derived from the material needs the id that says so (evidence), e.g. R22@7520. Without one it stays unknown: ask the student.")
        old = fields.get(name)
        if proposed_by == "claude" and old and old.get("status") == "confirmed":
            continue  # the student's word stands
        fields[name] = {"value": value, "evidence": evidence.strip(), "status": "confirmed" if proposed_by == "student" else "proposed",
                        "at": now.isoformat(timespec="seconds")}
        done.append(f"{name} {'set' if proposed_by == 'student' else 'proposed'}")
    for name in confirm or []:
        if name in fields:
            fields[name]["status"] = "confirmed"
            done.append(f"{name} confirmed")
    for name in reject or []:
        if fields.pop(name, None) is not None:
            done.append(f"{name} rejected")
    write_json(path(subject), data)
    return f"{entry['name']}: " + (", ".join(done) or "nothing changed") + "."


def _shown(value) -> str:
    return "; ".join(map(str, value)) if isinstance(value, list) else str(value)


def render(subject, view, max_chars: int = 3_000) -> str:
    data = _read(subject)
    blocks = []
    for key, name in lecturers(view).items():
        fields = data.get(key, {}).get("fields", {})
        lines = [f"{name}:"]
        for field, fact in fields.items():
            mark = "" if fact["status"] == "confirmed" else f" (proposed from {fact['evidence']}: confirm with the student once)"
            lines.append(f"- {field}: {_shown(fact['value'])}" + (f" [{fact['evidence']}]" if fact["status"] == "confirmed" and fact.get("evidence") else "") + mark)
            if effect := EFFECTS.get((field, str(fact["value"]))):
                lines.append(f"  → {effect}")
        if "notation" in fields:
            lines.append("  → Write in this notation from the first message on: what the student learns must look like the exam.")
        if "question_types" in fields:
            lines.append("  → Ask these types, in the style of this lecturer's own exams (style_of), not another lecturer's.")
        unknown = [f for f in ("definitions", "notation", "solution_style", "question_types") if f not in fields]
        if unknown:
            lines.append(f"  Unknown: {', '.join(unknown)}. Ask once when it matters, or propose from the material with lecturer_profile_update.")
        blocks.append("\n".join(lines))
    text = "In grading, the lecturer's rules beat the student's own taste; the student's profile decides how you explain.\n" + "\n".join(blocks)
    return text if len(text) <= max_chars else text[: max_chars - 30].rsplit("\n", 1)[0] + "\n(cut short)"


def definitions_rule(subject, view, lecture_uid: str) -> str:
    fact = _read(subject).get(of_lecture(view, lecture_uid), {}).get("fields", {}).get("definitions")
    return f"definitions {fact['value']}" if fact and fact["status"] == "confirmed" else ""


LOCAL_FIELDS = ("definitions", "terms_strictness", "notation", "rounding", "units", "solution_style")


def confirmed_rules(subject) -> list[str]:
    """The confirmed rules of every lecturer of the subject, one line each, for the local AI (R3).
    Needs no subject view: the local tutor answers in a second and must not load the whole subject."""
    lines = []
    for entry in _read(subject).values():
        fields = entry.get("fields") or {}
        for name in LOCAL_FIELDS:
            fact = fields.get(name)
            if not fact or fact.get("status") != "confirmed":
                continue
            effect = EFFECTS.get((name, str(fact.get("value"))), "")
            lines.append(f"{entry.get('name', 'Lecturer')}: {name} = {_shown(fact.get('value'))}" + (f" ({effect})" if effect else ""))
    return lines
