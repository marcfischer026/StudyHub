"""Slide / PDF viewer rendered with PyMuPDF.

All pages sit in one continuous, scrollable column (like Preview). Pages are
rendered lazily — only those near the viewport hold a pixmap — so long slide
decks stay fast and light on memory.

Text on a slide can be selected and copied (drag across it, ⌘C or right-click),
and the highlighter marks text — or any area, e.g. a diagram — in a colour.
Highlights are saved into the PDF as standard annotations, so Preview and other
readers show them too.

The text tool writes onto a page: a click puts a text box there (a standard
FreeText annotation), a click on one edits it. Form fields — a name line, a
checkbox, a drop-down — fill in with a click whatever tool is on.

The snip tool clips any area — a chart, a table, a diagram — into the notes,
with the text and tables found in it, so the Claude export can read them.
"""

from __future__ import annotations

import re
from pathlib import Path

import pymupdf
import shiboken6
from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, QRectF, QSize, QSizeF, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QActionGroup, QColor, QFont, QImage, QKeySequence, QPainter, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QScrollArea,
    QSpinBox,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from . import icons, style
from .platform import floating
from .style import ACCENT

PAGE_GAP = 12
REMEMBERED_POSITIONS = 300  # PDFs whose last page is kept; the oldest drop out
GLASS_ROOM = 56  # extra space below the last page for the floating controls
KEEP_RENDERED = 6  # pages beyond this distance from the viewport drop their pixmap
WORD_SLACK = 3  # points: a press this close to a word starts a text selection, not an area
HIGHLIGHT_COLORS = {  # name -> RGB 0..1, as PDF annotations store them
    "Yellow": (1.0, 0.92, 0.23),
    "Green": (0.56, 0.93, 0.47),
    "Blue": (0.53, 0.81, 0.98),
    "Pink": (1.0, 0.6, 0.8),
}
SELECTION_COLOR = QColor(ACCENT)
SELECTION_COLOR.setAlpha(70)
AREA_OPACITY = 0.35
MARK_TYPES = [pymupdf.PDF_ANNOT_HIGHLIGHT, pymupdf.PDF_ANNOT_SQUARE]  # what "Remove highlight" removes
ERASE_TYPES = MARK_TYPES + [pymupdf.PDF_ANNOT_FREE_TEXT]  # what the Unmark tool removes: written text too
TEXT_SIZE = 11  # points: text written onto a page, until the student picks another size
TEXT_SIZES = (6, 7, 8, 9, 10, 11, 12, 14, 16, 18, 20, 24, 28, 32, 40, 48)  # the steps A− / A+ go through
TEXT_FONT = "helv"  # a PDF base font: every reader shows it, umlauts included
TEXT_COLOR = (0.0, 0.0, 0.0)
FIELD_TYPES = {  # form fields a click fills in
    pymupdf.PDF_WIDGET_TYPE_TEXT,
    pymupdf.PDF_WIDGET_TYPE_CHECKBOX,
    pymupdf.PDF_WIDGET_TYPE_RADIOBUTTON,
    pymupdf.PDF_WIDGET_TYPE_COMBOBOX,
    pymupdf.PDF_WIDGET_TYPE_LISTBOX,
}
FIGURE_WIDTH = 1600  # pixels a clipped figure is rendered at (sharp on Retina and for Claude)


def clip_figure(page: pymupdf.Page, area: pymupdf.Rect) -> tuple[bytes, str, list[str]]:
    """A PNG of ``area`` plus the text and the tables (as Markdown) inside it."""
    scale = max(2.0, min(6.0, FIGURE_WIDTH / max(area.width, 1)))
    png = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), clip=area, alpha=False).tobytes("png")
    # Whole words the box touches: a box drawn roughly around a chart often cuts its labels.
    text = selection_text([w for w in page.get_text("words") if pymupdf.Rect(w[:4]).intersects(area)])
    tables = []
    try:
        for table in page.find_tables(clip=area).tables:
            if table.row_count > 1 and table.col_count > 1:
                tables.append(table.to_markdown(clean=False).strip())
    except Exception:  # table detection is best effort (old PyMuPDF, odd layouts)
        pass
    return png, text, tables


def selection_text(words: list[tuple]) -> str:
    """Words from ``page.get_text("words")`` joined back into lines."""
    out, last = [], None
    for w in words:
        line = (w[5], w[6])
        if last is not None:
            out.append(" " if line == last else "\n")
        out.append(w[4])
        last = line
    return "".join(out)


def line_rects(words: list[tuple]) -> list[pymupdf.Rect]:
    """One rectangle per text line covered by ``words`` — what a highlight marks."""
    lines: dict[tuple, pymupdf.Rect] = {}
    for w in words:
        rect = pymupdf.Rect(w[:4])
        key = (w[5], w[6])
        lines[key] = lines[key] | rect if key in lines else rect
    return list(lines.values())


def text_box(origin: pymupdf.Point, text: str, size: float = TEXT_SIZE) -> pymupdf.Rect:
    """The box ``text`` needs with its top left at ``origin``, as seen on the page."""
    lines = text.split("\n") or [""]
    # The annotation draws with inner margins: a tighter box wraps the longest line.
    width = max(pymupdf.get_text_length(line, TEXT_FONT, size) for line in lines) + size * 1.6 + 4
    return pymupdf.Rect(origin.x, origin.y, origin.x + width, origin.y + lines_height(len(lines), size))


def lines_height(lines: int, size: float) -> float:
    return lines * size * 1.35 + 6


def wrapped_lines(text: str, width: float, size: float = TEXT_SIZE) -> int:
    """How many lines ``text`` takes in a text box ``width`` points wide (words wrap, as the PDF draws them)."""
    room = max(width - size * 1.6 - 4, size)
    count = 0
    for paragraph in text.split("\n"):
        count += 1
        line = ""
        for word in paragraph.split(" "):
            candidate = f"{line} {word}" if line else word
            if line and pymupdf.get_text_length(candidate, TEXT_FONT, size) > room:
                count += 1
                line = word
            else:
                line = candidate
    return count


def step_size(size: float, step: int) -> float:
    """The next size in :data:`TEXT_SIZES` up (``step`` 1) or down (-1) from ``size``."""
    if step > 0:
        return next((s for s in TEXT_SIZES if s > size + 0.01), TEXT_SIZES[-1])
    return next((s for s in reversed(TEXT_SIZES) if s < size - 0.01), TEXT_SIZES[0])


def font_size_of(doc: pymupdf.Document, annot) -> float:
    """The font size a text annotation was written in (its /DA string), else the default."""
    try:
        kind, value = doc.xref_get_key(annot.xref, "DA")
        match = re.search(r"([\d.]+)\s+Tf", value or "")
        return float(match.group(1)) if match and float(match.group(1)) > 0 else TEXT_SIZE
    except Exception:
        return TEXT_SIZE


def is_on(value) -> bool:
    """A checkbox's or radio button's value: PyMuPDF gives a state name ("Off", "Yes") or a bool."""
    return value not in (None, False, "", "Off")


