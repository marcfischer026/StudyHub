"""Coloured marker pens in the notes, stored in Markdown as ``<mark class="yellow">…</mark>``.

Qt's Markdown reader and writer know no highlight, so the editor carries each mark through
them as a pair of private-use characters: :func:`to_sentinels` before reading a file,
:func:`to_tags` after writing one. :func:`split_line` gives everything that reads ``notes.md``
a line's own text and what was marked in it.
"""

from __future__ import annotations

import re

COLORS = ("yellow", "green", "blue", "pink")  # the PDF highlighter's colours
CLOSE = ""
OPEN = {color: chr(0xE001 + i) for i, color in enumerate(COLORS)}
COLOR_OF = {char: color for color, char in OPEN.items()}
SENTINEL = re.compile(f"[{CLOSE}{''.join(OPEN.values())}]")
TAG = re.compile(r'<mark(?:\s+class="([a-z]+)")?\s*>|</mark>')


def _color(match: re.Match) -> str:
    """Colour a tag opens; "" for a closing tag. A bare or unknown ``<mark>`` is yellow."""
    if match.group(0) == "</mark>":
        return ""
    return match.group(1) if match.group(1) in COLORS else COLORS[0]


def to_sentinels(markdown: str) -> str:
    """Markdown from disk, with each mark tag as one character Qt's reader leaves alone."""
    return TAG.sub(lambda m: OPEN.get(_color(m), CLOSE), SENTINEL.sub("", markdown))


def to_tags(markdown: str) -> str:
    """Markdown from Qt's writer, with the sentinels as tags again."""
    return SENTINEL.sub(lambda m: f'<mark class="{COLOR_OF[m.group(0)]}">' if m.group(0) in COLOR_OF else "</mark>", markdown)


def strip(markdown: str) -> str:
    return TAG.sub("", markdown)


def split_line(line: str, open_color: str = "") -> tuple[str, tuple[tuple[str, str], ...], str]:
    """One line of ``notes.md`` → its text without tags, the ``(colour, text)`` pieces marked in
    it, and the colour still open at its end: saved paragraphs wrap, so a mark can span lines."""
    plain: list[str] = []
    marks: list[tuple[str, str]] = []
    color, at = open_color, 0
    for match in [*TAG.finditer(line), None]:
        chunk = line[at : match.start()] if match else line[at:]
        plain.append(chunk)
        if color and chunk.strip():
            marks.append((color, " ".join(chunk.split())))
        if match:
            color, at = _color(match), match.end()
    return "".join(plain), tuple(marks), color
