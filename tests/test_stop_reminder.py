"""Tests for the reminder to stop a recording that has gone quiet."""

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

from universe.services.live_check import LiveStatus  # noqa: E402
from universe.services.stop_reminder import StopReminder  # noqa: E402
from universe.ui.settings_dialog import SettingsDialog  # noqa: E402

app = QApplication.instance() or QApplication([])
MIN = 60.0


class StopReminderTests(unittest.TestCase):
    def setUp(self):
        self.reminder = StopReminder(10 * MIN)

    def test_asks_once_after_the_quiet_time(self):
        r = self.reminder
        self.assertEqual(r.update(0, "clear", False), "")
        self.assertEqual(r.update(1 * MIN, "silence", False), "")
        self.assertEqual(r.update(10 * MIN, "silence", False), "")  # 9 minutes of quiet so far
        self.assertEqual(r.update(11 * MIN, "no_lecturer", False), "silence")
        self.assertEqual(round(r.quiet_for(11 * MIN) / MIN), 10)
        self.assertEqual(r.update(30 * MIN, "silence", False), "")  # not again until answered

    def test_speech_starts_the_count_again(self):
        r = self.reminder
        r.update(0, "silence", False)
        self.assertEqual(r.update(9 * MIN, "okay", False), "")
        self.assertEqual(r.update(18 * MIN, "silence", False), "")
        self.assertEqual(r.update(27 * MIN, "silence", False), "")
        self.assertEqual(r.update(28 * MIN, "silence", False), "silence")

    def test_loud_neighbours_still_mean_a_lecture(self):
        r = self.reminder
        for minute in range(0, 40):
            self.assertEqual(r.update(minute * MIN, "neighbours", False), "")

    def test_keep_recording_asks_again_after_as_much_quiet(self):
        r = self.reminder
        r.update(0, "silence", False)
        self.assertEqual(r.update(10 * MIN, "silence", False), "silence")
        r.restart()
        self.assertEqual(r.update(11 * MIN, "silence", False), "")
        self.assertEqual(r.update(20 * MIN, "silence", False), "")
        self.assertEqual(r.update(21 * MIN, "silence", False), "silence")

    def test_long_pause_asks_too_and_resuming_counts_anew(self):
        r = self.reminder
        r.update(0, "clear", False)
        self.assertEqual(r.update(1 * MIN, "clear", True), "")  # paused: what the mic hears no longer counts
        self.assertEqual(r.update(11 * MIN, "clear", True), "paused")
        self.assertEqual(r.update(12 * MIN, "silence", False), "")
        self.assertEqual(r.update(21 * MIN, "silence", False), "")
        self.assertEqual(r.update(22 * MIN, "silence", False), "silence")


class WindowTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch("universe.ui.main_window.QMessageBox")
        self.message_box = patcher.start()
        self.addCleanup(patcher.stop)
        notify = mock.patch("universe.ui.main_window.notify")
        self.notify = notify.start()
        self.addCleanup(notify.stop)
        self.window = MainWindow(Settings())
        self.addCleanup(self.window.deleteLater)
        self.audio = self.window.audio
        lecture = self.window.workspace.create_subject(self.id().rsplit(".", 1)[-1]).create_lecture("Week 1")
        self.window.sidebar.refresh(select=lecture)
        recorder = self.audio.recorder  # the recorder's state only, no audio device
        recorder.path = lecture.new_recording_path()
        recorder._stream = object()
        self.addCleanup(setattr, recorder, "_stream", None)
        patcher = mock.patch.object(recorder, "stalled", return_value=False)  # no device to reopen here
        patcher.start()
        self.addCleanup(patcher.stop)
        self.audio.live = mock.Mock(status=LiveStatus(state="silence"))
        self.addCleanup(setattr, self.audio, "live", None)
        self.asked: list = []
        self.audio.stopSuggested.connect(lambda reason, minutes: self.asked.append((reason, minutes)))

    def tick_at(self, minute: float) -> None:
        with mock.patch("universe.ui.audio.time.monotonic", return_value=minute * MIN):
            self.audio._on_tick()

    def test_quiet_recording_asks_and_nothing_stops_by_itself(self):
        self.tick_at(0)
        self.tick_at(9)
        self.assertEqual(self.asked, [])
        self.tick_at(10)
        self.assertEqual(self.asked, [("silence", 10)])
        self.assertTrue(self.audio.recording)
        self.message_box.return_value.show.assert_called_once()
        self.tick_at(40)  # the question is still up: no second one on top
        self.assertEqual(len(self.asked), 1)

    def test_switched_off_in_settings(self):
        self.window.settings.stop_reminder = False
        self.tick_at(0)
        self.tick_at(60)
        self.assertEqual(self.asked, [])

    def test_minutes_from_settings_apply_to_the_running_recording(self):
        self.window.settings.stop_reminder_minutes = 3
        self.tick_at(0)
        self.tick_at(3)
        self.assertEqual(self.asked, [("silence", 3)])

    def test_settings_dialog_saves_the_switch_and_the_minutes(self):
        dialog = SettingsDialog(self.window.settings)
        self.assertTrue(dialog.stop_reminder.isChecked())
        dialog.stop_reminder_minutes.setValue(25)
        dialog.stop_reminder.setChecked(False)
        self.assertFalse(dialog.stop_reminder_minutes.isEnabled())
        with mock.patch.object(Settings, "save"):
            dialog.apply()
        self.assertFalse(self.window.settings.stop_reminder)
        self.assertEqual(self.window.settings.stop_reminder_minutes, 25)

    def test_a_microphone_that_delivers_nothing_is_reopened_then_reported(self):
        stalled = mock.patch.object(self.audio.recorder, "stalled", return_value=True)
        reopen = mock.patch.object(self.audio.recorder, "reopen")
        errors: list = []
        self.audio.error.connect(errors.append)
        with stalled, reopen as reopened:
            for minute in range(5):
                self.tick_at(minute)
        self.assertEqual(reopened.call_count, 2)  # MAX_REOPENS fresh streams, then a clear message once
        self.assertEqual(len(errors), 1)
        self.assertIn("No audio is arriving", errors[0])


if __name__ == "__main__":
    unittest.main()
