"""Tutor tab: a chat with the local AI that explains, quizzes as it goes, or starts from zero.

Answers lean on the subject's search index and cite its passages; a cited passage is a link
that jumps to the slide or audio like a search result. ``src:<turn>:<n>`` is the n-th source
of that turn.

*Start from zero* follows a learning path: fixed steps from the study data (see
``services.learning_path``), shown above the chat with how far the student got. ``step:<n>``
links in that overview jump to a step. Replies show formulas and graphs (``ui.rich_text``).
"""

from __future__ import annotations

import copy
import html
import re
import time
from urllib.parse import quote, unquote
from datetime import datetime

from PySide6.QtCore import QEvent, QPoint, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QGuiApplication, QInputMethodEvent, QPalette, QTextCharFormat
from PySide6.QtWidgets import QApplication, QComboBox, QFrame, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QProgressBar, QPushButton, QToolButton, QToolTip, QVBoxLayout
from shiboken6 import isValid

from ..config import Settings
from ..services import app_focus, calculator, focus_timer, learning_path, spelling, tutor
from ..services.learning_path import LearningPath
from ..services.study_store import StudyStore
from ..services.vector_index import Hit, SubjectIndex, get_embedder
from ..storage import Lecture, Subject
from . import icons, style
from .attention_watch import AttentionWatch
from .claude_panel import ScopedPanel, button_row, same_subject, text_label
from .guide_panel import markdown_html
from .rich_text import RichBrowser
from .workers import Worker, run

WHOLE_COURSE = "Whole course"
ASK = "Ask a question or answer the tutor…"
ASK_CALC = "Ask or answer · sums like 10*5= work themselves out"
CALC_OFF = "#8e8e93"  # the system's grey: readable on the light and the dark field without shouting
UNAVAILABLE = "No local AI is running. Start LM Studio's local server (Settings → Local AI) and send again."


