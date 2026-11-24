"""Tests for catching up: what still waits for a transcript or for sorting, in every subject."""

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
from universe.ui.main_window import MainWindow  # noqa: E402  (before PySide6: lancedb fails to import after it on Python 3.15)

from PySide6.QtWidgets import QApplication  # noqa: E402

from universe.services import backlog  # noqa: E402
from universe.services.transcriber import Segment, Transcript  # noqa: E402
from universe.storage import Workspace  # noqa: E402

app = QApplication.instance() or QApplication([])


def add_audio(lecture, stem: str) -> Path:
    path = lecture.dir("audio") / f"{stem}.wav"
    path.write_bytes(b"RIFF")
    return path


def add_transcript(lecture, stem: str, *segments: Segment) -> Path:
    return Transcript(f"{stem}.wav", list(segments)).save(lecture.dir("transcripts"))


class FindTests(unittest.TestCase):
    def setUp(self):
        self.workspace = Workspace(Path(tempfile.mkdtemp()))
        self.first = self.workspace.create_subject("Finance").create_lecture("Week 1")
        self.second = self.workspace.create_subject("Law").create_lecture("Week 1")

    def test_recordings_without_transcript_in_every_subject(self):
        a, b = add_audio(self.first, "a"), add_audio(self.second, "b")
        done = add_audio(self.second, "done")
        add_transcript(self.second, "done", Segment(0, 1, "Hello", category="lecture", source="local"))
        found = backlog.find(self.workspace)
        self.assertEqual(found.untranscribed, [a, b])
        self.assertNotIn(done, found.untranscribed)
        self.assertEqual(found.unsorted, [])

    def test_transcript_no_classifier_has_seen_waits_for_sorting(self):
        add_audio(self.first, "a")
        add_transcript(self.first, "a", Segment(0, 1, "Hello"), Segment(1, 2, "In the exam", exam=True, source="rules"))
        found = backlog.find(self.workspace)
        self.assertEqual([(lec.path, stem) for lec, stem in found.unsorted], [(self.first.path, "a")])

    def test_line_marked_by_hand_without_category_does_not_keep_it_open(self):
        add_audio(self.first, "a")
        add_transcript(
            self.first,
            "a",
            Segment(0, 1, "Hello", category="lecture", source="local"),
            Segment(1, 2, "Important", exam=True, source="manual"),  # exam set by hand, category never chosen
            Segment(2, 3, "Hm", source="local"),  # the model answered with no usable category
        )
        self.assertFalse(backlog.find(self.workspace))

    def test_running_recording_and_switched_off_parts_are_left_out(self):
        running = add_audio(self.first, "running")
        add_audio(self.first, "b")
        add_transcript(self.first, "b", Segment(0, 1, "Hello"))
        self.assertFalse(backlog.find(self.workspace, sort=False, skip=frozenset({running})))
        self.assertEqual(backlog.find(self.workspace, transcribe=False).untranscribed, [])

    def test_sorted_meanwhile_is_noticed(self):
        add_audio(self.first, "a")
        path = add_transcript(self.first, "a", Segment(0, 1, "Hello"))
        self.assertTrue(backlog.needs_sorting(path))
        add_transcript(self.first, "a", Segment(0, 1, "Hello", category="lecture", source="local"))
        os.utime(path, ns=(1, path.stat().st_mtime_ns + 1_000_000))  # a later write, even on a coarse clock
        self.assertFalse(backlog.needs_sorting(path))

    def test_broken_transcript_is_left_alone(self):
        add_audio(self.first, "a")
        (self.first.dir("transcripts") / "a.json").write_text("{not json")
        self.assertFalse(backlog.find(self.workspace))


