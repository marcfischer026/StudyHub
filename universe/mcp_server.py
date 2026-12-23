"""UniVerse as an MCP server: Claude reads the export and writes its reply back, no copy & paste.

    .venv/bin/python -m universe.mcp_server        # speaks MCP over stdin/stdout

Claude Desktop (or Claude Code) starts it as a local connector. The tools are the same steps as
the Claude tab, through the same functions: ``start_round`` writes the export and hands back the
prompt, ``read_material`` the files, ``submit_reply`` sends the JSON Lines through
``claude_reply``'s checks into the study store and answers with what to fix, so Claude can fix it
in the same conversation. PDFs are converted on this Mac by the app's own converters unless the
student hands them to Claude (Settings → Automation); ``pages_to_convert`` / ``submit_converted``
give Claude every missing page then, otherwise only what the converters got wrong, each page as
text where its PDF text is enough and as an image only where not.

No SDK: the protocol is JSON-RPC 2.0, one message per line, and this file needs nothing beyond
what the app already has. stdout belongs to the protocol, so anything printed goes to stderr.
"""

from __future__ import annotations

import base64
import contextlib
import json
import re
import sys
import traceback
from pathlib import Path
from typing import Callable

PROTOCOL = "2025-06-18"
CHUNK = 100_000  # characters per read_material call; a tool result much bigger gets cut by clients
STUDY_CHARS = 25_000  # a study or tutor prompt: bigger, the client writes it to a file Claude has to grep
PAGES_PER_CALL = 5  # pages per pages_to_convert call
MAX_PAGES_PER_CALL = 10
IMAGE_DPI = 100  # a 16:9 slide at about 1000x560: roughly 750 tokens, and still sharp enough for formulas
TIGHT_DPI = 80
IMAGE_TOKENS = 750  # what one page image costs, about
PAGE_REPLY_TOKENS = 300  # the Markdown Claude writes for a page
TIGHT_BUDGET = 60_000  # a round when Claude's limit is scarce: fewer lectures per round
PENDING_FILE = "mcp reply parts.jsonl"  # parts of a reply with "more":true, until the last one arrives

REPLY_NOTE = """

---
You are connected to UniVerse through tools, so there is no file to download and no code block to paste.
Read every file with read_material (subject "{subject}", the names listed below; long files come in chunks,
keep reading with next_offset until it says done). Then send your JSON Lines with submit_reply, exactly the
format above. Send it in parts of at most about 10,000 tokens: each part starts with its head record and ends
with an end record, "more":true for all but the last. When submit_reply answers with a fix request or missing
pages, do what it says and submit again, until it reports no errors.

Files: {files}"""

TUTOR_NOTE = """

---
You are connected to UniVerse through tools. Send the JSON Lines with submit_reply (subject "{subject}")
instead of a code block, and fix what it reports."""

CONVERT_NOTE = """

---
You are connected to UniVerse through tools. Each page above comes as its stamp, then an image of the page
or, where that is enough, the PDF's own text; the image itself carries no stamp. Send the Markdown, every page starting with its stamp,
with submit_converted (subject "{subject}"). Then call pages_to_convert again for the next pages."""


INSTRUCTIONS = """UniVerse is the student's study app. They want to study, not to manage tools. Keep it simple for them:
- A subject plus "lernen", "auto", "weiter", "abfragen" or "study" means: call start_session for it (mode auto unless
  they name one) and start with the first step right away. Do not list options first.
- The learning profile in that brief overrides your habits.
- Ask with log_question, save every answer with log_answer right away.
- Each objective in the brief names its teaching mode; teach it that way. What the student shows about the teaching
  ("nicht verstanden", "keine ahnung vom fach", "nicht relevant", tired): log_signal, then react as it says.
- Generate a question bank (weak_spot_round kind questions) only when they explicitly ask for new questions.
- Otherwise, or for processing new material, call next_step first and do what it says. Name the model it recommends
  in one line only when you are not that model; then go on, do not wait.
- Log every answer with log_answer right away (with assisted and error_types): coverage comes from UniVerse,
  never from your own judgment.
- Use only UniVerse material; mark anything of your own in the chat as yours ("von mir").
- Create nothing outside UniVerse while studying.
When they say their usage limit is scarce, pass tight: true everywhere.
When they ask for everything at once and you can start subagents: give each subject its own subagent (at most 3 at a time,
never two on one subject), let each read its own material and report one line back. Not when their limit is scarce."""


def autopilot_prompt(tight: bool = False) -> str:
    """What the student pastes into Claude Desktop to have every to-do done, step by step."""
    return AUTOPILOT_PROMPT.format(
        limit=LIMIT_SCARCE if tight else "",
        tight_arg=" mit tight: true" if tight else "",
        optional="auslassen." if tight else "nur bei weniger als 30.000 Tokens, sonst auslassen.",
        tutor="" if tight else "\n   d. Ist alles verarbeitet, einmal weak_spot_round (kind questions) und die Antwort mit submit_reply einreichen.",
        # Each subagent reads its subject afresh: faster, but more tokens in all, so not when the limit is scarce.
        agents="\nKeine Subagents: Sie kosten zusätzliche Tokens. Arbeite alles selbst nacheinander ab.\n" if tight else AGENTS,
    ).replace(" \n", "\n")


def fix_pages_prompt(subject: str) -> str:
    """For Claude Desktop: the PDF pages of one subject that are Claude's to convert."""
    return (
        f"Nutze UniVerse für das Fach „{subject}“. Rufe zuerst next_step auf und sag mir in einem Satz, welches Modell passt. "
        f"Dann hole mit pages_to_convert die offenen PDF-Seiten, die UniVerse dir gibt, "
        f"und reiche sie mit submit_converted ein, bis keine mehr offen sind. Pro Schritt nur eine kurze Zeile."
    )


class ToolError(Exception):
    """Shown to Claude as the tool's answer, marked as an error."""


# --- the steps ---------------------------------------------------------------


def _workspace():
    from .storage import Workspace

    return Workspace()


def _subject(name: str):
    subject = _workspace().subject(name)
    if subject is None:
        names = ", ".join(s.name for s in _workspace().subjects()) or "none yet"
        raise ToolError(f'No subject called "{name}". Subjects: {names}.')
    return subject


def _load(subject):
    from .professors import ProfessorStore
    from .services.subject_model import load_subject

    return load_subject(subject, ProfessorStore())


def list_subjects() -> str:
    from .services.study_store import StudyStore

    lines, archived = [], []
    for subject in _workspace().subjects():
        if subject.archived:
            archived.append(subject.name)
            continue
        knowledge = StudyStore(subject).knowledge()
        lectures = subject.lectures()
        exam = subject.exam.get("date") or "no exam date"
        lines.append(
            f"- {subject.name}: {len(lectures)} lectures ({', '.join(l.name for l in lectures) or 'none'}), "
            f"{len(knowledge.objectives)} objectives, {len(knowledge.questions)} questions, exam: {exam}"
        )
    if archived:  # still usable by name, just not on the list of work
        lines.append(f"Archived (only on request): {', '.join(archived)}")
    return "\n".join(lines) or "No subjects yet. Create one in UniVerse first."


def _latest_export(subject) -> Path:
    from .services.claude_export import _FOLDER

    folders = sorted(p for p in subject.claude_dir.iterdir() if p.is_dir() and _FOLDER.match(p.name)) if subject.claude_dir.exists() else []
    if not folders:
        raise ToolError("No export yet for this subject: call start_round first.")
    return folders[-1]


def start_round(subject: str, scope: str = "next", lecture: str = "", include_side_talk: bool = False, long_context: bool = False, tight: bool = False) -> str:
    from .services import claude_export
    from .services.study_store import StudyStore

    if scope not in ("next", "all", "lecture"):
        raise ToolError('scope is "next", "all" or "lecture".')
    target = _subject(subject)
    view = _load(target)
    store = StudyStore(target)
    if scope == "lecture":
        found = view.lecture(lecture) or next((l for l in view.lectures if l.name == lecture), None)
        if found is None:
            raise ToolError(f'No lecture "{lecture}" in {target.name}: give its name or ref, e.g. L03.')
        lecture = found.ref
    budget = TIGHT_BUDGET if tight else claude_export.LONG_BUDGET if long_context else claude_export.CHAT_BUDGET
    include_side_talk = include_side_talk and not tight
    knowledge = store.knowledge()
    plan = claude_export.plan_export(view, knowledge, scope, lecture, budget, include_side_talk, store.events())
    result = claude_export.write_export(view, plan, knowledge, store.events())
    _pending_path(target).unlink(missing_ok=True)  # parts of an older round do not belong to this one
    files = ", ".join(f"{p.name} ({p.stat().st_size // 1000} kB)" for p in result.attach)
    warnings = "".join(f"\n(UniVerse: {w})" for w in plan.warnings)
    if plan.left_out:
        warnings += f"\n(UniVerse: {len(plan.left_out)} more lectures wait for the next round, to keep this one inside the budget.)"
    warnings += f"\n(UniVerse: this round is about {result.tokens:,} tokens to read.)"
    return result.prompt + REPLY_NOTE.format(subject=target.name, files=files) + warnings


def read_material(subject: str, file: str, offset: int = 0) -> str:
    folder = _latest_export(_subject(subject)) / "attach"
    path = folder / Path(file).name
    if not path.is_file():
        names = ", ".join(p.name for p in sorted(folder.glob("*.md")))
        raise ToolError(f'No file "{file}" in the latest export. Files: {names}.')
    text = path.read_text(encoding="utf-8")
    offset = max(0, int(offset))
    chunk = text[offset : offset + CHUNK]
    end = offset + len(chunk)
    tail = f"\n\n[done: end of {path.name}]" if end >= len(text) else f"\n\n[more: call read_material again with offset {end}, {len(text) - end} characters left]"
    return chunk + tail


