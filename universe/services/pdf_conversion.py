"""PDFs → Markdown by Gemini or Copilot → back into the hub.

The slides are the professor's word, and plain text extraction loses much of what they
show: charts, T-accounts, formulas, table layout. So every PDF of a subject can go out to
an AI tool that reads the pages and come back as Markdown, which Claude then gets instead.

Each exported copy carries a small stamp on every page, ``[[SL04 p.12]]``, and the tool is
told to start each page's Markdown with it. The hub never has to guess what came back:
replies may be pasted in any order, cover part of a deck or several decks at once. A check
compares each page with the PDF's own text; a page that fails keeps the raw text beside it
in the export, so nothing a tool dropped is lost.

One export may cover every subject: then each stamp starts with a short subject code,
``[[FIN SL04 p.12]]``, and an import sends each page to its own subject, wherever it was pasted.

Conversions are plain files, ``<Subject>/converted/<pdf name>.<document key>.md``, and may
be edited by hand. The originals are never touched.
"""

from __future__ import annotations

import json
import re
from collections import Counter
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Iterable

import pymupdf

from .. import config
from ..storage import Subject, atomic_write_text
from . import pdf_tools

if TYPE_CHECKING:
    from .subject_model import DocumentView, SubjectView

PART_PAGES = 30  # a chat tool answers a part this long in one go; a whole 108-page deck gets cut off
EXPORT_FOLDER = "PDFs to convert"
PROMPT_FILE = "PROMPT for Gemini or Copilot.md"
# {tool: (name, files one message takes)}: the defaults; Settings.files_per_chat keeps the student's own numbers
TOOLS = {"gemini": ("Gemini", 10), "copilot": ("Copilot", 5), "other": ("Other AI", 10)}
MAX_FILES_PER_CHAT = 50


def files_per_chat(tool: str, chosen: dict | None = None) -> int:
    """How many files go into one chat with ``tool``: the student's number, else the default."""
    try:
        value = int((chosen or {}).get(tool, 0))
    except (TypeError, ValueError):
        value = 0
    return min(value, MAX_FILES_PER_CHAT) if value > 0 else TOOLS.get(tool, TOOLS["other"])[1]


CHAT_PROMPT_FILE = "PROMPT - copy and paste.txt"  # in every chat folder, beside its PDFs
CHAT_FOLDER = "Chat {n:02d}"  # one chat's files, when an export is split for a tool's file limit
_CHAT_FOLDER = re.compile(r"Chat \d{2,}")
CODES_FILE = "subject codes.json"  # code -> subject folder, so a reply finds its subjects after a rename or a new subject
MANIFEST_FILE = "exported pages.json"  # file -> (subject folder, document key, pages), so converted copies can go

PROMPT = """Convert the attached PDF into Markdown for a student's study archive. It is lecture material \
from their professor. An AI tutor will later treat your Markdown as the exact content of these pages, \
so completeness and accuracy matter more than anything else. Convert every attached file, one after \
the other, in one reply.

0. The first page of each file repeats these instructions and has no stamp: do not convert it.
1. Every other page has a small stamp in its top right corner, like [[SL04 p.12]]. Start each page's Markdown \
with that stamp, copied exactly, on its own line. Go through the pages in order and skip none; a page \
with nothing on it is just its stamp.
2. Copy all text word for word, in its original language. Do not summarise, shorten, translate, correct \
or explain, and add nothing of your own.
3. Keep the structure: headings, nested bullet and numbered lists, bold where the page uses it.
4. Tables become Markdown tables with every row and column. T-accounts and balance sheets become tables \
with every amount. Booking entries stay exactly as written.
5. Formulas go in LaTeX, $...$ or $$...$$. Every number, unit and sign must be exact.
6. For a chart, diagram, flowchart or image that carries information, add a line starting with \
[Figure: and say what it shows: its type, axes, labels, values, the boxes and which arrows connect them. \
Skip logos and decoration. Never mix such a description into the page's own text.
7. Leave out only what repeats on every page, such as a logo, footer or page number.
8. Reply with the Markdown only: no introduction, no comments, no code fence.
9. If you cannot finish all pages in this reply, stop after a complete page and put this on a last line, \
with the next page's stamp: [[CONTINUE AT SL04 p.31]]. I will ask you to go on.
"""

FIX_PROMPT = "Please also convert the missing pages, following the same rules, starting each page with its stamp:\n"

_REF = r"(?:([A-Za-z][A-Za-z0-9]{1,5})\s+)?(SL|EX|TK|DO)\s*0*(\d+)\s*[,·:\-–—]?\s*(?:p|s|page|seite|folie|slide)\s*\.?\s*(\d+)"
_MARKER = re.compile(
    rf"<!--\s*{_REF}\s*-->|\\?\[(?:\\?\[)?\s*{_REF}\s*\\?\](?:\\?\])?",
    re.IGNORECASE,
)
_CONTINUE = re.compile(r"\\?\[(?:\\?\[)?\s*CONTINUE[^\]\n]*\\?\](?:\\?\])?\s*$", re.IGNORECASE | re.MULTILINE)
_FENCE = re.compile(r"^\s*(?:```|~~~)[\w-]*\s*$")
_FENCE_JOIN = re.compile(r"^\s*(?:```|~~~)\s*\n\s*(?:```|~~~)[\w-]*\s*$\n?", re.MULTILINE)  # two fenced parts pasted as one
_DECORATION = " \t*_#>`"
_FIGURE_LINE = re.compile(r"^\W*\[?\s*(?:Figure|Abbildung|Grafik)\s*:.*$", re.IGNORECASE | re.MULTILINE)
_IMAGE_LINK = re.compile(r"!\[[^\]]*\]\([^)]*\)")
# Math fonts without a proper Unicode map come out as Syriac to Sinhala letters or private-use
# characters: no words to compare. U+F0xx is left out: that is where Wingdings bullets land.
# U+FFFD is what a converter writes for a character it could not decode, such as the math
# italic 𝑛 and 𝑎 of a formula.
GARBLED = re.compile("[\u0700-\u0dff\u1d00-\u1dbf\ue000-\uefff\uf100-\uf8ff\ufffd]")
_LATEX_COMMAND = re.compile(r"\\[a-zA-Z]+")
_WORD = re.compile(r"[^\W\d_]{3,}")
_NUMBER = re.compile(r"[0-9]+(?:[.,][0-9]+)*")  # not \d: garbled math fonts produce Tamil and Malayalam digits
_PAGE_NUMBER = re.compile(r"(?<![0-9.,])[0-9]{1,4}(?![0-9]|[.,][0-9])")  # a whole number, as a slide prints its own
PRINTED_WINDOW = 3  # pages either side that must count on in step for a number to be the page's own

