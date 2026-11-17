"""Playback survives an audio output that cannot be opened (CoreAudio 'what' error)."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("UNIVERSE_DATA_DIR", tempfile.mkdtemp())

from universe.services import audio_player  # noqa: E402

pygame = audio_player.pygame


def _wav(path: Path, seconds: int = 1) -> Path:
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16000)
        wav.writeframes(b"\0\0" * 16000 * seconds)
    return path


class FakeMixer:
    """Stands in for pygame.mixer; the first ``fail_inits`` inits raise like CoreAudio does."""

    def __init__(self, fail_inits: int = 0):
        self.fail_inits = fail_inits
        self.inits = 0
        self.music = self
        self.busy = False

    def init(self):
        self.inits += 1
        if self.fail_inits:
            self.fail_inits -= 1
            raise pygame.error("CoreAudio error (AudioQueueStart): 2003329396")

    def quit(self):
        self.busy = False

    def get_init(self):
        return None

    def load(self, _):
        pass

    def unload(self):
        pass

    def play(self, start=0.0):
        self.busy = True

    def stop(self):
        self.busy = False

    def get_busy(self):
        return self.busy

    def get_pos(self):
        return 0


@unittest.skipIf(pygame is None, "pygame not installed")
class AudioOutputFailureTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.wav = _wav(self.dir / "DBM 2026-11-17 13.13.wav")

    def _mixer(self, fail_inits: int) -> FakeMixer:
        fake = FakeMixer(fail_inits)
        patcher = mock.patch.object(pygame, "mixer", fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        return fake

    def test_selecting_a_file_does_not_open_the_output(self):
        fake = self._mixer(fail_inits=99)
        player = audio_player.AudioPlayer()
        player.load(self.wav)
        self.assertEqual(player.path, self.wav)
        self.assertAlmostEqual(player.duration, 1.0)
        self.assertEqual(fake.inits, 0)

    def test_one_failed_open_is_retried(self):
        fake = self._mixer(fail_inits=1)
        player = audio_player.AudioPlayer()
        player.load(self.wav)
        player.play()
        self.assertTrue(player.playing)
        self.assertEqual(fake.inits, 2)

    def test_busy_output_is_a_clear_error_and_the_next_press_retries(self):
        fake = self._mixer(fail_inits=2)
        player = audio_player.AudioPlayer()
        player.load(self.wav)
        with self.assertRaisesRegex(audio_player.PlaybackUnavailable, "output device"):
            player.play()
        self.assertEqual(player.path, self.wav)
        self.assertFalse(player.playing)
        player.play()
        self.assertTrue(player.playing)
        self.assertEqual(fake.inits, 3)


    def test_an_empty_recording_says_so_instead_of_bad_wav(self):
        fake = self._mixer(fail_inits=0)
        empty = _wav(self.dir / "MARK 2026-11-17 14.24.wav", seconds=0)
        player = audio_player.AudioPlayer()
        player.load(empty)
        with self.assertRaisesRegex(audio_player.PlaybackUnavailable, "holds no audio"):
            player.play()
        self.assertEqual(fake.inits, 0)  # never handed to SDL
        self.assertFalse(audio_player.is_empty_wav(self.wav))


if __name__ == "__main__":
    unittest.main()
