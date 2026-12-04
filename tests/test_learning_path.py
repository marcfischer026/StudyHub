"""Tests for "Start from zero" learning paths: built from the study data, kept on disk, shown in the Tutor tab."""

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

from PySide6.QtCore import QUrl  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from tests.test_ai_panels import wait_until  # noqa: E402
from universe.services import learning_path, local_llm, tutor  # noqa: E402
from universe.services.learning_path import LearningPath, Step  # noqa: E402
from universe.services.study_store import StudyStore  # noqa: E402
from universe.storage import Workspace  # noqa: E402
from universe.ui.tutor_panel import TutorPanel  # noqa: E402

app = QApplication.instance() or QApplication([])


def tutor_panel_whole_course() -> str:
    from universe.ui.tutor_panel import WHOLE_COURSE

    return WHOLE_COURSE

TOPICS = {
    "t_bilanz": {"title": "Bilanz", "importance": 3, "lectures": ["L03"]},
    "t_konten": {"title": "Konten", "importance": 2, "lectures": ["L01"]},
    "t_anekdote": {"title": "Geschichte der Buchführung", "importance": 1, "lectures": ["L01"]},
    "t_alt": {"title": "Alt", "importance": 3, "retired": True},
}
OBJECTIVES = {
    "L03-o002": {"topic": "t_bilanz", "statement": "Aktiva und Passiva unterscheiden", "importance": 3},
    "L03-o001": {"topic": "t_bilanz", "statement": "Zweck der Bilanz nennen", "importance": 2},
    "L03-o003": {"topic": "t_bilanz", "statement": "Luca Pacioli kennen", "importance": 1},
    "L01-o001": {"topic": "t_konten", "statement": "Soll und Haben", "importance": 3},
}


class BuildTests(unittest.TestCase):
    def test_a_topic_becomes_its_objectives_without_the_minor_ones(self):
        path = learning_path.from_study_data(TOPICS, OBJECTIVES, "bilanz")
        self.assertEqual([s.title for s in path.steps], ["Zweck der Bilanz nennen", "Aktiva und Passiva unterscheiden"])
        self.assertEqual([s.importance for s in path.steps], [2, 3])

    def test_the_whole_course_is_its_important_topics_in_lecture_order(self):
        path = learning_path.from_study_data(TOPICS, OBJECTIVES, "")
        self.assertEqual([s.title for s in path.steps], ["Konten", "Bilanz"])

    def test_the_course_order_follows_the_lectures_and_the_recording(self):
        topics = {
            "a": {"title": "Später in Woche 1", "lectures": ["l_x"], "sources": [{"kind": "line", "t": 900.0}]},
            "b": {"title": "Woche 2", "lectures": ["l_a"], "sources": [{"kind": "line", "t": 10.0}]},
            "c": {"title": "Früh in Woche 1", "lectures": ["l_x"], "sources": [{"kind": "page", "label": "SL01.p3"}, {"kind": "line", "t": 60.0}]},
        }
        path = learning_path.from_study_data(topics, {}, "", {"l_x": 0, "l_a": 1})
        self.assertEqual([s.title for s in path.steps], ["Früh in Woche 1", "Später in Woche 1", "Woche 2"])

    def test_unknown_topic_or_no_objectives_gives_none(self):
        self.assertIsNone(learning_path.from_study_data(TOPICS, OBJECTIVES, "Kostenrechnung"))
        self.assertIsNone(learning_path.from_study_data(TOPICS, {}, "Bilanz"))

    def test_too_many_keeps_the_most_important(self):
        objectives = {f"L01-o{n:03}": {"topic": "t_konten", "statement": f"Ziel {n}", "importance": 3 if n % 2 else 2} for n in range(20)}
        path = learning_path.from_study_data(TOPICS, objectives, "Konten")
        self.assertEqual(len(path.steps), learning_path.MAX_STEPS)
        self.assertTrue(all(s.importance == 3 for s in path.steps))

    def test_ai_draft_is_parsed_and_falls_back_to_the_topic(self):
        reply = "Hier der Plan:\n1. Was ist ein Konto?\n2) Soll und Haben\n- Buchungssatz\n1. Was ist ein Konto?"
        with mock.patch.object(local_llm, "find_server", return_value=("http://x", "m")), mock.patch.object(local_llm, "complete", return_value=reply):
            path = learning_path.draft_with_ai("Finanzen", "Buchen", Settings(), search=lambda q: [])
        self.assertEqual([s.title for s in path.steps], ["Was ist ein Konto?", "Soll und Haben", "Buchungssatz"])
        self.assertEqual(path.origin, "ai")
        with mock.patch.object(local_llm, "find_server", side_effect=local_llm.LocalLLMUnavailable("off")):
            path = learning_path.draft_with_ai("Finanzen", "Buchen", Settings(), search=None)
        self.assertEqual([s.title for s in path.steps], ["Buchen"])


