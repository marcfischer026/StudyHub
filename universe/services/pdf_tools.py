"""PDF text extraction with PyMuPDF (rendering lives in the UI viewer)."""

from __future__ import annotations

import hashlib
import re
import shutil
import unicodedata
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import pymupdf

# As the PDF viewer stores them; a mark gets the name of the nearest.
MARK_COLORS = {
    "yellow": (1.0, 0.92, 0.23),
    "green": (0.56, 0.93, 0.47),
    "blue": (0.53, 0.81, 0.98),
    "pink": (1.0, 0.6, 0.8),
}
VISUAL_IMAGE_SHARE = 0.25  # images covering this much of a page carry content the text misses
BACKGROUND_SHARE = 0.9
TEMPLATE_SHARE = 0.3  # an image on this share of a deck's pages is its template
NEARLY_EMPTY = 30  # characters: a page saying less than this says it some other way
VISUAL_DRAWINGS = 25  # as do this many vector shapes: charts, diagrams, T-accounts
PRIVATE_USE = re.compile("[\ue000-\uf8ff]")


def needs_password(path: Path) -> bool:
    """Whether the PDF only opens with a password (one that merely restricts
    printing or copying opens fine and is not meant here)."""
    try:
        with pymupdf.open(path) as doc:
            return bool(doc.needs_pass)
    except Exception:  # damaged: the viewer says so
        return False


def unlock(path: Path, password: str) -> bool:
    """Replace a password-locked PDF with an unlocked copy, so the viewer, the search
    index and the Claude export can all read it. The locked original stays next to it
    as a hidden ``.<name>.locked``. False if the password is wrong."""
    with pymupdf.open(path) as doc:
        if not doc.needs_pass:
            return True
        if not doc.authenticate(password):
            return False
        tmp = path.with_name(path.name + ".saving")
        doc.save(tmp, garbage=1, encryption=pymupdf.PDF_ENCRYPT_NONE)
    backup = path.with_name(f".{path.name}.locked")
    if not backup.exists():
        shutil.copy2(path, backup)
    tmp.replace(path)
    return True


# What a dropped PDF is, by its name or first page; anything else counts as slides.
KIND_WORDS = {
    "exams": r"(alt|probe)?klausur|exams?(?![a-z])|midterm|pr(ü|ue)fung",
    "slides": r"vorlesung|folien|slides|lecture|skript",  # "Vorlesung Übung 3" is slides
    "exercises": r"(ü|ue)bung|aufgabe|(ü|ue)bungsblatt|blatt|exercise|tutori(al|um)|problem.?set|assignment|homework|worksheet|sheet",
}
FIRST_PAGE_WORDS = {  # only titles: slides may name the course's tutorial ("Vorlesung & Übung")
    "exams": r"(alt|probe)?klausur|exams?(?![a-z])|matrikel(nummer|nr)",
    "exercises": r"(ü|ue)bungsblatt|aufgabenblatt|exercise sheet|problem set|assignment|homework",
}


def _kind_in(text: str, words: dict[str, str]) -> str:
    text = text.lower().replace("_", " ").replace("-", " ")
    for kind, pattern in words.items():  # in order: "Lösungen Probeklausur" is an exam
        if re.search(rf"(?<![a-zäöü])({pattern})", text):
            return kind
    return ""


def guess_kind(path: Path) -> str:
    """The folder a PDF belongs in — "slides", "exams" or "exercises" — from its
    file name, else the start of its first page."""
    kind = _kind_in(path.stem, KIND_WORDS)
    if kind:
        return kind  # "slides" too: a slide deck named so is not looked into
    try:
        with pymupdf.open(path) as doc:
            first = doc[0].get_text("text")[:400] if doc.page_count and not doc.needs_pass else ""
    except Exception:
        first = ""
    return _kind_in(first, FIRST_PAGE_WORDS) or "slides"


HIDDEN_SHARE = 0.6  # of a piece of text's area under an opaque shape drawn after it: nobody sees it


