"""The Efficiency page of the activity popover: what may use the battery, in one place.

Three ready-made mixes on top (Max learning, Balanced, Battery saver), then one switch per
optional feature with what it does for learning and what it costs, and the automatic saver
for low battery at the bottom. Changes apply at once and are saved.
"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QButtonGroup,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QProgressBar,
    QSizePolicy,
    QSpinBox,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ..config import Settings
from ..services import camera_attention, efficiency
from .style import tokens
from .switch import Switch

COST_WORDS = {1: "light", 2: "medium", 3: "heavy"}


def _cost_html(cost: int) -> str:
    t = tokens()
    dots = "".join(f"<span style='color:{t.accent if i < cost else t.border}'>●</span>" for i in range(3))
    return f"<span style='letter-spacing:1px'>{dots}</span> <span style='color:{t.muted}'>{COST_WORDS[cost]}</span>"


class EfficiencyPanel(QWidget):
    changed = Signal()  # a switch or profile changed and was saved

    def __init__(self, settings: Settings, parent=None):
        super().__init__(parent)
        self.settings = settings
        self.switches: dict[str, Switch] = {}
        self._rows: dict[str, QWidget] = {}

        intro = QLabel("Choose what may use the battery. Everything here is optional; the core of UniVerse always works.", wordWrap=True)
        intro.setObjectName("muted")

        # --- profiles: a segmented control ---------------------------------------
        self.profiles = QButtonGroup(self, exclusive=False)  # no segment lit when the switches are a custom mix
        track = QFrame(objectName="segmentTrack")
        track.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        inner = QHBoxLayout(track)
        inner.setContentsMargins(2, 2, 2, 2)
        inner.setSpacing(2)
        tips = {
            "max": "Everything on, the camera check continuous. Best while plugged in.",
            "balanced": "Everything on, the camera in short bursts.",
            "saver": "Only what costs next to nothing; heavy AI work waits or goes to Claude.",
        }
        self._profile_buttons: dict[str, QToolButton] = {}
        for key, name in efficiency.PROFILE_NAMES.items():
            button = QToolButton(objectName="segmentItem", text=name, checkable=True)
            button.setToolTip(tips[key])
            button.clicked.connect(lambda _=False, k=key: self._pick(k))
            self.profiles.addButton(button)
            inner.addWidget(button)
            self._profile_buttons[key] = button
        profile_row = QHBoxLayout()
        profile_row.addWidget(track)
        profile_row.addStretch()

        self.meter = QProgressBar(maximum=100, textVisible=False, objectName="activityBar")
        self.meter.setFixedHeight(6)
        self.meter_label = QLabel(objectName="muted")
        meter_row = QHBoxLayout()
        meter_row.addWidget(self.meter, 1)
        meter_row.addWidget(self.meter_label)

        self.camera_note = QLabel(wordWrap=True, objectName="muted")
        self.camera_note.setTextFormat(Qt.TextFormat.RichText)
        self.camera_note.setOpenExternalLinks(True)
        self.camera_note.setContentsMargins(18, 0, 0, 0)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 12, 0)  # room for the scroll bar beside the switches
        layout.setSpacing(8)
        layout.addWidget(intro)
        layout.addLayout(profile_row)
        layout.addLayout(meter_row)

        for group, title in (("learning", "While you learn"), ("background", "In the background")):
            heading = QLabel(title)
            heading.setObjectName("cardTitle")
            layout.addSpacing(4)
            layout.addWidget(heading)
            for f in efficiency.FEATURES:
                if f.group == group:
                    layout.addWidget(self._row(f))
                    if f.key == "camera_pulsed":
                        layout.addWidget(self.camera_note)  # right under the camera's own switches
                    if f.key == "app_watch":
                        layout.addWidget(self._build_app_lists())

        # --- automatic saver -----------------------------------------------------
        heading = QLabel("Low battery")
        heading.setObjectName("cardTitle")
        self.auto_switch = Switch(checked=bool(settings.saver_below))
        self.auto_limit = QSpinBox(minimum=5, maximum=95, singleStep=5, suffix=" %")
        self.auto_limit.setValue(settings.saver_below or 30)
        self.auto_limit.setEnabled(bool(settings.saver_below))
        self.auto_switch.toggled.connect(self._save_auto)
        self.auto_limit.valueChanged.connect(self._save_auto)
        text = QLabel("Battery saver by itself below")
        auto_row = QHBoxLayout()
        auto_row.addWidget(text, 1)
        auto_row.addWidget(self.auto_limit)
        auto_row.addWidget(self.auto_switch)
        self.auto_note = QLabel(wordWrap=True, objectName="muted")
        layout.addSpacing(4)
        layout.addWidget(heading)
        layout.addLayout(auto_row)
        layout.addWidget(self.auto_note)
        self.refresh()

    def _build_app_lists(self) -> QWidget:
        """Two short lists the student keeps: apps that are for learning, apps that distract. Comma-separated."""
        box = QWidget()
        grid = QGridLayout(box)
        grid.setContentsMargins(18, 0, 0, 2)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(4)
        self.learning_apps = QLineEdit(objectName="searchField", placeholderText="e.g. Safari, Spotify")
        self.distracting_apps = QLineEdit(objectName="searchField", placeholderText="e.g. Mail")
        for row, (label, field, key) in enumerate(
            (("Also for learning", self.learning_apps, "learning_apps"), ("Also distracting", self.distracting_apps, "distracting_apps"))
        ):
            text = QLabel(label, objectName="muted")
            grid.addWidget(text, row, 0)
            grid.addWidget(field, row, 1)
            field.editingFinished.connect(lambda f=field, k=key: self._save_apps(f, k))
        note = QLabel("Messengers, social media, games and streaming count as distracting; PDF readers, notes and "
                      "calculators as learning; anything else after two minutes in a row.", wordWrap=True, objectName="muted")
        grid.addWidget(note, 2, 0, 1, 2)
        self.app_lists = box
        return box

    def _save_apps(self, field: QLineEdit, key: str) -> None:
        names = [name.strip() for name in field.text().split(",") if name.strip()]
        if names == list(getattr(self.settings, key)):
            return
        setattr(self.settings, key, names)
        other = "distracting_apps" if key == "learning_apps" else "learning_apps"  # one app, one list
        setattr(self.settings, other, [a for a in getattr(self.settings, other) if a.casefold() not in {n.casefold() for n in names}])
        self._saved()

    def _row(self, f: efficiency.Feature) -> QWidget:
        row = QWidget()
        line = QHBoxLayout(row)
        line.setContentsMargins(0, 2, 0, 2)
        line.setSpacing(10)
        cost = f" &nbsp;{_cost_html(f.cost)}" if f.cost > 0 else ""
        label = QLabel(f"<b>{f.title}</b>{cost}<br><span style='color:{tokens().muted}'>{f.gives}</span>", wordWrap=True)
        label.setTextFormat(Qt.TextFormat.RichText)
        switch = Switch(checked=bool(getattr(self.settings, f.key, False)))
        switch.setToolTip(f.gives)
        switch.toggled.connect(lambda on, k=f.key: self._flip(k, on))
        line.addWidget(label, 1)
        line.addWidget(switch, 0, Qt.AlignmentFlag.AlignVCenter)
        if f.key == "camera_pulsed":
            line.setContentsMargins(18, 0, 0, 2)  # belongs to the camera check above it
        self.switches[f.key] = switch
        self._rows[f.key] = row
        return row

    # --- changes ----------------------------------------------------------------

    def _flip(self, key: str, on: bool) -> None:
        if bool(getattr(self.settings, key, False)) == on:
            return
        efficiency.set_feature(self.settings, key, on)
        self._saved()

    def _pick(self, name: str) -> None:
        efficiency.apply_profile(self.settings, name)
        self._saved()

    def _save_auto(self) -> None:
        self.settings.saver_below = self.auto_limit.value() if self.auto_switch.isChecked() else 0
        self.auto_limit.setEnabled(self.auto_switch.isChecked())
        self._saved()

    def _saved(self) -> None:
        try:
            self.settings.save()
        except OSError:
            pass
        self.refresh()
        self.changed.emit()

    # --- showing ------------------------------------------------------------------

    def refresh(self) -> None:
        s = self.settings
        for key, switch in self.switches.items():
            switch.blockSignals(True)
            switch.setChecked(bool(getattr(s, key, False)))
            switch._set(1.0 if switch.isChecked() else 0.0)
            switch.blockSignals(False)
        self._rows["camera_pulsed"].setVisible(bool(s.camera_focus))
        self.app_lists.setVisible(bool(s.app_watch))
        for field, key in ((self.learning_apps, "learning_apps"), (self.distracting_apps, "distracting_apps")):
            if not field.hasFocus():
                field.setText(", ".join(getattr(s, key)))
        self.switches["ai_recheck"].setEnabled(bool(s.local_ai))
        current = efficiency.current_profile(s)
        for key, button in self._profile_buttons.items():
            button.setChecked(key == current)
        load = efficiency.energy(s)
        self.meter.setValue(load)
        self.meter_label.setText(f"Optional load {load} %" + (" · custom mix" if current == "custom" else ""))
        self.camera_note.setText(self._camera_text())
        self.camera_note.setVisible(bool(self.camera_note.text()))
        if efficiency.saving(s):
            self.auto_note.setText("Battery saver is on because the battery is low. Plugging in brings everything back.")
        elif s.saver_below:
            self.auto_note.setText(f"On battery below {s.saver_below} %, everything heavy switches off and comes back when you plug in.")
        else:
            self.auto_note.setText("Off: nothing switches by itself.")

    def _camera_text(self) -> str:
        if not self.settings.camera_focus:
            return ""
        if not camera_attention.available():
            return "No camera found (or the camera packages are missing): the check stays off."
        state = camera_attention.permission()
        if state == camera_attention.DENIED:
            return (
                "macOS does not allow UniVerse to use the camera. "
                "<a href='x-apple.systempreferences:com.apple.preference.security?Privacy_Camera'>Open Privacy → Camera</a> and allow it."
            )
        if state == camera_attention.NOT_ASKED:
            return "macOS asks once for the camera when your next focus block starts."
        return "The camera runs only during focus blocks in the Tutor and Practice, never in breaks. The green light shows when."
