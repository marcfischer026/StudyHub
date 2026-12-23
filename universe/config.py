"""Paths and persistent app settings.

Everything UniVerse writes lives under a single data root (default
``~/.universe_data``). Override it with the ``UNIVERSE_DATA_DIR`` environment
variable, e.g. to keep a separate workspace for testing.
"""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import asdict, dataclass, field
from pathlib import Path


def data_root() -> Path:
    root = Path(os.environ.get("UNIVERSE_DATA_DIR", Path.home() / ".universe_data"))
    root.mkdir(parents=True, exist_ok=True)
    return root


def subjects_dir() -> Path:
    path = data_root() / "Subjects"
    path.mkdir(parents=True, exist_ok=True)
    return path


def professors_dir() -> Path:
    path = data_root() / "Professors"
    path.mkdir(parents=True, exist_ok=True)
    return path


def models_dir() -> Path:
    path = data_root() / "models"
    path.mkdir(parents=True, exist_ok=True)
    return path


def cache_dir(name: str) -> Path:
    """Files UniVerse can rebuild at any time, e.g. playback copies of imported audio."""
    path = data_root() / "cache" / name
    path.mkdir(parents=True, exist_ok=True)
    return path


def settings_path() -> Path:
    return data_root() / "settings.json"


# Best first. English-only (".en") models always rank after multilingual ones.
MODEL_PREFERENCE = ("large-v3-turbo", "large-v3", "large", "medium", "small", "base", "tiny")
LANGUAGES = (
    ("auto", "Automatic"),
    ("de", "Deutsch"),
    ("en", "English"),
    ("fr", "Français"),
    ("es", "Español"),
    ("it", "Italiano"),
)


def installed_models() -> list[str]:
    """Whisper model files in models_dir(), best first."""

    def rank(name: str) -> tuple:
        stem = name.removeprefix("ggml-").removesuffix(".bin")
        pref = next((i for i, p in enumerate(MODEL_PREFERENCE) if stem.startswith(p)), len(MODEL_PREFERENCE))
        return (".en" in stem, pref, "-q" in stem, stem)

    return sorted((p.name for p in models_dir().glob("ggml-*.bin")), key=rank)


def _default_whisper_binary() -> str:
    # Homebrew's `whisper-cpp` formula installs the CLI as `whisper-cli`.
    for name in ("whisper-cli", "whisper-cpp", "main"):
        found = shutil.which(name)
        if found:
            return found
    return "whisper-cli"


SORT_MODES = ("local", "mcp", "manual")


