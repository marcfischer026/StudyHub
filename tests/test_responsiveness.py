"""Opening a lecture never waits for slow work: playback copies are made in the
background and a hidden transcript pane is filled only once it is shown."""

from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("UNIVERSE_DATA_DIR", tempfile.mkdtemp())
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QStackedWidget  # noqa: E402

import universe  # noqa: E402,F401
from universe.config import Settings  # noqa: E402
from universe.services import audio_player  # noqa: E402
from universe.services.transcriber import Segment, Transcript  # noqa: E402
from universe.storage import Workspace  # noqa: E402
from universe.ui import audio as audio_ui  # noqa: E402
from universe.ui.audio import AudioController  # noqa: E402
from universe.ui.transcript_panel import TranscriptPanel  # noqa: E402

app = QApplication.instance() or QApplication([])


def wait_for(condition, seconds: float = 5.0) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()
        if condition():
            return True
        time.sleep(0.01)
    return False


@unittest.skipUnless(audio_player.AudioPlayer.available(), "pygame not installed")
class BackgroundPlaybackCopyTests(unittest.TestCase):
    def setUp(self):
        self.lecture = Workspace(Path(tempfile.mkdtemp())).create_subject("BWL").create_lecture("VL 1")
        self.memo = self.lecture.dir("audio") / "memo.m4a"
        self.memo.write_bytes(b"")
        self.copy = Path(tempfile.mkdtemp()) / "copy.wav"
        self.release = threading.Event()

        def slow_copy(path):
            self.release.wait(5)  # stands in for afconvert on an hour of audio
            return self.copy

        patches = (
            mock.patch.object(audio_ui, "ready_playable_path", return_value=None),
            mock.patch.object(audio_ui, "playable_path", side_effect=slow_copy),
            mock.patch.object(audio_player, "duration", return_value=90.0),
        )
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(self.release.set)
        self.audio = AudioController(Settings())

    def test_opening_a_lecture_does_not_wait_for_the_copy(self):
        started = time.monotonic()
        self.audio.set_lecture(self.lecture)
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual(self.audio.current, self.memo)
        self.assertTrue(self.audio.player.pending)
        self.release.set()
        self.assertTrue(wait_for(lambda: not self.audio.player.pending))
        self.assertEqual(self.audio.player.duration, 90.0)

    def test_play_pressed_early_starts_once_the_copy_is_ready(self):
        notes = []
        self.audio.status.connect(notes.append)
        self.audio.set_lecture(self.lecture)
        with mock.patch.object(self.audio.player, "play") as play:
            self.audio.seek(42.0)
            play.assert_not_called()
            self.assertTrue(notes)  # the student is told it starts in a moment
            self.release.set()
            self.assertTrue(wait_for(lambda: play.called))
            play.assert_called_once_with(42.0)

    def test_a_copy_finished_for_a_file_no_longer_picked_is_ignored(self):
        self.audio.set_lecture(self.lecture)
        self.audio.select(None)
        self.release.set()
        audio_ui.playback_pool.waitForDone(5000)
        app.processEvents()
        self.assertIsNone(self.audio.current)


class PlaybackCopyCacheTests(unittest.TestCase):
    def test_ready_path_is_none_until_the_copy_exists(self):
        wav = Path(tempfile.mkdtemp()) / "a.wav"
        wav.write_bytes(b"")
        self.assertEqual(audio_player.ready_playable_path(wav), wav)  # needs no copy at all
        memo = wav.with_name("b.m4a")
        memo.write_bytes(b"x")
        self.assertIsNone(audio_player.ready_playable_path(memo))
        copy = audio_player._copy_path(memo)
        copy.write_bytes(b"")
        self.assertEqual(audio_player.ready_playable_path(memo), copy)


class HiddenTranscriptTests(unittest.TestCase):
    def setUp(self):
        self.lecture = Workspace(Path(tempfile.mkdtemp())).create_subject("BWL").create_lecture("VL 1")
        (self.lecture.dir("audio") / "a.wav").write_bytes(b"")
        Transcript("a.wav", [Segment(0, 1, "hello"), Segment(1, 2, "world")]).save(self.lecture.dir("transcripts"))
        self.stack = QStackedWidget()
        self.other = QStackedWidget()
        self.panel = TranscriptPanel()
        self.stack.addWidget(self.other)
        self.stack.addWidget(self.panel)
        self.stack.show()  # the other pane is in front

    def tearDown(self):
        self.stack.close()

    def test_lines_are_built_when_the_pane_is_shown(self):
        self.panel.set_lecture(self.lecture)
        self.assertEqual(self.panel.list.count(), 0)
        self.stack.setCurrentWidget(self.panel)
        app.processEvents()
        self.assertEqual(self.panel.list.count(), 2)
        self.assertTrue(self.panel.list.item(1).text().endswith("world"))


if __name__ == "__main__":
    unittest.main()
