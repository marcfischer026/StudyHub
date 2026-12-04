"""Learning paths for "Start from zero": a fixed list of steps, and how far the student got.

The steps come from the study data, so the tutor teaches what the exam needs and not whatever
the conversation drifts into: for a topic its learning objectives, for the whole course its
topics, both without what Claude marked as minor (importance 1). Only when the study data has
nothing for the topic does the local AI draft the steps, from the subject's own material.
Paths are kept in ``learning_paths.json`` next to the study data, one per topic, so a
student can stop and pick up at the same step later.

A step from the study data carries its exam-relevant objectives (importance 2 and 3). The tutor
tags each check question with the objective it tests (``ASKS: <id>``), and the step can only be
ticked once every one of them was asked and answered: a conversation that drifts to other
things leaves the step open, and the tutor is pointed back at what is still missing.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from ..config import Settings
from ..storage import Subject
from . import local_llm

if TYPE_CHECKING:
    from .vector_index import Hit

MAX_STEPS = 10
DONE_MARK = "STEP DONE"
_DONE_LINE = re.compile(r"^\W*step\s+done\W*$", re.IGNORECASE | re.MULTILINE)
_ASKS_LINE = re.compile(r"^\W*asks?\s*:\s*(.+?)\s*$", re.IGNORECASE | re.MULTILINE)
_NO_ANSWER = re.compile(r"^\W*(?:\?+|weiß (?:ich )?nicht|weiss (?:ich )?nicht|keine ahnung|k\.?\s?a\.?|i don'?t know|no idea|idk|pass|skip|-+)\W*$", re.IGNORECASE)
_NUMBERED = re.compile(r"^\s*(?:\d+[.)]|[-*•])\s+(.+?)\s*$")
WHOLE_COURSE_KEY = "*"


@dataclass
class Goal:
    """One exam-relevant objective a step has to cover."""

    id: str
    statement: str
    importance: int = 2
    asked: bool = False  # the tutor put a check question on it
    answered: bool = False  # and the student answered that question


@dataclass
class Step:
    title: str
    importance: int = 2  # 3: Claude marked it as central for the exam
    done: bool = False
    goals: list[Goal] = field(default_factory=list)  # empty: an AI-drafted step, the tutor's word decides

    @property
    def open_goals(self) -> list[Goal]:
        return [goal for goal in self.goals if not goal.answered]

    @property
    def covered(self) -> bool:
        """Every objective of the step was asked and answered."""
        return not self.open_goals


@dataclass
class LearningPath:
    topic: str  # "" is the whole course
    steps: list[Step] = field(default_factory=list)
    current: int = 0
    origin: str = "study"  # "study": from the study data; "ai": drafted by the local AI
    updated: str = ""

    @property
    def finished(self) -> bool:
        return bool(self.steps) and all(step.done for step in self.steps)

    @property
    def done_count(self) -> int:
        return sum(step.done for step in self.steps)

    @property
    def step(self) -> Step | None:
        return self.steps[self.current] if 0 <= self.current < len(self.steps) else None

    def complete_current(self) -> bool:
        """Ticks the current step and moves on to the next open one. A step with objectives not
        yet asked and answered stays open, and the path stays on it; returns whether it ticked."""
        step = self.step
        if step is not None and not step.covered:
            return False
        if step is not None:
            step.done = True
        self.current = self._next_open(self.current)
        return True

    def mark_answered(self, ids: list[str], answer: str) -> list[str]:
        """The student answered the tutor's check question on ``ids``. Blank or "don't know"
        does not count. Returns the ids now covered."""
        step = self.step
        if step is None or not ids or not counts_as_answer(answer):
            return []
        wanted = {i.casefold() for i in ids}
        hit = [goal for goal in step.goals if goal.id.casefold() in wanted]
        for goal in hit:
            goal.asked = goal.answered = True
        return [goal.id for goal in hit]

    def mark_asked(self, ids: list[str]) -> None:
        if (step := self.step) is not None:
            wanted = {i.casefold() for i in ids}
            for goal in step.goals:
                goal.asked = goal.asked or goal.id.casefold() in wanted

    def go_to(self, index: int) -> None:
        if 0 <= index < len(self.steps):
            self.current = index

    def _next_open(self, after: int) -> int:
        order = list(range(after + 1, len(self.steps))) + list(range(0, after + 1))
        return next((i for i in order if not self.steps[i].done), len(self.steps))



# --- building ---------------------------------------------------------------


def from_study_data(topics: dict, objectives: dict, topic: str, lecture_order: dict[str, int] | None = None) -> LearningPath | None:
    """The steps the study data gives for ``topic`` ("" = whole course), or None when it has none.

    ``lecture_order`` maps a lecture's id to its place in the course: the whole course is taught
    in that order, and within a lecture in the order it came up (recording time, else slide page)."""
    if not topic:
        order = lecture_order or {}
        ranked = [t for t in topics.values() if _keep(t) and t.get("title")]
        ranked.sort(key=lambda t: (-_importance(t), _place(t, order), str(t["title"])))
        chosen = ranked[:MAX_STEPS]
        chosen.sort(key=lambda t: (_place(t, order), str(t["title"])))
        ids = {id(t): tid for tid, t in topics.items()}
        steps = [Step(str(t["title"]), _importance(t), goals=_goals(objectives, {ids[id(t)]})) for t in chosen]
    else:
        ids = {tid for tid, t in topics.items() if _same(str(t.get("title", "")), topic)}
        if not ids:
            return None
        goals = [(oid, o) for oid, o in objectives.items() if o.get("topic") in ids and _keep(o) and o.get("statement")]
        if not goals:
            return None
        ranked = sorted(goals, key=lambda item: (-_importance(item[1]), item[0]))[:MAX_STEPS]
        ranked.sort(key=lambda item: item[0])  # objective ids follow the lectures: basics first
        steps = [Step(str(o["statement"]), _importance(o), goals=[_goal(oid, o)]) for oid, o in ranked]
    return LearningPath(topic, steps) if steps else None


def _goal(oid: str, objective: dict) -> Goal:
    return Goal(str(oid), " ".join(str(objective.get("statement", "")).split()), _importance(objective))


def _goals(objectives: dict, topic_ids: set[str]) -> list[Goal]:
    """A topic's exam-relevant objectives, in lecture order (their ids follow the lectures)."""
    mine = [(oid, o) for oid, o in objectives.items() if o.get("topic") in topic_ids and _keep(o) and o.get("statement")]
    return [_goal(oid, o) for oid, o in sorted(mine, key=lambda item: str(item[0]))]


