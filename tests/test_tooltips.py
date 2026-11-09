"""Every button that shows only an icon explains itself on hover, and soon."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("UNIVERSE_DATA_DIR", tempfile.mkdtemp())
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import universe  # noqa: E402,F401
from universe.config import Settings  # noqa: E402
from universe.ui.main_window import MainWindow  # noqa: E402  (before PySide6: lancedb fails to import after it on Python 3.15)

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QAbstractButton, QApplication, QStyle, QToolButton  # noqa: E402

from universe.ui import style  # noqa: E402
from universe.ui.settings_dialog import SettingsDialog  # noqa: E402

app = QApplication.instance() or QApplication([])

# Qt's own helpers (the clear button in a search field, a toolbar's overflow arrow): not ours to label.
QT_INTERNAL = ("qt_", "ScrollLeftButton", "ScrollRightButton")


def unexplained(root) -> list[str]:
    """Buttons under ``root`` that show an icon and no words, and have no tooltip."""
    found = []
    for button in root.findChildren(QAbstractButton):
        if button.objectName().startswith(QT_INTERNAL) or button.parent().inherits("QLineEdit"):
            continue
        icon_only = isinstance(button, QToolButton) and button.toolButtonStyle() == Qt.ToolButtonStyle.ToolButtonIconOnly
        wordless = not button.text().strip() or icon_only
        if wordless and not button.icon().isNull() and not button.toolTip().strip():
            found.append(f"{type(button.parent()).__name__} › {button.objectName() or type(button).__name__}")
    return found


class TooltipTests(unittest.TestCase):
    def test_icon_buttons_in_the_main_window_have_a_tooltip(self):
        window = MainWindow(Settings())
        self.addCleanup(window.deleteLater)
        lecture = window.workspace.create_subject("Tooltips").create_lecture("Week 1")
        window.sidebar.refresh(select=lecture)
        self.assertEqual(unexplained(window), [])

    def test_icon_buttons_in_settings_have_a_tooltip(self):
        dialog = SettingsDialog(Settings())
        self.addCleanup(dialog.deleteLater)
        self.assertEqual(unexplained(dialog), [])

    def test_toolbar_actions_say_more_than_their_name(self):
        window = MainWindow(Settings())
        self.addCleanup(window.deleteLater)
        actions = [window.record_action, window.stamp_action, window.export_action, window.import_action]
        actions += [window.part_actions["sidebar"], window.part_actions["inspector"], *window.mode_actions.values()]
        for action in actions:
            self.assertGreater(len(action.toolTip()), len(action.text()), action.text())

    def test_tooltips_come_up_sooner_than_qt_would_show_them(self):
        style.apply(app)
        self.addCleanup(app.setStyleSheet, "")
        self.assertEqual(app.style().styleHint(QStyle.StyleHint.SH_ToolTip_WakeUpDelay), style.TOOLTIP_DELAY_MS)
        self.assertLess(style.TOOLTIP_DELAY_MS, 700)


if __name__ == "__main__":
    unittest.main()