@dataclass
class Settings:
    whisper_binary: str = field(default_factory=_default_whisper_binary)
    whisper_model: str = ""  # "" = best installed model; else a file in models_dir() or an absolute path
    whisper_language: str = "auto"  # default; each subject can override it
    tutor_language: str = "auto"  # "auto" (the material's language), "de" or "en"
    focus_minutes: int = 25  # Tutor tab: learned length of a focus block before a break (services/focus_timer.py)
    camera_focus: bool = False  # opt-in: the camera spots tired eyes and drifting off while learning (services/attention.py); no image is kept
    camera_pulsed: bool = False  # the camera runs in short bursts (6 s of every 30): far less power, rougher readings
    app_watch: bool = True  # notice time in other apps (messengers, games…) during a focus block; only the app's name is read (services/app_focus.py)
    learning_apps: list = field(default_factory=list)  # apps the student marked as learning apps, beyond the built-in ones
    distracting_apps: list = field(default_factory=list)  # apps the student marked as distracting
    presence_log: bool = False  # opt-in (A1): one status per minute (at the screen, on paper, away, distracted) also while learning with Claude; no image is kept
    attention_perclos: float = 0.06  # the student's usual share of closed eyes, learned from calm focus blocks
    efficiency_mode: str = ""  # Efficiency menu: "max", "balanced" or "saver"; "" = not chosen yet (efficiency.current_profile)
    efficiency_profiles: dict = field(default_factory=dict)  # each mode's switches the student set differently from the built-in mix
    saver_below: int = 0  # Efficiency: on battery below this percent switch to Battery saver by itself; 0 = never
    saver_restore: dict = field(default_factory=dict)  # what the automatic Battery saver switched off, to bring it back
    tutor_spelling: bool = True  # Tutor tab: underline misspelled words in the answer field, suggestion on hover; never changes them (services/spelling.py)
    calculator_subjects: list = field(default_factory=list)  # Tutor tab: subjects whose answer field works out "10*5=" (services/calculator.py)
    whisper_threads: int = 8
    sample_rate: int = 16_000  # whisper.cpp expects 16 kHz mono
    input_device: str = ""  # microphone name; "" = system default
    scan_iphone: str = ""  # name of the iPhone that scans handwritten notes; "" = the only one, or ask once
    auto_transcribe: bool = True
    battery_pause_below: int = 20  # pause background AI work on battery below this percent; 0 = never
    only_when_charging: bool = False  # run background AI work only while plugged in
    local_classify: bool = True  # sort transcripts with a local LLM after transcription, if one is running
    sort_mode: str = "local"  # who filters out side talk: "local" (local AI), "mcp" (Claude through the connector), "manual"
    pdf_mode: str = "local"  # who converts PDF pages: "local" (converters on this Mac), "mcp" (Claude through the connector), "manual"
    local_ai: bool = True  # off = the local LLM (LM Studio) never sorts or re-checks by itself; sorting goes to local_ai_fallback
    local_pdf: bool = True  # off = the PDF converters (Marker, MinerU) never run by themselves; PDF pages go to local_ai_fallback
    local_ai_fallback: str = "mcp"  # where that work goes while switched off: "mcp" (Claude through the connector) or "manual"
    work_ignored: list = field(default_factory=list)  # keys of open work the student left out (see services/backlog.py work_key)
    local_llm_url: str = ""  # OpenAI-compatible base URL, e.g. http://localhost:1234/v1; "" = probe usual ports
    local_llm_model: str = ""  # "" = best installed chat model (local_llm.PREFERRED_MODELS)
    ai_recheck: bool = True  # practice: a local LLM looks again at answers the automatic check marked wrong
    local_llm_unload_after: int = 300  # seconds without AI work before the model is unloaded; 0 = keep loaded
    stop_reminder: bool = True  # ask whether to stop when a running recording has gone quiet (stop_reminder.py)
    stop_reminder_minutes: int = 10  # minutes without speech (or paused) before asking
    live_check: bool = True  # while recording, transcribe a few seconds every 30 s to show what the mic understands
    speaker_model: str = ""  # speaker-embedding .onnx in models_dir(); "" = best found (needs sherpa-onnx)
    speaker_threshold: float = 0.2  # cosine similarity above which two voices count as one (tuned for TitaNet-small)
    moodle_calendar_url: str = ""  # Moodle → Calendar → Export calendar → calendar URL; contains a personal token
    api_enabled: bool = False  # optional: run the Gemini and Claude steps through an API (see api_mode.py)
    api_url: str = ""  # OpenAI-compatible base URL
    api_key: str = ""  # UNIVERSE_API_KEY wins over this
    api_model: str = ""
    pdf_tool: str = "gemini"  # where Export PDFs is meant for (pdf_conversion.TOOLS)
    files_per_chat: dict = field(default_factory=dict)  # tool -> files per chat; missing = pdf_conversion.TOOLS default
    auto_update: bool = True  # the installed stable app updates itself at start (services/updater.py); Dev never does
    embedding_model: str = "paraphrase-multilingual-MiniLM-L12-v2"
    appearance: str = "dark"  # "dark", "light" or "system" (follow macOS); View → Appearance
    design: str = "glass"  # "glass" (New) or "heritage" (the look before glass); Dev only, View → Appearance
    window_geometry: str = ""
    layout: dict = field(default_factory=dict)  # Workbench.state(): divider positions, shown parts, inspector pane
    last_subject: str = ""
    last_lecture: str = ""
    slide_positions: dict = field(default_factory=dict)  # PDF path -> page it was left on (PdfViewer.positions)
    settings_version: int = 2

    @property
    def sort_handler(self) -> str:
        """Who filters out side talk right now: ``sort_mode``, with "local" replaced while the local AI is off."""
        return self._without_local(self.sort_mode, self.local_ai)

    @property
    def pdf_handler(self) -> str:
        """Who converts PDF pages right now: ``pdf_mode``, with "local" replaced while the converters are off."""
        return self._without_local(self.pdf_mode, self.local_pdf)

    def _without_local(self, mode: str, allowed: bool) -> str:
        if mode == "local" and not allowed:
            return self.local_ai_fallback if self.local_ai_fallback in ("mcp", "manual") else "mcp"
        return mode

    def whisper_model_path(self) -> Path:
        if not self.whisper_model:
            models = installed_models()
            return models_dir() / (models[0] if models else "ggml-large-v3-turbo-q5_0.bin")
        path = Path(self.whisper_model).expanduser()
        return path if path.is_absolute() else models_dir() / path

    def save(self) -> None:
        path = settings_path()
        path.touch(mode=0o600)
        path.chmod(0o600)  # holds an API key and the Moodle calendar token
        path.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")

    @classmethod
    def load(cls) -> "Settings":
        path = settings_path()
        if not path.exists():
            return cls()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return cls()
        known = {k: v for k, v in raw.items() if k in cls.__dataclass_fields__}
        if raw.get("settings_version", 1) < 2 and known.get("whisper_model") == "ggml-base.en.bin":
            known["whisper_model"] = ""  # v1 pinned the English-only model; let multilingual ones win
        known["settings_version"] = 2
        settings = cls(**known)
        if "local_pdf" not in raw:  # the first switch covered the converters too
            settings.local_pdf = settings.local_ai
        if "sort_mode" not in raw:  # before the modes existed: the old checkbox decides
            settings.sort_mode = "local" if settings.local_classify else "manual"
        if settings.sort_mode not in SORT_MODES:
            settings.sort_mode = "local"
        if settings.pdf_mode not in SORT_MODES:
            settings.pdf_mode = "local"
        return settings
