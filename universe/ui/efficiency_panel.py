"""The Efficiency page of the activity popover: what may use the battery, in one place.

Laid out like macOS System Settings: a mode picker on top, then grouped lists. Each row has a
coloured symbol, a short name, the battery impact and a switch. The longer explanation is on
hover, so the page reads at a glance. Options that belong to a switch (camera mode, own app
lists) only appear while it is on. Changes apply at once and are saved.
"""

from __future__ import annotations

from functools import lru_cache

from PySide6.QtCore import QEvent, QFileInfo, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFontMetrics, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import (
    QButtonGroup,
    QFileIconProvider,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ..config import Settings
from ..services import app_focus, camera_attention, efficiency
from . import icons
from .style import tokens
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
}
SAVER_LIMITS = (10, 20, 30, 40, 50)
MODE_SYMBOLS = {"max": "graduation-cap", "balanced": "scale", "saver": "battery"}


@lru_cache(maxsize=64)  # the same few symbols on every row: drawn once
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


def setting_row(symbol: str, colour: str, title: str, tip: str = "") -> tuple[QWidget, QHBoxLayout]:
    """A list row: symbol tile, name, then whatever the caller adds on the right."""
    row = QWidget(objectName="effRow")
    row.separator = None
    line = QHBoxLayout(row)
    line.setContentsMargins(10, 6, 10, 6)
    line.setSpacing(10)
    icon = QLabel()
    icon.setPixmap(tile(symbol, colour))
    icon.setFixedSize(QSize(22, 22))
    line.addWidget(icon)
    line.addWidget(QLabel(title, objectName="effTitle"), 1)
    if tip:
        row.setToolTip(tip)
    return row, line


class Stepper(QWidget):
    """'−  20 %  +' in place of a dropdown: steps through a few values right where it is.
    No list window opens, so nothing can get lost between the popover and a popup."""

    valueChanged = Signal(int)

    def __init__(self, values: list[int], text: str, current: int, parent=None):
        super().__init__(parent)
        self.values = sorted({*values, current}) if current not in values else list(values)
        self.text = text
        self.index = self.values.index(current)
        self.minus = QToolButton(objectName="effStep", text="−")
        self.plus = QToolButton(objectName="effStep", text="+")
        self.label = QLabel(objectName="effValueText")
        self.label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.label.setMinimumWidth(QFontMetrics(self.label.font()).horizontalAdvance(text.format(max(self.values))) + 8)
        self.minus.clicked.connect(lambda: self._step(-1))
        self.plus.clicked.connect(lambda: self._step(1))
        for button, tip in ((self.minus, "Less"), (self.plus, "More")):
            button.setToolTip(tip)
            button.setAutoRepeat(False)
        line = QHBoxLayout(self)
        line.setContentsMargins(0, 0, 0, 0)
        line.setSpacing(2)
        line.addWidget(self.minus)
        line.addWidget(self.label)
        line.addWidget(self.plus)
        self._show()

    def value(self) -> int:
        return self.values[self.index]

    def setValue(self, value: int) -> None:
        nearest = min(range(len(self.values)), key=lambda i: abs(self.values[i] - value))
        if nearest != self.index:
            self.index = nearest
            self._show()

    def _step(self, delta: int) -> None:
        index = max(0, min(len(self.values) - 1, self.index + delta))
        if index != self.index:
            self.index = index
            self._show()
            self.valueChanged.emit(self.value())

    def _show(self) -> None:
        self.label.setText(self.text.format(self.value()))
        self.minus.setEnabled(self.isEnabled() and self.index > 0)
        self.plus.setEnabled(self.isEnabled() and self.index < len(self.values) - 1)

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.Type.EnabledChange:
            self._show()


def segments(names: list[str], current: int, picked) -> QFrame:
    """A small segmented control; ``picked(index)`` on a click."""
    track = QFrame(objectName="segmentTrack")
    inner = QHBoxLayout(track)
    inner.setContentsMargins(2, 2, 2, 2)
    inner.setSpacing(2)
    group = QButtonGroup(track, exclusive=True)
    for index, name in enumerate(names):
        button = QToolButton(objectName="segmentItem", text=name, checkable=True)
        button.setChecked(index == current)
        group.addButton(button, index)
        inner.addWidget(button)
    group.idClicked.connect(picked)
    track.group = group
    return track


def section(text: str) -> QLabel:
    label = QLabel(text.upper(), objectName="effSection")
    label.setContentsMargins(12, 6, 0, 2)
    return label


