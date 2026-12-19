"""F1 lecturer profiles, K1 the same tutor in every chat, H1 handwritten notes from the iPhone."""

from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("UNIVERSE_DATA_DIR", tempfile.mkdtemp())

from tests.test_session_brief import Base  # noqa: E402

from universe import mcp_server  # noqa: E402
from universe.services import continuity, lecturer_profile, note_scans  # noqa: E402


class Lecturer(Base):
    def test_f1_derived_values_need_evidence_and_the_students_yes(self):
        _, error = self.call("lecturer_profile_update", subject=self.name, values={"definitions": "not_tested"}, proposed_by="claude")
        self.assertTrue(error, "no evidence, no proposal")
        reply, error = self.call("lecturer_profile_update", subject=self.name, values={"definitions": "not_tested"}, evidence="R22@7520", proposed_by="claude")
        self.assertFalse(error, reply)
        self.assertIn("proposed from R22@7520", reply)
        reply, _ = self.call("lecturer_profile_update", subject=self.name, confirm=["definitions"])
        self.assertIn("definitions confirmed", reply)
        self.assertIn("never ask for one", reply)
        self.call("lecturer_profile_update", subject=self.name, values={"definitions": "verbatim"}, evidence="R01@1", proposed_by="claude")
        view = mcp_server._load(self.subject)
        self.assertIn("definitions: not_tested", lecturer_profile.render(self.subject, view), "a guess does not overwrite the student")
        _, error = self.call("lecturer_profile_update", subject=self.name, values={"definitions": "maybe"})
        self.assertTrue(error)

    def test_notation_goes_into_every_brief(self):
        self.call("lecturer_profile_update", subject=self.name, values={"notation": ["Matrizen unterstrichen: \\underline{A}"]})
        brief, _ = self.call("start_session", subject=self.name)
        self.assertIn("<lecturer>", brief)
        self.assertIn("\\underline{A}", brief)
        self.assertIn("Write in this notation from the first message on", brief)


class SameTutor(Base):
    def test_t11_a_new_chat_carries_the_summary_and_the_style_examples(self):
        reply, error = self.call("session_summary", subject=self.name, explained="Ansoff-Matrix", worked="Pizzateig-Analogie",
                                 density="kurz, eine Tabelle", open_points="Diversifikation", model="Claude Opus 5.5", rating="good")
        self.assertFalse(error, reply)
        self.call("style_example", subject=self.name, kind="input_question", text="| Feld | Strategie |\n|---|---|\nWelche Strategie …?", note="Tabelle plus eine Frage")
        brief, _ = self.call("start_session", subject=self.name)
        for expected in ("Pizzateig-Analogie", "kurz, eine Tabelle", "Diversifikation", "[input_question: Tabelle plus eine Frage]", "<self_check>"):
            self.assertIn(expected, brief)
        self.assertLessEqual(len(brief), mcp_server.STUDY_CHARS)

    def test_only_three_examples_per_kind_are_kept(self):
        for n in range(5):
            continuity.add_style_example(self.subject, "grading", f"Beispiel {n}")
        kept = continuity.style_examples(self.subject)["grading"]
        self.assertEqual([e["text"] for e in kept], ["Beispiel 2", "Beispiel 3", "Beispiel 4"])

    def test_the_model_the_student_rates_best_gets_recommended(self):
        for model, rating in [("Sonnet", "bad"), ("Sonnet", "ok"), ("Opus", "good"), ("Opus", "good")]:
            continuity.summarize(self.store, "x", model=model, rating=rating)
        best = continuity.better_model(self.store.events())
        self.assertEqual(best[0], "Opus")
        self.assertIn("Recommended model: Opus", mcp_server._advice("tutor", self.store.events()))
        self.assertIn("Sonnet", mcp_server._advice("tutor", []))


class Scans(Base):
    def make_inbox(self):
        self.lecture = self.subject.create_lecture("Woche 7")
        return note_scans.inbox(self.subject)

    def age(self, path: Path):
        old = time.time() - 60
        os.utime(path, (old, old))

    def test_h1_scans_land_with_the_lecture_as_handwritten_notes(self):
        import pymupdf

        inbox = self.make_inbox()
        pdf = pymupdf.open()
        pdf.new_page()
        pdf.save(inbox / "Gescanntes Dokument.pdf")
        picture = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 40, 60), False)
        picture.clear_with(200)
        picture.save(inbox / "IMG_0001.png")
        for file in inbox.iterdir():
            self.age(file)
        filed = note_scans.collect(self.subject, now=datetime(2026, 12, 19, 10, 30))
        self.assertEqual(len(filed), 2, filed)
        self.assertEqual(list(inbox.iterdir()), [])
        view = mcp_server._load(self.subject)
        scans = [d for d in view.documents if note_scans.TAG in d.tags]
        self.assertEqual(len(scans), 2)
        self.assertTrue(all(d.ref.startswith("DO") for d in scans), "no slides")

        result = mcp_server.call_tool("pages_to_convert", {"subject": self.name})
        texts = " ".join(c.get("text", "") for c in result["content"] if c["type"] == "text")
        self.assertIn("my handwritten notes", texts)
        self.assertTrue(any(c["type"] == "image" for c in result["content"]))

    def test_a_file_still_being_written_waits(self):
        inbox = self.make_inbox()
        (inbox / "halb.pdf").write_bytes(b"%PDF-1.4")
        self.assertEqual(note_scans.collect(self.subject), [])
        self.assertTrue((inbox / "halb.pdf").exists())

    def test_the_lecture_recorded_today_wins(self):
        self.make_inbox()
        older = self.subject.create_lecture("Woche 1 alt")
        stamp = datetime.now() - timedelta(minutes=5)
        audio = older.dir("audio") / f"{stamp:%Y-%m-%d %H-%M-%S}.m4a"
        audio.write_bytes(b"")
        os.utime(audio, (stamp.timestamp(), stamp.timestamp()))
        self.assertEqual(note_scans.target_lecture(self.subject).name, "Woche 1 alt")


if __name__ == "__main__":
    unittest.main()