class CatchUpTests(unittest.TestCase):
    """The window queues what the sweep found, quietly, and does not hammer on failures."""

    def setUp(self):
        patcher = mock.patch("universe.ui.main_window.QMessageBox")
        self.message_box = patcher.start()
        self.addCleanup(patcher.stop)
        self.window = MainWindow(Settings())
        self.addCleanup(self.window.deleteLater)
        self.window._catch_up_timer.start()  # as after start_catching_up(), without the sweep at start
        self.addCleanup(self.window._catch_up_timer.stop)
        self.window.workspace = Workspace(Path(tempfile.mkdtemp()))
        self.lecture = self.window.workspace.create_subject("Finance").create_lecture("Week 1")
        self.submitted: list = []
        self.window.jobs.find = lambda key: None
        self.window.jobs.submit = lambda kind, title, fn, on_done=None, on_fail=None, key=None: (
            self.submitted.append((kind, key, on_fail)) or object()
        )
        # The sweep runs in place instead of on a worker thread.
        self.window._start = lambda worker, on_done=None, on_fail=None, pool=None: on_done(worker.fn())
        for target, value in (("transcriber.check_setup", []), ("local_llm.find_server", ("url", "model"))):
            patch = mock.patch(f"universe.ui.main_window.{target}", return_value=value)
            patch.start()
            self.addCleanup(patch.stop)

    def kinds(self) -> list[str]:
        return [kind for kind, _, _ in self.submitted]

    def test_everything_open_is_queued_without_dialogs(self):
        add_audio(self.lecture, "a")
        add_audio(self.lecture, "b")
        add_transcript(self.lecture, "b", Segment(0, 1, "Hello"))
        self.window.catch_up()
        self.assertEqual(self.kinds(), ["transcribe", "classify"])
        self.message_box.warning.assert_not_called()

    def test_switched_off_in_settings_queues_nothing(self):
        add_audio(self.lecture, "a")
        add_audio(self.lecture, "b")
        add_transcript(self.lecture, "b", Segment(0, 1, "Hello"))
        self.window.settings.auto_transcribe = False
        self.window.settings.sort_mode = "manual"
        self.window.catch_up()
        self.assertEqual(self.submitted, [])
        self.window.catch_up(manual=True)  # the menu command does it anyway
        self.assertEqual(self.kinds(), ["transcribe", "classify"])

    def test_sorting_waits_while_the_local_ai_is_not_running(self):
        add_audio(self.lecture, "b")
        add_transcript(self.lecture, "b", Segment(0, 1, "Hello"))
        from universe.services import local_llm

        with mock.patch("universe.ui.main_window.local_llm.find_server", side_effect=local_llm.LocalLLMUnavailable("off")):
            self.window.catch_up()
        self.assertEqual(self.submitted, [])
        self.window.catch_up()
        self.assertEqual(self.kinds(), ["classify"])

    def test_failed_transcription_is_not_retried_by_itself(self):
        add_audio(self.lecture, "a")
        self.window.catch_up()
        self.submitted.pop()[2]("whisper crashed")
        self.message_box.warning.assert_not_called()  # a status line, no dialog in the middle of a lecture
        self.window.catch_up()
        self.assertEqual(self.submitted, [])
        self.window.catch_up(manual=True)
        self.assertEqual(self.kinds(), ["transcribe"])

    def test_window_that_was_not_started_begins_no_work_on_its_own(self):
        add_audio(self.lecture, "a")
        self.window._catch_up_timer.stop()
        self.window.catch_up()
        self.assertEqual(self.submitted, [])

    def test_running_recording_is_not_transcribed(self):
        path = add_audio(self.lecture, "a")
        recorder = self.window.audio.recorder
        recorder.path, recorder._stream = path, object()
        self.addCleanup(setattr, recorder, "_stream", None)
        self.window.catch_up()
        self.assertEqual(self.submitted, [])