def refresh(path: LearningPath, topics: dict, objectives: dict, lecture_order: dict[str, int] | None = None) -> LearningPath:
    """A saved path brought up to the study data: each step gets its current objectives (what
    was already answered stays answered), and a ticked step whose objectives were never all
    asked and answered is opened again. Paths saved before steps carried objectives were ticked
    on the tutor's word alone, which is how a whole course came to look done after three topics."""
    if path.origin != "study":
        return path
    fresh = from_study_data(topics, objectives, path.topic, lecture_order)
    if fresh is None:
        return path
    by_title = {_norm(step.title): step for step in fresh.steps}
    for step in path.steps:
        new = by_title.get(_norm(step.title))
        if new is None:
            continue
        answered = {goal.id for goal in step.goals if goal.answered}
        asked = {goal.id for goal in step.goals if goal.asked}
        step.goals = [replace(goal, asked=goal.id in asked or goal.id in answered, answered=goal.id in answered) for goal in new.goals]
        if step.done and not step.covered:
            step.done = False
    if path.current >= len(path.steps) or (path.step is not None and path.step.done):
        path.current = path._next_open(path.current if path.current < len(path.steps) else len(path.steps) - 1)
    return path


def counts_as_answer(text: str) -> bool:
    """Blank, a lone "?" or "don't know" is not an answer."""
    return bool(text.strip()) and not _NO_ANSWER.match(text.strip())


PLAN_PROMPT = """You plan a short learning path for a beginner in the university course "{subject}".
Goal: "{topic}". Using the course material below, list 3 to 7 steps, from the basics up to the goal, \
in the order to learn them. Only what this course covers and needs for the exam; leave out side topics, \
history and anything beyond the material. Write in the language of the material. One short step title \
per line, numbered "1.", no explanations.

Course material:
{passages}"""


