"""Phase 3: a teaching mode per objective (L2), live signals (L3), key terms (D1), confusable
pairs (D2) and Dauerbrenner from mock exams and term mix-ups (D3)."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("UNIVERSE_DATA_DIR", tempfile.mkdtemp())

from tests.test_session_brief import Base  # noqa: E402

from universe import mcp_server  # noqa: E402
from universe.services import didactics, plan, practice, profile, study_modes  # noqa: E402
from universe.services.practice import Card  # noqa: E402


class ModeSelection(unittest.TestCase):
    NOW = datetime(2026, 12, 10, 12, 0)

    def ctx(self, **over):
        return dict({"now": self.NOW, "hours_to_exam": 200, "no_prior": set(), "errors": {}, "kinds": {}, "requested": ""}, **over)

    def card(self, recall_days=1, stability=10.0):
        from universe.services import fsrs

        last = self.NOW - timedelta(days=recall_days)
        return Card("o", fsrs.Memory(stability, 5.0, last), 3, 2, 1, last)

    def test_the_order_of_the_spec(self):
        mode = lambda card, **c: didactics.mode_for("o", card, self.ctx(**c))[0]  # noqa: E731
        self.assertEqual(mode(None), "NEW")
        self.assertEqual(mode(self.card(), requested="APPLY"), "APPLY", "what the student asks for wins")
        self.assertEqual(mode(self.card(), hours_to_exam=10), "LAST_MINUTE")
        self.assertEqual(mode(self.card(), no_prior={"o"}), "NEW")
        self.assertEqual(mode(self.card(), errors={"o": Counter(verwechslung=2, begriff=3)}), "CONFUSABLE")
        self.assertEqual(mode(self.card(), errors={"o": Counter(begriff=2)}), "TERMS")
        self.assertEqual(mode(self.card(), kinds={"o": "calc"}), "CALC")
        self.assertEqual(mode(self.card(recall_days=40, stability=2.0)), "RECALL")
        self.assertEqual(mode(self.card(recall_days=1, stability=60.0)), "APPLY")

    def test_calc_questions_make_an_objective_a_calculation(self):
        questions = [{"type": "calc"}, {"type": "calc"}, {"type": "short"}]
        self.assertEqual(didactics.kind_of("o", {}, questions, {}), "calc")
        self.assertEqual(didactics.kind_of("o", {}, questions, {"o": "concept"}), "concept", "set by hand wins")
        self.assertEqual(didactics.kind_of("o", {}, [{"type": "short"}], {}), "")


class Signals(Base):
    def brief(self, **arguments):
        text, error = self.call("start_session", subject=self.name, **arguments)
        self.assertFalse(error, text)
        return text

    def test_t2_no_prior_knowledge_puts_the_subject_into_mode_new(self):
        reply, error = self.call("log_signal", subject=self.name, signal="no_prior_knowledge", note="ich habe noch gar keine ahnung")
        self.assertFalse(error, reply)
        knowledge, events = self.store.knowledge(), self.store.events()
        covered = didactics.no_prior(knowledge, events, datetime.now())
        self.assertEqual(covered, set(practice._active_objectives(knowledge)), "every objective of the subject")
        brief = self.brief(mode="gaps")
        self.assertIn("Mode NEW (the student said they have no prior knowledge)", brief)
        self.assertNotIn("Mode RECALL", brief)
        self.assertIn("<modes>", brief)

    def test_a_clean_answer_ends_mode_new_for_that_objective(self):
        self.call("log_signal", subject=self.name, signal="no_prior_knowledge", topic="t_4p")
        self.call("log_answer", subject=self.name, objective="L01-o024", question="Nenne die 4 Ps", answer="Product, Price, Place, Promotion", score=1)
        covered = didactics.no_prior(self.store.knowledge(), self.store.events(), datetime.now())
        self.assertIn("L01-o003", covered)
        self.assertNotIn("L01-o024", covered)
        self.assertNotIn("L01-o030", covered, "another topic")

    def test_t3_not_understood_lowers_the_density_of_that_topic(self):
        self.call("log_signal", subject=self.name, signal="not_understood", objective="L01-o024", note="nicht verstanden")
        events = self.store.events()
        self.assertEqual(didactics.density(events, "t_4p", datetime.now()), -1)
        self.assertEqual(didactics.density(events, "t_preis", datetime.now()), 0)
        self.assertIn("Input density for this topic: -1", self.brief(mode="gaps"))

    def test_the_same_signal_on_two_days_becomes_a_profile_proposal(self):
        self.store.append_event("signal", signal="not_understood", o="", topic="t_4p", at=(datetime.now() - timedelta(days=2)).isoformat(timespec="seconds"))
        reply, _ = self.call("log_signal", subject=self.name, signal="not_understood", topic="t_preis")
        self.assertIn("Proposal", reply)
        pending = profile.proposals(self.subject)
        self.assertEqual(len(pending), 1)
        self.assertNotIn("density", str(profile.merged(self.subject)["input"].get("density", "")).replace("normal", ""), "not active yet")
        self.call("log_signal", subject=self.name, signal="not_understood", topic="t_preis")
        self.assertEqual(len(profile.proposals(self.subject)), 1, "proposed once")

    def test_t8_not_relevant_skips_it_and_the_plan_still_shows_it(self):
        reply, error = self.call("log_signal", subject=self.name, signal="not_relevant", objective="L01-o003", note="Halbaddierer nicht relevant")
        self.assertFalse(error, reply)
        knowledge = self.store.knowledge()
        self.assertIn("L01-o003", plan.skipped_objectives(self.subject, knowledge))
        cards = practice.replay(knowledge, self.store.events())
        learn = [o["id"] for o in study_modes.checklist("learn", knowledge, cards, datetime.now(), 10, plan.skipped_objectives(self.subject, knowledge))]
        self.assertNotIn("L01-o003", learn)
        shown, _ = self.call("plan_get", subject=self.name)
        self.assertIn("skipped by the student: L01-o003", shown)
        detail, _ = self.call("plan_get", subject=self.name, detail=True)
        self.assertIn("Halbaddierer nicht relevant", detail)
        self.call("plan_update", subject=self.name, unskip=["L01-o003"])
        self.assertNotIn("L01-o003", plan.skipped_objectives(self.subject, self.store.knowledge()))

    def test_unknown_signal_is_an_error(self):
        _, error = self.call("log_signal", subject=self.name, signal="bored")
        self.assertTrue(error)


class TermsAndPairs(Base):
    def test_d1_a_logged_term_mixup_becomes_a_key_term(self):
        reply, error = self.call(
            "log_answer", subject=self.name, objective="L01-o024", question="Five Forces?", answer="Intensität", score=0.5,
            term_mixup={"said": "Intensität", "slide_term": "Rivalität unter den bestehenden Unternehmen"},
        )
        self.assertFalse(error, reply)
        event = [e for e in self.store.events() if e.get("type") == "attempt"][-1]
        self.assertIn("begriff", event["error_types"])
        terms = didactics.key_terms(self.subject, self.store.knowledge(), self.store.events())
        self.assertEqual(terms["L01-o024"][0]["term"], "Rivalität unter den bestehenden Unternehmen")
        self.assertEqual(terms["L01-o024"][0]["mixed_up_with"], ["Intensität"])

    def test_key_terms_by_hand_show_in_the_brief(self):
        reply, error = self.call("key_terms_update", subject=self.name, objective="L01-o024",
                                 add=[{"term": "Kundendienst", "synonyms_de": ["Service"], "synonyms_en": ["customer service"]}], kind="list")
        self.assertFalse(error, reply)
        brief, _ = self.call("start_session", subject=self.name, mode="gaps")
        self.assertIn("Kundendienst (also: Service, en: customer service)", brief)

    def test_d2_pairs_come_side_by_side(self):
        reply, error = self.call("confusable_update", subject=self.name, members=["L01-o010", "L01-o099"], distinguishing_feature="Achsen: Markt × Produkt")
        self.assertFalse(error, reply)
        pairs = didactics.confusables(self.subject, self.store.knowledge(), self.store.events())
        chosen = [{"id": i} for i in ("L01-o010", "L01-o003", "L01-o099")]
        self.assertEqual([o["id"] for o in study_modes._side_by_side(chosen, pairs)], ["L01-o010", "L01-o099", "L01-o003"])
        self.call("log_answer", subject=self.name, objective="L01-o024", question="?", answer="BCG", score=0, confused_with="L01-o030")
        pairs = didactics.confusables(self.subject, self.store.knowledge(), self.store.events())
        self.assertTrue(any(set(p["members"]) == {"L01-o024", "L01-o030"} and p["auto"] for p in pairs))

    def test_two_logged_confusions_switch_the_mode(self):
        for _ in range(2):
            self.call("log_answer", subject=self.name, objective="L01-o024", question="?", answer="BCG", score=0, confused_with="L01-o030")
        brief, _ = self.call("start_session", subject=self.name, mode="gaps")
        self.assertIn("Mode CONFUSABLE", brief)
        self.assertIn("Confusable with L01-o030", brief)


class Dauerbrenner(Base):
    def test_d3_one_wrong_answer_in_a_mock_is_enough(self):
        self.store.append_event("attempt", q="", o="L01-o030", stem="Preiselastizität?", qtype="short", answer="x", correct=False, score=0.0,
                                mode="claude-mock", by="claude", rating=1)
        p = plan.build(self.subject, mcp_server._load(self.subject), self.store.knowledge(), self.store.events())
        found = {d["id"]: d for d in p["dauerbrenner"]}
        self.assertIn("L01-o030", found)
        self.assertIn("wrong in a mock exam", plan.render(p))

    def test_terms_mixed_up_on_two_days(self):
        for days in (3, 1):
            self.store.append_event("attempt", q="", o="L01-o024", stem="?", qtype="short", answer="Co-Hosting", correct=False, score=0.0, by="claude",
                                    rating=1, term_mixup={"said": "Co-Hosting", "slide_term": "Co-Location"},
                                    at=(datetime.now() - timedelta(days=days)).isoformat(timespec="seconds"))
        p = plan.build(self.subject, mcp_server._load(self.subject), self.store.knowledge(), self.store.events())
        self.assertIn("Co-Location (L01-o024)", plan.render(p))

    def test_a_dauerbrenner_session_mode(self):
        for days in (3, 1):
            self.store.append_event("attempt", q="", o="L01-o030", stem="?", qtype="short", answer="x", correct=False, score=0.0, by="claude", rating=1,
                                    at=(datetime.now() - timedelta(days=days)).isoformat(timespec="seconds"))
        brief, error = self.call("start_session", subject=self.name, mode="dauerbrenner")
        self.assertFalse(error, brief)
        self.assertIn("Dauerbrenner", brief)
        self.assertIn("L01-o030", brief.split("<checklist>")[1])


class Offers(unittest.TestCase):
    def test_light_is_offered_in_the_evening_only(self):
        self.assertTrue(didactics.offers({}, [], datetime(2026, 12, 10, 20, 30), []))
        self.assertFalse(didactics.offers({}, [], datetime(2026, 12, 10, 10, 0), []))


if __name__ == "__main__":
    unittest.main()
