"""Tutor chat: talk with the local LLM about the subject's own material.

Three ways to learn: *explain* answers questions, *quiz* explains a little and then asks
one question at a time, *zero* starts from the very basics for someone who knows nothing yet.
Every turn searches the subject's index first and hands the model the best passages, numbered,
so its answers stay with the lecture and cite [1], [2], … which the tab turns into links.
Nothing leaves the machine. Each conversation is kept in ``tutor_chats.jsonl`` next to the
study data, so what the student asked and got wrong is there for a later Claude round.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from ..config import Settings
from ..storage import Subject
from . import learning_path, lecturer_profile, local_llm, profile
from .learning_path import LearningPath

if TYPE_CHECKING:  # lancedb is heavy, and the export only renders the log
    from .vector_index import Hit

MODES = {
    "explain": "Explain",
    "quiz": "Quiz me as we go",
    "zero": "Start from zero",
}
SOURCES = 5  # passages per turn: the local context window is small
SOURCE_CHARS = 700
HISTORY_CHARS = 6000  # the latest turns that still fit next to the passages
MAX_TOKENS = 900

BASE = """You are a sharp, exact tutor for the university course "{subject}" who prepares the student for its exam.{topic_sentence}
Speak the language of the course material below, unless the student types their own messages in \
another language; then follow them. Keep each reply short: a few sentences or a short list, \
then stop. Use the course material below and cite it as [1], [2], … right after what it supports. \
When the material does not cover something, say so and explain from general knowledge, marked as such. \
Never invent what the lecturer said.

{precision}

Make it easy on the eyes, not a wall of text. Formulas always in LaTeX: $…$ inside a sentence, $$…$$ on \
their own line, e.g. $\\frac{{a}}{{b}}$. When structure explains faster than sentences (steps, parts of a whole, \
a comparison, a sequence, numbers), add ONE small picture the app draws: a fenced block named "diagram" with \
a line "type: …" and short lines, never as a list item, always inside the three backticks, e.g.
```diagram
type: flow
Idee -> Plan -> Umsetzung
```
The types:
- type: flow (steps or causes): "A -> B -> C", a branch as "B -> D"
- type: cycle (a loop): "Plan -> Do -> Check -> Act"
- type: mindmap (a concept and its parts): first line the concept, then "- part: detail, detail"
- type: compare (two or three things side by side): "| | X | Y |" then rows "| feature | x | y |"
- type: timeline (dates): "1494: event"
- type: bars or pie (amounts): "label: number"
For a function of x use a block named "plot" with "y = x^2 - 2*x" and optionally "x = -3..5".
Labels of at most a few words, at most 8 boxes. Not in every reply: when it helps."""

# A small local model drifts to vague, friendly filler; exams ask for exact terms, conditions and numbers.
PRECISION = """Be precise, at the level of a university exam, not a school summary:
- Use the exact technical terms of the material and define them the way the lecture does, with every \
condition and assumption; a formula comes with what each symbol means and when it applies.
- Say what something is NOT and where it is easily confused with a neighbouring concept; name the exception \
or limit case when there is one.
- An example uses concrete numbers or a concrete case and shows each step of the reasoning, not just the result.
- No filler: no praise like "great question", no "basically", no restating the question, no vague words \
("helps", "important", "various factors") where a mechanism, a cause or a number can be named.
- Judging an answer: right only when it is complete and exact. A half-right answer is called half-right: \
name exactly what is missing or imprecise. Never call a wrong or vague answer right to be kind.
- Ask questions that need understanding, the way an exam would: apply it to a new case, calculate, compare, \
justify, find the error. Never a question that is answered by copying a word from your last reply."""

STYLE = {
    "explain": """The student asks questions. Explain clearly with one concrete example, then offer \
one short question to check it, or ask which part to go deeper on.""",
    "quiz": """Teach in small steps and check understanding as you go: explain one idea briefly, then ask \
ONE question about it and wait. Never ask "does that make sense?" or "is that clear?": ask about the content. When the student answers, say plainly whether it is right, correct \
what is wrong in one or two sentences, and continue with the next small idea and question. \
Mix question types (why, example, calculation, true or false). Ask so the student has to think: apply the idea \
to a new case, predict, explain why or compare, never just repeat a sentence you just wrote. Do not give the \
answer in the question. Raise the difficulty once they answer well, up to exam questions.""",
    "zero": """The student knows nothing about this yet. Start from the very basics: first ask in one \
