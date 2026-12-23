"""A mock exam over MCP (I6): built like the real one, graded per task, with a history.

``mock_exam`` picks unseen verified questions the way the app's own mock does (held-out ones
first, by the exam model's topic weights and type mix), leaves out sources that are no guide to
this exam (D5), and follows the structure in the exam facts (Teil A Matrizen …). The keys stay
in ``study/mock.json``; the student sees stems and points only.

``grade_mock`` runs in two steps so the keys never reach the chat before the answers are in:
first with the student's answers (transcribed from a photo, if so), which returns the keys and
points for Claude to grade against; then with the points, which writes one attempt per task,
closes the mock and adds it to ``study/mock_history.json`` with the forecast of the day.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from ..storage import read_json, write_json
from . import claude_export, exam_facts, practice
from . import plan as plans

POINTS_PER_MINUTE = 1.0  # when the exam says nothing: a point a minute, as most written exams


def _file(subject) -> Path:
    return Path(subject.study_dir) / "mock.json"


def _history_file(subject) -> Path:
    return Path(subject.study_dir) / "mock_history.json"


def current(subject) -> dict | None:
    raw = read_json(_file(subject))
    return raw if isinstance(raw, dict) and raw.get("tasks") and not raw.get("closed") else None


def history(subject) -> list[dict]:
    raw = read_json(_history_file(subject))
    return [h for h in (raw or {}).get("mocks", []) if isinstance(h, dict)] if isinstance(raw, dict) else []


def _from_excluded(question: dict, excluded: set[str]) -> bool:
    refs = [question.get("style_of") or ""] + [f"{s.get('doc', '')}.p{s.get('page', '')}" for s in question.get("sources") or [] if isinstance(s, dict)]
    refs += [str(s.get("id") or "") for s in question.get("sources") or [] if isinstance(s, dict)]
    return any(exam_facts.is_excluded(r, excluded) for r in refs if r)


def _key(question: dict) -> str:
    from .session_brief import _answer_key

    return _answer_key(question)


def build(subject, view, store, minutes: int | None = None, now: datetime | None = None) -> str:
    now = now or datetime.now()
    knowledge, events = store.knowledge(), store.events()
    cards = practice.replay(knowledge, events)
    exam = dict(view.exam or {})
    if minutes:
        exam["duration_min"] = int(minutes)
    skipped = plans.skipped_objectives(subject, knowledge)
    excluded = exam_facts.excluded_sources(subject)
    mock = practice.plan_mock(knowledge, cards, now, exam)
    tasks = [q for q in mock.questions if not _from_excluded(q, excluded) and practice._canon(q.get("objective", ""), practice._part(knowledge, "aliases")) not in skipped]
    duration = int(exam.get("duration_min") or mock.minutes or 60)
    total = int(exam_facts.value(subject, "points", 0) or round(duration * POINTS_PER_MINUTE))
    weight = [practice.MINUTES.get(q.get("type"), 3) for q in tasks]
    points = [max(1, round(total * w / sum(weight))) for w in weight] if tasks else []
    data = {
        "at": now.isoformat(timespec="seconds"), "minutes": duration,
        "tasks": [{"n": n, "q": q.get("id", ""), "objective": q.get("objective", ""), "stem": q.get("stem", ""), "type": q.get("type", ""),
                   "points": p, "key": _key(q)} for n, (q, p) in enumerate(zip(tasks, points), start=1)],
    }
    structure = exam_facts.value(subject, "structure")
    lines = [f"Mock exam, {duration} minutes, {sum(points)} points. Post it in one go, like the real paper; the student writes on paper "
             "and sends a photo or types the answers. No hints and no feedback until all answers are in."]
    if structure:
        lines.append(f"The real exam is built like this: {structure}. Order and group the tasks below that way"
                     + ("; write the parts it lacks as your own tasks, with points, and say they are yours." if len(tasks) < mock.wanted else "."))
    elif len(tasks) < mock.wanted:
        lines.append(f"Only {len(tasks)} unseen questions exist; write {mock.wanted - len(tasks)} more in the style of the past exams, with points, numbered on.")
    if excluded:
        lines.append(f"Not a guide to this exam, left out: {', '.join(sorted(excluded))}.")
    lines += [f"{t['n']}. ({t['points']} P, {t['objective']}) {t['stem']}" for t in data["tasks"]]
    for task, question in zip(data["tasks"], tasks):
        options = [o.get("text", "") for o in question.get("options") or [] if isinstance(o, dict)] if question.get("type") in ("mc", "tf") else []
        if options:
            lines.append(f"   Options {task['n']}: " + " | ".join(options))
    lines.append("When the answers are in: grade_mock with answers (it returns the keys), then grade_mock with points.")
    if not data["tasks"] and not structure:
        lines = ["No unseen questions are left for a mock. Write one in the style of the past exams (EX) and grade it with log_answer, or generate questions first."]
    else:
        write_json(_file(subject), data)
    past = history(subject)[-3:]
    if past:
        lines.append("Earlier mocks: " + "; ".join(f"{h['at'][:10]} {h['share']:.0%}" + (f" (forecast then {h['forecast']:.0%})" if h.get("forecast") is not None else "") for h in past))
    return "\n".join(lines)


def grade(subject, store, view, answers: list | None = None, points: list | None = None, extra_tasks: list | None = None,
          now: datetime | None = None) -> str:
    """Step 1, ``answers`` [{n, answer}] (and ``extra_tasks`` [{n, stem, objective, points}] for tasks
    Claude wrote): returns the keys. Step 2, ``points`` [{n, points, error_types?}]: saves and closes."""
    now = now or datetime.now()
    mock = current(subject)
    if mock is None:
        raise ValueError("No mock exam is open: call mock_exam first.")
    tasks = {t["n"]: t for t in mock["tasks"]}
    objectives = practice._active_objectives(store.knowledge())
    for extra in extra_tasks or []:
        n = int(extra.get("n") or 0)
        if n and n not in tasks and extra.get("objective") in objectives:
            tasks[n] = {"n": n, "q": "", "objective": extra["objective"], "stem": str(extra.get("stem") or ""), "type": "short",
                        "points": int(extra.get("points") or 1), "key": str(extra.get("key") or "(your own task: grade against the slides)")}
    for item in answers or []:
        n = int(item.get("n") or 0)
        if n in tasks:
            tasks[n]["answer"] = str(item.get("answer") or "")
    mock["tasks"] = sorted(tasks.values(), key=lambda t: t["n"])
    if answers and not points:
        write_json(_file(subject), mock)
        lines = ["Grade each answer against its key, strictly (formalities cost nothing), then call grade_mock with points:"]
        lines += [f"{t['n']}. max {t['points']} P | key: {t['key']} | answer: {practice._short(t.get('answer', ''), 400) or '(none)'}" for t in mock["tasks"]]
        return "\n".join(lines)
    if not points:
        raise ValueError("Pass answers first, then points.")
    given = {int(p.get("n") or 0): p for p in points}
    got = total = 0.0
    for task in mock["tasks"]:
        total += task["points"]
        item = given.get(task["n"], {})
        earned = min(float(task["points"]), max(0.0, float(item.get("points") or 0)))
        got += earned
        score = earned / task["points"] if task["points"] else 0.0
        if task["objective"] not in objectives:
            continue
        errors = [str(e) for e in item.get("error_types") or []]
        store.append_event(
            "attempt", q=task["q"], o=task["objective"], topic=objectives[task["objective"]].get("topic", ""), mode="claude-mock",
            stem=task["stem"][:1000], qtype=task["type"] or "short", answer=task.get("answer", ""), correct=score >= practice.PASS, score=score,
            confidence="", hints=0, ms=0, by="claude", rating=practice.rating_for(score, "", 0, {"type": task["type"] or "short"}) if score >= practice.PASS else practice.AGAIN,
            **({"error_types": errors} if errors else {}),
        )
    share = got / total if total else 0.0
    knowledge, events = store.knowledge(), store.events()
    readiness = practice.readiness(knowledge, events, practice.replay(knowledge, events), now, claude_export._exam_date(view))
    entry = {"at": now.isoformat(timespec="seconds"), "points": got, "max": total, "share": share, "tasks": len(mock["tasks"]),
             "forecast": readiness.recall_at_exam}
    write_json(_history_file(subject), {"mocks": history(subject) + [entry]})
    mock["closed"] = True
    write_json(_file(subject), mock)
    weakest = sorted(mock["tasks"], key=lambda t: float(given.get(t["n"], {}).get("points") or 0) / (t["points"] or 1))[:3]
    return (f"Mock saved: {got:g} of {total:g} points ({share:.0%}), {len(mock['tasks'])} tasks as attempts; wrong ones are Dauerbrenner now. "
            f"Biggest gaps: {', '.join(t['objective'] for t in weakest)}. Tell the student the result once, plainly.")