class ProgressTests(unittest.TestCase):
    def setUp(self):
        self.subject = Workspace(Path(tempfile.mkdtemp())).create_subject("Finanzen")

    def test_ticking_moves_to_the_next_open_step_and_finishes(self):
        path = LearningPath("Bilanz", [Step("a"), Step("b", done=True), Step("c")])
        path.complete_current()
        self.assertEqual(path.current, 2)
        path.complete_current()
        self.assertTrue(path.finished)
        self.assertIsNone(path.step)

    def test_saved_per_topic_and_read_back(self):
        path = LearningPath("Bilanz", [Step("a", 3), Step("b")])
        path.complete_current()
        learning_path.save(self.subject, path)
        learning_path.save(self.subject, LearningPath("", [Step("x")]))
        again = learning_path.load(self.subject, " bilanz ")
        self.assertEqual((again.current, [s.done for s in again.steps], again.steps[0].importance), (1, [True, False], 3))
        self.assertEqual(learning_path.load(self.subject, "").steps[0].title, "x")
        learning_path.forget(self.subject, "Bilanz")
        self.assertIsNone(learning_path.load(self.subject, "Bilanz"))

    def test_the_export_lists_ticked_and_open_steps(self):
        path = LearningPath("Bilanz", [Step("Zweck"), Step("Aktiva")])
        path.complete_current()
        learning_path.save(self.subject, path)
        text = tutor.render_chats(self.subject, 10_000)
        self.assertIn("Bilanz: 1 of 2 steps done", text)
        self.assertIn("- [x] Zweck", text)
        self.assertIn("- [ ] Aktiva", text)

    def test_a_step_ticks_only_once_every_objective_was_asked_and_answered(self):
        path = learning_path.from_study_data(TOPICS, OBJECTIVES, "")
        bilanz = path.steps[1]
        self.assertEqual([g.id for g in bilanz.goals], ["L03-o001", "L03-o002"], "importance 1 is left out")
        path.go_to(1)
        self.assertFalse(path.complete_current())
        self.assertEqual((path.current, bilanz.done), (1, False))
        self.assertEqual(path.mark_answered(["L03-o001"], "   "), [], "a blank answer covers nothing")
        self.assertEqual(path.mark_answered(["L03-o001"], "Keine Ahnung"), [])
        self.assertEqual(path.mark_answered(["l03-o001"], "Vermögen und Kapital"), ["L03-o001"])
        self.assertFalse(path.complete_current())
        path.mark_answered(["L03-o002"], "Links Vermögen, rechts Kapital")
        self.assertTrue(path.complete_current())
        self.assertTrue(bilanz.done)

    def test_goals_survive_saving(self):
        path = learning_path.from_study_data(TOPICS, OBJECTIVES, "")
        path.go_to(1)
        path.mark_answered(["L03-o002"], "Aktiva links")
        learning_path.save(self.subject, path)
        again = learning_path.load(self.subject, "")
        self.assertEqual([(g.id, g.answered) for g in again.steps[1].goals], [("L03-o001", False), ("L03-o002", True)])
        refreshed = learning_path.refresh(again, TOPICS, OBJECTIVES)
        self.assertEqual([(g.id, g.answered) for g in refreshed.steps[1].goals], [("L03-o001", False), ("L03-o002", True)])

    def test_the_export_names_objectives_never_asked(self):
        path = learning_path.from_study_data(TOPICS, OBJECTIVES, "")
        path.mark_answered(["L01-o001"], "Soll links")
        path.complete_current()
        learning_path.save(self.subject, path)
        text = tutor.render_chats(self.subject, 10_000)
        self.assertIn("- [x] Konten (1 of 1 objectives asked and answered)", text)
        self.assertIn("never asked: L03-o001, L03-o002", text)

    def test_prompt_lists_open_objectives_and_steers_back(self):
        path = learning_path.from_study_data(TOPICS, OBJECTIVES, "")
        path.go_to(1)
        path.mark_answered(["L03-o001"], "Vermögen zeigen")
        prompt = learning_path.prompt_part(path)
        self.assertIn("[x] L03-o001", prompt)
        self.assertIn("[ ] L03-o002: Aktiva und Passiva unterscheiden", prompt)
        self.assertIn("Still open: L03-o002", prompt)
        self.assertIn("steer back to L03-o002", prompt)
        self.assertIn('"ASKS: L03-o002"', prompt)

    def test_the_asks_line_is_taken_out_and_a_drifting_done_is_refused(self):
        self.assertEqual(learning_path.strip_asks("Was steht links?\nASKS: L03-o002, L03-o001"), ("Was steht links?", ["L03-o002", "L03-o001"]))
        path = learning_path.from_study_data(TOPICS, OBJECTIVES, "")
        history = [tutor.Turn("user", "Start"), tutor.Turn("assistant", "Was ist ein Preis?"), tutor.Turn("user", "Geld")]
        seen = {}
        with mock.patch.object(local_llm, "find_server", return_value=("http://x", "m")), mock.patch.object(local_llm, "complete", return_value="Gut.\nASKS: L01-o001\nSTEP DONE"):
            turn = tutor.reply("zero", "Finanzen", "", history, Settings(), search=lambda q: seen.setdefault("q", q) and [], path=path)
        self.assertEqual((turn.text, turn.asks, turn.step_done), ("Gut.", ["L01-o001"], False))
        self.assertIn("Soll und Haben", seen["q"], "the search follows the next open objective")

    def test_prompt_pins_the_current_step(self):
        path = LearningPath("Bilanz", [Step("Zweck", done=True), Step("Aktiva")], current=1)
        prompt = tutor.system_prompt("zero", "Finanzen", "Bilanz", [], path)
        self.assertIn('step 2 of 2: "Aktiva"', prompt)
        self.assertIn("[x] Step 1: Zweck", prompt)
        self.assertIn(learning_path.DONE_MARK, prompt)
        self.assertNotIn("Learning path", tutor.system_prompt("quiz", "Finanzen", "Bilanz", [], path))

    def test_the_done_line_is_taken_out_of_the_reply(self):
        self.assertEqual(learning_path.strip_done("Richtig!\n\n**STEP DONE**"), ("Richtig!", True))
        self.assertEqual(learning_path.strip_done("Noch nicht ganz."), ("Noch nicht ganz.", False))

    def test_reply_searches_the_current_step_and_reports_it_done(self):
        path = LearningPath("Bilanz", [Step("Aktiva und Passiva")])
        seen = {}

        def search(query):
            seen["query"] = query
            return []

        history = [tutor.Turn("user", "Ich bin bereit"), tutor.Turn("assistant", "Was steht links?"), tutor.Turn("user", "Aktiva")]
        with mock.patch.object(local_llm, "find_server", return_value=("http://x", "m")), mock.patch.object(local_llm, "complete", return_value="Genau.\nSTEP DONE"):
            turn = tutor.reply("zero", "Finanzen", "Bilanz", history, Settings(), search=search, path=path)
        self.assertEqual((turn.text, turn.step_done), ("Genau.", True))
        self.assertTrue(seen["query"].startswith("Aktiva und Passiva Bilanz"))
        self.assertNotIn("Was steht links", seen["query"])


