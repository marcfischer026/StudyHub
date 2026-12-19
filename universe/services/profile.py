"""The student's learning profile: how the tutor should teach, ask and grade.

Layers, the more specific one wins: neutral defaults → global (``<data root>/profile.json``)
→ per subject (``Subjects/<name>/study/profile.json``) → the session (passed in, never stored).
The lecturer's rules (notation, how strictly definitions are graded) come later as their own
layer between global and subject; what they demand overrides personal taste in grading only.

A change the student asks for applies at once. A change Claude infers from what it sees is a
proposal: it shows in every brief until the student confirms or rejects it.
"""

from __future__ import annotations

import copy
import json
import uuid
from datetime import datetime
from pathlib import Path

from ..config import data_root
from ..storage import read_json, write_json

FILE = "profile.json"
SCOPES = ("global", "subject")

# Neutral for a new user: they learn from signals and confirmed proposals, nothing personal.
DEFAULTS: dict = {
    "language": "de",
    "terms": {"accept_en": True, "require_slide_terms": True, "always_name_terms_in_feedback": True},
    "sources": {"only_universe_material": True, "label_own_additions": "von mir"},
    "flow": {
        "one_question_per_message": True,
        "block_start_retrieval_questions": 1,
        "break_hint_minutes": [30, 40],
        "break_hint_style": "eine Zeile",
        "session_end": "student_decides",
        "order": "aufeinander aufbauend, Grundlagen zuerst",
    },
    "input": {"density": "normal", "basics_first": True, "tables_over_prose": True, "explain_every_term_and_abbreviation": True},
    "math": {"formulas": "latex", "no_unicode_superscripts": True, "no_ascii_art": True, "worked_example_first": True},
    "grading": {"hint_before_solution": True, "formalities": "lenient", "equivalent_wording": "accept", "ask_for_missing_parts": True},
    "edits": {"on_change_request": "genau die letzte Nachricht umgebaut neu senden, keine neue Gesamtübersicht"},
    "storage": {"only_in_universe": True},
}


def global_path() -> Path:
    return data_root() / FILE


def subject_path(subject) -> Path:
    return Path(subject.study_dir) / FILE


def _read(path: Path) -> dict:
    raw = read_json(path)
    data = raw if isinstance(raw, dict) else {}
    return {"values": data.get("values") if isinstance(data.get("values"), dict) else {}, "proposals": list(data.get("proposals") or []), "history": list(data.get("history") or [])}


def _path(scope: str, subject) -> Path:
    if scope not in SCOPES:
        raise ValueError(f"scope is one of {', '.join(SCOPES)}")
    if scope == "subject":
        if subject is None:
            raise ValueError("scope subject needs a subject")
        return subject_path(subject)
    return global_path()


def expand(patch: dict) -> dict:
    """``{"math.formulas": "latex"}`` and ``{"math": {"formulas": "latex"}}`` mean the same."""
    out: dict = {}
    for key, value in patch.items():
        parts = [p for p in str(key).split(".") if p]
        if not parts:
            continue
        node = out
        for part in parts[:-1]:
            node = node.setdefault(part, {})
            if not isinstance(node, dict):
                raise ValueError(f"{key}: {part} is a value, not a group")
        node[parts[-1]] = expand(value) if isinstance(value, dict) else value
    return out


def merge(base: dict, over: dict) -> dict:
    """Deep merge; ``None`` in ``over`` removes the key (back to the layer below)."""
    out = copy.deepcopy(base)
    for key, value in over.items():
        if value is None:
            out.pop(key, None)
        elif isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def merged(subject=None, session: dict | None = None) -> dict:
    values = merge(DEFAULTS, _read(global_path())["values"])
    if subject is not None:
        values = merge(values, _read(subject_path(subject))["values"])
    return merge(values, expand(session or {}))


def proposals(subject=None) -> list[dict]:
    out = [dict(p, scope="global") for p in _read(global_path())["proposals"]]
    if subject is not None:
        out += [dict(p, scope="subject") for p in _read(subject_path(subject))["proposals"]]
    return out


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def update(scope: str, patch: dict, reason: str = "", proposed_by: str = "student", subject=None) -> str:
    """The student's change applies now; Claude's becomes a proposal to confirm."""
    if not isinstance(patch, dict) or not patch:
        raise ValueError("patch is an object with the values to change, e.g. {\"math.formulas\": \"latex\"}")
    path = _path(scope, subject)
    data = _read(path)
    change = expand(patch)
    if proposed_by == "claude":
        proposal = {"id": f"p_{uuid.uuid4().hex[:8]}", "patch": change, "reason": reason.strip(), "at": _now()}
        data["proposals"].append(proposal)
        write_json(path, data)
        return f"Proposal {proposal['id']} saved. Ask the student once; on yes call profile_update with confirm \"{proposal['id']}\"."
    data["values"] = merge(data["values"], change)
    data["history"].append({"at": _now(), "patch": change, "reason": reason.strip(), "by": proposed_by or "student"})
    write_json(path, data)
    return f"Saved to the {scope} profile: {json.dumps(change, ensure_ascii=False)}"


def decide(proposal_id: str, accept: bool, subject=None) -> str:
    for scope in SCOPES:
        if scope == "subject" and subject is None:
            continue
        path = _path(scope, subject)
        data = _read(path)
        found = next((p for p in data["proposals"] if p.get("id") == proposal_id), None)
        if found is None:
            continue
        data["proposals"] = [p for p in data["proposals"] if p.get("id") != proposal_id]
        if accept:
            data["values"] = merge(data["values"], found.get("patch") or {})
            data["history"].append({"at": _now(), "patch": found.get("patch"), "reason": found.get("reason", ""), "by": "claude, confirmed"})
        write_json(path, data)
        return f"{'Confirmed' if accept else 'Rejected'}: {json.dumps(found.get('patch'), ensure_ascii=False)} ({scope} profile)."
    raise ValueError(f"No open proposal {proposal_id}.")


def render(subject=None, session: dict | None = None) -> str:
    """The merged profile for a brief: compact, then the open proposals."""
    text = json.dumps(merged(subject, session), ensure_ascii=False, separators=(",", ":"))
    lines = [text]
    for p in proposals(subject):
        lines.append(f"Open proposal {p['id']} ({p['scope']}): {json.dumps(p.get('patch'), ensure_ascii=False)} because {p.get('reason') or '-'}. Ask the student once.")
    return "\n".join(lines)
