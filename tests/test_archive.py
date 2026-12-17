"""Archiving subjects and lectures: out of the sidebar's way and the to-dos, nothing on disk lost."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("UNIVERSE_DATA_DIR", tempfile.mkdtemp())
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import universe  # noqa: E402,F401
from universe.ui.main_window import MainWindow  # noqa: E402,F401  (before PySide6: lancedb fails to import after it on Python 3.15)

from PySide6.QtWidgets import QApplication  # noqa: E402

from universe import mcp_server  # noqa: E402
from universe.services import backlog  # noqa: E402
from universe.storage import Workspace  # noqa: E402
from universe.ui.sidebar import ARCHIVE, ROLE, Sidebar  # noqa: E402

app = QApplication.instance() or QApplication([])


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.workspace = Workspace(Path(tempfile.mkdtemp()))
        self.old = self.workspace.create_subject("Old Course")
        self.now = self.workspace.create_subject("Current Course")
        self.week1 = self.now.create_lecture("Week 1")
        self.week2 = self.now.create_lecture("Week 2")

    def test_archiving_is_a_flag_that_keeps_everything(self):
        self.week1.write_notes("# Week 1\n\nKeep me.\n")
        self.old.set_archived(True)
        self.week1.set_archived(True)
        self.assertTrue(self.old.archived and self.week1.archived)
        self.assertEqual([s.name for s in self.workspace.active_subjects()], ["Current Course"])
        self.assertEqual(len(self.workspace.subjects()), 2)
        self.assertEqual([lec.name for lec in self.now.active_lectures()], ["Week 2"])
        self.assertEqual(len(self.now.lectures()), 2)  # exports still see it
        self.assertIn("Keep me.", self.week1.read_notes())

    def test_restoring_brings_it_back(self):
        self.old.set_archived(True)
        self.old.set_archived(False)
        self.assertFalse(self.old.archived)
        self.assertEqual(len(self.workspace.active_subjects()), 2)

    def test_the_flag_survives_a_rename(self):
        self.week1.set_archived(True)
        self.assertTrue(self.now.rename_lecture(self.week1, "Intro").archived)

    def test_no_todos_from_the_archive(self):
        for lecture in (self.week1, self.old.create_lecture("Week 1")):
            (lecture.dir("audio") / "a.wav").write_bytes(b"RIFF")
        self.week1.set_archived(True)
        self.old.set_archived(True)
        self.assertEqual(backlog.find(self.workspace).untranscribed, [])


class McpTests(unittest.TestCase):
    def test_archived_subjects_are_named_apart_and_left_out_of_todos(self):
        workspace = Workspace()
        old = workspace.create_subject("Archiviert Alt")
        self.addCleanup(lambda: workspace.delete_subject(old))
        old.set_archived(True)
        listed = mcp_server.list_subjects()
        self.assertNotIn("- Archiviert Alt:", listed)
        self.assertIn("Archived (only on request): Archiviert Alt", listed)
        self.assertNotIn("## Archiviert Alt", mcp_server.todos())


class SidebarTests(unittest.TestCase):
    def setUp(self):
        self.workspace = Workspace(Path(tempfile.mkdtemp()))
        self.old = self.workspace.create_subject("Old Course")
        self.old.create_lecture("Old Week")
        self.now = self.workspace.create_subject("Current Course")
        self.week1 = self.now.create_lecture("Week 1")
        self.now.create_lecture("Week 2")
        self.sidebar = Sidebar(self.workspace)
        self.addCleanup(self.sidebar.deleteLater)

    def archive_row(self):
        tree = self.sidebar.tree
        rows = [tree.topLevelItem(i) for i in range(tree.topLevelItemCount())]
        return next((r for r in rows if r.data(0, ROLE) == ARCHIVE), None)

    def test_no_archive_row_until_something_is_archived(self):
        self.assertIsNone(self.archive_row())

    def test_archived_items_move_under_a_closed_archive_row(self):
        self.sidebar._set_archived(self.old, True)
        self.sidebar._set_archived(self.week1, True)
        tree = self.sidebar.tree
        self.assertEqual(tree.topLevelItem(0).text(0), "Current Course")
        self.assertEqual([tree.topLevelItem(0).child(i).text(0) for i in range(tree.topLevelItem(0).childCount())], ["Week 2"])
        row = self.archive_row()
        self.assertEqual(row.text(0), "Archive (2)")
        self.assertFalse(row.isExpanded())
        self.assertEqual(sorted(row.child(i).text(0) for i in range(row.childCount())), ["Old Course", "Week 1 · Current Course"])
        self.sidebar._on_clicked(row, 0)
        self.assertTrue(row.isExpanded())

    def test_search_looks_into_the_archive(self):
        self.sidebar._set_archived(self.old, True)
        self.sidebar.filter.setText("old week")
        row = self.archive_row()
        self.assertFalse(row.isHidden())
        self.assertTrue(row.isExpanded())

    def test_selecting_an_archived_lecture_opens_the_archive(self):
        self.week1.set_archived(True)
        opened = []
        self.sidebar.lectureSelected.connect(opened.append)
        self.sidebar.refresh(select=self.week1)
        self.assertTrue(self.archive_row().isExpanded())
        self.assertEqual([lec.path for lec in opened], [self.week1.path])

    def test_restoring_puts_it_back_in_the_list(self):
        self.sidebar._set_archived(self.old, True)
        self.sidebar._set_archived(self.old, False)
        self.assertIsNone(self.archive_row())
        self.assertEqual(self.sidebar.current_subject().path, self.old.path)


if __name__ == "__main__":
    unittest.main()
