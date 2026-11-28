"""The Efficiency page of the activity popover: what may use the battery, in one place.

Laid out like macOS System Settings: a mode picker on top, then grouped lists. Each row has a
coloured symbol, a short name, the battery impact and a switch. The longer explanation is on
hover, so the page reads at a glance. Options that belong to a switch (camera mode, own app
lists) only appear while it is on. Changes apply at once and are saved.
"""

from __future__ import annotations

from PySide6.QtCore import QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPixmap
from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ..config import Settings
from ..services import camera_attention, efficiency
from . import icons
from .switch import Switch

# key: (short name, symbol, tile colour), the tiles in the system colours of macOS
ROWS = {
    "camera_focus": ("Camera focus check", "camera", "#32ADE6"),
    "app_watch": ("Notice other apps", "app-window", "#5856D6"),
    "ai_recheck": ("Re-check wrong answers", "check", "#FF9500"),
    "tutor_spelling": ("Spelling marks", "type", "#8E8E93"),
    "live_check": ("Live check while recording", "audio-lines", "#FF3B30"),
    "auto_transcribe": ("Transcribe after recording", "mic", "#FF2D55"),
    "local_ai": ("Sort transcripts on this Mac", "brain", "#007AFF"),
    "local_pdf": ("Convert PDFs on this Mac", "file-text", "#A2845E"),
}
IMPACT = {1: "Low", 2: "Medium", 3: "High"}
MODE_CAPTIONS = {
    "max": "Everything on, the camera watching continuously. Best while plugged in.",
    "balanced": "Everything on, the camera in short bursts.",
    "saver": "Only what costs next to nothing. Heavy AI work waits or goes to Claude.",
    "custom": "Your own mix.",
}
SAVER_LIMITS = (10, 20, 30, 40, 50)
MODE_SYMBOLS = {"max": "graduation-cap", "balanced": "scale", "saver": "battery"}


def tile(symbol: str, colour: str, size: int = 22) -> QPixmap:
    """A rounded square in a system colour with a white symbol, like the icons in System Settings."""
    ratio = 2.0
    image = QPixmap(round(size * ratio), round(size * ratio))
    image.setDevicePixelRatio(ratio)
    image.fill(Qt.GlobalColor.transparent)
    p = QPainter(image)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor(colour))
    p.drawRoundedRect(QRectF(0, 0, size, size), size * 0.26, size * 0.26)
    glyph = icons.pixmap(symbol, "#FFFFFF", size - 8, ratio)
    p.drawPixmap(4, 4, glyph)
    p.end()
    return image


class Group(QFrame):
    """One rounded group of rows with hairlines between them, inset past the symbols."""

    def __init__(self, parent=None):
        super().__init__(parent, objectName="effGroup")
        self.box = QVBoxLayout(self)
        self.box.setContentsMargins(0, 2, 0, 2)
        self.box.setSpacing(0)

    def add(self, row: QWidget) -> None:
        if self.box.count():
            line = QFrame(objectName="effSeparator")
            line.setFixedHeight(1)
            holder = QWidget()
            inset = QHBoxLayout(holder)
            inset.setContentsMargins(44, 0, 0, 0)
            inset.addWidget(line)
            holder.setFixedHeight(1)
            self.box.addWidget(holder)
            row.separator = holder
        self.box.addWidget(row)


def section(text: str) -> QLabel:
    label = QLabel(text.upper(), objectName="effSection")
    label.setContentsMargins(12, 6, 0, 2)
    return label


