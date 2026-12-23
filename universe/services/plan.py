"""The study plan of a subject: topics in an order that builds up, per lecturer, with a status
that follows from the answers. No clock-time schedule.

Stored in ``study/plan.json`` only when something is set by hand (order, a status override, a
log line, a Dauerbrenner); otherwise it is derived from the data each time, so reading never
writes. The old workaround, a topic ``t_lernplan`` with a guide, is read as ``legacy`` until
the plan is saved once; it is no exam topic and is left out of the plan and of the statistics.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from pathlib import Path

from ..storage import read_json, write_json
from . import practice

FILE = "plan.json"
META_TOPICS = practice.META_TOPICS
DONE_RECALL = 0.8
DONE_CLEAN = 2  # right answers without help
STATUSES = {"done": "✅", "started": "🟡", "open": "⬜", "skip": "⏭"}
LOG_KEEP = 30


def path(subject) -> Path:
    return Path(subject.study_dir) / FILE


def stored(subject) -> dict:
    raw = read_json(path(subject))
    data = raw if isinstance(raw, dict) else {}
    return {
        "order": [str(x) for x in data.get("order") or []],
        "overrides": dict(data.get("overrides") or {}),
        "log": list(data.get("log") or []),
        "dauerbrenner": list(data.get("dauerbrenner") or []),
        "skip_objectives": {str(k): v for k, v in (data.get("skip_objectives") or {}).items() if isinstance(v, dict)},
        "saved": bool(raw),
    }


def legacy_guide(knowledge) -> str:
    guides = practice._part(knowledge, "guides")
    for key in META_TOPICS:
        guide = guides.get(key) or {}
        if guide.get("md"):
            return str(guide["md"])
    return ""


def _lecturers(view) -> dict[str, tuple[int, str]]:
    """Lecture uid → (its position, the group it belongs to): the lecturer's name, or the
    lecture itself when no lecturer is set."""
    names = {p.ref: p.profile.name for p in getattr(view, "professors", ()) or ()}
    return {lv.uid: (lv.number, names.get(lv.professor_ref) or f"{lv.ref} {lv.name}".strip()) for lv in getattr(view, "lectures", ()) or ()}


def _clean_right(knowledge, events) -> dict[str, set]:
    """Per objective, the days with a right answer given without help."""
    days: dict[str, set] = defaultdict(set)
    for answer in practice._answers(knowledge, events):
        if answer.correct and answer.assisted == "none" and not answer.stale and answer.objective:
            days[answer.objective].add(answer.at)
    return days


def objective_status(card, clean: int, now: datetime) -> str:
    if card is None or not card.attempts:
        return "open"
    if clean >= DONE_CLEAN and practice.recall_of(card, now) >= DONE_RECALL:
        return "done"
    return "started"


def _mock(answer) -> bool:
    return "mock" in (answer.mode or "")


def dauerbrenner(knowledge, events, manual: list | None = None, skipped=()) -> list[dict]:
    """Objectives that keep going wrong: wrong on two or more days, or wrong in a mock exam; out
    again after right answers without help on two later days. Plus what was added by hand."""
    wrong: dict[str, set] = defaultdict(set)
    clean_after: dict[str, set] = defaultdict(set)
    in_mock: set[str] = set()
    for answer in practice._answers(knowledge, events):
        if answer.stale or not answer.objective:
            continue
        if not answer.correct:
            wrong[answer.objective].add(answer.at.date())
            clean_after[answer.objective].clear()
            if _mock(answer):
                in_mock.add(answer.objective)
        elif answer.assisted == "none":
            clean_after[answer.objective].add(answer.at.date())
    objectives = practice._active_objectives(knowledge)
    out = [
        {"id": key, "text": practice._short(objectives[key].get("statement"), 120), "auto": True, "wrong_days": len(days), "mock": key in in_mock}
        for key, days in wrong.items()
        if key in objectives and key not in skipped and (len(days) >= 2 or key in in_mock) and len(clean_after[key]) < 2
    ]
    out.sort(key=lambda d: (-d["wrong_days"], d["id"]))
    return out + [dict(item, auto=False) for item in manual or []]


def build(subject, view, knowledge, events, now: datetime | None = None) -> dict:
    """The plan as it stands: per topic its lecturer, status (auto or set) and objectives."""
    now = now or datetime.now()
    data = stored(subject)
    cards = practice.replay(knowledge, events)
    clean = _clean_right(knowledge, events)
    lecturers = _lecturers(view)
    objectives = practice._active_objectives(knowledge)
    by_topic: dict[str, list[str]] = defaultdict(list)
    for key, o in objectives.items():
        by_topic[o.get("topic") or ""].append(key)
    topics = {k: t for k, t in practice._part(knowledge, "topics").items() if not t.get("retired") and k not in META_TOPICS}

    def first_lecture(topic: dict) -> tuple[int, str]:
        found = [lecturers[u] for u in topic.get("lectures") or [] if u in lecturers]
        return min(found) if found else (10_000, "")

    default = sorted(topics, key=lambda k: (first_lecture(topics[k])[0], -practice._importance(topics[k]), k))
    order = [k for k in data["order"] if k in topics] + [k for k in default if k not in data["order"]]
    rows = []
    for key in order:
        topic = topics[key]
        own = sorted(by_topic.get(key, []))
        states = {o: "skip" if o in data["skip_objectives"] else objective_status(cards.get(o), len(clean.get(o, ())), now) for o in own}
        if own and all(s in ("done", "skip") for s in states.values()) and any(s == "done" for s in states.values()):
            auto = "done"
        elif any(s in ("done", "started") for s in states.values()):
            auto = "started"
        else:
            auto = "open"
        override = data["overrides"].get(key)
        rows.append({
            "id": key, "title": topic.get("title") or key, "importance": practice._importance(topic),
            "lecturer": first_lecture(topic)[1], "status": override if override in STATUSES else auto,
            "auto": override not in STATUSES, "objectives": states,
        })
    legacy = "" if data["saved"] else legacy_guide(knowledge)
    from . import didactics

    skipped = skipped_objectives(subject, knowledge)
    return {
        "rows": rows, "log": data["log"][-LOG_KEEP:], "dauerbrenner": dauerbrenner(knowledge, events, data["dauerbrenner"], skipped),
        "terms": didactics.dauerbrenner_terms(subject, knowledge, events), "skips": data["skip_objectives"], "legacy": legacy,
    }


def skipped_objectives(subject, knowledge) -> set[str]:
    """Objectives the student called not relevant, alone or with their topic."""
    data = stored(subject)
    topics = {k for k, v in data["overrides"].items() if v == "skip"}
    return {k for k, o in practice._active_objectives(knowledge).items() if k in data["skip_objectives"] or o.get("topic") in topics}


def skip(subject, knowledge, key: str, reason: str = "the student", now: datetime | None = None) -> str:
    """Not relevant, says the student: an objective or a whole topic. Never suggested again, still shown."""
    now = now or datetime.now()
    data = stored(subject)
    topics = practice._part(knowledge, "topics")
    if key in practice._active_objectives(knowledge):
        data["skip_objectives"][key] = {"reason": reason.strip() or "the student", "by": "student", "day": now.date().isoformat()}
    elif key in topics and key not in META_TOPICS:
        data["overrides"][key] = "skip"
    else:
        raise ValueError(f"No objective or topic {key}")
    data.pop("saved", None)
    write_json(path(subject), data)
    return f"{key} skipped ({reason or 'the student'})."


def render(plan: dict, detail: bool = False, max_chars: int = 6_000) -> str:
    """One line per topic, grouped by lecturer; ``detail`` adds each objective's status."""
    lines, lecturer = [], None
    counts = defaultdict(int)
    for row in plan["rows"]:
        counts[row["status"]] += 1
        if row["lecturer"] != lecturer:
            lecturer = row["lecturer"]
            lines.append(f"### {lecturer or 'No lecture assigned'}")
        mark = STATUSES[row["status"]] + ("" if row["auto"] else " (set by hand)")
        done = sum(s == "done" for s in row["objectives"].values())
        lines.append(f"{mark} {row['id']} {practice._short(row['title'], 70)} (importance {row['importance']}, {done}/{len(row['objectives'])} objectives done)")
        skipped = [o for o, s in row["objectives"].items() if s == "skip"]
        if detail:
            lines += [f"  {STATUSES[s]} {o}" + (f" (skipped: {plan['skips'][o].get('reason')})" if o in plan.get("skips", {}) else "") for o, s in row["objectives"].items()]
        elif skipped:
            lines.append(f"  {STATUSES['skip']} skipped by the student: {', '.join(skipped)}")
    head = "Plan: " + ", ".join(f"{n} {STATUSES[s]}" for s, n in counts.items()) + f". {STATUSES['done']} = recall ≥ {DONE_RECALL:.0%} and {DONE_CLEAN} right answers without help."
    text = head + "\n" + "\n".join(lines)
    if plan["dauerbrenner"]:
        text += "\nDauerbrenner (keep mixing these in):\n" + "\n".join(
            f"- {d['id']}: {d['text']}" + ((" (wrong in a mock exam)" if d.get("mock") and d["wrong_days"] < 2 else f" (wrong on {d['wrong_days']} days)") if d.get("auto") else " (added by hand)")
            for d in plan["dauerbrenner"]
        )
    if plan.get("terms"):
        text += "\nTerms mixed up on several days: " + "; ".join(f"{t['term']} ({t['id']})" for t in plan["terms"][:10])
    if plan["log"]:
        text += "\nLog: " + " | ".join(f"{entry.get('day')}: {entry.get('text')}" for entry in plan["log"][-5:])
    if plan["legacy"]:
        text += (
            "\nOld plan guide (t_lernplan), not migrated yet: move its rules for asking into the profile "
            "(profile_update, proposed_by claude), then call plan_update once to save the plan.\n" + practice._short(plan["legacy"], 1500)
        )
    if len(text) > max_chars:
        text = text[: max_chars - 40].rsplit("\n", 1)[0] + "\n(plan cut short: plan_get shows all)"
    return text


