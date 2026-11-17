"""Microphone recording with ``sounddevice`` straight to a 16 kHz mono WAV.

16 kHz / mono / int16 is exactly what whisper.cpp wants, so recordings can be
transcribed without any conversion step.
"""

from __future__ import annotations

import threading
import time
import wave
from pathlib import Path

import numpy as np

try:
    import sounddevice as sd
except (ImportError, OSError):  # OSError: PortAudio library missing
    sd = None


STALL_AFTER_S = 3.0  # no audio block for this long: the input device stopped delivering


class RecorderUnavailable(RuntimeError):
    pass


class AudioRecorder:
    def __init__(self, sample_rate: int = 16_000, channels: int = 1):
        self.sample_rate = sample_rate
        self.channels = channels
        self._stream = None
        self._wav: wave.Wave_write | None = None
        self._lock = threading.Lock()
        self._started_at = 0.0
        self._paused_total = 0.0
        self._paused_at: float | None = None
        self.level = 0.0  # last RMS level, 0..1, for a VU meter
        self.peak_level = 0.0  # loudest level this recording; stays ~0 if the mic is blocked
        self._peak_sample = 0  # largest absolute int16 sample, for normalising on stop
        self.path: Path | None = None
        self.monitor = None  # optional live_check.LiveMonitor fed with every block
        self._stopping = False  # tells the callback to end the stream from the audio side
        self._closing: threading.Thread | None = None  # stream shutdown of the previous recording
        self._reopening: threading.Thread | None = None  # see reopen()
        self._device_name = ""
        self._generation = 0  # bumped per opened stream; an abandoned stream's late blocks are dropped
        self._last_block = 0.0  # monotonic time the last audio block arrived
        self.frames_written = 0

    @staticmethod
    def available() -> bool:
        return sd is not None

    def input_devices(self, refresh: bool = False) -> list[str]:
        """Names of available microphones. ``refresh`` re-scans hardware, so
        AirPods / iPhone (Continuity) mics that came or went show up correctly."""
        if sd is None:
            return []
        if refresh and not self.recording:
            sd._terminate()
            sd._initialize()
        return [d["name"] for d in sd.query_devices() if d["max_input_channels"] > 0]

    @staticmethod
    def default_input_name() -> str:
        if sd is None:
            return ""
        try:
            return sd.query_devices(kind="input")["name"]
        except Exception:  # no input device at all
            return ""

    @staticmethod
    def _device_index(name: str) -> int | None:
        """Device indices shift when hardware changes, so devices are stored by name."""
        if not name:
            return None
        for index, device in enumerate(sd.query_devices()):
            if device["name"] == name and device["max_input_channels"] > 0:
                return index
        return None

    @property
    def recording(self) -> bool:
        return self._stream is not None

    @property
    def paused(self) -> bool:
        return self._paused_at is not None

    def elapsed(self) -> float:
        if not self.recording:
            return 0.0
        now = self._paused_at or time.monotonic()
        return now - self._started_at - self._paused_total

    def start(self, path: Path, device_name: str = "") -> None:
        """Record to ``path``; an unknown or empty ``device_name`` means the system default."""
        if sd is None:
            raise RecorderUnavailable("sounddevice/PortAudio is not available.")
        if self.recording:
            raise RuntimeError("Already recording.")
        if self._closing is not None:
            self._closing.join(timeout=3)  # PortAudio calls must not overlap
        self._stopping = False
        self._device_name = device_name
        path.parent.mkdir(parents=True, exist_ok=True)
        wav = wave.open(str(path), "wb")
        wav.setnchannels(self.channels)
        wav.setsampwidth(2)
        wav.setframerate(self.sample_rate)
        self._wav, self.path = wav, path
        self._paused_total, self._paused_at = 0.0, None
        self.peak_level = 0.0
        self._peak_sample = 0
        self.frames_written = 0
        try:
            self._stream = self._open_stream()
        except Exception:
            self._stream = None
            wav.close()
            path.unlink(missing_ok=True)
            raise
        self._started_at = self._last_block = time.monotonic()

    def _open_stream(self):
        """A started input stream whose blocks reach :meth:`_callback` until a newer one is opened."""
        self._generation += 1
        generation = self._generation

        def callback(indata, frames, time_info, status):
            if generation != self._generation:
                raise sd.CallbackStop
            self._callback(indata, frames, time_info, status)

        stream = sd.InputStream(
            samplerate=self.sample_rate,
            channels=self.channels,
            dtype="int16",
            device=self._device_index(self._device_name),
            callback=callback,
        )
        stream.start()
        return stream

    def stalled(self, after: float = STALL_AFTER_S) -> bool:
        """Recording, but no audio block has arrived for ``after`` seconds: the device went
        quiet at the driver level (not merely a silent room), so nothing reaches the file."""
        if not self.recording or (self._reopening is not None and self._reopening.is_alive()):
            return False
        return time.monotonic() - self._last_block > after

    def reopen(self) -> None:
        """Replace a stalled stream with a fresh one, in the background so the UI never waits on
        CoreAudio. Keeps writing to the same file; the recording's clock is not touched."""
        if not self.recording or (self._reopening is not None and self._reopening.is_alive()):
            return
        self._last_block = time.monotonic()  # give the new stream time before calling it stalled
        self._reopening = threading.Thread(target=self._reopen, args=(self._stream,), name="audio-stream-reopen", daemon=True)
        self._reopening.start()

    def _reopen(self, old) -> None:
        self._generation += 1  # the old stream's callback stops writing, should it wake up again
        closing = threading.Thread(target=_shutdown, args=(old,), daemon=True)
        closing.start()
        closing.join(2.0)
        if not closing.is_alive():
            try:  # nothing open any more: re-scan, so a mic that vanished is no longer the default
                sd._terminate()
                sd._initialize()
            except Exception:
                pass
        try:
            new = self._open_stream()
        except Exception:
            return  # still stalled: the next check reports it
        with self._lock:
            if self._stream is old and not self._stopping:
                self._stream = new
                self._last_block = time.monotonic()
                return
        _shutdown(new)  # stopped meanwhile

    def _callback(self, indata, frames, time_info, status) -> None:
        self._last_block = time.monotonic()
        if self._stopping:
            raise sd.CallbackStop
        if self._paused_at is not None:
            self.level = 0.0
            return
        samples = indata.astype(np.float32) / 32768.0
        rms = float(np.sqrt(np.mean(samples**2)))
        # Meter in dB (-60 dBFS → 0, 0 dBFS → 1): normal speech sits mid-scale instead of near zero.
        self.level = float(max(0.0, min(1.0, (20 * np.log10(rms + 1e-9) + 60) / 60)))
        self.peak_level = max(self.peak_level, self.level)
        self._peak_sample = max(self._peak_sample, int(np.abs(indata.astype(np.int32)).max(initial=0)))
        with self._lock:
            if self._wav is not None:
                self._wav.writeframes(indata.tobytes())
                self.frames_written += len(indata)
        if self.monitor is not None:
            self.monitor.feed(indata)

    def pause(self) -> None:
        if self.recording and self._paused_at is None:
            self._paused_at = time.monotonic()

    def resume(self) -> None:
        if self._paused_at is not None:
            self._paused_total += time.monotonic() - self._paused_at
            self._paused_at = None

    def stop(self) -> Path | None:
        """Finish the recording. Never blocks the caller for long: on macOS,
        ``stream.stop()`` can hang inside CoreAudio while the callback is busy
        (it froze the app), so the callback ends the stream itself, the file is
        finalised here, and the stream is shut down on a background thread."""
        if self._stream is None:
            return None
        self._stopping = True
        if self._reopening is not None:
            self._reopening.join(3.0)
        with self._lock:
            stream, self._stream = self._stream, None
        deadline = time.monotonic() + 1.0
        while stream.active and time.monotonic() < deadline:
            time.sleep(0.01)
        self._closing = threading.Thread(target=_shutdown, args=(stream,), name="audio-stream-close", daemon=True)
        self._closing.start()
        with self._lock:
            if self._wav is not None:
                self._wav.close()
                self._wav = None
        self.level = 0.0
        self._paused_at = None
        if self.path is not None:
            normalize_wav(self.path, self._peak_sample)
        return self.path


    def wait_closed(self, timeout: float = 2.0) -> None:
        """Let the background stream shutdown finish, e.g. before the app quits."""
        if self._closing is not None:
            self._closing.join(timeout)


