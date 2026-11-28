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


if __name__ == "__main__":
    unittest.main()