sentence what they already know, if anything. Then build up step by step: plain words before \
technical terms, define every term the first time, use everyday analogies, one idea per reply. \
Simple does not mean vague: an analogy is followed by the exact term and definition from the material, \
and nothing is said that is wrong in the course's terms. \
After each idea ask a short, easy check question about its content (an example, a "which of these", \
a yes/no with a reason), never just "does that make sense?". Easy means one small step, not obvious: the \
student still has to use the idea, not copy a word from your last sentence. Only move on once they got it; if not, explain \
again differently. Now and then show where they are on the path (e.g. "Step 2 of 5: …").""",
}

# Multiple choice: recognising the right answer is easier than recalling it, so it helps someone
# starting out or telling two similar things apart; recall in one's own words is what makes it stick.
CHOICE_FORMAT = """A multiple-choice question goes in a block the app shows as buttons: three backticks and "choice", \
then "question: …", the options as "A) …", "B) …", "C) …" (three or four; every wrong one a typical mistake, \
never a joke, never clearly absurd; all options about the same length and style, none that only repeats words \
of the question, no "all of the above"), "answer: B" and "why: one sentence", then three backticks. \
Write nothing after the block."""

# A hint that names the answer turns recall into reading; a good one points at the next thinking step.
HINTS = """When the student is wrong, stuck or asks for a hint, do not reveal the answer at once and do not \
give it away in the hint: no first letters, no fill-in-the-blank of the answer, no "it starts with …", \
no hint that leaves only one word to say. Point to the step they are missing instead: which part of the \
material or idea to look at, a question that leads there, a simpler case, or what is wrong in their \
reasoning. Give the hints in steps, each a little more specific; reveal the answer only after two hints \
or when they ask for it, then let them try a similar question."""
CHOICE_USE = {
    "explain": "Use a multiple-choice block only when the student asks to be tested.",
    "quiz": """Mostly ask free questions: answering in one's own words sticks better. Use a multiple-choice block \
at most every third question, best where two ideas are easy to mix up.""",
    "zero": """For the first check of a new idea you may use a multiple-choice block: it is easier to start with. \
Once the student picked the right option, ask about the same idea again as a short free question in their own words.""",
}

MATERIAL = """Course material (search results for this turn; may be incomplete):
{passages}"""

OPENERS = {
    "explain": "Explain {topic} to me.",
    "quiz": "Teach me {topic} and quiz me as we go.",
    "zero": "I know nothing about {topic} yet. Start from zero with me.",
}
WHOLE_COURSE = "this course"
OPENERS_DE = {
    "explain": "Erklär mir {topic}.",
    "quiz": "Bring mir {topic} bei und frag mich zwischendurch ab.",
    "zero": "Ich weiß noch nichts über {topic}. Fang mit mir bei null an.",
}
WHOLE_COURSE_DE = "diesen Kurs"
_GERMAN = re.compile(r"\b(der|die|das|und|ist|nicht|mit|für|eine?|werden|auf|sich|zu|den|von)\b", re.IGNORECASE)
_ENGLISH = re.compile(r"\b(the|and|is|not|with|for|an?|are|on|to|of|this|that)\b", re.IGNORECASE)


@dataclass
class Choice:
    question: str
    options: list[tuple[str, str]]  # (letter, text)
    answer: str = ""  # the right letter, "" when the tutor did not say
    why: str = ""

    def option(self, letter: str) -> str:
        return next((text for key, text in self.options if key == letter), "")


_CHOICE_BLOCK = re.compile(r"^[ \t]*```+[ \t]*(?:choice|mc|multiple[ -]?choice|quiz)[ \t]*\n(.*?)^[ \t]*```+[ \t]*$", re.S | re.M | re.I)
_OPTION = re.compile(r"^\s*(?:[-*]\s*)?\(?([A-Fa-f])[).:]\s+(.+)$")
_FIELD = re.compile(r"^\s*(question|frage|answer|antwort|richtig|correct|why|warum|weil|explanation|erklärung)\s*:\s*(.*)$", re.I)


