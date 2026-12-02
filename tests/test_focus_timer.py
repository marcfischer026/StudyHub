"""Tests for the break timer of the Tutor tab."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from universe.services import focus_timer  # noqa: E402
from universe.services.focus_timer import FocusTimer  # noqa: E402

MIN = 60


class FocusTimerTests(unittest.TestCase):
    def test_nothing_runs_until_the_student_writes(self):
        t = FocusTimer()
        self.assertEqual(t.tick(10_000), "idle")
        t.activity(0)
        self.assertEqual(t.state, "focus")
        self.assertEqual(t.left(0), 25 * MIN)

    def test_a_block_ends_in_a_break_and_every_fourth_is_long(self):
        t = FocusTimer()
        for block in range(4):
            start = block * 100 * MIN
            t.activity(start)
            for m in range(1, 26):  # keeps writing, so it never counts as away
                t.activity(start + m * MIN - 1)
            self.assertEqual(t.tick(start + 25 * MIN), "due")
            t.take_break(start + 25 * MIN)
            self.assertEqual(t.break_minutes, 20 if block == 3 else 5)
            self.assertEqual(t.tick(start + 25 * MIN + t.break_minutes * MIN), "back")

    def test_ten_quiet_minutes_count_as_a_break(self):
        t = FocusTimer()
        t.activity(0)
        self.assertEqual(t.tick(11 * MIN), "idle")
        t.activity(11 * MIN)
        self.assertEqual(t.left(11 * MIN), 25 * MIN)

    def test_worse_answers_bring_the_break_early_and_shorten_the_blocks(self):
        t = FocusTimer()
        t.activity(0)
        for right in (True, False, False, False):
            t.answer(right)
        t.activity(9 * MIN)
        self.assertEqual(t.tick(9 * MIN), "focus", "never before ten minutes")
        t.activity(12 * MIN)
        self.assertEqual(t.tick(12 * MIN), "due")
        self.assertEqual(t.reason, "tired")
        t.take_break(12 * MIN)
        self.assertEqual(t.focus_minutes, 20)

    def test_going_on_and_staying_right_lengthens_the_blocks(self):
        t = FocusTimer()
        t.activity(0)
        for m in range(1, 30):
            t.activity(m * MIN - 1)
            t.answer(True)
            if t.tick(m * MIN) == "due":
                t.snooze(m * MIN)
        self.assertEqual(t.tick(30 * MIN), "due")
        t.take_break(30 * MIN)
        self.assertEqual(t.focus_minutes, 30)

    def test_lengths_stay_within_bounds(self):
        t = FocusTimer(focus_minutes=focus_timer.FOCUS_MIN, reason="tired", state="due")
        t.take_break(0)
        self.assertEqual(t.focus_minutes, focus_timer.FOCUS_MIN)

    def test_writing_during_a_break_ends_it(self):
        t = FocusTimer()
        t.activity(0)
        t.take_break(MIN)
        t.activity(2 * MIN)
        self.assertEqual(t.state, "focus")


class SmartPlanTests(unittest.TestCase):
    """The plan the Tutor tab shows follows the attention signs."""

    def test_without_signs_the_plan_is_the_learned_block(self):
        t = FocusTimer()
        t.activity(0)
        plan = t.plan(3 * MIN)
        self.assertEqual((plan["in"], plan["minutes"], plan["why"], plan["early"]), (22 * MIN, 5, "time", False))

    def test_tired_eyes_move_the_break_to_the_tick_and_make_it_longer(self):
        t = FocusTimer()
        t.activity(0)
        t.observe(4 * MIN, tired=True, drifting=False, gone=0)
        plan = t.plan(4 * MIN)
        self.assertEqual((plan["in"], plan["minutes"], plan["why"], plan["early"]), (6 * MIN, focus_timer.TIRED_BREAK, "tired", True))
        t.activity(10 * MIN)
        t.observe(10 * MIN, tired=True, drifting=False, gone=0)
        self.assertEqual(t.tick(10 * MIN), "due")
        t.take_break(10 * MIN)
        self.assertEqual((t.break_minutes, t.break_why), (focus_timer.TIRED_BREAK, "tired"))
        self.assertEqual(t.break_tip(), focus_timer.TIPS[3])

    def test_drifting_brings_the_break_early_but_keeps_it_short(self):
        t = FocusTimer()
        t.activity(0)
        t.observe(2 * MIN, tired=False, drifting=True, gone=0, why="phone")
        plan = t.plan(2 * MIN)
        self.assertEqual((plan["in"], plan["minutes"], plan["why"]), (8 * MIN, 5, "drifting"))
        t.take_break(2 * MIN)
        self.assertEqual(t.break_tip(), focus_timer.TIPS[2], "phone away")

    def test_signs_gone_the_plan_goes_back_to_normal(self):
        t = FocusTimer()
        t.activity(0)
        t.observe(2 * MIN, tired=True, drifting=False, gone=0)
        t.observe(3 * MIN, tired=False, drifting=False, gone=0)
        self.assertFalse(t.plan(3 * MIN)["early"])
        self.assertEqual(t.plan(3 * MIN)["minutes"], 5)

    def test_after_snoozing_the_plan_keeps_the_promised_time(self):
        t = FocusTimer()
        t.activity(0)
        for m in range(1, 26):
            t.activity(m * MIN - 1)
        t.tick(25 * MIN)
        t.snooze(25 * MIN)
        t.observe(26 * MIN, tired=True, drifting=False, gone=0)
        plan = t.plan(26 * MIN)
        self.assertFalse(plan["early"])
        self.assertEqual(plan["in"], 4 * MIN)

    def test_the_fourth_break_stays_long_even_when_tired(self):
        t = FocusTimer(blocks=3)
        t.activity(0)
        t.observe(MIN, tired=True, drifting=False, gone=0)
        self.assertEqual(t.next_break(), focus_timer.LONG_BREAK)


if __name__ == "__main__":
    unittest.main()
