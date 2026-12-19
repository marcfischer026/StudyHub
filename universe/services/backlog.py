"""What is still waiting for the computer: recordings without a transcript,
transcripts the local AI has not sorted yet and PDF pages without Markdown, across
every subject and lecture.

No Qt here. The main window asks for the backlog off the UI thread and queues
each item as a background job (see ``MainWindow.catch_up``).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from ..storage import Lecture, Subject, Workspace

# Labels a classifier pass has not touched: nothing yet, or only the offline exam-cue rules.
UNSORTED_SOURCES = ("", "rules")


def transcribe_key(audio: Path) -> str:
    """Identifies a recording still to transcribe, for Settings.work_ignored."""
    return f"transcribe|{audio}"


def sort_key(lecture: Lecture, stem: str) -> str:
    return f"sort|{lecture.path}|{stem}"


def pdf_key(subject: Subject, key: str) -> str:
    return f"pdf|{subject.path}|{key}"


@dataclass
class Backlog:
    untranscribed: list[Path] = field(default_factory=list)  # audio files with no transcript
    unsorted: list[tuple[Lecture, str]] = field(default_factory=list)  # (lecture, audio stem)

    def __bool__(self) -> bool:
        return bool(self.untranscribed or self.unsorted)


_checked: dict[Path, tuple[int, bool]] = {}  # transcript -> (mtime, needs sorting): a sweep re-reads only changed files


def needs_sorting(transcript_json: Path) -> bool:
    """True if any line has no category and no classifier or hand has been over it.
    A file that cannot be read is left alone: sorting it would fail the same way."""
    try:
        changed = transcript_json.stat().st_mtime_ns
        known = _checked.get(transcript_json)
        if known is not None and known[0] == changed:
            return known[1]
        segments = json.loads(transcript_json.read_text(encoding="utf-8")).get("segments", [])
    except (OSError, ValueError, AttributeError):
        return False
    waiting = any(
        isinstance(seg, dict) and not seg.get("category") and seg.get("source", "") in UNSORTED_SOURCES for seg in segments
    )
    _checked[transcript_json] = (changed, waiting)
    return waiting


def find(workspace: Workspace, transcribe: bool = True, sort: bool = True, skip: frozenset[Path] = frozenset()) -> Backlog:
    """The open work in ``workspace``, oldest lecture folder first. ``skip`` holds audio
    files to leave out, e.g. the recording still being written."""
    backlog = Backlog()
    for subject in workspace.active_subjects():  # the Archive is done with: no to-dos from it
        for lecture in subject.active_lectures():
            try:
                audio = lecture.audio_files()
                done = {p.stem: p for p in lecture.transcripts()}
            except OSError:
                continue  # folder went away while we looked
            for path in audio:
                if path in skip:
                    continue
                if path.stem not in done:
                    if transcribe:
                        backlog.untranscribed.append(path)
                elif sort and needs_sorting(done[path.stem]):
                    backlog.unsorted.append((lecture, path.stem))
    return backlog


@dataclass(frozen=True)
class PdfWork:
    subject: Subject
    key: str  # the document's key (see subject_model.document_key)
    title: str
    missing: int  # pages without Markdown
    recheck: tuple[int, ...] = ()  # pages failing their check, never read again on this Mac

    @property
    def redo(self) -> str:
        """``local_conversion`` mode: pages that fail their check get one more local read."""
        return "weak" if self.recheck else "missing"


_weak_cache: dict[tuple[Path, str], tuple[tuple, list[int]]] = {}  # (subject, key) -> (file stamps, weak pages)


def _weak(subject: Subject, key: str, path: Path) -> list[int]:
    """Weak pages, worked out again only when the PDF or its Markdown changed."""
    from . import pdf_conversion

    markdown = pdf_conversion.converted_path(subject, key)
    stamps = tuple(p.stat().st_mtime_ns if p is not None and p.exists() else 0 for p in (path, markdown))
    cached = _weak_cache.get((subject.path, key))
    if cached is not None and cached[0] == stamps:
        return cached[1]
    pages = pdf_conversion.weak_pages(subject, key, path) if markdown is not None else []
    _weak_cache[(subject.path, key)] = (stamps, pages)
    return pages


HANDWRITTEN = "Handwritten notes"  # note_scans.TAG


def unconverted_pdfs(workspace: Workspace, recheck: bool = True) -> list[PdfWork]:
    """Every document, not kept out of exports, with pages still waiting for the local
    converters: pages without Markdown and, with ``recheck``, pages failing their check that
    were never read again here. The subject in front of the others is up to the caller."""
    from . import pdf_conversion
    from .subject_model import load_subject  # heavy, and only needed here

    found = []
    for subject in workspace.active_subjects():
        try:
            view = load_subject(subject, pages=False, recordings=False)
        except Exception as exc:  # one broken subject must not stop the sweep
            print(f"Could not look at the PDFs of {subject.name}: {exc}")
            continue
        retried = pdf_conversion.retried_pages(subject) if recheck else {}
        for document in view.documents_for_export:
            if HANDWRITTEN in document.tags:  # handwriting is Claude's: the converters here read it badly
                continue
            missing = document.page_count - document.converted_pages
            again: tuple[int, ...] = ()
            if recheck:
                try:
                    again = tuple(n for n in _weak(subject, document.key, document.path) if n not in retried.get(document.key, ()))
                except Exception as exc:  # an unreadable PDF just gets no second look
                    print(f"Could not check {document.title}: {exc}")
            if missing > 0 or again:
                found.append(PdfWork(subject, document.key, document.title, missing, again))
    return found
