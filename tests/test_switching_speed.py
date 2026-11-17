"""Clicking through lectures and subjects with a study tab open stays quick: a deck is read once
(and kept on disk across starts), the Guide and Progress tabs ignore a lecture switch within
their subject, and the Claude tab reads only the subject the student stops at."""

from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("UNIVERSE_DATA_DIR", tempfile.mkdtemp())
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import universe  # noqa: E402,F401
from universe.ui.main_window import MainWindow  # noqa: E402,F401  (before PySide6: lancedb fails to import after it on Python 3.15)

from PySide6.QtWidgets import QApplication  # noqa: E402

from tests.test_claude_reply import make_pdf  # noqa: E402
from universe.professors import ProfessorStore  # noqa: E402
from universe.services import pdf_tools, subject_model  # noqa: E402
from universe.storage import Workspace  # noqa: E402
from universe.ui import claude_panel  # noqa: E402
from universe.ui.claude_panel import ClaudePanel  # noqa: E402
from universe.ui.guide_panel import GuidePanel  # noqa: E402
from universe.ui.progress_panel import ProgressPanel  # noqa: E402

app = QApplication.instance() or QApplication([])


def pump(seconds: float) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.01)


def forget_in_memory() -> None:
    """What a fresh start of the app knows: nothing but the disk."""
    subject_model._reads.clear()
    subject_model._keys.clear()


class PdfReadingIsKeptTests(unittest.TestCase):
    def setUp(self):
        self.pdf = make_pdf(Path(tempfile.mkdtemp()) / "VL.pdf", ["Bilanz Aktiva Passiva", "Zweite Seite"])
        forget_in_memory()
        self.addCleanup(forget_in_memory)

    def test_a_deck_is_read_once_even_after_a_restart(self):
        first = subject_model.read_pages(self.pdf)
        key = subject_model.document_key(self.pdf)
        forget_in_memory()
        with mock.patch.object(pdf_tools, "read_pages", side_effect=AssertionError("read again")), mock.patch.object(
            pdf_tools, "content_key", side_effect=AssertionError("hashed again")
        ):
            self.assertEqual(subject_model.read_pages(self.pdf), first)
            self.assertEqual(subject_model.document_key(self.pdf), key)
        self.assertEqual(first[0].text, "Bilanz Aktiva Passiva")

    def test_a_changed_deck_is_read_again(self):
        subject_model.read_pages(self.pdf)
        make_pdf(self.pdf, ["Neue Folie mit mehr Text als vorher", "Zweite Seite", "Dritte"])
        self.assertEqual([p.text for p in subject_model.read_pages(self.pdf)][0], "Neue Folie mit mehr Text als vorher")
        forget_in_memory()
        self.assertEqual(len(subject_model.read_pages(self.pdf)), 3)

    def test_a_damaged_copy_on_disk_reads_the_pdf(self):
        subject_model.read_pages(self.pdf)
        forget_in_memory()
        for file in subject_model.cache_dir("pdf").glob("*.pages.json"):
            file.write_text("{not json", encoding="utf-8")
        self.assertEqual(subject_model.read_pages(self.pdf)[1].text, "Zweite Seite")


class SubjectTabsFollowTheSubjectTests(unittest.TestCase):
    def setUp(self):
        workspace = Workspace(Path(tempfile.mkdtemp()))
        self.subject = workspace.create_subject("BWL")
        self.first = self.subject.create_lecture("VL 1")
        self.second = self.subject.create_lecture("VL 2")
        self.other = workspace.create_subject("VWL")
        self.professors = ProfessorStore(Path(tempfile.mkdtemp()))

    def check(self, panel_class) -> None:
        panel = panel_class(self.professors)
        self.addCleanup(panel.deleteLater)
        panel.show()
        real = subject_model.load_subject
        module = sys.modules[panel_class.__module__]
        with mock.patch.object(module, "load_subject", side_effect=real) as load:
            panel.set_scope(self.subject, self.first)
            self.assertEqual(load.call_count, 1)
            panel.set_scope(self.subject, self.second)  # another lecture of the same subject
            panel.set_scope(self.subject, None)  # the subject page
            self.assertEqual(load.call_count, 1)
            self.assertIsNone(panel.lecture)
            panel.mark_stale()  # notes were saved
            panel.set_scope(self.subject, self.first)
            self.assertEqual(load.call_count, 2)
            panel.set_scope(self.other, None)
            self.assertEqual(load.call_count, 3)
        panel.close()

    def test_guide_reads_the_subject_once_while_its_lectures_are_opened(self):
        self.check(GuidePanel)

    def test_progress_reads_the_subject_once_while_its_lectures_are_opened(self):
        self.check(ProgressPanel)


class ClaudeTabReadsWhereTheClickingStopsTests(unittest.TestCase):
    def setUp(self):
        workspace = Workspace(Path(tempfile.mkdtemp()))
        self.subjects = [workspace.create_subject(name) for name in ("BWL", "VWL", "Mathe", "Recht")]
        self.panel = ClaudePanel(ProfessorStore(Path(tempfile.mkdtemp())))
        self.addCleanup(self.panel.deleteLater)
        self.panel.show()

    def test_only_the_last_subject_is_read(self):
        read = []
        real = self.panel._load
        with mock.patch.object(self.panel, "_load", side_effect=lambda subject: read.append(subject.name) or real(subject)):
            for subject in self.subjects:
                self.panel.set_scope(subject, None)
                app.processEvents()
            pump(claude_panel.SETTLE_MS / 1000 + 0.3)
            claude_panel.study_pool.waitForDone(5000)
            app.processEvents()
        self.assertEqual(read, ["Recht"])
        self.assertIsNotNone(self.panel.view)  # and it is on screen
        self.assertEqual(self.panel.subject.name, "Recht")

    def test_a_hidden_tab_reads_when_it_is_shown(self):
        self.panel.hide()
        with mock.patch.object(self.panel, "refresh") as refresh:
            for subject in self.subjects:
                self.panel.set_scope(subject, None)
            pump(claude_panel.SETTLE_MS / 1000 + 0.1)
            refresh.assert_not_called()
            self.panel.show()
            refresh.assert_called_once()


if __name__ == "__main__":
    unittest.main()
