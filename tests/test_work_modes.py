"""Who does the work (local / Claude via MCP / manual), the MCP sorting tools and the work overview."""

from __future__ import annotations

import json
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

from PySide6.QtWidgets import QApplication  # noqa: E402

from universe import mcp_server  # noqa: E402
from universe.config import Settings, settings_path  # noqa: E402
from universe.services import backlog  # noqa: E402
from universe.services.transcriber import Segment, Transcript  # noqa: E402
from universe.storage import Workspace  # noqa: E402
from universe.ui.jobs import JobManager  # noqa: E402
from universe.ui.settings_dialog import SettingsDialog  # noqa: E402
from universe.ui.work_overview import WorkOverview, find_open, handler  # noqa: E402

app = QApplication.instance() or QApplication([])


def add_transcript(lecture, stem: str, *segments: Segment) -> None:
    (lecture.dir("audio") / f"{stem}.wav").write_bytes(b"RIFF")
    Transcript(f"{stem}.wav", list(segments)).save(lecture.dir("transcripts"))


class SettingsTests(unittest.TestCase):
    def test_old_settings_file_keeps_its_sorting_choice(self):
        settings_path().write_text(json.dumps({"local_classify": False}), encoding="utf-8")
        self.addCleanup(settings_path().unlink)
        self.assertEqual(Settings.load().sort_mode, "manual")
        settings_path().write_text(json.dumps({"local_classify": True}), encoding="utf-8")
        self.assertEqual(Settings.load().sort_mode, "local")
        settings_path().write_text(json.dumps({"sort_mode": "bogus", "pdf_mode": "bogus"}), encoding="utf-8")
        loaded = Settings.load()
        self.assertEqual((loaded.sort_mode, loaded.pdf_mode), ("local", "local"))

    def test_dialog_saves_the_modes(self):
        settings = Settings()
        dialog = SettingsDialog(settings)
        dialog.sort_mode.setCurrentIndex(dialog.sort_mode.findData("mcp"))
        dialog.pdf_mode.setCurrentIndex(dialog.pdf_mode.findData("manual"))
        dialog.transcribe_mode.setCurrentIndex(1)
        dialog.accept()
        self.addCleanup(settings_path().unlink)
        saved = Settings.load()
        self.assertEqual((saved.sort_mode, saved.pdf_mode, saved.auto_transcribe, saved.local_classify), ("mcp", "manual", False, False))


class LocalAiSwitchTests(unittest.TestCase):
    def test_off_hands_local_work_to_the_fallback(self):
        settings = Settings(sort_mode="local", pdf_mode="local")
        self.assertEqual((settings.sort_handler, settings.pdf_handler), ("local", "local"))
        settings.local_ai = False  # the LLM only
        self.assertEqual((settings.sort_handler, settings.pdf_handler), ("mcp", "local"))
        settings.local_pdf = False
        self.assertEqual((settings.sort_handler, settings.pdf_handler), ("mcp", "mcp"))
        settings.local_ai_fallback = "manual"
        self.assertEqual((settings.sort_handler, settings.pdf_handler), ("manual", "manual"))
        settings.sort_mode = "mcp"  # an explicit choice is kept
        self.assertEqual(settings.sort_handler, "mcp")

    def test_a_file_from_the_single_switch_turns_both_off(self):
        settings_path().write_text(json.dumps({"local_ai": False}), encoding="utf-8")
        self.addCleanup(settings_path().unlink)
        loaded = Settings.load()
        self.assertEqual((loaded.local_ai, loaded.local_pdf, loaded.pdf_handler), (False, False, "mcp"))

    def test_dialog_saves_the_switch(self):
        settings = Settings()
        dialog = SettingsDialog(settings)
        dialog.local_ai.setChecked(False)
        dialog.local_pdf.setChecked(False)
        dialog.fallback.setCurrentIndex(dialog.fallback.findData("manual"))
        dialog.accept()
        self.addCleanup(settings_path().unlink)
        saved = Settings.load()
        self.assertEqual((saved.local_ai, saved.local_pdf, saved.local_ai_fallback, saved.sort_handler, saved.pdf_handler, saved.local_classify), (False, False, "manual", "manual", "manual", False))

    def test_dashboard_shows_who_works(self):
        from universe.ui.jobs import ActivityIndicator

        settings = Settings(local_ai=False)
        indicator = ActivityIndicator(JobManager(), settings)
        popup = indicator.toggle_popup() or indicator.popup
        popup._open_counts = {"sort": 2}
        popup._refresh_compute()
        text = popup.compute_text()
        self.assertIn("off", text)
        self.assertIn("Transcripts to sort", text)
        self.assertIn("Claude (MCP)", text)
        popup.close()