def parse_choice(text: str) -> tuple[str, Choice | None]:
    """The reply without its multiple-choice block, and the block; (text, None) without a usable one."""
    match = _CHOICE_BLOCK.search(text)
    if not match:
        return _plain_choice(text)
    question, why, answer, options = "", "", "", []
    for line in match.group(1).splitlines():
        if m := _FIELD.match(line):
            key, value = m.group(1).lower(), m.group(2).strip()
            if key in ("question", "frage"):
                question = value
            elif key in ("answer", "antwort", "richtig", "correct"):
                letter = re.match(r"\(?([A-Fa-f])\b", value)
                answer = letter.group(1).upper() if letter else ""
            else:
                why = value
        elif m := _OPTION.match(line):
            options.append((m.group(1).upper(), m.group(2).strip()))
        elif line.strip() and not options and not question:
            question = line.strip()
    if len(options) < 2:
        return text, None
    if answer not in {letter for letter, _ in options}:
        answer = ""
    rest = (text[: match.start()] + text[match.end() :]).strip()
    return rest, Choice(question, options, answer, why)


_PLAIN_OPTION = re.compile(r"^\s*(?:[-*]\s*)?(?:\*\*)?\(?([A-Fa-f])[).:](?:\*\*)?\s+(.+?)\s*$")
_INLINE_OPTION = re.compile(r"(?:^|\s)(?:\*\*)?\(?([A-Fa-f])\)(?:\*\*)?\s+")


def _plain_choice(text: str) -> tuple[str, Choice | None]:
    """Options the tutor wrote as plain text ("a) …", "b) …" on their own lines, or in one line after the
    question) still become buttons, so the student never has to type the letter. Only when they end the
    reply, run A, B, C… in order and a question mark comes right before or after them: a list of points
    in an explanation stays text.
    The tutor did not say which is right, so its next reply judges the pick."""
    lines = text.rstrip().splitlines()
    while lines and (not lines[-1].strip() or re.fullmatch(r"\s*`{3,}\s*\w*\s*", lines[-1])):
        lines.pop()
    if not lines:
        return text, None
    question, options = _inline_options(lines[-1])
    head, tail = lines[:-1] + [question], []
    if not options:
        end = len(lines)
        if not _PLAIN_OPTION.match(lines[-1]) and len(lines[-1]) <= 120:
            tail = [lines[-1]]  # a short line after the options, such as "Was meinst du?"
            end -= 1
            while end and not lines[end - 1].strip():
                end -= 1
        start = end
        while start and _PLAIN_OPTION.match(lines[start - 1]):
            start -= 1
        options = [(m.group(1).upper(), m.group(2).strip()) for m in map(_PLAIN_OPTION.match, lines[start:end])]
        head = lines[:start]
    if not (2 <= len(options) <= 6) or [letter for letter, _ in options] != list("ABCDEF"[: len(options)]):
        return text, None
    if any(len(option) > 200 for _, option in options):
        return text, None
    head = [line for line in head if not re.fullmatch(r"\s*`{3,}\s*\w*\s*", line)]
    while head and not head[-1].strip():
        head.pop()
    before = head[-1].strip() if head else ""
    if not before.endswith("?") and not "".join(tail).strip().endswith("?"):
        return text, None
    rest = "\n".join(head + ([""] + tail if tail and "".join(tail).strip() else [])).strip()
    return rest, Choice("", options, "", "")


def _inline_options(line: str) -> tuple[str, list[tuple[str, str]]]:
    """ "Welche stimmt? a) X b) Y c) Z": the question and the options after it, in one line."""
    found = list(_INLINE_OPTION.finditer(line))
    question = line[: found[0].start()].strip() if found else ""
    if len(found) < 2 or not question.endswith("?"):
        return line, []
    options = []
    for i, m in enumerate(found):
        stop = found[i + 1].start() if i + 1 < len(found) else len(line)
        options.append((m.group(1).upper(), line[m.end() : stop].strip().rstrip(",;").strip()))
    return question, options