def _pending_path(subject) -> Path:
    return subject.claude_dir / PENDING_FILE


def _issues(checked) -> str:
    lines = [f"- {i.level} line {i.line} {i.record}: {i.message}" for i in checked.issues[:40]]
    if len(checked.issues) > 40:
        lines.append(f"- … and {len(checked.issues) - 40} more.")
    return "\n".join(lines)


def submit_reply(subject: str, records: str) -> str:
    from .services.claude_reply import check_reply, follow_up_prompt, parse_reply, repair_prompt
    from .services.study_store import StudyStore

    target = _subject(subject)
    pending = _pending_path(target)
    parsed = parse_reply(records)
    if not parsed.records:
        raise ToolError("No records in this: send JSON Lines, one record per line, starting with a head record.")
    if not parsed.finished and not parsed.truncated:  # a part that ends with "more":true
        pending.parent.mkdir(parents=True, exist_ok=True)
        with pending.open("a", encoding="utf-8") as out:
            out.write(records.rstrip("\n") + "\n")
        return f"Part kept ({len(parsed.records)} records). Send the next part; the last one ends with \"more\":false."
    text = (pending.read_text(encoding="utf-8") if pending.exists() else "") + records
    parsed = parse_reply(text)
    view = _load(target)
    store = StudyStore(target)
    checked = check_reply(parsed, view, store.known_ids())
    summary = store.merge(checked, text, view)
    pending.unlink(missing_ok=True)
    out = ["Saved in UniVerse.", summary.describe()]
    if checked.issues:
        out += ["", f"{len(checked.errors)} errors, {len(checked.warnings)} warnings:", _issues(checked)]
    for request in (repair_prompt(checked), follow_up_prompt(checked)):
        if request:
            out += ["", "Next, from UniVerse:", request]
    if not checked.errors and not checked.uncovered:
        out += ["", "Nothing left to fix. The student sees the result in UniVerse (reopen the subject if it is open)."]
    return "\n".join(out)


def weak_spot_round(subject: str, kind: str = "questions") -> str:
    from .services import claude_export
    from .services.study_store import StudyStore

    target = _subject(subject)
    store = StudyStore(target)
    knowledge = store.knowledge()
    if not knowledge.objectives:
        raise ToolError("This subject has no objectives yet: do a start_round first.")
    build = {"questions": claude_export.tutor_questions_prompt, "session": claude_export.tutor_session_prompt}.get(kind)
    if build is None:
        raise ToolError('kind is "questions" or "session".')
    note = TUTOR_NOTE.format(subject=target.name)
    return build(_load(target), knowledge, store.events(), max_chars=STUDY_CHARS - len(note)) + note


def study(subject: str, mode: str = "auto", minutes: int | None = None) -> str:
    """A study session in one of the exam modes, with a fixed checklist from the practice data."""
    from .services import study_modes
    from .services.study_store import StudyStore

    target = _subject(subject)
    store = StudyStore(target)
    if not store.knowledge().objectives:
        raise ToolError("This subject has no objectives yet: do a start_round first.")
    try:
        return study_modes.start(target, _load(target), store, mode, minutes, max_chars=STUDY_CHARS)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc


def start_session(subject: str, mode: str = "auto", minutes: int | None = None, style: str = "") -> str:
    """The one entry for live tutoring: profile, exam, plan, open question, warm-up, checklist."""
    from .services import session_brief
    from .services.study_store import StudyStore

    target = _subject(subject)
    store = StudyStore(target)
    if not store.knowledge().objectives:
        raise ToolError("This subject has no objectives yet: do a start_round first.")
    try:
        return session_brief.build(target, _load(target), store, mode, minutes, max_chars=STUDY_CHARS, style=style)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc


def log_question(subject: str, objective: str, question: str) -> str:
    from .services import session_brief
    from .services.study_store import StudyStore

    target = _subject(subject)
    store = StudyStore(target)
    try:
        return session_brief.log_question(store, store.knowledge(), objective, question)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc


def profile_get(subject: str = "") -> str:
    from .services import profile

    return profile.render(_subject(subject) if subject else None)


def profile_update(scope: str = "global", patch: dict | None = None, reason: str = "", proposed_by: str = "student",
                   subject: str = "", confirm: str = "", reject: str = "") -> str:
    from .services import profile

    target = _subject(subject) if subject else None
    try:
        if confirm or reject:
            return profile.decide(confirm or reject, accept=bool(confirm), subject=target)
        return profile.update(scope, patch or {}, reason, proposed_by, target)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc


def plan_get(subject: str, detail: bool = False) -> str:
    from .services import plan
    from .services.study_store import StudyStore

    target = _subject(subject)
    store = StudyStore(target)
    return plan.render(plan.build(target, _load(target), store.knowledge(), store.events()), detail=detail, max_chars=STUDY_CHARS)


def plan_update(subject: str, order: list | None = None, status: dict | None = None, log: str = "",
                add_dauerbrenner: list | None = None, remove_dauerbrenner: list | None = None, unskip: list | None = None) -> str:
    from .services import plan
    from .services.study_store import StudyStore

    target = _subject(subject)
    try:
        return plan.update(target, StudyStore(target).knowledge(), order, status, log, add_dauerbrenner, remove_dauerbrenner, unskip)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc


def log_answer(
    subject: str, objective: str, question: str, answer: str, score: float, confidence: str = "", hints: int = 0,
    assisted: str = "", error_types: list | None = None, term_mixup: dict | None = None, confused_with: str = "",
) -> str:
    """One answer of a study session, saved at once, with what is still open."""
    from .services import study_modes
    from .services.study_store import StudyStore

    target = _subject(subject)
    try:
        return study_modes.log(target, StudyStore(target), objective, question, answer, score, confidence, hints, assisted=assisted,
                               error_types=error_types, term_mixup=term_mixup, confused_with=confused_with)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc


def log_signal(subject: str, signal: str, objective: str = "", topic: str = "", note: str = "", patch: dict | None = None) -> str:
    from .services import didactics
    from .services.study_store import StudyStore

    target = _subject(subject)
    store = StudyStore(target)
    try:
        return didactics.record_signal(store, target, store.knowledge(), signal, objective, topic, note, patch)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc


def key_terms_update(subject: str, objective: str, add: list | None = None, remove: list | None = None, kind: str = "",
                     needs_visual: bool | None = None, has_axes: bool | None = None) -> str:
    from .services import didactics
    from .services.study_store import StudyStore

    target = _subject(subject)
    knowledge = StudyStore(target).knowledge()
    try:
        parts = []
        visual = needs_visual is not None or has_axes is not None
        if add or remove or not (kind or visual):
            parts.append(didactics.update_terms(target, knowledge, objective, add, remove))
        if kind:
            parts.append(didactics.set_kind(target, knowledge, objective, kind))
        if visual:
            parts.append(didactics.set_visual(target, knowledge, objective, needs_visual, has_axes))
        return " ".join(parts)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc


def confusable_update(subject: str, members: list | None = None, distinguishing_feature: str = "", src: str = "", remove: str = "") -> str:
    from .services import didactics
    from .services.study_store import StudyStore

    target = _subject(subject)
    try:
        return didactics.update_confusable(target, StudyStore(target).knowledge(), members, distinguishing_feature, src, remove)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc


# --- material on demand, notes, mock exams, exam facts (phase 4) --------------------------


def _store(subject):
    from .services.study_store import StudyStore

    target = _subject(subject)
    return target, StudyStore(target)


def _tool(call):
    try:
        return call()
    except ValueError as exc:
        raise ToolError(str(exc)) from exc


def get_objective(subject: str, objective: str) -> str:
    from .services import material

    target, store = _store(subject)
    return _tool(lambda: material.get_objective(target, _load(target), store, objective, STUDY_CHARS))


def search_material(subject: str, query: str, kinds: list | None = None, lecture: str = "") -> str:
    from .services import material

    target = _subject(subject)
    return _tool(lambda: material.search(_load(target), query, kinds, lecture))


def get_page(subject: str, page: str, image: bool | None = None) -> list[dict]:
    import pymupdf

    from .services import material

    target = _subject(subject)
    text, document, view_page = _tool(lambda: material.page_text(target, _load(target), page))
    out = [_text(text)]
    if document is not None and (image if image is not None else material.wants_image(view_page)):
        with pymupdf.open(document.path) as pdf:
            pixmap = pdf[view_page.number - 1].get_pixmap(dpi=IMAGE_DPI)
            out.append({"type": "image", "mimeType": "image/jpeg", "data": base64.b64encode(pixmap.tobytes("jpeg", jpg_quality=70)).decode()})
    return out


def flag_question(subject: str, question: str, reason: str, note: str = "") -> str:
    from .services import practice

    target, store = _store(subject)
    if reason not in practice.FLAG_REASONS:
        raise ToolError(f"reason is one of {', '.join(practice.FLAG_REASONS)}")
    if question not in store.knowledge().questions:
        raise ToolError(f"No stored question {question}. A question you wrote yourself needs no flag: correct the score with log_answer.")
    store.flag_question_reason(question, reason, note)
    void = reason in practice.VOID_FLAGS
    return f"Flagged {question} ({reason}): not asked again" + ("; answers to it no longer count." if void else ".") + " Say so plainly to the student."


