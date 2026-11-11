"""Asks what each imported PDF is (slides, past exam or task) while showing its pages.

One file at a time: the type the file name or first page suggests is picked already,
so a deck named "Vorlesung 3" needs one click. "Use this for the other files" ends
the questions for a whole batch of the same kind.
"""

from __future__ import annotations

from pathlib import Path

import pymupdf
from PySide6.QtCore import Qt
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QRadioButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ..services.pdf_tools import guess_kind
from . import style

PREVIEW_WIDTH = 380  # px a page is drawn at
PREVIEW_PAGES = 8  # enough to tell a slide deck from an exercise sheet, quick to draw
CHOICES = (  # folder, button text
    ("slides", "&Slides · this lecture"),
    ("exams", "Past &exam · whole subject"),
    ("exercises", "&Task · whole subject"),
)


def render_pages(path: Path, width: int = PREVIEW_WIDTH, limit: int = PREVIEW_PAGES, dpr: float = 1.0) -> tuple[list[QPixmap], int, str]:
    """The first ``limit`` pages drawn ``width`` px wide, the page count, and why
    there is no picture ("" when there is one)."""
    try:
        with pymupdf.open(path) as doc:
            if doc.needs_pass:
                return [], doc.page_count, "Password protected — UniVerse asks for the password after the import."
            pages = []
            for page in doc.pages(0, min(limit, doc.page_count)):
                zoom = width * dpr / max(page.rect.width, 1)
                pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False)
                image = QImage(pix.samples, pix.width, pix.height, pix.stride, QImage.Format.Format_RGB888).copy()
                pixmap = QPixmap.fromImage(image)
                pixmap.setDevicePixelRatio(dpr)
                pages.append(pixmap)
            return pages, doc.page_count, ""
    except Exception as exc:  # a broken PDF: still importable, the viewer will say more
        return [], 0, f"This PDF can't be shown: {exc}"


def _size(path: Path) -> str:
    size = path.stat().st_size
    return f"{size / 1e6:.1f} MB" if size >= 1e5 else f"{max(1, round(size / 1e3))} KB"


class ImportDialog(QDialog):
    """Walks through ``pdfs``; afterwards ``kinds`` maps each file to import to its
    folder ("slides", "exams", "exercises"). Skipped files are not in it."""

    def __init__(self, pdfs: list[Path], parent=None):
        super().__init__(parent)
        self.pdfs = pdfs
        self.index = 0
        self.kinds: dict[Path, str] = {}

        self.name = QLabel(objectName="importName")
        font = self.name.font()
        font.setBold(True)
        self.name.setFont(font)
        self.name.setWordWrap(True)
        self.info = QLabel()
        self.info.setWordWrap(True)
        self.info.setStyleSheet(f"color: {style.NEUTRAL};")

        self.page_box = QWidget()
        self.page_layout = QVBoxLayout(self.page_box)
        self.page_layout.setSpacing(style.SPACE[2])
        self.page_layout.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
        self.preview = QScrollArea()
        self.preview.setWidget(self.page_box)
        self.preview.setWidgetResizable(True)
        self.preview.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.preview.setMinimumWidth(PREVIEW_WIDTH + 2 * style.SPACE[3] + 16)  # room for the scroll bar

        self.group = QButtonGroup(self)
        self.choice_buttons: dict[str, QRadioButton] = {}
        side = QVBoxLayout()
        side.addWidget(self.name)
        side.addWidget(self.info)
        side.addSpacing(style.SPACE[3])
        side.addWidget(QLabel("What is this?"))
        for kind, text in CHOICES:
            button = QRadioButton(text)
            self.group.addButton(button)
            self.choice_buttons[kind] = button
            side.addWidget(button)
        side.addSpacing(style.SPACE[2])
        self.same_for_rest = QCheckBox()
        self.same_for_rest.toggled.connect(self._update_buttons)
        side.addWidget(self.same_for_rest)
        side.addStretch()

        self.buttons = QDialogButtonBox()
        self.next_btn = self.buttons.addButton("Import", QDialogButtonBox.ButtonRole.AcceptRole)
        self.skip_btn = self.buttons.addButton("Skip File", QDialogButtonBox.ButtonRole.ActionRole)
        self.skip_btn.setToolTip("Leave this file out and go on with the next one")
        cancel = self.buttons.addButton(QDialogButtonBox.StandardButton.Cancel)
        for button in (self.skip_btn, cancel):
            button.setAutoDefault(False)  # else whichever has focus turns into the blue Return button
        self.next_btn.setDefault(True)
        self.next_btn.setFocus()
        self.buttons.accepted.connect(self._next)
        self.buttons.rejected.connect(self.reject)
        self.skip_btn.clicked.connect(self._skip)

        body = QHBoxLayout()
        body.addWidget(self.preview, 1)
        body.addSpacing(style.SPACE[3])
        body.addLayout(side)
        layout = QVBoxLayout(self)
        layout.addLayout(body, 1)
        layout.addWidget(self.buttons)
        self.resize(780, 620)
        self._show_current()

    @property
    def current(self) -> Path:
        return self.pdfs[self.index]

    def chosen_kind(self) -> str:
        return next(kind for kind, button in self.choice_buttons.items() if button.isChecked())

    def choose(self, kind: str) -> None:
        self.choice_buttons[kind].setChecked(True)

    def _show_current(self) -> None:
        path, total = self.current, len(self.pdfs)
        self.setWindowTitle("Import documents" + (f" — {self.index + 1} of {total}" if total > 1 else ""))
        self.name.setText(path.name)
        while self.page_layout.count():
            widget = self.page_layout.takeAt(0).widget()
            if widget is not None:
                widget.deleteLater()
        pages, count, problem = render_pages(path, dpr=self.devicePixelRatioF())
        for pixmap in pages:
            label = QLabel()
            label.setPixmap(pixmap)
            label.setStyleSheet("border: 1px solid rgba(128, 128, 128, 0.35);")
            self.page_layout.addWidget(label)
        if problem or count > len(pages):
            note = QLabel(problem or f"… and {count - len(pages)} more page{'s' * (count - len(pages) != 1)}")
            note.setWordWrap(True)
            note.setAlignment(Qt.AlignmentFlag.AlignCenter)
            note.setStyleSheet(f"color: {style.NEUTRAL}; padding: {style.SPACE[3]}px;")
            self.page_layout.addWidget(note)
        self.preview.verticalScrollBar().setValue(0)
        self.info.setText(" · ".join(filter(None, [f"{count} page{'s' * (count != 1)}" if count else "", _size(path)])))
        self.choose(guess_kind(path))
        rest = total - self.index - 1
        self.same_for_rest.setText("Use this for the next file too" if rest == 1 else f"Use this for the other {rest} files too")
        self.same_for_rest.setChecked(False)
        self.same_for_rest.setVisible(rest > 0)
        self.skip_btn.setVisible(total > 1)
        self._update_buttons()

    def _update_buttons(self) -> None:
        last = self.index == len(self.pdfs) - 1
        self.next_btn.setText("Import All" if self.same_for_rest.isChecked() else "Import" if last else "Next")

    def _advance(self) -> None:
        self.index += 1
        if self.index < len(self.pdfs):
            self._show_current()
        else:
            self.accept()

    def _next(self) -> None:
        kind = self.chosen_kind()
        rest = self.pdfs[self.index :] if self.same_for_rest.isChecked() else [self.current]
        self.kinds.update(dict.fromkeys(rest, kind))
        if self.same_for_rest.isChecked():
            self.accept()
        else:
            self._advance()

    def _skip(self) -> None:
        self._advance()