class PdfCatchUpTests(unittest.TestCase):
    """PDF pages without Markdown are converted on this Mac by themselves, the open subject first."""

    def setUp(self):
        import pymupdf

        self.window = MainWindow(Settings())
        self.addCleanup(self.window.deleteLater)
        self.window._catch_up_timer.start()
        self.addCleanup(self.window._catch_up_timer.stop)
        self.window.workspace = Workspace(Path(tempfile.mkdtemp()))
        for name in ("Accounting", "Mathe"):
            lecture = self.window.workspace.create_subject(name).create_lecture("Week 1")
            doc = pymupdf.open()
            doc.new_page().insert_text((50, 60), f"{name} slide")
            doc.save(lecture.dir("slides") / f"{name}.pdf")
            doc.close()
        self.window.subject = self.window.workspace.subject("Mathe")
        self.submitted: list = []
        self.window.jobs.find = lambda key: None
        self.window.jobs.submit = lambda kind, title, fn, on_done=None, on_fail=None, key=None: (
            self.submitted.append((kind, title, key)) or object()
        )
        self.window._start = lambda worker, on_done=None, on_fail=None, pool=None: on_done(worker.fn())
        for target, value in (("transcriber.check_setup", ["off"]), ("local_conversion.installed", True)):
            patch = mock.patch(f"universe.ui.main_window.{target}", return_value=value)
            patch.start()
            self.addCleanup(patch.stop)
        self.window.settings.sort_mode = "manual"

    def test_every_subject_is_queued_the_open_one_first(self):
        self.window.catch_up()
        self.assertEqual([kind for kind, _, _ in self.submitted], ["convert", "convert"])
        self.assertIn("Mathe.pdf", self.submitted[0][1])
        self.assertIn("Accounting.pdf", self.submitted[1][1])

    def test_one_automatic_try_per_session_the_menu_tries_again(self):
        self.window.catch_up()
        self.submitted.clear()
        self.window.catch_up()
        self.assertEqual(self.submitted, [])
        self.window.catch_up(manual=True)
        self.assertEqual(len(self.submitted), 2)

    def test_pdfs_handed_to_claude_never_convert_here_not_even_from_the_menu(self):
        for change in ({"pdf_mode": "mcp"}, {"pdf_mode": "local", "local_pdf": False}):
            for name, value in change.items():
                setattr(self.window.settings, name, value)
            self.window._catch_up_failures.clear()
            self.window.catch_up(manual=True)
            self.assertEqual(self.submitted, [], change)

    def test_switching_off_stops_waiting_local_work(self):
        from universe.ui.jobs import JobManager

        window = self.window
        real = window.jobs
        window.jobs = JobManager()
        window.jobs.pause()  # nothing starts: they stay in the queue
        window.jobs.submit("convert", "Converting X", lambda p, c: None, key="c")
        window.jobs.submit("classify", "Sorting Y", lambda p, c: None, key="s")
        window.jobs.submit("transcribe", "Transcribing Z", lambda p, c: None, key="t")
        window.settings.sort_mode = "local"
        window.settings.local_pdf = False
        self.assertEqual(window.stop_local_work_switched_off(), 1)
        self.assertEqual([j.kind for j in window.jobs.queue], ["classify", "transcribe"])
        window.jobs = real

    def test_nothing_without_the_converters(self):
        with mock.patch("universe.ui.main_window.local_conversion.installed", return_value=False):
            self.window.catch_up()
        self.assertEqual(self.submitted, [])

    def test_backlog_counts_only_unconverted_pages(self):
        from universe.services import pdf_conversion
        from universe.services.subject_model import load_subject

        subject = self.window.workspace.subject("Accounting")
        pdf_conversion.import_converted(load_subject(subject), "[[SL01 p.1]]\nAccounting slide")
        self.assertEqual([w.subject.name for w in backlog.unconverted_pdfs(self.window.workspace)], ["Mathe"])

    def test_a_page_failing_its_check_is_read_again_once(self):
        from universe.services import pdf_conversion
        from universe.services.subject_model import load_subject

        subject = self.window.workspace.subject("Accounting")
        pdf_conversion.import_converted(load_subject(subject), "[[SL01 p.1]]\nAcc�� slide")  # a formula symbol lost
        work = next(w for w in backlog.unconverted_pdfs(self.window.workspace) if w.subject.name == "Accounting")
        self.assertEqual((work.missing, work.recheck, work.redo), (0, (1,), "weak"))
        self.window.convert_pdf(work)
        self.assertIn("Rechecking Accounting.pdf (1 page)", self.submitted[-1][1])
        self.assertEqual(pdf_conversion.retried_pages(subject), {work.key: {1}})
        self.assertEqual([w.subject.name for w in backlog.unconverted_pdfs(self.window.workspace)], ["Mathe"])  # what still fails is Claude's


if __name__ == "__main__":
    unittest.main()
