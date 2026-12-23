"""start_session: one call that sets up a live tutoring session in a new chat, the same way
every time (profile, exam facts, plan, Dauerbrenner, the question left open last time, a
warm-up and the checklist), so a new chat behaves like the good one before it.
"""

from __future__ import annotations

from datetime import datetime

from . import plan as plans
from . import continuity, exam_facts, lecturer_profile, material, practice, presence, profile, study_modes

WARMUP = 2
HEADER_SHARE = 0.45  # of the whole brief, at most; the checklist with its sources gets the rest

SAVE_RULES = """<saving>
- Right after you ask a question: log_question (subject "{subject}", objective id, the question). If the chat ends
  before the answer, the next session starts with it.
- Right after the answer: log_answer with assisted (none, hint, solution, notes) and error_types; a wrong term
  as term_mixup, a mix-up with another objective as confused_with. Never collect answers to save later.
- What the student shows about the teaching ("nicht verstanden", "keine ahnung vom fach", "nicht relevant",
  "zu wirr", tired): log_signal, then react as it says.
- Overviews, concept maps, mnemonics and formula sheets: save_note; cheat-sheet pages: cheatsheet_update. Never a
  Claude document. Material: get_objective, search_material, get_page (never read whole exports).
- A faulty question: flag_question. An exam fact the student tells you (calculator, structure): set_exam_facts.
- The student asks you to change how you teach ("Formeln schöner", "weniger dicht"): profile_update with
  proposed_by student. You notice it yourself: proposed_by claude, then ask once.
- At the end of a block, and before the chat may end: session_summary (what you explained, which pictures worked,
  the density that fit, what is open, your model name, the student's verdict if they gave one), and plan_update
  with a one-line log.
- The student says a message of yours was good ("gut so, merken"): style_example with that message.
- A rule of the lecturer you find in the material (definitions, notation, rounding, aids): lecturer_profile_update
  with the id that says so, proposed_by claude; the student confirms it.
</saving>"""


def log_question(store, knowledge, objective: str, question: str) -> str:
    """Saves that a question was asked, so a new chat can pick it up if no answer followed."""
    objectives = practice._active_objectives(knowledge)
    key = practice._canon(objective.strip(), practice._part(knowledge, "aliases"))
    if key not in objectives:
        key = next((k for k in objectives if k.casefold() == key.casefold()), "")
        if not key:
            raise ValueError(f'No objective "{objective}". Use an id from the checklist.')
    if not question.strip():
        raise ValueError("question is the text you asked")
    gap = presence.gap_note(store.events())  # before this question: was the student away since the last one?
    store.append_event("asked", o=key, stem=question.strip()[:1000], by="claude")
    return f"Noted: {key} asked. Save the answer with log_answer." + (f" {gap}" if gap else "")


def pending_question(events) -> dict | None:
    """The last question asked with no answer after it. The event log is append-only, so its
    order says what came after (timestamps of a question and its answer can be the same second)."""
    pending = None
    for event in events:
        if event.get("type") == "asked":
            pending = event
        elif event.get("type") == "attempt":
            pending = None
    return pending


def _answer_key(question: dict) -> str:
    """Options only where the question is a choice: a calc question can carry stale options."""
    kind = question.get("type")
    if kind in ("mc", "tf"):
        right = [o.get("text", "") for o in question.get("options") or [] if isinstance(o, dict) and o.get("correct")]
        if right:
            return practice._short("; ".join(right), 300)
    numeric = question.get("numeric")
    value = numeric.get("value") if isinstance(numeric, dict) else numeric
    key = str(question.get("answer") or (value if value is not None else ""))
    steps = [str(s) for s in question.get("steps") or []]
    if steps:
        key = f"{key} (steps: {' '.join(steps)})" if key else " ".join(steps)
    return practice._short(key, 300) or practice._short(question.get("explain"), 300)