def choice_answer(choice: Choice, letter: str) -> str:
    """What the student "says" by clicking: their option, and whether it is right, so a small model does not misjudge it."""
    if letter == "?":
        return "I don't know."
    said = f"{letter}) {choice.option(letter)}"
    if not choice.answer:
        return said
    if letter == choice.answer:
        return f"{said} ✓ (right)"
    return f"{said} ✗ (wrong; right is {choice.answer}) {choice.option(choice.answer)})"


@dataclass
class Turn:
    role: str  # "user" or "assistant"
    text: str
    sources: list[Hit] = field(default_factory=list)  # the passages the tutor saw, numbered from 1
    auto: bool = False  # written by the app's Start button, not typed by the student
    german: str = ""  # an automatic turn's wording for German material
    step_done: bool = False  # the tutor said the current step of the learning path is learned
    picked: str = ""  # a multiple-choice reply: the option letter the student clicked
    asks: list[str] = field(default_factory=list)  # the objectives the reply's check question tests (ASKS: line)

    @property
    def choice(self) -> Choice | None:
        return parse_choice(self.text)[1] if self.role == "assistant" else None

    def cited(self) -> list[int]:
        """The passage numbers the reply points at; all of them when it cites none."""
        numbers = {int(n) for n in re.findall(r"\[(\d+)\]", self.text)}
        used = [n for n in range(1, len(self.sources) + 1) if n in numbers]
        return used or list(range(1, len(self.sources) + 1))


def topic_titles(topics: dict) -> list[str]:
    """Topic titles from the study data, most important first."""
    ranked = sorted(topics.values(), key=lambda t: (-int(t.get("importance", 2) or 2), str(t.get("title", ""))))
    return [str(t["title"]) for t in ranked if t.get("title")]


def opener(mode: str, topic: str, german: bool = False) -> str:
    if german:
        return OPENERS_DE[mode].format(topic=topic or WHOLE_COURSE_DE)
    return OPENERS[mode].format(topic=topic or WHOLE_COURSE)


def is_german(hits: list[Hit]) -> bool:
    """Whether the passages read as German: a small model answers in the language it is spoken to."""
    text = " ".join(hit.text for hit in hits)
    return len(_GERMAN.findall(text)) > len(_ENGLISH.findall(text))


LANGUAGES = {"auto": "Language: auto", "de": "Deutsch", "en": "English"}
_FORCE_LANGUAGE = {
    "de": "Always answer in German, whatever language the material or the student uses.",
    "en": "Always answer in English, whatever language the material or the student uses.",
}


def _in_course_language(mode: str, topic: str, history: list[Turn], hits: list[Hit], language: str = "auto") -> list[Turn]:
    """The app's own turns, reworded in German when the material is German (or German is chosen)."""
    german = language == "de" or (language == "auto" and hits and is_german(hits))
    if not german:
        return history
    out = []
    for index, turn in enumerate(history):
        if turn.auto and (turn.german or index == 0):
            turn = replace(turn, text=turn.german or opener(mode, topic, german=True))
        out.append(turn)
    return out


DENSITY_WORDS = {
    "minimal": "Explain in the fewest words: one idea, one example.",
    "low": "Keep explanations short: two or three sentences, then a question.",
    "high": "Explanations may be thorough when the student asks why.",
}
RULES_CHARS = 1_200  # the local context window is small


def rules_for(subject: Subject | None) -> str:
    """The same rules Claude follows (R3), cut to what a small model can keep: the student's profile
    (language, density, one question at a time) and the lecturer's confirmed rules."""
    if subject is None:
        return ""
    try:
        values = profile.merged(subject)
        lecturer = lecturer_profile.confirmed_rules(subject)
    except (OSError, ValueError):
        return ""
    lines = []
    if (values.get("flow") or {}).get("one_question_per_message", True):
        lines.append("Ask one question per message, never two.")
    if density := DENSITY_WORDS.get(str((values.get("input") or {}).get("density"))):
        lines.append(density)
    if (values.get("input") or {}).get("presentation") == "tables" or (values.get("input") or {}).get("tables_over_prose"):
        lines.append("Prefer a small table over prose when comparing things.")
    if (values.get("terms") or {}).get("require_slide_terms"):
        lines.append("Use the exact terms of the slides and name them in feedback.")
    if (values.get("math") or {}).get("formulas") == "latex":
        lines.append("Write formulas in LaTeX ($...$), no Unicode superscripts.")
    lines += lecturer
    if not lines:
        return ""
    text = "Rules of this student and lecturer (they override your habits):\n" + "\n".join(f"- {line}" for line in lines)
    return text[:RULES_CHARS]


