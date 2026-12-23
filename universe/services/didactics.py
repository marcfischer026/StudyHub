"""How to teach each objective: its mode (L2), the student's live signals (L3), key terms (D1)
and confusable pairs (D2).

What is set by hand (key terms, pairs, an objective's kind) lives in ``study/didactics.json``;
everything else follows from the event log each time, so reading never writes:

- a signal is an append-only ``signal`` event; a topic's input density drops with each
  "nicht verstanden" of the last two weeks, and "keine Ahnung vom Fach" puts objectives into
  mode NEW until they are answered right without help;
- term mix-ups and confusions come from ``log_answer`` (``error_types``, ``term_mixup``,
  ``confused_with``).

The same signal on two different days becomes a profile proposal the student confirms.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path

from ..storage import read_json, write_json
from . import practice
from . import profile as profiles

FILE = "didactics.json"
KINDS = ("concept", "list", "model_2x2", "procedure", "formula", "calc", "definition")
CALC_KINDS = frozenset({"procedure", "formula", "calc"})
SIGNAL_DAYS = 14  # how long a signal keeps working
DENSITY_FLOOR = -2
REPEATS_FOR_PROPOSAL = 2  # days with the same signal before UniVerse proposes a profile change
LAST_MINUTE_HOURS = 24
TERM_ERRORS = 2
CONFUSION_ERRORS = 2

# The modes, what each one does, in the order the selection checks them.
MODES: dict[str, str] = {
    "LAST_MINUTE": "Under 24 h to the exam: only Dauerbrenner and top relevance, nothing new. Short recall, correct in one line.",
    "NEW": "Never practised, or no prior knowledge: a mini input first (the basics, one picture or analogy, a table, the source), "
           "then a short gap, then ONE comprehension question. No Socratic questioning without input.",
    "CONFUSABLE": "Gets mixed up with its partner: show both side by side in a table (the distinguishing feature in its own row), "
                  "then one mixed question that asks which is which.",
    "TERMS": "Key terms keep going wrong: a short drill slide term ↔ meaning, only the key terms listed for it.",
    "CALC": "Procedure or formula: a worked example as a step table, then the student's own task with round numbers, written up "
            "like the model solution (one step per line), final result with unit and an answer sentence demanded.",
    "RECALL": "Practised, fading or not yet sure: a question without input; a hint before the solution.",
    "APPLY": "Known (recall ≥ 80 %): a case question, pros and cons, transfer to a new situation.",
}
# How to show an objective of each kind (L4); always: formulas in LaTeX, never ASCII art or Unicode superscripts.
PRESENTATION = {
    "procedure": "a step table",
    "calc": "a step table, one transformation per line",
    "formula": "LaTeX",
    "list": "a list, with a mnemonic offered",
    "model_2x2": "a real 2×2 drawing (SVG or widget), axes labelled",
    "definition": "the slide's wording first, then in plain words",
    "concept": "a short picture or analogy, then the slide's terms",
}
PRESENTATION_RULE = "Formulas in LaTeX. Never ASCII art, never Unicode superscripts (x², ⁻¹): draw graphs and axes for real (SVG or widget)."
FALLING_WINDOW = 5
SESSION_OFFERS = {
    "LIGHT": "Offer in ONE line, never push: \"locker drüber?\" (a table with core idea and mnemonic, then mini questions in keywords).",
    "OVERVIEW": "Models get mixed up: offer a concept map (which model belongs where, axes labelled).",
}

SIGNALS: dict[str, str] = {
    "not_understood": "Break it down to the minimum with one picture, no new terms, ask the question again in other words. "
                      "Input for this topic is now less dense.",
    "no_prior_knowledge": "Mode NEW for the whole subject (or the topic given): input first, then one question.",
    "too_much": "Block structure: one block at a time, no lists of questions.",
    "is_relevant": "Give an honest estimate with evidence: importance, the exam signals and past exams (EX) in the sources.",
    "not_relevant": "Saved as skipped by the student: not suggested any more, still visible in the plan. Go on with the next one.",
    "objection": "Check the objection against the slides. If it holds: say so plainly, and correct the score with log_answer.",
    "used_notes": "The answer was looked up: log it with assisted notes (it counts as not known).",
    "next": "Go on right away, no comment.",
    "presentation": "Send exactly the last message again, rebuilt as asked; no new overview.",
    "fatigue": "Offer \"locker drüber\" in one line. No paragraph about stopping.",
}
# A signal seen on two days proposes this profile change (the student confirms it).
PROFILE_FROM_SIGNAL: dict[str, dict] = {
    "not_understood": {"input.density": "low"},
    "too_much": {"input.block_structure": True, "input.no_question_lists": True},
}


def path(subject) -> Path:
    return Path(subject.study_dir) / FILE


def stored(subject) -> dict:
    raw = read_json(path(subject))
    data = raw if isinstance(raw, dict) else {}
    return {
        "terms": {str(k): list(v) for k, v in (data.get("terms") or {}).items() if isinstance(v, list)},
        "confusables": [c for c in data.get("confusables") or [] if isinstance(c, dict)],
        "kinds": {str(k): str(v) for k, v in (data.get("kinds") or {}).items() if v in KINDS},
        "visual": {str(k): dict(v) for k, v in (data.get("visual") or {}).items() if isinstance(v, dict)},
    }


def _save(subject, data: dict) -> None:
    write_json(path(subject), data)


# --- what the event log says --------------------------------------------------------


def _attempts(knowledge, events):
    aliases = practice._part(knowledge, "aliases")
    for event in events:
        if event.get("type") == "attempt" and (when := practice._when(event.get("at"))):
            yield practice._canon(str(event.get("o") or ""), aliases), when, event


def error_counts(knowledge, events) -> dict[str, Counter]:
    """Per objective, how often each error type was logged."""
    counts: dict[str, Counter] = defaultdict(Counter)
    for key, _, event in _attempts(knowledge, events):
        for error in event.get("error_types") or []:
            counts[key][str(error)] += 1
    return counts


def signal_events(events, now: datetime, days: int = SIGNAL_DAYS) -> list[dict]:
    since = now - timedelta(days=days)
    return [e for e in events if e.get("type") == "signal" and (when := practice._when(e.get("at"))) and when >= since]


def density(events, topic: str, now: datetime) -> int:
    """0 is the profile's density; each "nicht verstanden" on this topic lately takes one step off."""
    hits = sum(1 for e in signal_events(events, now) if e.get("signal") == "not_understood" and e.get("topic") == topic)
    return max(DENSITY_FLOOR, -hits)