MIN_COVERAGE = 0.7  # below this share of the PDF's words, the conversion lost something
MAX_ADDED = 0.3  # above this share of words the PDF does not have, the tool made things up
PREAMBLE_NOTICE = 200  # text before the first stamp longer than this is worth mentioning


def stamp(ref: str, page: int, code: str = "") -> str:
    return f"[[{code} {ref} p.{page}]]" if code else f"[[{ref} p.{page}]]"


def _ascii(text: str) -> str:
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()


def subject_codes(names: Iterable[str]) -> dict[str, str]:
    """``{subject name: code}``: the initials (``Rechnungswesen 2`` → ``R2``) or, for one word,
    its first three letters; a second subject with the same code gets a number on it."""
    codes: dict[str, str] = {}
    taken: set[str] = set()
    for name in sorted(dict.fromkeys(names), key=str.casefold):
        words = re.findall(r"[A-Za-z]+|[0-9]+", _ascii(name))
        letters = [w for w in words if w[0].isalpha()]
        if letters and len(words) > 1:
            base = "".join(w[0] for w in words)[:4]
        else:
            base = letters[0][:3] if letters else "SUB"
        base = (base if len(base) > 1 else base + "SUB")[:4].upper()  # a stamp's code has two letters at least
        code, n = base, 2
        while code in taken:
            code, n = f"{base[:4]}{n}", n + 1
        taken.add(code)
        codes[name] = code
    return codes


# --- checking a page against the PDF -----------------------------------------


def _words(text: str) -> set[str]:
    text = unicodedata.normalize("NFKC", text)
    text = re.sub(r"(\w)[-\u00ad]\s*\n\s*(\w)", r"\1\2", text)  # words the PDF hyphenated across lines
    return {w.casefold() for w in _WORD.findall(text) if not GARBLED.search(w)}


def _numbers(text: str) -> set[str]:
    return {re.sub(r"[^0-9]", "", n) for n in _NUMBER.findall(GARBLED.sub(" ", unicodedata.normalize("NFKC", text)))}


_POWER = re.compile(r"(?<=[0-9])\s*(?:\^\s*\{\s*([0-9]+)\s*\}|\^\s*([0-9]+)|<sup>\s*([0-9]+)\s*</sup>)", re.IGNORECASE)


def _flat_powers(markdown: str) -> str:
    """``10^{8}``, ``10^8`` and ``10<sup>8</sup>`` as the PDF's text layer has them: ``108``.
    (Unicode superscripts ``10⁸`` get there by NFKC in :func:`_numbers`.)"""
    return _POWER.sub(lambda m: next(g for g in m.groups() if g), markdown)


@dataclass(frozen=True)
class PageCheck:
    """How a page's Markdown compares with the text inside the PDF."""

    coverage: float = 1.0  # share of the PDF's words found in the Markdown
    added: float = 0.0  # share of the Markdown's words the PDF does not have
    missing_numbers: tuple[str, ...] = ()
    scanned: bool = False  # no text in the PDF to compare with
    garbled: int = 0  # characters the converter could not decode: a formula's symbols are gone
    visual: bool = False  # a picture on the page holds text the PDF's text layer lacks

    @property
    def ok(self) -> bool:
        added_ok = self.added <= MAX_ADDED or self.visual  # words read off a picture are not made up
        return self.coverage >= MIN_COVERAGE and added_ok and not self.missing_numbers and not self.garbled

    def describe(self) -> str:
        if self.scanned:
            return "a scan: could not be compared with the PDF"
        problems = []
        if self.coverage < MIN_COVERAGE:
            problems.append(f"only {self.coverage:.0%} of the PDF's words are there")
        if self.missing_numbers:
            problems.append("numbers missing: " + ", ".join(self.missing_numbers[:6]))
        if self.garbled:
            problems.append(f"{self.garbled} broken characters, formula symbols lost")
        if self.added > MAX_ADDED and not self.visual:
            problems.append(f"{self.added:.0%} of the words are not in the PDF")
        return "; ".join(problems) or "matches the PDF"


_MATH_RUN = re.compile("[\U0001D400-\U0001D7FF]{2,}")  # Mathematical Alphanumeric Symbols: 𝑎, 𝟐
_PAGE_LABEL = re.compile(r"^\s*S\s*e\s*i\s*t\s*e\s*\|?\s*([0-9]+)\s*$", re.IGNORECASE | re.MULTILINE)  # "S e i t e | 30", "Seite 138"
_LONE_NUMBER = re.compile(r"\s*-?([0-9]+(?:[.,][0-9]+)*)\s*%?\s*")
AXIS_TICKS = 4  # numbers alone on their lines, in even steps, this many in a row: a chart's scale