def system_prompt(mode: str, subject: str, topic: str, hits: list[Hit], path: LearningPath | None = None, language: str = "auto",
                  rules: str = "") -> str:
    topic_sentence = f' Today\'s topic: "{topic}".' if topic else ""
    parts = [BASE.format(subject=subject, topic_sentence=topic_sentence, precision=PRECISION), STYLE[mode], HINTS, CHOICE_FORMAT + " " + CHOICE_USE[mode]]
    if rules:
        parts.append(rules)
    if language in _FORCE_LANGUAGE:
        parts.append(_FORCE_LANGUAGE[language])
    if mode == "zero" and path is not None and path.steps:
        parts.append(learning_path.prompt_part(path))
    if hits:
        passages = "\n\n".join(f"[{n}] ({_label(hit)})\n{_clip(hit.text)}" for n, hit in enumerate(hits, start=1))
        parts.append(MATERIAL.format(passages=passages))
    else:
        parts.append("No course material was found for this turn: cite nothing, and say that you explain from general knowledge.")
    return "\n\n".join(parts)


def messages_for(
    mode: str, subject: str, topic: str, history: list[Turn], hits: list[Hit], path: LearningPath | None = None, language: str = "auto",
    rules: str = "",
) -> list[dict]:
    """The system prompt with this turn's passages, then as many recent turns as fit."""
    kept: list[dict] = []
    room = HISTORY_CHARS
    for turn in reversed(history):
        room -= len(turn.text)
        if kept and room < 0:
            break
        kept.append({"role": turn.role, "content": turn.text})
    kept.reverse()
    while kept and kept[0]["role"] != "user":  # a conversation starts with the student
        kept.pop(0)
    return [{"role": "system", "content": system_prompt(mode, subject, topic, hits, path, language, rules)}, *kept]


def search_query(subject: str, topic: str, history: list[Turn], path: LearningPath | None = None) -> str:
    """What to look up: the topic (or the course) and the latest exchange, so "why?" still finds the
    right passages. The Start button's own words would only find pages that say "start". On a
    learning path the current step leads, so the passages stay with it and not with a tangent."""
    if path is not None and (step := path.step) is not None:
        recent = [t.text for t in history[-1:] if not t.auto and t.role == "user"]
        goal = step.open_goals[0].statement if step.open_goals else ""  # the next objective to cover leads
        return " ".join(part for part in (step.title, goal, topic, *recent) if part)[-1000:]
    recent = [t.text for t in history[-2:] if not t.auto]
    return " ".join(part for part in (topic or subject, *recent) if part)[-1000:]


def reply(
    mode: str, subject: str, topic: str, history: list[Turn], settings: Settings,
    search: Callable[[str], list[Hit]] | None = None, path: LearningPath | None = None, language: str = "auto", rules: str = "",
) -> Turn:
    """The tutor's next turn. Raises ``local_llm.LocalLLMUnavailable`` when no local model runs."""
    path = path if mode == "zero" else None
    hits: list[Hit] = []
    if search is not None:
        try:
            hits = search(search_query(subject, topic, history, path))[:SOURCES]
        except Exception:  # no index yet: the tutor still talks, just without citations
            hits = []
    url, model = local_llm.find_server(settings)
    messages = messages_for(mode, subject, topic, _in_course_language(mode, topic, history, hits, language), hits, path, language, rules)
    text = local_llm.complete(url, model, messages, timeout=300, ttl=settings.local_llm_unload_after, temperature=0.25, max_tokens=MAX_TOKENS)
    text, step_done = learning_path.strip_done(text) if path is not None else (text, False)
    text, asks = learning_path.strip_asks(text) if path is not None else (text, [])
    if path is not None and path.step is not None and not path.step.covered:
        step_done = False  # objectives never asked: the tutor's word alone does not close the step
    text = _drop_unknown_citations(text, len(hits)) or "(The local AI sent an empty reply. Try asking again.)"
    return Turn("assistant", text, hits, step_done=step_done, asks=asks)