def _hidden_boxes(page: pymupdf.Page) -> list[pymupdf.Rect]:
    """Where text sits under a filled, opaque shape drawn after it, such as a white box a
    lecturer put over an old figure: in the text layer, but not on the page."""
    covers = [
        (d["seqno"], d["rect"]) for d in page.get_drawings()
        if d.get("fill") is not None and (d.get("fill_opacity") if d.get("fill_opacity") is not None else 1.0) >= 0.99
    ]
    if not covers:
        return []
    hidden = []
    for span in page.get_texttrace():
        box = pymupdf.Rect(span["bbox"])
        area = abs(box)
        if area and any(seqno > span["seqno"] and abs(box & rect) >= HIDDEN_SHARE * area for seqno, rect in covers):
            hidden.append(box)
    return hidden


def _span_hidden(bbox, hidden: list[pymupdf.Rect]) -> bool:
    box = pymupdf.Rect(bbox)
    return abs(box) > 0 and any(abs(box & h) >= HIDDEN_SHARE * abs(box) for h in hidden)


def visible_text(page: pymupdf.Page) -> str:
    """The page's text as it shows: without text covered by a shape drawn over it."""
    hidden = _hidden_boxes(page)
    if not hidden:
        return page.get_text("text")
    lines = []
    for block in page.get_text("dict")["blocks"]:
        for line in block.get("lines", ()):
            text = "".join(s["text"] for s in line["spans"] if not _span_hidden(s["bbox"], hidden))
            if text.strip():
                lines.append(text)
    return "\n".join(lines) + "\n" if lines else ""


def hidden_text(page: pymupdf.Page) -> str:
    """What :func:`visible_text` leaves out."""
    hidden = _hidden_boxes(page)
    spans = [s["text"] for b in page.get_text("dict")["blocks"] if hidden for line in b.get("lines", ()) for s in line["spans"]
             if _span_hidden(s["bbox"], hidden) and s["text"].strip()]
    return " ".join(" ".join(spans).split())


def page_texts(path: Path) -> list[str]:
    """Plain text of every page as it shows, in order."""
    with pymupdf.open(path) as doc:
        return [visible_text(page).strip() for page in doc]


def visual_pages(path: Path) -> list[bool]:
    """For every page, whether a picture or chart on it says what its text does not."""
    with pymupdf.open(path) as doc:
        template = _template_images(doc)
        return [_is_visual(page, template) for page in doc]


@dataclass(frozen=True)
class Mark:
    """What the student marked on a page; ``text`` is empty for a box around a chart.
    ``kind`` "written": text the student wrote onto the page or into a form field."""

    text: str
    color: str = ""
    kind: str = "marked"


@dataclass(frozen=True)
class PageContent:
    number: int
    text: str
    tables: tuple[str, ...]  # Markdown
    marks: tuple[Mark, ...]
    visual: bool  # images or drawings carry content that the text misses


def _color_name(rgb) -> str:
    if not rgb or len(rgb) != 3:
        return ""
    return min(MARK_COLORS, key=lambda name: sum((a - b) ** 2 for a, b in zip(MARK_COLORS[name], rgb)))


def _marked_text(page: pymupdf.Page, annot) -> str:
    """A highlight's own lines (a bounding box would also catch the rest of the first and
    last line); a box takes everything inside it."""
    vertices = annot.vertices or []
    if annot.type[0] == pymupdf.PDF_ANNOT_HIGHLIGHT and len(vertices) >= 4:
        lines = [pymupdf.Quad(vertices[i : i + 4]).rect for i in range(0, len(vertices) - 3, 4)]
        return " ".join(" ".join(page.get_text("text", clip=rect).split()) for rect in lines).strip()
    return " ".join(page.get_text("text", clip=annot.rect).split())


def _written(page: pymupdf.Page) -> list[Mark]:
    """Text boxes the student put on the page and form fields they filled in."""
    written = []
    for annot in page.annots(types=[pymupdf.PDF_ANNOT_FREE_TEXT]):
        text = clean_text(annot.info.get("content", "")).strip()
        if text:
            written.append(Mark(text, kind="written"))
    for widget in page.widgets() or []:
        value = widget.field_value
        if widget.field_type in (pymupdf.PDF_WIDGET_TYPE_CHECKBOX, pymupdf.PDF_WIDGET_TYPE_RADIOBUTTON):
            value = "☑" if value not in (None, False, "", "Off") else ""
        value = clean_text(str(value or "")).strip()
        if value:
            label = (widget.field_label or widget.field_name or "").strip()
            written.append(Mark(f"{label}: {value}" if label else value, kind="written"))
    return written


