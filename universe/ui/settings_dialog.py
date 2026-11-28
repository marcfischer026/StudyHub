"""Settings dialog (⌘,): everything in settings.json a user may want to change."""

from __future__ import annotations

import dataclasses
import subprocess

from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from .. import __version__
from ..config import LANGUAGES, Settings, data_root, installed_models
from ..services import api_mode, lmstudio, local_llm, moodle_ical, updater
from ..services.audio_recorder import AudioRecorder
from . import workers
from .segmented import SegmentedTabs
from .workers import Worker


def find_models(settings: Settings) -> tuple[str, list[str]]:
    """(base url, chat model ids) of the local AI server ``settings`` points at."""
    url, model = local_llm.find_server(dataclasses.replace(settings, local_llm_model=""))
    return url, local_llm.rank_models(lmstudio.chat_models(lmstudio.server_root(url)) or [model])


def version_line() -> str:
    """E.g. "0.1.0 · stable (updates itself)"."""
    stable = updater.channel() == "stable"
    return f"{__version__} · {'stable' if stable else 'development (your working copy)'}"


def _form(*rows) -> QWidget:
    page = QWidget()
    form = QFormLayout(page)
    form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)  # macOS default keeps fields narrow
    for label, widget in rows:
        if label is None:
            form.addRow(widget)
        else:
            form.addRow(label, widget)
    return page


def _hint(text: str) -> QLabel:
    label = QLabel(text, wordWrap=True)
    label.setObjectName("muted")
    return label