def undouble(text: str) -> str:
    """Some math fonts (Cambria Math in Word PDFs) put every character into the text layer
    twice: "𝑎𝑎𝑛𝑛" for "𝑎𝑛", "𝟐𝟐𝟓𝟓𝟎𝟎" for "250". A run of such symbols made of pairs is halved."""
    def halve(match: re.Match) -> str:
        run = match.group(0)
        return run[0::2] if len(run) % 2 == 0 and run[0::2] == run[1::2] else run

    return _MATH_RUN.sub(halve, text)


def _doubled_math_numbers(text: str) -> set[str]:
    """Numbers in runs of doubled math symbols: such a font often maps its digits wrongly too
    ("𝟐𝟐𝟐𝟐𝟐𝟐" where the page shows 250), so they cannot be checked."""
    runs = [m.group(0) for m in _MATH_RUN.finditer(text)]
    return set().union(*(_numbers(run[0::2]) for run in runs if len(run) % 2 == 0 and run[0::2] == run[1::2]))


def _axis_numbers(raw_text: str) -> set[str]:
    """The scale of a chart: 0, 5, 10 … 50 each alone on a line, which a figure line sums up
    as "0 to 50 in steps of 5" rather than listing. Separators are ignored, so 0.5, 1.0, 1.5
    and 5000, 10.000 count in even steps too."""
    found: set[str] = set()
    run: list[tuple[int, str]] = []  # (value, text) of the current stretch in even steps

    def close() -> None:
        if len(run) >= AXIS_TICKS:
            found.update(*(_numbers(text) for _value, text in run))

    for line in raw_text.splitlines():
        match = _LONE_NUMBER.fullmatch(line)
        if not match:
            if line.strip():
                close()
                run = []
            continue
        value = int(re.sub(r"[^0-9]", "", match.group(1)))
        if len(run) >= 2 and value - run[-1][0] != run[-1][0] - run[-2][0] or run and value == run[-1][0]:
            close()
            run = run[-1:] if run and value != run[-1][0] else []
        run.append((value, match.group(1)))
    close()
    return found


def _doubled(number: str, written: set[str]) -> bool:
    """A number the text layer holds twice over: "1212" for 12 (each digit or the whole)."""
    half = len(number) // 2
    return len(number) % 2 == 0 and (
        number[:half] == number[half:] and number[:half] in written or number[0::2] == number[1::2] and number[0::2] in written
    )


def check_page(
    raw_text: str, markdown: str, page: int = 0, common: frozenset[str] = frozenset(), printed_offset: int = 0, visual: bool = False
) -> PageCheck:
    """``common`` words and numbers repeat through the document (the lecturer's name and the date
    in a running header), which the tool may drop, as it may the page's own number, also as
    printed on the slide (``printed_offset``). ``visual``: the page shows a picture whose text a
    converter may read, so words the PDF's text layer lacks are no sign of made-up content."""
    garbled = len(GARBLED.findall(markdown))
    unreliable = _doubled_math_numbers(raw_text)
    raw_text = undouble(raw_text)
    raw_words = _words(raw_text)
    if not raw_words and not _numbers(raw_text):
        return PageCheck(scanned=True, garbled=garbled)
    own_text = _LATEX_COMMAND.sub(" ", _FIGURE_LINE.sub("", _IMAGE_LINK.sub("", markdown)))
    words = _words(own_text)
    expected = raw_words - common
    coverage = len(expected & _words(markdown)) / len(expected) if expected else 1.0
    added = len(words - raw_words) / len(words) if words else 0.0
    labels = {n for label in _PAGE_LABEL.findall(raw_text) for n in (label, str(int(label)))}
    ignored = common | {str(page), str(page + printed_offset)} | labels | _axis_numbers(raw_text) | unreliable
    written = _numbers(markdown) | _numbers(_flat_powers(markdown))  # the text layer has 10^8 as 108, or as 10 and 8
    written |= {part for n in _NUMBER.findall(unicodedata.normalize("NFKC", markdown)) for part in re.split(r"[.,]", n)}  # "0,02" may come as "0, 02"
    missing = sorted((n for n in _numbers(raw_text) - written - ignored if not _doubled(n, written)), key=lambda n: (len(n), n))
    return PageCheck(coverage, added, tuple(missing), garbled=garbled, visual=visual)


def common_terms(raw_texts: list[str]) -> frozenset[str]:
    """Words and numbers on more than half of a document's pages: a running header or footer."""
    if len(raw_texts) < 4:
        return frozenset()
    counts: dict[str, int] = {}
    for text in raw_texts:
        for number in _numbers(text) | _words(text):
            counts[number] = counts.get(number, 0) + 1
    return frozenset(n for n, count in counts.items() if count > len(raw_texts) / 2)


EDGE_LINES = 3  # lines at a page's top and bottom where running headers and footers sit
RUNNING_WINDOW = 2  # a header or footer line shows again within this many pages


def _edge_lines(text: str) -> set[str]:
    lines = [line.strip() for line in text.splitlines() if line.strip() and not line.strip().isdigit()]
    return set(lines[:EDGE_LINES] + lines[-EDGE_LINES:])


REPEATED_LINE = 0.8  # a line on this share of a file's pages is a running header or footer
COURSE_HEADER = 0.25  # a line of COURSE_HEADER_WORDS words or more on this share: a chapter's header
COURSE_HEADER_WORDS = 3
SLIDE_NUMBER = re.compile(r"[0-9]{1,3}")


def _lines(text: str) -> list[str]:
    return [" ".join(line.split()) for line in text.splitlines() if line.strip()]


def repeated_lines(raw_texts: list[str]) -> frozenset[str]:
    """Whole lines that repeat through a file, wherever they sit on the page: on most pages
    (the lecturer's name, the course title), or a longer one on a good share of them (the
    chapter's header, such as "Internet of Things: Historie und Grundlagen")."""
    if len(raw_texts) < 4:
        return frozenset()
    counts: dict[str, int] = {}
    for text in raw_texts:
        for line in set(_lines(text)):
            if not line.isdigit():
                counts[line] = counts.get(line, 0) + 1
    pages = len(raw_texts)
    return frozenset(
        line for line, count in counts.items()
        if count >= REPEATED_LINE * pages or (count >= COURSE_HEADER * pages and count > 1 and len(_words(line)) >= COURSE_HEADER_WORDS)
    )