def draft_with_ai(subject: str, topic: str, settings: Settings, search: Callable[[str], list[Hit]] | None) -> LearningPath:
    """Steps drafted by the local AI from the material; just the topic itself when that fails."""
    goal = topic or subject
    try:
        hits = search(goal)[:6] if search is not None else []
    except Exception:
        hits = []
    try:
        url, model = local_llm.find_server(settings)
        passages = "\n\n".join(f"- {' '.join(hit.text.split())[:600]}" for hit in hits) or "(none found)"
        prompt = PLAN_PROMPT.format(subject=subject, topic=goal, passages=passages)
        text = local_llm.complete(url, model, [{"role": "user", "content": prompt}], timeout=180, ttl=settings.local_llm_unload_after, temperature=0.2, max_tokens=300)
    except Exception:
        text = ""
    titles = parse_steps(text)
    return LearningPath(topic, [Step(t) for t in titles] or [Step(goal)], origin="ai")


def parse_steps(text: str) -> list[str]:
    titles: list[str] = []
    for line in text.splitlines():
        if (m := _NUMBERED.match(line)) and (title := m.group(1).strip(" *_:")):
            if title.lower() not in (t.lower() for t in titles):
                titles.append(title[:140])
    return titles[:MAX_STEPS]


# --- the tutor's side ---------------------------------------------------------


def prompt_part(path: LearningPath) -> str:
    """What the tutor needs to stay on the path: every step, which one is now, and how to say it is done."""
    lines = []
    for n, step in enumerate(path.steps, start=1):
        mark = "x" if step.done else ("→" if n - 1 == path.current else " ")
        lines.append(f"[{mark}] Step {n}: {step.title}")
    plan = "\n".join(lines)
    if path.finished:
        return f"""Learning path (all steps done):
{plan}
The student finished the path. Give a short mixed review: one question per step, the most important \
first, and say plainly what still needs work. Stay inside these steps."""
    step = path.step
    return f"""Learning path, set from the course's exam topics. Teach ONLY the current step (→); the others are context:
{plan}
Now: step {path.current + 1} of {len(path.steps)}: "{step.title if step else ''}".{_goals_part(step)}
Stay on this step. If the student asks about something off the path, answer in one sentence and lead back. \
Do not go into side topics, history or details the course does not need. Once everything this step needs \
has been taught AND the student has answered your check questions about all of it correctly, praise briefly, \
sum the step up in one or two sentences and end your reply with a line that only says {DONE_MARK}. \
A right multiple-choice pick alone is not enough: the student must also have answered a free question about it. \
Never write {DONE_MARK} in a reply that explains something new, lists new points or asks a question: \
whatever you just introduced still belongs to this step, so ask about it first. \
Do not start the next step in that reply and do not promise what comes later."""


def _goals_part(step: Step | None) -> str:
    """The objectives the step must cover, which are still open, and how to tag a check question."""
    if step is None or not step.goals:
        return ""
    lines = [f"[{'x' if goal.answered else ' '}] {goal.id}: {goal.statement}" for goal in step.goals]
    todo = step.open_goals
    head = f"""
This step is done only when EVERY objective below was asked in a check question and answered ([x] = done):
""" + "\n".join(lines)
    if not todo:
        return head + "\nAll objectives of this step were asked and answered."
    first = todo[0]
    return head + f"""
Still open: {", ".join(goal.id for goal in todo)}. Work through them in order; next is {first.id} ("{first.statement}").
Whenever you ask a check question, end the reply with a line "ASKS: <id>" naming the objective(s) it tests, e.g. "ASKS: {first.id}".
If the conversation has moved to something that is not an open objective (even if it is on the course), \
answer briefly and steer back to {first.id}. Do not write {DONE_MARK} while any objective is open."""


def next_step_opener(path: LearningPath, german: bool) -> str:
    step = path.step
    if path.finished:
        return "Alle Schritte geschafft. Frag mich zum Abschluss einmal quer durch ab." if german else "All steps done. Give me a short review across all of them."
    if german:
        return f"Weiter mit Schritt {path.current + 1}: {step.title}."
    return f"On to step {path.current + 1}: {step.title}."


def strip_asks(text: str) -> tuple[str, list[str]]:
    """The reply without its ASKS lines, and the objective ids they named."""
    ids: list[str] = []
    for match in _ASKS_LINE.finditer(text):
        for part in re.split(r"[,;\s]+", match.group(1)):
            part = part.strip(" .`*_[]()")
            if part and part not in ids:
                ids.append(part)
    return _ASKS_LINE.sub("", text).strip(), ids