def no_prior(knowledge, events, now: datetime) -> set[str]:
    """Objectives a "keine Ahnung" signal still covers: its topic (or the whole subject), until
    the objective was answered right without help after the signal."""
    objectives = practice._active_objectives(knowledge)
    signals = [(practice._when(e["at"]), e.get("topic") or "") for e in signal_events(events, now) if e.get("signal") == "no_prior_knowledge"]
    if not signals:
        return set()
    clean: dict[str, datetime] = {}
    for answer in practice._answers(knowledge, events):
        if answer.correct and answer.assisted == "none" and answer.objective:
            clean[answer.objective] = answer.at
    out = set()
    for key, objective in objectives.items():
        for at, topic in signals:
            if (not topic or topic == objective.get("topic")) and not (key in clean and clean[key] >= at):
                out.add(key)
                break
    return out


# --- key terms (D1) and confusable pairs (D2) ------------------------------------------


def key_terms(subject, knowledge, events) -> dict[str, list[dict]]:
    """Set by hand, plus the slide terms of logged mix-ups ("Intensität" for "Rivalität …")."""
    terms = {k: [dict(t) for t in v if isinstance(t, dict) and t.get("term")] for k, v in stored(subject)["terms"].items()}
    for key, _, event in _attempts(knowledge, events):
        mixup = event.get("term_mixup")
        if not (isinstance(mixup, dict) and mixup.get("slide_term") and key):
            continue
        own = terms.setdefault(key, [])
        found = next((t for t in own if t["term"].casefold() == str(mixup["slide_term"]).casefold()), None)
        if found is None:
            found = {"term": str(mixup["slide_term"]), "synonyms_de": [], "synonyms_en": [], "auto": True}
            own.append(found)
        said = str(mixup.get("said") or "").strip()
        if said:
            found.setdefault("mixed_up_with", [])
            if said not in found["mixed_up_with"]:
                found["mixed_up_with"].append(said)
    return terms


