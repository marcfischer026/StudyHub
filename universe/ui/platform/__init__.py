"""Operating-system specifics for the window chrome, behind one small interface.

The window only calls :mod:`.toolbar` and the accessibility checks here; each OS gets
its own backend (``_mac`` today, Windows later). Without a backend everything
falls back to ordinary Qt widgets, so the app always stays usable.
"""

from __future__ import annotations

import sys


def _workspace():
    if sys.platform != "darwin":
        return None
    try:
        from AppKit import NSWorkspace
    except ImportError:  # pyobjc missing
        return None
    return NSWorkspace.sharedWorkspace()


def quick_tooltips(delay_ms: int) -> None:
    """Native controls (toolbar, glass capsules) explain themselves after ``delay_ms`` of
    hovering instead of the system's leisurely default. Only for this process, nothing is saved."""
    if sys.platform != "darwin":
        return
    try:
        from Foundation import NSUserDefaults
    except ImportError:  # pyobjc missing
        return
    NSUserDefaults.standardUserDefaults().registerDefaults_({"NSInitialToolTipDelay": delay_ms})


def reduce_motion() -> bool:
    """The user asked the OS to cut animations; skip ours too."""
    workspace = _workspace()
    return bool(workspace and workspace.accessibilityDisplayShouldReduceMotion())
