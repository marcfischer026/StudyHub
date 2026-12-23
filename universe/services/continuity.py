"""The same tutor in every chat (K1): what a good chat learned lives in UniVerse, not in the chat.

- ``session_summary``: at the end of a block, what was explained, which pictures and analogies
  worked, what density fit, what is open, which model ran and how the student rated it. The
  next brief carries the last two. An append-only ``session_summary`` event.
- Style examples: a tutor message the student marked as good ("gut so, merken"), kept two or
  three per kind in ``study/style_examples.json`` and shown as the template to follow.
- A self-check before every tutor message.
- Model quality: per model, the student's ratings and how often they said "nicht verstanden".
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from pathlib import Path

from ..storage import read_json, write_json
from . import practice

STYLE_KINDS = ("input_question", "grading", "worked_solution", "overview")
KEEP_PER_KIND = 3
RATINGS = {"good": 1.0, "ok": 0.5, "bad": 0.0}
SUMMARIES_IN_BRIEF = 2

SELF_CHECK = """<self_check>
Before every message to the student, check:
- Gap kept after input, and only ONE question in this message?
- Every new term and abbreviation explained?
- The lecturer's notation and write-up, as in the examples below?
- Sources named ([[SLxx p.yy]]), your own additions marked "von mir"?
- As dense as the profile and the last summary say, and shaped like the style examples?
</self_check>"""


def summarize(store, explained: str, worked: str = "", density: str = "", open_points: str = "", model: str = "",
              rating: str = "", aborted: bool = False) -> str:
    if not explained.strip():
        raise ValueError("explained is what this block covered, in a line or two")
    if rating and rating not in RATINGS:
        raise ValueError(f"rating is one of {', '.join(RATINGS)} (the student's verdict on this block)")
    store.append_event("session_summary", explained=explained.strip()[:800], worked=worked.strip()[:600], density=density.strip()[:200],
                       open=open_points.strip()[:600], model=model.strip()[:60], rating=rating, aborted=bool(aborted), by="claude")
    return "Saved. The next chat starts from it."


def summaries(events, limit: int = SUMMARIES_IN_BRIEF) -> list[dict]:
    return [e for e in events if e.get("type") == "session_summary"][-limit:]


def _style_path(subject) -> Path:
    return Path(subject.study_dir) / "style_examples.json"


def style_examples(subject) -> dict[str, list[dict]]:
    raw = read_json(_style_path(subject))
    return {k: [e for e in v if isinstance(e, dict)] for k, v in (raw or {}).items() if k in STYLE_KINDS and isinstance(v, list)} if isinstance(raw, dict) else {}


def add_style_example(subject, kind: str, text: str, note: str = "", now: datetime | None = None) -> str:
    now = now or datetime.now()
    if kind not in STYLE_KINDS:
        raise ValueError(f"kind is one of {', '.join(STYLE_KINDS)}")
    if not text.strip():
        raise ValueError("text is the tutor message the student liked, as you sent it")
    data = style_examples(subject)
    data[kind] = (data.get(kind, []) + [{"text": text.strip()[:4000], "note": note.strip()[:300], "at": now.isoformat(timespec="seconds")}])[-KEEP_PER_KIND:]
    write_json(_style_path(subject), data)
    return f"Kept as a {kind} example ({len(data[kind])} of {KEEP_PER_KIND}). New chats follow it."


def model_quality(events) -> dict[str, dict]:
    """Per model: blocks, mean rating, blocks aborted, and "nicht verstanden" per block on the days it ran."""
    by_model: dict[str, list[dict]] = defaultdict(list)
    for event in events:
        if event.get("type") == "session_summary" and event.get("model"):
            by_model[event["model"]].append(event)
    confused = defaultdict(int)
    for event in events:
        if event.get("type") == "signal" and event.get("signal") == "not_understood" and (when := practice._when(event.get("at"))):
            confused[when.date()] += 1
    out = {}
    for model, blocks in by_model.items():
        rated = [RATINGS[b["rating"]] for b in blocks if b.get("rating") in RATINGS]
        days = {practice._when(b["at"]).date() for b in blocks if practice._when(b.get("at"))}
        out[model] = {
            "blocks": len(blocks), "rating": sum(rated) / len(rated) if rated else None, "aborted": sum(bool(b.get("aborted")) for b in blocks),
            "not_understood": sum(confused[d] for d in days) / len(blocks),
        }
    return out


def better_model(events, least: int = 2, gap: float = 0.2) -> tuple[str, str] | None:
    """A model clearly better for this student, by their own ratings, once each has a few blocks."""
    rated = {m: q for m, q in model_quality(events).items() if q["rating"] is not None and q["blocks"] >= least}
    if len(rated) < 2:
        return None
    ranked = sorted(rated.items(), key=lambda item: -item[1]["rating"])
    (best, top), (_, second) = ranked[0], ranked[1]
    if top["rating"] - second["rating"] < gap:
        return None
    return best, f"the student rated it best so far ({top['rating']:.0%} over {top['blocks']} blocks, the next {second['rating']:.0%})"


def render(subject, events, max_chars: int = 5_000) -> str:
    parts = []
    last = summaries(events)
    if last:
        lines = ["Where the last chats left off (continue in the same way):"]
        for s in last:
            lines.append(f"- {str(s.get('at', ''))[:16]}{' (' + s['model'] + ')' if s.get('model') else ''}: explained {s.get('explained')}"
                         + (f"; worked: {s['worked']}" if s.get("worked") else "") + (f"; density: {s['density']}" if s.get("density") else "")
                         + (f"; open: {s['open']}" if s.get("open") else "") + (" (chat broke off)" if s.get("aborted") else ""))
        parts.append("\n".join(lines))
    examples = style_examples(subject)
    if examples:
        lines = ["Style examples the student marked as good: follow their structure, density and notation."]
        for kind, items in examples.items():
            for item in items[-2:]:
                lines.append(f"[{kind}{': ' + item['note'] if item.get('note') else ''}]\n{item['text']}")
        parts.append("\n".join(lines))
    quality = model_quality(events)
    if quality:
        parts.append("Models so far: " + "; ".join(
            f"{m} {q['blocks']} blocks" + (f", rated {q['rating']:.0%}" if q["rating"] is not None else "") + (f", {q['aborted']} broke off" if q["aborted"] else "")
            for m, q in quality.items()))
    text = "\n\n".join(parts)
    if len(text) > max_chars:
        text = text[: max_chars - 30].rsplit("\n", 1)[0] + "\n(cut short)"
    return text
