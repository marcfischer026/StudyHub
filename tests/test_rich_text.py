"""Tests for formulas and graphs in AI replies."""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("UNIVERSE_DATA_DIR", __import__("tempfile").mkdtemp())

import universe  # noqa: E402,F401
from universe.ui.main_window import MainWindow  # noqa: E402,F401  (before PySide6: lancedb fails to import after it on Python 3.15)

import numpy as np  # noqa: E402
from PySide6.QtGui import QColor  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from universe.ui import rich_text  # noqa: E402
from universe.ui.guide_panel import markdown_html  # noqa: E402

app = QApplication.instance() or QApplication([])


class FormulaTests(unittest.TestCase):
    def test_symbols_powers_and_fractions(self):
        self.assertEqual(rich_text.latex_html(r"\alpha \leq \beta"), "α ≤ β")
        self.assertIn("<sup>2</sup>", rich_text.latex_html("x^2"))
        self.assertIn("<sub><i>i</i>\u2009=\u20091</sub>", rich_text.latex_html(r"\sum_{i=1}^n"))
        self.assertIn("<sup><i>a</i></sup>⁄<sub><i>b</i></sub>", rich_text.latex_html(r"\frac{a}{b}"))
        self.assertIn("(−<i>b</i>", rich_text.latex_html(r"\frac{-b + c}{2a}"))
        self.assertIn("/(2<i>a</i>)", rich_text.latex_html(r"\frac{-b + c}{2a}"))
        self.assertEqual(rich_text.latex_html(r"\mathbb{R}"), "ℝ")

    def test_broken_latex_stays_readable(self):
        self.assertEqual(rich_text.latex_html(r"\frac{1}{"), r"<code>\frac{1}{</code>")

    def test_money_and_code_are_not_formulas(self):
        html_text, plots = rich_text.reply_html("Das kostet 5 $ und 10 $. Code: `a$b$c`", markdown_html)
        self.assertIn("5 $ und 10 $", html_text)
        self.assertIn("a$b$c", html_text)
        self.assertEqual(plots, [])

    def test_a_displayed_formula_is_centred(self):
        html_text, _ = rich_text.reply_html("Formel:\n\n$$E = mc^2$$\n\nfertig", markdown_html)
        self.assertIn("align='center'", html_text)
        self.assertIn("<sup>2</sup>", html_text)


class PlotTests(unittest.TestCase):
    def test_curves_range_points_and_title(self):
        plot = rich_text.parse_plot("title: Parabel\ny = x^2 - 2x\nf(x) = 3sin(x)\nx = -3..5\npoints: (1, -1) (2,0)")
        self.assertEqual(plot.x_range, (-3.0, 5.0))
        self.assertEqual(len(plot.curves), 2)
        self.assertEqual(plot.points, [(1.0, -1.0), (2.0, 0.0)])
        self.assertEqual(plot.title, "Parabel")
        np.testing.assert_allclose(plot.curves[0][1](np.array([0.0, 2.0, 3.0])), [0.0, 0.0, 3.0])

    def test_only_arithmetic_is_evaluated(self):
        for bad in ["__import__('os').system('ls')", "x.__class__", "open('f')", "(lambda: 1)()", "'text'"]:
            with self.assertRaises(ValueError, msg=bad):
                rich_text.compile_expression(bad)
        self.assertIsNone(rich_text.parse_plot("y = __import__('os')"))

    def test_poles_do_not_break_the_picture(self):
        plot = rich_text.parse_plot("y = 1/x\ny = tan(x)")
        image = rich_text.plot_image(plot, QColor("#222"))
        self.assertFalse(image.isNull())

    def test_a_block_that_draws_nothing_stays_as_code(self):
        html_text, plots = rich_text.reply_html("```plot\nkeine Kurve\n```", markdown_html)
        self.assertEqual(plots, [])
        self.assertIn("keine Kurve", html_text)


if __name__ == "__main__":
    unittest.main()
