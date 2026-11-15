"""Controls that float over content in a Liquid Glass capsule (macOS 26), like Preview's.

Glass goes on controls above the material, never behind text you read: the
slide scrolls under the capsule and shows through it, blurred. Each item
mirrors a Qt control that stays in the widget tree (hidden), so the logic,
shortcuts and tests keep working on the Qt side. Without native glass the
Qt controls simply stay visible.

The capsule moves the way system glass does (``_mac_floating.py``): it fades and rises
in, changes width smoothly when items step aside, a pressed symbol bounces and a symbol
that changes (play/pause) morphs. "Reduce motion" turns all of that off.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from typing import Callable

from PySide6.QtCore import SignalInstance
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QAbstractButton, QSlider, QWidget


# How much an item wants to stay when the capsule is narrower than everything (the
# rest is still in the Qt widget's menus and shortcuts). macOS drops the lowest first.
MUST, HIGH, LOW = 1000, 750, 250


@dataclass
class Button:
    symbol: str | Callable[[], str]  # SF Symbol name, or a function for one that changes (play/pause)
    mirror: QAbstractButton  # clicking the glass button clicks this; its checked/enabled/tooltip show
    keep: int = HIGH
    label: str = ""  # shown beside the symbol, where the symbol alone would not say enough
    prominent: bool = False  # the capsule's main action (play): always on a filled accent circle


@dataclass
class Text:
    text: Callable[[], str]
    changed: list[SignalInstance] = field(default_factory=list)  # when to read ``text`` again
    tooltip: str = ""
    on_click: Callable[[], None] | None = None
    keep: int = MUST


@dataclass
class Menu:
    symbol: str
    tooltip: str
    menu: Callable  # returns the QMenu to pop up
    keep: int = LOW
    color: Callable[[], str] | None = None  # shows a dot in this colour instead of the symbol (the pen's colour)


@dataclass
class Slider:
    mirror: QSlider  # range and value come from it
    released: Callable[[int], None]  # the value where the user let go
    width: int = 130
    keep: int = HIGH


DIVIDER = "divider"


def available() -> bool:
    if sys.platform != "darwin" or QGuiApplication.platformName() != "cocoa":
        return False
    try:
        from . import _mac_floating  # noqa: F401
    except ImportError:  # pyobjc missing, or a macOS without NSGlassEffectView
        return False
    return True


def attach(host: QWidget, items: list, visible: Callable[[], bool] = lambda: True):
    """Float ``items`` at the bottom centre of ``host``; returns an object with ``refresh()``."""
    from . import _mac_floating

    return _mac_floating.GlassBar(host, items, visible)


def restyle_all() -> None:
    """Every capsule takes the current design (style.heritage) now, not at its next refresh."""
    if available():
        from . import _mac_floating

        _mac_floating.refresh_all()
