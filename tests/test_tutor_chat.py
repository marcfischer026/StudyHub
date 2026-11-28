"""Tests for the tutor chat's look and its multiple-choice questions."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("UNIVERSE_DATA_DIR", tempfile.mkdtemp())
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import universe  # noqa: E402,F401
from universe.config import Settings  # noqa: E402
from universe.ui.main_window import MainWindow  # noqa: E402,F401  (before PySide6: lancedb fails to import after it on Python 3.15)

from PySide6.QtCore import QEvent, QUrl  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from tests.test_ai_panels import wait_until  # noqa: E402
from universe.services import learning_path, tutor, updater  # noqa: E402
from universe.storage import Workspace  # noqa: E402
from universe.ui import style, tutor_panel  # noqa: E402
from universe.ui.tutor_panel import TutorPanel  # noqa: E402

app = QApplication.instance() or QApplication([])

CHOICE = """Die Bilanz hat zwei Seiten.

```choice
question: Welche Seite zeigt die Mittelherkunft?
A) Aktiva
B) Passiva
C) Anhang
answer: B
why: Die Passivseite zeigt, woher das Kapital kommt.
```"""


class ChoiceTests(unittest.TestCase):
    def test_a_block_becomes_question_options_and_answer(self):
        text, choice = tutor.parse_choice(CHOICE)
        self.assertEqual(text, "Die Bilanz hat zwei Seiten.")
        self.assertEqual(choice.question, "Welche Seite zeigt die Mittelherkunft?")
        self.assertEqual(choice.options, [("A", "Aktiva"), ("B", "Passiva"), ("C", "Anhang")])
        self.assertEqual((choice.answer, choice.why), ("B", "Die Passivseite zeigt, woher das Kapital kommt."))

    def test_loose_formats_and_a_missing_answer(self):
        _, choice = tutor.parse_choice("```mc\nWas ist 2+2?\n- (a) 3\n- (b) 4\nAntwort: (b)\n```")
        self.assertEqual((choice.question, choice.options, choice.answer), ("Was ist 2+2?", [("A", "3"), ("B", "4")], "B"))
        _, choice = tutor.parse_choice("```choice\nquestion: ?\nA) x\nB) y\nanswer: E\n```")
        self.assertEqual(choice.answer, "")
        self.assertEqual(tutor.parse_choice("```choice\nnur Text\n```")[1], None)

    def test_plain_a_b_c_options_become_buttons_too(self):
        text, choice = tutor.parse_choice("Gut!\n\nWas zeigt die Passivseite?\n\na) Mittelverwendung\nb) Mittelherkunft\nc) Gewinn\n\nWas meinst du?")
        self.assertEqual(text, "Gut!\n\nWas zeigt die Passivseite?\n\nWas meinst du?")
        self.assertEqual(choice.options, [("A", "Mittelverwendung"), ("B", "Mittelherkunft"), ("C", "Gewinn")])
        self.assertEqual(choice.answer, "")  # the tutor judges the pick in its next reply
        self.assertEqual(tutor.choice_answer(choice, "B"), "B) Mittelherkunft")
        text, choice = tutor.parse_choice("Welche Seite?\n- **A)** Aktiva\n- **B)** Passiva")
        self.assertEqual((text, choice.options), ("Welche Seite?", [("A", "Aktiva"), ("B", "Passiva")]))
        text, choice = tutor.parse_choice("Was stimmt? a) Aktiva b) Passiva, c) Anhang")
        self.assertEqual((text, choice.options), ("Was stimmt?", [("A", "Aktiva"), ("B", "Passiva"), ("C", "Anhang")]))

    def test_a_list_of_points_in_an_explanation_stays_text(self):
        for reply in ("Es gibt zwei Punkte:\na) Erstens\nb) Zweitens", "Zwei Punkte:\na) Eins\nb) Zwei\n\nDas ist wichtig.", "Frage?\nb) x\nc) y"):
            self.assertEqual(tutor.parse_choice(reply), (reply, None))

    def test_the_click_tells_the_tutor_whether_it_was_right(self):
        choice = tutor.parse_choice(CHOICE)[1]
        self.assertEqual(tutor.choice_answer(choice, "B"), "B) Passiva ✓ (right)")
        self.assertEqual(tutor.choice_answer(choice, "A"), "A) Aktiva ✗ (wrong; right is B) Passiva)")
        self.assertEqual(tutor.choice_answer(choice, "?"), "I don't know.")

    def test_every_mode_keeps_hints_from_giving_the_answer_away(self):
        for mode in tutor.MODES:
            self.assertIn(tutor.HINTS, tutor.system_prompt(mode, "BWL", "", []))

    def test_each_mode_says_how_often_to_use_it(self):
        for mode in tutor.MODES:
            self.assertIn(tutor.CHOICE_USE[mode], tutor.system_prompt(mode, "BWL", "", []))
        path = learning_path.LearningPath("Bilanz", [learning_path.Step("Seiten")])
        self.assertIn("multiple-choice pick alone is not enough", tutor.system_prompt("zero", "BWL", "", [], path))

    def test_verdict_from_the_first_words(self):
        self.assertEqual(tutor_panel._verdict("**Richtig!** Die Passiva …"), "right")
        self.assertEqual(tutor_panel._verdict("Nicht ganz: …"), "wrong")
        self.assertEqual(tutor_panel._verdict("Die Bilanz …"), "")


class ChatTabTests(unittest.TestCase):
    def setUp(self):
        self.subject = Workspace(Path(tempfile.mkdtemp())).create_subject("BWL")
        self.panel = TutorPanel(settings=Settings())
        self.panel.set_scope(self.subject, None)
        self.panel.show()
        self.addCleanup(self.panel.close)

    def ask(self, *replies: str) -> None:
        answers = iter(replies)
        return mock.patch.object(tutor, "reply", side_effect=lambda *a, **k: tutor.Turn("assistant", next(answers)))

    def test_clicking_an_option_answers_once_and_shows_the_result(self):
        with self.ask(CHOICE, "Nicht ganz: die Passiva zeigen die Herkunft."):
            self.panel.input.setText("Erklär mir die Bilanz")
            self.panel.send()
            wait_until(lambda: not self.panel.busy)
            page = self.panel.browser.toHtml()
            self.assertIn("choice:1:B", page)
            self.assertIn("choice:1:?", page)
            self.panel.open_link(QUrl("choice:1:A"))
            wait_until(lambda: not self.panel.busy)
            self.panel.open_link(QUrl("choice:1:B"))  # already answered: nothing happens
        self.assertEqual(self.panel.history[1].picked, "A")
        self.assertEqual(self.panel.history[2].text, "A) Aktiva ✗ (wrong; right is B) Passiva)")
        self.assertEqual(len(self.panel.history), 4)
        page = self.panel.browser.toHtml()
        self.assertNotIn("choice:1:", page)
        self.assertIn("✗", page)
        self.assertIn("woher das Kapital kommt", page)  # the why, once answered
        self.assertNotIn("(wrong; right is", self.panel.browser.toPlainText())  # the hint is for the tutor only

    def test_the_pick_follows_the_tutors_verdict_not_a_red_guess(self):
        with self.ask(CHOICE, "Genau, das passt!"):  # the tutor calls A right although the key said B
            self.panel.input.setText("Erklär mir die Bilanz")
            self.panel.send()
            wait_until(lambda: not self.panel.busy)
            self.panel.open_link(QUrl("choice:1:A"))
            waiting = self.panel.browser.toPlainText()
            wait_until(lambda: not self.panel.busy)
        self.assertNotIn("✗", waiting)  # no red while the tutor is still judging
        self.assertNotIn("✓", waiting)
        judged = self.panel.browser.toPlainText()
        self.assertIn("✓", judged)
        self.assertNotIn("✗", judged)

    def test_plain_options_are_clicked_not_typed(self):
        with self.ask("Was zeigt die Passivseite?\na) Mittelverwendung\nb) Mittelherkunft", "Genau!"):
            self.panel.input.setText("Frag mich ab")
            self.panel.send()
            wait_until(lambda: not self.panel.busy)
            self.assertIn("choice:1:B", self.panel.browser.toHtml())
            self.panel.open_link(QUrl("choice:1:B"))
            wait_until(lambda: not self.panel.busy)
        self.assertEqual(self.panel.history[2].text, "B) Mittelherkunft")
        self.assertNotIn("choice:1:", self.panel.browser.toHtml())

    def test_the_last_chat_comes_back_after_a_restart(self):
        from universe.services.vector_index import Hit

        hit = Hit("L1", "slides", "Bilanz.pdf p.3", "Aktiva und Passiva", 0.9)
        with mock.patch.object(tutor, "reply", side_effect=[tutor.Turn("assistant", CHOICE, [hit]), tutor.Turn("assistant", "Genau!")]):
            self.panel.input.setText("Erklär mir die Bilanz")
            self.panel.send()
            wait_until(lambda: not self.panel.busy)
            self.panel.open_link(QUrl("choice:1:B"))
            wait_until(lambda: not self.panel.busy)
        again = TutorPanel(settings=Settings())  # the app was closed and opened again
        self.addCleanup(again.close)
        again.set_scope(self.subject, None)
        self.assertEqual([t.text for t in again.history], [t.text for t in self.panel.history])
        self.assertEqual(again.chat_id, self.panel.chat_id)
        self.assertEqual(again.history[1].picked, "B")
        self.assertEqual(again.history[1].sources[0].ref, "Bilanz.pdf p.3")
        self.assertIn("src:1:1", again.browser.toHtml())
        self.assertNotIn("choice:1:", again.browser.toHtml())  # still answered
        again.new_chat()
        self.assertEqual(again.history, [])

    def test_the_break_bar_runs_while_learning(self):
        self.assertFalse(self.panel.focus.isVisibleTo(self.panel), "nothing before the first message")
        with self.ask("Was weißt du schon?", "Kurze Frage: was zeigt die Passivseite?"):
            self.panel.input.setText("Hallo")
            self.panel.send()
            wait_until(lambda: not self.panel.busy)
            self.assertTrue(self.panel.focus.isVisibleTo(self.panel))
            self.assertIn("break in 25 min", self.panel.focus_label.text())
            self.panel.take_break()
            self.assertIn("Break · 5:00", self.panel.focus_label.text())
            self.assertTrue(self.panel.back_btn.isVisibleTo(self.panel))
            self.panel.back_from_break()
            wait_until(lambda: not self.panel.busy)
        self.assertTrue(self.panel.history[-2].auto)
        self.assertIn("back from the break", self.panel.history[-2].text)

    def test_a_due_break_waits_for_the_end_of_the_next_reply(self):
        with self.ask("Kurze Frage: was zeigt die Passivseite?", "Richtig! Nächste Frage: was ist Eigenkapital?"):
            self.panel.input.setText("Hallo")
            self.panel.send()
            wait_until(lambda: not self.panel.busy)
            self.panel.timer.started -= 26 * 60  # the block is over while the student answers
            self.panel._tick()
            self.assertEqual(self.panel.timer.state, "due")
            self.assertNotIn("break:take", self.panel.browser.toHtml(), "nothing cuts into the answer")
            self.assertFalse(self.panel.snooze_btn.isVisibleTo(self.panel))
            self.panel.input.setText("Die Herkunft des Kapitals")
            self.panel.send()
            wait_until(lambda: not self.panel.busy)
            page = self.panel.browser.toHtml()
            self.assertIn("break:take", page)
            self.assertGreater(page.index("break:take"), page.index("Eigenkapital"), "after the tutor's question")
            self.panel.open_link(QUrl("break:take"))
        self.assertEqual(self.panel.timer.state, "break")
        self.assertNotIn("break:take", self.panel.browser.toHtml())

    def test_a_light_dark_switch_draws_the_chat_in_the_new_colours(self):
        with self.ask(CHOICE):
            self.panel.input.setText("Erklär mir die Bilanz")
            self.panel.send()
            wait_until(lambda: not self.panel.busy)
        dark, light = style.tokens(dark=True), style.tokens(dark=False)
        with mock.patch.object(style, "tokens", return_value=dark):
            self.panel._render()
        self.assertIn(dark.accent.lower(), self.panel.browser.toHtml().lower())
        with mock.patch.object(style, "tokens", return_value=light):
            QApplication.sendEvent(self.panel, QEvent(QEvent.Type.PaletteChange))
            wait_until(lambda: light.accent.lower() in self.panel.browser.toHtml().lower())
        self.assertNotIn(dark.accent.lower(), self.panel.browser.toHtml().lower())

    def test_the_answer_field_keeps_the_focus(self):
        self.panel.activateWindow()
        with self.ask("Was weißt du schon?"):
            self.panel.input.setFocus()
            self.panel.input.setText("Hallo")
            self.panel.send()
            wait_until(lambda: not self.panel.busy)
        self.assertIs(app.focusWidget(), self.panel.input)

    def test_the_apps_own_turns_are_dividers_not_bubbles(self):
        with self.ask("Was weißt du schon?"):
            self.panel.start()
            wait_until(lambda: not self.panel.busy)
        self.assertIn("— Explain this course to me. —", self.panel.browser.toPlainText())


class StartCardTests(unittest.TestCase):
    def test_clicking_a_way_to_learn_starts_it(self):
        subject = Workspace(Path(tempfile.mkdtemp())).create_subject("BWL")
        panel = TutorPanel(settings=Settings())
        panel.set_scope(subject, None)
        panel.show()
        self.addCleanup(panel.close)
        self.assertIn("mode:quiz", panel.browser.toHtml())
        with mock.patch.object(tutor, "reply", return_value=tutor.Turn("assistant", "Erste Frage?")):
            panel.browser.anchorClicked.emit(QUrl("mode:quiz"))
            wait_until(lambda: not panel.busy)
        self.assertEqual(panel.mode_key, "quiz")
        self.assertEqual([t.role for t in panel.history], ["user", "assistant"])
        self.assertTrue(panel.history[0].auto)


class RestartTests(unittest.TestCase):
    def test_the_bundle_is_found_from_its_executable(self):
        self.assertEqual(updater.app_bundle("/Users/x/Applications/UniVerse.app/Contents/MacOS/UniVerse"), Path("/Users/x/Applications/UniVerse.app"))
        self.assertIsNone(updater.app_bundle("/opt/homebrew/bin/python3"))

    def test_reopen_waits_for_the_old_process(self):
        with mock.patch.object(updater.subprocess, "Popen") as popen:
            updater.reopen_after_exit(Path("/A/UniVerse.app"), 4242)
        args = popen.call_args.args[0]
        self.assertIn("kill -0 4242", args[2])
        self.assertEqual(args[-1], "/A/UniVerse.app")
        self.assertTrue(popen.call_args.kwargs["start_new_session"])


if __name__ == "__main__":
    unittest.main()