class TutorTabPathTests(unittest.TestCase):
    def setUp(self):
        self.subject = Workspace(Path(tempfile.mkdtemp())).create_subject("Finanzen")
        store = StudyStore(self.subject)
        knowledge = store.knowledge()
        knowledge.topics, knowledge.objectives = TOPICS, OBJECTIVES
        store._save(knowledge)
        self.panel = TutorPanel(settings=Settings())
        self.panel.set_scope(self.subject, None)
        self.panel.show()
        self.addCleanup(self.panel.close)
        self.panel.mode.setCurrentIndex(self.panel.mode.findData("zero"))
        self.panel.topic.setCurrentText("Bilanz")

    def answer(self, text: str, done: bool = False, asks: list[str] | None = None):
        return mock.patch.object(tutor, "reply", return_value=tutor.Turn("assistant", text, step_done=done, asks=asks or []))

    def test_start_shows_the_path_and_a_learned_step_moves_on(self):
        with self.answer("Wozu dient eine Bilanz?", asks=["L03-o001"]):
            self.panel.start()
            wait_until(lambda: not self.panel.busy)
        self.assertTrue(self.panel.progress.isVisible())
        self.assertIn("0 of 2 steps learned", self.panel.progress_title.text())
        self.assertIn("Zweck der Bilanz nennen", self.panel.progress_title.text())
        with self.answer("Richtig!", done=True):
            self.panel.input.setText("Sie zeigt Vermögen und Kapital")
            self.panel.send()
            wait_until(lambda: not self.panel.busy and len(self.panel.history) == 4)
        # The tutor only suggests it: the step stays open until the student moves on.
        self.assertEqual(self.panel.path.current, 0)
        self.assertIn("next:", self.panel.browser.toHtml())
        with self.answer("Weiter mit Schritt 2", done=True):
            self.panel.open_link(QUrl("next:"))
            wait_until(lambda: not self.panel.busy and len(self.panel.history) == 6)
        self.assertEqual(self.panel.path.current, 1)
        self.assertFalse(self.panel.history[-1].step_done, "a STEP DONE right after the app's own turn counts for nothing")
        self.assertIn("1 of 2 steps learned", self.panel.progress_title.text())
        self.assertIn("On to step 2", self.panel.history[-2].text)
        self.assertTrue(self.panel.history[-2].auto)
        self.assertTrue(learning_path.load(self.subject, "Bilanz").steps[0].done)
        self.assertEqual(self.panel.path.done_count, 1, "a STEP DONE right after the app's own turn counts for nothing")

    def test_a_new_chat_picks_up_the_saved_path(self):
        path = learning_path.from_study_data(TOPICS, OBJECTIVES, "Bilanz")
        path.mark_answered(["L03-o001"], "Vermögen und Kapital zeigen")
        self.assertTrue(path.complete_current())
        learning_path.save(self.subject, path)
        self.panel.new_chat()
        self.assertIn("1 of 2 steps learned", self.panel.progress_title.text())
        with self.answer("Weiter geht's"):
            self.panel.start()
            wait_until(lambda: not self.panel.busy)
        self.assertIn("On to step 2", self.panel.history[0].text)
        self.assertIn("Schritt 2", self.panel.history[0].german)

    def test_a_step_whose_objectives_were_never_asked_stays_open(self):
        with self.answer("Erzähl mal, was weißt du?"):
            self.panel.start()
            wait_until(lambda: not self.panel.busy)
        with self.answer("Super, das sitzt!", done=True):  # the tutor drifted: it never asked about L03-o001
            self.panel.input.setText("Irgendwas über Preise")
            self.panel.send()
            wait_until(lambda: not self.panel.busy and len(self.panel.history) == 4)
        self.assertFalse(self.panel.history[-1].step_done)
        self.assertNotIn("next:", self.panel.browser.toHtml())
        self.assertIn("Still to be asked: L03-o001", self.panel.progress_title.text())
        with self.answer("Wozu dient eine Bilanz?", asks=["L03-o001"]):
            self.panel.complete_step()  # the button: refused, and the tutor is sent back to the open objective
            wait_until(lambda: not self.panel.busy and len(self.panel.history) == 6)
        self.assertEqual((self.panel.path.current, self.panel.path.done_count), (0, 0))
        self.assertIn("L03-o001", self.panel.history[-2].text)
        with self.answer("Ok", done=True):
            self.panel.input.setText("weiß nicht")  # not an answer
            self.panel.send()
            wait_until(lambda: not self.panel.busy and len(self.panel.history) == 8)
        self.assertFalse(self.panel.path.step.covered)
        self.assertFalse(self.panel.history[-1].step_done)

    def test_a_course_ticked_on_the_tutors_word_alone_is_opened_again(self):
        old = LearningPath("", [Step("Konten", 3, done=True), Step("Bilanz", 3, done=True)], current=2)
        learning_path.save(self.subject, old)
        self.panel.topic.setCurrentText(tutor_panel_whole_course())
        self.panel.new_chat()
        self.assertEqual(self.panel.path.done_count, 0)
        self.assertEqual(self.panel.path.current, 0)
        self.assertEqual([g.id for g in self.panel.path.steps[1].goals], ["L03-o001", "L03-o002"])

    def test_clicking_a_step_works_on_it(self):
        with self.answer("Los geht's"):
            self.panel.start()
            wait_until(lambda: not self.panel.busy)
            self.assertIn("step:1", self.panel.steps_label.text())
            self.panel.steps_label.linkActivated.emit("step:1")
            wait_until(lambda: not self.panel.busy)
        self.assertEqual(self.panel.path.current, 1)
        self.assertIn("On to step 2", self.panel.history[-2].text)

    def test_other_modes_hide_the_overview(self):
        self.panel.mode.setCurrentIndex(self.panel.mode.findData("quiz"))
        self.assertFalse(self.panel.progress.isVisible())

    def test_a_reply_with_a_graph_shows_the_picture(self):
        with self.answer("Die Parabel:\n\n```plot\ny = x^2\nx = -2..2\n```\n\nund $x^2 \\geq 0$."):
            self.panel.start()
            wait_until(lambda: not self.panel.busy)
        page = self.panel.browser.toHtml()
        self.assertIn("plot:", page)
        self.assertIn("math:", page)  # the formula is typeset as a picture
        self.assertNotIn("```", self.panel.browser.toPlainText())


if __name__ == "__main__":
    unittest.main()
