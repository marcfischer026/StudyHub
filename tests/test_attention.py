"""Tests for the camera focus check (logic only), the efficiency menu's rules and the focus record."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("UNIVERSE_DATA_DIR", tempfile.mkdtemp())

from universe.config import Settings  # noqa: E402
from universe.services import attention, efficiency, focus_timer  # noqa: E402
from universe.services.attention import AttentionMeter, Sample, describe, openness, where  # noqa: E402
from universe.services.focus_timer import FocusTimer  # noqa: E402

MIN = 60


def feed(meter: AttentionMeter, start: float, seconds: float, every: float = 0.4, **sample) -> float:
    t = start
    while t < start + seconds:
        meter.add(Sample(t=t, **({"face": True, "eyes": 0.3, "mouth": 0.1} | sample)))
        t += every
    return t


class AttentionMeterTests(unittest.TestCase):
    def test_where_the_face_points(self):
        self.assertEqual(where(Sample(0, face=False)), "gone")
        self.assertEqual(where(Sample(0, face=True, yaw=5, pitch=3)), "screen")
        self.assertEqual(where(Sample(0, face=True, yaw=5, pitch=35)), "down", "writing on paper")
        self.assertEqual(where(Sample(0, face=True, yaw=5, pitch=-35)), "down", "either sign of pitch")
        self.assertEqual(where(Sample(0, face=True, yaw=60, pitch=0)), "away")

    def test_openness_is_height_over_width(self):
        self.assertAlmostEqual(openness([(0, 0), (1, 0.1), (2, 0), (1, -0.2)]), 0.15)
        self.assertIsNone(openness([(0, 0)]))

    def test_open_eyes_are_calm_and_long_closures_are_tired(self):
        meter = AttentionMeter()
        t = feed(meter, 0, 3 * MIN)
        self.assertFalse(meter.fatigued(t))
        self.assertLess(meter.perclos(t), 0.05)
        # now a third of the time the eyes stay shut
        while t < 7 * MIN:
            t = feed(meter, t, 2, eyes=0.3)
            t = feed(meter, t, 1, eyes=0.05)
        self.assertTrue(meter.fatigued(t))

    def test_the_students_own_level_counts_not_a_fixed_one(self):
        """Narrow eyes that are open stay open: 'open' is learned from this face."""
        meter = AttentionMeter()
        t = feed(meter, 0, 4 * MIN, eyes=0.12)
        self.assertFalse(meter.fatigued(t))

    def test_repeated_yawns_are_tired(self):
        meter = AttentionMeter()
        t = feed(meter, 0, MIN)
        for _ in range(3):
            t = feed(meter, t, 3, mouth=0.8)
            t = feed(meter, t, 20)
        self.assertTrue(meter.fatigued(t))
        self.assertEqual(meter.summary(0)["yawns"], 3)

    def test_looking_away_is_drifting_but_writing_is_not(self):
        meter = AttentionMeter()
        t = feed(meter, 0, 3 * MIN, pitch=35)  # head down over notes
        self.assertFalse(meter.drifting(t))
        t = feed(meter, t, 3 * MIN, yaw=70)
        self.assertTrue(meter.drifting(t))

    def test_gone_counts_the_seconds_without_a_face(self):
        meter = AttentionMeter()
        t = feed(meter, 0, 10)
        t = feed(meter, t, 30, face=False)
        self.assertGreaterEqual(meter.gone_for(t), 29)

    def test_summary_and_its_line(self):
        meter = AttentionMeter()
        feed(meter, 0, 2 * MIN)
        summary = meter.summary(0)
        self.assertEqual(summary["screen"], 1.0)
        self.assertIn("at the screen 100%", describe(summary))
        self.assertEqual(describe({}), "")

    def test_usual_level_learns_only_from_calm_blocks(self):
        meter = AttentionMeter(usual_perclos=0.06)
        self.assertLess(meter.learn_usual(0.02), 0.06)
        before = meter.usual_perclos
        self.assertEqual(meter.learn_usual(0.4), before, "a tired block does not raise the bar")


class FocusTimerCameraTests(unittest.TestCase):
    def test_tired_eyes_bring_the_break_early(self):
        t = FocusTimer()
        t.activity(0)
        t.observe(9 * MIN, tired=False, drifting=False, gone=0)  # reading, not typing: still learning
        t.observe(11 * MIN, tired=True, drifting=False, gone=0)
        self.assertEqual(t.tick(11 * MIN), "due")
        self.assertEqual(t.reason, "tired")

    def test_drifting_brings_the_break_early_and_shortens_blocks(self):
        t = FocusTimer()
        t.activity(0)
        t.observe(9 * MIN, tired=False, drifting=True, gone=0)
        self.assertEqual(t.tick(9 * MIN), "focus", "never before ten minutes")
        t.observe(12 * MIN, tired=False, drifting=True, gone=0)
        self.assertEqual(t.tick(12 * MIN), "due")
        self.assertEqual(t.reason, "drifting")
        t.take_break(12 * MIN)
        self.assertEqual(t.focus_minutes, 20)

    def test_reading_without_typing_counts_only_with_the_camera(self):
        t = FocusTimer()
        t.activity(0)
        t.observe(9 * MIN, tired=False, drifting=False, gone=None)  # camera off: nothing known
        self.assertEqual(t.tick(11 * MIN), "idle")
        t = FocusTimer()
        t.activity(0)
        t.observe(9 * MIN, tired=False, drifting=False, gone=2)
        self.assertEqual(t.tick(11 * MIN), "focus")

    def test_five_minutes_without_a_face_is_a_break(self):
        t = FocusTimer()
        t.activity(0)
        t.observe(6 * MIN, tired=False, drifting=False, gone=focus_timer.GONE_BREAK)
        self.assertEqual(t.state, "idle")

    def test_focus_report_for_claude(self):
        events = [
            {"type": "attempt", "at": "2026-11-20T09:00:00+00:00"},
            {"type": "focus", "at": "2026-11-20T09:30:00+00:00", "minutes": 25, "answers": 10, "right": 8, "ended": "time", "block": 1, "camera": {"screen": 0.9, "perclos": 0.04, "yawns": 0}},
            {"type": "focus", "at": "2026-11-20T21:30:00+00:00", "minutes": 14, "answers": 6, "right": 2, "ended": "tired", "block": 2},
            {"type": "focus", "at": "not a date"},
        ]
        text = "\n".join(focus_timer.focus_report(events))
        self.assertIn("2 focus blocks over 1 days", text)
        self.assertIn("tired 1", text)
        self.assertIn("Camera check in 1 blocks", text)
        self.assertIn("8/10 right", text)
        self.assertEqual(focus_timer.focus_report([{"type": "attempt"}]), [])


class EfficiencyTests(unittest.TestCase):
    def test_each_mode_keeps_its_own_switches(self):
        s = Settings()
        efficiency.apply_profile(s, "max")
        self.assertEqual(efficiency.current_profile(s), "max")
        self.assertTrue(s.camera_focus and not s.camera_pulsed)
        efficiency.set_feature(s, "local_pdf", False)  # PDFs off in Max learning, once
        self.assertEqual(efficiency.current_profile(s), "max", "still the same mode, not a custom mix")
        self.assertEqual(efficiency.changed_in(s, "max"), ["local_pdf"])
        efficiency.apply_profile(s, "saver")
        self.assertFalse(s.local_ai or s.camera_focus or s.live_check)
        efficiency.apply_profile(s, "max")
        self.assertFalse(s.local_pdf, "Max learning remembers it")
        self.assertTrue(s.local_ai)
        efficiency.reset_profile(s, "max")
        self.assertTrue(s.local_pdf)
        self.assertEqual(efficiency.changed_in(s, "max"), [])

    def test_settings_from_before_modes_keep_their_switches(self):
        s = Settings()
        efficiency.apply_profile(s, "max")
        s.local_pdf, s.efficiency_mode = False, ""  # an old settings file: no mode yet, one switch off
        self.assertEqual(efficiency.current_profile(s), "max")
        self.assertFalse(s.local_pdf)
        self.assertEqual(efficiency.changed_in(s, "max"), ["local_pdf"])

    def test_energy_follows_the_switches(self):
        s = Settings()
        efficiency.apply_profile(s, "max")
        full = efficiency.energy(s)
        efficiency.apply_profile(s, "balanced")
        self.assertLess(efficiency.energy(s), full, "the camera in bursts costs less")
        efficiency.apply_profile(s, "saver")
        self.assertLess(efficiency.energy(s), 15)

    def test_auto_saver_switches_off_and_brings_back(self):
        s = Settings(saver_below=30)
        efficiency.apply_profile(s, "max")
        self.assertEqual(efficiency.auto_saver(s, 50, False), "")
        self.assertEqual(efficiency.auto_saver(s, 25, False), "on")
        self.assertFalse(s.local_ai)
        self.assertTrue(efficiency.saving(s))
        self.assertEqual(efficiency.auto_saver(s, 24, False), "", "once is enough")
        self.assertEqual(efficiency.auto_saver(s, 31, False), "", "not right at the limit")
        self.assertEqual(efficiency.auto_saver(s, 31, True), "off")
        self.assertTrue(s.local_ai and s.camera_focus)
        self.assertFalse(efficiency.saving(s))

    def test_the_saver_brings_back_the_mode_with_its_own_switches(self):
        s = Settings(saver_below=30)
        efficiency.apply_profile(s, "max")
        efficiency.set_feature(s, "local_pdf", False)
        efficiency.auto_saver(s, 20, False)
        self.assertEqual(efficiency.current_profile(s), "saver")
        efficiency.auto_saver(s, 80, True)
        self.assertEqual(efficiency.current_profile(s), "max")
        self.assertTrue(s.local_ai and s.camera_focus)
        self.assertFalse(s.local_pdf, "the mode's own change survives")

    def test_a_mode_picked_during_the_saver_wins(self):
        s = Settings(saver_below=30)
        efficiency.apply_profile(s, "max")
        efficiency.auto_saver(s, 20, False)
        efficiency.apply_profile(s, "balanced")
        self.assertFalse(efficiency.saving(s))
        self.assertEqual(efficiency.auto_saver(s, 80, True), "")
        self.assertEqual(efficiency.current_profile(s), "balanced")

    def test_no_battery_no_saver(self):
        s = Settings(saver_below=30)
        self.assertEqual(efficiency.auto_saver(s, None, None), "")

    def test_settings_keep_the_new_fields(self):
        s = Settings(camera_focus=True, saver_below=25, saver_restore={"local_ai": True})
        s.save()
        loaded = Settings.load()
        self.assertTrue(loaded.camera_focus)
        self.assertEqual(loaded.saver_below, 25)
        self.assertEqual(loaded.saver_restore, {"local_ai": True})




class PhoneAndAppTests(unittest.TestCase):
    def test_looking_down_at_paper_is_fine_for_long(self):
        meter = AttentionMeter()
        t = feed(meter, 0, 2, pitch=35, held="paper")
        t = feed(meter, t, 6 * MIN, pitch=35)
        self.assertEqual(meter.drift_reason(t), "")
        self.assertGreater(meter.summary(0)["down"], 0.9)

    def test_looking_down_with_nothing_seen_counts_as_away_after_a_while(self):
        meter = AttentionMeter()
        t = feed(meter, 0, 3 * MIN, pitch=35)
        self.assertEqual(meter.drift_reason(t), "", "three minutes are given the benefit of the doubt")
        t = feed(meter, t, 4 * MIN, pitch=35)
        self.assertEqual(meter.drift_reason(t), "away")

    def test_a_phone_in_hand_breaks_focus_quickly(self):
        meter = AttentionMeter()
        t = feed(meter, 0, 2 * MIN)
        t = feed(meter, t, 2, pitch=35, held="phone")
        t = feed(meter, t, 40, pitch=35)
        self.assertEqual(meter.drift_reason(t), "phone")
        self.assertIn("on the phone", describe(meter.summary(0)))

    def test_vision_labels_phone_beats_paper(self):
        from universe.services.camera_attention import held_from

        class Label:
            def __init__(self, name, confidence):
                self.name, self.c = name, confidence

            def identifier(self):
                return self.name

            def confidence(self):
                return self.c

        self.assertEqual(held_from([Label("phone", 0.6), Label("document", 0.5)]), "phone")
        self.assertEqual(held_from([Label("handwriting", 0.5), Label("phone", 0.1)]), "paper")
        self.assertEqual(held_from([Label("dog", 0.9)]), "")

    def test_app_kinds_and_the_students_own_lists(self):
        from universe.services import app_focus

        self.assertEqual(app_focus.kind("WhatsApp", False), "distracting")
        self.assertEqual(app_focus.kind("Preview", False), "learning")
        self.assertEqual(app_focus.kind("Safari", False), "other")
        self.assertEqual(app_focus.kind("Python", True), "learning", "UniVerse itself")
        self.assertEqual(app_focus.kind("Safari", False, learning=["safari"]), "learning")
        self.assertEqual(app_focus.kind("Mail", False, learning=["Mail"]), "learning", "their word wins")

    def test_distracting_apps_count_at_once_others_after_a_grace(self):
        from universe.services import app_focus

        meter = app_focus.AppMeter()
        t = 0
        for _ in range(12):
            meter.add(t, "UniVerse", "learning")
            t += 5
        for _ in range(14):
            meter.add(t, "WhatsApp", "distracting")
            t += 5
        self.assertEqual(meter.drift_app(t), "WhatsApp")
        meter = app_focus.AppMeter()
        for _ in range(20):
            meter.add(t, "Safari", "other")
            t += 5
        self.assertEqual(meter.drift_app(t), "", "a short look up is fine")
        for _ in range(30):
            meter.add(t, "Safari", "other")
            t += 5
        self.assertEqual(meter.drift_app(t), "Safari")
        self.assertIn("Safari", app_focus.describe(meter.summary(0)))

    def test_drift_reason_reaches_the_timer_and_the_report(self):
        t = FocusTimer()
        t.activity(0)
        t.observe(12 * MIN, tired=False, drifting=True, gone=0, why="WhatsApp")
        self.assertEqual(t.tick(12 * MIN), "due")
        self.assertEqual((t.reason, t.drift_why), ("drifting", "WhatsApp"))
        events = [{"type": "focus", "at": "2026-11-20T09:30:00+00:00", "minutes": 20, "ended": "drifting",
                   "apps": {"elsewhere": 0.3, "apps": [["WhatsApp", 4.0]]}, "camera": {"screen": 0.6, "phone_min": 2.5}}]
        text = "\n".join(focus_timer.focus_report(events))
        self.assertIn("WhatsApp 4 min", text)
        self.assertIn("Phone in hand", text)


class CameraPermissionTests(unittest.TestCase):
    def test_a_launcher_without_the_camera_reason_never_asks(self):
        """macOS ends an app that asks for the camera without NSCameraUsageDescription: an old launcher must not ask."""
        from unittest import mock

        from universe.services import camera_attention

        if camera_attention.objc is None:
            self.skipTest("macOS only")
        device = mock.MagicMock()
        device.authorizationStatusForMediaType_.return_value = camera_attention.NOT_ASKED
        with mock.patch.object(camera_attention, "can_ask", return_value=False), \
             mock.patch.object(camera_attention, "AVCaptureDevice", device):
            self.assertEqual(camera_attention.permission(), camera_attention.NO_REASON)
            answers = []
            camera_attention.ask_permission(answers.append)
            self.assertEqual(answers, [False])
            device.requestAccessForMediaType_completionHandler_.assert_not_called()
            self.assertEqual(camera_attention.Camera(lambda _s: None).start(), "denied")

    def test_outside_a_universe_launcher_asking_is_fine(self):
        from universe.services import camera_attention

        if camera_attention.objc is None:
            self.skipTest("macOS only")
        self.assertTrue(camera_attention.can_ask(), "from a terminal, the terminal app asks")


class FatigueNoFalseAlarmTests(unittest.TestCase):
    """The camera must not call a student tired who has just sat down."""

    def test_no_verdict_before_calibration_and_a_minute_at_the_screen(self):
        meter = AttentionMeter()
        t = feed(meter, 0, 40, eyes=0.05)  # squinting into a bright window from the first second
        self.assertIsNone(meter.perclos(t))
        self.assertFalse(meter.fatigued(t))
        self.assertEqual(meter.report(t)["state"], "calibrating")

    def test_blinks_never_count(self):
        meter = AttentionMeter()
        t = feed(meter, 0, 30)
        while t < 4 * MIN:  # a single closed look every two seconds: lots of quick blinks
            t = feed(meter, t, 1.6, eyes=0.3)
            t = feed(meter, t, 0.4, eyes=0.05)
        self.assertEqual(meter.perclos(t), 0.0)
        self.assertFalse(meter.fatigued(t))

    def test_lowered_lids_while_looking_down_are_not_tired(self):
        meter = AttentionMeter()
        t = feed(meter, 0, MIN)
        t = feed(meter, t, 4 * MIN, pitch=35, eyes=0.08)  # reading notes on the desk
        self.assertFalse(meter.fatigued(t))

    def test_report_names_the_reason(self):
        meter = AttentionMeter()
        t = feed(meter, 0, MIN)
        while t < 6 * MIN:
            t = feed(meter, t, 2, eyes=0.3)
            t = feed(meter, t, 1.2, eyes=0.05)
        report = meter.report(t)
        self.assertEqual(report["state"], "tired")
        self.assertEqual(report["tired_why"], "eyes")
        self.assertGreater(report["perclos"], report["limit"])



class WaitingForTheTutorTests(unittest.TestCase):
    """While the local AI writes its reply, the student waits: that is not drifting."""

    def test_looking_away_or_at_the_phone_while_the_tutor_writes_is_not_drifting(self):
        meter = AttentionMeter()
        t = feed(meter, 0, 2 * MIN)
        meter.set_waiting(True, t)
        t = feed(meter, t, 90, yaw=70)
        t = feed(meter, t, 30, pitch=35, held="phone")
        meter.set_waiting(False, t)
        t = feed(meter, t, 10, held="")  # the grace after the reply: putting the phone away
        self.assertEqual(meter.drift_reason(t), "")
        self.assertGreater(meter.summary(0)["waiting"], 0.3)

    def test_after_the_grace_the_phone_counts_again(self):
        meter = AttentionMeter()
        t = feed(meter, 0, 2 * MIN)
        meter.set_waiting(True, t)
        meter.set_waiting(False, t + 1)
        t = feed(meter, t + 1 + attention.WAIT_GRACE, 15, pitch=35, held="phone")
        self.assertEqual(meter.drift_reason(t), "phone")

    def test_a_few_seconds_of_phone_are_enough_now(self):
        meter = AttentionMeter()
        t = feed(meter, 0, MIN)
        t = feed(meter, t, 12, pitch=35, held="phone")
        self.assertEqual(meter.drift_reason(t), "phone")

    def test_other_apps_while_waiting_do_not_count(self):
        from universe.services.app_focus import AppMeter

        apps = AppMeter()
        for i in range(60):
            apps.add(i * 5.0, "Safari", "distracting", waiting=True)
        self.assertEqual(apps.drift_app(300.0), "")


if __name__ == "__main__":
    unittest.main()
