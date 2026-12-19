"""Phase 5: course packages (R1, T17), onboarding (R2), presence minutes as real learning time (A1, T14, T15)."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("UNIVERSE_DATA_DIR", tempfile.mkdtemp())

from tests.test_claude_reply import build_subject  # noqa: E402
from tests.test_session_brief import Base  # noqa: E402

from universe import mcp_server  # noqa: E402
from universe.professors import ProfessorProfile, ProfessorStore  # noqa: E402
from universe.services import course_package, note_scans, phone_upload, practice, presence, profile, subject_model, tutor  # noqa: E402
from universe.services.study_store import StudyStore  # noqa: E402
from universe.storage import Workspace  # noqa: E402


class Packages(unittest.TestCase):
    def setUp(self):
        self.professors = ProfessorStore(Path(tempfile.mkdtemp()))
        self.prof = ProfessorProfile("Weitert")
        self.professors.save(self.prof)
        self.sender = Workspace(Path(tempfile.mkdtemp()))
        self.subject = self.sender.create_subject("Wertschöpfung", professor_id=self.prof.id)
        self.lecture = self.subject.create_lecture("Woche 1")
        build_subject(self.subject, self.lecture)
        self.view = subject_model.load_subject(self.subject, self.professors)
        self.slides = next(d for d in self.view.documents if d.path.name == "VL.pdf")
        (Path(self.subject.converted_dir)).mkdir(parents=True, exist_ok=True)
        (Path(self.subject.converted_dir) / f"VL.{self.slides.key}.md").write_text("[[SL01 p.1]]\nBilanz", encoding="utf-8")
        store = StudyStore(self.subject)
        k = store.knowledge()
        k.topics = {"t_bilanz": {"id": "t_bilanz", "title": "Bilanz", "importance": 3}}
        k.objectives = {"L01-o001": {"id": "L01-o001", "topic": "t_bilanz", "statement": "Aktiva und Passiva unterscheiden", "sources": [
            {"kind": "page", "doc": self.slides.key, "page": 1, "label": "SL01.p1", "quote": "Bilanz hat zwei Seiten"},
            {"kind": "line", "rec": "r_one", "t": 751.2, "label": "R01@751", "quote": "Die Passivseite zeigt die Mittelherkunft"},
            {"kind": "note", "lecture": self.lecture.uid, "label": "N01.1", "quote": "meine Notiz"},
        ], "signals": ["notes:N01.1", "lecture:R01@797"]}}
        k.questions = {"q1": {"id": "q1", "objective": "L01-o001", "stem": "Was zeigt die Passivseite?", "answer": "Mittelherkunft", "suspended": True}}
        k.tutor_notes = [{"topic": "t_bilanz", "diagnosis": "verwechselt Aktiva und Passiva"}]
        store._save(k)
        store.append_event("attempt", q="q1", o="L01-o001", answer="Mittelverwendung", correct=False, score=0.0, by="claude")
        self.out = Path(tempfile.mkdtemp()) / "paket"

    def export(self):
        view = subject_model.load_subject(self.subject, self.professors)
        return course_package.export(self.subject, view, StudyStore(self.subject).knowledge(), self.out, self.professors)

    def test_t17_a_private_source_stays_out_and_the_derived_content_goes(self):
        manifest = self.export()
        with zipfile.ZipFile(manifest["path"]) as z:
            names = z.namelist()
            knowledge = json.loads(z.read("derived/knowledge.json"))
        self.assertFalse([n for n in names if n.startswith("raw/")], "every source is private by default")
        self.assertIn("L01-o001", knowledge["objectives"])
        self.assertIn("q1", knowledge["questions"])
        sources = knowledge["objectives"]["L01-o001"]["sources"]
        self.assertEqual([s["quote"] for s in sources], ["", ""], "quotes of private sources are blanked, ids stay")
        self.assertNotIn("note", [s["kind"] for s in sources], "own notes never travel")
        self.assertEqual(knowledge["objectives"]["L01-o001"]["signals"], ["lecture:R01@797"])
        self.assertNotIn("suspended", knowledge["questions"]["q1"])
        self.assertNotIn("tutor_notes", knowledge)
        with zipfile.ZipFile(manifest["path"]) as z:
            self.assertNotIn("Mittelverwendung", "".join(z.read(n).decode("utf-8", "replace") for n in z.namelist()), "no answers")
        self.assertIn("left out", course_package.summary(manifest))

    def test_shared_slides_travel_and_transcripts_only_with_consent(self):
        course_package.set_share(self.subject, self.slides.key, "course_only")
        course_package.set_share(self.subject, "r_one", "course_only")
        with zipfile.ZipFile(self.export()["path"]) as z:
            names = z.namelist()
            quotes = [s["quote"] for s in json.loads(z.read("derived/knowledge.json"))["objectives"]["L01-o001"]["sources"]]
        self.assertIn(f"raw/converted/VL.{self.slides.key}.md", names)
        self.assertFalse([n for n in names if n.startswith("raw/transcripts/")], "no consent, no transcript")
        self.assertEqual(quotes, ["Bilanz hat zwei Seiten", ""])
        course_package.set_consent(self.subject, True, by="Prof. Weitert per Mail")
        manifest = self.export()
        with zipfile.ZipFile(manifest["path"]) as z:
            names = z.namelist()
        self.assertIn(f"raw/transcripts/{self.lecture.uid}/Woche.json", names)
        self.assertNotIn(f"raw/transcripts/{self.lecture.uid}/Zweite.json", names, "r_two stays private")
        self.assertFalse([n for n in names if n.endswith((".pdf", ".m4a"))], "no PDFs or audio, ever")
        self.assertEqual(manifest["version"], 2, "each export raises the version")

    def test_import_into_a_new_workspace_and_an_update_reports_the_changes(self):
        course_package.set_share(self.subject, self.slides.key, "allowed")
        course_package.set_share(self.subject, "r_one", "course_only")
        course_package.set_consent(self.subject, True, by="Prof. Weitert")
        first = self.export()
        receiver = Workspace(Path(tempfile.mkdtemp()))
        their_profs = ProfessorStore(Path(tempfile.mkdtemp()))
        result = course_package.install(first["path"], receiver, StudyStore, their_profs)
        subject = receiver.subject("Wertschöpfung")
        self.assertIsNotNone(subject)
        self.assertIsNotNone(their_profs.get(self.prof.id), "the lecturer comes with the package")
        lecture = next(lec for lec in subject.lectures())
        self.assertEqual(lecture.uid, self.lecture.uid, "the lecture keeps the sender's id")
        self.assertTrue((lecture.dir("transcripts") / "Woche.json").exists())
        mine = StudyStore(subject)
        self.assertIn("L01-o001", mine.knowledge().objectives)
        self.assertEqual([e for e in mine.events() if e["type"] == "attempt"], [], "no answers of the sender")
        self.assertEqual(json.loads((Path(subject.study_dir) / "ids.json").read_text())["recordings"]["r_one"], 1)
        view = subject_model.load_subject(subject, their_profs)
        self.assertTrue(view.recording("r_one"), "the transcript loads without its audio")
        self.assertIn("v1", course_package.describe_import(result))

        k = StudyStore(self.subject).knowledge()
        k.questions["q1"]["answer"] = "Mittelherkunft (Eigen- und Fremdkapital)"
        StudyStore(self.subject)._save(k)
        mine.set_suspended("q1", True)
        second = self.export()
        result = course_package.install(second["path"], receiver, StudyStore, their_profs)
        self.assertEqual((result["version"], result["previous"]), (2, 1))
        self.assertIn("question q1", result["changed"])
        self.assertTrue(StudyStore(subject).knowledge().questions["q1"].get("suspended"), "the receiver's own choice stays")

    def test_a_changed_file_is_refused(self):
        path = Path(self.export()["path"])
        tampered = path.with_name("tampered.universe")
        with zipfile.ZipFile(path) as src, zipfile.ZipFile(tampered, "w") as dst:
            for name in src.namelist():
                data = src.read(name)
                dst.writestr(name, data.replace(b"Aktiva", b"Akt1va") if name == "derived/knowledge.json" else data)
        with self.assertRaises(course_package.PackageError):
            course_package.read(tampered)


class Onboarding(Base):
    def setUp(self):
        super().setUp()
        profile.global_path().unlink(missing_ok=True)

    def test_a_new_student_gets_the_questions_once(self):
        brief, _ = self.call("start_session", subject=self.name)
        self.assertIn("<onboarding>", brief)
        self.assertIn("Wie dicht", brief)
        reply, error = self.call("onboarding", answers={"density": "knapp", "presentation": "tabellen", "language": "de", "prior": "keins"}, subject=self.name)
        self.assertFalse(error, reply)
        self.assertEqual(profile.merged()["input"]["density"], "low")
        self.assertEqual(profile.merged(self.subject)["prior_knowledge"], "none")
        brief, _ = self.call("start_session", subject=self.name)
        self.assertNotIn("<onboarding>", brief)
        self.assertIn("NEW", brief, "no prior knowledge: every objective starts in mode NEW")
        _, error = self.call("onboarding", answers={"density": "sehr"})
        self.assertTrue(error)


class Presence(Base):
    def setUp(self):
        super().setUp()
        for path in presence.folder().glob("*.jsonl"):
            path.unlink()
        self.addCleanup(lambda: [p.unlink() for p in presence.folder().glob("*.jsonl")])

    def minutes(self, start: datetime, count: int, status: str) -> None:
        for i in range(count):
            presence.record(status, start + timedelta(minutes=i))

    def test_classify(self):
        self.assertEqual(presence.classify({"samples": 100, "screen": 0.1, "down": 0.8, "away": 0.1}, idle=300), "active_paper")
        self.assertEqual(presence.classify({"samples": 100, "screen": 0.1, "down": 0.1, "away": 0.8}, idle=300), "away")
        self.assertEqual(presence.classify({"samples": 100, "phone_seconds": 15}, idle=5), "distracted")
        self.assertEqual(presence.classify(None, {"distracting": 40}, idle=1), "distracted")
        self.assertEqual(presence.classify(None, {"learning": 60}, idle=3), "active_screen")
        self.assertEqual(presence.classify(None, {"learning": 60}, idle=400), "quiet")

    def asked_at(self, at: datetime, objective: str = "L01-o003", stem: str = "Was sind die 4P?") -> None:
        self.store.append_event("asked", o=objective, stem=stem, by="claude")
        lines = self.store.events_path.read_text().splitlines()
        last = json.loads(lines[-1])
        last["at"] = at.isoformat(timespec="seconds")
        lines[-1] = json.dumps(last, ensure_ascii=False)
        self.store.events_path.write_text("\n".join(lines) + "\n")

    def test_t14_away_does_not_count_and_the_tutor_recaps(self):
        start = datetime.now() - timedelta(minutes=16)
        self.asked_at(start)
        self.minutes(start, 1, "active_screen")
        self.minutes(start + timedelta(minutes=1), 15, "away")
        reply, error = self.call("log_answer", subject=self.name, objective="L01-o003", question="Was sind die 4P?",
                                 answer="Produkt, Preis, Platz, Promotion", score=1.0)
        self.assertFalse(error, reply)
        attempt = [e for e in self.store.events() if e["type"] == "attempt"][-1]
        self.assertLessEqual(attempt["active_s"], 60)
        self.assertEqual(attempt["away_s"], 15 * 60)
        self.assertIn("away 15 min", reply)
        self.assertIn("recap", reply)

    def test_t15_looking_down_at_paper_counts_as_active(self):
        start = datetime.now() - timedelta(minutes=15)
        self.minutes(start, 15, "active_paper")
        found = presence.span(start, datetime.now())
        self.assertGreaterEqual(found["active_s"], 14 * 60)
        self.assertEqual(found["away_s"], 0)

    def test_quiet_minutes_count_only_for_a_while(self):
        start = datetime.now() - timedelta(minutes=30)
        self.minutes(start, 25, "quiet")
        found = presence.span(start, start + timedelta(minutes=25))
        self.assertEqual(found["active_s"], presence.QUIET_GRACE * 60)
        self.assertEqual(found["away_s"], 15 * 60)

    def test_the_brief_says_when_the_student_was_away(self):
        start = datetime.now() - timedelta(minutes=20)
        self.asked_at(start, stem="Frage")
        self.minutes(start, 20, "away")
        brief, _ = self.call("start_session", subject=self.name)
        self.assertIn("<presence>", brief)
        self.assertIn("away for 20 min", brief)

    def test_no_presence_log_changes_nothing(self):
        reply, _ = self.call("log_answer", subject=self.name, objective="L01-o003", question="Was?", answer="Produkt", score=1.0)
        attempt = [e for e in self.store.events() if e["type"] == "attempt"][-1]
        self.assertNotIn("active_s", attempt)
        self.assertNotIn("recap", reply)
        self.assertIn("onboarding", mcp_server.TOOLS)


class LocalTutor(Base):
    def test_r3_the_local_ai_gets_the_same_rules(self):
        self.call("profile_update", patch={"input.density": "minimal"})
        self.call("lecturer_profile_update", subject=self.name, values={"definitions": "not_tested", "notation": "Matrizen unterstrichen"})
        rules = tutor.rules_for(self.subject)
        self.assertIn("one question per message", rules)
        self.assertIn("fewest words", rules)
        self.assertIn("never ask for one", rules)
        self.assertIn("Matrizen unterstrichen", rules)
        prompt = tutor.system_prompt("quiz", self.name, "", [], rules=rules)
        self.assertIn("Matrizen unterstrichen", prompt)
        self.assertLessEqual(len(rules), tutor.RULES_CHARS)

    def test_r3_an_answer_in_the_local_chat_is_a_real_attempt(self):
        statement = self.store.knowledge().objectives["L01-o003"]["statement"]
        history = [tutor.Turn("assistant", f"Frage: {statement}?"), tutor.Turn("user", "Produkt, Preis, Platz, Promotion")]
        event = tutor.record_answer(self.store, history, "right", "quiz")
        self.assertEqual((event["type"], event["o"], event["by"]), ("attempt", "L01-o003", "local"))
        cards = practice.replay(self.store.knowledge(), self.store.events())
        self.assertTrue(cards["L01-o003"].memory, "it counts for recall")
        unclear = [tutor.Turn("assistant", "Wie geht es dir heute?"), tutor.Turn("user", "gut")]
        self.assertEqual(tutor.record_answer(self.store, unclear, "right", "quiz")["type"], "local_answer", "no clear objective: a hint only")
        self.assertIsNone(tutor.record_answer(self.store, history, "", "quiz"), "no verdict, nothing saved")


class PhoneUpload(unittest.TestCase):
    def setUp(self):
        self.workspace = Workspace(Path(tempfile.mkdtemp()))
        self.subject = self.workspace.create_subject("Mathe")
        self.lecture = self.subject.create_lecture("Integrale")
        self.upload = phone_upload.Upload(self.subject, self.lecture, host="127.0.0.1").start()
        self.addCleanup(self.upload.stop)

    def post(self, url: str, data: bytes, kind: str = "image/jpeg") -> tuple[int, str]:
        import urllib.error
        import urllib.request

        request = urllib.request.Request(url, data=data, method="POST", headers={"Content-Type": kind})
        try:
            with urllib.request.urlopen(request, timeout=5) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, exc.read().decode()

    def test_photos_from_the_phone_land_with_the_lecture(self):
        import urllib.request

        with urllib.request.urlopen(self.upload.url, timeout=5) as r:
            page = r.read().decode()
        self.assertIn("Integrale", page)
        self.assertIn('capture="environment"', page)
        png = phone_upload.qr_png("x") or b"\x89PNG fake"
        for n in range(3):  # T16 by way 2: three photos
            code, _ = self.post(self.upload.url + f"/file?name=Seite{n}.png", png, "image/png")
            self.assertEqual(code, 200)
        self.assertEqual(len(self.upload.received), 3)
        self.assertFalse(list(note_scans.inbox(self.subject).glob(".*.part")), "nothing half written stays")
        if phone_upload.qr_png("x") is None:
            self.skipTest("no CoreImage: filing PNGs needs macOS")
        for path in note_scans.inbox(self.subject).iterdir():
            os.utime(path, (time.time() - 10, time.time() - 10))
        filed = note_scans.collect(self.subject, self.lecture)
        self.assertTrue(filed)
        self.assertTrue(list(self.lecture.dir("slides").glob("*.pdf")))

    def test_a_wrong_key_or_type_is_refused(self):
        base = self.upload.url.rsplit("/", 1)[0]
        self.assertEqual(self.post(base + "/wrongkey/file?name=a.jpg", b"x")[0], 404)
        self.assertEqual(self.post(self.upload.url + "/file?name=evil.sh", b"x", "text/x-sh")[0], 415)
        self.assertEqual(self.post(self.upload.url + "/file?name=../../a.jpg", b"x")[0], 200)
        self.assertTrue(all("/" not in n and ".." not in n for n in self.upload.received))
        self.upload.until = 0
        self.assertEqual(self.post(self.upload.url + "/file?name=b.jpg", b"x")[0], 410)

    def test_the_qr_code_reads_back(self):
        png = phone_upload.qr_png(self.upload.url)
        if png is None:
            self.skipTest("no CoreImage")
        try:
            import Vision
        except ImportError:
            self.skipTest("no Vision")
        request = Vision.VNDetectBarcodesRequest.alloc().init()
        Vision.VNImageRequestHandler.alloc().initWithData_options_(png, None).performRequests_error_([request], None)
        self.assertEqual([str(r.payloadStringValue()) for r in request.results()], [self.upload.url])


if __name__ == "__main__":
    unittest.main()