def _slide_numbers(text: str, running: set[str]) -> set[str]:
    """A slide's own number: a short number alone on its line, first or last on the page or
    next to a running header or footer line ("5" above "Dr. Rudolf Schnee")."""
    lines = _lines(text)
    found = set()
    for i, line in enumerate(lines):
        if not SLIDE_NUMBER.fullmatch(line):
            continue
        neighbours = lines[max(0, i - 1) : i] + lines[i + 1 : i + 2]
        if i in (0, len(lines) - 1) or any(n in running for n in neighbours):
            found |= {line, str(int(line))}
    return found


_OUTLINE = re.compile(r"(?:[0-9]+\.)*[0-9]+\.?\s+[^\W\d_]")  # "2.1.1 Nachfrageranalyse": the chapter a slide belongs to
CHAPTER_PAGES = 3  # an outline heading on this many pages of a file heads them, wherever it sits
RUNNING_NUMBERED = 0.5  # a line that differs only in its numbers on this share of pages: "129 | Course | © 2026"


def _headings(text: str) -> set[str]:
    """Outline headings on a page, "2.1 Situationsanalyse", but not the items of a numbered list
    such as an agenda: three or more in a row at the same depth are a list, which the page says."""
    lines = _lines(text)
    depth = [len(re.findall(r"[0-9]+", _OUTLINE.match(line).group(0))) if _OUTLINE.match(line) else 0 for line in lines]
    listed: set[int] = set()
    start = 0
    for i in range(1, len(lines) + 1):
        if i == len(lines) or depth[i] != depth[start] or not depth[i]:
            if depth[start] and i - start >= 3:
                listed.update(range(start, i))
            start = i
    return {line for i, line in enumerate(lines) if depth[i] and i not in listed}


def _mask(line: str) -> str:
    return re.sub(r"[0-9]+", "#", line)


def _numbered_running(raw_texts: list[str]) -> frozenset[str]:
    """Lines that repeat through a file but for a number in them, such as a header with the
    slide's number, "S e i t e | 30", as masks (digits as ``#``)."""
    if len(raw_texts) < 4:
        return frozenset()
    counts = Counter(mask for text in raw_texts for mask in {_mask(line) for line in _lines(text)} if "#" in mask and mask != "#")
    return frozenset(mask for mask, count in counts.items() if count >= RUNNING_NUMBERED * len(raw_texts))


def page_terms(raw_texts: list[str]) -> dict[int, frozenset[str]]:
    """Page → words and numbers a conversion may drop: the document's running header and
    footer (:func:`common_terms`, :func:`repeated_lines`), the lines that change by chapter,
    such as a footer "1.1 Marke" on a few slides in a row, at the top or bottom of
    neighbouring pages, and the slide's own printed number. The conversion prompt tells the
    converter to leave all of these out."""
    raw_texts = [undouble(text) for text in raw_texts]
    common = common_terms(raw_texts)
    repeated = repeated_lines(raw_texts)
    common = common.union(*(_words(line) | _numbers(line) for line in repeated))
    numbered = _numbered_running(raw_texts)
    edges = [_edge_lines(text) for text in raw_texts]
    headings = [_headings(text) for text in raw_texts]
    chapters = Counter(line for found in headings for line in found)
    terms = {}
    for index, lines in enumerate(edges):
        near = range(max(0, index - RUNNING_WINDOW), min(len(edges), index + RUNNING_WINDOW + 1))
        running = [line for line in lines if any(line in edges[j] for j in near if j != index)]
        running += [line for line in headings[index] if chapters[line] >= CHAPTER_PAGES or any(line in headings[j] for j in near if j != index)]
        running += [line for line in _lines(raw_texts[index]) if _mask(line) in numbered]
        footers = set(repeated) | {" ".join(line.split()) for line in running}
        terms[index + 1] = common.union(*(_words(line) | _numbers(line) for line in running), _slide_numbers(raw_texts[index], footers))
    return terms


def printed_page_offset(raw_texts: list[str]) -> int:
    """How far the numbers printed on the slides run ahead of the PDF's pages: a title slide often goes uncounted."""
    found = [_numbers(text) for text in raw_texts]
    hits = {offset: sum(str(page + offset) in numbers for page, numbers in enumerate(found, start=1)) for offset in range(-3, 301)}  # a later block of one lecture starts at slide 24
    best = max(hits, key=lambda offset: hits[offset])
    return best if hits[best] >= 3 and hits[best] > len(found) / 3 else 0


def printed_page_offsets(raw_texts: list[str]) -> dict[int, int]:
    """Page → how far its printed number runs ahead of it. Where a deck skips divider slides or
    several decks are joined, the offset changes along the way: a number counts as the page's
    when the pages around it count on in step with it. Numbers that repeat next door (years,
    chart axes) are not page numbers; a page with no clear winner keeps the document's offset."""
    default = printed_page_offset(raw_texts)
    lone = [{int(n) for n in _PAGE_NUMBER.findall(text)} for text in raw_texts]
    offsets = {}
    for index, numbers in enumerate(lone):
        near = [j for j in range(max(0, index - PRINTED_WINDOW), min(len(lone), index + PRINTED_WINDOW + 1)) if j != index]
        repeated = set().union(*(lone[j] for j in near)) if near else set()  # a page's own number never shows again next door
        support = {x - index: sum(x + j - index in lone[j] for j in near) for x in numbers - repeated}
        best = max(support.values(), default=0)
        winners = [offset for offset, count in support.items() if count == best]
        offsets[index + 1] = winners[0] - 1 if best >= 2 and len(winners) == 1 else default
    return offsets