def _page_marks(page: pymupdf.Page) -> tuple[Mark, ...]:
    marks = []
    for annot in page.annots(types=[pymupdf.PDF_ANNOT_HIGHLIGHT, pymupdf.PDF_ANNOT_SQUARE]):
        marks.append(Mark(clean_text(_marked_text(page, annot)), _color_name(annot.colors.get("stroke"))))
    return tuple(marks + _written(page))


def _is_visual(page: pymupdf.Page, template: set[int]) -> bool:
    """A hint, not a judgement: it cannot tell a chart from clip art. ``template``: images on most
    pages of the deck, such as a logo or background, say nothing; nor does a full-bleed image behind text."""
    area = abs(page.rect) or 1.0
    characters = len(page.get_text("text").strip())
    if characters < NEARLY_EMPTY:
        return True
    has_text = characters > 0
    images = 0.0
    for info in page.get_image_info(xrefs=True):
        share = abs(pymupdf.Rect(info["bbox"]) & page.rect) / area
        if info.get("xref") not in template and not (has_text and share >= BACKGROUND_SHARE):
            images += share
    return images >= VISUAL_IMAGE_SHARE or len(page.get_drawings()) >= VISUAL_DRAWINGS


def _template_images(doc: pymupdf.Document) -> set[int]:
    if doc.page_count < 4:
        return set()
    counts = Counter(xref for page in doc for xref in {image[0] for image in page.get_images()})
    return {xref for xref, count in counts.items() if count > doc.page_count * TEMPLATE_SHARE}


def clean_text(text: str) -> str:
    """Symbol fonts put bullets into Unicode's private use area, which reads as noise,
    and PDFs keep soft hyphens that break searching for a word."""
    return PRIVATE_USE.sub("•", unicodedata.normalize("NFC", text)).replace("\u00ad", "")


def _page_tables(page: pymupdf.Page) -> tuple[str, ...]:
    try:
        tables = page.find_tables().tables
    except Exception:  # table detection is best effort (odd layouts)
        return ()
    return tuple(t.to_markdown(clean=False).strip() for t in tables if t.row_count > 1 and t.col_count > 1)


def read_pages(path: Path) -> list[PageContent]:
    """Everything a PDF says, page by page."""
    with pymupdf.open(path) as doc:
        template = _template_images(doc)
        return [
            PageContent(
                number, clean_text(visible_text(page)).strip(), _page_tables(page), _page_marks(page), _is_visual(page, template)
            )
            for number, page in enumerate(doc, start=1)
        ]


def page_marks(path: Path) -> dict[int, tuple[Mark, ...]]:
    """Only the student's marks, by 1-based page number."""
    with pymupdf.open(path) as doc:
        return {number: marks for number, page in enumerate(doc, start=1) if (marks := _page_marks(page))}


def highlights(path: Path) -> dict[int, list[str]]:
    """Text the student highlighted (or boxed), by 1-based page number."""
    found: dict[int, list[str]] = {}
    with pymupdf.open(path) as doc:
        for number, page in enumerate(doc, start=1):
            for mark in _page_marks(page):
                if mark.text and mark.kind == "marked":
                    found.setdefault(number, []).append(mark.text)
    return found


def content_key(path: Path) -> tuple[str, int]:
    """``(key, pages)``. The key follows what the pages say, not the file's bytes: highlights
    live inside the PDF, so two copies of a deck differ by bytes but are one document."""
    with pymupdf.open(path) as doc:
        parts = [" ".join(page.get_text("text").split()).encode() for page in doc]
        if not any(parts):  # a scan: its images are what it says, and marks do not change them
            parts = [b"".join(doc.xref_stream_raw(image[0]) or b"" for image in page.get_images()) for page in doc]
        digest = hashlib.sha256(b"\f".join(parts)).hexdigest()
        return f"d_{digest[:12]}", len(parts)