def mock_exam(subject: str, minutes: int | None = None) -> str:
    from .services import mock_exam as mocks

    target, store = _store(subject)
    return _tool(lambda: mocks.build(target, _load(target), store, minutes))


def grade_mock(subject: str, answers: list | None = None, points: list | None = None, extra_tasks: list | None = None) -> str:
    from .services import mock_exam as mocks

    target, store = _store(subject)
    return _tool(lambda: mocks.grade(target, store, _load(target), answers, points, extra_tasks))


def save_note(subject: str, kind: str, title: str, md: str, svg: str = "", objectives: list | None = None, source: str = "", date: str = "") -> str:
    from .services import notes

    return _tool(lambda: notes.save(_subject(subject), kind, title, md, svg, objectives, source, date))


def list_notes(subject: str, kind: str = "", read: str = "") -> str:
    from .services import notes

    target = _subject(subject)
    if read:
        kind_part, _, slug = read.partition("/")
        return _tool(lambda: notes.read(target, kind_part, slug))
    return notes.render_list(target, kind)


def cheatsheet_update(subject: str, page: int | None = None, title: str = "", md: str = "", objectives: list | None = None,
                      checked: bool | None = None, pages_allowed: int | None = None, note: str = "") -> str:
    from .services import notes

    target, store = _store(subject)
    return _tool(lambda: notes.update_cheatsheet(target, store.knowledge(), page, title, md, objectives, checked, pages_allowed, note))


def set_exam_facts(subject: str, facts: dict, source: str = "", status: str = "confirmed_by_student") -> str:
    from .services import exam_facts

    return _tool(lambda: exam_facts.update(_subject(subject), facts, source, status))



# --- the lecturer's rules and the same tutor in every chat (F1, K1) ---------------------------


def lecturer_profile_update(subject: str, lecturer: str = "", values: dict | None = None, evidence: str = "", proposed_by: str = "student",
                            confirm: list | None = None, reject: list | None = None) -> str:
    from .services import lecturer_profile

    target = _subject(subject)
    view = _load(target)
    reply = _tool(lambda: lecturer_profile.update(target, view, lecturer, values or {}, evidence, proposed_by, confirm, reject))
    return reply + "\n\n" + lecturer_profile.render(target, view)


def session_summary(subject: str, explained: str, worked: str = "", density: str = "", open_points: str = "", model: str = "",
                    rating: str = "", aborted: bool = False) -> str:
    from .services import continuity

    _, store = _store(subject)
    return _tool(lambda: continuity.summarize(store, explained, worked, density, open_points, model, rating, aborted))


def style_example(subject: str, kind: str, text: str, note: str = "") -> str:
    from .services import continuity

    return _tool(lambda: continuity.add_style_example(_subject(subject), kind, text, note))


def onboarding(answers: dict, subject: str = "") -> str:
    """R2: the new student's 3–4 answers, saved once; no prior knowledge puts the subject into mode NEW."""
    from .services import didactics, profile
    from .services.study_store import StudyStore

    target = _subject(subject) if subject else None
    reply = _tool(lambda: profile.apply_onboarding(answers or {}, target))
    if target is not None and profile.PRIOR.get(str((answers or {}).get("prior") or "").strip().casefold()) == "none":
        store = StudyStore(target)
        reply += " " + _tool(lambda: didactics.record_signal(store, target, store.knowledge(), "no_prior_knowledge", note="onboarding"))
    return reply


# --- filtering side talk -------------------------------------------------------

SORT_BATCH = 150  # transcript lines per segments_to_sort call
SORT_PROMPT = """Sort these lecture transcript lines for the student. Each line is "id [time] speaker: text".
Give every line a category: lecture (course content), question (a student asks), answer (the reply to a question),
off_topic (private chatter, breaks, organisation, jokes, anything unrelated to the course). Set "exam": true where the
lecturer signals that it matters for the exam. When in doubt, choose lecture: losing course content is worse than keeping chatter.
Course context: {context}

Reply with submit_sorted (subject "{subject}", lecture "{lecture}"), JSON Lines, one record per line or per run of lines:
{{"id":"S1.12","category":"lecture","exam":false,"reason":"short, optional"}}
{{"from":"S1.13","to":"S1.20","category":"off_topic"}}
Records for runs are fine; every line below must be covered.
If the lecturer states a rule for the exam (definitions, notation, rounding, aids, what comes up or not), also call
lecturer_profile_update with that line's id as evidence and proposed_by claude."""


def _unsorted_lines(lecture, limit: int) -> list[str]:
    from .services import backlog
    from .services.transcriber import Transcript

    lines: list[str] = []
    for t_no, path in enumerate(lecture.transcripts(), start=1):
        if len(lines) >= limit:
            break
        if not backlog.needs_sorting(path):
            continue
        for index, seg in enumerate(Transcript.load(path).segments):
            if not seg.category and seg.source in backlog.UNSORTED_SOURCES and len(lines) < limit:
                minutes, seconds = divmod(int(seg.start), 60)
                speaker = f" {seg.speaker}:" if seg.speaker else ""
                lines.append(f"S{t_no}.{index} [{minutes}:{seconds:02d}]{speaker} {seg.text.strip()}")
    return lines


def _lectures_to_sort(target) -> list:
    from .config import Settings
    from .services import backlog

    ignored = set(Settings.load().work_ignored)
    found = []
    for lecture in target.lectures():
        try:
            names = {p.stem: p for p in lecture.transcripts()}
        except OSError:
            continue
        if any(backlog.needs_sorting(p) and backlog.sort_key(lecture, stem) not in ignored for stem, p in names.items()):
            found.append(lecture)
    return found


def segments_to_sort(subject: str, lecture: str = "", max_lines: int = SORT_BATCH) -> str:
    """Transcript lines nobody has sorted yet, with the instructions to sort out side talk."""
    from .services import relevance

    target = _subject(subject)
    waiting = _lectures_to_sort(target)
    if lecture:
        waiting = [l for l in waiting if lecture.casefold() in (l.name.casefold(), l.path.name.casefold())]
    if not waiting:
        return f"Nothing to sort in {target.name}: every transcript line has a category."
    chosen = waiting[0]
    lines = _unsorted_lines(chosen, max(1, min(int(max_lines), 400)))
    head = SORT_PROMPT.format(subject=target.name, lecture=chosen.name, context=relevance.course_context(chosen, 600))
    more = f"\n{len(waiting) - 1} more lecture(s) wait after this one." if len(waiting) > 1 else ""
    return f"{head}\n\n" + "\n".join(lines) + more


def submit_sorted(subject: str, lecture: str, records: str) -> str:
    """Apply category records to a lecture's transcripts; lines the student sorted by hand stay."""
    from .services import relevance

    target = _subject(subject)
    chosen = next((l for l in target.lectures() if lecture.casefold() in (l.name.casefold(), l.path.name.casefold())), None)
    if chosen is None:
        raise ToolError(f'No lecture "{lecture}" in {target.name}.')
    labels, bad = [], 0
    for line in records.splitlines():
        line = line.strip().strip("`")
        if not line or line == "json":
            continue
        try:
            record = json.loads(line)
        except ValueError:
            bad += 1
            continue
        if isinstance(record, dict) and record.get("category") in relevance.CATEGORIES:
            labels.append(record)
        else:
            bad += 1
    if not labels:
        raise ToolError('No usable records. One JSON object per line, e.g. {"id":"S1.3","category":"off_topic"}.')
    changed = relevance.apply_labels(chosen, labels, "claude")
    left = len(_unsorted_lines(chosen, 10_000))
    note = f" {bad} line(s) were not valid records." if bad else ""
    return f"Saved {changed} line(s) in {chosen.name}.{note} {left} line(s) in this lecture are still unsorted." + (" Call segments_to_sort again." if left else "")


def _work(view) -> tuple[list[tuple[object, int]], list[tuple[object, int]]]:
    """``(missing, weak)``: pages without Markdown, and converted pages whose Markdown does not
    match the PDF's own text. A scan has nothing to compare with, so it never counts as weak,
    nor does a page Claude already failed on :data:`~pdf_conversion.MAX_ATTEMPTS` times."""
    from .services import pdf_conversion

    accepted = {
        (key, n) for key, pages in pdf_conversion.claude_pages(view.subject).items()
        for n, record in pages.items() if record.get("status") in pdf_conversion.SETTLED
    }
    missing, weak = [], []
    for document in view.documents:
        if document.excluded:
            continue
        done = pdf_conversion.load_pages(view.subject, document.key)
        missing += [(document, n) for n in range(1, document.page_count + 1) if n not in done and (document.key, n) not in accepted]
        weak += [
            (document, p.number) for p in document.pages
            if p.converted and p.check is not None and not p.check.scanned and not p.check.ok and (document.key, p.number) not in accepted
        ]
    return missing, weak