class _ResizeGrip(QWidget):
    """The corner of a text box: dragging it sets the box's size, and the text wraps inside."""

    SIZE = 12

    def __init__(self, editor: "PageTextEditor"):
        super().__init__(editor)
        self.editor = editor
        self.setFixedSize(self.SIZE, self.SIZE)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)  # grabbing it must not end the typing
        self.setCursor(Qt.CursorShape.SizeFDiagCursor)
        self.setToolTip("Drag to size the box; the text wraps inside it")
        self._start: tuple[QPointF, QSize] | None = None

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(ACCENT))
        n = self.SIZE
        painter.drawPolygon([QPointF(n, 2), QPointF(n, n), QPointF(2, n)])
        painter.end()

    def mousePressEvent(self, event) -> None:
        self._start = (event.globalPosition(), self.editor.size())

    def mouseMoveEvent(self, event) -> None:
        if self._start is not None:
            origin, size = self._start
            delta = event.globalPosition() - origin
            zoom = self.editor.zoom
            self.editor.set_box(QSizeF((size.width() + delta.x()) / zoom, (size.height() + delta.y()) / zoom))

    def mouseReleaseEvent(self, event) -> None:
        self._start = None


class _SizeBar(QFrame):
    """A small bar above the text being typed: font size down and up, and the box back to fit its text."""

    def __init__(self, editor: "PageTextEditor"):
        super().__init__(editor.parentWidget())
        self.editor = editor
        self.setObjectName("pageTextBar")
        self.setStyleSheet(
            "#pageTextBar { background: rgba(255, 255, 255, 245); border: 1px solid rgba(0, 0, 0, 60); border-radius: 6px; }"
            "#pageTextBar QToolButton, #pageTextBar QLabel { color: #111; background: transparent; border: none; padding: 1px 4px; }"
            "#pageTextBar QToolButton:hover { background: rgba(0, 0, 0, 20); border-radius: 4px; }"
        )
        layout = QHBoxLayout(self)
        layout.setContentsMargins(2, 1, 2, 1)
        layout.setSpacing(0)

        def button(text: str, tip: str, action) -> QToolButton:
            b = QToolButton(text=text)
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)  # the text keeps the focus, so typing goes on
            b.setToolTip(tip)
            b.clicked.connect(action)
            layout.addWidget(b)
            return b

        self.smaller = button("A−", "Smaller text (⌘−)", lambda: editor.step_size(-1))
        self.label = QLabel()
        layout.addWidget(self.label)
        self.larger = button("A+", "Larger text (⌘+)", lambda: editor.step_size(1))
        self.fit = button("Fit", "Box fits the text again (no wrapping)", lambda: editor.set_box(None)) if editor.resizable else None
        self.refresh()

    def refresh(self) -> None:
        self.label.setText(f"{self.editor.size_pt:g} pt")
        self.smaller.setEnabled(self.editor.size_pt > TEXT_SIZES[0])
        self.larger.setEnabled(self.editor.size_pt < TEXT_SIZES[-1])
        if self.fit is not None:
            self.fit.setVisible(self.editor.box is not None)
        self.adjustSize()
        geo = self.editor.geometry()
        y = geo.y() - self.height() - 4
        if y < 0:  # no room above: below the box
            y = geo.bottom() + 4
        x = max(0, min(geo.x(), self.parentWidget().width() - self.width()))
        self.move(x, y)
        self.raise_()