class SettingsDialog(QDialog):
    """Edits ``settings`` in place and saves it when the user presses OK."""

    def __init__(self, settings: Settings, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Settings")
        self.setMinimumWidth(560)
        self.settings = settings
        self._worker: Worker | None = None
        self._moodle_worker: Worker | None = None
        self._api_worker: Worker | None = None

        tabs = QTabWidget()
        tabs.addTab(self._transcription_tab(), "Transcription")
        tabs.addTab(self._recording_tab(), "Recording")
        tabs.addTab(self._automation_tab(), "Automation")
        tabs.addTab(self._local_ai_tab(), "Local AI")
        tabs.addTab(self._tutor_tab(), "Tutor")
        tabs.addTab(self._api_tab(), "API")
        tabs.addTab(self._moodle_tab(), "Moodle")
        tabs.addTab(self._power_tab(), "Battery")
        tabs.addTab(self._general_tab(), "General")

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addWidget(SegmentedTabs(tabs))
        layout.addWidget(tabs)
        layout.addWidget(buttons)

    # --- tabs ---------------------------------------------------------------

    def _transcription_tab(self) -> QWidget:
        s = self.settings
        self.whisper_binary = QLineEdit(s.whisper_binary)
        browse = QPushButton("Choose…", autoDefault=False)
        browse.clicked.connect(self._choose_binary)
        binary_row = QHBoxLayout()
        binary_row.addWidget(self.whisper_binary, 1)
        binary_row.addWidget(browse)
        binary = QWidget()
        binary.setLayout(binary_row)
        binary_row.setContentsMargins(0, 0, 0, 0)

        self.whisper_model = QComboBox()
        self.whisper_model.addItem(f"Automatic — best installed ({Settings().whisper_model_path().name})", "")
        for name in installed_models():
            self.whisper_model.addItem(name, name)
        if s.whisper_model and self.whisper_model.findData(s.whisper_model) < 0:
            self.whisper_model.addItem(s.whisper_model, s.whisper_model)  # absolute path or missing file
        self.whisper_model.setCurrentIndex(max(0, self.whisper_model.findData(s.whisper_model)))

        self.whisper_language = QComboBox()
        for code, label in LANGUAGES:
            self.whisper_language.addItem(label, code)
        self.whisper_language.setCurrentIndex(max(0, self.whisper_language.findData(s.whisper_language)))

        self.whisper_threads = QSpinBox(minimum=1, maximum=32, value=s.whisper_threads)
        return _form(
            ("whisper.cpp CLI", binary),
            ("Model", self.whisper_model),
            ("Default language", self.whisper_language),
            (None, _hint("Each subject can override the language in the Recordings panel.")),
            ("CPU threads", self.whisper_threads),
            (None, _hint("Whether it starts by itself is set under Automation.")),
        )

    def _recording_tab(self) -> QWidget:
        self.input_device = QComboBox()
        self.input_device.addItem(f"System default ({AudioRecorder.default_input_name() or 'none'})", "")
        for name in AudioRecorder().input_devices():  # no rescan: it would cut off a running recording
            self.input_device.addItem(name, name)
        current = self.settings.input_device
        if current and self.input_device.findData(current) < 0:
            self.input_device.addItem(f"{current} (not connected)", current)
        self.input_device.setCurrentIndex(max(0, self.input_device.findData(current)))
        self.stop_reminder = QCheckBox("Remind me to stop a recording that has gone quiet")
        self.stop_reminder.setChecked(self.settings.stop_reminder)
        self.stop_reminder_minutes = QSpinBox(minimum=2, maximum=120, suffix=" min")
        self.stop_reminder_minutes.setValue(self.settings.stop_reminder_minutes)
        self.stop_reminder_minutes.setEnabled(self.settings.stop_reminder)
        self.stop_reminder.toggled.connect(self.stop_reminder_minutes.setEnabled)
        return _form(
            ("Microphone", self.input_device),
            (None, self.stop_reminder),
            ("Ask after", self.stop_reminder_minutes),
            (
                None,
                _hint(
                    "When no speech has been heard for this long (or the recording has been paused that long), "
                    "UniVerse asks whether to stop. It never stops a recording by itself."
                ),
            ),
            (None, _hint("Recordings are 16 kHz mono WAV, the format whisper.cpp expects.")),
        )

    def _automation_tab(self) -> QWidget:
        """Who does each kind of work: this Mac, Claude through the MCP connector, or you by hand."""
        s = self.settings
        self.local_ai = QCheckBox("Local AI on this Mac sorts chatter and re-checks answers (LM Studio)")
        self.local_ai.setChecked(s.local_ai)
        self.local_pdf = QCheckBox("Converters on this Mac turn PDFs into Markdown (Marker, MinerU)")
        self.local_pdf.setChecked(s.local_pdf)
        self.fallback = QComboBox()
        self.fallback.addItem("Claude through MCP", "mcp")
        self.fallback.addItem("Manually", "manual")
        self.fallback.setCurrentIndex(max(0, self.fallback.findData(s.local_ai_fallback)))

        def enable_fallback(_=None):
            self.fallback.setEnabled(not (self.local_ai.isChecked() and self.local_pdf.isChecked()))

        self.local_ai.toggled.connect(enable_fallback)
        self.local_pdf.toggled.connect(enable_fallback)
        enable_fallback()
        self.transcribe_mode = QComboBox()
        self.transcribe_mode.addItem("Automatically on this Mac (whisper.cpp)", True)
        self.transcribe_mode.addItem("Manually (Transcribe button, or the work overview)", False)
        self.transcribe_mode.setCurrentIndex(0 if s.auto_transcribe else 1)

        self.sort_mode = QComboBox()
        self.sort_mode.addItem("Local AI, automatically (LM Studio)", "local")
        self.sort_mode.addItem("Claude through MCP (it sorts when you ask it to)", "mcp")
        self.sort_mode.addItem("Manually (Transcript panel, right-click)", "manual")
        self.sort_mode.setCurrentIndex(max(0, self.sort_mode.findData(s.sort_mode)))

        self.pdf_mode = QComboBox()
        self.pdf_mode.addItem("Converters on this Mac, automatically", "local")
        self.pdf_mode.addItem("Claude through MCP (every missing page)", "mcp")
        self.pdf_mode.addItem("Manually (Claude tab → Convert now)", "manual")
        self.pdf_mode.setCurrentIndex(max(0, self.pdf_mode.findData(s.pdf_mode)))
        return _form(
            (None, self.local_ai),
            (None, self.local_pdf),
            ("What is switched off goes to", self.fallback),
            (None, _hint("Switched off, it never runs by itself, not even from Tools → Transcribe and Sort Everything Open; "
                         "work already waiting for it is stopped.")),
            ("Transcribing", self.transcribe_mode),
            ("Filtering out chatter", self.sort_mode),
            ("PDF pages → Markdown", self.pdf_mode),
            (
                None,
                _hint(
                    "“Claude through MCP”: the app leaves this work to Claude. In Claude with the UniVerse connector, "
                    "next_step then lists it (segments_to_sort / submit_sorted for chatter, pages_to_convert for PDFs). "
                    "“Manually”: nothing runs by itself; use the work overview (Tools → Work Overview) or the panels. "
                    "Lines you sorted by hand are never changed by any of them."
                ),
            ),
            (None, _hint("The work overview shows everything still open and lets you run, leave out or cancel each item.")),
        )

    def _local_ai_tab(self) -> QWidget:
        s = self.settings
        self.ai_recheck = QCheckBox("Practice: let the local AI re-check answers marked wrong")
        self.ai_recheck.setChecked(s.ai_recheck)
        self.local_llm_url = QLineEdit(s.local_llm_url, placeholderText="Automatic — try ports 1234, 8080, 11434")
        self.local_llm_model = QComboBox(editable=True)
        self.local_llm_model.addItem("Automatic — best installed", "")
        if s.local_llm_model:
            self.local_llm_model.addItem(s.local_llm_model, s.local_llm_model)
        self.local_llm_model.setCurrentIndex(self.local_llm_model.findData(s.local_llm_model))

        self.test_btn = QPushButton("Test connection", autoDefault=False)
        self.test_btn.clicked.connect(self._test_connection)
        self.test_result = _hint("")
        test_row = QHBoxLayout()
        test_row.setContentsMargins(0, 0, 0, 0)
        test_row.addWidget(self.test_btn)
        test_row.addWidget(self.test_result, 1)
        test = QWidget()
        test.setLayout(test_row)

        self.unload_after = QSpinBox(minimum=0, maximum=120, suffix=" min", specialValueText="Never")
        self.unload_after.setValue(s.local_llm_unload_after // 60)
        return _form(
            (None, self.ai_recheck),
            ("Server URL", self.local_llm_url),
            ("Model", self.local_llm_model),
            (None, test),
            ("Unload model after", self.unload_after),
            (None, _hint("Minutes without AI work before UniVerse unloads the model it used.")),
        )

    def _tutor_tab(self) -> QWidget:
        self.tutor_spelling = QCheckBox("Fix spelling as I type my answer (capitals and typos)")
        self.tutor_spelling.setChecked(self.settings.tutor_spelling)
        return _form(
            (None, self.tutor_spelling),
            (
                None,
                _hint(
                    "When a word is finished it gets its capital (German nouns, the start of a sentence) and an obvious "
                    "typo is fixed. ⌘Z takes a fix back. Formulas and single letters stay as typed."
                ),
            ),
            (None, _hint("The calculator (type 10*5= and the result appears) is switched on per subject, next to Send in the Tutor tab.")),
        )

    def _api_tab(self) -> QWidget:
        s = self.settings
        self.api_enabled = QCheckBox("Offer the Gemini and Claude steps through an API")
        self.api_enabled.setChecked(s.api_enabled)
        self.api_preset = QComboBox()
        self.api_preset.addItem("Custom", None)
        for name, url, model in api_mode.PRESETS:
            self.api_preset.addItem(name, (url, model))
        self.api_preset.setCurrentIndex(max(0, next((i for i in range(1, self.api_preset.count()) if self.api_preset.itemData(i)[0] == s.api_url), 0)))
        self.api_preset.activated.connect(self._api_preset_chosen)
        self.api_url = QLineEdit(s.api_url, placeholderText="https://…/v1")
        self.api_key = QLineEdit(s.api_key, echoMode=QLineEdit.EchoMode.Password)
        self.api_model = QComboBox(editable=True)
        self.api_model.setCurrentText(s.api_model)

        self.api_test_btn = QPushButton("Test connection", autoDefault=False)
        self.api_test_btn.clicked.connect(self._test_api)
        self.api_result = _hint("")
        test_row = QHBoxLayout()
        test_row.setContentsMargins(0, 0, 0, 0)
        test_row.addWidget(self.api_test_btn)
        test_row.addWidget(self.api_result, 1)
        test = QWidget()
        test.setLayout(test_row)
        return _form(
            (None, self.api_enabled),
            ("Provider", self.api_preset),
            ("Base URL", self.api_url),
            ("API key", self.api_key),
            ("Model", self.api_model),
            (None, test),
            (
                None,
                _hint(
                    "Any OpenAI-compatible API. Each run asks first: it sends the subject's material and costs money. "
                    f"The key is kept in settings.json, or set {api_mode.KEY_VARIABLE}."
                ),
            ),
        )

    def _moodle_tab(self) -> QWidget:
        self.moodle_url = QLineEdit(
            self.settings.moodle_calendar_url,
            placeholderText="https://elearning.dhbw-stuttgart.de/moodle/calendar/export_execute.php?…",
        )
        self.moodle_test_btn = QPushButton("Test calendar", autoDefault=False)
        self.moodle_test_btn.clicked.connect(self._test_moodle)
        self.moodle_result = _hint("")
        test_row = QHBoxLayout()
        test_row.setContentsMargins(0, 0, 0, 0)
        test_row.addWidget(self.moodle_test_btn)
        test_row.addWidget(self.moodle_result, 1)
        test = QWidget()
        test.setLayout(test_row)
        return _form(
            ("Calendar URL", self.moodle_url),
            (None, test),
            (
                None,
                _hint(
                    "In Moodle: Calendar → Export calendar → All courses, Recent and next 60 days → "
                    "Get calendar URL. Deadlines then show on the start page and on each subject. "
                    "The URL works like a password for your calendar — don't share it."
                ),
            ),
        )

    def _power_tab(self) -> QWidget:
        self.battery_pause_below = QSpinBox(minimum=0, maximum=95, singleStep=5, suffix=" %", specialValueText="Never")
        self.battery_pause_below.setValue(self.settings.battery_pause_below)
        self.only_when_charging = QCheckBox("Only run background AI work while charging")
        self.only_when_charging.setChecked(self.settings.only_when_charging)
        return _form(
            ("Pause on battery below", self.battery_pause_below),
            (None, self.only_when_charging),
            (None, _hint("Applies to transcription and sorting; recording always works.")),
        )

    def _general_tab(self) -> QWidget:
        self.embedding_model = QLineEdit(self.settings.embedding_model)
        self.auto_update = QCheckBox("Install updates by itself")
        self.auto_update.setChecked(self.settings.auto_update)
        self.auto_update.setEnabled(updater.channel() == "stable")
        reveal = QPushButton("Show in Finder", autoDefault=False)
        reveal.clicked.connect(lambda: subprocess.run(["open", str(data_root())]))
        folder_row = QHBoxLayout()
        folder_row.setContentsMargins(0, 0, 0, 0)
        folder_row.addWidget(QLabel(str(data_root())), 1)
        folder_row.addWidget(reveal)
        folder = QWidget()
        folder.setLayout(folder_row)
        return _form(
            ("Version", QLabel(version_line())),
            (None, self.auto_update),
            (
                None,
                _hint(
                    "UniVerse is the everyday version and follows the released (stable) state. UniVerse Dev runs the "
                    "working copy and never updates itself. An update is used from the next start."
                ),
            ),
            ("Data folder", folder),
            (None, _hint("Set UNIVERSE_DATA_DIR before starting UniVerse to use another folder.")),
            ("Search embedding model", self.embedding_model),
            (None, _hint("Used only when sentence-transformers is installed; changes apply after a search index rebuild.")),
        )

    # --- actions ------------------------------------------------------------

    def _choose_binary(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "whisper.cpp CLI", "/opt/homebrew/bin")
        if path:
            self.whisper_binary.setText(path)

    def _model_value(self) -> str:
        index = self.local_llm_model.findText(self.local_llm_model.currentText())
        return self.local_llm_model.itemData(index) if index >= 0 else self.local_llm_model.currentText().strip()

    def _test_connection(self) -> None:
        probe = dataclasses.replace(self.settings, local_llm_url=self.local_llm_url.text().strip())
        self.test_btn.setEnabled(False)
        self.test_result.setText("Looking for a local AI server…")
        self._worker = Worker(find_models, probe)
        self._worker.setAutoDelete(False)  # keep the signals alive while the dialog is open
        self._worker.signals.finished.connect(self._connection_found)
        self._worker.signals.failed.connect(self._connection_failed)
        workers.run(self._worker)

    def _connection_found(self, result: tuple[str, list[str]]) -> None:
        url, models = result
        chosen = self._model_value()
        self.local_llm_model.clear()
        self.local_llm_model.addItem(f"Automatic — best installed ({models[0]})" if models else "Automatic", "")
        for model in models:
            self.local_llm_model.addItem(model, model)
        self.local_llm_model.setCurrentIndex(max(0, self.local_llm_model.findData(chosen)))
        self.test_result.setText(f"✓ {url} — {len(models)} chat model{'s' * (len(models) != 1)}")
        self.test_btn.setEnabled(True)

    def _connection_failed(self, message: str) -> None:
        self.test_result.setText(f"✗ {message}")
        self.test_btn.setEnabled(True)

    def _api_preset_chosen(self, _index: int) -> None:
        preset = self.api_preset.currentData()
        if preset:
            self.api_url.setText(preset[0])
            self.api_model.clear()
            self.api_model.setCurrentText(preset[1])

    def _api_probe(self) -> Settings:
        return dataclasses.replace(
            self.settings, api_url=self.api_url.text().strip(), api_key=self.api_key.text().strip(), api_model=self.api_model.currentText().strip() or "-"
        )

    def _test_api(self) -> None:
        self.api_test_btn.setEnabled(False)
        self.api_result.setText("Asking the API for its models…")
        self._api_worker = Worker(lambda settings: api_mode.client_from(settings).models(), self._api_probe())
        self._api_worker.setAutoDelete(False)
        self._api_worker.signals.finished.connect(self._api_found)
        self._api_worker.signals.failed.connect(self._api_failed)
        workers.run(self._api_worker)

    def _api_found(self, models: list[str]) -> None:
        chosen = self.api_model.currentText()
        self.api_model.clear()
        self.api_model.addItems(models)
        self.api_model.setCurrentText(chosen)
        self.api_result.setText(f"✓ {len(models)} model{'s' * (len(models) != 1)}")
        self.api_test_btn.setEnabled(True)

    def _api_failed(self, message: str) -> None:
        self.api_result.setText(f"✗ {message}")
        self.api_test_btn.setEnabled(True)

    def _test_moodle(self) -> None:
        self.moodle_test_btn.setEnabled(False)
        self.moodle_result.setText("Downloading calendar…")
        self._moodle_worker = Worker(lambda url: moodle_ical.parse(moodle_ical.fetch(url)), self.moodle_url.text())
        self._moodle_worker.setAutoDelete(False)
        self._moodle_worker.signals.finished.connect(self._moodle_found)
        self._moodle_worker.signals.failed.connect(self._moodle_failed)
        workers.run(self._moodle_worker)

    def _moodle_found(self, events: list) -> None:
        n = len(moodle_ical.upcoming(events))
        self.moodle_result.setText(f"✓ {len(events)} events, {n} upcoming")
        self.moodle_test_btn.setEnabled(True)

    def _moodle_failed(self, message: str) -> None:
        self.moodle_result.setText(f"✗ {message}")
        self.moodle_test_btn.setEnabled(True)

    def apply(self) -> None:
        s = self.settings
        s.whisper_binary = self.whisper_binary.text().strip() or Settings().whisper_binary
        s.whisper_model = self.whisper_model.currentData()
        s.whisper_language = self.whisper_language.currentData()
        s.whisper_threads = self.whisper_threads.value()
        s.auto_transcribe = self.transcribe_mode.currentData()
        s.input_device = self.input_device.currentData()
        s.stop_reminder = self.stop_reminder.isChecked()
        s.stop_reminder_minutes = self.stop_reminder_minutes.value()
        s.local_ai = self.local_ai.isChecked()
        s.local_pdf = self.local_pdf.isChecked()
        s.local_ai_fallback = self.fallback.currentData()
        s.sort_mode = self.sort_mode.currentData()
        s.local_classify = s.sort_handler == "local"  # the old field, kept for older versions
        s.pdf_mode = self.pdf_mode.currentData()
        s.ai_recheck = self.ai_recheck.isChecked()
        s.tutor_spelling = self.tutor_spelling.isChecked()
        s.local_llm_url = self.local_llm_url.text().strip()
        s.local_llm_model = self._model_value()
        s.local_llm_unload_after = self.unload_after.value() * 60
        s.api_enabled = self.api_enabled.isChecked()
        s.api_url = self.api_url.text().strip()
        s.api_key = self.api_key.text().strip()
        s.api_model = self.api_model.currentText().strip()
        s.moodle_calendar_url = self.moodle_url.text().strip()
        s.battery_pause_below = self.battery_pause_below.value()
        s.only_when_charging = self.only_when_charging.isChecked()
        s.auto_update = self.auto_update.isChecked()
        s.embedding_model = self.embedding_model.text().strip() or Settings().embedding_model
        s.save()

    def accept(self) -> None:
        self.apply()
        super().accept()