def _for_claude(view) -> tuple[list[tuple[object, int, str]], int]:
    """What only Claude can do, and how many pages this Mac converts by itself. With the local
    converters installed the app catches up on missing pages in the background, so Claude only
    gets the pages they got wrong; without them, everything missing. Pages Claude already tried
    come after all the others, so one it cannot get right never blocks the rest."""
    from .config import Settings
    from .services import backlog, local_conversion, pdf_conversion

    settings = Settings.load()
    ignored = set(settings.work_ignored)  # left out in the work overview
    missing, weak = _work(view)
    missing = [(d, n) for d, n in missing if backlog.pdf_key(view.subject, d.key) not in ignored]
    weak = [(d, n) for d, n in weak if backlog.pdf_key(view.subject, d.key) not in ignored]
    if local_conversion.installed() and settings.pdf_handler == "local":
        hand = [(d, n) for d, n in missing if backlog.HANDWRITTEN in d.tags]  # scans of handwriting are always Claude's
        todo, local = [(d, n, "missing") for d, n in hand] + [(d, n, "weak") for d, n in weak], len(missing) - len(hand)
    else:
        todo, local = [(d, n, "missing") for d, n in missing] + [(d, n, "weak") for d, n in weak], 0
    records = pdf_conversion.claude_pages(view.subject)
    todo.sort(key=lambda item: records.get(item[0].key, {}).get(item[1], {}).get("attempts", 0))  # stable: file order otherwise
    return todo, local


def _accepted_note(view, brief: bool = False) -> str:
    from .services import pdf_conversion

    by_key = {d.key: d.ref for d in view.documents}
    records = pdf_conversion.claude_pages(view.subject)

    def pages(status: str, detail: str) -> list[str]:
        return [
            f"{by_key.get(key, key)} p.{n} ({record.get(detail) or 'does not match the PDF'})"
            for key, found in records.items() for n, record in sorted(found.items()) if record.get("status") == status
        ]

    accepted, skipped = pages(pdf_conversion.ACCEPTED_WITH_WARNING, "warning"), pages(pdf_conversion.SKIPPED, "reason")
    if brief:
        if not (accepted or skipped):
            return ""
        return f"Data gaps: {len(accepted)} pages accepted with a warning (e.g. numbers missing), {len(skipped)} skipped; check a cited page against the original. List: next_step with details true."
    return "\n".join(filter(None, [
        f"Accepted with a warning, not served again: {', '.join(accepted)}." if accepted else "",
        f"Skipped, keeping their earlier conversion: {', '.join(skipped)}." if skipped else "",
    ]))


def _record_submission(subject, view, submitted: list[tuple[int, int, str]], accept_partial: bool) -> None:
    """Counts each submitted page that still fails its check. After
    :data:`~pdf_conversion.MAX_ATTEMPTS` failures, or at once with ``accept_partial``, the page
    is accepted with a warning and keeps the best of Claude's submissions."""
    from .services import pdf_conversion

    records = pdf_conversion.claude_pages(subject)
    by_number = {d.number: d for d in view.documents}
    restore: dict[object, dict[int, str]] = {}
    for number, page, body in {(n, p): (n, p, b) for n, p, b in submitted}.values():  # a page stamped twice: the last one was saved
        document = by_number.get(number)
        view_page = document.page(page) if document else None
        if view_page is None or view_page.check is None:
            continue
        check = view_page.check
        pages = records.setdefault(document.key, {})
        if check.ok or check.scanned:
            pages.pop(page, None)
            continue
        record = pages.setdefault(page, {"attempts": 0, "status": pdf_conversion.OPEN})
        score = list(pdf_conversion.check_score(check))
        if "best" in record and record.get("score", []) > score:
            restore.setdefault(document, {})[page] = record["best"]  # an earlier submission of Claude's was closer
        else:
            record.update(best=body, score=score, warning=check.describe())
        record["attempts"] += 1
        if record["attempts"] >= pdf_conversion.MAX_ATTEMPTS or accept_partial:
            record["status"] = pdf_conversion.ACCEPTED_WITH_WARNING
    for document, pages in restore.items():
        stored = pdf_conversion.load_pages(subject, document.key) | pages
        pdf_conversion.save_pages(subject, document.key, document.title, document.ref, stored)
    pdf_conversion.save_claude_pages(subject, records)


def _needs_image(view_page, page, tight: bool) -> bool:
    from .services import local_conversion

    kind = local_conversion.classify(page)
    raw = view_page.raw_text.strip() if view_page else ""
    visual = bool(view_page and view_page.visual)
    pictured = bool(view_page and "![" in view_page.markdown)  # a converter found a picture on it, whose text the PDF's may lack
    return kind == local_conversion.SCAN or not raw or (not tight and (visual or pictured or kind in (local_conversion.MATH, local_conversion.TABLE)))


def _page_entry(document, number: int, why: str, page, tight: bool) -> list[dict]:
    """The cheapest form that is still enough: a page whose PDF text says it all goes as text
    (a few hundred tokens), only scans, formulas, tables and figures as an image (about a
    thousand). With ``tight`` only a page without usable text goes as an image."""
    from .services import pdf_conversion, pdf_tools

    view_page = document.page(number)
    raw = view_page.raw_text.strip() if view_page else ""
    as_image = _needs_image(view_page, page, tight)
    stamp = pdf_conversion.stamp(document.ref, number)
    head = stamp
    if why == "weak" and view_page and view_page.check:
        head += f"  (the earlier conversion does not match the PDF: {view_page.check.describe()})"
        where = _where_numbers(page, view_page.check.missing_numbers)
        if where:
            head += f"\nWhere the missing numbers are: {where}. If one is not on the page, call skip_page."
    if note_scans_tag(document):
        head += ("  (my handwritten notes, scanned: transcribe the handwriting word for word, formulas in LaTeX, sketches as "
                 "[Figure: …]; mark what you cannot read as [unleserlich]; a note like \"kommt dran!\" is an exam signal)")
        as_image = True
    entry = [_text(head)]
    if as_image:
        pixmap = page.get_pixmap(dpi=TIGHT_DPI if tight else IMAGE_DPI)
        entry.append({"type": "image", "mimeType": "image/jpeg", "data": base64.b64encode(pixmap.tobytes("jpeg", jpg_quality=70)).decode()})
    else:
        entry.append(_text(f"No image needed: the PDF's own text of this page follows, word for word. Turn it into the page's Markdown.\n```\n{raw}\n```"))
    if as_image and raw:  # words hidden under a figure are in the text layer only, and the check looks for them
        entry.append(_text(f"Text layer (may include text hidden under figures), word for word:\n```\n{raw}\n```"))
    covered = pdf_tools.hidden_text(page)
    if covered:
        entry.append(_text(f"Covered by a shape, not visible, and not checked; leave it out: {covered[:300]}"))
    if why == "weak" and view_page and view_page.markdown:
        entry.append(_text(f"The earlier Markdown, to correct:\n```markdown\n{view_page.markdown.strip()}\n```"))
    return entry


def note_scans_tag(document) -> bool:
    from .services import note_scans

    return note_scans.TAG in (document.tags or ())


def _region(rect, page_rect) -> str:
    x = (rect.x0 + rect.x1) / 2 / (page_rect.width or 1)
    y = (rect.y0 + rect.y1) / 2 / (page_rect.height or 1)
    if y < 0.1 or y > 0.9:
        return "header" if y < 0.1 else "footer"
    row = "top" if y < 1 / 3 else "bottom" if y > 2 / 3 else "middle"
    column = "left" if x < 1 / 3 else "right" if x > 2 / 3 else "centre"
    return f"{row} {column}"


def _where_numbers(page, numbers: tuple[str, ...]) -> str:
    """Each missing number's place on the page, so it can be looked for: "2940 bottom right"."""
    from .services import pdf_tools

    hidden = pdf_tools._hidden_boxes(page)
    found = []
    for number in numbers[:6]:
        rects = page.search_for(number)
        if not rects:
            continue
        rect = rects[0]
        under = " (covered by a shape)" if pdf_tools._span_hidden(rect, hidden) else ""
        found.append(f"{number} {_region(rect, page.rect)}{under}")
    return ", ".join(found)


def pages_to_convert(subject: str, max_pages: int = PAGES_PER_CALL, tight: bool = False) -> list[dict]:
    import pymupdf

    from .services import pdf_conversion

    from .services import note_scans

    target = _subject(subject)
    filed = note_scans.collect(target)  # scans from the iPhone that landed in the inbox
    view = _load(target)
    todo, local = _for_claude(view)
    local_note = ("Filed from the scan inbox: " + "; ".join(filed) + ". ") if filed else ""
    local_note += f"{local} pages are being converted on this Mac by UniVerse itself (it catches up in the background while it runs); leave those alone." if local else ""
    if not todo:
        return [_text(" ".join(filter(None, ["Nothing for you to convert.", local_note])))]
    count = max(1, min(int(max_pages), MAX_PAGES_PER_CALL))
    batch = todo[:count]  # across files: one file's last page does not end the batch
    content = [_text(pdf_conversion.PROMPT)]
    for document in dict.fromkeys(d for d, _n, _why in batch):
        with pymupdf.open(document.path) as pdf:
            for _d, number, why in (item for item in batch if item[0] is document):
                content += _page_entry(document, number, why, pdf[number - 1], tight)
    note = f"\n{len(todo)} pages are open for you, these {len(batch)} included. {local_note}".rstrip()
    content.append(_text(CONVERT_NOTE.format(subject=target.name) + note))
    return content


def submit_converted(subject: str, markdown: str, accept_partial: bool = False) -> str:
    from .services import pdf_conversion

    target = _subject(subject)
    submitted, _preamble = pdf_conversion.parse_converted(markdown)
    report = pdf_conversion.import_converted(_load(target), markdown)
    _record_submission(target, _load(target), submitted, accept_partial)
    view = _load(target)
    left, local = _for_claude(view)
    accepted = _accepted_note(view)
    return f"{report.summary()}\n{len(left)} pages are open for you" + (f", {local} more for the converters on this Mac." if local else ".") + (f"\n{accepted}" if accepted else "")


_STAMP = re.compile(r"\[*\s*(?:\S+\s+)?(\S+)\s+p\.?\s*(\d+)\s*\]*")