class PageTextEditor(QPlainTextEdit):
    """Typing straight onto the page: a text box or a form field. It saves when it loses focus
    (or on Return in a one-line field, ⌘Return in any), Esc drops the change.

    The bar above it sets the font size (also ⌘+ / ⌘−); a text box also gets a corner to drag
    to any size, and its text then wraps inside. ``on_done`` gets ``(text, size, box)`` — ``box``
    in points, or None for a box that fits its text — or None when the change is dropped."""

    def __init__(
        self, parent: QWidget, text: str, size_pt: float, zoom: float, single_line: bool, on_done,
        resizable: bool = True, box: QSizeF | None = None,
    ):
        super().__init__(parent)
        self._on_done = on_done
        self._single_line = single_line
        self._done = False
        self.zoom = zoom
        self.size_pt = float(size_pt)
        self.resizable = resizable
        self.box: QSizeF | None = box if resizable else None
        self._min_size = QSize(0, 0)
        self.setObjectName("pageTextEditor")
        self.setFrameShape(QPlainTextEdit.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.document().setDocumentMargin(1)
        # The page is paper whatever the theme: dark ink on white, framed in the accent.
        self.setStyleSheet(
            f"#pageTextEditor {{ background: rgba(255, 255, 255, 235); color: #111; border: 1px solid {ACCENT}; border-radius: 2px; }}"
        )
        self.setPlainText(text)
        self.moveCursor(self.textCursor().MoveOperation.End)
        self.grip = _ResizeGrip(self) if resizable else None
        self.bar = _SizeBar(self)
        self._apply_font()
        self.textChanged.connect(self._grow)

    def _apply_font(self) -> None:
        font = QFont("Helvetica")
        font.setPixelSize(max(4, round(self.size_pt * self.zoom)))
        self.setFont(font)
        # Inner margins as the PDF draws them, so lines wrap where they will on the page.
        side = round((self.size_pt * 0.8 + 1) * self.zoom) if self.resizable else 2
        self.setViewportMargins(side, round(self.zoom), side, 0)

    def place(self, rect: QRect) -> None:
        """Put the editor at ``rect``; a form field's editor stays at least that big."""
        self.move(rect.topLeft())
        self._min_size = QSize(0, 0) if self.resizable else rect.size()
        self.resize(rect.size())
        self._grow()

    def set_box(self, box: QSizeF | None) -> None:
        """Size the box (points), or None to fit it to the text again."""
        if not self.resizable:
            return
        if box is not None:
            box = QSizeF(max(box.width(), self.size_pt * 3 + 6), max(box.height(), lines_height(1, self.size_pt)))
        self.box = box
        self._grow()

    def step_size(self, step: int) -> None:
        self.size_pt = step_size(self.size_pt, step)
        self._apply_font()
        self._grow()

    def _grow(self) -> None:
        text = self.toPlainText()
        z = self.zoom
        if self.box is not None:
            self.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
            height = max(self.box.height(), lines_height(wrapped_lines(text, self.box.width(), self.size_pt), self.size_pt))
            size = QSize(round(self.box.width() * z), round(height * z))
        else:
            self.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
            if self.resizable:
                fit = text_box(pymupdf.Point(0, 0), text or " ", self.size_pt)
                size = QSize(round(fit.width * z), round(fit.height * z))
            else:  # a form field: as the text needs, at least the field
                metrics = self.fontMetrics()
                lines = text.split("\n")
                size = QSize(
                    max(metrics.horizontalAdvance(line) for line in lines) + metrics.averageCharWidth() * 2 + 6,
                    metrics.lineSpacing() * len(lines) + 6,
                )
            size = size.expandedTo(self._min_size)
            if self.parentWidget() is not None:  # stay on the page
                room = self.parentWidget().width() - self.x()
                size.setWidth(min(size.width(), max(room, self._min_size.width())))
        self.resize(size)
        if self.grip is not None:
            self.grip.move(self.width() - self.grip.width(), self.height() - self.grip.height())
            self.grip.raise_()
        self.bar.refresh()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.bar.show()

    def keyPressEvent(self, event) -> None:
        key, mods = event.key(), event.modifiers()
        if key == Qt.Key.Key_Escape:
            self.finish(save=False)
            return
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and (self._single_line or mods & Qt.KeyboardModifier.ControlModifier):
            self.finish()
            return
        if mods & Qt.KeyboardModifier.ControlModifier and key in (Qt.Key.Key_Plus, Qt.Key.Key_Equal, Qt.Key.Key_Minus):
            self.step_size(-1 if key == Qt.Key.Key_Minus else 1)
            return
        super().keyPressEvent(event)

    def focusOutEvent(self, event) -> None:
        super().focusOutEvent(event)
        if event.reason() != Qt.FocusReason.PopupFocusReason:  # the right-click menu is not leaving
            self.finish()

    def finish(self, save: bool = True) -> None:
        if self._done:
            return
        self._done = True
        text = self.toPlainText().rstrip()
        self.hide()
        self.bar.hide()
        self.bar.deleteLater()
        self.deleteLater()
        self._on_done((text, self.size_pt, self.box) if save else None)


class SlidePage(QLabel):
    """One rendered page; turns mouse drags into text selections and highlights."""

    def __init__(self, viewer: "PdfViewer", index: int):
        super().__init__()
        self.viewer = viewer
        self.index = index
        self.setObjectName("slidePage")
        self.setMouseTracking(True)  # I-beam cursor over text

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.viewer._begin_drag(self.index, event.position())
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if event.buttons() & Qt.MouseButton.LeftButton:
            self.viewer._continue_drag(self.index, event.position())
        else:
            self.viewer._update_cursor(self, event.position())

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.viewer._end_drag(self.index)

    def mouseDoubleClickEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.viewer._select_line_at(self.index, event.position())

    def contextMenuEvent(self, event) -> None:
        self.viewer._context_menu(self.index, event.pos(), event.globalPos())

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        rects = self.viewer._selection_rects(self.index)
        if rects:
            painter = QPainter(self)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(SELECTION_COLOR)
            for rect in rects:
                painter.drawRect(rect)
            painter.end()


class PdfViewer(QWidget):
    figureClipped = Signal(dict)  # {"png": bytes, "pdf", "page", "text", "tables"}
    linkRequested = Signal(dict)  # {"pdf", "page"}: put a link to this page into the notes
    pageChanged = Signal(int)  # the shown page: another page, or another PDF

    def __init__(self, parent=None):
        """Shows one PDF; :class:`DocumentsPanel` picks which."""
        super().__init__(parent)
        self.path: Path | None = None
        self.doc: pymupdf.Document | None = None
        self.zoom = 1.0
        self.fit_mode = True  # zoom follows the panel width until the user zooms by hand
        self.page_labels: list[SlidePage] = []
        self._shown: tuple[Path, int] | None = None  # what pageChanged last said
        self.positions: dict[str, int] = {}  # PDF path -> page it was left on; the window keeps it across restarts
        self._jumping = False  # on the way to a page: the ones passed are not page turns
        self._settle = QTimer(self, singleShot=True, interval=1500)  # scrolled pages count once they stay
        self._settle.timeout.connect(self._emit_settled)
        self._pending: int | None = None
        self._rendered: set[int] = set()
        self._queue: list[int] = []  # pages waiting to be rendered, the most needed first
        self._render_timer = QTimer(self, singleShot=True, interval=0)
        self._render_timer.timeout.connect(self._render_next)
        self._words: dict[int, list[tuple]] = {}  # page -> get_text("words"), filled on demand
        self.highlight_color = "Yellow"
        # Current selection: a page plus either a word range or a dragged area.
        self._sel_page: int | None = None
        self._sel_words: list[tuple] = []
        self._sel_area: pymupdf.Rect | None = None  # unrotated PDF coordinates
        self._drag_start: pymupdf.Point | None = None
        self._drag_word: int | None = None  # index of the word the drag started on
        self._fields: dict[int, list[tuple[pymupdf.Rect, int, int]]] = {}  # page -> (rect, xref, type) of its form fields
        self._editor: PageTextEditor | None = None
        self.text_size = float(TEXT_SIZE)  # the size the last text was written in: the next one starts there

        self.prev_btn = QToolButton()
        self.prev_btn.setIcon(icons.icon("chevron-left"))
        self.prev_btn.setToolTip("Previous page (←)")
        self.prev_btn.clicked.connect(lambda: self.go_to_page(self.page.value() - 1))
        self.next_btn = QToolButton()
        self.next_btn.setIcon(icons.icon("chevron-right"))
        self.next_btn.setToolTip("Next page (→)")
        self.next_btn.clicked.connect(lambda: self.go_to_page(self.page.value() + 1))
        self.page = QSpinBox(minimum=1, maximum=1)
        self.page.setKeyboardTracking(False)
        self.page.valueChanged.connect(self.go_to_page)
        self.page_count = QLabel("/ 0")
        zoom_out = QToolButton()
        zoom_out.setIcon(icons.icon("zoom-out"))
        zoom_out.setToolTip("Zoom out")
        zoom_out.clicked.connect(lambda: self._set_zoom(self.zoom / 1.2))
        zoom_in = QToolButton()
        zoom_in.setIcon(icons.icon("zoom-in"))
        zoom_in.setToolTip("Zoom in")
        zoom_in.clicked.connect(lambda: self._set_zoom(self.zoom * 1.2))
        fit = QToolButton(text="Fit")
        fit.setIcon(icons.icon("move-horizontal"))
        fit.setToolTip("Fit pages to the panel width")
        fit.clicked.connect(self.fit_width)
        self.highlighter = QToolButton(text="Mark", checkable=True)
        self.highlighter.setToolTip(
            "Highlighter: drag over text — or over any area, e.g. a diagram — to mark it.\n"
            "Right-click a highlight to remove it. Pick the colour from the arrow menu."
        )
        self.highlighter.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        colors = QMenu(self.highlighter)
        group = QActionGroup(colors)
        for name in HIGHLIGHT_COLORS:
            action = QAction(name, colors, checkable=True, checked=name == self.highlight_color)
            action.setIcon(self._swatch(name))
            action.triggered.connect(lambda _=False, n=name: self._pick_color(n))
            group.addAction(action)
            colors.addAction(action)
        self.highlighter.setMenu(colors)
        self.highlighter.setIcon(self._swatch(self.highlight_color))
        self.highlighter.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.snipper = QToolButton(text="Snip", checkable=True)
        self.snipper.setIcon(icons.icon("scissors"))
        self.snipper.setToolTip(
            "Snip: drag a box around a chart, table or diagram to put it into your notes.\n"
            "Text and tables inside it go along, so Claude can read them in the export."
        )
        self.writer = QToolButton(text="Text", checkable=True)
        self.writer.setIcon(icons.icon("type"))
        self.writer.setToolTip(
            "Text: click anywhere on a page to write there, e.g. an answer on an exercise sheet.\n"
            "Click your text again to change it; Unmark removes it. Form fields fill in with a click anyway."
        )
        self.eraser = QToolButton(text="Unmark", checkable=True)
        self.eraser.setIcon(icons.icon("eraser"))
        self.eraser.setToolTip(
            "Unmark: click a highlight or a text you wrote to remove it, or drag a box to remove everything it touches."
        )
        tools = (self.snipper, self.highlighter, self.writer, self.eraser)  # at most one is on
        for tool in tools:
            tool.toggled.connect(
                lambda on, tool=tool: (
                    [other.setChecked(False) for other in tools if on and other is not tool],
                    self.clear_selection(),
                    self._close_editor(),
                )
            )

        # Full and short labels: the short ones keep every tool reachable in a narrow panel.
        self._labels = ((self.snipper, "Snip", ""), (self.highlighter, "Mark", ""), (self.eraser, "Unmark", ""), (fit, "Fit", ""))
        self._compact = False
        self.writer.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)  # its label would crowd out the others at half a screen
        for button in (self.snipper, self.eraser, fit):
            button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)

        nav = QHBoxLayout()
        nav.setSpacing(2)
        for w in (self.prev_btn, self.page, self.page_count, self.next_btn):
            nav.addWidget(w)
        nav.addStretch()
        nav.addWidget(self.snipper)
        nav.addWidget(self.highlighter)
        nav.addWidget(self.writer)
        nav.addWidget(self.eraser)
        for w in (zoom_out, zoom_in, fit):
            nav.addWidget(w)

        self.pages = QWidget()
        self.pages_layout = QVBoxLayout(self.pages)
        self.pages_layout.setSpacing(PAGE_GAP)
        self.pages_layout.setContentsMargins(PAGE_GAP, PAGE_GAP, PAGE_GAP, PAGE_GAP)
        self.pages_layout.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
        # Laid over the page area, not into the page column: there a wrapped label is cut off.
        self.message = QLabel("", alignment=Qt.AlignmentFlag.AlignCenter, wordWrap=True)
        self.message.setObjectName("muted")
        self.message.setContentsMargins(style.SPACE[4], style.SPACE[4], style.SPACE[4], style.SPACE[4])

        self.scroll = QScrollArea(widgetResizable=True)
        self.scroll.setWidget(self.pages)
        self.scroll.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.scroll.verticalScrollBar().valueChanged.connect(self._update_visible)
        self.message.setParent(self.scroll.viewport())
        self.scroll.viewport().installEventFilter(self)
        self.scroll.installEventFilter(self)  # ← / → flip slides; ↑ ↓ and the trackpad scroll
        self._refit = QTimer(self, singleShot=True, interval=120)
        self._refit.timeout.connect(self._refit_now)
        copy = QShortcut(QKeySequence.StandardKey.Copy, self, context=Qt.ShortcutContext.WidgetWithChildrenShortcut)
        copy.activated.connect(self.copy_selection)
        select_all = QShortcut(QKeySequence.StandardKey.SelectAll, self, context=Qt.ShortcutContext.WidgetWithChildrenShortcut)
        select_all.activated.connect(lambda: self._select_page(self.page.value() - 1))
        escape = QShortcut(QKeySequence(Qt.Key.Key_Escape), self, context=Qt.ShortcutContext.WidgetWithChildrenShortcut)
        escape.activated.connect(self.clear_selection)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.addLayout(nav)
        layout.addWidget(self.scroll, 1)
        self._nav = nav
        self._glass = None
        if floating.available():
            # macOS 26: the controls float over the slide in a Liquid Glass capsule, like Preview.
            for i in range(nav.count()):
                if nav.itemAt(i).widget() is not None:
                    nav.itemAt(i).widget().hide()
            F = floating
            self._glass = F.attach(
                self.scroll,
                [
                    F.Button("chevron.left", self.prev_btn, keep=F.MUST),
                    F.Text(self._page_text, tooltip="Go to page…", on_click=self._ask_page),
                    F.Button("chevron.right", self.next_btn, keep=F.MUST),
                    F.DIVIDER,
                    F.Button("minus.magnifyingglass", zoom_out, keep=F.LOW),
                    F.Button("plus.magnifyingglass", zoom_in, keep=F.LOW),
                    F.Button("arrow.left.and.right", fit, keep=F.LOW),
                    F.DIVIDER,
                    F.Button("scissors", self.snipper),
                    F.Button("highlighter", self.highlighter),
                    F.Menu("paintpalette", "Highlight colour", self.highlighter.menu, color=lambda: QColor.fromRgbF(*HIGHLIGHT_COLORS[self.highlight_color]).name()),
                    F.Button("textformat", self.writer),
                    F.Button("eraser", self.eraser),
                ],
                visible=lambda: self.doc is not None,
            )
            # The last page can scroll up above the capsule.
            self.pages_layout.setContentsMargins(PAGE_GAP, PAGE_GAP, PAGE_GAP, PAGE_GAP + GLASS_ROOM)
        self._full_width = nav.sizeHint().width() + 8
        self._set_compact(True)  # the narrow size is the minimum; resizeEvent widens the labels
        nav.invalidate()  # forget the size measured with the full labels
        self.setMinimumWidth(layout.minimumSize().width())

    def _set_compact(self, compact: bool) -> None:
        if compact == self._compact:
            return
        self._compact = compact
        for button, full, short in self._labels:
            button.setText(short if compact else full)
            if compact and not short:
                button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
            else:
                button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._set_compact(event.size().width() < self._full_width)

    def _page_text(self) -> str:
        return f"{self.page.value()} / {len(self.page_labels)}" if self.doc is not None else ""

    def _ask_page(self) -> None:
        number, ok = QInputDialog.getInt(self, "Go to Page", "Page:", self.page.value(), 1, max(1, len(self.page_labels)))
        if ok:
            self.go_to_page(number)

    def _glass_changed(self) -> None:
        if self._glass is not None:
            self._glass.refresh()

    # --- file ---------------------------------------------------------------

    def current(self) -> tuple[str, int] | None:
        """Open file name and page, if a PDF is showing."""
        return (self.path.name, self.page.value()) if self.doc is not None else None

    def _remember_position(self) -> None:
        if self.doc is None or self.path is None:
            return
        key = str(self.path)
        self.positions.pop(key, None)  # back in as the newest
        if self.page.value() > 1:  # page 1 is where a PDF opens anyway
            self.positions[key] = self.page.value()
        while len(self.positions) > REMEMBERED_POSITIONS:
            del self.positions[next(iter(self.positions))]

    def saved_positions(self) -> dict[str, int]:
        """Every remembered page, the open PDF included: for the settings file."""
        self._remember_position()
        return dict(self.positions)

    # --- document -----------------------------------------------------------

    def _clear_pages(self) -> None:
        for label in self.page_labels:
            self.pages_layout.removeWidget(label)
            label.deleteLater()
        self.page_labels = []
        self._queue.clear()
        self._rendered.clear()
        self._words.clear()
        self._fields.clear()
        self._sel_page = None
        self._sel_words, self._sel_area = [], None

    def _show_message(self, text: str) -> None:
        self._clear_pages()
        self.message.setText(text)
        self.message.setGeometry(self.scroll.viewport().rect())
        self.message.show()
        self.message.raise_()
        self.page.setMaximum(1)
        self.page_count.setText("/ 0")
        self.prev_btn.setEnabled(False)
        self.next_btn.setEnabled(False)
        self._glass_changed()

    def open_file(self, path: Path | None, message: str = "") -> None:
        """Show ``path``, or ``message`` when there is nothing to show."""
        self._settle.stop()
        self._pending = None
        self._close_editor()
        self._remember_position()
        if self.doc is not None:
            self.doc.close()
            self.doc = None
        self.path = path
        if path is None:
            self._show_message(message)
            return
        try:
            self.doc = pymupdf.open(path)
        except Exception as exc:  # damaged or encrypted PDF
            self._show_message(f"Cannot open {path.name}:\n{exc}")
            return
        self.message.hide()
        self._clear_pages()
        for i in range(self.doc.page_count):
            label = SlidePage(self, i)
            self.pages_layout.addWidget(label)
            self.page_labels.append(label)
        start = min(max(1, self.positions.get(str(path), 1)), max(1, self.doc.page_count))  # where you left it
        self.page.blockSignals(True)
        self.page.setMaximum(max(1, self.doc.page_count))
        self.page.setValue(start)
        self.page.blockSignals(False)
        self.page_count.setText(f"/ {self.doc.page_count}")
        if self.fit_mode:
            self.zoom = self._fit_zoom()
        self._apply_zoom(keep_page=start)
        self._glass_changed()

    # --- zoom ---------------------------------------------------------------

    def _fit_zoom(self) -> float:
        if self.doc is None or self.doc.page_count == 0:
            return self.zoom
        widest = max(self.doc[i].rect.width for i in range(min(self.doc.page_count, 5)))
        available = self.scroll.viewport().width() - 2 * PAGE_GAP - 4
        return max(0.25, available / widest)

    def fit_width(self) -> None:
        self.fit_mode = True
        self._set_zoom(self._fit_zoom(), manual=False)

    def _set_zoom(self, zoom: float, manual: bool = True) -> None:
        if manual:
            self.fit_mode = False
        self.zoom = min(5.0, max(0.25, zoom))
        self._apply_zoom(keep_page=self.page.value())

    def _apply_zoom(self, keep_page: int) -> None:
        """Size every page placeholder for the current zoom, then re-render what's visible."""
        if self.doc is None:
            return
        self._close_editor()  # it would stay where the text was at the old zoom
        for i, label in enumerate(self.page_labels):
            rect = self.doc[i].rect
            label.clear()
            label.setFixedSize(int(rect.width * self.zoom), int(rect.height * self.zoom))
        self._rendered.clear()
        # Lay the pages out now: otherwise go_to_page scrolls and renders by the
        # old positions, and the slides actually in view stay blank white.
        self.pages_layout.activate()
        self.pages.resize(self.pages.sizeHint().expandedTo(self.scroll.viewport().size()))
        QTimer.singleShot(0, lambda: self.go_to_page(keep_page))

    def eventFilter(self, obj, event) -> bool:
        if obj is self.scroll.viewport() and event.type() == QEvent.Type.Resize:
            self.message.setGeometry(self.scroll.viewport().rect())
            if self.fit_mode:
                self._refit.start()
        if obj is self.scroll and event.type() == QEvent.Type.KeyPress and event.modifiers() == Qt.KeyboardModifier.NoModifier:
            step = {Qt.Key.Key_Left: -1, Qt.Key.Key_Right: 1}.get(event.key())
            if step and self.page_labels:
                self.go_to_page(self.page.value() + step)
                return True
        return super().eventFilter(obj, event)

    def _refit_now(self) -> None:
        if self.doc is not None and self.fit_mode and abs(self._fit_zoom() - self.zoom) > 0.001:  # 0.01 left a wide slide up to 10 px over the edge
            self._set_zoom(self._fit_zoom(), manual=False)

    # --- navigation and lazy rendering --------------------------------------

    def go_to_page(self, number: int) -> None:
        if not self.page_labels:
            return
        number = max(1, min(len(self.page_labels), number))
        label = self.page_labels[number - 1]
        self._jumping = True
        self.scroll.verticalScrollBar().setValue(label.y() - PAGE_GAP)
        self._update_visible(now=True)
        self._jumping = False
        self._set_page_indicator(number)

    def _set_page_indicator(self, number: int, scrolled: bool = False) -> None:
        moved = number != self.page.value()
        self.page.blockSignals(True)
        self.page.setValue(number)
        self.page.blockSignals(False)
        self.prev_btn.setEnabled(number > 1)
        self.next_btn.setEnabled(number < len(self.page_labels))
        if moved or not scrolled:  # every scrolled pixel refreshed the native capsule
            self._glass_changed()
        if not self._jumping and self.path is not None and self._shown != (self.path, number):
            if scrolled:  # scrolling past pages is not turning them: emit once the page stays
                self._pending = number
                self._settle.start(1500)
            else:
                self._settle.stop()
                self._pending = None
                self._shown = (self.path, number)
                self.pageChanged.emit(number)

    def _emit_settled(self) -> None:
        number, self._pending = self._pending, None
        if number is not None and self.path is not None and self._shown != (self.path, number):
            self._shown = (self.path, number)
            self.pageChanged.emit(number)

    def _update_visible(self, now: bool = False) -> None:
        """Queue the pages in and near the view; ``now`` renders the ones in view at once (a jump)."""
        if self.doc is None or not self.page_labels:
            return
        top = self.scroll.verticalScrollBar().value()
        height = self.scroll.viewport().height()
        near = [
            i
            for i, label in enumerate(self.page_labels)
            if label.y() + label.height() >= top - height // 2 and label.y() <= top + height * 3 // 2
        ]
        in_view = [i for i in near if self.page_labels[i].y() + self.page_labels[i].height() >= top and self.page_labels[i].y() <= top + height]
        if now:
            for i in in_view:
                self._render(i)
        # Scrolling renders one page per pass of the event loop, the ones in view first:
        # rendering them all inside the scroll event froze the scrolling on heavy slides.
        self._queue = in_view + [i for i in near if i not in in_view and i not in self._rendered]
        if self._queue:
            self._render_timer.start()
        if near:
            for i in list(self._rendered):
                if min(abs(i - v) for v in near) > KEEP_RENDERED:
                    self.page_labels[i].clear()
                    self._rendered.discard(i)
        # Current page: the last one whose top is above the upper third of the view.
        anchor = top + height // 3
        current = max((i for i, label in enumerate(self.page_labels) if label.y() <= anchor), default=0)
        if top >= self.scroll.verticalScrollBar().maximum() > 0:
            current = len(self.page_labels) - 1  # scrolled to the bottom: the last slide may never reach the anchor
        self._set_page_indicator(current + 1, scrolled=True)

    def _render_next(self) -> None:
        while self._queue:
            index = self._queue.pop(0)
            if index < len(self.page_labels) and index not in self._rendered:
                self._render(index)
                break
        if self._queue:
            self._render_timer.start()

    def _render(self, index: int) -> None:
        if index in self._rendered or self.doc is None:
            return
        dpr = self.devicePixelRatioF()
        pix = self.doc[index].get_pixmap(matrix=pymupdf.Matrix(self.zoom * dpr, self.zoom * dpr), alpha=False)
        image = QImage(pix.samples, pix.width, pix.height, pix.stride, QImage.Format.Format_RGB888).copy()
        pixmap = QPixmap.fromImage(image)
        pixmap.setDevicePixelRatio(dpr)
        self.page_labels[index].setPixmap(pixmap)
        self._rendered.add(index)

    # --- selecting, copying and highlighting --------------------------------

    def _swatch(self, name: str) -> QPixmap:
        pixmap = QPixmap(12, 12)
        pixmap.fill(QColor.fromRgbF(*HIGHLIGHT_COLORS[name]))
        return pixmap

    def _pick_color(self, name: str) -> None:
        self.highlight_color = name
        self.highlighter.setIcon(self._swatch(name))
        self.highlighter.setChecked(True)
        self._glass_changed()  # the capsule's dot takes the new colour

    def _page_words(self, index: int) -> list[tuple]:
        if index not in self._words:
            self._words[index] = self.doc[index].get_text("words") if self.doc is not None else []
        return self._words[index]

    def _to_pdf(self, index: int, pos: QPointF) -> pymupdf.Point:
        """Widget pixel -> unrotated PDF point (what text and annotations use)."""
        return pymupdf.Point(pos.x() / self.zoom, pos.y() / self.zoom) * self.doc[index].derotation_matrix

    def _to_widget(self, index: int, rect: pymupdf.Rect) -> QRect:
        r = (rect * self.doc[index].rotation_matrix) * self.zoom
        return QRectF(r.x0, r.y0, r.width, r.height).toAlignedRect()

    def _word_at(self, index: int, point: pymupdf.Point, slack: float = WORD_SLACK) -> int | None:
        """The word under ``point`` (within ``slack`` points), else None."""
        best, best_dist = None, slack
        for i, w in enumerate(self._page_words(index)):
            rect = pymupdf.Rect(w[:4])
            dx = max(rect.x0 - point.x, 0, point.x - rect.x1)
            dy = max(rect.y0 - point.y, 0, point.y - rect.y1)
            dist = (dx * dx + dy * dy) ** 0.5
            if dist <= best_dist:
                best, best_dist = i, dist
                if dist == 0:
                    break
        return best

    def _nearest_word(self, index: int, point: pymupdf.Point) -> int | None:
        return self._word_at(index, point, slack=float("inf"))

    def _begin_drag(self, index: int, pos: QPointF) -> None:
        if self.doc is None:
            return
        self.scroll.setFocus()  # so ⌘C / Esc reach this viewer
        self.clear_selection()
        point = self._to_pdf(index, pos)
        if not (self.snipper.isChecked() or self.highlighter.isChecked() or self.eraser.isChecked()):
            field = self._field_at(index, point)
            if field is not None:
                self.fill_field(index, field[1])
                return
            if self.writer.isChecked():
                self.write_at(index, point)
                return
        self._sel_page = index
        self._drag_start = point
        area_tool = self.snipper.isChecked() or self.eraser.isChecked()
        self._drag_word = None if area_tool else self._word_at(index, self._drag_start)

    def _continue_drag(self, index: int, pos: QPointF) -> None:
        if self._drag_start is None or index != self._sel_page:
            return
        point = self._to_pdf(index, pos)
        words = self._page_words(index)
        if self._drag_word is not None:
            end = self._nearest_word(index, point)
            lo, hi = sorted((self._drag_word, end))
            self._sel_words, self._sel_area = words[lo : hi + 1], None
        else:  # started off the text: a rectangle, selecting the words inside it
            area = pymupdf.Rect(self._drag_start, self._drag_start) | point
            area.normalize()
            self._sel_area = area
            self._sel_words = [w for w in words if pymupdf.Rect(w[:4]).intersects(area)]
        self.page_labels[index].update()

    def _end_drag(self, index: int) -> None:
        if self._drag_start is None:
            return
        start, self._drag_start = self._drag_start, None
        if self.highlighter.isChecked() and index == self._sel_page:
            self.highlight_selection()
        elif self.snipper.isChecked() and index == self._sel_page:
            self.clip_selection()
        elif self.eraser.isChecked() and index == self._sel_page:
            area = self._sel_area
            self.clear_selection()
            if area is None or area.width < 4 or area.height < 4:  # a click: the highlight under it
                self._remove_highlight(index, start, ERASE_TYPES)
            else:
                self.remove_highlights(index, area, ERASE_TYPES)

    def _select_line_at(self, index: int, pos: QPointF) -> None:
        """Double-click: select the whole text line under the cursor."""
        if self.doc is None:
            return
        hit = self._word_at(index, self._to_pdf(index, pos))
        if hit is None:
            return
        words = self._page_words(index)
        line = words[hit][5:7]
        self.clear_selection()
        self._sel_page = index
        self._sel_words = [w for w in words if w[5:7] == line]
        self.page_labels[index].update()
        if self.highlighter.isChecked():
            self.highlight_selection()

    def _select_page(self, index: int) -> None:
        if self.doc is None or not 0 <= index < len(self.page_labels):
            return
        self.clear_selection()
        self._sel_page = index
        self._sel_words = list(self._page_words(index))
        self.page_labels[index].update()

    def _selection_rects(self, index: int) -> list[QRect]:
        if index != self._sel_page or self.doc is None:
            return []
        area_tool = self.highlighter.isChecked() or self.snipper.isChecked() or self.eraser.isChecked()
        if self._sel_area is not None and (not self._sel_words or area_tool):
            return [self._to_widget(index, self._sel_area)]
        return [self._to_widget(index, r) for r in line_rects(self._sel_words)]

    def _update_cursor(self, label: SlidePage, pos: QPointF) -> None:
        if self.doc is None:
            return
        point = self._to_pdf(label.index, pos)
        on_text = self._word_at(label.index, point) is not None
        field = None if self.snipper.isChecked() or self.highlighter.isChecked() or self.eraser.isChecked() else self._field_at(label.index, point)
        if self.eraser.isChecked():
            over = self._highlight_at(self.doc[label.index], point, ERASE_TYPES) is not None
            label.setCursor(Qt.CursorShape.PointingHandCursor if over else Qt.CursorShape.CrossCursor)
        elif field is not None:
            typing = field[2] == pymupdf.PDF_WIDGET_TYPE_TEXT
            label.setCursor(Qt.CursorShape.IBeamCursor if typing else Qt.CursorShape.PointingHandCursor)
        elif self.writer.isChecked():
            label.setCursor(Qt.CursorShape.IBeamCursor)
        elif self.snipper.isChecked():
            label.setCursor(Qt.CursorShape.CrossCursor)
        elif on_text:
            label.setCursor(Qt.CursorShape.IBeamCursor)
        elif self.highlighter.isChecked():
            label.setCursor(Qt.CursorShape.CrossCursor)
        else:
            label.unsetCursor()

    def clear_selection(self) -> None:
        page, self._sel_page = self._sel_page, None
        self._sel_words, self._sel_area = [], None
        if page is not None and page < len(self.page_labels):
            self.page_labels[page].update()

    def selected_text(self) -> str:
        return selection_text(self._sel_words)

    def copy_selection(self) -> None:
        text = self.selected_text()
        if text:
            QApplication.clipboard().setText(text)

    def highlight_selection(self) -> None:
        """Mark the selected text (or dragged area) with the current colour."""
        index = self._sel_page
        if index is None or self.doc is None:
            return
        page = self.doc[index]
        if self._sel_area is not None and (self.highlighter.isChecked() or not self._sel_words):
            area = self._sel_area
            if area.width < 4 or area.height < 4:  # a stray click, not a drag
                self.clear_selection()
                return
            # A translucent box: highlight annotations draw rounded ends meant for text lines.
            color = HIGHLIGHT_COLORS[self.highlight_color]
            annot = page.add_rect_annot(area)
            annot.set_colors(stroke=color, fill=color)
            annot.set_border(width=0)
            annot.set_opacity(AREA_OPACITY)
        elif self._sel_words:
            annot = page.add_highlight_annot(quads=[r.quad for r in line_rects(self._sel_words)])
            annot.set_colors(stroke=HIGHLIGHT_COLORS[self.highlight_color])
        else:
            return
        annot.update()
        self.clear_selection()
        self._save_and_refresh(index)

    def clip_selection(self, index: int | None = None, area: pymupdf.Rect | None = None) -> None:
        """Send the dragged area (or ``area`` on page ``index``) to the notes as a figure."""
        if index is None:
            index, area = self._sel_page, self._sel_area
        if index is None or area is None or self.doc is None:
            return
        if area.width < 8 or area.height < 8:  # a stray click, not a drag
            self.clear_selection()
            return
        png, text, tables = clip_figure(self.doc[index], area)
        self.clear_selection()
        self.figureClipped.emit(
            {"png": png, "pdf": self.path.name, "page": index + 1, "text": text, "tables": tables}
        )

    def _highlight_at(self, page: pymupdf.Page, point: pymupdf.Point, types: list[int] = MARK_TYPES):
        for annot in page.annots(types=types):
            if point in annot.rect:
                return annot
        return None

    def _remove_highlight(self, index: int, point: pymupdf.Point, types: list[int] = MARK_TYPES) -> None:
        page = self.doc[index]  # keep it: an annot is only valid while its page object lives
        annot = self._highlight_at(page, point, types)
        if annot is not None:
            page.delete_annot(annot)
            self._save_and_refresh(index)

    def remove_highlights(self, index: int, area: pymupdf.Rect, types: list[int] = MARK_TYPES) -> int:
        """Remove every highlight (of ``types``) touching ``area`` on page ``index``. Returns how many."""
        page = self.doc[index]
        doomed = [annot for annot in page.annots(types=types) if annot.rect.intersects(area)]
        for annot in doomed:
            page.delete_annot(annot)
        if doomed:
            self._save_and_refresh(index)
        return len(doomed)

    # --- writing: text boxes and form fields ---------------------------------

    def _field_at(self, index: int, point: pymupdf.Point) -> tuple[pymupdf.Rect, int, int] | None:
        """The form field under ``point``: (rect, xref, type), else None."""
        if self.doc is None:
            return None
        if index not in self._fields:
            page = self.doc[index]
            self._fields[index] = [
                (pymupdf.Rect(w.rect), w.xref, w.field_type) for w in (page.widgets() or []) if w.field_type in FIELD_TYPES
            ]
        return next((field for field in self._fields[index] if point in field[0]), None)

    def _widget(self, page: pymupdf.Page, xref: int):
        return next((w for w in (page.widgets() or []) if w.xref == xref), None)

    def _close_editor(self) -> None:
        if self._editor is not None:
            self._editor.finish()

    def _open_editor(
        self, index: int, rect: QRect, text: str, font_pt: float, single_line: bool, on_done,
        resizable: bool = True, box: QSizeF | None = None,
    ) -> None:
        self._close_editor()

        def done(result):
            if not shiboken6.isValid(self):  # the app is closing
                return
            self._editor = None
            if result is not None and self.doc is not None:
                on_done(*result)
            self.scroll.setFocus()

        self._editor = PageTextEditor(
            self.page_labels[index], text, font_pt, self.zoom, single_line, done, resizable=resizable, box=box
        )
        self._editor.place(rect)
        self._editor.show()
        self._editor.setFocus()

    def fill_field(self, index: int, xref: int) -> None:
        """Fill in the form field ``xref``: tick a box, pick from a list or type into a text field."""
        page = self.doc[index]
        widget = self._widget(page, xref)
        if widget is None:
            return
        kind = widget.field_type
        if kind == pymupdf.PDF_WIDGET_TYPE_CHECKBOX:
            self._set_field(index, xref, "Off" if is_on(widget.field_value) else widget.on_state())
        elif kind == pymupdf.PDF_WIDGET_TYPE_RADIOBUTTON:
            self._set_field(index, xref, True)
        elif kind in (pymupdf.PDF_WIDGET_TYPE_COMBOBOX, pymupdf.PDF_WIDGET_TYPE_LISTBOX):
            menu = QMenu(self)
            for choice in widget.choice_values or []:
                value = choice[0] if isinstance(choice, (list, tuple)) else choice
                label = choice[1] if isinstance(choice, (list, tuple)) else choice
                action = menu.addAction(str(label), lambda v=value: self._set_field(index, xref, v))
                action.setCheckable(True)
                action.setChecked(value == widget.field_value)
            area = self._to_widget(index, widget.rect)
            menu.exec(self.page_labels[index].mapToGlobal(area.bottomLeft()))
        elif kind == pymupdf.PDF_WIDGET_TYPE_TEXT:
            size = widget.text_fontsize or min(TEXT_SIZE, max(6.0, widget.rect.height * 0.7))  # 0: the field sizes it
            single = not widget.field_flags & pymupdf.PDF_TX_FIELD_IS_MULTILINE
            self._open_editor(
                index, self._to_widget(index, widget.rect), str(widget.field_value or ""), size, single,
                lambda text, new_size, _box: self._set_field(index, xref, text, new_size if new_size != size else None),
                resizable=False,
            )

    def _set_field(self, index: int, xref: int, value, size: float | None = None) -> None:
        page = self.doc[index]
        widget = self._widget(page, xref)
        if widget is None or (widget.field_value == value and size is None):
            return
        if size is not None:
            widget.text_fontsize = size
        widget.field_value = value
        widget.update()
        self._save_and_refresh(index)

    def write_at(self, index: int, point: pymupdf.Point) -> None:
        """Write onto the page at ``point`` (unrotated PDF coordinates); on a text written
        before, change that text."""
        if self.doc is None:
            return
        page = self.doc[index]
        existing = self._highlight_at(page, point, [pymupdf.PDF_ANNOT_FREE_TEXT])
        box = None
        if existing is not None:
            seen = existing.rect * page.rotation_matrix
            seen.normalize()
            origin, text, replace = seen.tl, existing.info.get("content", ""), existing.xref
            size = font_size_of(self.doc, existing)
            fit = text_box(origin, text, size)
            if seen.width > fit.width + 1 or seen.height > fit.height + 1:  # sized by hand: keep it so
                box = QSizeF(seen.width, seen.height)
        else:  # the click marks where the first line sits, not the top of the box
            size = self.text_size
            seen = point * page.rotation_matrix
            origin, text, replace = pymupdf.Point(seen.x - 2, seen.y - size * 0.85), "", None
        z = self.zoom
        self._open_editor(
            index, QRect(QPoint(round(origin.x * z), round(origin.y * z)), QSize(1, 1)), text, size, False,
            lambda new, new_size, new_box: self.place_text(index, origin, new, replace, new_size, new_box),
            box=box,
        )

    def place_text(
        self, index: int, origin: pymupdf.Point, text: str, replace: int | None = None,
        size: float = TEXT_SIZE, box: QSizeF | None = None,
    ) -> None:
        """Put ``text`` on page ``index`` with its top left at ``origin`` (as the page is seen),
        in ``size`` points, in place of the text annotation ``replace``. ``box`` (points) is a
        size set by hand, the text wrapping inside; None fits the box to the text. Empty text
        just removes the old one."""
        self.text_size = size
        page = self.doc[index]
        old = next((a for a in page.annots(types=[pymupdf.PDF_ANNOT_FREE_TEXT]) if a.xref == replace), None) if replace else None
        if old is not None and old.info.get("content", "") == text and font_size_of(self.doc, old) == size:
            seen = old.rect * page.rotation_matrix
            seen.normalize()
            if box is None and abs(seen.width - text_box(origin, text, size).width) < 1:
                return  # nothing changed
            if box is not None and abs(seen.width - box.width()) < 0.5 and abs(seen.height - box.height()) < 0.5:
                return
        if not text.strip() and old is None:
            return
        if old is not None:
            page.delete_annot(old)
        if text.strip():
            if box is None:
                box = text_box(origin, text, size)
            else:
                height = max(box.height(), lines_height(wrapped_lines(text, box.width(), size), size))
                box = pymupdf.Rect(origin.x, origin.y, origin.x + box.width(), origin.y + height)
            bounds = page.rect  # as seen: rotated
            dx, dy = min(0, bounds.x1 - box.x1), min(0, bounds.y1 - box.y1)  # pushed back onto the page
            box = pymupdf.Rect(box.x0 + dx, box.y0 + dy, box.x1 + dx, box.y1 + dy)
            rect = box * page.derotation_matrix
            rect.normalize()
            page.add_freetext_annot(
                rect, text, fontsize=size, fontname=TEXT_FONT, text_color=TEXT_COLOR, rotate=page.rotation
            )
        self._save_and_refresh(index)

    def _selection_area(self) -> pymupdf.Rect | None:
        if self._sel_area is not None:
            return self._sel_area
        rects = line_rects(self._sel_words)
        if not rects:
            return None
        area = rects[0]
        for rect in rects[1:]:
            area |= rect
        return area

    def _save_and_refresh(self, index: int) -> None:
        try:
            if self.doc.can_save_incrementally():
                self.doc.saveIncr()
            else:  # e.g. a repaired PDF: write a full copy, then swap it in
                path = Path(self.doc.name)
                tmp = path.with_name(path.name + ".saving")
                self.doc.save(tmp, garbage=1)
                self.doc.close()
                tmp.replace(path)
                self.doc = pymupdf.open(path)
        except Exception as exc:
            QMessageBox.warning(self, "Save PDF", f"Could not save the change to {self.path.name if self.path else 'the PDF'}:\n{exc}")
        self._fields.pop(index, None)
        self._rendered.discard(index)
        self._render(index)

    def _context_menu(self, index: int, pos, global_pos) -> None:
        if self.doc is None:
            return
        point = self._to_pdf(index, QPointF(pos))
        menu = QMenu(self)
        has_selection = index == self._sel_page and (self._sel_words or self._sel_area is not None)
        copy = menu.addAction("Copy", self.copy_selection)
        copy.setShortcut(QKeySequence.StandardKey.Copy)
        copy.setEnabled(bool(index == self._sel_page and self._sel_words))
        mark = menu.addAction(f"Highlight ({self.highlight_color})", self.highlight_selection)
        mark.setEnabled(bool(has_selection))
        if self._highlight_at(self.doc[index], point) is not None:
            menu.addAction("Remove highlight", lambda: self._remove_highlight(index, point))
        if self._highlight_at(self.doc[index], point, [pymupdf.PDF_ANNOT_FREE_TEXT]) is not None:
            menu.addAction(icons.icon("type"), "Edit text", lambda: self.write_at(index, point))
            menu.addAction("Delete text", lambda: self._remove_highlight(index, point, [pymupdf.PDF_ANNOT_FREE_TEXT]))
        else:
            menu.addAction(icons.icon("type"), "Write text here", lambda: self.write_at(index, point))
        selected = self._selection_area() if index == self._sel_page else None
        if selected is not None and any(a.rect.intersects(selected) for a in self.doc[index].annots(types=MARK_TYPES)):
            menu.addAction(
                "Remove highlights in selection",
                lambda: (self.clear_selection(), self.remove_highlights(index, selected)),
            )
        menu.addSeparator()
        snip = menu.addAction("Add selected area to notes")
        snip.triggered.connect(self.clip_selection)
        snip.setIcon(icons.icon("scissors"))
        snip.setEnabled(index == self._sel_page and self._sel_area is not None)
        whole = menu.addAction("Add whole page to notes")
        whole.triggered.connect(lambda: self.clip_selection(index, self.doc[index].rect))
        whole.setIcon(icons.icon("scissors"))
        link = menu.addAction("→ Link this page in notes")
        link.triggered.connect(lambda: self.linkRequested.emit({"pdf": self.path.name, "page": index + 1}))
        link.setIcon(icons.icon("link"))
        menu.addSeparator()
        page_text = self.doc[index].get_text("text").strip()
        slide_copy = menu.addAction("Copy page text", lambda: QApplication.clipboard().setText(page_text))
        slide_copy.setEnabled(bool(page_text))
        menu.exec(global_pos)
