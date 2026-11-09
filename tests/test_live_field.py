"""Tests for the field beside Record that says how well the lecturer is heard."""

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

from PySide6.QtWidgets import QApplication  # noqa: E402

from universe.services.live_check import LiveStatus  # noqa: E402
from universe.ui import style  # noqa: E402
from universe.ui.audio import LIVE_COLORS, LIVE_SHORT, AudioController, RecordControls  # noqa: E402

app = QApplication.instance() or QApplication([])


class LiveFieldTests(unittest.TestCase):
    def setUp(self):
        self.audio = AudioController(Settings())
        self.addCleanup(self.audio.timer.stop)
        self.controls = RecordControls(self.audio)
        recorder = self.audio.recorder  # the recorder's state only, no audio device
        recorder._stream = object()
        self.addCleanup(setattr, recorder, "_stream", None)

    def show(self, state: str, message: str) -> None:
        self.audio.live = mock.Mock(status=LiveStatus(state=state, message=message, snr_db=7.0))
        self.addCleanup(setattr, self.audio, "live", None)
        self.controls._on_tick()

    def test_hidden_until_a_recording_runs(self):
        action = self.controls.live_action
        self.assertFalse(action.isVisible())
        self.controls._on_recording_changed(True)
        self.assertTrue(action.isVisible())
        self.assertEqual(action.text(), "Listening…")
        self.controls._on_recording_changed(False)
        self.assertFalse(action.isVisible())

    def test_says_the_verdict_in_a_few_words_with_its_colour(self):
        self.controls._on_recording_changed(True)
        self.show("quiet", "Lecturer too quiet — ask to speak up")
        self.assertEqual(self.controls.live_action.text(), "Voice too quiet")
        self.assertEqual(self.controls.live_color(), style.DANGER)
        self.assertIn("7 dB above the room background", self.controls.live_action.toolTip())
        self.show("clear", "Lecturer clear")
        self.assertEqual(self.controls.live_action.text(), "Voice clear")
        self.assertEqual(self.controls.live_color(), style.SUCCESS)

    def test_every_verdict_has_short_words_that_fit_a_toolbar(self):
        self.assertEqual(set(LIVE_SHORT), set(LIVE_COLORS) | {"listening"})
        for words in LIVE_SHORT.values():
            self.assertLessEqual(len(words), 20, words)

    def test_in_the_native_toolbar_the_status_bar_does_not_repeat_it(self):
        self.controls.move_live_to_toolbar()
        self.controls._on_recording_changed(True)
        self.assertTrue(self.controls.live.isHidden())
        self.assertTrue(self.controls.live_action.isVisible())


if __name__ == "__main__":
    unittest.main()