def skip_page(subject: str, stamp: str, reason: str = "") -> str:
    """Takes one page out of the queue for good, keeping whatever conversion it has: for a page
    whose check cannot be met, such as a number that is in the PDF's text but not on the page."""
    from .services import pdf_conversion

    target = _subject(subject)
    match = _STAMP.fullmatch(stamp.strip())
    if not match:
        raise ToolError(f'"{stamp}" is not a page stamp; use one like [[SL07 p.45]].')
    ref, number = match.group(1), int(match.group(2))
    view = _load(target)
    document = next((d for d in view.documents if d.ref.casefold() == ref.casefold()), None)
    if document is None or not 1 <= number <= document.page_count:
        raise ToolError(f"No page {ref} p.{number} in {target.name}.")
    records = pdf_conversion.claude_pages(target)
    record = records.setdefault(document.key, {}).setdefault(number, {"attempts": 0})
    record.update(status=pdf_conversion.SKIPPED, reason=" ".join(reason.split()) or "skipped by Claude")
    pdf_conversion.save_claude_pages(target, records)
    left, local = _for_claude(_load(target))
    return f"Skipped {document.ref} p.{number}; its earlier conversion stays. {len(left)} pages are open for you."


def undo_last_import(subject: str) -> str:
    from .services.study_store import StudyStore

    return "The last import is undone." if StudyStore(_subject(subject)).undo_last_import() else "Nothing to undo."


# --- which model for which step ----------------------------------------------

# (model, why): the cheapest Claude that does the step well. Families, not versions, so it stays true.
MODELS = {
    "text pages": ("Haiku", "copying page text into Markdown is simple work"),
    "image pages": ("Sonnet", "reading formulas, tables and figures from images needs a good eye, not the biggest model"),
    "round": ("Opus", "objectives, questions and sources: a careful first answer saves fix-up rounds that cost more"),
    "round tight": ("Sonnet", "a smaller round that still holds up when the limit is scarce"),
    "tutor": ("Sonnet", "questions and tutoring on topics that are already worked out"),
    "nothing": ("Haiku", "nothing heavy is waiting"),
}

TIP_HOW = "Switch with the model menu under the message box; a new chat is not needed."


def _advice(step: str, events: list | None = None) -> str:
    model, why = MODELS[step]
    if step == "tutor" and events:
        from .services import continuity

        if better := continuity.better_model(events):
            model, why = better
    return f"Recommended model: {model}, because {why}. {TIP_HOW}"


def _sorting_note(target) -> str:
    from .config import Settings

    if Settings.load().sort_handler != "mcp":
        return ""
    waiting = _lectures_to_sort(target)
    if not waiting:
        return ""
    names = ", ".join(l.name for l in waiting)
    return f"Sorting side talk is yours (the student chose Claude): {len(waiting)} lecture(s) with unsorted lines ({names}). Use segments_to_sort and submit_sorted first; it is cheap (Haiku is enough)."


def next_step(subject: str, tight: bool = False, details: bool = False) -> str:
    """What to do next for a subject, and which model fits it. Pages taken out of the queue
    (accepted with a warning, or skipped) are named at the end while there is material to
    process or ``details`` asks for them; otherwise they are one line, so studying stays quiet."""
    step = _next_step(subject, tight)
    sorting = _sorting_note(_subject(subject))
    if sorting:
        step = f"{sorting}\n{step}"
    view = _load(_subject(subject))
    studying = ": Everything is processed." in step  # nothing to convert or process: quiet
    settled = _accepted_note(view, brief=studying and not details)
    return f"{step}\n{settled}" if settled else step


def _next_step(subject: str, tight: bool) -> str:
    import pymupdf

    from .services import claude_export
    from .services.study_store import StudyStore

    target = _subject(subject)
    view = _load(target)
    todo, local = _for_claude(view)
    local_note = f" ({local} more pages are being converted on this Mac; nothing to do about them.)" if local else ""
    if todo:
        images = tokens = 0
        for document in dict.fromkeys(d for d, _n, _w in todo):
            with pymupdf.open(document.path) as pdf:
                for d, n, _w in todo:
                    if d is document:
                        image = _needs_image(document.page(n), pdf[n - 1], tight)
                        images += image
                        page = document.page(n)
                        tokens += (IMAGE_TOKENS if image else 0) + len(page.raw_text if page else "") // 4 * (1 + bool(page and page.markdown)) + PAGE_REPLY_TOKENS
        step = "image pages" if images else "text pages"
        round_model = MODELS["round tight" if tight else "round"][0]
        what = f"{len(todo)} PDF pages for pages_to_convert, {images} of them as images, about {tokens:,} tokens."
        if all(why == "weak" for _d, _n, why in todo):  # converted already, just not exactly: worth it, not needed
            what += f" Optional: they are converted already, only not exactly. To save the limit, skip them and go straight to the study round (best with {round_model})."
        return f"Next for {target.name}: {what}{local_note}\n{_advice(step)}\nAfter that: a study round (start_round), best with {round_model}."
    store = StudyStore(target)
    knowledge = store.knowledge()
    budget = TIGHT_BUDGET if tight else claude_export.CHAT_BUDGET
    plan = claude_export.plan_export(view, knowledge, "next", "", budget, False, store.events())
    if plan.lectures:
        names = ", ".join(l.name for l in plan.lectures)
        what = f"A study round with start_round{' (tight: true)' if tight else ''}: {names}, about {plan.tokens:,} tokens to read." + local_note
        return f"Next for {target.name}: {what}\n{_advice('round tight' if tight else 'round')}"
    if knowledge.objectives:
        from datetime import datetime

        from .services import practice, study_modes

        cards = practice.replay(knowledge, store.events())
        mode, why = study_modes.recommend(knowledge, cards, datetime.now(), claude_export._exam_date(view))
        what = (
            f"Everything is processed. Study: call start_session with mode {mode} ({study_modes.MODES[mode].name}), because {why}. "
            "Other modes: learn, gaps, review, mock, final; or weak_spot_round for new questions in the app." + local_note
        )
        return f"Next for {target.name}: {what}\n{_advice('tutor', StudyStore(target).events())}"
    return f"Next for {target.name}: nothing to do yet; add slides or recordings in UniVerse first.{local_note}\n{_advice('nothing')}"


def todos(tight: bool = False) -> str:
    """next_step for every subject in one call, the nearest exam first: the autopilot's plan."""
    subjects = sorted(_workspace().active_subjects(), key=lambda s: (not s.exam.get("date"), s.exam.get("date") or "", s.name.lower()))
    if not subjects:
        return "No subjects yet. Create one in UniVerse first."
    blocks = []
    for subject in subjects:
        exam = f" (exam {subject.exam['date']})" if subject.exam.get("date") else ""
        try:
            text = next_step(subject.name, tight)
        except ToolError as exc:
            text = str(exc)
        blocks.append(f"## {subject.name}{exam}\n{text}")
    return "\n\n".join(blocks)


AUTOPILOT_PROMPT = """Arbeite in UniVerse alle offenen To-dos ab, selbstständig und Schritt für Schritt, über den Connector „universe“. {limit}

Ablauf:
1. Rufe einmal todos auf{tight_arg}. Das ist dein Plan: Fächer mit naher Prüfung zuerst.
2. Sag mir in einem Satz, welches Modell für den Großteil passt und wie ich wechsle. Warte nicht auf meine Antwort, fang direkt an.
3. Pro Fach, in dieser Reihenfolge:
   a. PDF-Seiten mit pages_to_convert / submit_converted, bis keine mehr kommen. Seiten, die todos „Optional“ nennt: {optional}
   b. Eine Lernrunde: start_round{tight_arg}, lies jede Datei genau einmal mit read_material, schicke die Antwort in Teilen mit submit_reply. Behebe, was submit_reply meldet, höchstens zwei Korrekturrunden, dann weiter.
   c. Danach next_step für das Fach. Kommt noch eine Lernrunde, mach sie, solange der Platz in diesem Chat reicht (siehe unten).{tutor}
4. Ein Werkzeugfehler: einmal wiederholen, sonst das Fach überspringen und am Ende nennen.
{agents}
Sparsam arbeiten:
- Nach jedem fertigen Schritt nur eine kurze Zeile, z. B. „BWL: 12 Seiten umgewandelt“ oder „Marketing L02: 14 Lernziele, 30 Fragen“. Fasse das Material nicht für mich zusammen und erkläre nichts, was ich nicht gefragt habe.
- Lies nichts doppelt und rufe todos nicht erneut auf; next_step reicht.
- Alles wird sofort in UniVerse gespeichert. Wird dieser Chat lang (ungefähr nach 100.000 gelesenen Tokens, also meist nach einer großen Lernrunde), hör nach dem laufenden Schritt auf und schreib: „Weiter in einem neuen Chat mit demselben Prompt.“ Ein neuer Chat ist günstiger als ein voller.
- Wechselt das passende Modell (z. B. Sonnet für Seiten, Opus für Lernrunden), sag es in einer Zeile und mach weiter.

Zum Schluss eine kurze Tabelle: Fach | erledigt | noch offen."""

LIMIT_SCARCE = "Mein Nutzungslimit ist knapp: so wenig Tokens wie möglich."