class McpSortingTests(unittest.TestCase):
    def setUp(self):
        self.subject = Workspace().create_subject(f"Sort {self.id().rsplit('.', 1)[-1]}")
        self.addCleanup(lambda: Workspace().delete_subject(self.subject))
        self.lecture = self.subject.create_lecture("Woche 1")
        add_transcript(
            self.lecture, "a", Segment(0, 1, "Heute: Bilanz"), Segment(1, 2, "Wo gehen wir Mittag essen"), Segment(2, 3, "Manuell gesetzt", category="lecture", source="manual")
        )

    def test_unsorted_lines_are_offered_and_labels_saved(self):
        text = mcp_server.segments_to_sort(self.subject.name)
        self.assertIn("S1.0 [0:00] Heute: Bilanz", text)
        self.assertIn("S1.1", text)
        self.assertNotIn("Manuell gesetzt", text)
        answer = mcp_server.submit_sorted(
            self.subject.name, "Woche 1", '{"id":"S1.0","category":"lecture"}\n{"id":"S1.1","category":"off_topic","reason":"lunch"}\nnot json\n{"id":"S1.2","category":"off_topic"}'
        )
        self.assertIn("Saved 2", answer)  # the hand-sorted line stays
        segments = Transcript.load(self.lecture.transcripts()[0]).segments
        self.assertEqual([s.category for s in segments], ["lecture", "off_topic", "lecture"])
        self.assertEqual(segments[1].source, "claude")
        self.assertIn("Nothing to sort", mcp_server.segments_to_sort(self.subject.name))

    def test_submit_sorted_needs_usable_records(self):
        with self.assertRaises(mcp_server.ToolError):
            mcp_server.submit_sorted(self.subject.name, "Woche 1", "nothing here")
        with self.assertRaises(mcp_server.ToolError):
            mcp_server.submit_sorted(self.subject.name, "Nope", '{"id":"S1.0","category":"lecture"}')

    def test_next_step_names_sorting_only_when_claude_is_chosen(self):
        with mock.patch("universe.config.Settings.load", return_value=Settings(sort_mode="mcp")):
            self.assertIn("segments_to_sort", mcp_server.next_step(self.subject.name))
        with mock.patch("universe.config.Settings.load", return_value=Settings(sort_mode="local")):
            self.assertNotIn("segments_to_sort", mcp_server.next_step(self.subject.name))

    def test_left_out_lectures_are_not_offered(self):
        key = backlog.sort_key(self.lecture, "a")
        with mock.patch("universe.config.Settings.load", return_value=Settings(sort_mode="mcp", work_ignored=[key])):
            self.assertEqual(mcp_server._lectures_to_sort(self.subject), [])


class OverviewTests(unittest.TestCase):
    def setUp(self):
        self.workspace = Workspace(Path(tempfile.mkdtemp()))
        self.lecture = self.workspace.create_subject("Finance").create_lecture("Week 1")
        (self.lecture.dir("audio") / "raw.wav").write_bytes(b"RIFF")
        add_transcript(self.lecture, "a", Segment(0, 1, "Hello"))
        self.ran, self.opened = [], []
        self.settings = Settings()
        self.jobs = JobManager()
        self.dialog = WorkOverview(self.jobs, self.settings, self.workspace, lambda i: self.ran.append(i.kind) or True, self.opened.append)
        with mock.patch.object(backlog, "unconverted_pdfs", return_value=[]):  # needs the real data root
            self.dialog._scanned(find_open(self.workspace))

    def test_lists_open_work_with_who_handles_it(self):
        rows = [self.dialog.tree.topLevelItem(i) for i in range(self.dialog.tree.topLevelItemCount())]
        self.assertEqual(sorted(r.text(0) for r in rows), ["Filter chatter", "Transcribe"])
        self.assertIn("2 open", self.dialog.open_summary.text())
        self.settings.sort_mode = "mcp"
        self.assertEqual(handler(self.settings, "sort"), "Claude (MCP)")

    def test_leave_out_and_include_again(self):
        self.dialog.tree.selectAll()
        self.dialog._set_ignored(True)
        self.assertEqual(len(self.settings.work_ignored), 2)
        self.assertIn("2 left out", self.dialog.open_summary.text())
        self.dialog.tree.selectAll()
        self.dialog._set_ignored(False)
        self.assertEqual(self.settings.work_ignored, [])

    def test_run_now_runs_selected_and_wins_over_leaving_out(self):
        self.dialog.tree.selectAll()
        self.dialog._set_ignored(True)
        self.dialog.tree.selectAll()
        self.dialog._run_selected()
        self.assertEqual(sorted(self.ran), ["sort", "transcribe"])
        self.assertEqual(self.settings.work_ignored, [])

    def test_queue_can_be_reordered_and_cancelled(self):
        self.jobs.pause("manual")  # nothing starts
        first = self.jobs.submit("convert", "First", lambda p, c: None, key=1)
        second = self.jobs.submit("convert", "Second", lambda p, c: None, key=2)
        self.assertEqual(self.dialog.queue.topLevelItemCount(), 2)
        self.dialog.queue.topLevelItem(1).setSelected(True)
        self.dialog._do_next()
        self.assertEqual(self.jobs.queue, [second, first])
        self.dialog._cancel()
        self.assertEqual(self.jobs.queue, [first])


if __name__ == "__main__":
    unittest.main()