def strip_done(text: str) -> tuple[str, bool]:
    """The reply without the STEP DONE line, and whether it had one."""
    cleaned, count = _DONE_LINE.subn("", text)
    return cleaned.strip(), bool(count)


# --- storage ------------------------------------------------------------------


def store_path(subject: Subject) -> Path:
    return subject.study_dir / "learning_paths.json"


def load(subject: Subject, topic: str) -> LearningPath | None:
    record = _read(subject).get(_key(topic))
    if not isinstance(record, dict):
        return None
    try:
        steps = [Step(str(s["title"]), int(s.get("importance", 2)), bool(s.get("done")), _load_goals(s.get("goals"))) for s in record.get("steps", [])]
    except (KeyError, TypeError, ValueError):
        return None
    if not steps:
        return None
    path = LearningPath(str(record.get("topic", topic)), steps, int(record.get("current", 0) or 0), str(record.get("origin", "study")), str(record.get("updated", "")))
    path.current = min(max(path.current, 0), len(steps))
    return path


def _load_goals(raw) -> list[Goal]:
    goals = []
    for g in raw if isinstance(raw, list) else []:
        if isinstance(g, dict) and g.get("id"):
            goals.append(Goal(str(g["id"]), str(g.get("statement", "")), int(g.get("importance", 2)), bool(g.get("asked")), bool(g.get("answered"))))
    return goals


def save(subject: Subject, path: LearningPath) -> None:
    data = _read(subject)
    path.updated = datetime.now().isoformat(timespec="seconds")
    data[_key(path.topic)] = asdict(path)
    target = store_path(subject)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(target)


def forget(subject: Subject, topic: str) -> None:
    data = _read(subject)
    if data.pop(_key(topic), None) is not None:
        store_path(subject).write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def all_paths(subject: Subject) -> list[LearningPath]:
    return [p for key in _read(subject) if (p := load(subject, "" if key == WHOLE_COURSE_KEY else key)) is not None]


def render_progress(subject: Subject) -> str:
    """For the Claude export: where the student stands on each path, as Markdown; "" without any."""
    blocks = []
    for path in all_paths(subject):
        if not path.done_count and path.current == 0:
            continue
        lines = [f"### {path.topic or 'the whole course'}: {path.done_count} of {len(path.steps)} steps done"]
        for s in path.steps:
            line = f"- [{'x' if s.done else ' '}] {s.title}"
            if s.goals:
                line += f" ({len(s.goals) - len(s.open_goals)} of {len(s.goals)} objectives asked and answered"
                line += f"; never asked: {', '.join(g.id for g in s.open_goals)})" if s.open_goals else ")"
            lines.append(line)
        blocks.append("\n".join(lines))
    if not blocks:
        return ""
    return "## My learning paths (Start from zero)\n\nSteps are ticked when I answered the local tutor's check questions; open steps are not learned yet.\n\n" + "\n\n".join(blocks) + "\n"


def _read(subject: Subject) -> dict:
    try:
        data = json.loads(store_path(subject).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _key(topic: str) -> str:
    return " ".join(topic.split()).casefold() or WHOLE_COURSE_KEY


def _norm(text: str) -> str:
    return " ".join(text.split()).casefold()


def _same(a: str, b: str) -> bool:
    return " ".join(a.split()).casefold() == " ".join(b.split()).casefold()


def _importance(item: dict) -> int:
    value = item.get("importance", 2)
    return value if value in (1, 2, 3) else 2


def _keep(item: dict) -> bool:
    return not item.get("retired") and _importance(item) >= 2


_PAGE = re.compile(r"\.p(\d+)$")


def _place(item: dict, lecture_order: dict[str, int]) -> tuple:
    """Where a topic sits in the course: its first lecture, then where in that lecture it came up."""
    lectures = [str(x) for x in item.get("lectures") or []]
    first = min((lecture_order.get(x, 10_000) for x in lectures), default=10_000)
    name = min(lectures) if lectures and first == 10_000 else ""
    times = [float(s["t"]) for s in item.get("sources") or [] if s.get("kind") == "line" and isinstance(s.get("t"), (int, float))]
    pages = [int(m.group(1)) for s in item.get("sources") or [] if s.get("kind") == "page" and (m := _PAGE.search(str(s.get("label", ""))))]
    within = (0, min(times)) if times else ((1, float(min(pages))) if pages else (2, 0.0))
    return (first, name, *within)