class EfficiencyPanel(QWidget):
    changed = Signal()  # a switch or the mode changed and was saved
    changed_size = Signal()  # something opened or closed: the popover fits itself again
    _asked = Signal(bool)  # macOS answered the camera question (from a system thread)

    def __init__(self, settings: Settings, parent=None):
        super().__init__(parent)
        self.settings = settings
        self.switches: dict[str, Switch] = {}
        self._asked.connect(lambda _granted: (self.refresh(), self.changed_size.emit()))

        # --- mode: three cards with a symbol, the chosen one outlined -----------------
        self.modes = QButtonGroup(self, exclusive=True)  # always one mode; each keeps its own switches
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
        self.caption.setTextFormat(Qt.TextFormat.RichText)
        self.caption.linkActivated.connect(self._reset_mode)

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
        """The student's own apps, each Learning or Distracting, and an inline list to add one from.
        Everything stays inside the popover: no menu window that a click could miss."""
        row = QWidget(objectName="effRow")
        row.separator = None
        self.app_box = QVBoxLayout(row)
        self.app_box.setContentsMargins(42, 2, 10, 8)
        self.app_box.setSpacing(4)
        self.app_rows = QVBoxLayout()
        self.app_rows.setSpacing(4)
        self.add_app = QToolButton(objectName="effAdd", text="Add app", checkable=True)
        self.add_app.setIcon(icons.icon("plus", icons.ACCENT))
        self.add_app.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.add_app.setToolTip("Say which apps you learn with and which pull you away. Messengers, social media and games\n"
                                "already count as distracting; PDF readers, notes and calculators as learning.")
        self.add_app.toggled.connect(self._show_picker)
        self.picker = QWidget()
        pick = QVBoxLayout(self.picker)
        pick.setContentsMargins(0, 0, 0, 0)
        pick.setSpacing(4)
        self.app_search = QLineEdit(objectName="searchField", placeholderText="Search apps")
        self.app_search.textChanged.connect(self._fill_picker)
        self.app_list = QListWidget(objectName="effAppList")
        self.app_list.setIconSize(QSize(18, 18))
        self.app_list.setFixedHeight(168)
        self.app_list.itemClicked.connect(lambda item: self._add_app(item.data(Qt.ItemDataRole.UserRole)))
        pick.addWidget(self.app_search)
        pick.addWidget(self.app_list)
        self.picker.setVisible(False)
        self.app_box.addLayout(self.app_rows)
        self.app_box.addWidget(self.add_app, 0, Qt.AlignmentFlag.AlignLeft)
        self.app_box.addWidget(self.picker)
        self._icon_provider = QFileIconProvider()
        self._app_paths: dict[str, str] = {}
        return row

    def _app_icon(self, name: str):
        path = self._app_paths.get(name)
        if path is None:
            path = dict(app_focus.installed_apps() + app_focus.running_apps()).get(name, "")
            self._app_paths[name] = path
        return self._icon_provider.icon(QFileInfo(path)) if path else icons.icon("app-window")

    def _show_picker(self, on: bool) -> None:
        self.add_app.setText("Done" if on else "Add app")
        self.picker.setVisible(on)
        if on:
            self._candidates = None
            self.app_search.clear()
            self._fill_picker()
            self.app_search.setFocus()
        self.changed_size.emit()

    def _fill_picker(self) -> None:
        """Open apps first, then everything installed; apps already on a list are left out."""
        if getattr(self, "_candidates", None) is None:
            running = app_focus.running_apps()
            names = {n for n, _ in running}
            self._candidates = running + [(n, p) for n, p in app_focus.installed_apps() if n not in names]
            for name, path in self._candidates:
                self._app_paths.setdefault(name, path)
        listed = {a.casefold() for a in self.settings.learning_apps + self.settings.distracting_apps}
        query = self.app_search.text().strip().casefold()
        self.app_list.clear()
        for name, path in self._candidates:
            if name.casefold() in listed or (query and query not in name.casefold()):
                continue
            item = QListWidgetItem(self._icon_provider.icon(QFileInfo(path)) if path else QIcon(), name)
            item.setData(Qt.ItemDataRole.UserRole, name)
            self.app_list.addItem(item)

    def _add_app(self, name: str) -> None:
        """A new app goes on the list it doesn't count as yet: a built-in learning app becomes distracting and the other way round."""
        built_in = app_focus.kind(name, False)
        self.add_app.setChecked(False)
        self._set_app(name, "distracting" if built_in == "learning" else "learning")

    def _set_app(self, name: str, kind: str) -> None:
        folded = name.casefold()
        learning = [a for a in self.settings.learning_apps if a.casefold() != folded]
        distracting = [a for a in self.settings.distracting_apps if a.casefold() != folded]
        if kind == "learning":
            learning.append(name)
        elif kind == "distracting":
            distracting.append(name)
        self.settings.learning_apps, self.settings.distracting_apps = learning, distracting
        self._saved()

    def _fill_app_rows(self) -> None:
        while self.app_rows.count():
            item = self.app_rows.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        apps = [(a, "learning") for a in self.settings.learning_apps] + [(a, "distracting") for a in self.settings.distracting_apps]
        for name, kind in sorted(apps, key=lambda x: x[0].casefold()):
            line = QWidget()
            box = QHBoxLayout(line)
            box.setContentsMargins(0, 0, 0, 0)
            box.setSpacing(8)
            icon = QLabel()
            icon.setPixmap(self._app_icon(name).pixmap(18, 18))
            choice = segments(["Learning", "Distracting"], 0 if kind == "learning" else 1,
                              lambda index, n=name: self._set_app(n, ("learning", "distracting")[index]))
            remove = QToolButton(objectName="effRemove")
            remove.setIcon(icons.icon("x"))
            remove.setToolTip(f"Remove {name}: it counts as usual again")
            remove.clicked.connect(lambda _=False, n=name: self._set_app(n, ""))
            box.addWidget(icon)
            box.addWidget(QLabel(name, objectName="effTitle"), 1)
            box.addWidget(choice)
            box.addWidget(remove)
            self.app_rows.addWidget(line)

    def _saver_row(self) -> QWidget:
        row, line = self._base_row("battery", "#34C759", "Battery saver below",
                                   "On battery below the limit, everything heavy switches off; plugging in brings it all back.")
        self.saver_limit = Stepper(list(SAVER_LIMITS), "{} %", 30)
        self.saver_limit.valueChanged.connect(lambda _v: self._save_saver())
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
        if key == "camera_focus" and on and camera_attention.permission() == camera_attention.NOT_ASKED:
            # Ask now, while the student is looking at the switch, not later in the middle of learning.
            camera_attention.ask_permission(self._asked.emit)

    def _pick(self, name: str) -> None:
        efficiency.apply_profile(self.settings, name)
        self._saved()

    def _save_saver(self) -> None:
        value = self.saver_limit.value() if self.saver_switch.isChecked() else 0
        if value == self.settings.saver_below:
            return
        self.settings.saver_below = value
        self._saved()

    def _reset_mode(self, _link: str = "") -> None:
        efficiency.reset_profile(self.settings, efficiency.current_profile(self.settings))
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
        signature = (tuple(s.learning_apps), tuple(s.distracting_apps))
        if signature != getattr(self, "_apps_shown", None):
            self._apps_shown = signature
            self._fill_app_rows()

        mode = efficiency.current_profile(s)
        for key, button in self._mode_buttons.items():
            button.setChecked(key == mode)
        load = efficiency.energy(s)
        impact = "high" if load >= 70 else "medium" if load >= 35 else "low"
        changed = efficiency.changed_in(s, mode)
        own = ""
        if changed:
            words = ", ".join(f"{ROWS[k][0] if k in ROWS else 'camera in bursts'} {'on' if getattr(s, k) else 'off'}" for k in changed)
            own = f"<br>Your changes: {words} · <a href='reset' style='color:{tokens().accent}'>Reset</a>"
        self.caption.setText(f"{MODE_CAPTIONS[mode]} Battery impact: {impact}.{own}")

        self.saver_switch.blockSignals(True)
        self.saver_limit.blockSignals(True)
        self.saver_switch.setChecked(bool(s.saver_below))
        self.saver_switch._set(1.0 if s.saver_below else 0.0)
        self.saver_limit.setValue(s.saver_below or 30)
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
        if state == camera_attention.NO_REASON:
            return "This UniVerse app was built before the camera check and can't ask for the camera. Rebuild it once: python3 tools/install_app.py"
        if state == camera_attention.DENIED:
            return (
                "macOS doesn't allow the camera yet: "
                "<a href='x-apple.systempreferences:com.apple.preference.security?Privacy_Camera'>open Privacy → Camera</a>."
            )
        if state == camera_attention.NOT_ASKED:
            return "macOS asks once for the camera: click Allow in its window."
        return ""