def _term_line(term: dict) -> str:
    also = [*(term.get("synonyms_de") or []), *(f"en: {s}" for s in term.get("synonyms_en") or [])]
    text = term["term"] + (f" (also: {', '.join(also)})" if also else "")
    if term.get("mixed_up_with"):
        text += f" [student wrote: {', '.join(term['mixed_up_with'][:3])}]"
    return text


def confusables(subject, knowledge, events) -> list[dict]:
    """Pairs set by hand, the objectives' own confusable_with, and confusions logged with answers."""
    objectives = practice._active_objectives(knowledge)
    out, seen = [], set()

    def add(members, feature="", src="", auto=True, pair_id="", logged=False):
        members = [m for m in dict.fromkeys(str(m) for m in members) if m]
        key = frozenset(members)
        if len(members) < 2 or key in seen:
            return
        seen.add(key)
        out.append({"id": pair_id or "v_" + "_".join(sorted(members))[:60], "members": members, "distinguishing_feature": feature, "src": src,
                    "auto": auto, "logged": logged})

    for pair in stored(subject)["confusables"]:
        add(pair.get("members") or [], pair.get("distinguishing_feature", ""), pair.get("src", ""), False, pair.get("id", ""))
    for key, objective in objectives.items():
        for other in objective.get("confusable_with") or []:
            if other in objectives:
                add([key, other])
    for key, _, event in _attempts(knowledge, events):
        other = practice._canon(str(event.get("confused_with") or ""), practice._part(knowledge, "aliases"))
        if key and other in objectives and other != key:
            add([key, other], logged=True)
    return out


def partners(pairs: list[dict]) -> dict[str, list[dict]]:
    found: dict[str, list[dict]] = defaultdict(list)
    for pair in pairs:
        for member in pair["members"]:
            found[member].append(pair)
    return found


def kind_of(key: str, objective: dict, questions_for: list[dict], kinds: dict[str, str]) -> str:
    """Set by hand, else on the objective, else calc when most of its questions are calculations."""
    if kinds.get(key) in KINDS:
        return kinds[key]
    if objective.get("kind") in KINDS:
        return objective["kind"]
    live = [q for q in questions_for if not q.get("retired")]
    if live and sum(q.get("type") == "calc" for q in live) * 2 > len(live):
        return "calc"
    return ""


# --- the mode of an objective (L2) ------------------------------------------------------


def mode_for(key: str, card, ctx: dict) -> tuple[str, str]:
    """The mode for one objective and why, as the spec's selection order has it."""
    if ctx.get("requested"):
        return ctx["requested"], "the student asked for it"
    hours = ctx.get("hours_to_exam")
    if hours is not None and hours < LAST_MINUTE_HOURS:
        return "LAST_MINUTE", "under 24 h to the exam"
    if card is None or not card.attempts:
        return "NEW", "never practised"
    if key in ctx.get("no_prior", ()):
        return "NEW", "the student said they have no prior knowledge"
    errors = ctx.get("errors", {}).get(key, Counter())
    if errors.get("verwechslung", 0) >= CONFUSION_ERRORS:
        return "CONFUSABLE", f"mixed up {errors['verwechslung']} times"
    if errors.get("begriff", 0) >= TERM_ERRORS:
        return "TERMS", f"key terms wrong {errors['begriff']} times"
    if ctx.get("kinds", {}).get(key) in CALC_KINDS:
        return "CALC", "a procedure or formula"
    now = ctx["now"]
    if practice.recall_of(card, now) < 0.8:
        return "RECALL", f"recall {practice.recall_of(card, now):.0%}"
    return "APPLY", f"recall {practice.recall_of(card, now):.0%}"