AGENTS = """
Mit Subagents (nur wenn du welche starten kannst, z. B. in Claude Code oder Cowork; sonst alles selbst wie oben):
- Du bist der Koordinator: Du rufst todos auf und verteilst. Jedes Fach mit offenen To-dos bekommt einen eigenen Subagent, der Schritt 3 und 4 für genau dieses Fach erledigt. Höchstens 3 laufen gleichzeitig, die mit der nächsten Prüfung zuerst; wird einer fertig, startet das nächste Fach.
- Zwei Subagents arbeiten nie am selben Fach. Fächer mit nur einem kleinen Schritt (unter etwa 5.000 Tokens) machst du selbst, ein Subagent lohnt sich dafür nicht.
- Jeder Subagent bekommt: den Fachnamen, die Schritte 3 und 4 von oben, die Regeln unter „Sparsam arbeiten“, und das Modell, das todos für das Fach empfiehlt (Seiten: das günstigere, Lernrunden: das stärkere), wenn du das Modell wählen kannst.
- Ein Subagent liest das Material selbst; du liest es nicht mit. Er meldet nur eine Zeile zurück: „Fach: erledigt … / noch offen …“. Fehler meldet er, statt das Fach endlos zu wiederholen.
- Du wartest, bis alle fertig sind, und schreibst dann die Tabelle.
"""


# --- MCP ---------------------------------------------------------------------

_SUBJECT = {"type": "string", "description": "The subject's name, as list_subjects shows it."}
ERROR_TYPES = ("begriff", "konzept", "verwechslung", "rechnung", "einheit_vorzeichen", "unvollstaendig", "struktur", "formal")