class TutorPanel(ScopedPanel):
    status = Signal(str)
    hitActivated = Signal(object)  # Hit
    focusChanged = Signal()  # the break timer changed state: the Practice tab shows the same break

    def __init__(self, parent=None, settings: Settings | None = None):
        super().__init__(parent)
        self.settings = settings or Settings()
        self.history: list[tutor.Turn] = []
        self.path: LearningPath | None = None  # the learning path of a "Start from zero" chat
        self.chat_id = ""
        self.busy = False
        self._workers: set[Worker] = set()

        self.mode = QComboBox()
        self.mode.setToolTip("How the tutor teaches: explain, quiz as it goes, or start from zero")
        for key, label in tutor.MODES.items():
            self.mode.addItem(label, key)
        self.language = QComboBox()
        self.language.setToolTip("The tutor's language: auto follows your course material")
        for key, label in tutor.LANGUAGES.items():
            self.language.addItem(label, key)
        self.language.setCurrentIndex(max(0, self.language.findData(getattr(self.settings, "tutor_language", "auto"))))
        self.language.currentIndexChanged.connect(self._save_language)
        self.topic = QComboBox(editable=True)
        self.topic.lineEdit().setPlaceholderText("Topic, or leave it at the whole course")
        self.start_btn = QPushButton("Start", objectName="primaryButton")
        self.start_btn.clicked.connect(self.start)
        self.new_btn = QPushButton("New chat")
        self.new_btn.clicked.connect(self.new_chat)
        self.podcast_btn = QPushButton("Podcast · coming soon")
        self.podcast_btn.setEnabled(False)
        self.podcast_btn.setToolTip("Coming soon: turn a topic into a short audio episode to listen to on the go.")

        self.progress = self._build_progress()
        self.timer = focus_timer.FocusTimer(focus_minutes=getattr(self.settings, "focus_minutes", focus_timer.FOCUS_START))
        # The camera check (Efficiency menu, off by default) runs only during a focus block.
        self.attention = AttentionWatch(self.settings, self)
        self.attention.problem.connect(self._camera_problem)
        # Which app is in front, every few seconds during a focus block (no camera, no permission needed).
        self.apps = app_focus.AppMeter()
        self._app_clock = QTimer(self, interval=app_focus.CHECK_EVERY * 1000, timeout=self._look_at_apps)
        self.last_block: dict = {}  # how the finished block went, shown on through the break and between blocks
        self.focus = self._build_focus()
        self.mode.currentIndexChanged.connect(self._show_saved_path)
        self.topic.currentTextChanged.connect(self._show_saved_path)

        self.browser = RichBrowser()
        self.browser.setOpenLinks(False)
        # A page to read, not a log: larger type, air around it and between the turns.
        font = self.browser.font()
        font.setPointSizeF(font.pointSizeF() + 1.5)
        self.browser.setFont(font)
        self.browser.document().setDocumentMargin(14)
        self.browser.document().setDefaultStyleSheet("p { margin-top: 0; margin-bottom: 10px; } li { margin-bottom: 4px; }")
        self.browser.anchorClicked.connect(self.open_link)
        self.input = QLineEdit(placeholderText=ASK, objectName="searchField")
        self.input.returnPressed.connect(self.send)
        self.input.textEdited.connect(self._typed)
        self._fixing = False
        # Spelling is only marked, never changed: a faint dotted line under a word, the suggestion on hover.
        self._misspelled: list[tuple[int, int, str]] = []
        self.input.textChanged.connect(self._mark_spelling)
        self.input.cursorPositionChanged.connect(lambda _old, _new: self._mark_spelling())
        self.input.installEventFilter(self)
        self.language.currentIndexChanged.connect(lambda _i: self._mark_spelling())
        # The calculator is a quiet icon at the end of the answer field: grey while off, accent while on.
        self.calc = self.input.addAction(icons.icon("calculator", CALC_OFF), QLineEdit.ActionPosition.TrailingPosition)
        self.calc.setCheckable(True)
        self.calc.setToolTip("Calculator: type a sum ending in =, e.g. 10*5=, and the result appears.\nRemembered for each subject.")
        self.calc.toggled.connect(self._calculator_toggled)
        self.send_btn = QPushButton("Send")
        self.send_btn.clicked.connect(self.send)
        self.hint = text_label(muted=True)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        # Setup in one row above the chat, the question and Send in one row below it: the
        # conversation keeps the height, and what belongs together sits together.
        setup = QHBoxLayout()
        setup.addWidget(self.mode)
        setup.addWidget(self.topic, 1)
        setup.addWidget(self.language)
        ask = QHBoxLayout()
        ask.addWidget(self.input, 1)
        ask.addWidget(self.send_btn)
        layout.addLayout(setup)
        layout.addWidget(button_row(self.start_btn, self.new_btn, self.podcast_btn))
        layout.addWidget(self.focus)
        layout.addWidget(self.progress)
        layout.addWidget(self.browser, 1)
        layout.addLayout(ask)
        layout.addWidget(self.hint)
        # The chat's colours are written into its HTML: a light/dark switch draws it again in the new ones.
        self._recolour = QTimer(self, singleShot=True, interval=0, timeout=self._render_in_place)
        QGuiApplication.styleHints().colorSchemeChanged.connect(self._scheme_changed)  # a method: dropped with us
        self.new_chat()

    def _scheme_changed(self, _scheme) -> None:
        self._recolour.start()

    def _render_in_place(self) -> None:
        """Draw the chat again where the student is reading, not at its end."""
        bar = self.browser.verticalScrollBar()
        at_end, position = bar.value() >= bar.maximum(), bar.value()
        self._render()
        bar.setValue(bar.maximum() if at_end else position)

    def changeEvent(self, event) -> None:
        # The palette follows the scheme a moment later: draw again once it has arrived.
        if event.type() in (QEvent.Type.PaletteChange, QEvent.Type.StyleChange) and hasattr(self, "_recolour"):
            self._recolour.start()
        super().changeEvent(event)

    # --- binding ------------------------------------------------------------

    def set_scope(self, subject: Subject | None, lecture: Lecture | None) -> None:
        if not same_subject(subject, self.subject):
            self.subject = subject
            self.resume_chat()
            self._show_calculator()
        super().set_scope(subject, lecture)

    def refresh(self) -> None:
        super().refresh()
        current = self.topic.currentText()
        titles = tutor.topic_titles(StudyStore(self.subject).knowledge().topics) if self.subject else []
        self.topic.blockSignals(True)
        self.topic.clear()
        self.topic.addItems([WHOLE_COURSE, *titles])
        self.topic.setCurrentText(current or WHOLE_COURSE)
        self.topic.blockSignals(False)
        self._show_saved_path()

    # --- conversation -------------------------------------------------------

    @property
    def mode_key(self) -> str:
        return self.mode.currentData()

    @property
    def topic_text(self) -> str:
        text = self.topic.currentText().strip()
        return "" if text == WHOLE_COURSE else text

    def new_chat(self) -> None:
        self.history = []
        self.chat_id = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        self.busy = False
        self.path = None
        self._render()
        self._set_busy(False)
        self._show_saved_path()

    def resume_chat(self) -> None:
        """The subject's last chat as it was left: closing the app loses nothing. "New chat" starts fresh."""
        saved = tutor.last_chat(self.subject) if self.subject is not None else None
        if saved is None:
            self.new_chat()
            return
        self.new_chat()
        self.history, self.chat_id = saved.turns, saved.chat_id
        for box, value in ((self.mode, saved.mode),):
            index = box.findData(value)
            if index >= 0:
                box.setCurrentIndex(index)
        self.topic.setCurrentText(saved.topic or WHOLE_COURSE)
        self.path = self._load_path(self.subject, saved.topic) if saved.mode == "zero" else None
        self._render()
        self.browser.verticalScrollBar().setValue(self.browser.verticalScrollBar().maximum())
        self._render_progress()
        self.hint.setText("Your last chat is back. New chat starts a fresh one.")

    def start(self) -> None:
        """A fresh chat that opens with the chosen way of learning; from zero, on a learning path."""
        self.new_chat()
        if self.subject is None:
            return
        if self.mode_key != "zero":
            self._ask(tutor.opener(self.mode_key, self.topic_text), auto=True)
            return
        subject, topic, chat_id = self.subject, self.topic_text, self.chat_id
        path = self._load_path(subject, topic)
        if path is None:
            knowledge = StudyStore(subject).knowledge()
            order = {lecture.uid: n for n, lecture in enumerate(subject.lectures())}
            path = learning_path.from_study_data(knowledge.topics, knowledge.objectives, topic, order)
        if path is not None:
            self._begin_path(path)
            return
        # Nothing in the study data for this topic: the local AI drafts the steps from the material.
        self._set_busy(True)
        self.hint.setText("Planning the learning path from your material…")
        worker = Worker(learning_path.draft_with_ai, subject.name, topic, self.settings, self._search_for(subject))
        worker.setAutoDelete(False)
        self._workers.add(worker)

        def drafted(path: LearningPath) -> None:
            self._workers.discard(worker)
            if isValid(self) and self.chat_id == chat_id and same_subject(self.subject, subject):
                self._set_busy(False)
                self._begin_path(path)

        def failed(message: str) -> None:
            self._workers.discard(worker)
            if isValid(self) and self.chat_id == chat_id:
                self._set_busy(False)
                self._begin_path(LearningPath(topic, [learning_path.Step(topic or subject.name)], origin="ai"))

        worker.signals.finished.connect(drafted)
        worker.signals.failed.connect(failed)
        run(worker)

    def start_mode(self, key: str) -> None:
        """A click on one of the ways to learn on the empty page: choose it and start."""
        index = self.mode.findData(key)
        if index < 0 or self.busy or self.subject is None:
            return
        self.mode.setCurrentIndex(index)
        self.start()

    @staticmethod
    def _load_path(subject: Subject, topic: str) -> LearningPath | None:
        """The saved path, with each step's objectives as the study data has them now."""
        path = learning_path.load(subject, topic)
        if path is None or path.origin != "study":
            return path
        try:
            knowledge = StudyStore(subject).knowledge()
        except Exception:
            return path
        order = {lecture.uid: n for n, lecture in enumerate(subject.lectures())}
        return learning_path.refresh(path, knowledge.topics, knowledge.objectives, order)

    def _begin_path(self, path: LearningPath) -> None:
        self.path = path
        self._save_path()
        self._render_progress()
        fresh = path.done_count == 0 and path.current == 0
        if fresh:
            self._ask(tutor.opener("zero", self.topic_text), auto=True)
        else:  # pick up where the student stopped
            self._ask(learning_path.next_step_opener(path, False), auto=True, german=learning_path.next_step_opener(path, True))

    def _search_for(self, subject: Subject):
        settings = self.settings

        def search(query: str) -> list[Hit]:
            return SubjectIndex(subject, get_embedder(settings.embedding_model)).search(query, limit=tutor.SOURCES)

        return search

    def send(self) -> None:
        text = self.input.text().strip()
        if text and not self.busy and self.subject is not None:
            self.input.clear()
            self._learning()
            self._ask(text)

    def _ask(self, text: str, auto: bool = False, german: str = "") -> None:
        if self.subject is None:
            return
        turn = tutor.Turn("user", text, auto=auto, german=german)
        if not auto and self.path is not None and self.mode_key == "zero":
            asked = next((t for t in reversed(self.history) if t.role == "assistant"), None)
            if asked is not None and asked.asks and self.path.mark_answered(asked.asks, text):
                self._save_path()
                self._render_progress()
        self.history.append(turn)
        self._log(turn)
        self._set_busy(True)
        self._render()

        subject, chat_id, mode, topic = self.subject, self.chat_id, self.mode_key, self.topic_text
        path = self.path if mode == "zero" else None
        snapshot = copy.deepcopy(path) if path else None
        rules = tutor.rules_for(subject)  # R3: the same profile and lecturer rules as Claude's
        worker = Worker(tutor.reply, mode, subject.name, topic, list(self.history), self.settings, self._search_for(subject), snapshot,
                        self.language.currentData(), rules)
        worker.setAutoDelete(False)
        self._workers.add(worker)

        def current() -> bool:
            return isValid(self) and self.chat_id == chat_id and same_subject(self.subject, subject)

        def done(answer: tutor.Turn) -> None:
            self._workers.discard(worker)
            if current():
                # The tutor only suggests that the step is learned; the student decides when to move on,
                # so nothing is closed behind their back. A STEP DONE right after the app's own turn counts for nothing.
                answered = bool(self.history) and not self.history[-1].auto  # the student said something
                verdict = _verdict(tutor.parse_choice(answer.text)[0]) if answered else ""
                if verdict:
                    self.timer.answer(verdict == "right")
                    self._record_answer(verdict)
                if not answered or self.path is None or self.path.finished or (self.path.step is not None and not self.path.step.covered):
                    answer.step_done = False
                if answer.asks and self.path is not None:
                    self.path.mark_asked(answer.asks)
                    self._save_path()
                self.history.append(answer)
                self._log(answer)
                self._set_busy(False)
                self._tick()  # a break that came due while the tutor thought goes under this reply
                self._render()

        def failed(message: str) -> None:
            self._workers.discard(worker)
            if current():
                self._set_busy(False)
                self.hint.setText(UNAVAILABLE if "No local AI" in message else f"The tutor could not answer: {message}")

        worker.signals.finished.connect(done)
        worker.signals.failed.connect(failed)
        run(worker)

    def _record_answer(self, verdict: str) -> None:
        """R3: the student's answer here counts like one given to Claude (recall, Dauerbrenner, plan)."""
        if self.subject is None or self.mode_key not in ("quiz", "zero"):
            return
        step = self.path.step if self.path is not None else None
        objective = step.open_goals[0].id if step is not None and step.open_goals else ""
        try:
            tutor.record_answer(StudyStore(self.subject), self.history, verdict, self.mode_key, objective=objective)
        except OSError as exc:
            self.status.emit(f"Could not save the answer: {exc}")

    def _log(self, turn: tutor.Turn) -> None:
        try:
            tutor.log_turn(self.subject, self.chat_id, self.mode_key, self.topic_text, turn)
        except OSError as exc:
            self.status.emit(f"Could not save the tutor chat: {exc}")

    # --- answer field: spelling and calculator -----------------------------------

    def _typed(self, text: str) -> None:
        """A key in the answer field: a finished sum gets its result (spelling is only marked, see _mark_spelling)."""
        cursor = self.input.cursorPosition()
        if self._fixing or cursor == 0:
            return
        last = text[cursor - 1]
        if last == "=" and self.calc.isChecked():
            result = calculator.result_for(text[:cursor])
            if result is not None:
                self._replace(cursor, cursor, result)
            return

    def _mark_spelling(self) -> None:
        """Underline the words that look misspelled; the word still being typed is left alone."""
        text, cursor = self.input.text(), self.input.cursorPosition()
        found = []
        if getattr(self.settings, "tutor_spelling", True) and text.strip():
            found = spelling.suggestions(text, self.language.currentData() or "auto", spelling.default_checker())
            found = [item for item in found if item[1] != cursor]
        if found == self._misspelled:
            return
        self._misspelled = found
        line = QColor(style.DANGER)
        line.setAlphaF(0.45)  # a hint, not an alarm
        mark = QTextCharFormat()
        mark.setUnderlineStyle(QTextCharFormat.UnderlineStyle.DotLine)
        mark.setUnderlineColor(line)
        # A QLineEdit takes text formats only through an input-method event; positions count from the cursor.
        attributes = [QInputMethodEvent.Attribute(QInputMethodEvent.AttributeType.TextFormat, start - cursor, end - start, mark) for start, end, _ in found]
        QApplication.sendEvent(self.input, QInputMethodEvent("", attributes))

    def _suggestion_at(self, x: int) -> str | None:
        position = self.input.cursorPositionAt(QPoint(x, self.input.height() // 2))
        for start, end, fixed in self._misspelled:
            if start <= position <= end:
                return f"{self.input.text()[start:end]} → {fixed}"
        return None

    def eventFilter(self, watched, event) -> bool:
        if watched is self.input and event.type() == QEvent.Type.ToolTip:
            tip = self._suggestion_at(event.pos().x())
            if tip:
                QToolTip.showText(event.globalPos(), tip, self.input)
                return True
        return super().eventFilter(watched, event)

    def _replace(self, start: int, end: int, text: str) -> None:
        """Put ``text`` over start..end as an edit of its own: ⌘Z takes it back."""
        cursor = self.input.cursorPosition()
        self._fixing = True
        try:
            if end > start:
                self.input.setSelection(start, end - start)
            else:
                self.input.setCursorPosition(start)
            self.input.insert(text)
            self.input.setCursorPosition(cursor + len(text) - (end - start))
        finally:
            self._fixing = False

    def _show_calculator(self) -> None:
        on = self.subject is not None and self.subject.name in getattr(self.settings, "calculator_subjects", [])
        self.calc.blockSignals(True)
        self.calc.setChecked(on)
        self.calc.blockSignals(False)
        self._show_calc_state(on)

    def _show_calc_state(self, on: bool) -> None:
        # The field's action button paints the icon's off state only: the colour is swapped by hand.
        self.calc.setIcon(icons.icon("calculator", icons.ACCENT if on else CALC_OFF))
        self.input.setPlaceholderText(ASK_CALC if on else ASK)

    def _calculator_toggled(self, on: bool) -> None:
        self._show_calc_state(on)
        if self.subject is None:
            return
        names = [name for name in self.settings.calculator_subjects if name != self.subject.name]
        self.settings.calculator_subjects = [*names, self.subject.name] if on else names
        self.status.emit("Calculator on: type a sum like 10*5= and the result appears." if on else "Calculator off.")
        try:
            self.settings.save()
        except OSError as exc:
            self.status.emit(f"Could not save the calculator setting: {exc}")

    def _save_language(self) -> None:
        self.settings.tutor_language = self.language.currentData()
        try:
            self.settings.save()
        except OSError as exc:
            self.status.emit(f"Could not save the tutor language: {exc}")

    def _set_busy(self, busy: bool) -> None:
        self.busy = busy
        self.attention.tutor_waiting(busy)  # waiting for the reply is no drifting off
        # The answer field stays enabled while the tutor thinks: a disabled field loses the
        # keyboard focus to the topic box, and the student wants to type the next answer right away.
        for widget in (self.send_btn, self.start_btn):
            widget.setEnabled(not busy)
        if not busy and self.isVisible():
            self.input.setFocus()
        self.hint.setText("The tutor is thinking…" if busy else "Local AI, grounded in your material: check key points against the sources.")
        self._render_progress()

    # --- rendering ----------------------------------------------------------

    def _render(self) -> None:
        c = self._colors()
        if not self.history:
            topic = html.escape(self.topic_text or "the whole course")
            rows = "".join(
                f"<tr><td width='4' bgcolor='{c['accent']}'></td><td bgcolor='{c['card']}' style='padding: 8px 12px'>"
                f"<a href='mode:{key}' style='text-decoration:none; color:{c['accent']}'><b>{tutor.MODES[key]} →</b></a>"
                f"<br><span style='color:{c['muted']}'>{what}</span></td></tr>"
                for key, what in (
                    ("explain", "Ask anything about the course."),
                    ("quiz", "Short explanations, each followed by a question."),
                    ("zero", "A learning path through the exam topics, step by step from the very basics."),
                )
            )
            self.browser.setHtml(
                f"<p style='font-size:large'><b>Click a way to learn to start with {topic}, or just ask below.</b></p>"
                f"<table width='100%' cellspacing='0' cellpadding='0' style='border-collapse: separate; border-spacing: 0 6px'>{rows}</table>"
                f"<p style='color:{c['muted']}'>Explaining it back in your own words is what makes it stick.</p>"
            )
            return
        parts = []
        for index, turn in enumerate(self.history):
            if turn.role == "user" and turn.auto:
                parts.append(f"<p align='center' style='color:{c['muted']}; margin: 14px 0 10px 0'><small>— {html.escape(turn.text)} —</small></p>")
            elif turn.role == "user":
                parts.append(self._user_bubble(turn, c))
            else:
                parts.append(self._tutor_card(index, turn, c))
        if self.busy:
            parts.append(f"<p style='color:{c['muted']}; margin-left: 16px'><i>The tutor is thinking…</i></p>")
        self.browser.setHtml("".join(parts))
        bar = self.browser.verticalScrollBar()
        bar.setValue(bar.maximum())

    def _colors(self) -> dict[str, str]:
        """Chat colours as solid hex: Qt's rich text has no transparency, so the tints are mixed with the page."""
        palette = self.browser.palette()
        base, text = palette.color(QPalette.ColorRole.Base), palette.color(QPalette.ColorRole.Text)
        t = style.tokens()
        accent = QColor(t.accent_fill)

        def mix(color: QColor | str, amount: float) -> str:
            color = QColor(color)
            r, g, b = (round(base_c + (col - base_c) * amount) for col, base_c in ((color.red(), base.red()), (color.green(), base.green()), (color.blue(), base.blue())))
            return QColor(r, g, b).name()

        return {
            "accent": QColor(t.accent).name(),
            # On the white sheet the tints need a little more to stand apart than on the dark one.
            "user": mix(accent, 0.16 if t.dark else 0.14),
            "card": mix(text, 0.06 if t.dark else 0.05),
            "muted": mix(text, 0.55),
            "right": style.SUCCESS,
            "right_bg": mix(style.SUCCESS, 0.2 if t.dark else 0.12),
            "wrong": style.ATTENTION,
            "wrong_bg": mix(style.ATTENTION, 0.2 if t.dark else 0.12),
            "option": mix(accent, 0.1 if t.dark else 0.09),
        }

    def _user_bubble(self, turn: tutor.Turn, c: dict) -> str:
        return (
            "<table width='100%' cellspacing='0' cellpadding='0' style='margin: 4px 0 12px 0'><tr><td width='18%'></td>"
            f"<td bgcolor='{c['user']}' style='padding: 9px 13px'>{html.escape(_CHOICE_MARK.sub('', turn.text))}</td></tr></table>"
        )

    def _tutor_card(self, index: int, turn: tutor.Turn, c: dict) -> str:
        text, choice = tutor.parse_choice(turn.text)
        verdict = _verdict(text)
        bar = {"right": c["right"], "wrong": c["wrong"]}.get(verdict, c["accent"])
        inner = [f"<p style='color:{c['accent']}; margin-bottom: 4px'><small><b>● Tutor</b></small></p>", self.browser.reply_html(text, markdown_html)]
        if choice is not None:
            inner.append(self._choice_html(index, turn, choice, c))
        if turn.step_done:
            inner.append(self._done_html(index, c))
        if self._break_offered(index):
            inner.append(self._break_html(c))
        if turn.sources:
            links = " · ".join(
                f"<a href='src:{index}:{n}' style='color:{c['muted']}'>[{n}] {html.escape(turn.sources[n - 1].ref or turn.sources[n - 1].source)}</a>" for n in turn.cited()
            )
            inner.append(f"<p style='color:{c['muted']}; margin-top: 6px'><small>Sources: {links}</small></p>")
        return (
            "<table width='100%' cellspacing='0' cellpadding='0' style='margin: 2px 0 14px 0'><tr>"
            f"<td width='4' bgcolor='{bar}'></td><td bgcolor='{c['card']}' style='padding: 8px 14px 4px 14px'>{''.join(inner)}</td>"
            "</tr></table>"
        )

    def _done_html(self, index: int, c: dict) -> str:
        """The tutor thinks the step is learned: on the newest reply the student can move on or keep asking."""
        path = self.path
        if index != len(self.history) - 1 or path is None or path.finished or self.busy:
            return f"<p style='color:{c['right']}'><b>✓ Step looks learned</b></p>"
        nxt = path.current + 2
        go = f"On to step {nxt} →" if nxt <= len(path.steps) else "Finish the path →"
        return (
            f"<p style='color:{c['right']}'><b>✓ Step looks learned</b> &nbsp; "
            f"<a href='next:' style='color:{c['accent']}'><b>{go}</b></a>"
            f" &nbsp;<span style='color:{c['muted']}'>· or keep asking about this step</span></p>"
        )

    def _break_offered(self, index: int) -> bool:
        """A due break is suggested only under the newest reply, after everything the tutor said:
        it never cuts into a question the student is answering."""
        return self.timer.state == "due" and not self.busy and index == len(self.history) - 1

    def _break_html(self, c: dict) -> str:
        t = self.timer
        if t.reason == "tired" and t.eyes_tired:
            why = "Your eyes are getting tired: a short break now helps more than going on."
        elif t.reason == "tired":
            why = "Your answers are getting less sure: a short break now helps more than going on."
        elif t.reason == "drifting":
            why = self._drift_words(t.drift_why)
        else:
            why = f"{t.focus_minutes + t.extra} minutes of focus done."
        if self._break_length() == focus_timer.TIRED_BREAK:
            why += " Make it a longer one: tiredness needs more rest."
        app = t.drift_why if t.reason == "drifting" and t.drift_why not in ("", "phone", "away") else ""
        wrong = f" &nbsp;·&nbsp; <a href='apps:learning:{quote(app)}' style='color:{c['muted']}'>{html.escape(app)} is for learning</a>" if app else ""
        return (
            f"<p style='margin-top: 8px'><b>⏱ Time for a break.</b> <span style='color:{c['muted']}'>{why} "
            "Answer first if you like, then:</span><br>"
            f"<a href='break:take' style='color:{c['accent']}'><b>Take a {self._break_length()}-min break</b></a>"
            f" &nbsp;·&nbsp; <a href='break:snooze' style='color:{c['muted']}'>{focus_timer.SNOOZE} more minutes</a>{wrong}</p>"
        )

    @staticmethod
    def _drift_words(why: str) -> str:
        if why == "phone":
            return "You keep reaching for your phone: a real break, phone included, helps more than half-learning."
        if why in ("", "away"):
            return "You look away more and more: focus is fading, a short break brings it back."
        return f"{html.escape(why)} keeps pulling you away: take a proper break, then come back without it."

    def _break_length(self) -> int:
        return self.timer.next_break()

    SIGN_WORDS = {"tired": "You're tiring", "drifting": "Attention is slipping"}

    def _plan_text(self, now: float) -> str:
        """The focus line: when the next break comes, how long it is, and what moved it."""
        t = self.timer
        plan = t.plan(now)
        block = f"⏱ Focus block {t.blocks + 1}"
        length = f"{plan['minutes']}-min break"
        if t.state == "due":
            return f"{block} · {length} suggested at the end of the tutor's reply"
        minutes = (plan["in"] + 59) // 60
        when = f"in {minutes} min" if minutes > 0 else "now"
        if plan["early"]:
            return f"{block} · {self.SIGN_WORDS[plan['why']]}: {length} {when}, earlier than planned"
        if t.signs() == "tired" and plan["minutes"] == focus_timer.TIRED_BREAK:
            return f"{block} · {length} {when}, longer because you're tiring"
        return f"{block} · {length} {when}"

    def _break_line(self, now: float) -> str:
        t = self.timer
        left = t.left(now)
        why = {"tired": " · longer, to rest from tiredness", "long": " · the long one after four blocks"}.get(t.break_why, "")
        return f"<b>Break · {left // 60}:{left % 60:02d}</b>{why} &nbsp;{t.break_tip()}"

    def _choice_html(self, index: int, turn: tutor.Turn, choice: tutor.Choice, c: dict) -> str:
        picked = self._picked(index)
        verdict = self._pick_verdict(index, choice, picked) if picked and picked != "?" else ""
        # What the tutor's reply says wins over the answer key: a key it later contradicts would show a false red.
        shown_right = picked if verdict == "right" else (choice.answer if choice.answer != picked else "")
        waiting = picked not in ("", "?") and verdict in ("", "unknown")
        rows = []
        for letter, text in choice.options:
            label = f"<b>{letter}</b>&nbsp;&nbsp;{self.browser.reply_html(text, _inline)}"
            if not picked:
                cell = f"<a href='choice:{index}:{letter}' style='text-decoration:none; color:{c['accent']}'>{label}</a>"
                rows.append((c["option"], cell))
                continue
            if waiting:  # the tutor has not judged it (yet): no colour that may turn out wrong
                rows.append((c["option"] if letter == picked else c["card"], f"{label}<b>{' ●' if letter == picked else ''}</b>"))
                continue
            right = letter == shown_right
            mark = " ✓" if right else (" ✗" if letter == picked else "")
            bg = c["right_bg"] if right else (c["wrong_bg"] if letter == picked else c["card"])
            rows.append((bg, f"{label}<b>{mark}</b>"))
        table = "".join(f"<tr><td bgcolor='{bg}' style='padding: 7px 12px'>{cell}</td></tr>" for bg, cell in rows)
        parts = []
        if choice.question:
            parts.append(f"<p><b>{self.browser.reply_html(choice.question, _inline)}</b></p>")
        parts.append(f"<table width='100%' cellspacing='5' cellpadding='0' style='margin-left: -5px'>{table}</table>")
        if not picked:
            parts.append(f"<p><small><a href='choice:{index}:?' style='color:{c['muted']}'>Not sure: explain it to me</a></small></p>")
        elif choice.why and picked != "?" and not waiting:
            parts.append(f"<p style='color:{c['muted']}'><small>{html.escape(choice.why)}</small></p>")
        return "".join(parts)

    def _pick_verdict(self, index: int, choice: tutor.Choice, picked: str) -> str:
        """Whether the clicked option was right, as the tutor's next reply judged it ("" while it is still coming).
        A reply that opens without a clear word falls back to the answer key."""
        reply = next((t for t in self.history[index + 1 :] if t.role == "assistant"), None)
        if reply is None or not reply.text.strip():
            return ""
        said = _verdict(tutor.parse_choice(reply.text)[0])
        if said:
            return said
        if choice.answer:
            return "right" if picked == choice.answer else "wrong"
        return "unknown"

    def _picked(self, index: int) -> str:
        """The option the student clicked for the choice in turn ``index``: kept on the turn, so the buttons stay answered."""
        return self.history[index].picked if 0 <= index < len(self.history) else ""

    def answer_choice(self, index: int, letter: str) -> None:
        """A click on an option: the answer goes to the tutor as the student's reply, right or wrong marked."""
        if self.busy or not (0 <= index < len(self.history)):
            return
        turn = self.history[index]
        choice = turn.choice
        if choice is None or turn.picked or (letter != "?" and not choice.option(letter)):
            return
        turn.picked = letter
        try:
            tutor.log_pick(self.subject, self.chat_id, index, letter)
        except OSError as exc:
            self.status.emit(f"Could not save the tutor chat: {exc}")
        self._learning()
        self._ask(tutor.choice_answer(choice, letter))

    # --- breaks -----------------------------------------------------------------

    def _build_focus(self) -> QFrame:
        box = QFrame(objectName="tutorFocus")
        self.focus_label = QLabel(wordWrap=True)
        self.focus_label.setTextFormat(Qt.RichText)
        self.break_btn = QPushButton("Take a break")
        self.break_btn.setToolTip("Start the break now")
        self.break_btn.clicked.connect(self.take_break)
        self.snooze_btn = QPushButton(f"{focus_timer.SNOOZE} more minutes")
        self.snooze_btn.clicked.connect(self.snooze_break)
        self.back_btn = QPushButton("I'm back", objectName="primaryButton")
        self.back_btn.setToolTip("Go on learning; the tutor first asks one question about what came before")
        self.back_btn.clicked.connect(self.back_from_break)
        row = QHBoxLayout(box)
        row.setContentsMargins(10, 4, 10, 4)
        row.addWidget(self.focus_label, 1)
        for button in (self.break_btn, self.snooze_btn, self.back_btn):
            row.addWidget(button)
        self._clock = QTimer(self, timeout=self._tick)
        box.setVisible(False)
        return box

    def _learning(self) -> None:
        """The student wrote something: the focus clock runs."""
        self.timer.activity(time.monotonic())
        self._tick()

    def _tick(self) -> None:
        before, now = self.timer.state, time.monotonic()
        tired, why, gone = self.attention.reading(now)
        if not why and getattr(self.settings, "app_watch", True):
            why = self.apps.drift_app(now)  # the camera's reason (phone, looking away) comes first
        self.timer.observe(now, tired, bool(why), gone, why)
        away = before in ("focus", "due") and self.timer.state == "idle"
        if away:
            self._end_block(now, "away")  # five minutes without a face: that was a break
        state = self.timer.tick(now)
        if before in ("focus", "due") and state == "idle" and not away:
            self._end_block(now, "idle")
        self.attention.want(state in ("focus", "due"))
        learning = state in ("focus", "due") and getattr(self.settings, "app_watch", True)
        if learning and not self._app_clock.isActive():
            self._app_clock.start()
        elif not learning and self._app_clock.isActive():
            self._app_clock.stop()
        # A due break makes no noise and waits for the end of the next reply (see _break_offered),
        # so it never interrupts the student mid-answer. Only the end of a break calls them back.
        if state != before and state == "back":
            self.status.emit("Break is over: back to the tutor.")
            QApplication.beep()
        self._render_focus()
        if state != before:
            self.focusChanged.emit()

    def _render_focus(self) -> None:
        t, now = self.timer, time.monotonic()
        state = t.state
        self.focus.setVisible(self.focus_visible())
        self.break_btn.setVisible(state == "focus")
        self.snooze_btn.setVisible(False)  # a due break is offered at the end of the tutor's reply
        self.back_btn.setVisible(state in ("break", "back"))
        # A light clock: once a second only while a break counts down, otherwise twice a minute.
        interval = 1000 if state == "break" else 30_000
        if state == "idle":
            self._clock.stop()
        elif not self._clock.isActive() or self._clock.interval() != interval:
            self._clock.start(interval)
        c = self._colors()
        if state in ("focus", "due"):
            color = c["muted"] if not t.plan(now)["early"] and state == "focus" else c["accent"]
            line = f"<span style='color:{color}'>{html.escape(self._plan_text(now))}</span>"
        elif state == "break":
            line = self._break_line(now)
        elif state == "back":
            line = "<b>Break is over.</b> One question about what came before, then on."
        else:
            line = f"<span style='color:{c['muted']}'>⏱ Between blocks · the next one starts with your next message</span>"
        self.focus_label.setText(line + self.attention_html())

    def take_break(self) -> None:
        now = time.monotonic()
        if self.timer.state in ("focus", "due"):
            self._end_block(now, "break")
        self.timer.take_break(now)
        self.attention.want(False)
        self.focusChanged.emit()
        self._remember_focus()
        self._render_focus()
        self._render_in_place()

    def snooze_break(self) -> None:
        self.timer.snooze(time.monotonic())
        self.focusChanged.emit()
        self._render_focus()
        self._render_in_place()

    def back_from_break(self) -> None:
        self.timer.back(time.monotonic())
        self.attention.want(True)
        self.focusChanged.emit()
        self._render_focus()
        if self.history and not self.busy and self.subject is not None:
            self._ask(focus_timer.recall_prompt(False), auto=True, german=focus_timer.recall_prompt(True))

    def _look_at_apps(self) -> None:
        front = app_focus.frontmost()
        if front is None:
            return
        name, own = front
        now = time.monotonic()
        what = app_focus.kind(name, own, self.settings.learning_apps, self.settings.distracting_apps)
        self.apps.add(now, name, what, waiting=self.attention.waiting(now))
        if what == "learning" and not own:
            self.timer.present(now)  # reading the slides in Preview is learning too

    def mark_app(self, name: str, as_learning: bool) -> None:
        """The student says an app is for learning (or not): their word wins from now on."""
        learning = [a for a in self.settings.learning_apps if a.casefold() != name.casefold()]
        distracting = [a for a in self.settings.distracting_apps if a.casefold() != name.casefold()]
        (learning if as_learning else distracting).append(name)
        self.settings.learning_apps, self.settings.distracting_apps = learning, distracting
        try:
            self.settings.save()
        except OSError as exc:
            self.status.emit(f"Could not save the app lists: {exc}")
        if as_learning:
            for look in self.apps.looks:
                if look.name.casefold() == name.casefold():
                    look.kind, look.elsewhere = "learning", False
            if self.timer.drift_why.casefold() == name.casefold() and self.timer.state == "due" and self.timer.reason == "drifting":
                t = self.timer  # the reason was wrong: no break for it, and no shorter blocks either
                t.state, t.reason, t.drifting, t.drift_why = "focus", "", False, ""
            self.status.emit(f"{name} now counts as a learning app.")
        self._render_focus()
        self._render_in_place()
        self.focusChanged.emit()

    def back_quietly(self) -> None:
        """Back from a break in the Practice tab: the next question there is the recall, no tutor turn needed."""
        self.timer.back(time.monotonic())
        self.attention.want(True)
        self._render_focus()
        self.focusChanged.emit()

    def break_text(self) -> str:
        """One line about the break for the strip in other tabs; '' when there is nothing to say."""
        t, now = self.timer, time.monotonic()
        if t.state == "due":
            drift = {"phone": "the phone keeps coming out", "away": "you look away more and more", "": "you look away more and more"}.get(t.drift_why, f"{html.escape(t.drift_why)} keeps pulling you away")
            why = {"tired": "your focus is fading", "drifting": drift}.get(t.reason, f"{t.focus_minutes + t.extra} minutes of focus done")
            return f"<b>⏱ Time for a {self._break_length()}-min break</b> · {why}."
        if t.state == "break":
            return self._break_line(now)
        if t.state == "back":
            return "<b>Break is over.</b> The next question is the recall: what do you still know?"
        return ""

    def focus_visible(self) -> bool:
        """The focus bar stays for the whole sitting: from the first block on, through breaks and between blocks."""
        return self.timer.state != "idle" or bool(self.last_block)

    ATTENTION_WORDS = {"tired": "tiring", "drifting": "slipping", "": "steady"}
    DRIFT_WORDS = {"phone": "phone", "away": "looking away"}

    def attention_html(self) -> str:
        """The second line of the focus bar: attention now and the answers of this block; during a
        break and between blocks how the last block ended, so the end of a block can be read too."""
        t = self.timer
        c = self._colors()
        if t.state in ("focus", "due"):
            signs, right, answers, head = t.signs(), sum(t.results), len(t.results), "Attention now"
            why = t.drift_why
        elif self.last_block:
            b = self.last_block
            signs, right, answers, why = b["signs"], b["right"], b["answers"], b["why"]
            head = f"Last block ({b['minutes']:.0f} min)"
        else:
            return ""
        word = self.ATTENTION_WORDS.get(signs, "steady")
        if signs == "drifting" and why:
            word += f" ({self.DRIFT_WORDS.get(why, why)})"
        color = c["right"] if not signs else c["wrong"]
        parts = [f"{head}: <b style='color:{color}'>{html.escape(word)}</b>"]
        if answers:
            parts.append(f"{right}/{answers} answers right")
        if t.scores and t.state in ("focus", "due"):
            parts.append(f"usual {round(sum(t.scores) / len(t.scores) * 100)} %")
        return f"<br><span style='color:{c['muted']}'>" + " · ".join(parts) + "</span>"

    def strip_text(self) -> str:
        """The focus bar for the Practice tab: the same plan, break and attention as here."""
        now = time.monotonic()
        state = self.timer.state
        if state == "focus":
            line = f"<span>{html.escape(self._plan_text(now))}</span>"
        elif state == "idle":
            line = "⏱ Between blocks · the next one starts with your next answer"
        else:
            line = self.break_text()
        return line + self.attention_html()

    def note_active(self) -> None:
        """The student works in the Practice tab: the focus block starts or goes on. Typing calls this
        on every key, so within a running block only every half minute counts."""
        now = time.monotonic()
        if self.timer.state == "focus" and now - self.timer.last_active < 30:
            return
        self._learning()

    def note_practice(self, right: bool) -> None:
        """An answer in the Practice tab: practising is learning too, so the same break rhythm counts it."""
        self.timer.activity(time.monotonic())
        self.timer.answer(right)
        self._tick()

    def _end_block(self, now: float, how: str) -> None:
        """Keep what the block was like: length, answers, why it ended, what the camera saw. For the Claude export."""
        t = self.timer
        if t.started <= 0 or now - t.started < 60:
            return
        camera = self.attention.finish_block(t.started) if self.attention.state == "on" else {}
        apps = self.apps.summary(t.started)
        self.apps.reset()
        fields = {
            "minutes": round((now - t.started) / 60, 1),
            "planned": t.focus_minutes + t.extra,
            "block": t.blocks + 1,  # which block of this sitting
            "answers": len(t.results),
            "right": sum(t.results),
            "ended": (t.reason or "break") if how == "break" else how,  # time · tired · drifting · break · idle · away
        }
        self.last_block = {
            "minutes": fields["minutes"], "answers": fields["answers"], "right": fields["right"],
            "signs": t.signs(), "why": t.drift_why,
        }
        if camera:
            fields["camera"] = camera
        if apps.get("elsewhere"):
            fields["apps"] = apps
        if self.subject is None:
            return
        try:
            StudyStore(self.subject).append_event("focus", **fields)
        except OSError:
            pass  # a lost block summary is no reason to interrupt learning

    def _camera_problem(self, why: str) -> None:
        self.status.emit({
            "denied": "Camera focus check: macOS does not allow the camera (System Settings → Privacy → Camera).",
            "outdated": "Camera focus check: this UniVerse app can't ask for the camera yet. Rebuild it: python3 tools/install_app.py",
        }.get(why, "Camera focus check: no camera found, the check stays off."))

    def _remember_focus(self) -> None:
        if self.settings.focus_minutes != self.timer.focus_minutes:
            self.settings.focus_minutes = self.timer.focus_minutes
            try:
                self.settings.save()
            except OSError as exc:
                self.status.emit(f"Could not save the break rhythm: {exc}")

    # --- learning path --------------------------------------------------------

    def _build_progress(self) -> QFrame:
        box = QFrame(objectName="tutorProgress")
        box.setFrameShape(QFrame.StyledPanel)
        self.progress_bar = QProgressBar(textVisible=False)
        self.progress_bar.setFixedHeight(6)
        self.progress_title = QLabel(wordWrap=True)
        self.toggle_steps = QToolButton(text="All steps", checkable=True)
        self.toggle_steps.setToolTip("Show or hide every step of the learning path")
        self.toggle_steps.toggled.connect(lambda on: self.steps_label.setVisible(on))
        self.steps_label = QLabel(wordWrap=True)
        self.steps_label.setTextFormat(Qt.RichText)
        self.steps_label.linkActivated.connect(lambda link: self.open_link(QUrl(link)))
        self.steps_label.setVisible(False)
        self.done_btn = QPushButton("Step learned ✓")
        self.done_btn.setToolTip("Tick the current step and go on to the next one")
        self.done_btn.clicked.connect(self.complete_step)
        self.reset_btn = QPushButton("Restart path")
        self.reset_btn.setToolTip("Untick every step and build the path again from the study data")
        self.reset_btn.clicked.connect(self.reset_path)
        head = QHBoxLayout()
        head.addWidget(self.progress_title, 1)
        head.addWidget(self.toggle_steps)
        head.addWidget(self.done_btn)
        head.addWidget(self.reset_btn)
        layout = QVBoxLayout(box)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(6)
        layout.addLayout(head)
        layout.addWidget(self.progress_bar)
        layout.addWidget(self.steps_label)
        box.setVisible(False)
        return box

    def _show_saved_path(self, *_args) -> None:
        """Before Start, the overview shows how far a saved path for this topic got."""
        if not self.history:
            self.path = self._load_path(self.subject, self.topic_text) if self.subject and self.mode_key == "zero" else None
            if hasattr(self, "browser"):
                self._render()
        self._render_progress()

    def _render_progress(self) -> None:
        path = self.path if self.mode_key == "zero" else None
        self.progress.setVisible(path is not None)
        if path is None:
            return
        total, done = len(path.steps), path.done_count
        self.progress_bar.setRange(0, total)
        self.progress_bar.setValue(done)
        where = f"<b>{html.escape(path.topic or WHOLE_COURSE)}</b> · {done} of {total} steps learned"
        if path.finished:
            where += " · <b>path complete</b>, now a review across all steps"
        elif path.step is not None:
            where += f"<br>Now: step {path.current + 1}: {html.escape(path.step.title)}"
            if path.step.goals:
                left = path.step.open_goals
                where += f" · {len(path.step.goals) - len(left)} of {len(path.step.goals)} objectives asked and answered"
                if left:
                    where += f"<br><small>Still to be asked: {html.escape(', '.join(goal.id for goal in left))}</small>"
        if path.origin == "ai":
            where += "<br><small>Drafted by the local AI from your material: the study data had no objectives for this topic yet.</small>"
        self.progress_title.setText(where)
        rows = []
        for n, step in enumerate(path.steps):
            mark = "✓" if step.done else ("▶" if n == path.current else "○")
            star = " ★" if step.importance >= 3 else ""
            title = html.escape(step.title) + star
            title = f"<b>{title}</b>" if n == path.current else title
            rows.append(f"{mark} <a href='step:{n}'>{n + 1}. {title}</a>")
        self.steps_label.setText("<br>".join(rows) + "<br><small>★ central for the exam · click a step to work on it</small>")
        has_chat = bool(self.history)
        self.done_btn.setEnabled(has_chat and not self.busy and not path.finished)
        self.reset_btn.setEnabled(not self.busy)

    def _save_path(self) -> None:
        if self.path is not None and self.subject is not None:
            try:
                learning_path.save(self.subject, self.path)
            except OSError as exc:
                self.status.emit(f"Could not save the learning path: {exc}")

    def complete_step(self) -> None:
        """Tick the current step; in a running chat the tutor goes straight on to the next one."""
        if self.path is None or self.busy:
            return
        step = self.path.step
        if not self.path.complete_current():
            missing = ", ".join(goal.id for goal in step.open_goals) if step else ""
            self.hint.setText(f"Not ticked yet: the tutor still has to ask about {missing}.")
            if self.history:
                self._ask(f"Ask me about the open objectives of this step first: {missing}.", auto=True,
                          german=f"Frag mich zuerst zu den offenen Lernzielen dieses Schritts ab: {missing}.")
            return
        self._save_path()
        self._render_progress()
        if self.history:
            self._ask(learning_path.next_step_opener(self.path, False), auto=True, german=learning_path.next_step_opener(self.path, True))

    def go_to_step(self, index: int) -> None:
        if self.path is None or self.busy:
            return
        self.path.go_to(index)
        self._save_path()
        self._render_progress()
        if self.history:
            self._ask(learning_path.next_step_opener(self.path, False), auto=True, german=learning_path.next_step_opener(self.path, True))

    def reset_path(self) -> None:
        if self.subject is None or self.busy:
            return
        answer = QMessageBox.question(self, "Restart learning path", "Untick every step of this learning path and start it again?")
        if answer != QMessageBox.Yes:
            return
        learning_path.forget(self.subject, self.topic_text)
        self.start()

    def open_link(self, url: QUrl) -> None:
        kind, _, rest = url.toString().partition(":")
        if kind == "step":
            if rest.isdigit():
                self.go_to_step(int(rest))
            return
        if kind == "next":
            self.complete_step()
            return
        if kind == "mode":
            self.start_mode(rest)
            return
        if kind == "apps":
            what, _, name = rest.partition(":")
            if name:
                self.mark_app(unquote(name), what == "learning")
            return
        if kind == "break":
            if rest == "take":
                self.take_break()
            elif rest == "snooze":
                self.snooze_break()
            return
        if kind == "choice":
            turn, _, letter = rest.partition(":")
            if turn.isdigit():
                self.answer_choice(int(turn), letter)
            return
        if kind != "src":
            return
        turn, _, n = rest.partition(":")
        try:
            hit = self.history[int(turn)].sources[int(n) - 1]
        except (ValueError, IndexError):
            return
        self.hitActivated.emit(hit)


_RIGHT = re.compile(r"^(richtig|genau|korrekt|stimmt|super|sehr gut|perfekt|exakt|correct|exactly|right|yes|great|perfect|excellent|well done)\b", re.I)
_WRONG = re.compile(r"^(nicht ganz|fast|leider|falsch|nein|nicht richtig|not quite|almost|close|incorrect|wrong|no\b|unfortunately)", re.I)


_CHOICE_MARK = re.compile(r"\s+[✓✗] \((?:right|wrong; right is .*)\)$")  # the hint for the tutor, not for the student's eyes


def _verdict(text: str) -> str:
    """Whether a reply opens by saying the student was right or wrong: the card's edge shows it."""
    start = re.sub(r"^[\W_]+", "", text.strip())[:40]
    if _WRONG.match(start):
        return "wrong"
    if _RIGHT.match(start):
        return "right"
    return ""


def _inline(markdown: str) -> str:
    """Markdown for one line inside a table cell: without the paragraph around it."""
    body = markdown_html(markdown)
    return re.sub(r"^\s*<p[^>]*>|</p>\s*$", "", body.strip())
