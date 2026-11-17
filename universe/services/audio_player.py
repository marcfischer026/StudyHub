"""Lecture audio playback via ``pygame.mixer`` with seek support.

``pygame.mixer.music.get_pos()`` only reports time since the last ``play()``,
so the player tracks the seek offset itself to expose an absolute position.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import threading
import wave
from pathlib import Path

from ..config import cache_dir
from .transcriber import convert_to_wav

os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")

PLAYABLE = {".wav", ".mp3", ".ogg", ".flac"}  # what pygame.mixer.music decodes
KEEP_COPIES = 3  # playback copies of 16 kHz WAV take ~115 MB per hour of audio

try:
    import pygame
except ImportError:
    pygame = None


class PlaybackUnavailable(RuntimeError):
    """The audio output could not be opened (device busy, switched or gone)."""


class AudioPlayer:
    """Selecting a file never touches the audio output; it is opened on the first
    ``play()``. A busy or just-switched output device (CoreAudio's ``'what'``
    error, e.g. while a Bluetooth headset is in call mode) then only fails that
    one press, and the next press retries with a fresh mixer."""

    def __init__(self):
        self.path: Path | None = None
        self.duration = 0.0
        self._source: Path | None = None  # what the mixer actually decodes
        self._loaded = False  # ``_source`` is loaded into the open mixer
        self._offset = 0.0
        self._paused_pos: float | None = None
        self._ready = False

    @staticmethod
    def available() -> bool:
        return pygame is not None

    def _open_output(self) -> None:
        if pygame is None:
            raise PlaybackUnavailable("pygame is not installed — audio playback is disabled.")
        if self._ready:
            return
        last: Exception | None = None
        for _ in range(2):  # a stale CoreAudio queue often opens fine on the second try
            try:
                pygame.mixer.init()
            except pygame.error as exc:
                last = exc
                pygame.mixer.quit()
                continue
            self._ready = True
            self._loaded = False
            return
        raise PlaybackUnavailable(
            f"The audio output could not be opened ({last}). Check the output device "
            "(headphones, Bluetooth) and press play again."
        )

    def _close_output(self) -> None:
        if self._ready:
            pygame.mixer.quit()
        self._ready = False
        self._loaded = False

    def load(self, path: Path, source: Path | None = None) -> None:
        """Select ``path``. ``source`` is what to decode (see :func:`playable_path`); without it,
        the playback copy is made here, which takes seconds for long ``.m4a`` files."""
        self.load_pending(path)
        self.set_source(source or playable_path(path))

    def load_pending(self, path: Path) -> None:
        """Select ``path`` while its playback copy is still being made elsewhere: the position
        can be set, playing waits for :meth:`set_source`."""
        if self._loaded:
            pygame.mixer.music.unload()
        self._loaded = False
        self._source = None
        self.path = path  # the lecture's file; ``source`` may be a playback copy
        self.duration = 0.0
        self._offset = 0.0
        self._paused_pos = None

    def set_source(self, source: Path) -> None:
        self._source = source
        self.duration = duration(source)

    @property
    def pending(self) -> bool:
        """A file is selected but its playback copy is not ready yet."""
        return self.path is not None and self._source is None

    @property
    def playing(self) -> bool:
        return self._loaded and pygame.mixer.music.get_busy()

    def position(self) -> float:
        if self._paused_pos is not None:
            return self._paused_pos
        if not self.playing:
            return self._offset
        return self._offset + max(0, pygame.mixer.music.get_pos()) / 1000.0

    def play(self, start: float | None = None) -> None:
        if self.path is None or self._source is None:
            return
        if start is None:
            start = self._paused_pos if self._paused_pos is not None else self._offset
        if self.duration:
            start = min(max(0.0, start), self.duration)
        try:
            start = self._start(start)
        except pygame.error:
            # The output device changed under an open mixer: reopen it once.
            self._close_output()
            try:
                start = self._start(start)
            except pygame.error as exc:
                self._close_output()
                raise PlaybackUnavailable(
                    f"The audio output could not be started ({exc}). Check the output "
                    "device (headphones, Bluetooth) and press play again."
                ) from exc
        self._offset = start
        self._paused_pos = None

    def _start(self, start: float) -> float:
        if is_empty_wav(self._source):  # SDL would only say "Bad WAV file (no DATA chunk)"
            raise PlaybackUnavailable(
                "This recording holds no audio — the microphone delivered nothing while it ran."
            )
        self._open_output()
        if not self._loaded:
            pygame.mixer.music.load(str(self._source))
            self._loaded = True
        try:
            pygame.mixer.music.play(start=start)
        except pygame.error:
            # Some codecs cannot seek; fall back to playing from the top.
            pygame.mixer.music.play()
            start = 0.0
        return start

    def pause(self) -> None:
        if self.playing:
            self._paused_pos = self.position()
            pygame.mixer.music.stop()

    def toggle(self) -> None:
        self.pause() if self.playing else self.play()

    def seek(self, seconds: float) -> None:
        if self.playing:
            self.play(seconds)
        else:
            self._paused_pos = None
            self._offset = max(0.0, seconds)

    def stop(self) -> None:
        if self._loaded:
            pygame.mixer.music.stop()
        self._offset = 0.0
        self._paused_pos = None

    def unload(self) -> None:
        self.stop()
        if self._loaded:
            pygame.mixer.music.unload()
        self._loaded = False
        self._source = None
        self.path = None
        self.duration = 0.0


def needs_playback_copy(path: Path) -> bool:
    return path.suffix.lower() not in PLAYABLE


def _copy_path(path: Path) -> Path:
    stat = path.stat()
    key = hashlib.sha1(f"{path.resolve()}|{stat.st_size}|{stat.st_mtime_ns}".encode()).hexdigest()[:16]
    return cache_dir("playback") / f"{key}.wav"


def ready_playable_path(path: Path) -> Path | None:
    """What :func:`playable_path` returns, if that needs no conversion; else None. Quick."""
    if not needs_playback_copy(path):
        return path
    try:
        copy = _copy_path(path)
    except OSError:
        return None
    if not copy.exists():
        return None
    os.utime(copy)  # mark as recently used
    return copy


def playable_path(path: Path) -> Path:
    """``path`` itself, or a cached WAV copy for formats pygame cannot decode
    (AAC ``.m4a`` from Voice Memos). The copy is made once per file version."""
    if not needs_playback_copy(path):
        return path
    copy = _copy_path(path)
    cache = copy.parent
    if copy.exists():
        os.utime(copy)  # mark as recently used
    else:
        # Per thread: the copy may be made in the background and asked for again meanwhile.
        partial = copy.with_name(f"{copy.stem}.{threading.get_ident()}.part.wav")  # ffmpeg goes by the suffix
        try:
            convert_to_wav(path, partial)
            partial.replace(copy)
        finally:
            partial.unlink(missing_ok=True)
        copies = []
        for done in cache.glob("*.wav"):
            if not done.name.endswith(".part.wav"):  # another one still being written
                try:
                    copies.append((done.stat().st_mtime, done))
                except OSError:
                    pass
        for _mtime, old in sorted(copies, reverse=True)[KEEP_COPIES:]:
            old.unlink(missing_ok=True)
    return copy


def is_empty_wav(path: Path) -> bool:
    """A WAV with a header but no audio frames, e.g. from a microphone that never delivered."""
    if path.suffix.lower() != ".wav":
        return False
    try:
        with wave.open(str(path), "rb") as wav:
            return wav.getnframes() == 0
    except (wave.Error, OSError, EOFError):
        return False


_durations: dict[tuple[str, int, int], float] = {}


def duration(path: Path) -> float:
    """Length in seconds, 0.0 if unknown. Non-WAV files are measured once per file version."""
    if path.suffix.lower() == ".wav":
        try:
            with wave.open(str(path), "rb") as wav:
                return wav.getnframes() / float(wav.getframerate())
        except (wave.Error, OSError, EOFError):
            pass
    try:
        stat = path.stat()
    except OSError:
        return 0.0
    key = (str(path), stat.st_size, stat.st_mtime_ns)
    if key not in _durations:
        _durations[key] = _measure(path)
    return _durations[key]


def _measure(path: Path) -> float:
    if shutil.which("afinfo"):  # macOS: reads the header, ~50 ms even for hours of AAC
        result = subprocess.run(["afinfo", str(path)], capture_output=True, text=True)
        match = re.search(r"estimated duration: ([\d.]+) sec", result.stdout)
        if match:
            return float(match.group(1))
    if pygame is not None and pygame.mixer.get_init():
        try:
            return pygame.mixer.Sound(str(path)).get_length()
        except pygame.error:
            pass
    return 0.0
