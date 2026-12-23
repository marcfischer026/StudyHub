"""Material on demand (I2): one objective with everything behind it, a search across slides,
exams, transcripts and notes, and one page, with its image where words are not enough. So
Claude never reads whole exports or greps them. Also the relevance of an objective with the
evidence for it (D4) and the lectures with no transcript, where nothing can be said about
what the lecturer stressed.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime

from . import claude_export, didactics, exam_facts, practice
from . import plan as plans

MAX_CHARS = 25_000
MAX_HITS = 30
EXAM_KINDS = ("EX", "TK")
_PAGE = re.compile(r"^\s*\[{0,2}\s*([A-Z]{1,3}\d+)\s*[.\s]\s*p\.?\s*(\d+)\s*\]{0,2}\s*$", re.IGNORECASE)


def _fold(text: str) -> str:
    plain = unicodedata.normalize("NFKC", text).casefold()
    return re.sub(r"\s+", " ", re.sub(r"(?<=\w)-[ \t]*\n\s*(?=\w)", "", plain))  # "Mengen-\nänderung" is one word


def _snippet(text: str, words: list[str], width: int = 200) -> str:
    flat = " ".join(text.split())
    at = _fold(flat).find(words[0]) if words else 0
    start = max(0, at - width // 3)
    return ("…" if start else "") + flat[start : start + width] + ("…" if start + width < len(flat) else "")


def lectures_without_transcript(view) -> list[str]:
    return [f"{lv.ref} {lv.name}".strip() for lv in view.lectures if not lv.recordings and (lv.document_refs or lv.notes)]


def relevance(subject, view, knowledge, key: str) -> list[str]:
    """Why an objective matters for the exam, with the ids that say so."""
    objective = practice._active_objectives(knowledge).get(key) or {}
    excluded = exam_facts.excluded_sources(subject)
    lines = [f"Importance {practice._importance(objective)} of 3."]
    if signals := [str(s) for s in objective.get("signals") or []]:
        lines.append("Exam signals: " + "; ".join(signals[:6]))
    refs = []
    for source in objective.get("sources") or []:
        found = claude_export._source_text(view, source)
        if found and found[0][:2] in EXAM_KINDS:
            refs.append(found[0] + (" (excluded: another lecturer or out of date)" if exam_facts.is_excluded(found[0], excluded) else ""))
        elif found and source.get("kind") == "line" and ("★you" in found[1] or "★?" in found[1]):
            refs.append(found[0] + " (stressed in the lecture)")
    if refs:
        lines.append("Evidence: " + ", ".join(dict.fromkeys(refs)))
    skip = plans.stored(subject)["skip_objectives"].get(key)
    if skip:
        lines.append(f"Skipped by the student: {skip.get('reason')}")
    if not signals and not refs:
        lines.append("No exam signal or past exam names it: say so honestly when asked whether it is relevant.")
    return lines


def get_objective(subject, view, store, key: str, max_chars: int = MAX_CHARS) -> str:
    knowledge, events = store.knowledge(), store.events()
    objectives = practice._active_objectives(knowledge)
    key = practice._canon(key.strip(), practice._part(knowledge, "aliases"))
    if key not in objectives:
        match = next((k for k in objectives if k.casefold() == key.casefold()), "")
        if not match:
            raise ValueError(f'No objective "{key}".')
        key = match
    objective = dict(objectives[key], id=key)
    cards = practice.replay(knowledge, events)
    ctx = didactics.context(subject, view, knowledge, events, cards, datetime.now(), "")
    notes, _ = didactics.objective_notes(subject, knowledge, events, cards, [key], ctx)
    extra = notes.get(key, []) + ["Relevance: " + " ".join(relevance(subject, view, knowledge, key))]
    card = cards.get(key)
    if card and card.memory:
        extra.append(f"Record: recall {practice.recall_of(card, datetime.now()):.0%}, {card.attempts} answers, {card.correct} right.")
    wrong = [a for a in practice._answers(knowledge, events) if a.objective == key and not a.correct and not a.stale][-3:]
    extra += [f'Wrong on {a.at:%Y-%m-%d}: "{practice._short(a.question.get("stem"), 140)}" | wrote: "{practice._short(a.answer, 160) or "(blank)"}"' for a in wrong]
    text = claude_export.objective_sources(view, claude_export._outgoing(view, knowledge), [objective], max_chars - 200, "", {key: extra})
    return text.strip() or f"{key}: no sources found."


def search(view, query: str, kinds: list | None = None, lecture: str = "", max_hits: int = MAX_HITS) -> str:
    """Every word of the query must occur (case, spacing and hyphenation ignored)."""
    words = [w for w in _fold(query).split() if w]
    if not words:
        raise ValueError("query is the words to look for")
    wanted = {str(k).upper() for k in kinds or []}
    lectures = {lv.uid: lv for lv in view.lectures}
    scope = view.lecture(lecture) if lecture else None
    if lecture and scope is None:
        raise ValueError(f'No lecture "{lecture}". Lectures: {", ".join(lv.ref for lv in view.lectures)}')
    hits: list[str] = []

    # Short words (NAT, ARP) whole, longer ones from a word's start: "nat" must not find "Nature".
    patterns = [re.compile(rf"(?<!\w){re.escape(w)}" + (r"(?!\w)" if len(w) <= 4 else "")) for w in words]

    def found(text: str) -> bool:
        folded = _fold(text)
        return all(p.search(folded) for p in patterns)

    for document in view.documents:
        if document.excluded or (wanted and document.ref[:2] not in wanted and document.ref[:1] not in wanted):
            continue
        if scope and scope.ref not in document.lecture_refs and scope.uid not in document.lecture_refs:
            continue
        for page in document.pages:
            if found(page.text):
                hits.append(f"{document.ref}.p{page.number}: {_snippet(page.text, words)}")
    for lv in [scope] if scope else lectures.values():
        if not wanted or "R" in wanted:
            for recording in lv.recordings:
                for line in recording.lines:
                    if line.visibility != "side_talk" and found(line.text):
                        hits.append(f"{line.ref}{' ★' if line.exam else ''}: {_snippet(line.text, words)}")
        if not wanted or "N" in wanted:
            for note in lv.notes:
                if found(note.text):
                    hits.append(f"{note.ref}: {_snippet(note.text, words)}")
    if not hits:
        return f'Nothing found for "{query}". Try fewer or other words; this searches slides, exams, tasks, transcripts and notes.'
    shown = hits[:max_hits]
    more = f"\n({len(hits) - len(shown)} more: narrow the query or pass kinds/lecture.)" if len(hits) > len(shown) else ""
    return f'{len(hits)} hits for "{query}" (get_page or get_objective for more):\n' + "\n".join(shown) + more


def parse_page(ref: str) -> tuple[str, int]:
    match = _PAGE.match(ref or "")
    if not match:
        raise ValueError('page is like "SL34.p9"')
    return match.group(1).upper(), int(match.group(2))


def page_text(subject, view, ref: str) -> tuple[str, object, object]:
    """The page's Markdown with its data gaps, and the document and page for an image."""
    from . import pdf_conversion

    doc_ref, number = parse_page(ref)
    document = next((d for d in view.documents if d.ref.upper() == doc_ref), None) or view.document(doc_ref)
    if document is None:
        raise ValueError(f"No document {doc_ref}.")
    page = document.page(number)
    if page is None:
        raise ValueError(f"{doc_ref} has pages 1 to {document.page_count}.")
    if document.excluded:
        return f"{document.ref}.p{number}: the student keeps this document out of exports.", None, None
    gaps = []
    record = pdf_conversion.claude_pages(subject).get(document.key, {}).get(number)
    if record and record.get("status") in pdf_conversion.SETTLED:
        gaps.append(f"Data gap: {record.get('warning') or record.get('reason') or record.get('status')}. Check numbers against the image.")
    elif page.check and not page.check.ok and not page.check.scanned:
        gaps.append(f"Data gap: {page.check.describe()}.")
    if exam_facts.is_excluded(f"{document.ref}.p{number}", exam_facts.excluded_sources(subject)):
        gaps.append("This source is excluded as a guide to the exam (another lecturer or out of date).")
    text = claude_export._page_block(document, page).strip()
    return "\n".join([text, *gaps]), document, page


def wants_image(page) -> bool:
    """Figures, formulas and tables, or no usable text: the picture says what Markdown cannot."""
    markdown = page.markdown or ""
    return bool(page.visual or page.tables or "![" in markdown or "$" in markdown or "|" in markdown or not page.text.strip())