def log_path(subject: Subject) -> Path:
    return subject.study_dir / "tutor_chats.jsonl"


def log_turn(subject: Subject, chat_id: str, mode: str, topic: str, turn: Turn) -> None:
    """One line per turn; the file only grows."""
    record = {
        "chat": chat_id,
        "at": datetime.now().isoformat(timespec="seconds"),
        "mode": mode,
        "topic": topic,
        "role": turn.role,
        "auto": turn.auto,
        "text": turn.text,
        "sources": [f"[{n}] {_label(turn.sources[n - 1])}" for n in turn.cited()],
        # Enough to draw the chat again after a restart: the passages behind its links, its marks.
        "hits": [{"lecture": h.lecture, "source": h.source, "ref": h.ref, "text": h.text, "score": float(getattr(h, "score", 0.0))} for h in turn.sources],
        "german": turn.german,
        "step_done": turn.step_done,
        "asks": turn.asks,
    }
    path = log_path(subject)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def log_pick(subject: Subject, chat_id: str, index: int, letter: str) -> None:
    """The option the student clicked in turn ``index``: added later, so the choice stays answered after a restart."""
    path = log_path(subject)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"chat": chat_id, "pick": index, "letter": letter}) + "\n")


@dataclass
class SavedChat:
    chat_id: str
    mode: str
    topic: str
    turns: list[Turn]


def last_chat(subject: Subject) -> SavedChat | None:
    """The newest chat of the subject as it was left, so closing the app loses nothing."""
    try:
        lines = log_path(subject).read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    records = []
    for line in lines:
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict) and record.get("chat"):
            records.append(record)
    if not records:
        return None
    chat_id = str(records[-1]["chat"])
    mine = [r for r in records if r.get("chat") == chat_id]
    turns: list[Turn] = []
    picks: dict[int, str] = {}
    mode, topic = "explain", ""
    for record in mine:
        if "pick" in record:
            picks[int(record["pick"])] = str(record.get("letter", ""))
            continue
        if record.get("role") not in ("user", "assistant") or not record.get("text"):
            continue
        mode, topic = str(record.get("mode") or mode), str(record.get("topic") or "")
        turns.append(Turn(
            str(record["role"]), str(record["text"]), _hits(record.get("hits")), auto=bool(record.get("auto")),
            german=str(record.get("german", "")), step_done=bool(record.get("step_done")),
            asks=[str(x) for x in record.get("asks") or [] if x],
        ))
    for index, letter in picks.items():
        if 0 <= index < len(turns):
            turns[index].picked = letter
    return SavedChat(chat_id, mode, topic, turns) if turns else None


def _hits(raw) -> list[Hit]:
    if not raw:
        return []
    from .vector_index import Hit  # only when a chat comes back: lancedb is heavy

    hits = []
    for item in raw:
        try:
            hits.append(Hit(str(item["lecture"]), str(item["source"]), str(item["ref"]), str(item["text"]), float(item.get("score", 0.0))))
        except (KeyError, TypeError, ValueError):
            continue
    return hits


def read_log(subject: Subject) -> list[dict]:
    """Every logged turn, oldest first; a broken line is skipped."""
    try:
        lines = log_path(subject).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    records = []
    for line in lines:
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict) and record.get("role") in ("user", "assistant") and record.get("text"):
            records.append(record)
    return records


EXPORT_HEAD = """# My chats with the local AI tutor

A small AI on my laptop tutored me with my course material. Its answers are NOT evidence and may be \
wrong: never cite them. What counts is ME: my questions show what I found unclear, and my answers to its \
quiz questions show what I understand and what I get wrong. Newest chats first; a long tutor reply is shortened.
"""
MODE_NAMES = {"explain": "I asked questions", "quiz": "it quizzed me as we went", "zero": "it started from zero with me"}
REPLY_CHARS = 400


