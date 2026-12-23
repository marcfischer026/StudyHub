"""Study modes over MCP: each mode's checklist, the recommendation, and coverage that comes from logged answers."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("UNIVERSE_DATA_DIR", tempfile.mkdtemp())

from tests.test_practice import attempt, knowledge, objective, question  # noqa: E402

from universe import mcp_server  # noqa: E402
from universe.services import practice, study_modes  # noqa: E402
from universe.services.study_store import StudyStore  # noqa: E402
from universe.storage import Workspace  # noqa: E402

NOW = datetime(2026, 12, 4, 18, 0)


def course():
    """Marketing in small: two central objectives never practised, one answered wrong, one right, one minor."""
    objectives = [
        objective("L01-o003", topic="t_4p", importance=3),
        objective("L01-o010", topic="t_ansoff", importance=3),
        objective("L01-o024", topic="t_4p", importance=2),
        objective("L01-o030", topic="t_preis", importance=2),
        objective("L01-o099", topic="t_preis", importance=1),
    ]
    questions = [question("q_wrong", "L01-o024", topic="t_4p", type="short"), question("q_right", "L01-o030", topic="t_preis", type="short")]
    events = [
        attempt("q_wrong", NOW - timedelta(days=2), score=0.0, confidence="unsure", answer="Produkt und Preis", by="self"),
        attempt("q_right", NOW - timedelta(days=2), score=1.0, answer="Preiselastizität = relative Mengenänderung / relative Preisänderung", by="self"),
    ]
    return knowledge(objectives, questions), events


class Checklists(unittest.TestCase):
    def setUp(self):
        self.k, self.events = course()
        self.cards = practice.replay(self.k, self.events)

    def ids(self, mode, count=10):
        return [o["id"] for o in study_modes.checklist(mode, self.k, self.cards, NOW, count)]

    def test_learn_takes_never_practised_exam_objectives_most_important_first(self):
        self.assertEqual(self.ids("learn"), ["L01-o003", "L01-o010"], "importance 1 is left out")

    def test_gaps_takes_what_was_answered_wrong(self):
        self.assertEqual(self.ids("gaps"), ["L01-o024"])

    def test_review_takes_what_is_known(self):
        self.assertEqual(self.ids("review"), ["L01-o030"])

    def test_mock_covers_every_topic_before_repeating_one(self):
        ids = self.ids("mock", 3)
        self.assertEqual({self.k["objectives"][i]["topic"] for i in ids}, {"t_4p", "t_ansoff", "t_preis"})

    def test_final_puts_central_objectives_first(self):
        self.assertEqual(self.ids("final"), ["L01-o003", "L01-o010", "L01-o024"])

    def test_the_count_limits_the_checklist(self):
        self.assertEqual(len(self.ids("mock", 2)), 2)

    def test_recommendation_follows_the_data_and_the_exam_date(self):
        self.assertEqual(study_modes.recommend(self.k, self.cards, NOW, date(2026, 12, 10))[0], "learn")
        self.assertEqual(study_modes.recommend(self.k, self.cards, NOW, date(2026, 12, 5))[0], "final")
        k = dict(self.k, questions=dict(self.k["questions"], q3=question("q3", "L01-o003"), q10=question("q10", "L01-o010")))
        events = self.events + [attempt("q3", NOW - timedelta(days=1)), attempt("q10", NOW - timedelta(days=1))]
        cards = practice.replay(k, events)
        self.assertEqual(study_modes.recommend(k, cards, NOW, date(2026, 12, 10))[0], "gaps")


class OverMcp(unittest.TestCase):
    def setUp(self):
        self.name = f"Marketing {self.id().rsplit('.', 1)[-1]}"
        self.subject = Workspace().create_subject(self.name)
        self.addCleanup(lambda: Workspace().delete_subject(self.subject))
        self.subject.set_exam(date=(datetime.now() + timedelta(days=6)).date().isoformat(), duration_min=60)
        k, events = course()
        store = StudyStore(self.subject)
        stored = store.knowledge()
        stored.topics, stored.objectives, stored.questions = k["topics"], k["objectives"], k["questions"]
        store._save(stored)
        for event in events:
            fields = {key: value for key, value in event.items() if key not in ("v", "id", "at", "type")}
            store.append_event("attempt", **fields)
        self.store = store

    def call(self, tool: str, **arguments) -> tuple[str, bool]:
        out = io.StringIO()
        message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
        mcp_server.serve(io.StringIO(json.dumps(message) + "\n"), out)
        result = json.loads(out.getvalue())["result"]
        return "\n".join(c.get("text", "") for c in result["content"]), result["isError"]

    def test_tools_are_listed(self):
        names = {name for name in mcp_server.TOOLS}
        self.assertLessEqual({"study", "log_answer"}, names)

    def test_a_session_is_finished_only_when_every_objective_was_answered(self):
        prompt, error = self.call("study", subject=self.name, mode="learn")
        self.assertFalse(error, prompt)
        self.assertIn("Neu lernen", prompt)
        self.assertIn("<checklist>\n1. L01-o003", prompt)
        self.assertIn("2. L01-o010", prompt)
        self.assertNotIn("L01-o099", prompt)
        self.assertIn("log_answer", prompt)

        reply, error = self.call("log_answer", subject=self.name, objective="L01-o003", question="Was sind die 4 Ps?", answer="", score=1.0)
        self.assertFalse(error, reply)
        self.assertIn("wrong", reply, "a blank answer is wrong, whatever score Claude gave")
        self.assertIn("once more", reply)
        reply, _ = self.call("log_answer", subject=self.name, objective="L01-o003", question="Nenne die 4 Ps.", answer="Product, Price, Place, Promotion", score=1.0)
        self.assertIn("1 of 2 objectives done", reply)
        self.assertIn("Next: L01-o010", reply)
        self.assertNotIn("Checklist finished", reply)
        reply, _ = self.call("log_answer", subject=self.name, objective="l01-o010", question="Ansoff?", answer="Marktdurchdringung, Marktentwicklung, Produktentwicklung, Diversifikation", score=0.9)
        self.assertIn("Checklist finished", reply)

        cards = practice.replay(self.store.knowledge(), self.store.events())
        self.assertEqual((cards["L01-o003"].attempts, cards["L01-o003"].correct, cards["L01-o003"].lapses), (2, 1, 1))
        self.assertEqual(cards["L01-o010"].correct, 1)
        brief = practice.progress_brief(self.store.knowledge(), self.store.events(), cards, datetime.now(), {})
        self.assertIn("Was sind die 4 Ps?", brief, "the live question shows up among the wrong answers")

    def test_help_and_error_types_are_saved_and_counted(self):
        self.call("study", subject=self.name, mode="learn")
        reply, error = self.call(
            "log_answer", subject=self.name, objective="L01-o003", question="4 Ps?", answer="Product, Price, Place, Promotion",
            score=1.0, assisted="hint", error_types=["begriff"],
        )
        self.assertFalse(error, reply)
        self.assertIn("right, 100%, hint", reply)
        reply, _ = self.call("log_answer", subject=self.name, objective="L01-o010", question="Ansoff?", answer="nachgeschaut: ...", score=1.0, assisted="notes")
        self.assertIn("wrong", reply, "looked up is not known")
        saved = [e for e in self.store.events() if e.get("mode", "").startswith("claude-")]
        self.assertEqual([e.get("assisted") for e in saved], ["hint", "notes"])
        self.assertEqual(saved[0]["error_types"], ["begriff"])
        self.assertEqual([e["correct"] for e in saved], [True, False])
        cards = practice.replay(self.store.knowledge(), self.store.events())
        self.assertEqual(practice.recall_of(cards["L01-o003"], datetime.now()), 0.5, "right after a hint: half")

    def test_studying_is_the_entry_and_next_step_stays_quiet(self):
        self.assertNotIn("Tell the student the recommendation", mcp_server.TOOLS["next_step"][1])
        self.assertIn("lernen", mcp_server.TOOLS["start_session"][1])
        self.assertIn("explicitly asks", mcp_server.TOOLS["weak_spot_round"][1])
        self.assertIn("call start_session", mcp_server.INSTRUCTIONS)
        self.assertNotIn("wait for their answer", mcp_server.INSTRUCTIONS)

    def test_study_and_tutor_prompts_stay_under_the_tool_result_limit(self):
        long = "Folieninhalt " * 4000
        stored = self.store.knowledge()
        for o in stored.objectives.values():
            o["statement"] = (o.get("statement") or "") + " " + long[:3000]
        self.store._save(stored)
        for tool, args in (("study", {"mode": "learn"}), ("weak_spot_round", {"kind": "session"}), ("weak_spot_round", {"kind": "questions"})):
            text, error = self.call(tool, subject=self.name, **args)
            self.assertFalse(error, text)
            self.assertLessEqual(len(text), mcp_server.STUDY_CHARS, tool)
        session, _ = self.call("weak_spot_round", subject=self.name, kind="session")
        self.assertNotIn("Question ids already seen", session)

    def test_calling_again_continues_todays_session(self):
        self.call("study", subject=self.name, mode="learn")
        self.call("log_answer", subject=self.name, objective="L01-o003", question="4 Ps?", answer="Product, Price, Place, Promotion", score=1.0)
        prompt, _ = self.call("study", subject=self.name, mode="learn")
        self.assertIn("continues today's session", prompt)
        self.assertIn("<checklist>\n2. L01-o010", prompt)
        self.assertNotIn("1. L01-o003", prompt)

    def test_gaps_shows_what_i_got_wrong(self):
        prompt, error = self.call("study", subject=self.name, mode="gaps")
        self.assertFalse(error, prompt)
        self.assertIn("L01-o024", prompt)
        self.assertIn('I wrote: "Produkt und Preis"', prompt)

    def test_auto_picks_and_says_why(self):
        prompt, error = self.call("study", subject=self.name)
        self.assertFalse(error, prompt)
        self.assertIn("Picked automatically because", prompt)

    def test_an_off_list_or_unknown_objective(self):
        self.call("study", subject=self.name, mode="gaps")
        reply, error = self.call("log_answer", subject=self.name, objective="L01-o030", question="x", answer="y", score=1)
        self.assertFalse(error)
        self.assertIn("not on this session's checklist", reply)
        reply, error = self.call("log_answer", subject=self.name, objective="L09-o999", question="x", answer="y", score=1)
        self.assertTrue(error)
        reply, error = self.call("study", subject=self.name, mode="nonsense")
        self.assertTrue(error)

    def test_next_step_recommends_a_mode_when_everything_is_processed(self):
        text, error = self.call("next_step", subject=self.name)
        self.assertFalse(error, text)
        self.assertIn("call start_session with mode", text)


if __name__ == "__main__":
    unittest.main()
