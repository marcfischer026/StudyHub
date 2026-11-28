"""Tests for the Tutor's answer field: spelling marks and the calculator."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("UNIVERSE_DATA_DIR", tempfile.mkdtemp())
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import universe  # noqa: E402,F401
from universe.config import Settings  # noqa: E402
from universe.ui.main_window import MainWindow  # noqa: E402,F401  (before PySide6, see test_tutor_chat)

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from universe.services import calculator, spelling  # noqa: E402
from universe.ui.tutor_panel import TutorPanel  # noqa: E402

app = QApplication.instance() or QApplication([])

FIXES = {"funktion": "Funktion", "ableitung": "Ableitung", "teh": "the"}


def fake_checker(word: str, language: str) -> str | None:
    return FIXES.get(word)


class CalculatorTests(unittest.TestCase):
    def test_sums(self):
        cases = {
            "10*5=": "50",
            "Das sind dann 3*4+2=": "14",
            "2,5*2=": "5",
            "0,1+0,2=": "0,3",
            "1/3=": "0.3333333333",
            "2^10=": "1024",
            "√16=": "4",
            "2π=": "6.283185307",
            "10:4=": "2.5",
            "20%*50=": "10",
            "2(3+4)=": "14",
            "Antwort: 7-2=": "5",
        }
        for text, result in cases.items():
            self.assertEqual(calculator.result_for(text), result, text)

    def test_no_sum_no_result(self):
        for text in ("x=", "5=", "abc=", "1/0=", "9**9999=", "a==", "f(x)=", "__import__('os')="):
            self.assertIsNone(calculator.result_for(text), text)


class SpellingTests(unittest.TestCase):
    def test_words_and_sentence_starts(self):
        text = spelling.fix_text("die ableitung der funktion ist 2x. das ist teh end", checker=fake_checker)
        self.assertEqual(text, "Die Ableitung der Funktion ist 2x. Das ist the end")

    def test_math_and_letters_stay(self):
        self.assertEqual(spelling.fix_text("a", checker=fake_checker), "a")
        self.assertEqual(spelling.fix_word("NaCl", checker=fake_checker), "NaCl")
        self.assertEqual(spelling.fix_word("GmbH", "x ", checker=fake_checker), "GmbH")
        self.assertEqual(spelling.fix_text("x2 und funktion3", checker=fake_checker), "x2 und funktion3")

    def test_a_broken_checker_never_breaks_typing(self):
        def broken(word, language):
            raise RuntimeError

        self.assertEqual(spelling.fix_word("hallo", checker=broken), "Hallo")


class AnswerFieldTests(unittest.TestCase):
    def setUp(self):
        spelling._mac_checker.cache_clear()
        self.original = spelling.default_checker
        spelling.default_checker = lambda: fake_checker
        self.panel = TutorPanel(settings=Settings())
        self.panel.settings.save = lambda: None

    def tearDown(self):
        spelling.default_checker = self.original

    def type(self, text: str) -> str:
        QTest.keyClicks(self.panel.input, text)
        return self.panel.input.text()

    def test_words_are_only_marked_never_changed(self):
        self.assertEqual(self.type("die funktion ist"), "die funktion ist")
        marked = {self.panel.input.text()[start:end]: fixed for start, end, fixed in self.panel._misspelled}
        self.assertEqual(marked, {"die": "Die", "funktion": "Funktion"})  # "ist" is still being typed

    def test_hover_shows_the_suggestion(self):
        self.type("die funktion ")
        start = self.panel.input.text().index("funktion")
        self.panel.input.setCursorPosition(start + 3)
        x = self.panel.input.cursorRect().center().x()
        self.panel.input.setCursorPosition(len(self.panel.input.text()))
        self.assertEqual(self.panel._suggestion_at(x), "funktion → Funktion")

    def test_spelling_can_be_switched_off(self):
        self.panel.settings.tutor_spelling = False
        self.assertEqual(self.type("die funktion "), "die funktion ")
        self.assertEqual(self.panel._misspelled, [])

    def test_calculator_only_when_switched_on(self):
        self.assertEqual(self.type("10*5="), "10*5=")
        self.panel.input.clear()
        self.panel.calc.setChecked(True)
        self.assertEqual(self.type("10*5="), "10*5=50")


if __name__ == "__main__":
    unittest.main()
