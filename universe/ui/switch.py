"""A small on/off switch in the macOS style: a capsule track with a sliding knob.

A QAbstractButton, so ``toggled``, ``setChecked`` and keyboard focus work as with a checkbox.
"""

from __future__ import annotations

from PySide6.QtCore import Property, QEasingCurve, QPropertyAnimation, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QAbstractButton, QSizePolicy

from .style import qcolor, tokens


class Switch(QAbstractButton):
    W, H = 34, 20

    def __init__(self, parent=None, checked: bool = False):
        super().__init__(parent)
        self.setCheckable(True)
        self.setChecked(checked)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._pos = 1.0 if checked else 0.0
        self._anim = QPropertyAnimation(self, b"knob", self)
        self._anim.setDuration(140)
        self._anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.toggled.connect(self._slide)

    def sizeHint(self) -> QSize:
        return QSize(self.W, self.H)

    def _get(self) -> float:
        return self._pos

    def _set(self, value: float) -> None:
        self._pos = value
        self.update()

    knob = Property(float, _get, _set)

    def _slide(self, on: bool) -> None:
        self._anim.stop()
        if not self.isVisible():
            self._set(1.0 if on else 0.0)
            return
        self._anim.setStartValue(self._pos)
        self._anim.setEndValue(1.0 if on else 0.0)
        self._anim.start()

    def paintEvent(self, _event) -> None:
        t = tokens()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        track = QRectF(0.5, 0.5, self.W - 1, self.H - 1)
        off, on = qcolor(t.border), QColor(t.accent_fill)
        mix = QColor(
            round(off.red() + (on.red() - off.red()) * self._pos),
            round(off.green() + (on.green() - off.green()) * self._pos),
            round(off.blue() + (on.blue() - off.blue()) * self._pos),
            round(off.alpha() + (on.alpha() - off.alpha()) * self._pos),
        )
        if not self.isEnabled():
            mix.setAlpha(mix.alpha() // 2)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(mix)
        p.drawRoundedRect(track, self.H / 2, self.H / 2)
        d = self.H - 4
        x = 2 + (self.W - 4 - d) * self._pos
        p.setBrush(QColor(255, 255, 255, 250 if self.isEnabled() else 160))
        p.drawEllipse(QRectF(x, 2, d, d))
        if self.hasFocus():
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QColor(t.accent))
            p.drawRoundedRect(track, self.H / 2, self.H / 2)