def context(subject, view, knowledge, events, cards, now: datetime, requested: str = "") -> dict:
    from . import claude_export

    exam_date = claude_export._exam_date(view)
    hours = None
    if exam_date:
        raw = str((view.exam or {}).get("date") or "")
        try:  # a date with its time, else the morning of that day
            start = datetime.fromisoformat(raw) if len(raw) > 10 else datetime.combine(exam_date, datetime.min.time().replace(hour=9))
        except ValueError:
            start = datetime.combine(exam_date, datetime.min.time().replace(hour=9))
        hours = (start - now).total_seconds() / 3600
        hours = hours if hours >= 0 else None
    data = stored(subject)
    grouped = practice._questions_by_objective(knowledge)
    objectives = practice._active_objectives(knowledge)
    kinds = {k: kind for k, o in objectives.items() if (kind := kind_of(k, o, grouped.get(k, []), data["kinds"]))}
    return {
        "requested": requested.upper() if requested and requested.upper() in MODES else "",
        "hours_to_exam": hours, "no_prior": no_prior(knowledge, events, now), "errors": error_counts(knowledge, events),
        "kinds": kinds, "visual": data["visual"], "now": now,
    }


def offers(knowledge, events, now: datetime, pairs: list[dict]) -> list[str]:
    """Session-level offers: LIGHT in the evening or when today's answers get worse; OVERVIEW when
    several confusions were logged lately. Offered, never forced."""
    lines = []
    today = [a for a in practice._answers(knowledge, events) if a.at.date() == now.date()]
    tail, head = today[-FALLING_WINDOW:], today[:-FALLING_WINDOW]
    falling = (len(head) >= FALLING_WINDOW and len(tail) == FALLING_WINDOW
               and sum(a.correct for a in tail) / FALLING_WINDOW < sum(a.correct for a in head) / len(head) - 0.25)
    tired = any(e.get("signal") == "fatigue" and practice._when(e["at"]).date() == now.date() for e in signal_events(events, now, 1))
    if now.hour >= 20 or falling or tired:
        lines.append(SESSION_OFFERS["LIGHT"])
    if sum(1 for p in pairs if p.get("logged")) >= 3:  # mixed up in answers, not only similar on paper
        lines.append(SESSION_OFFERS["OVERVIEW"])
    if line := time_of_day(knowledge, events, now):
        lines.append(line)
    return lines


def time_of_day(knowledge, events, now: datetime, least: int = 15) -> str:
    """D8: what the student's own answers say about afternoons and evenings, once there is enough."""
    buckets: dict[str, list[bool]] = {"afternoon": [], "evening": []}
    for answer in practice._answers(knowledge, events):
        if answer.stale:
            continue
        if 12 <= answer.at.hour < 18:
            buckets["afternoon"].append(answer.correct)
        elif answer.at.hour >= 18:
            buckets["evening"].append(answer.correct)
    if min(len(v) for v in buckets.values()) < least:
        return ""
    noon, night = (sum(v) / len(v) for v in buckets.values())
    if noon - night < 0.1:
        return ""
    slot = "evening" if now.hour >= 18 else "afternoon"
    advice = "prefer repetition over new material now" if slot == "evening" else "a good time for new, hard material"
    return f"The student's own data: {noon:.0%} right in the afternoon, {night:.0%} in the evening, so {advice}. Mention it at most once, briefly."