# --- parsing what came back --------------------------------------------------


def _unfence(text: str) -> str:
    lines = text.strip().splitlines()
    if lines and _FENCE.match(lines[0]):
        lines = lines[1:]
    if lines and _FENCE.match(lines[-1]):
        lines = lines[:-1]
    return "\n".join(lines)


def parse_converted(text: str) -> tuple[list[tuple[int, int, str]], str]:
    """``([(document number, page, markdown), …], text before the first stamp)``. A page
    stamped twice is kept twice, in order; the last one wins when saved."""
    pages, preamble = parse_coded(text)
    return [(number, page, body) for _code, number, page, body in pages], preamble


def parse_coded(text: str) -> tuple[list[tuple[str, int, int, str]], str]:
    """As :func:`parse_converted`, with each page's subject code first (``""``: none)."""
    text = _CONTINUE.sub("", _FENCE_JOIN.sub("", _unfence(text)))
    # At the start of a line, after decoration: "see [[SL01 p.2]]" in running text is no page boundary.
    matches = [m for m in _MARKER.finditer(text) if not text[text.rfind("\n", 0, m.start()) + 1 : m.start()].strip(_DECORATION + "\\")]
    pages = []
    for i, match in enumerate(matches):
        groups = match.groups()  # (code, kind, number, page) for <!-- … -->, then the same for [[…]]
        code, _kind, number, page = groups[:4] if groups[1] else groups[4:]
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        head, sep, tail = text[match.end() : end].partition("\n")
        # On its own line the stamp takes its closing ** along; text after it keeps its opening **.
        body = (tail if not head.strip(_DECORATION + "\\") else head.lstrip(" \t") + sep + tail).rstrip()
        if i + 1 < len(matches):  # "## [[SL04 p.2]]": the decoration before a stamp is not page text
            lines = body.split("\n")
            lines[-1] = lines[-1].rstrip(_DECORATION)
            body = "\n".join(lines).rstrip()
        pages.append(((code or "").upper(), int(number), int(page), body.strip("\n")))
    preamble = text[: matches[0].start()].strip(_DECORATION + "\n") if matches else text.strip()
    return pages, preamble


# --- stored conversions ------------------------------------------------------


FILE_STEM_CHARS = 120  # a file name may have 255 bytes, an umlaut takes two, and ids and parts come on top


def _file_stem(name: str) -> str:
    """Readable and safe; macOS hands out decomposed umlauts, which would turn into dashes."""
    return re.sub(r"[^\w .()-]+", "-", unicodedata.normalize("NFC", name)).strip()[:FILE_STEM_CHARS].strip()


RETRIED_FILE = ".retried pages.json"  # document key -> pages the local converters already read again


def retried_pages(subject: Subject) -> dict[str, set[int]]:
    """Pages failing their check that the background has read once more, so it does not loop on them."""
    try:
        data = json.loads((subject.converted_dir / RETRIED_FILE).read_text(encoding="utf-8"))
        return {key: {int(n) for n in pages} for key, pages in data.items()}
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


def mark_retried(subject: Subject, key: str, pages: Iterable[int]) -> None:
    known = retried_pages(subject)
    known[key] = known.get(key, set()) | set(pages)
    atomic_write_text(subject.converted_dir / RETRIED_FILE, json.dumps({k: sorted(v) for k, v in known.items()}))


CLAUDE_FILE = ".claude pages.json"  # document key -> page -> what Claude's submissions of it came to
MAX_ATTEMPTS = 2  # failed submissions after which a page is accepted with a warning
OPEN, ACCEPTED_WITH_WARNING, SKIPPED = "open", "accepted_with_warning", "skipped"
SETTLED = (ACCEPTED_WITH_WARNING, SKIPPED)  # not served to Claude again


def claude_pages(subject: Subject) -> dict[str, dict[int, dict]]:
    """One record per page Claude submitted and the check failed: ``attempts``, ``status``
    (:data:`OPEN`, :data:`ACCEPTED_WITH_WARNING` or :data:`SKIPPED` with a ``reason``), the best submission so far (``best``,
    ``score``) and what the check found (``warning``). A page that passes has no record."""
    try:
        data = json.loads((subject.converted_dir / CLAUDE_FILE).read_text(encoding="utf-8"))
        return {key: {int(n): dict(record) for n, record in pages.items()} for key, pages in data.items()}
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


def save_claude_pages(subject: Subject, records: dict[str, dict[int, dict]]) -> None:
    data = {key: {str(n): record for n, record in sorted(pages.items())} for key, pages in records.items() if pages}
    atomic_write_text(subject.converted_dir / CLAUDE_FILE, json.dumps(data, ensure_ascii=False))


def check_score(check: PageCheck) -> tuple:
    """Higher is better: passing first, then the share of words, then fewer lost numbers."""
    return (check.ok, round(check.coverage, 4), -len(check.missing_numbers), -check.garbled)


def weak_pages(subject: Subject, key: str, path: Path) -> list[int]:
    """Converted pages of one PDF that fail their check. Cheaper than reading the subject:
    the PDF's text and pictures only, no table detection."""
    done = load_pages(subject, key)
    if not done:
        return []
    texts = pdf_tools.page_texts(path)
    visual = pdf_tools.visual_pages(path)
    terms, offsets = page_terms(texts), printed_page_offsets(texts)
    return [
        n for n, markdown in sorted(done.items())
        if 1 <= n <= len(texts) and not check_page(texts[n - 1], markdown, n, terms.get(n, frozenset()), offsets.get(n, 0), visual[n - 1]).ok
    ]


def converted_path(subject: Subject, key: str) -> Path | None:
    return next(iter(sorted(subject.converted_dir.glob(f"*.{key}.md"))), None)


