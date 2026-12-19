"""Phase 2: learning profile, study plan, the question left open, and start_session as the one entry."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("UNIVERSE_DATA_DIR", tempfile.mkdtemp())

from tests.test_practice import attempt  # noqa: E402
from tests.test_study_modes import course  # noqa: E402

from universe import mcp_server  # noqa: E402
from universe.services import plan, practice, profile, session_brief  # noqa: E402
from universe.services.study_store import StudyStore  # noqa: E402
from universe.storage import Workspace  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self.name = f"Phase2 {self.id().rsplit('.', 1)[-1]}"
        self.subject = Workspace().create_subject(self.name)
        self.addCleanup(lambda: Workspace().delete_subject(self.subject))
        self.subject.set_exam(date=(datetime.now() + timedelta(days=3)).date().isoformat(), duration_min=60, aids="4 A4-Spickzettel")
        k, events = course()
        k["topics"]["t_lernplan"] = {"id": "t_lernplan", "title": "Lernplan", "importance": 1, "lectures": []}
        k["guides"] = {"t_lernplan": {"topic": "t_lernplan", "md": "# Lernplan\n## So soll Claude abfragen\n1. Erst 2 Abruffragen."}}
        self.store = StudyStore(self.subject)
        stored = self.store.knowledge()
        stored.topics, stored.objectives, stored.questions, stored.guides = k["topics"], k["objectives"], k["questions"], k["guides"]
        self.store._save(stored)
        for event in events:
            self.store.append_event("attempt", **{key: v for key, v in event.items() if key not in ("v", "id", "type")})  # keeps its date
        global_file = profile.global_path()
        before = global_file.read_bytes() if global_file.exists() else None
        self.addCleanup(lambda: global_file.write_bytes(before) if before is not None else global_file.unlink(missing_ok=True))

    def call(self, tool: str, **arguments) -> tuple[str, bool]:
        out = io.StringIO()
        message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
        mcp_server.serve(io.StringIO(json.dumps(message) + "\n"), out)
        result = json.loads(out.getvalue())["result"]
        return "\n".join(c.get("text", "") for c in result["content"]), result["isError"]


class Profile(Base):
    def test_layers_student_changes_and_claude_proposals(self):
        self.assertEqual(profile.merged()["math"]["formulas"], "latex")
        reply, error = self.call("profile_update", patch={"input.density": "low"}, reason="Student: zu dicht")
        self.assertFalse(error, reply)
        self.call("profile_update", scope="subject", subject=self.name, patch={"input": {"density": "high"}})
        self.assertEqual(profile.merged()["input"]["density"], "low")
        self.assertEqual(profile.merged(self.subject)["input"]["density"], "high", "the subject layer wins")
        self.assertEqual(profile.merged(self.subject, {"input.density": "minimal"})["input"]["density"], "minimal")

        reply, _ = self.call("profile_update", patch={"math.procedures": "step_table"}, proposed_by="claude", reason="zweimal Schritte gewünscht")
        self.assertIn("Proposal", reply)
        self.assertNotIn("procedures", profile.merged()["math"], "a proposal is not active")
        brief, _ = self.call("profile_get")
        self.assertIn("Open proposal", brief)
        pid = profile.proposals()[0]["id"]
        reply, error = self.call("profile_update", confirm=pid)
        self.assertFalse(error, reply)
        self.assertEqual(profile.merged()["math"]["procedures"], "step_table")
        self.assertEqual(profile.proposals(), [])

    def test_null_removes_a_value_back_to_the_layer_below(self):
        profile.update("global", {"language": "en"})
        profile.update("global", {"language": None})
        self.assertEqual(profile.merged()["language"], "de")


class Plan(Base):
    def view(self):
        return mcp_server._load(self.subject)

    def test_status_follows_the_answers_and_the_meta_topic_stays_out(self):
        p = plan.build(self.subject, self.view(), self.store.knowledge(), self.store.events())
        rows = {r["id"]: r for r in p["rows"]}
        self.assertNotIn("t_lernplan", rows)
        self.assertEqual(rows["t_ansoff"]["status"], "open")
        self.assertEqual(rows["t_4p"]["status"], "started")
        self.assertIn("So soll Claude abfragen", p["legacy"])
        self.assertNotIn("t_lernplan", [t.id for t in practice.topic_progress(self.store.knowledge(), practice.replay(self.store.knowledge(), self.store.events()), self.store.events(), datetime.now(), None)])

    def test_done_needs_two_right_answers_without_help(self):
        now = datetime.now()
        for days, assisted in ((3, "none"), (2, "hint")):
            self.store.append_event("attempt", **{k: v for k, v in attempt("q_wrong", now - timedelta(days=days), score=1.0, by="claude", type="short", assisted=assisted).items() if k not in ("v", "id", "at", "type")}, at=(now - timedelta(days=days)).isoformat())
        status = {r["id"]: r["objectives"] for r in plan.build(self.subject, self.view(), self.store.knowledge(), self.store.events())["rows"]}
        self.assertEqual(status["t_4p"]["L01-o024"], "started", "one clean answer and one after a hint is not done")

    def test_hand_set_parts_and_migration(self):
        reply, error = self.call("plan_update", subject=self.name, status={"t_preis": "skip"}, log="Ansoff erklärt", add_dauerbrenner=["L01-o010"])
        self.assertFalse(error, reply)
        text, _ = self.call("plan_get", subject=self.name)
        self.assertIn("⏭ (set by hand) t_preis", text)
        self.assertIn("L01-o010", text.split("Dauerbrenner")[1])
        self.assertIn("Ansoff erklärt", text)
        self.assertNotIn("Old plan guide", text, "saved once: the t_lernplan guide is retired")
        _, error = self.call("plan_update", subject=self.name, status={"t_nope": "done"})
        self.assertTrue(error)

    def test_dauerbrenner_come_and_go_by_themselves(self):
        k = self.store.knowledge()
        now = datetime(2026, 12, 10, 18)
        wrong = [attempt("q_wrong", now - timedelta(days=d), score=0.0, by="claude", type="short") for d in (3, 2)]
        self.assertEqual([d["id"] for d in plan.dauerbrenner(k, wrong)], ["L01-o024"])
        right = [attempt("q_wrong", now - timedelta(days=d), score=1.0, by="claude", type="short") for d in (1, 0)]
        self.assertEqual(plan.dauerbrenner(k, wrong + right), [])


class StartSession(Base):
    def test_one_call_brings_everything_and_stays_small(self):
        brief, error = self.call("start_session", subject=self.name)
        self.assertFalse(error, brief)
        self.assertLessEqual(len(brief), mcp_server.STUDY_CHARS)
        for part in ("<profile>", "overrides your habits", "<exam>", "4 A4-Spickzettel", "<plan>", "<saving>", "log_question", "<checklist>"):
            self.assertIn(part, brief)

    def test_a_question_left_open_comes_back_in_the_next_chat(self):
        for n in range(1, 8):  # T5: seven answered, the eighth asked when the chat broke off
            self.call("log_question", subject=self.name, objective="L01-o003", question=f"Frage {n}")
            self.call("log_answer", subject=self.name, objective="L01-o003", question=f"Frage {n}", answer="Product, Price", score=0.5)
        self.call("log_question", subject=self.name, objective="L01-o010", question="Frage 8: Ansoff-Matrix?")
        attempts = [e for e in self.store.events() if e.get("type") == "attempt" and e.get("by") == "claude"]
        self.assertEqual(len(attempts), 7)
        self.assertEqual(session_brief.pending_question(self.store.events())["stem"], "Frage 8: Ansoff-Matrix?")
        brief, _ = self.call("start_session", subject=self.name)
        self.assertIn("<pending_question>", brief)
        self.assertIn("Frage 8: Ansoff-Matrix?", brief)
        self.call("log_answer", subject=self.name, objective="L01-o010", question="Frage 8", answer="Marktdurchdringung", score=1)
        self.assertIsNone(session_brief.pending_question(self.store.events()))

    def test_warmup_asks_fading_stored_questions_with_a_key(self):
        brief, _ = self.call("start_session", subject=self.name)
        self.assertIn("<warmup>", brief)
        self.assertIn("| key:", brief)

    def test_the_key_uses_options_only_for_choice_questions(self):
        stale = {"type": "calc", "answer": "-1", "options": [{"text": "A^2+AB", "correct": True}], "steps": ["2 - 3 = -1"]}
        self.assertEqual(session_brief._answer_key(stale), "-1 (steps: 2 - 3 = -1)")
        self.assertEqual(session_brief._answer_key({"type": "mc", "options": [{"text": "yes", "correct": True}, {"text": "no"}]}), "yes")
        self.assertEqual(session_brief._answer_key({"type": "calc", "numeric": {"value": 4}}), "4")

    def test_the_entry_is_start_session(self):  # T6: "marketing auto" means study, not a question bank
        self.assertIn("call start_session", mcp_server.INSTRUCTIONS)
        self.assertIn("auto", mcp_server.TOOLS["start_session"][1])
        self.assertIn("explicitly asks", mcp_server.TOOLS["weak_spot_round"][1])


if __name__ == "__main__":
    unittest.main()