def objective_notes(subject, knowledge, events, cards, ids: list[str], ctx: dict) -> tuple[dict[str, list[str]], set[str]]:
    """Per objective: its mode, key terms and confusable partners, for the brief. And the modes used."""
    terms = key_terms(subject, knowledge, events)
    pairs = partners(confusables(subject, knowledge, events))
    objectives = practice._active_objectives(knowledge)
    notes, used = {}, set()
    for key in ids:
        mode, why = mode_for(key, cards.get(key), ctx)
        used.add(mode)
        lines = [f"Mode {mode} ({why})."]
        show = presentation(key, ctx.get("kinds", {}).get(key, ""), ctx.get("visual", {}).get(key, {}))
        if show:
            lines.append(f"Show it as {show}.")
        topic = objectives.get(key, {}).get("topic") or ""
        if (level := density(events, topic, ctx["now"])) < 0:
            lines.append(f"Input density for this topic: {level} (the student did not follow before): minimum, one picture.")
        if terms.get(key):
            lines.append("Key terms (demand them when the question asks for them; synonyms and English count): "
                         + "; ".join(_term_line(t) for t in terms[key][:8]))
        for pair in pairs.get(key, [])[:3]:
            others = [m for m in pair["members"] if m != key]
            feature = f": {pair['distinguishing_feature']}" if pair["distinguishing_feature"] else ""
            how = "Ask them side by side in this round." if any(m in ids for m in others) else "Name the difference when you explain or give feedback."
            lines.append(f"Confusable with {', '.join(others)}{feature}. {how}")
        notes[key] = lines
    return notes, used


def presentation(key: str, kind: str, visual: dict) -> str:
    parts = [PRESENTATION[kind]] if kind in PRESENTATION else []
    if visual.get("has_axes"):
        parts.append("a real graph with labelled axes")
    elif visual.get("needs_visual") and kind != "model_2x2":
        parts.append("a picture (SVG or widget)")
    return ", plus ".join(parts)


def modes_block(used: set[str], offer_lines: list[str]) -> str:
    lines = [f"- {mode}: {MODES[mode]}" for mode in MODES if mode in used]
    lines += [f"- {line}" for line in offer_lines]
    if lines:
        lines.append(f"- Presentation: {PRESENTATION_RULE}")
    return "<modes>\nEach objective below names its mode; teach it that way.\n" + "\n".join(lines) + "\n</modes>" if lines else ""


# --- writing ------------------------------------------------------------------------


def record_signal(store, subject, knowledge, signal: str, objective: str = "", topic: str = "", note: str = "",
                  patch: dict | None = None, now: datetime | None = None) -> str:
    """Saves a live signal and says how to react. Some signals change data: not_relevant skips the
    objective (or topic) in the plan; a signal seen on a second day proposes a profile change."""
    from . import plan as plans

    now = now or datetime.now()
    if signal not in SIGNALS:
        raise ValueError(f"signal is one of {', '.join(SIGNALS)}")
    objectives = practice._active_objectives(knowledge)
    topics = practice._part(knowledge, "topics")
    key = practice._canon(objective.strip(), practice._part(knowledge, "aliases")) if objective else ""
    if key and key not in objectives:
        raise ValueError(f'No objective "{objective}".')
    topic = topic.strip() or (objectives[key].get("topic", "") if key else "")
    if topic and topic not in topics:
        raise ValueError(f'No topic "{topic}".')
    store.append_event("signal", signal=signal, o=key, topic=topic, note=note.strip()[:500], by="claude")
    reply = [SIGNALS[signal]]
    if signal == "not_relevant":
        if not (key or topic):
            raise ValueError("not_relevant needs the objective or topic the student means")
        plans.skip(subject, knowledge, key or topic, note or "the student", now=now)
    if signal == "presentation" and patch:
        reply.append(profiles.update("subject", patch, note or "presentation signal", "claude", subject))
    days = {practice._when(e["at"]).date() for e in signal_events(store.events(), now, 60) if e.get("signal") == signal}
    proposal = PROFILE_FROM_SIGNAL.get(signal)
    if proposal and len(days) >= REPEATS_FOR_PROPOSAL:
        reason = f"signal {signal} on {len(days)} days"
        pending = profiles.proposals(subject)
        if not any(p.get("reason", "").startswith(f"signal {signal}") for p in pending):
            reply.append(profiles.update("subject", proposal, reason, "claude", subject) + " Ask the student once whether to keep it.")
    return " ".join(reply)


