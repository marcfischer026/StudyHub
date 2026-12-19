"""Phase 4: material on demand (I2), faulty questions (I4), mock exams (I6), notes in UniVerse
(I7), exam facts with sources (D4–D7), presentation per objective (L4) and tool annotations."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("UNIVERSE_DATA_DIR", tempfile.mkdtemp())

from tests.test_session_brief import Base  # noqa: E402

from universe import mcp_server  # noqa: E402
from universe.services import didactics, exam_facts, mock_exam, notes, practice  # noqa: E402


class Material(Base):
    def setUp(self):
        super().setUp()
        from tests.test_pdf_conversion import make_pdf

        lecture = self.subject.create_lecture("Woche 1")
        make_pdf(lecture.dir("slides") / "A.pdf", ["Die Preiselastizität misst die relative Mengen-\nänderung", "Ansoff Matrix Markt Produkt"])
        self.ref = mcp_server._load(self.subject).documents[0].ref

    def test_search_finds_words_across_hyphenation(self):
        text, error = self.call("search_material", subject=self.name, query="mengenänderung preiselastizität")
        self.assertFalse(error, text)
        self.assertIn(f"{self.ref}.p1", text)
        self.assertNotIn(f"{self.ref}.p2", text)
        text, _ = self.call("search_material", subject=self.name, query="Ansoff", kinds=["R"])
        self.assertIn("Nothing found", text)

    def test_get_page_gives_markdown_and_the_image_on_request(self):
        result = mcp_server.call_tool("get_page", {"subject": self.name, "page": f"{self.ref}.p2", "image": True})
        self.assertFalse(result["isError"], result)
        self.assertIn("Ansoff", result["content"][0]["text"])
        self.assertEqual(result["content"][1]["type"], "image")
        _, error = self.call("get_page", subject=self.name, page="Seite 2")
        self.assertTrue(error)

    def test_get_objective_brings_mode_and_relevance(self):
        text, error = self.call("get_objective", subject=self.name, objective="L01-o024")
        self.assertFalse(error, text)
        self.assertIn("Mode ", text)
        self.assertIn("Relevance: Importance 2 of 3.", text)


class FlagAndFacts(Base):
    def test_i4_a_wrong_question_stops_counting(self):
        knowledge = self.store.knowledge()
        before = practice.replay(knowledge, self.store.events())["L01-o024"].attempts
        self.assertGreater(before, 0)
        reply, error = self.call("flag_question", subject=self.name, question="q_wrong", reason="wrong", note="Folie sagt etwas anderes")
        self.assertFalse(error, reply)
        knowledge = self.store.knowledge()
        self.assertFalse(practice._askable(knowledge.questions["q_wrong"]))
        card = practice.replay(knowledge, self.store.events()).get("L01-o024")
        self.assertFalse(card and card.attempts, "its answers no longer count")
        _, error = self.call("flag_question", subject=self.name, question="q_right", reason="boring")
        self.assertTrue(error)

    def test_t10_a_confirmed_fact_is_never_asked_again(self):
        self.assertIn("calculator", exam_facts.render(self.subject))
        self.call("set_exam_facts", subject=self.name, facts={"calculator": True}, source="Student")
        text = exam_facts.render(self.subject)
        self.assertIn("calculator: True (confirmed_by_student, Student)", text)
        self.assertNotIn("calculator (", text, "not on the list of things to ask")
        exam_facts.update(self.subject, {"calculator": False}, status="guessed")
        self.assertIs(exam_facts.value(self.subject, "calculator"), True, "a guess does not overwrite the student")

    def test_t13_and_d7_rules_go_into_the_brief(self):
        self.call("set_exam_facts", subject=self.name, facts={"definitions": "not_tested", "solution_style": ["eine Umformung pro Zeile", "Antwortsatz mit Einheit"],
                                                              "excluded_sources": ["EX14"]}, source="R22@7520", status="from_material")
        brief, _ = self.call("start_session", subject=self.name)
        self.assertIn("never ask for one", brief)
        self.assertIn("eine Umformung pro Zeile; Antwortsatz mit Einheit", brief)
        self.assertIn("EX14", brief)
        self.assertTrue(exam_facts.is_excluded("EX14.p3", exam_facts.excluded_sources(self.subject)))


class Notes(Base):
    def test_i7_notes_and_the_cheatsheet_planner(self):
        reply, error = self.call("save_note", subject=self.name, kind="mnemonic", title="OSI-Schichten", md="Please Do Not Throw Salami Pizza Away")
        self.assertFalse(error, reply)
        self.assertTrue((notes.folder(self.subject) / "mnemonic" / "osi-schichten.md").is_file())
        listed, _ = self.call("list_notes", subject=self.name)
        self.assertIn("mnemonic/osi-schichten", listed)
        self.assertIn("Salami", self.call("list_notes", subject=self.name, read="mnemonic/osi-schichten")[0])
        _, error = self.call("save_note", subject=self.name, kind="current_affairs", title="EZB", md="Zins")
        self.assertTrue(error, "news needs source and date")

        plan, error = self.call("cheatsheet_update", subject=self.name, pages_allowed=4, page=1, title="Matrizen", md="…", objectives=["L01-o003"])
        self.assertFalse(error, plan)
        self.assertIn("Page 1: Matrizen, ⬜ not checked", plan)
        self.assertIn("L01-o010", plan, "a central objective on no page")
        plan, _ = self.call("cheatsheet_update", subject=self.name, page=1, checked=True)
        self.assertIn("✅ checked", plan)
        _, error = self.call("cheatsheet_update", subject=self.name, page=5)
        self.assertTrue(error)


class Mock(Base):
    def test_i6_mock_keeps_the_keys_and_grades_in_two_steps(self):
        knowledge = self.store.knowledge()
        for key, question in knowledge.questions.items():
            question["verified"] = True
        knowledge.questions["q_new"] = {"id": "q_new", "objective": "L01-o010", "topic": "t_ansoff", "type": "short", "stem": "Erkläre Ansoff",
                                        "answer": "Markt × Produkt", "verified": True, "rev": 1}
        knowledge.questions["q_foreign"] = {"id": "q_foreign", "objective": "L01-o003", "topic": "t_4p", "type": "short", "stem": "Raß-Aufgabe",
                                            "answer": "x", "verified": True, "rev": 1, "style_of": "EX14.p2"}
        self.store._save(knowledge)
        exam_facts.update(self.subject, {"excluded_sources": ["EX14"]})
        text, error = self.call("mock_exam", subject=self.name, minutes=20)
        self.assertFalse(error, text)
        self.assertIn("Erkläre Ansoff", text)
        self.assertNotIn("Markt × Produkt", text, "the key stays in UniVerse")
        self.assertNotIn("Raß-Aufgabe", text, "T7: another lecturer's exam is left out")
        n = next(t["n"] for t in mock_exam.current(self.subject)["tasks"] if t["q"] == "q_new")
        keys, _ = self.call("grade_mock", subject=self.name, answers=[{"n": n, "answer": "Markt und Produkt"}])
        self.assertIn("Markt × Produkt", keys)
        done, error = self.call("grade_mock", subject=self.name, points=[{"n": n, "points": 0}])
        self.assertFalse(error, done)
        self.assertIn("Mock saved", done)
        self.assertIsNone(mock_exam.current(self.subject))
        self.assertEqual(len(mock_exam.history(self.subject)), 1)
        attempt = [e for e in self.store.events() if e.get("type") == "attempt"][-1]
        self.assertEqual(attempt["mode"], "claude-mock")


class Presentation(unittest.TestCase):
    def test_l4_rules_per_kind(self):
        self.assertEqual(didactics.presentation("o", "formula", {}), "LaTeX")
        self.assertIn("labelled axes", didactics.presentation("o", "concept", {"has_axes": True}))
        self.assertIn("Never ASCII art", didactics.modes_block({"NEW"}, []))

    def test_d8_time_of_day_needs_enough_data(self):
        self.assertEqual(didactics.time_of_day({}, [], datetime(2026, 12, 10, 20)), "")


class Annotations(unittest.TestCase):
    def test_read_tools_say_so(self):
        tools = {t["name"]: t for t in mcp_server._tool_list()}
        self.assertTrue(tools["get_page"]["annotations"]["readOnlyHint"])
        self.assertFalse(tools["log_answer"]["annotations"]["readOnlyHint"])
        self.assertTrue(tools["save_note"]["annotations"]["idempotentHint"])


if __name__ == "__main__":
    unittest.main()