def load_pages(subject: Subject, key: str) -> dict[int, str]:
    """``{page: markdown}`` of a document's conversion."""
    path = converted_path(subject, key)
    if path is None:
        return {}
    try:
        pages, _ = parse_converted(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):  # load_subject reports it
        return {}
    return {page: body for _, page, body in pages}


def save_pages(subject: Subject, key: str, title: str, ref: str, pages: dict[int, str]) -> Path:
    path = converted_path(subject, key)
    if path is None:
        name = _file_stem(Path(title).stem)
        path = subject.converted_dir / f"{name}.{key}.md"
    head = f"<!-- Conversion of {title}. Edit freely, but keep the page stamps. -->\n\n"
    atomic_write_text(path, head + "\n\n".join(f"{stamp(ref, n)}\n\n{pages[n]}".rstrip() for n in sorted(pages)) + "\n")
    return path


# --- out: stamped copies for the tool ----------------------------------------


@dataclass
class PdfExport:
    folder: Path
    files: list[Path] = field(default_factory=list)
    chats: list[Path] = field(default_factory=list)  # one folder per chat, when split by files_per_chat
    holds: dict[Path, tuple[str, str, list[int]]] = field(default_factory=dict)  # file -> (subject folder, document key, pages)
    already_converted: int = 0  # documents left out because they are complete
    problems: list[str] = field(default_factory=list)  # documents left out because they cannot be read


def _stamp_page(page: pymupdf.Page, text: str) -> None:
    """Top right, in the corner as the page is shown, whatever its rotation: outside the content."""
    width = pymupdf.get_text_length(text, fontname="helv", fontsize=7)
    point = pymupdf.Point(page.rect.width - 6 - width, 9) * page.derotation_matrix
    page.insert_text(point, text, fontname="helv", fontsize=7, color=(0.45, 0.45, 0.45), rotate=page.rotation)


def _ranges(pages: list[int], limit: int) -> list[tuple[int, int]]:
    """Runs of consecutive pages, none longer than ``limit`` (0: no limit)."""
    runs: list[tuple[int, int]] = []
    for page in pages:
        if runs and page == runs[-1][1] + 1 and (not limit or page - runs[-1][0] < limit):
            runs[-1] = (runs[-1][0], page)
        else:
            runs.append((page, page))
    return runs


COVER_SIZE = pymupdf.paper_rect("a4")


def _cover_page(copy: pymupdf.Document) -> None:
    """The prompt as the file's first page, so the tool gets it with the file: nothing to paste."""
    box = COVER_SIZE + (40, 40, -40, -40)
    for size in (9, 8, 7, 6, 5, 4):
        page = copy.new_page(0, width=COVER_SIZE.width, height=COVER_SIZE.height)
        if page.insert_textbox(box, PROMPT, fontname="helv", fontsize=size) >= 0 or size == 4:
            return
        copy.delete_page(0)


def _write_copies(
    document: "DocumentView", pages: list[int], folder: Path, part_pages: int, code: str = "", cover: bool = False
) -> list[tuple[Path, list[int]]]:
    files = []
    runs = _ranges(pages, part_pages)
    stem = _file_stem(document.path.stem)
    name = f"{code} {document.ref}" if code else document.ref
    with pymupdf.open(document.path) as source:
        for first, last in runs:
            whole = (first, last) == (1, source.page_count)
            target = folder / (f"{name} {stem}.pdf" if whole else f"{name} {stem} (p{first}-{last}).pdf")
            copy = pymupdf.open()
            copy.insert_pdf(source, from_page=first - 1, to_page=last - 1, annots=False)
            for offset, page in enumerate(copy):
                _stamp_page(page, stamp(document.ref, first + offset, code))
            if cover:
                _cover_page(copy)
            copy.save(target, garbage=3, deflate=True)
            copy.close()
            files.append((target, [p for p in pages if first <= p <= last]))
    return files


