"""Tests for the stable app updating itself from the stable branch."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("UNIVERSE_DATA_DIR", tempfile.mkdtemp())
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import universe  # noqa: E402,F401
from universe.config import Settings  # noqa: E402
from universe.ui.main_window import MainWindow  # noqa: E402  (before PySide6: lancedb fails to import after it on Python 3.15)

from PySide6.QtWidgets import QApplication  # noqa: E402

from universe.services import updater  # noqa: E402

app = QApplication.instance() or QApplication([])


def git(folder: Path, *args: str) -> str:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    return subprocess.run(["git", *args], cwd=folder, capture_output=True, text=True, check=True, env=env).stdout.strip()


class UpdaterTests(unittest.TestCase):
    """``origin`` stands in for GitHub, ``app`` for the installed stable copy."""

    def setUp(self):
        root = Path(tempfile.mkdtemp())
        self.origin, self.app = root / "origin", root / "app"
        self.origin.mkdir()
        git(self.origin, "init", "--quiet", "--initial-branch", "stable")
        self.release("0.1.0", "First release")
        git(root, "clone", "--quiet", str(self.origin), str(self.app))

    def release(self, version: str, message: str, requirements: str = "") -> None:
        (self.origin / "universe").mkdir(exist_ok=True)
        (self.origin / "universe" / "__init__.py").write_text(f'"""App."""\n\n__version__ = "{version}"\n')
        if requirements:
            (self.origin / "requirements.txt").write_text(requirements)
        git(self.origin, "add", "-A")
        git(self.origin, "commit", "--quiet", "-m", message)

    def version(self) -> str:
        return (self.app / "universe" / "__init__.py").read_text().split('"')[-2]

    def test_nothing_new_means_no_update(self):
        self.assertIsNone(updater.check(self.app))
        self.assertIsNone(updater.update(self.app))

    def test_release_is_found_with_its_version_and_notes(self):
        self.release("0.2.0", "Remember the last slide")
        self.release("0.2.1", "Fix the reminder")
        found = updater.check(self.app)
        self.assertEqual((found.version, found.commits), ("0.2.1", 2))
        self.assertEqual(found.notes, ["Fix the reminder", "Remember the last slide"])
        self.assertEqual(self.version(), "0.1.0")  # checking installs nothing

    def test_update_moves_the_copy_to_the_release(self):
        self.release("0.2.0", "Remember the last slide")
        self.assertEqual(updater.update(self.app).version, "0.2.0")
        self.assertEqual(self.version(), "0.2.0")
        self.assertIsNone(updater.check(self.app))

    def test_changes_in_the_copy_are_never_overwritten(self):
        (self.app / "universe" / "__init__.py").write_text("# edited by hand\n")
        self.release("0.2.0", "Remember the last slide")
        with self.assertRaises(updater.UpdateError):
            updater.update(self.app)
        self.assertEqual((self.app / "universe" / "__init__.py").read_text(), "# edited by hand\n")

    def test_untracked_files_such_as_the_marker_do_not_block(self):
        (self.app / updater.MARKER).write_text("stable\n")
        self.release("0.2.0", "Remember the last slide")
        updater.update(self.app)
        self.assertEqual(self.version(), "0.2.0")

    def test_new_requirements_are_installed(self):
        self.release("0.2.0", "Needs a package", requirements="somepackage\n")
        with mock.patch("universe.services.updater.install_requirements") as install:
            updater.update(self.app)
        install.assert_called_once()
        self.assertEqual(self.version(), "0.2.0")

    def test_failed_install_leaves_the_old_version_in_place(self):
        self.release("0.2.0", "Needs a package", requirements="somepackage\n")
        error = updater.UpdateError("no network")
        with mock.patch("universe.services.updater.install_requirements", side_effect=error):
            with self.assertRaises(updater.UpdateError):
                updater.update(self.app)
        self.assertEqual(self.version(), "0.1.0")
        self.assertFalse((self.app / "requirements.txt").exists())

    def test_unreachable_remote_is_an_error_not_a_crash(self):
        git(self.app, "remote", "set-url", "origin", str(self.app / "nowhere"))
        with self.assertRaises(updater.UpdateError):
            updater.check(self.app)

    def test_channel(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("UNIVERSE_CHANNEL", None)
            self.assertEqual(updater.channel(self.app), "dev")
            (self.app / updater.MARKER).write_text("stable\n")
            self.assertEqual(updater.channel(self.app), "stable")
            os.environ["UNIVERSE_CHANNEL"] = "dev"
            self.assertEqual(updater.channel(self.app), "dev")


class WindowTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch("universe.ui.main_window.QMessageBox")
        self.message_box = patcher.start()
        self.addCleanup(patcher.stop)
        notify = mock.patch("universe.ui.main_window.notify")  # no real notification from a test
        notify.start()
        self.addCleanup(notify.stop)
        self.window = MainWindow(Settings())
        self.addCleanup(self.window.deleteLater)
        # The check runs in place instead of on a worker thread.
        self.window._start = lambda worker, on_done=None, on_fail=None, pool=None: on_done(worker.fn())

    def check(self, channel: str, found, manual: bool = False) -> mock.Mock:
        with (
            mock.patch("universe.ui.main_window.updater.channel", return_value=channel),
            mock.patch("universe.ui.main_window.updater.update", return_value=found) as update,
        ):
            self.window.check_for_updates(manual=manual)
        return update

    def test_dev_never_updates_itself(self):
        self.check("dev", None).assert_not_called()
        self.check("dev", None, manual=True).assert_not_called()
        self.message_box.information.assert_called_once()  # asked for: says why

    def test_stable_installs_what_was_released_and_says_to_restart(self):
        self.check("stable", updater.Update("9.9.9", 2, ["A", "B"])).assert_called_once()
        self.assertIn("UniVerse 9.9.9 is installed", self.window.statusBar().currentMessage())
        self.message_box.information.assert_not_called()  # no dialog in the middle of a lecture

    def test_switched_off_in_settings_but_the_menu_still_works(self):
        self.window.settings.auto_update = False
        self.check("stable", None).assert_not_called()
        self.check("stable", None, manual=True).assert_called_once()
        self.assertIn("up to date", self.message_box.information.call_args.args[2])


if __name__ == "__main__":
    unittest.main()
