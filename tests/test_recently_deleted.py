"""Recently Deleted: whatever is deleted stays for a while and comes back where it belongs."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("UNIVERSE_DATA_DIR", tempfile.mkdtemp())
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import universe  # noqa: E402,F401
from universe import config, recently_deleted as rd  # noqa: E402
from universe.config import Settings  # noqa: E402
from universe.professors import ProfessorProfile, ProfessorStore  # noqa: E402
from universe.storage import Workspace  # noqa: E402
from universe.ui.main_window import MainWindow  # noqa: E402  (before PySide6: see test_documents_panel)

from PySide6.QtWidgets import QApplication, QMessageBox  # noqa: E402

from universe.ui.recently_deleted_dialog import RecentlyDeletedDialog  # noqa: E402

app = QApplication.instance() or QApplication([])


class Fixture(unittest.TestCase):
    def setUp(self):
        self.ws = Workspace(Path(tempfile.mkdtemp()))
        self.subject = self.ws.create_subject("Finance")
        self.lecture = self.subject.create_lecture("Week 1")
        self.slides = self.lecture.dir("slides") / "VL1.pdf"
        self.slides.write_bytes(b"%PDF slides")

    def document(self, name="VL1.pdf"):
        return next(d for d in self.lecture.documents() + self.subject.documents() if d.path.name == name)

    def recording(self, stem="Memo", content=b"sound"):
        audio = self.lecture.dir("audio") / f"{stem}.wav"
        audio.write_bytes(content)
        (self.lecture.dir("audio") / f"{stem}.timeline.json").write_text("{}")
        (self.lecture.dir("transcripts") / f"{stem}.json").write_text(json.dumps({"audio": audio.name, "text": "hi"}))
        return audio

    def entry(self):
        found = rd.entries(self.ws.root)
        self.assertEqual(len(found), 1)
        return found[0]


class StoreTests(Fixture):
    def test_a_document_comes_back_with_its_tags(self):
        self.document().set_tags(["Handwritten notes"])
        rd.delete_document(self.document(), self.subject, self.lecture)
        self.assertEqual(self.lecture.documents(), [])
        self.assertEqual(self.entry().where, "Finance › Week 1")
        self.assertEqual(rd.restore(self.entry(), self.ws), self.lecture)
        self.assertEqual(self.slides.read_bytes(), b"%PDF slides")
        self.assertEqual(self.document().tags, ["Handwritten notes"])
        self.assertEqual(rd.entries(self.ws.root), [])

    def test_a_name_taken_since_then_is_not_overwritten(self):
        rd.delete_document(self.document(), self.subject, self.lecture)
        self.slides.write_bytes(b"%PDF newer")
        rd.restore(self.entry(), self.ws)
        self.assertEqual(self.slides.read_bytes(), b"%PDF newer")
        self.assertEqual((self.slides.parent / "VL1 (2).pdf").read_bytes(), b"%PDF slides")

    def test_a_document_of_the_whole_subject(self):
        (self.subject.dir("exams") / "WS24.pdf").write_bytes(b"%PDF")
        rd.delete_document(self.document("WS24.pdf"), self.subject, None)
        self.assertEqual(rd.restore(self.entry(), self.ws), self.subject)
        self.assertTrue((self.subject.dir("exams") / "WS24.pdf").exists())

    def test_it_finds_its_lecture_after_renaming(self):
        rd.delete_document(self.document(), self.subject, self.lecture)
        subject = self.ws.rename_subject(self.subject, "Corporate Finance")
        lecture = subject.rename_lecture(subject.lectures()[0], "Intro")
        rd.restore(self.entry(), self.ws)
        self.assertEqual([d.path.name for d in lecture.documents()], ["VL1.pdf"])

    def test_a_recording_keeps_its_transcript_even_under_a_new_name(self):
        audio = self.recording()
        rd.delete_recording(self.lecture, audio)
        self.assertEqual(self.lecture.audio_files() + self.lecture.transcripts(), [])
        self.recording(content=b"other")
        rd.restore(self.entry(), self.ws)
        self.assertEqual(audio.read_bytes(), b"other")
        self.assertEqual((audio.parent / "Memo (2).wav").read_bytes(), b"sound")
        self.assertTrue((audio.parent / "Memo (2).timeline.json").exists())
        transcript = json.loads((self.lecture.dir("transcripts") / "Memo (2).json").read_text())
        self.assertEqual(transcript, {"audio": "Memo (2).wav", "text": "hi"})

    def test_lecture_and_subject_come_back_whole(self):
        self.lecture.write_notes("my notes")
        self.subject.delete_lecture(self.lecture)
        self.assertEqual(self.subject.lectures(), [])
        self.assertEqual(rd.restore(self.entry(), self.ws).read_notes(), "my notes")
        self.ws.delete_subject(self.subject)
        self.assertEqual(self.ws.subjects(), [])
        self.assertEqual(rd.restore(self.entry(), self.ws).lectures()[0].read_notes(), "my notes")

    def test_a_lecture_beside_a_new_one_of_the_same_name(self):
        self.subject.delete_lecture(self.lecture)
        self.subject.create_lecture("Week 1")
        rd.restore(self.entry(), self.ws)
        self.assertEqual(sorted(lec.name for lec in self.subject.lectures()), ["Week 1", "Week 1 (2)"])

    def test_a_document_waits_for_its_deleted_lecture(self):
        rd.delete_document(self.document(), self.subject, self.lecture)
        self.subject.delete_lecture(self.lecture)
        document = next(e for e in rd.entries(self.ws.root) if e.kind == rd.DOCUMENT)
        with self.assertRaisesRegex(rd.RestoreError, "Week 1"):
            rd.restore(document, self.ws)
        self.assertEqual(len(rd.entries(self.ws.root)), 2, "nothing lost")

    def test_a_failed_delete_leaves_everything_in_place(self):
        audio = self.recording()
        real, calls = Path.rename, []

        def rename(path, target):
            calls.append(path)
            if len(calls) == 2:
                raise OSError("disk trouble")
            return real(path, target)

        with mock.patch.object(Path, "rename", rename), self.assertRaises(OSError):
            rd.delete_recording(self.lecture, audio)
        self.assertEqual(len(self.lecture.audio_bundle(audio)), 3)
        self.assertTrue(audio.exists())
        self.assertEqual(rd.entries(self.ws.root), [])

    def test_only_what_is_old_enough_moves_on_to_the_macos_trash(self):
        trashed = []
        rd.delete_document(self.document(), self.subject, self.lecture)
        now = datetime.now()
        trash = lambda path: trashed.append(Path(path).name) or True  # noqa: E731
        self.assertEqual(rd.discard_expired(self.ws.root, trash, now + timedelta(days=rd.KEEP_DAYS - 1)), 0)
        self.assertEqual(rd.discard_expired(self.ws.root, lambda p: False, now + timedelta(days=rd.KEEP_DAYS + 1)), 0)
        self.assertEqual(len(rd.entries(self.ws.root)), 1, "refused by the Trash: kept")
        self.assertEqual(rd.discard_expired(self.ws.root, trash, now + timedelta(days=rd.KEEP_DAYS + 1)), 1)
        self.assertEqual(trashed, ["VL1.pdf"])
        self.assertEqual(rd.entries(self.ws.root), [])

    def test_a_professor_profile(self):
        store = ProfessorStore()
        profile = ProfessorProfile(name="Prof. Test")
        store.save(profile)
        store.delete(profile.id)
        self.assertIsNone(store.get(profile.id))
        ws = Workspace(config.subjects_dir())
        rd.restore(next(e for e in rd.entries(ws.root) if e.name == "Prof. Test"), ws)
        self.assertEqual(store.get(profile.id).name, "Prof. Test")


class WindowTests(Fixture):
    def setUp(self):
        super().setUp()
        with mock.patch("universe.ui.main_window.Workspace", return_value=self.ws):
            self.window = MainWindow(Settings(auto_transcribe=False))
        self.addCleanup(self.window.deleteLater)
        self.window._run_index = lambda *a, **k: None
        self.window.sidebar.refresh(select=self.lecture)

    def test_recordings_go_without_a_question_and_come_back(self):
        audios = [self.recording("A"), self.recording("B"), self.recording("C")]
        self.window.audio.filesChanged.emit()
        self.window.delete_recordings(audios[:2])
        self.assertEqual(self.lecture.audio_files(), [audios[2]])
        self.window.recordings._delete()
        self.assertTrue(audios[2].exists(), "a second ⌫ does not take the next one")
        dialog = RecentlyDeletedDialog(self.ws, self.window)
        dialog.restored.connect(self.window._on_restored)
        dialog.list.selectAll()
        dialog.restore_btn.click()
        self.assertEqual(self.lecture.audio_files(), audios)
        self.assertEqual(dialog.list.topLevelItemCount(), 0)

    def test_subject_lecture_and_document_restore_together(self):
        self.window.documents.delete_documents()
        with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            self.window.sidebar._delete(self.lecture)
            self.window.sidebar._delete(self.subject)
        self.assertIsNone(self.window.lecture)
        self.assertIsNone(self.window.subject)
        dialog = RecentlyDeletedDialog(self.ws, self.window)
        dialog.restored.connect(self.window._on_restored)
        dialog.list.selectAll()
        dialog.restore_selected()
        self.assertTrue(self.slides.exists())
        self.assertEqual(rd.entries(self.ws.root), [])


if __name__ == "__main__":
    unittest.main()