def _fresh_folder(folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.iterdir():  # this folder belongs to the hub: last time's copies are stale
        if old.is_dir() and _CHAT_FOLDER.fullmatch(old.name):
            _fresh_folder(old)
            try:
                old.rmdir()
            except OSError:  # the student put something of their own in there
                pass
        elif old.is_file() and old.suffix.lower() in (".pdf", ".md", ".txt", ".json"):
            old.unlink()


def _export_documents(view: "SubjectView", result: PdfExport, only_missing: bool, part_pages: int, code: str = "", cover: bool = False) -> None:
    for document in view.documents:
        if document.excluded:
            continue
        if not document.page_count:
            result.problems.append(f"{f'{view.name}: ' if code else ''}{document.path.name} could not be read.")
            continue
        done = load_pages(view.subject, document.key) if only_missing else {}
        pages = [n for n in range(1, document.page_count + 1) if n not in done]
        if not pages:
            result.already_converted += 1
            continue
        try:
            for path, held in _write_copies(document, pages, result.folder, part_pages, code, cover):
                result.files.append(path)
                result.holds[path] = (view.subject.path.name, document.key, held)
        except Exception as exc:  # one bad file must not stop the others
            result.problems.append(f"{document.path.name} could not be written: {exc}")


def export_pdfs(view: "SubjectView", only_missing: bool = True, part_pages: int = PART_PAGES) -> PdfExport:
    """Stamped copies of every document of the subject, in a folder of their own, with the prompt
    next to them. By default only the pages that still need converting; big decks go out in parts."""
    result = PdfExport(view.subject.claude_dir / EXPORT_FOLDER)
    _fresh_folder(result.folder)
    _export_documents(view, result, only_missing, part_pages)
    atomic_write_text(result.folder / PROMPT_FILE, PROMPT)
    _write_manifest(result)
    return result


def shared_export_folder() -> Path:
    """Where the export of every subject goes: one folder for all, beside the subjects."""
    return config.data_root() / EXPORT_FOLDER


def _split_into_chats(result: PdfExport, files_per_chat: int) -> None:
    """``Chat 01``, ``Chat 02``, …: as many files each as the tool takes in one message, in export order."""
    if files_per_chat <= 0 or not result.files:
        return
    moved = []
    for start in range(0, len(result.files), files_per_chat):
        chat = result.folder / CHAT_FOLDER.format(n=start // files_per_chat + 1)
        chat.mkdir(exist_ok=True)
        for path in result.files[start : start + files_per_chat]:
            target = path.replace(chat / path.name)
            moved.append(target)
            if path in result.holds:
                result.holds[target] = result.holds.pop(path)
        atomic_write_text(chat / CHAT_PROMPT_FILE, PROMPT)  # open it, select all, copy, paste: nothing to look for
        result.chats.append(chat)
    result.files = moved


def _write_manifest(result: PdfExport) -> None:
    held = {str(path.relative_to(result.folder)): list(item) for path, item in result.holds.items()}
    atomic_write_text(result.folder / MANIFEST_FILE, json.dumps(held, ensure_ascii=False, indent=1))


def prune_export(subjects: Iterable[Subject], folder: Path | None = None) -> int:
    """Deletes the exported copies whose pages all have Markdown now, and a chat folder left with
    nothing else; returns how many files went. Only files the export wrote are touched."""
    folder = folder or shared_export_folder()
    try:
        held = json.loads((folder / MANIFEST_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    if not isinstance(held, dict):
        return 0
    by_folder = {s.path.name: s for s in subjects}
    converted: dict[tuple[str, str], set[int]] = {}
    removed = 0
    for name, item in list(held.items()):
        try:
            subject_folder, key, pages = item
        except (TypeError, ValueError):
            continue
        path = folder / name
        if not path.exists():
            del held[name]
            continue
        subject = by_folder.get(subject_folder)
        if subject is None:
            continue
        if (subject_folder, key) not in converted:
            converted[(subject_folder, key)] = set(load_pages(subject, key))
        done = converted[(subject_folder, key)]
        if pages and set(pages) <= done:
            try:
                path.unlink()
            except OSError:
                continue
            del held[name]
            removed += 1
    for chat in folder.iterdir() if folder.is_dir() else ():
        if chat.is_dir() and _CHAT_FOLDER.fullmatch(chat.name) and not any(p.suffix.lower() == ".pdf" for p in chat.iterdir()):
            (chat / CHAT_PROMPT_FILE).unlink(missing_ok=True)
            try:
                chat.rmdir()
            except OSError:  # the student put something of their own in there
                pass
    if removed:
        atomic_write_text(folder / MANIFEST_FILE, json.dumps(held, ensure_ascii=False, indent=1))
    return removed


def export_all_pdfs(
    views: list["SubjectView"],
    only_missing: bool = True,
    part_pages: int = PART_PAGES,
    folder: Path | None = None,
    files_per_chat: int = 0,
    cover: bool = True,
) -> PdfExport:
    """Stamped copies from every subject at once, the first view's first, so one chat converts
    as much as it can. Each stamp carries its subject's code; :func:`import_anywhere` sends every
    page back to its own subject. ``files_per_chat`` (0: no limit) splits the files into one
    folder per chat; ``cover`` puts the prompt on each file's first page."""
    result = PdfExport(folder or shared_export_folder())
    _fresh_folder(result.folder)
    codes = subject_codes(v.name for v in views)
    for view in views:
        _export_documents(view, result, only_missing, part_pages, codes[view.name], cover)
    _split_into_chats(result, files_per_chat)
    _write_manifest(result)
    atomic_write_text(result.folder / CODES_FILE, json.dumps({codes[v.name]: v.subject.path.name for v in views}, ensure_ascii=False, indent=1))
    atomic_write_text(result.folder / PROMPT_FILE, PROMPT)
    return result


def saved_codes(folder: Path | None = None) -> dict[str, str]:
    """``{code: subject folder name}`` from the last export of every subject."""
    try:
        data = json.loads(((folder or shared_export_folder()) / CODES_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {str(code).upper(): str(name) for code, name in data.items()} if isinstance(data, dict) else {}


# --- in: importing what came back --------------------------------------------


@dataclass
class DocumentReport:
    ref: str
    title: str
    imported: list[int] = field(default_factory=list)
    missing: list[int] = field(default_factory=list)  # pages still without Markdown
    weak: list[tuple[int, str]] = field(default_factory=list)  # (page, what the check found)
    subject: str = ""  # set when the reply covered several subjects
    code: str = ""  # the subject's code in the stamps


@dataclass
class ConversionReport:
    documents: list[DocumentReport] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    removed_files: int = 0  # exported copies deleted because all their pages are converted now

    @property
    def imported_pages(self) -> int:
        return sum(len(d.imported) for d in self.documents)

    def merge(self, report: "ConversionReport") -> None:
        """Adds a later import; a page imported again counts once, with its latest check."""
        self.problems += [problem for problem in report.problems if problem not in self.problems]
        self.removed_files += report.removed_files
        for new in report.documents:
            known = next((d for d in self.documents if (d.code, d.ref) == (new.code, new.ref)), None)
            if known is None:
                self.documents.append(new)
                continue
            redone = set(new.imported)
            known.imported = sorted(set(known.imported) | redone)
            known.weak = [item for item in known.weak if item[0] not in redone] + new.weak
            known.missing = new.missing

    def summary(self) -> str:
        if not self.documents and not self.problems:
            return "Nothing to import."
        lines = list(self.problems)
        for doc in self.documents:
            line = f"{f'{doc.subject} · ' if doc.subject else ''}{doc.ref} {doc.title}: {len(doc.imported)} page(s) imported"
            line += f", {page_list(doc.missing)} still missing" if doc.missing else ", complete"
            lines.append(line)
            lines += [f"   page {page}: {what}" for page, what in doc.weak[:8]]
            if len(doc.weak) > 8:
                lines.append(f"   and {len(doc.weak) - 8} more pages to check")
        if self.removed_files:
            lines.append(f"Deleted {self.removed_files} converted PDF{'s' * (self.removed_files != 1)} from the export folder.")
        return "\n".join(lines)

    def fix_request(self) -> str:
        """What to ask the tool next, for the pages still missing."""
        wanted = [f"{f'{doc.code} ' if doc.code else ''}{doc.ref} pages {page_list(doc.missing)}" for doc in self.documents if doc.missing]
        return FIX_PROMPT + "\n".join(wanted) if wanted else ""


def page_list(pages: list[int]) -> str:
    """``[1, 2, 3, 7]`` → ``"p.1-3, 7"``."""
    return "p." + ", ".join(f"{a}-{b}" if a != b else str(a) for a, b in _ranges(sorted(pages), 0))


def _parsed(text: str, report: ConversionReport) -> list[tuple[str, int, int, str]]:
    pages, preamble = parse_coded(text)
    if not pages:
        report.problems.append(
            "No page stamps found, so the hub cannot tell which pages this is. "
            "Ask the tool to start each page with the stamp from its corner, like [[SL04 p.12]]."
        )
    elif len(preamble) > PREAMBLE_NOTICE:
        report.problems.append(f"Ignored {len(preamble):,} characters before the first page stamp.")
    return pages


def import_converted(view: "SubjectView", text: str) -> ConversionReport:
    """Merge one tool reply into the stored conversions, page by page. Subject codes in the
    stamps are not looked at: everything goes to ``view`` (see :func:`import_anywhere`)."""
    report = ConversionReport()
    _import_pages(view, [(number, page, body) for _code, number, page, body in _parsed(text, report)], report)
    return report


def import_anywhere(
    text: str,
    here: "SubjectView",
    subjects: Iterable[Subject],
    load: Callable[[Subject], "SubjectView"],
    codes_folder: Path | None = None,
) -> ConversionReport:
    """Merge a reply that may cover several subjects: a stamp with a subject code goes to that
    subject (``subjects`` are all of them, ``load`` reads one), a stamp without one to ``here``."""
    report = ConversionReport()
    pages = _parsed(text, report)
    by_folder = {s.path.name: s for s in subjects}
    by_folder.setdefault(here.subject.path.name, here.subject)
    known = {code: by_folder[folder] for code, folder in saved_codes(codes_folder).items() if folder in by_folder}
    for subject_name, code in subject_codes(s.name for s in by_folder.values()).items():
        subject = next(s for s in by_folder.values() if s.name == subject_name)
        known.setdefault(code, subject)
    grouped: dict[str, list[tuple[int, int, str]]] = {}
    for code, number, page, body in pages:
        if code and code not in known:
            problem = f"No subject has the code {code} (stamp [[{code} … p.{page}]]): left out."
            if problem not in report.problems:
                report.problems.append(problem)
            continue
        if code and known[code].path == here.subject.path:
            code = ""  # this subject's own pages, with or without the code
        grouped.setdefault(code, []).append((number, page, body))
    several = len(grouped) > 1 or "" not in grouped
    for code, items in grouped.items():
        view = here if not code else load(known[code])
        done = len(report.documents)
        _import_pages(view, items, report)
        for doc in report.documents[done:]:
            doc.subject = view.name if several else ""
            doc.code = code
    return report


def _import_pages(view: "SubjectView", pages: list[tuple[int, int, str]], report: ConversionReport) -> None:
    by_number = {d.number: d for d in view.documents}
    received: dict[int, dict[int, str]] = {}
    for number, page, body in pages:
        document = by_number.get(number)
        if document is None:
            problem = f"No document number {number} in {view.name}: is this reply from another subject?"
            if problem not in report.problems:
                report.problems.append(problem)
        elif not 1 <= page <= document.page_count:
            report.problems.append(f"{document.ref} has {document.page_count} pages, but a stamp says page {page}.")
        else:
            received.setdefault(number, {})[page] = body
    for number, new_pages in received.items():
        document = by_number[number]
        stored = load_pages(view.subject, document.key) | new_pages
        save_pages(view.subject, document.key, document.title, document.ref, stored)
        raw = {p.number: p.raw_text for p in document.pages} or dict(enumerate(pdf_tools.page_texts(document.path), start=1))
        texts = [raw.get(n, "") for n in range(1, document.page_count + 1)]
        terms, offsets = page_terms(texts), printed_page_offsets(texts)
        visual = {p.number: p.visual for p in document.pages} or dict(enumerate(pdf_tools.visual_pages(document.path), start=1))
        doc_report = DocumentReport(document.ref, document.title, sorted(new_pages))
        doc_report.missing = [n for n in range(1, document.page_count + 1) if n not in stored]
        for page in sorted(new_pages):
            result = check_page(raw.get(page, ""), new_pages[page], page, terms.get(page, frozenset()), offsets.get(page, 0), visual.get(page, False))
            if not result.ok:
                doc_report.weak.append((page, result.describe()))
        report.documents.append(doc_report)


def import_files(view: "SubjectView | None", paths: list[Path], into: Callable[[str], ConversionReport] | None = None) -> ConversionReport:
    """Import Markdown files; the stamps inside say what they are, not their names. ``into``
    imports one file's text instead of :func:`import_converted` into ``view``, e.g. :func:`import_anywhere`."""
    into = into or (lambda text: import_converted(view, text))
    combined = ConversionReport()
    for path in paths:
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            combined.problems.append(f"{path.name}: could not read it ({exc}).")
            continue
        report = into(text)
        combined.documents += report.documents
        combined.problems += [f"{path.name}: {problem}" for problem in report.problems]
    return combined
