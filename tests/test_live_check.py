"""Tests for the live recording check: clarity verdicts, neighbours, whisper checks, battery."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("UNIVERSE_DATA_DIR", tempfile.mkdtemp())
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from universe.config import Settings  # noqa: E402
from universe.services import live_check as lc  # noqa: E402
from universe.services.audio_recorder import AudioRecorder  # noqa: E402

RATE = lc.RATE
FLOOR = 0.001  # room background


def speech(seconds: float, amplitude: float, seed: int = 0) -> np.ndarray:
    """Background noise with "syllables": 0.3 s bursts of noise, 0.2 s gaps."""
    rng = np.random.default_rng(seed)
    n = int(seconds * RATE)
    signal = rng.normal(0, FLOOR, n)
    on = (np.arange(n) % int(0.5 * RATE)) < int(0.3 * RATE)
    signal[on] += rng.normal(0, amplitude, on.sum())
    return signal.astype(np.float32)


def fake_embedder(window: np.ndarray) -> np.ndarray:
    """"Voice" = loudness: loud windows are a neighbour, the rest the lecturer."""
    loud = float(np.sqrt(np.mean(window**2))) > 0.02
    return np.array([1.0, 0.0] if loud else [0.0, 1.0])


def monitor(**kwargs) -> lc.LiveMonitor:
    kwargs.setdefault("embedder", fake_embedder)
    kwargs.setdefault("on_battery_saver", lambda: False)
    return lc.LiveMonitor(Settings(live_check=False), **kwargs)


def play(m: lc.LiveMonitor, audio: np.ndarray, block: int = 1600) -> list[str]:
    states = []
    for i in range(0, len(audio), block):
        m.feed((audio[i : i + block] * 32767).astype(np.int16).reshape(-1, 1))
        if m.step():
            states.append(m.status.state)
    return states


class ClarityTests(unittest.TestCase):
    def test_loud_lecturer_is_clear(self):
        m = monitor()
        play(m, speech(30, 0.01))
        self.assertEqual(m.status.state, "clear")
        self.assertAlmostEqual(m.status.snr_db, 20, delta=4)
        self.assertTrue(m.status.voices)

    def test_quiet_lecturer_asks_to_speak_up(self):
        m = monitor()
        play(m, speech(30, 0.0022))
        self.assertEqual(m.status.state, "quiet")
        self.assertIn("speak up", m.status.message)

    def test_noise_only_is_silence(self):
        m = monitor()
        play(m, np.random.default_rng(1).normal(0, FLOOR, 20 * RATE).astype(np.float32))
        self.assertEqual(m.status.state, "silence")

    def test_without_speaker_model_measures_all_speech(self):
        m = monitor(embedder=None)
        play(m, speech(20, 0.01))
        self.assertEqual(m.status.state, "clear")
        self.assertEqual(m.status.message, "Speech clear")
        self.assertFalse(m.status.voices)

    def test_louder_neighbours_are_reported(self):
        m = monitor()
        states = play(m, np.concatenate([speech(25, 0.006), speech(8, 0.06, seed=2)]))
        lecturer = m.lecturer()
        self.assertEqual(lecturer, 0)  # the quiet voice talked most
        self.assertGreater(m._voices[lecturer].seconds, m._voices[1].seconds)
        self.assertIn("neighbours", states)

    def test_single_odd_second_does_not_flicker(self):
        m = monitor()
        play(m, speech(20, 0.01))
        m.status = lc.LiveStatus(**{**m.status.__dict__})
        m._pending = ("clear", 5)
        with mock.patch.object(lc, "verdict", return_value=("quiet", "too quiet")):
            play(m, speech(1, 0.01))
            self.assertEqual(m.status.state, "clear")
            play(m, speech(2, 0.01))
            self.assertEqual(m.status.state, "quiet")

    def test_speech_band_ignores_rumble(self):
        t = np.arange(RATE) / RATE
        hum = 0.1 * np.sin(2 * np.pi * 50 * t)
        voice = 0.1 * np.sin(2 * np.pi * 1000 * t)
        self.assertLess(lc.frame_levels(hum).mean(), lc.frame_levels(voice).mean() - 30)
        self.assertAlmostEqual(lc.frame_levels(voice).mean(), lc.frame_levels(voice, band=False).mean(), delta=1)


class WhisperCheckTests(unittest.TestCase):
    def test_checks_last_seconds_then_waits(self):
        calls = []

        def transcribe(samples):
            calls.append(len(samples) / RATE)
            return lc.Heard(at=0, text="Die Ableitung von f")

        m = monitor(transcribe=transcribe)
        play(m, speech(40, 0.01))
        m._check_thread.join(5)
        self.assertEqual(calls, [lc.LIVE_CHECK_SECONDS])
        self.assertEqual(m.status.heard.text, "Die Ableitung von f")
        self.assertEqual(m.status.heard.state, "clear")
        self.assertEqual(m.check_interval(), lc.LIVE_CHECK_RELAXED)  # all fine → check rarely

    def test_checks_sooner_when_sound_is_doubtful(self):
        m = monitor(transcribe=lambda s: lc.Heard(0, "…"))
        play(m, speech(30, 0.0022))
        self.assertEqual(m.check_interval(), lc.LIVE_CHECK_SOON)

    def test_battery_saver_skips_whisper(self):
        calls = []
        m = monitor(transcribe=lambda s: calls.append(1), on_battery_saver=lambda: True)
        play(m, speech(40, 0.01))
        self.assertEqual(calls, [])

    def test_battery_rules_follow_settings(self):
        with mock.patch("universe.services.system_monitor.SystemMonitor.battery", return_value=(15, False)):
            self.assertTrue(lc.battery_saver(Settings(battery_pause_below=20)))
            self.assertFalse(lc.battery_saver(Settings(battery_pause_below=0)))
        with mock.patch("universe.services.system_monitor.SystemMonitor.battery", return_value=(90, False)):
            self.assertTrue(lc.battery_saver(Settings(only_when_charging=True)))
        with mock.patch("universe.services.system_monitor.SystemMonitor.battery", return_value=(15, True)):
            self.assertFalse(lc.battery_saver(Settings(battery_pause_below=20)))

    def test_heard_text_from_whisper_json(self):
        raw = {"transcription": [{"text": " Hallo "}, {"text": ""}, {"text": "zusammen."}]}
        self.assertEqual(lc.heard_text(raw), "Hallo zusammen.")

    def test_no_whisper_setup_means_no_check(self):
        with mock.patch("universe.services.transcriber.check_setup", return_value=["missing"]):
            self.assertIsNone(lc.whisper_check(np.zeros(RATE, np.float32), Settings()))


class RecorderTests(unittest.TestCase):
    def test_recorder_feeds_the_monitor_unless_paused(self):
        recorder = AudioRecorder()
        fed = []
        recorder.monitor = mock.Mock(feed=fed.append)
        block = np.full((160, 1), 1000, dtype=np.int16)
        recorder._callback(block, 160, None, None)
        self.assertEqual(len(fed), 1)
        recorder._paused_at = 1.0
        recorder._callback(block, 160, None, None)
        self.assertEqual(len(fed), 1)


class RecorderStopTests(unittest.TestCase):
    """stream.stop() once hung inside CoreAudio and froze the app on Stop."""

    def test_stop_returns_and_saves_even_if_the_stream_hangs(self):
        import threading
        import time
        import wave

        from universe.services import audio_recorder

        path = Path(tempfile.mkdtemp()) / "rec.wav"
        recorder = AudioRecorder()
        wav = wave.open(str(path), "wb")
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(RATE)
        recorder._wav, recorder.path = wav, path
        block = np.full((RATE, 1), 2000, dtype=np.int16)
        recorder._callback(block, RATE, None, None)
        released = threading.Event()

        class HangingStream:
            active = True

            def stop(self):
                released.wait(10)  # CoreAudio never returns

            def close(self):
                pass

        recorder._stream = HangingStream()
        started = time.monotonic()
        self.assertEqual(recorder.stop(), path)
        self.assertLess(time.monotonic() - started, 2.5)
        self.assertFalse(recorder.recording)
        with wave.open(str(path), "rb") as saved:
            self.assertEqual(saved.getnframes(), RATE)
            peak = np.abs(np.frombuffer(saved.readframes(RATE), "<i2").astype(int)).max()
        self.assertGreater(peak, 2000 * 4)  # normalised: the file was finished, not left half-written
        with self.assertRaises(audio_recorder.sd.CallbackStop):
            recorder._callback(block, RATE, None, None)  # the callback ends the stream itself
        released.set()


class RecorderStallTests(unittest.TestCase):
    """A mic that stopped delivering blocks left 44-byte WAVs with no audio in them."""

    def setUp(self):
        from universe.services import audio_recorder

        self.mod = audio_recorder
        if audio_recorder.sd is None:
            self.skipTest("sounddevice not installed")
        self.streams = []
        test = self

        class FakeStream:
            active = True

            def __init__(self, callback, **_):
                self.callback = callback
                self.closed = False
                test.streams.append(self)

            def start(self):
                pass

            def stop(self):
                pass

            def close(self):
                self.closed = True

        for name, value in (
            ("InputStream", FakeStream),
            ("_terminate", lambda: None),
            ("_initialize", lambda: None),
            ("query_devices", lambda *a, **k: []),
        ):
            patcher = mock.patch.object(audio_recorder.sd, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.path = Path(tempfile.mkdtemp()) / "rec.wav"

    def test_stalled_stream_is_reopened_and_keeps_writing_the_same_file(self):
        import time
        import wave

        recorder = AudioRecorder()
        recorder.start(self.path)
        block = np.full((RATE // 10, 1), 3000, dtype=np.int16)
        self.assertFalse(recorder.stalled())
        recorder._last_block -= 10  # no block for 10 s
        self.assertTrue(recorder.stalled())
        old = self.streams[0]
        recorder.reopen()
        recorder._reopening.join(5)
        self.assertEqual(len(self.streams), 2)
        self.assertIs(recorder._stream, self.streams[1])
        self.assertFalse(recorder.stalled())
        with self.assertRaises(self.mod.sd.CallbackStop):
            old.callback(block, len(block), None, None)  # the abandoned stream wakes up: dropped
        self.streams[1].callback(block, len(block), None, None)
        self.assertEqual(recorder.frames_written, len(block))
        recorder.stop()
        time.sleep(0.05)
        with wave.open(str(self.path), "rb") as saved:
            self.assertEqual(saved.getnframes(), len(block))

    def test_nothing_delivered_means_zero_frames(self):
        recorder = AudioRecorder()
        recorder.start(self.path)
        recorder.stop()
        self.assertEqual(recorder.frames_written, 0)


class ToolbarTextTests(unittest.TestCase):
    def test_summary_and_details(self):
        from universe.ui.audio import live_details, live_summary

        heard = lc.Heard(at=50, text="Die Ableitung", state="clear")
        status = lc.LiveStatus("quiet", "Lecturer too quiet — ask to speak up", -60, -52, 8, None, True, heard, [heard])
        self.assertEqual(live_summary(status, 60), "Lecturer too quiet — ask to speak up")
        details = live_details(status, 60)
        self.assertIn("8 dB above the room background", details)
        self.assertIn("Heard 10 s ago: “Die Ableitung”", details)
        self.assertNotIn("Heard", live_details(status, 500))  # stale check not shown


if __name__ == "__main__":
    unittest.main()
