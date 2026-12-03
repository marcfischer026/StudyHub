"""Tests for pausing background work: process freezing, queue, battery rules."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("UNIVERSE_DATA_DIR", tempfile.mkdtemp())
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import psutil  # noqa: E402
from PySide6.QtCore import QEventLoop, Qt, QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

import universe  # noqa: E402,F401
from universe.config import Settings  # noqa: E402
from universe.services.jobcontrol import Cancelled, JobControl  # noqa: E402
from universe.services.system_monitor import Snapshot  # noqa: E402
from universe.ui.jobs import ActivityIndicator, JobManager  # noqa: E402

app = QApplication.instance() or QApplication([])


def wait_until(condition, timeout=5.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if condition():
            return True
        loop = QEventLoop()
        QTimer.singleShot(20, loop.quit)
        loop.exec()
    return condition()


class JobControlTests(unittest.TestCase):
    def test_pause_really_freezes_a_child_process(self):
        proc = subprocess.Popen([sys.executable, "-c", "while True: pass"])
        control = JobControl()
        try:
            control.register_process(proc)
            control.pause()
            time.sleep(0.2)
            self.assertEqual(psutil.Process(proc.pid).status(), psutil.STATUS_STOPPED)
            control.resume()
            time.sleep(0.2)
            self.assertNotEqual(psutil.Process(proc.pid).status(), psutil.STATUS_STOPPED)
            control.cancel()
            proc.wait(timeout=5)
        finally:
            if proc.poll() is None:
                proc.kill()

    def test_checkpoint_blocks_while_paused_and_raises_on_cancel(self):
        control = JobControl()
        control.pause()
        passed = threading.Event()
        thread = threading.Thread(target=lambda: (control.checkpoint(), passed.set()))
        thread.start()
        time.sleep(0.1)
        self.assertFalse(passed.is_set())
        control.resume()
        thread.join(1)
        self.assertTrue(passed.is_set())
        control.cancel()
        with self.assertRaises(Cancelled):
            control.checkpoint()


class JobManagerTests(unittest.TestCase):
    def test_runs_one_at_a_time_and_waits_while_paused(self):
        jobs = JobManager()
        order, results = [], []

        def make(name):
            def fn(progress, control):
                order.append(name)
                for pct in (50, 100):
                    control.checkpoint()
                    progress(pct)
                return name

            return fn

        jobs.pause("manual")
        jobs.submit("transcribe", "A", make("A"), results.append, key="A")
        self.assertIsNone(jobs.submit("transcribe", "A again", make("A"), key="A"))  # de-duplicated
        jobs.submit("classify", "B", make("B"), results.append)
        time.sleep(0.2)
        self.assertEqual(order, [])  # paused: nothing starts
        jobs.resume()
        self.assertTrue(wait_until(lambda: results == ["A", "B"]))
        self.assertEqual(order, ["A", "B"])
        self.assertEqual([j.status for j in jobs.history], ["done", "done"])

    def test_cancel_running_job(self):
        jobs = JobManager()
        started = threading.Event()

        def slow(progress, control):
            started.set()
            while True:
                control.checkpoint()
                time.sleep(0.01)

        job = jobs.submit("classify", "slow", slow)
        self.assertTrue(started.wait(2))
        jobs.cancel(job)
        self.assertTrue(wait_until(lambda: job.status == "cancelled"))
        self.assertFalse(jobs.busy)


class BatteryRuleTests(unittest.TestCase):
    def make(self, **settings):
        jobs = JobManager()
        indicator = ActivityIndicator(jobs, Settings(**settings))
        indicator.timer.stop()
        return jobs, indicator

    def set_battery(self, indicator, pct, plugged):
        indicator.snapshot = Snapshot(battery=pct, plugged=plugged)
        indicator._apply_battery_rules()

    def test_low_battery_pauses_and_charging_resumes(self):
        jobs, indicator = self.make(battery_pause_below=20)
        self.set_battery(indicator, 15, False)
        self.assertEqual(jobs.pause_reason, "battery")
        self.set_battery(indicator, 15, True)
        self.assertFalse(jobs.paused)

    def test_only_while_charging(self):
        jobs, indicator = self.make(only_when_charging=True, battery_pause_below=0)
        self.set_battery(indicator, 90, False)
        self.assertEqual(jobs.pause_reason, "unplugged")
        self.set_battery(indicator, 90, True)
        self.assertFalse(jobs.paused)

    def test_manual_pause_is_not_undone_by_battery_rules(self):
        jobs, indicator = self.make(battery_pause_below=20)
        jobs.pause("manual")
        self.set_battery(indicator, 80, True)
        self.assertEqual(jobs.pause_reason, "manual")


class ModelKeeperTests(unittest.TestCase):
    """LM Studio is simulated: one loaded instance, unload recorded."""

    def setUp(self):
        from universe.services import lmstudio, local_llm

        self.lmstudio, self.local_llm = lmstudio, local_llm
        self.loaded = {"qwen3-14b-mlx"}
        self.unloaded = []
        self.originals = (local_llm.find_server, lmstudio.loaded_instances, lmstudio.unload)
        local_llm.find_server = lambda settings: ("http://fake:8080/v1", "qwen3-14b-mlx")
        lmstudio.loaded_instances = lambda root, timeout=1.5: [
            lmstudio.Instance(i, i, "Qwen3 14B", "llm", 8.3, 35072) for i in sorted(self.loaded)
        ]

        def fake_unload(root, instance_id, timeout=30):
            self.unloaded.append((root, instance_id))
            self.loaded.discard(instance_id)

        lmstudio.unload = fake_unload

    def tearDown(self):
        self.local_llm.find_server, self.lmstudio.loaded_instances, self.lmstudio.unload = self.originals

    def test_unloads_model_after_idle_time_but_not_while_busy(self):
        from universe.ui.jobs import ModelKeeper

        jobs = JobManager()
        keeper = ModelKeeper(jobs, Settings(local_llm_unload_after=1))
        keeper.timer.stop()
        self.assertTrue(wait_until(lambda: keeper.instances is not None))
        self.assertAlmostEqual(keeper.loaded_gb, 8.3)
        keeper.used["qwen3-14b-mlx"] = time.monotonic() - 5  # UniVerse used it 5 s ago

        jobs.queue.append(object())  # pretend a job is waiting → must not unload
        keeper.poll()
        wait_until(lambda: not keeper._polling)
        self.assertEqual(self.unloaded, [])
        jobs.queue.clear()

        keeper.used["qwen3-14b-mlx"] = time.monotonic() - 5
        keeper.poll()
        self.assertTrue(wait_until(lambda: self.unloaded == [("http://fake:8080", "qwen3-14b-mlx")]))
        self.assertTrue(wait_until(lambda: keeper.instances == []))

    def test_models_used_by_others_are_left_alone(self):
        from universe.ui.jobs import ModelKeeper

        keeper = ModelKeeper(JobManager(), Settings(local_llm_unload_after=1))
        keeper.timer.stop()
        self.assertTrue(wait_until(lambda: keeper.instances is not None))
        time.sleep(0.05)
        keeper.poll()
        wait_until(lambda: not keeper._polling)
        self.assertEqual(self.unloaded, [])  # never used by UniVerse → not touched automatically

    def test_deleting_the_keeper_during_a_poll_does_not_hang(self):
        """Its destructor runs with the GIL held; a pool it owned would wait there for the
        poll, which needs the GIL: the whole app froze when a window went away at that moment."""
        from PySide6.QtTest import QTest

        from universe.ui.jobs import ModelKeeper, poll_pool

        started, release = threading.Event(), threading.Event()

        def slow(settings):
            started.set()
            release.wait(5)
            time.sleep(0.2)  # still running when the keeper is deleted
            return "http://fake:8080/v1", "qwen3-14b-mlx"

        self.local_llm.find_server = slow
        keeper = ModelKeeper(JobManager(), Settings(local_llm_unload_after=1))
        keeper.timer.stop()
        self.assertTrue(wait_until(lambda: started.is_set()))
        keeper.deleteLater()
        release.set()
        QTest.qWait(50)  # runs the deletion, as a window closed under the event loop does
        self.assertTrue(poll_pool.waitForDone(5000))
        QApplication.processEvents()  # the late result reaches a keeper that is gone: no error


if __name__ == "__main__":
    unittest.main()


class ActivityPopupTests(unittest.TestCase):
    def test_opening_the_popup_shows_no_window_of_its_own(self):
        """Any top-level window shown on the way, even for a moment, switches Spaces in full screen."""
        from PySide6.QtCore import QEvent, QObject
        from PySide6.QtWidgets import QMainWindow, QWidget

        class ShownWindows(QObject):
            def __init__(self):
                super().__init__()
                self.shown = []

            def eventFilter(self, obj, event):
                if event.type() == QEvent.Type.Show and isinstance(obj, QWidget) and obj.isWindow():
                    self.shown.append(type(obj).__name__)
                return False

        window = QMainWindow()
        indicator = ActivityIndicator(JobManager(), Settings())
        indicator.timer.stop()
        window.statusBar().addPermanentWidget(indicator)
        window.show()
        spy = ShownWindows()
        app.installEventFilter(spy)
        try:
            indicator.toggle_popup()
        finally:
            app.removeEventFilter(spy)
        self.assertEqual(spy.shown, [])
        indicator.popup.close()
        window.close()

    def test_each_page_gets_its_own_width_and_stays_inside_the_window(self):
        """Back from the wider Attention page, Efficiency shrinks again instead of reaching past the window."""
        from PySide6.QtWidgets import QMainWindow

        window = QMainWindow()
        window.resize(1000, 800)
        indicator = ActivityIndicator(JobManager(), Settings())
        indicator.timer.stop()
        window.statusBar().addPermanentWidget(indicator)
        window.show()
        app.processEvents()
        indicator.toggle_popup()
        popup = indicator.popup
        widths = {}
        for page in (1, 2, 1):
            popup.show_page(page)
            app.processEvents()
            widths.setdefault(page, []).append(popup.width())
            self.assertLessEqual(popup.geometry().right(), window.width(), f"page {page} reaches past the window")
        self.assertEqual(widths[1][0], widths[1][1])
        self.assertGreater(widths[2][0], widths[1][0])
        popup.close()
        window.close()

    def test_values_in_the_popover_change_in_place(self):
        """No dropdown windows in the popover (a click there could get lost): steppers change values right where they are."""
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QMainWindow, QPushButton

        window = QMainWindow()
        window.resize(900, 700)
        window.setCentralWidget(QPushButton("elsewhere"))
        indicator = ActivityIndicator(JobManager(), Settings(local_llm_unload_after=300, battery_pause_below=20))
        indicator.timer.stop()
        window.statusBar().addPermanentWidget(indicator)
        window.show()
        indicator.toggle_popup()
        popup = indicator.popup
        QTest.mouseClick(popup.unload_minutes.plus, Qt.MouseButton.LeftButton)
        self.assertEqual(indicator.settings.local_llm_unload_after, 10 * 60)
        QTest.mouseClick(popup.threshold.minus, Qt.MouseButton.LeftButton)
        self.assertEqual(indicator.settings.battery_pause_below, 15)
        self.assertTrue(popup.isVisible(), "changing a value never closes the popover")
        popup.unload_minutes.setValue(1)
        self.assertFalse(popup.unload_minutes.minus.isEnabled(), "no step below the smallest value")
        popup.close()
        window.close()

    def test_popover_is_kept_between_openings_and_takes_changed_settings(self):
        """Built once (building it took long on every click), yet shows what changed while closed."""
        from PySide6.QtWidgets import QMainWindow, QPushButton

        window = QMainWindow()
        window.resize(900, 700)
        window.setCentralWidget(QPushButton("elsewhere"))
        settings = Settings(battery_pause_below=20, only_when_charging=False)
        indicator = ActivityIndicator(JobManager(), settings)
        indicator.timer.stop()
        window.statusBar().addPermanentWidget(indicator)
        window.show()
        indicator.toggle_popup()
        first = indicator.popup
        indicator.toggle_popup()  # closes
        settings.battery_pause_below, settings.only_when_charging = 40, True
        indicator.toggle_popup()
        self.assertIs(indicator.popup, first)
        self.assertTrue(first.isVisible())
        self.assertEqual(first.threshold.value(), 40)
        self.assertTrue(first.only_charging.isChecked())
        first.close()
        window.close()

    def test_apps_are_added_from_a_list_inside_the_popover(self):
        from unittest import mock

        from universe.services import app_focus
        from universe.ui.efficiency_panel import EfficiencyPanel

        settings = Settings(app_watch=True)
        panel = EfficiencyPanel(settings)
        with mock.patch.object(app_focus, "running_apps", return_value=[("Safari", "")]), \
             mock.patch.object(app_focus, "installed_apps", return_value=[("Safari", ""), ("Preview", "")]):
            panel.add_app.setChecked(True)
            names = [panel.app_list.item(i).text() for i in range(panel.app_list.count())]
            self.assertEqual(names, ["Safari", "Preview"], "open apps first, each once")
            panel.app_search.setText("prev")
            self.assertEqual(panel.app_list.count(), 1)
            panel.app_list.itemClicked.emit(panel.app_list.item(0))
        self.assertEqual(settings.distracting_apps, ["Preview"], "a built-in learning app is added as the other kind")
        self.assertFalse(panel.add_app.isChecked(), "the list closes after a pick")
        panel._set_app("Preview", "learning")
        self.assertEqual((settings.learning_apps, settings.distracting_apps), (["Preview"], []))

    def test_switching_the_camera_on_asks_macos_right_away(self):
        from unittest import mock

        from universe.services import camera_attention
        from universe.ui.efficiency_panel import EfficiencyPanel

        settings = Settings(camera_focus=False)
        panel = EfficiencyPanel(settings)
        with mock.patch.object(camera_attention, "permission", return_value=camera_attention.NOT_ASKED), \
             mock.patch.object(camera_attention, "ask_permission") as ask:
            panel.switches["camera_focus"].setChecked(True)
        self.assertTrue(settings.camera_focus)
        ask.assert_called_once()

    def test_popup_is_a_panel_in_the_window_and_closes_like_a_popover(self):
        from PySide6.QtCore import QPointF
        from PySide6.QtGui import QKeyEvent, QMouseEvent
        from PySide6.QtWidgets import QMainWindow, QPushButton

        window = QMainWindow()
        window.resize(900, 700)
        outside = QPushButton("elsewhere")
        window.setCentralWidget(outside)
        indicator = ActivityIndicator(JobManager(), Settings())
        indicator.timer.stop()
        window.statusBar().addPermanentWidget(indicator)
        window.show()
        indicator.toggle_popup()
        popup = indicator.popup
        self.assertFalse(popup.isWindow())  # no window of its own to flicker or switch Spaces
        self.assertTrue(popup.isVisible())
        self.assertGreaterEqual(popup.y(), 0)
        app.sendEvent(popup, QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier))
        self.assertFalse(popup.isVisible())
        indicator.toggle_popup()
        popup = indicator.popup
        press = QMouseEvent(
            QMouseEvent.Type.MouseButtonPress, QPointF(5, 5), outside.mapToGlobal(QPointF(5, 5)),
            Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
        )
        app.sendEvent(outside, press)
        self.assertFalse(popup.isVisible())
        window.close()