class EfficiencyPanel(QWidget):
    changed = Signal()  # a switch or the mode changed and was saved

    def __init__(self, settings: Settings, parent=None):
        super().__init__(parent)
        self.settings = settings
        self.switches: dict[str, Switch] = {}

        # --- mode: three cards with a symbol, the chosen one outlined -----------------
        self.modes = QButtonGroup(self, exclusive=False)  # nothing lit for a custom mix
        track = QWidget()
        inner = QHBoxLayout(track)
        inner.setContentsMargins(0, 0, 0, 0)
        inner.setSpacing(8)
        self._mode_buttons: dict[str, QToolButton] = {}
        for key, name in efficiency.PROFILE_NAMES.items():
            button = QToolButton(objectName="effMode", text=name, checkable=True)
            button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
            button.setIcon(icons.icon(MODE_SYMBOLS[key], icons.TEXT, on_color=icons.ACCENT))
            button.setIconSize(QSize(20, 20))
            button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            button.setFixedHeight(58)
            button.setToolTip(MODE_CAPTIONS[key])
            button.clicked.connect(lambda _=False, k=key: self._pick(k))
            self.modes.addButton(button)
            inner.addWidget(button)
            self._mode_buttons[key] = button
        self.caption = QLabel(wordWrap=True, objectName="effCaption")
        self.caption.setContentsMargins(4, 0, 4, 0)

        # --- while you learn ---------------------------------------------------------
        learning = Group()
        learning.add(self._row("camera_focus"))
        self.camera_mode = self._camera_mode_row()
        learning.add(self.camera_mode)
        learning.add(self._row("app_watch"))
        self.app_lists = self._app_lists_row()
        learning.add(self.app_lists)
        learning.add(self._row("ai_recheck"))
        learning.add(self._row("tutor_spelling"))

        background = Group()
        for key in ("live_check", "auto_transcribe", "local_ai", "local_pdf"):
            background.add(self._row(key))

        battery = Group()
        battery.add(self._saver_row())

        self.note = QLabel(wordWrap=True, objectName="effCaption")
        self.note.setTextFormat(Qt.TextFormat.RichText)
        self.note.setOpenExternalLinks(True)
        self.note.setContentsMargins(4, 2, 4, 0)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 10, 0)  # room for a scroll bar in a low window
        layout.setSpacing(6)
        layout.addWidget(track)
        layout.addWidget(self.caption)
        layout.addWidget(section("While you learn"))
        layout.addWidget(learning)
        layout.addWidget(section("In the background"))
        layout.addWidget(background)
        layout.addWidget(section("Low battery"))
        layout.addWidget(battery)
        layout.addWidget(self.note)
        self.refresh()

    # --- rows ---------------------------------------------------------------------------

    def _base_row(self, symbol: str | None = None, colour: str = "", title: str = "", tip: str = "") -> tuple[QWidget, QHBoxLayout]:
        row = QWidget(objectName="effRow")
        row.separator = None
        line = QHBoxLayout(row)
        line.setContentsMargins(10, 6, 10, 6)
        line.setSpacing(10)
        if symbol:
            icon = QLabel()
            icon.setPixmap(tile(symbol, colour))
            icon.setFixedSize(QSize(22, 22))
            line.addWidget(icon)
        else:
            line.addSpacing(32)  # under the title of the row it belongs to
        name = QLabel(title, objectName="effTitle")
        line.addWidget(name, 1)
        if tip:
            row.setToolTip(tip)
        return row, line

    def _row(self, key: str) -> QWidget:
        title, symbol, colour = ROWS[key]
        f = efficiency.feature(key)
        row, line = self._base_row(symbol, colour, title, f.gives)
        impact = QLabel(IMPACT.get(f.cost, ""), objectName="effImpact")
        impact.setToolTip("Battery impact")
        switch = Switch(checked=bool(getattr(self.settings, key, False)))
        switch.setAccessibleName(title)
        switch.toggled.connect(lambda on, k=key: self._flip(k, on))
        line.addWidget(impact)
        line.addWidget(switch)
        self.switches[key] = switch
        return row

    def _camera_mode_row(self) -> QWidget:
        row, line = self._base_row(title="Camera", tip="Continuous reads best; bursts look 6 s of every 30 and use about a fifth of the power.")
        track = QFrame(objectName="segmentTrack")
        inner = QHBoxLayout(track)
        inner.setContentsMargins(2, 2, 2, 2)
        inner.setSpacing(2)
        self.camera_buttons = QButtonGroup(self, exclusive=True)
        for index, name in enumerate(("Continuous", "Bursts")):
            button = QToolButton(objectName="segmentItem", text=name, checkable=True)
            self.camera_buttons.addButton(button, index)
            inner.addWidget(button)
        self.camera_buttons.idClicked.connect(lambda index: self._flip("camera_pulsed", index == 1))
        line.addWidget(track)
        return row

    def _app_lists_row(self) -> QWidget:
        """Own lists, comma-separated: apps that are for learning and apps that distract."""
        row = QWidget(objectName="effRow")
        row.separator = None
        grid = QGridLayout(row)
        grid.setContentsMargins(42, 4, 10, 8)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(4)
        self.learning_apps = QLineEdit(objectName="searchField", placeholderText="e.g. Safari")
        self.distracting_apps = QLineEdit(objectName="searchField", placeholderText="e.g. Mail")
        self.learning_apps.setToolTip("Apps you learn with, beyond PDF readers, notes and calculators. Comma-separated.")
        self.distracting_apps.setToolTip("Apps that pull you away, beyond messengers, social media and games. Comma-separated.")
        for index, (label, field, key) in enumerate(
            (("Learning", self.learning_apps, "learning_apps"), ("Distracting", self.distracting_apps, "distracting_apps"))
        ):
            field.editingFinished.connect(lambda f=field, k=key: self._save_apps(f, k))
            grid.addWidget(QLabel(label, objectName="effImpact"), index, 0)
            grid.addWidget(field, index, 1)
        return row

    def _saver_row(self) -> QWidget:
        row, line = self._base_row("battery", "#34C759", "Battery saver by itself",
                                   "On battery below the limit, everything heavy switches off; plugging in brings it all back.")
        self.saver_limit = QComboBox(objectName="effValue")
        for value in SAVER_LIMITS:
            self.saver_limit.addItem(f"below {value} %", value)
        self.saver_limit.currentIndexChanged.connect(lambda _i: self._save_saver())
        self.saver_switch = Switch()
        self.saver_switch.setAccessibleName("Battery saver by itself")
        self.saver_switch.toggled.connect(lambda _on: self._save_saver())
        line.addWidget(self.saver_limit)
        line.addWidget(self.saver_switch)
        return row

    # --- changes ------------------------------------------------------------------------

    def _flip(self, key: str, on: bool) -> None:
        if bool(getattr(self.settings, key, False)) == on:
            return
        efficiency.set_feature(self.settings, key, on)
        self._saved()

    def _pick(self, name: str) -> None:
        efficiency.apply_profile(self.settings, name)
        self._saved()

    def _save_saver(self) -> None:
        value = self.saver_limit.currentData() if self.saver_switch.isChecked() else 0
        if value == self.settings.saver_below:
            return
        self.settings.saver_below = value
        self._saved()

    def _save_apps(self, field: QLineEdit, key: str) -> None:
        names = [name.strip() for name in field.text().split(",") if name.strip()]
        if names == list(getattr(self.settings, key)):
            return
        setattr(self.settings, key, names)
        other = "distracting_apps" if key == "learning_apps" else "learning_apps"  # one app, one list
        setattr(self.settings, other, [a for a in getattr(self.settings, other) if a.casefold() not in {n.casefold() for n in names}])
        self._saved()

    def _saved(self) -> None:
        try:
            self.settings.save()
        except OSError:
            pass
        self.refresh()
        self.changed.emit()

    # --- showing ------------------------------------------------------------------------

    def refresh(self) -> None:
        s = self.settings
        for key, switch in self.switches.items():
            switch.blockSignals(True)
            switch.setChecked(bool(getattr(s, key, False)))
            switch._set(1.0 if switch.isChecked() else 0.0)
            switch.blockSignals(False)
        self.switches["ai_recheck"].setEnabled(bool(s.local_ai))
        for row, on in ((self.camera_mode, s.camera_focus), (self.app_lists, s.app_watch)):
            row.setVisible(bool(on))
            if row.separator is not None:
                row.separator.setVisible(bool(on))
        self.camera_buttons.button(1 if s.camera_pulsed else 0).setChecked(True)
        for field, key in ((self.learning_apps, "learning_apps"), (self.distracting_apps, "distracting_apps")):
            if not field.hasFocus():
                field.setText(", ".join(getattr(s, key)))

        mode = efficiency.current_profile(s)
        for key, button in self._mode_buttons.items():
            button.setChecked(key == mode)
        load = efficiency.energy(s)
        impact = "high" if load >= 70 else "medium" if load >= 35 else "low"
        self.caption.setText(f"{MODE_CAPTIONS[mode]} Battery impact: {impact}.")

        self.saver_switch.blockSignals(True)
        self.saver_limit.blockSignals(True)
        self.saver_switch.setChecked(bool(s.saver_below))
        self.saver_switch._set(1.0 if s.saver_below else 0.0)
        limit = s.saver_below or 30
        self.saver_limit.setCurrentIndex(max(0, self.saver_limit.findData(min(SAVER_LIMITS, key=lambda v: abs(v - limit)))))
        self.saver_limit.setEnabled(bool(s.saver_below))
        self.saver_switch.blockSignals(False)
        self.saver_limit.blockSignals(False)

        notes = [n for n in (self._camera_note(), self._saver_note()) if n]
        self.note.setText("<br>".join(notes))
        self.note.setVisible(bool(notes))

    def _saver_note(self) -> str:
        return "Battery saver is on because the battery is low. Plugging in brings everything back." if efficiency.saving(self.settings) else ""

    def _camera_note(self) -> str:
        if not self.settings.camera_focus:
            return ""
        if not camera_attention.available():
            return "No camera found, so the camera check stays off."
        state = camera_attention.permission()
        if state == camera_attention.DENIED:
            return (
                "macOS doesn't allow the camera yet: "
                "<a href='x-apple.systempreferences:com.apple.preference.security?Privacy_Camera'>open Privacy → Camera</a>."
            )
        if state == camera_attention.NOT_ASKED:
            return "macOS asks once for the camera when your next focus block starts."
        return ""