TOOLS: dict[str, tuple[Callable, str, dict, list[str]]] = {
    "list_subjects": (list_subjects, "The student's subjects in UniVerse, with lectures, objectives, questions and exam date.", {}, []),
    "todos": (
        todos,
        "Every subject's next step in one call, the nearest exam first, each with the fitting model and a token estimate. "
        "The plan for working through everything.",
        {"tight": {"type": "boolean", "description": "The student's usage limit is scarce."}},
        [],
    ),
    "next_step": (
        next_step,
        "What to do next for a subject (convert pages, a study round, or which study mode) and which Claude model fits it. "
        "Call it before processing new material. When the student just wants to study a subject, call start_session instead. "
        "Mention the model in one line only if you are not the recommended one.",
        {
            "subject": _SUBJECT,
            "tight": {"type": "boolean", "description": "The student's usage limit is scarce."},
            "details": {"type": "boolean", "description": "List every page accepted with a warning or skipped (data gaps) instead of a one-line count."},
        },
        ["subject"],
    ),
    "start_round": (
        start_round,
        "Starts a study round for a subject, like Export in the Claude tab: writes the Markdown export and returns the full "
        "prompt with the instructions and the file names. Follow that prompt; read the files with read_material and send "
        "the reply with submit_reply.",
        {
            "subject": _SUBJECT,
            "scope": {"type": "string", "enum": ["next", "all", "lecture"], "description": "next: what has not been processed yet (default); all; one lecture."},
            "lecture": {"type": "string", "description": "For scope lecture: its name or ref, e.g. L03."},
            "include_side_talk": {"type": "boolean", "description": "Also send lines sorted out as side talk, to check them."},
            "long_context": {"type": "boolean", "description": "Plan for a long-context conversation instead of a normal chat."},
            "tight": {"type": "boolean", "description": "The usage limit is scarce: a smaller round (fewer lectures, no side talk); the rest waits for later rounds."},
        },
        ["subject"],
    ),
    "read_material": (
        read_material,
        "One file of the latest export, in chunks of 100,000 characters. Keep calling with next offset until it says done.",
        {"subject": _SUBJECT, "file": {"type": "string", "description": "A file name start_round listed."}, "offset": {"type": "integer", "description": "Where to continue, 0 at first."}},
        ["subject", "file"],
    ),
    "submit_reply": (
        submit_reply,
        "Sends JSON Lines records (the reply format of the prompt) into UniVerse. Parts ending with \"more\":true are kept "
        "until the last part arrives; then everything is checked against the material and saved. Answers with what was "
        "saved and what to fix or add next.",
        {"subject": _SUBJECT, "records": {"type": "string", "description": "JSON Lines: head record, records, end record."}},
        ["subject", "records"],
    ),
    "weak_spot_round": (
        weak_spot_round,
        "Only when the student explicitly asks for new practice questions for the app: a prompt for new questions on their "
        "weakest topics (kind questions), from their practice history; the answer goes back with submit_reply. "
        "Not for studying: to study or be quizzed, call start_session. kind session is the older tutor prompt, kept for compatibility.",
        {"subject": _SUBJECT, "kind": {"type": "string", "enum": ["questions", "session"]}},
        ["subject"],
    ),
    "start_session": (
        start_session,
        "The entry point for studying: call it whenever the student names a subject with \"lernen\", \"auto\", \"weiter\" "
        "or \"abfragen\", and start right away, without listing options or generating question sets. Returns, in one "
        "small brief, the student's learning profile (it overrides your habits), exam facts, the plan with Dauerbrenner, "
        "the question left open in the last chat, a warm-up and the checklist with its sources. Use only UniVerse material "
        "and mark your own additions as yours. Ask with log_question, save each answer with log_answer.",
        {
            "subject": _SUBJECT,
            "mode": {"type": "string", "enum": ["auto", "learn", "gaps", "review", "mock", "final", "dauerbrenner"], "description": "Default auto."},
            "minutes": {"type": "integer", "description": "How long the student has."},
            "style": {
                "type": "string", "enum": ["NEW", "RECALL", "APPLY", "CALC", "CONFUSABLE", "TERMS", "LAST_MINUTE"],
                "description": "Only when the student asks for a way of teaching for all objectives; otherwise each objective gets its own.",
            },
        },
        ["subject"],
    ),
    "log_question": (
        log_question,
        "Notes a question right after you ask it, so a new chat can continue with it if the answer never came. "
        "Then save the answer with log_answer.",
        {
            "subject": _SUBJECT,
            "objective": {"type": "string", "description": "The objective id, e.g. L01-o024."},
            "question": {"type": "string", "description": "The question as you asked it."},
        },
        ["subject", "objective", "question"],
    ),
    "profile_get": (
        profile_get,
        "The student's learning profile (how to teach, ask and grade), merged from defaults, global and subject, with open proposals.",
        {"subject": {"type": "string", "description": "Optional: include that subject's own settings."}},
        [],
    ),
    "onboarding": (
        onboarding,
        "Saves a new student's answers to the onboarding questions in the brief, once: density (minimal, knapp, normal, "
        "ausführlich), presentation (tabellen, fließtext, bilder), language (de, en), prior knowledge in this subject "
        "(keins, etwas, gut; keins starts every objective in mode NEW). Afterwards the profile learns from signals.",
        {
            "answers": {"type": "object", "description": "{density, presentation, language, prior}: only what the student answered."},
            "subject": {"type": "string", "description": "The subject, needed for prior."},
        },
        ["answers"],
    ),
    "profile_update": (
        profile_update,
        "Changes the learning profile. proposed_by student (they asked for it): applies now. proposed_by claude (you "
        "inferred it, e.g. they said \"nicht verstanden\" twice after dense input): saved as a proposal, ask once, then "
        "confirm or reject it by id. patch takes dotted keys, e.g. {\"math.formulas\": \"latex\"}; null removes a value.",
        {
            "scope": {"type": "string", "enum": ["global", "subject"], "description": "global (default) or just this subject."},
            "patch": {"type": "object", "description": "The values to change."},
            "reason": {"type": "string", "description": "Why, in a few words (what the student said or did)."},
            "proposed_by": {"type": "string", "enum": ["student", "claude"]},
            "subject": {"type": "string", "description": "For scope subject, and to find a subject's proposal."},
            "confirm": {"type": "string", "description": "A proposal id the student said yes to."},
            "reject": {"type": "string", "description": "A proposal id the student said no to."},
        },
        [],
    ),
    "plan_get": (
        plan_get,
        "The subject's study plan: topics in an order that builds up, per lecturer, with status from the answers "
        "(✅ recall ≥ 80% and 2 right answers without help, 🟡 started, ⬜ open, ⏭ skipped), Dauerbrenner and the log.",
        {"subject": _SUBJECT, "detail": {"type": "boolean", "description": "Also each objective's status."}},
        ["subject"],
    ),
    "plan_update": (
        plan_update,
        "Sets what the data cannot know: the topic order, a topic's status by hand (skip when the student says it is not "
        "relevant; auto to go back), a one-line log at the end of a block, Dauerbrenner added or removed by hand. "
        "Saving once also retires the old t_lernplan guide.",
        {
            "subject": _SUBJECT,
            "order": {"type": "array", "items": {"type": "string"}, "description": "Topic ids, first to last."},
            "status": {"type": "object", "description": "Topic id → done, started, open, skip or auto."},
            "log": {"type": "string", "description": "What was done in this block, one line."},
            "add_dauerbrenner": {"type": "array", "items": {"type": "string"}},
            "remove_dauerbrenner": {"type": "array", "items": {"type": "string"}},
            "unskip": {"type": "array", "items": {"type": "string"}, "description": "Objectives skipped with log_signal not_relevant, back in."},
        },
        ["subject"],
    ),
    "log_signal": (
        log_signal,
        "Saves what the student just showed about how the teaching lands, and says how to react. not_understood (\"nicht "
        "verstanden\", \"keine ahnung was du willst\"): less dense input for that topic. no_prior_knowledge (\"keine ahnung "
        "von dem fach\"): mode NEW for the subject or topic. too_much (\"zu wirr\"). is_relevant (\"ist das relevant?\"). "
        "not_relevant (\"nicht relevant für die klausur\"): skips the objective or topic, still shown in the plan. objection "
        "(a reasoned objection to your question). used_notes. next (\"weiter\"). presentation (\"mach das grafisch\", "
        "\"formeln schöner\"; pass patch for the profile). fatigue (shorter answers, evening). The same signal on two days "
        "becomes a profile proposal.",
        {
            "subject": _SUBJECT,
            "signal": {"type": "string", "enum": ["not_understood", "no_prior_knowledge", "too_much", "is_relevant", "not_relevant",
                                                  "objection", "used_notes", "next", "presentation", "fatigue"]},
            "objective": {"type": "string", "description": "The objective it is about, if any."},
            "topic": {"type": "string", "description": "The topic, if no objective (no_prior_knowledge without both: the whole subject)."},
            "note": {"type": "string", "description": "The student's words, short."},
            "patch": {"type": "object", "description": "presentation only: the profile change it suggests, e.g. {\"math.formulas\": \"latex\"}."},
        },
        ["subject", "signal"],
    ),
    "key_terms_update": (
        key_terms_update,
        "Sets an objective's key terms: the slide terms an answer must use when the question asks for them (synonyms "
        "and English count). Also its kind (calc, procedure and formula are taught with a worked example). Mix-ups "
        "logged with log_answer term_mixup are added on their own.",
        {
            "subject": _SUBJECT,
            "objective": {"type": "string"},
            "add": {"type": "array", "items": {"type": "object"}, "description": "[{term, synonyms_de[], synonyms_en[], src}]"},
            "remove": {"type": "array", "items": {"type": "string"}, "description": "Terms to drop."},
            "kind": {"type": "string", "enum": ["concept", "list", "model_2x2", "procedure", "formula", "calc", "definition", "auto"]},
            "needs_visual": {"type": "boolean", "description": "Best shown as a picture."},
            "has_axes": {"type": "boolean", "description": "A graph or matrix with axes: draw it for real."},
        },
        ["subject", "objective"],
    ),
    "lecturer_profile_update": (
        lecturer_profile_update,
        "The lecturer's rules, per lecturer: definitions (verbatim, meaning, not_tested), terms_strictness, notation, "
        "solution_style, rounding, units, question_types, aids, emphasis. From the material: proposed_by claude with the "
        "id that says so (R22@7520, EX15.p1), then the student confirms; what the student says: proposed_by student. "
        "In grading these beat the student's taste. Returns the profiles.",
        {
            "subject": _SUBJECT,
            "lecturer": {"type": "string", "description": "The lecturer's name or PR id; empty when the subject has none set."},
            "values": {"type": "object", "description": "Field → value; null removes it."},
            "evidence": {"type": "string", "description": "The id that says so."},
            "proposed_by": {"type": "string", "enum": ["student", "claude"]},
            "confirm": {"type": "array", "items": {"type": "string"}, "description": "Fields the student confirmed."},
            "reject": {"type": "array", "items": {"type": "string"}, "description": "Fields the student rejected."},
        },
        ["subject"],
    ),
    "session_summary": (
        session_summary,
        "At the end of a block, and whenever the chat may end: what you explained, which pictures and analogies worked, "
        "the density that fit, what is open, your model name and the student's verdict (good, ok, bad). The next chat "
        "starts from the last two, so it teaches the same way.",
        {
            "subject": _SUBJECT,
            "explained": {"type": "string"},
            "worked": {"type": "string", "description": "Pictures, analogies, formats that landed."},
            "density": {"type": "string", "description": "How dense the input could be."},
            "open_points": {"type": "string"},
            "model": {"type": "string", "description": "The model you are, e.g. Claude Opus 5.5."},
            "rating": {"type": "string", "enum": ["good", "ok", "bad"]},
            "aborted": {"type": "boolean", "description": "The block broke off."},
        },
        ["subject", "explained"],
    ),
    "style_example": (
        style_example,
        "The student marked a message of yours as good (\"gut so, merken\"): keep it as the template for its kind "
        "(input_question, grading, worked_solution, overview). New chats follow it.",
        {
            "subject": _SUBJECT,
            "kind": {"type": "string", "enum": ["input_question", "grading", "worked_solution", "overview"]},
            "text": {"type": "string", "description": "Your message, as sent."},
            "note": {"type": "string", "description": "What the student liked about it."},
        },
        ["subject", "kind", "text"],
    ),
    "get_objective": (
        get_objective,
        "One objective with everything behind it: its mode and presentation, key terms, confusable pairs, relevance with "
        "the evidence ids, slide excerpts with [[SLxx p.yy]] markers, transcript lines, exam tasks, stems asked before and "
        "the student's wrong answers. Use it instead of reading exports.",
        {"subject": _SUBJECT, "objective": {"type": "string", "description": "The objective id, e.g. L01-o012."}},
        ["subject", "objective"],
    ),
    "search_material": (
        search_material,
        "Finds words in the subject's slides (SL), exams (EX), tasks (TK), other documents (DO), transcripts (R) and notes "
        "(N): each hit with its id and a line of context. Use it instead of grep.",
        {
            "subject": _SUBJECT,
            "query": {"type": "string", "description": "Words that must all occur."},
            "kinds": {"type": "array", "items": {"type": "string", "enum": ["SL", "EX", "TK", "DO", "R", "N"]}},
            "lecture": {"type": "string", "description": "Only this lecture, e.g. L03."},
        },
        ["subject", "query"],
    ),
    "get_page": (
        get_page,
        "One page as Markdown with its data gaps, plus the page image when it has figures, formulas or tables (or pass "
        "image), so you can read axis labels yourself.",
        {
            "subject": _SUBJECT,
            "page": {"type": "string", "description": "Like SL34.p9."},
            "image": {"type": "boolean", "description": "Force the image on or off."},
        },
        ["subject", "page"],
    ),
    "flag_question": (
        flag_question,
        "A stored question is faulty: wrong, ambiguous, not_in_material (answers to it stop counting) or irrelevant (just "
        "not asked again). Use it when the student's reasoned objection holds.",
        {
            "subject": _SUBJECT,
            "question": {"type": "string", "description": "The question id, e.g. q_L03_004."},
            "reason": {"type": "string", "enum": ["wrong", "ambiguous", "not_in_material", "irrelevant"]},
            "note": {"type": "string"},
        },
        ["subject", "question", "reason"],
    ),
    "mock_exam": (
        mock_exam,
        "A mock exam built like the real one (structure from the exam facts, unseen questions, points), keys kept in "
        "UniVerse. Post it in one go; no hints until all answers are in. Then grade_mock.",
        {"subject": _SUBJECT, "minutes": {"type": "integer", "description": "Default: the exam's length."}},
        ["subject"],
    ),
    "grade_mock": (
        grade_mock,
        "Grades the open mock exam in two calls: first answers [{n, answer}] (from the photo or chat; plus extra_tasks "
        "[{n, stem, objective, points, key}] for tasks you wrote), which returns the keys; then points [{n, points, "
        "error_types}], which saves one attempt per task, closes it and keeps the result in the history.",
        {
            "subject": _SUBJECT,
            "answers": {"type": "array", "items": {"type": "object"}},
            "points": {"type": "array", "items": {"type": "object"}},
            "extra_tasks": {"type": "array", "items": {"type": "object"}},
        },
        ["subject"],
    ),
    "save_note": (
        save_note,
        "Keeps what you make while studying in UniVerse, never in a Claude document: overview, concept_map, mnemonic, "
        "formula_sheet, cheatsheet_page, current_affairs (needs source and date). Same kind and title again updates it.",
        {
            "subject": _SUBJECT,
            "kind": {"type": "string", "enum": ["overview", "concept_map", "mnemonic", "formula_sheet", "cheatsheet_page", "current_affairs"]},
            "title": {"type": "string"},
            "md": {"type": "string", "description": "The note as Markdown (LaTeX for formulas)."},
            "svg": {"type": "string", "description": "Optional drawing, the SVG document."},
            "objectives": {"type": "array", "items": {"type": "string"}},
            "source": {"type": "string"},
            "date": {"type": "string"},
        },
        ["subject", "kind", "title", "md"],
    ),
    "list_notes": (
        list_notes,
        "The notes saved in UniVerse for a subject; read one with read \"kind/slug\".",
        {"subject": _SUBJECT, "kind": {"type": "string"}, "read": {"type": "string", "description": "e.g. mnemonic/osi-schichten"}},
        ["subject"],
    ),
    "cheatsheet_update": (
        cheatsheet_update,
        "The cheat-sheet planner: how many pages are allowed, what goes on each page, which objectives it covers, and "
        "whether the student's handwritten page was checked (they send a photo: compare, then checked true). Returns the "
        "plan with the central objectives on no page yet.",
        {
            "subject": _SUBJECT,
            "page": {"type": "integer"},
            "title": {"type": "string"},
            "md": {"type": "string", "description": "The page's content; new content resets checked."},
            "objectives": {"type": "array", "items": {"type": "string"}},
            "checked": {"type": "boolean"},
            "pages_allowed": {"type": "integer"},
            "note": {"type": "string", "description": "What to fix on the handwritten page."},
        },
        ["subject"],
    ),
    "set_exam_facts": (
        set_exam_facts,
        "Saves an exam fact once so it is never asked again: calculator, formula_sheet, cheat_sheet, structure (parts and "
        "points), points, rounding, definitions (tested / not_tested), solution_style (the lecturer's write-up rules), "
        "excluded_sources (e.g. another lecturer's old exam EX14). null removes one.",
        {
            "subject": _SUBJECT,
            "facts": {"type": "object"},
            "source": {"type": "string", "description": "Where it comes from: the student, or an id like R22@7520."},
            "status": {"type": "string", "enum": ["confirmed_by_student", "from_material", "guessed"]},
        },
        ["subject", "facts"],
    ),
    "confusable_update": (
        confusable_update,
        "Saves objectives the student mixes up (Ansoff vs. BCG, NAT vs. ARP) with what tells them apart; they are "
        "then asked side by side. Confusions logged with log_answer confused_with count on their own.",
        {
            "subject": _SUBJECT,
            "members": {"type": "array", "items": {"type": "string"}, "description": "Two or more objective ids."},
            "distinguishing_feature": {"type": "string"},
            "src": {"type": "string", "description": "Where it says so, e.g. SL20.p76."},
            "remove": {"type": "string", "description": "The id of a pair set by hand, to delete it."},
        },
        ["subject"],
    ),
    "study": (
        study,
        "Starts a study session with the student in one of the exam modes, with a fixed checklist of objectives from "
        "their practice data and the slides behind it. learn (Neu lernen): exam objectives never practised, teach then check. "
        "gaps (Lücken schließen): what they answered wrong or blank. review (Wiederholen): quick recall of what is fading. "
        "mock (Probeklausur): an exam under exam conditions, graded at the end. final (Endspurt): cheat sheet and quick check "
        "for the last day or two. auto: the mode that helps most now. Follow the prompt it returns and log every answer "
        "with log_answer. Calling it again the same day continues an unfinished session of that mode. "
        "For a new chat, start_session is the better entry: it adds the profile, plan and the open question.",
        {
            "subject": _SUBJECT,
            "mode": {"type": "string", "enum": ["auto", "learn", "gaps", "review", "mock", "final"], "description": "Default auto."},
            "minutes": {"type": "integer", "description": "How long the student has; sets how many objectives. Default per mode; mock: the exam's length."},
        },
        ["subject"],
    ),
    "log_answer": (
        log_answer,
        "Saves one answer from a study session as practice in UniVerse, right after the student answers, and says which "
        "objectives of the checklist are still open. A blank or \"don't know\" answer counts as wrong. The session is "
        "finished only when this says so.",
        {
            "subject": _SUBJECT,
            "objective": {"type": "string", "description": "The objective id from the checklist, e.g. L01-o024."},
            "question": {"type": "string", "description": "The question you asked."},
            "answer": {"type": "string", "description": "The student's answer, exactly as given; empty if they gave none."},
            "score": {"type": "number", "description": "0 to 1, strictly against the slides."},
            "confidence": {"type": "string", "enum": ["sure", "unsure", "guess"], "description": "How sure the student said they were, if asked."},
            "hints": {"type": "integer", "description": "Hints given before this answer."},
            "assisted": {
                "type": "string", "enum": ["none", "hint", "solution", "notes"],
                "description": "What helped: hint (right only after a hint, counts half), solution (you had to give it), notes (they looked it up). The last two count as wrong.",
            },
            "error_types": {
                "type": "array", "items": {"type": "string", "enum": list(ERROR_TYPES)},
                "description": "What went wrong, if anything. formal is a formality and costs no points (e.g. a missing ×100).",
            },
            "term_mixup": {
                "type": "object", "description": "A wrong term: {said: what the student wrote, slide_term: the slide's term}. Becomes a key term.",
            },
            "confused_with": {"type": "string", "description": "The objective the student mixed this one up with."},
        },
        ["subject", "objective", "question", "answer", "score"],
    ),
    "pages_to_convert": (
        pages_to_convert,
        "The PDF pages that are yours to convert: every page it returns, whether it has no Markdown yet or the "
        "converters on this Mac got it wrong. When the student hands PDFs to Claude (or the converters are off or not "
        "installed) that is every missing page. Each comes in the cheapest form that is enough: the PDF's text, or an "
        "image only for scans, formulas, tables and figures. Convert them and send the Markdown with submit_converted.",
        {
            "subject": _SUBJECT,
            "max_pages": {"type": "integer", "description": f"Pages per call, 1 to {MAX_PAGES_PER_CALL}, default {PAGES_PER_CALL}."},
            "tight": {"type": "boolean", "description": "The usage limit is scarce: images only for pages without any text, and smaller."},
        },
        ["subject"],
    ),
    "submit_converted": (
        submit_converted,
        "Saves Markdown for PDF pages; every page starts with its stamp, like [[SL04 p.12]]. Each page is checked against the PDF's own text. "
        "A page that still fails after 2 submissions is accepted with a warning and not served again.",
        {
            "subject": _SUBJECT,
            "markdown": {"type": "string"},
            "accept_partial": {"type": "boolean", "description": "Accept the submitted pages now, with a warning, even if they fail the check."},
        },
        ["subject", "markdown"],
    ),
    "skip_page": (
        skip_page,
        "Takes one PDF page out of the pages_to_convert queue for good, keeping its earlier conversion, when its check "
        "cannot be met (e.g. a number in the PDF's text that is nowhere on the page). todos and next_step list it as skipped.",
        {
            "subject": _SUBJECT,
            "stamp": {"type": "string", "description": "The page's stamp, e.g. [[SL07 p.45]]."},
            "reason": {"type": "string", "description": "Why, in a few words."},
        },
        ["subject", "stamp"],
    ),
    "segments_to_sort": (
        segments_to_sort,
        "Transcript lines of one lecture that nobody has sorted yet, with instructions: mark course content, questions, answers "
        "and off-topic chatter, and exam hints. Answer with submit_sorted.",
        {
            "subject": _SUBJECT,
            "lecture": {"type": "string", "description": "A lecture's name; default: the first one with unsorted lines."},
            "max_lines": {"type": "integer", "description": f"Lines per call, default {SORT_BATCH}, at most 400."},
        },
        ["subject"],
    ),
    "submit_sorted": (
        submit_sorted,
        "Saves the categories for transcript lines (JSON Lines: id or from/to, category lecture|question|answer|off_topic, "
        "optional exam and reason). Lines the student sorted by hand are never changed.",
        {"subject": _SUBJECT, "lecture": {"type": "string"}, "records": {"type": "string", "description": "JSON Lines."}},
        ["subject", "lecture", "records"],
    ),
    "undo_last_import": (undo_last_import, "Undoes the last submit_reply for a subject, like Undo in the Claude tab.", {"subject": _SUBJECT}, ["subject"]),
}