def warmup(knowledge, cards, now: datetime, limit: int = WARMUP, skipped=frozenset()) -> list[str]:
    """Stored questions on practised objectives that are fading most, not answered today."""
    grouped = practice._questions_by_objective(knowledge)
    objectives = practice._active_objectives(knowledge)
    due = []
    for key, card in cards.items():
        if key not in objectives or key in skipped or not (card and card.memory) or (card.last_seen and card.last_seen.date() == now.date()):
            continue
        probe = practice._pick_probe(grouped.get(key, []), card)
        if probe:
            due.append((practice.recall_of(card, now), key, probe))
    due.sort(key=lambda item: (item[0], item[1]))
    return [f"- {key} (recall {recall:.0%}): {practice._short(q.get('stem'), 300)} | key: {_answer_key(q)}" for recall, key, q in due[:limit]]


def _exam_facts(subject, view) -> str:
    text = exam_facts.render(subject, view)
    if not (view.exam or {}).get("date"):
        text = "No exam date in the app: ask once for date, length and aids, then set_exam_facts.\n" + text
    if notes := practice._short((view.exam or {}).get("notes"), 300):
        text += f"\nNotes from the app: {notes}"
    missing = material.lectures_without_transcript(view)
    if missing:
        text += ("\nNo transcript for: " + ", ".join(missing[:12]) + ". What the lecturer stressed there is unknown: say "
                 "\"dazu gibt es keine Aussage\" instead of guessing.")
    return text


def build(subject, view, store, mode: str = "auto", minutes: int | None = None, max_chars: int = 25_000, now: datetime | None = None,
          style: str = "") -> str:
    now = now or datetime.now()
    knowledge, events = store.knowledge(), store.events()
    cards = practice.replay(knowledge, events)
    plan = plans.build(subject, view, knowledge, events, now)
    budget = int(max_chars * HEADER_SHARE)
    parts = [
        "<profile>\nThe student's learning profile. It overrides your habits: follow it for every message.\n"
        + profile.render(subject) + "\n</profile>",
        f"<lecturer>\n{lecturer_profile.render(subject, view)}\n</lecturer>",
    ]
    if ask := profile.onboarding_block(subject, has_answers=any(e.get("type") == "attempt" for e in events)):
        parts.append(f"<onboarding>\n{ask}\n</onboarding>")
    parts.append(f"<exam>\n{_exam_facts(subject, view)}\n</exam>")
    if carried := continuity.render(subject, events, max_chars=budget // 4):
        parts.append(f"<continuity>\n{carried}\n</continuity>")
    if gap := presence.gap_note(events, now):
        parts.append(f"<presence>\n{gap}\n</presence>")
    pending = pending_question(events)
    if pending:
        parts.append(f"<pending_question>\nLeft open last time ({pending.get('at')}, {pending.get('o')}): {practice._short(pending.get('stem'), 600)}\n"
                     "Start with it: ask it again (the student may need a short reminder of the topic first).\n</pending_question>")
    warm = warmup(knowledge, cards, now, skipped=plans.skipped_objectives(subject, knowledge))
    if warm:
        parts.append("<warmup>\nAsk these first, without any input before them; keys are for you only.\n" + "\n".join(warm) + "\n</warmup>")
    parts.append(f"<plan>\n{plans.render(plan, max_chars=budget // 3)}\n</plan>")  # last: plan_get has all of it
    rules = continuity.SELF_CHECK + "\n\n" + SAVE_RULES.format(subject=view.name)
    header = "\n\n".join(parts)
    room = budget - len(rules) - 2
    if len(header) > room:
        header = header[: room - 40].rsplit("\n", 1)[0] + "\n(cut short to stay small)"
    header += "\n\n" + rules
    room = max_chars - len(header) - 4
    session = study_modes.start(subject, view, store, mode, minutes, now=now, max_chars=room, style=style)
    if len(session) > room:  # the checklist's fixed parts ran over: give its sources less, once
        session = study_modes.start(subject, view, store, mode, minutes, now=now, max_chars=room - (len(session) - room) - 50, style=style)
    return f"{header}\n\n{session}"