def _shutdown(stream) -> None:
    try:
        stream.stop()
        stream.close()
    except Exception:  # device already gone: nothing left to release
        pass


TARGET_PEAK = int(32767 * 0.89)  # -1 dBFS
MAX_GAIN = 8.0  # +18 dB; more would mostly amplify room noise


def normalize_wav(path: Path, peak: int, chunk_frames: int = 16_000 * 30) -> float:
    """Raise a quiet 16-bit WAV so its loudest sample sits at -1 dBFS.

    Quiet laptop-mic recordings are hard to listen to; whisper copes either way.
    Works in chunks so hour-long lectures do not need to fit in memory.
    Returns the gain applied (1.0 = unchanged).
    """
    if peak <= 0:
        return 1.0
    gain = min(MAX_GAIN, TARGET_PEAK / peak)
    if gain < 1.1:  # already loud enough
        return 1.0
    tmp = path.with_suffix(".normalizing.wav")
    with wave.open(str(path), "rb") as src, wave.open(str(tmp), "wb") as dst:
        dst.setparams(src.getparams())
        while True:
            frames = src.readframes(chunk_frames)
            if not frames:
                break
            data = np.frombuffer(frames, dtype=np.int16).astype(np.float32) * gain
            dst.writeframes(np.clip(data, -32768, 32767).astype(np.int16).tobytes())
    tmp.replace(path)
    return gain