def _text(text: str) -> dict:
    return {"type": "text", "text": text}


READ_ONLY = frozenset({
    "list_subjects", "next_step", "todos", "read_material", "profile_get", "plan_get", "get_objective", "search_material",
    "get_page", "list_notes",
})
IDEMPOTENT = frozenset({"onboarding", "lecturer_profile_update", "profile_update", "plan_update", "key_terms_update", "confusable_update", "save_note", "cheatsheet_update", "set_exam_facts"})


def _annotations(name: str) -> dict:
    if name in READ_ONLY:
        return {"readOnlyHint": True}
    return {"readOnlyHint": False, "destructiveHint": False, **({"idempotentHint": True} if name in IDEMPOTENT else {})}


def _tool_list() -> list[dict]:
    return [
        {"name": name, "description": description, "inputSchema": {"type": "object", "properties": properties, "required": required},
         "annotations": _annotations(name)}
        for name, (_, description, properties, required) in TOOLS.items()
    ]


def call_tool(name: str, arguments: dict) -> dict:
    if name not in TOOLS:
        return {"content": [_text(f"Unknown tool {name}.")], "isError": True}
    function, _, properties, required = TOOLS[name]
    missing = [key for key in required if key not in arguments]
    if missing:
        return {"content": [_text(f"Missing: {', '.join(missing)}.")], "isError": True}
    try:
        with contextlib.redirect_stdout(sys.stderr):
            result = function(**{key: value for key, value in arguments.items() if key in properties})
    except ToolError as exc:
        return {"content": [_text(str(exc))], "isError": True}
    except Exception as exc:  # the student's data stays as it was; Claude sees what broke
        traceback.print_exc(file=sys.stderr)
        return {"content": [_text(f"UniVerse failed: {type(exc).__name__}: {exc}")], "isError": True}
    return {"content": result if isinstance(result, list) else [_text(result)], "isError": False}


def handle(message: dict) -> dict | None:
    """One JSON-RPC message in, the answer out; None for notifications."""
    method = message.get("method")
    if "id" not in message:
        return None
    params = message.get("params") or {}
    if method == "initialize":
        result = {
            "protocolVersion": params.get("protocolVersion") or PROTOCOL,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "universe", "version": "1.0"},
            "instructions": INSTRUCTIONS,
        }
    elif method == "tools/list":
        result = {"tools": _tool_list()}
    elif method == "tools/call":
        result = call_tool(str(params.get("name")), params.get("arguments") or {})
    elif method == "ping":
        result = {}
    else:
        return {"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32601, "message": f"Unknown method {method}"}}
    return {"jsonrpc": "2.0", "id": message["id"], "result": result}


def serve(stdin=None, stdout=None) -> None:
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    for line in stdin:
        if not line.strip():
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            answer = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        else:
            answer = handle(message) if isinstance(message, dict) else None
        if answer is not None:
            stdout.write(json.dumps(answer, ensure_ascii=False) + "\n")
            stdout.flush()


if __name__ == "__main__":
    protocol = sys.stdout
    sys.stdout = sys.stderr  # a library printing at import time would break the protocol
    serve(sys.stdin, protocol)