def update_terms(subject, knowledge, objective: str, add: list | None = None, remove: list | None = None) -> str:
    objectives = practice._active_objectives(knowledge)
    key = practice._canon(objective.strip(), practice._part(knowledge, "aliases"))
    if key not in objectives:
        raise ValueError(f'No objective "{objective}".')
    data = stored(subject)
    own = data["terms"].setdefault(key, [])
    for item in add or []:
        item = {"term": item} if isinstance(item, str) else dict(item)
        term = str(item.get("term") or "").strip()
        if not term:
            continue
        clean = {"term": term, "synonyms_de": [str(s) for s in item.get("synonyms_de") or []],
                 "synonyms_en": [str(s) for s in item.get("synonyms_en") or []], "src": str(item.get("src") or "")}
        own[:] = [t for t in own if t.get("term", "").casefold() != term.casefold()] + [clean]
    gone = {str(t).casefold() for t in remove or []}
    own[:] = [t for t in own if t.get("term", "").casefold() not in gone]
    if not own:
        data["terms"].pop(key, None)
    _save(subject, data)
    return f"Key terms of {key}: " + ("; ".join(t["term"] for t in own) or "none")


def update_confusable(subject, knowledge, members: list | None = None, distinguishing_feature: str = "", src: str = "", remove: str = "") -> str:
    data = stored(subject)
    if remove:
        before = len(data["confusables"])
        data["confusables"] = [c for c in data["confusables"] if c.get("id") != remove]
        _save(subject, data)
        return "Removed." if len(data["confusables"]) < before else f"No hand-set pair {remove}."
    objectives = practice._active_objectives(knowledge)
    aliases = practice._part(knowledge, "aliases")
    keys = [practice._canon(str(m).strip(), aliases) for m in members or []]
    unknown = [m for m in keys if m not in objectives]
    if len(set(keys)) < 2 or unknown:
        raise ValueError("members are two or more objective ids" + (f"; unknown: {', '.join(unknown)}" if unknown else ""))
    pair_id = "v_" + "_".join(sorted(set(keys)))[:60]
    data["confusables"] = [c for c in data["confusables"] if c.get("id") != pair_id] + [
        {"id": pair_id, "members": list(dict.fromkeys(keys)), "distinguishing_feature": distinguishing_feature.strip(), "src": src.strip()}
    ]
    _save(subject, data)
    return f"Saved {pair_id}. They are asked side by side from now on."


def set_visual(subject, knowledge, objective: str, needs_visual: bool | None = None, has_axes: bool | None = None) -> str:
    key = practice._canon(objective.strip(), practice._part(knowledge, "aliases"))
    if key not in practice._active_objectives(knowledge):
        raise ValueError(f'No objective "{objective}".')
    data = stored(subject)
    own = data["visual"].setdefault(key, {})
    for name, value in (("needs_visual", needs_visual), ("has_axes", has_axes)):
        if value is not None:
            own[name] = bool(value)
    _save(subject, data)
    return f"{key}: " + ", ".join(f"{k} {v}" for k, v in own.items()) + "."


def set_kind(subject, knowledge, objective: str, kind: str) -> str:
    key = practice._canon(objective.strip(), practice._part(knowledge, "aliases"))
    if key not in practice._active_objectives(knowledge):
        raise ValueError(f'No objective "{objective}".')
    data = stored(subject)
    if kind in ("", "auto"):
        data["kinds"].pop(key, None)
    elif kind in KINDS:
        data["kinds"][key] = kind
    else:
        raise ValueError(f"kind is one of {', '.join(KINDS)} or auto")
    _save(subject, data)
    return f"{key}: kind {kind or 'auto'}."


def dauerbrenner_terms(subject, knowledge, events) -> list[dict]:
    """Key terms mixed up on two or more days (D3 for terms)."""
    days: dict[tuple[str, str], set] = defaultdict(set)
    for key, when, event in _attempts(knowledge, events):
        mixup = event.get("term_mixup")
        if isinstance(mixup, dict) and mixup.get("slide_term"):
            days[(key, str(mixup["slide_term"]))].add(when.date())
    return [{"id": key, "term": term, "days": len(d)} for (key, term), d in sorted(days.items()) if len(d) >= 2]