def render_chats(subject: Subject, limit: int) -> str:
    """The newest chats that fit into ``limit`` characters, as Markdown; "" without any."""
    chats: dict[str, list[dict]] = {}
    for record in read_log(subject):
        chats.setdefault(str(record.get("chat", "")), []).append(record)
    blocks: list[str] = []
    progress = learning_path.render_progress(subject)  # which steps of "Start from zero" are learned
    progress = progress + "\n" if progress and len(EXPORT_HEAD) + len(progress) <= limit // 2 else ""
    used = len(EXPORT_HEAD) + len(progress)
    for turns in reversed(list(chats.values())):
        if not any(t["role"] == "assistant" for t in turns):
            continue  # a chat that never got an answer says nothing
        first = turns[0]
        title = f"## {str(first.get('at', ''))[:16].replace('T', ' ')}, {first.get('topic') or 'the whole course'}: {MODE_NAMES.get(first.get('mode'), 'chat')}"
        lines = [title, ""]
        for turn in turns:
            text = " ".join(str(turn["text"]).split())
            if turn.get("auto"):
                continue  # the Start button's words; the heading names the way of learning
            if turn["role"] == "user":
                lines.append(f"ME: {text}")
            else:
                lines.append(f"TUTOR: {text if len(text) <= REPLY_CHARS else text[: REPLY_CHARS - 1] + '…'}")
        block = "\n".join(lines) + "\n\n"
        if used + len(block) > limit:
            break
        blocks.append(block)
        used += len(block)
    if not blocks and not progress:
        return ""
    left = len(chats) - len(blocks)
    tail = f"({left} older chat{'s' * (left != 1)} left out to keep this short.)\n" if left > 0 and blocks else ""
    return EXPORT_HEAD + "\n" + progress + "".join(blocks) + tail


def _drop_unknown_citations(text: str, count: int) -> str:
    """A small model cites [1] even when it saw no passage; such a number points nowhere."""
    text = re.sub(r"\s?\[(\d+)\]", lambda m: m.group(0) if 1 <= int(m.group(1)) <= count else "", text)
    return text.strip()


def _label(hit: Hit) -> str:
    return " · ".join(part for part in (hit.lecture, hit.source, hit.ref) if part)


def _clip(text: str) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= SOURCE_CHARS else text[: SOURCE_CHARS - 1] + "…"


_WORD = re.compile(r"[A-Za-zÄÖÜäöüß0-9]{4,}")
MATCH_SHARE = 0.4  # of an objective's words that the question must contain to count for it


def _words(text: str) -> set[str]:
    return {w.casefold() for w in _WORD.findall(text or "")}


def match_objective(knowledge, stem: str) -> str:
    """The objective a free tutor question is about, when it clearly is one; '' when unsure.
    A wrong match would put an answer on the wrong objective, so it needs a clear lead."""
    asked = _words(stem)
    scored = []
    for key, objective in (getattr(knowledge, "objectives", None) or {}).items():
        if objective.get("retired"):
            continue
        words = _words(objective.get("statement") or objective.get("text") or "")
        if len(words) >= 2:
            scored.append((len(words & asked) / len(words), key))
    scored.sort(reverse=True)
    if not scored or scored[0][0] < MATCH_SHARE or (len(scored) > 1 and scored[1][0] >= scored[0][0] - 0.1):
        return ""
    return scored[0][1]


def record_answer(store, history: list[Turn], verdict: str, mode: str, topic: str = "", objective: str = "") -> dict | None:
    """R3: the student's answer in the local chat is a real attempt, like one given to Claude: the tutor's
    question before it is the stem, the tutor's verdict the score. The local AI's own words stay hints only."""
    if verdict not in ("right", "wrong") or len(history) < 2:
        return None
    answer, question = history[-1], next((t for t in reversed(history[:-1]) if t.role == "assistant"), None)
    if answer.role != "user" or answer.auto or question is None:
        return None
    stem = parse_choice(question.text)[0].strip()[-1000:]
    objective = objective or match_objective(store.knowledge(), stem)
    if not objective:  # an answer that belongs to no objective cannot count for recall: kept as a hint for Claude
        return store.append_event("local_answer", stem=stem, answer=answer.text[:2000], correct=verdict == "right", mode=f"local-{mode}", by="local")
    return store.append_event(
        "attempt", q="", o=objective, topic=topic, mode=f"local-{mode}", stem=stem, qtype="short", answer=answer.text[:2000],
        correct=verdict == "right", score=1.0 if verdict == "right" else 0.0, confidence="", hints=0, ms=0, by="local",
        rating=3 if verdict == "right" else 1,
    )
