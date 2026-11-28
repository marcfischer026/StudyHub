"""Spelling help for the Tutor's answer field: capitals and typos, fixed as a word is finished.

Words are checked with the macOS spell checker (German nouns get their capital: "funktion" →
"Funktion"); a sentence starts with a capital. Without the spell checker (another platform,
no pyobjc) only the sentence start is fixed. Math stays as typed: no word with digits, no
single letters (variables, answer letters), nothing in capitals (acronyms) is touched.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from functools import lru_cache

# A checker: (word, language) -> the correction, or None when the word is fine or there is no sure fix.
Checker = Callable[[str, str], "str | None"]

WORD = re.compile(r"[^\W\d_]+(?:['’-][^\W\d_]+)*$")  # letters only, apostrophes and hyphens inside
SENTENCE_END = re.compile(r"(?:^|[.!?]\s+|\n\s*)$")


@lru_cache(maxsize=1)
def _mac_checker() -> Checker | None:
    try:
        from AppKit import NSSpellChecker
        from Foundation import NSMakeRange
    except ImportError:
        return None
    checker = NSSpellChecker.sharedSpellChecker()

    def misspelled(word: str, language: str) -> bool:
        found = checker.checkSpellingOfString_startingAt_language_wrap_inSpellDocumentWithTag_wordCount_(word, 0, language, False, 0, None)
        return found[0].length > 0

    def check(word: str, language: str) -> str | None:
        languages = [language] if language in ("de", "en") else ["de", "en"]
        if not all(misspelled(word, lang) for lang in languages):
            return None  # right in the language, or in one of the two when it is open
        for lang in languages:
            fix = checker.correctionForWordRange_inString_language_inSpellDocumentWithTag_(NSMakeRange(0, len(word)), word, lang, 0)
            if fix:
                return str(fix)
        return None

    return check


def default_checker() -> Checker | None:
    return _mac_checker()


def sentence_start(before: str) -> bool:
    """Whether a word after ``before`` starts a sentence."""
    return bool(SENTENCE_END.search(before))


def fix_word(word: str, before: str = "", language: str = "auto", checker: Checker | None = None) -> str:
    """``word`` as it should be written after the text ``before`` ("" = the start of the answer)."""
    if len(word) < 2 or not WORD.match(word) or (word.isupper() and len(word) > 1):
        return word
    fixed = word
    if checker is not None:
        try:
            fixed = checker(word, language) or word
        except Exception:  # the spell checker is a nicety: typing never fails because of it
            fixed = word
        # Only the spelling of this one word: a fix that splits it or turns it into something else entirely is not taken.
        if not WORD.match(fixed) or abs(len(fixed) - len(word)) > 2:
            fixed = word
    if sentence_start(before):
        fixed = fixed[0].upper() + fixed[1:]
    return fixed


def fix_text(text: str, language: str = "auto", checker: Checker | None = None) -> str:
    """Every word of ``text`` fixed, e.g. an answer sent before its last word was finished."""
    out, last = [], 0
    for match in re.finditer(r"[^\W\d_]+(?:['’-][^\W\d_]+)*", text):
        start, end = match.span()
        if end < len(text) and (text[end].isdigit() or text[end] == "_") or start > 0 and (text[start - 1].isdigit() or text[start - 1] == "_"):
            continue  # part of something like x2 or 3x: math, not a word
        out.append(text[last:start])
        out.append(fix_word(match.group(), text[:start], language, checker))
        last = end
    out.append(text[last:])
    return "".join(out)