def update(subject, knowledge, order: list | None = None, status: dict | None = None, log: str = "",
           add_dauerbrenner: list | None = None, remove_dauerbrenner: list | None = None, unskip: list | None = None,
           now: datetime | None = None) -> str:
    """Hand-set parts of the plan. ``status`` maps a topic to done/started/open/skip, or auto to drop the override."""
    now = now or datetime.now()
    data = stored(subject)
    topics = {k for k, t in practice._part(knowledge, "topics").items() if not t.get("retired") and k not in META_TOPICS}
    objectives = practice._active_objectives(knowledge)
    changed = []
    if order:
        unknown = [k for k in order if k not in topics]
        if unknown:
            raise ValueError(f"Unknown topics: {', '.join(map(str, unknown))}")
        data["order"] = list(dict.fromkeys(order))
        changed.append("order")
    for key, value in (status or {}).items():
        if key not in topics:
            raise ValueError(f"Unknown topic {key}")
        if value == "auto":
            data["overrides"].pop(key, None)
        elif value in STATUSES:
            data["overrides"][key] = value
        else:
            raise ValueError(f"status is one of {', '.join(STATUSES)} or auto")
        changed.append(f"{key} {value}")
    if log.strip():
        data["log"] = (data["log"] + [{"day": now.date().isoformat(), "text": log.strip()}])[-LOG_KEEP:]
        changed.append("log")
    for item in add_dauerbrenner or []:
        key = str(item).strip()
        if key and all(d.get("id") != key for d in data["dauerbrenner"]):
            data["dauerbrenner"].append({"id": key, "text": practice._short(objectives.get(key, {}).get("statement"), 120) or key, "added": now.date().isoformat()})
            changed.append(f"+{key}")
    if remove_dauerbrenner:
        gone = {str(x) for x in remove_dauerbrenner}
        data["dauerbrenner"] = [d for d in data["dauerbrenner"] if d.get("id") not in gone]
        changed.append("-" + ",".join(sorted(gone)))
    for key in unskip or []:
        if data["skip_objectives"].pop(str(key), None) is not None:
            changed.append(f"{key} back in")
    data.pop("saved", None)
    write_json(path(subject), data)
    return "Plan saved" + (f": {', '.join(changed)}." if changed else " (the old t_lernplan guide is no longer shown).")
