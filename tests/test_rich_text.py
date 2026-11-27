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

from universe.ui import diagrams, formulas, rich_text  # noqa: E402
from universe.ui.guide_panel import markdown_html  # noqa: E402

app = QApplication.instance() or QApplication([])


class FormulaTests(unittest.TestCase):
    def test_symbols_powers_and_fractions(self):
        self.assertEqual(rich_text.latex_html(r"\alpha \leq \beta"), "α\u2009≤\u2009β")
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


class TypesetTests(unittest.TestCase):
    def test_a_fraction_is_typeset_as_a_picture(self):
        formula = formulas.typeset(r"\frac{-b \pm \sqrt{b^2-4ac}}{2a}", 14)
        self.assertIsNotNone(formula)
        self.assertGreater(formula.height, 25)  # stacked: taller than a line of text
        self.assertFalse(formula.image(QColor("#000")).isNull())

    def test_what_mathtext_cannot_set_falls_back(self):
        self.assertIsNone(formulas.typeset(r"\begin{cases} a \\ b \end{cases}", 14))
        browser = rich_text.RichBrowser()
        page = browser.reply_html("Fall: $\\begin{cases} a \\\\ b \\end{cases}$ und $x^2$", markdown_html)
        self.assertIn("math:", page)
        self.assertIn("<i>a</i>", page)  # the Unicode fallback still shows what it says

    def test_labels_get_readable_formulas_only_when_there_are_some(self):
        self.assertIsNone(rich_text.formula_label_html("Was kostet 5 $?"))
        self.assertEqual(rich_text.formula_label_html("Löse <x> $x^2 = 4$"), "Löse &lt;x&gt; <i>x</i><sup>2</sup>\u2009=\u20094")


SAMPLES = {
    "flow": ("diagram", "type: flow\nBeleg -> Grundbuch -> Hauptbuch\nGrundbuch -->|Abschluss| Bilanz"),
    "cycle": ("diagram", "type: cycle\nPlan -> Do -> Check -> Act"),
    "mindmap": ("mindmap", "Bilanz\n- Aktiva: Anlagevermögen, Umlaufvermögen\n- Passiva\n  - Eigenkapital"),
    "tree": ("diagram", "type: tree\n- Formen\n  - GmbH\n  - AG"),
    "compare": ("diagram", "type: compare\n| | Aktiva | Passiva |\n|---|---|---|\n| Seite | links | rechts |"),
    "timeline": ("diagram", "type: timeline\n1494: Pacioli\n1897: HGB"),
    "bars": ("diagram", "type: bars\nEigenkapital: 40\nFremdkapital: 60,5"),
    "pie": ("mermaid", 'pie title Anteile\n "A" : 42\n "B" : 58'),
}


class DiagramTests(unittest.TestCase):
    def test_every_kind_parses_and_paints(self):
        for kind, (name, text) in SAMPLES.items():
            diagram = diagrams.parse(text, name)
            self.assertIsNotNone(diagram, kind)
            self.assertEqual(diagram.kind, kind)
            for width in (300, 640):
                image = diagrams.paint(diagram, width, QColor("#111"), QColor("#fff"))
                self.assertFalse(image.isNull(), kind)
                self.assertLessEqual(image.width() / image.devicePixelRatio(), width + 1, kind)

    def test_flow_edges_and_labels(self):
        diagram = diagrams.parse(SAMPLES["flow"][1])
        self.assertEqual(diagram.nodes, ["Beleg", "Grundbuch", "Hauptbuch", "Bilanz"])
        self.assertIn((1, 3, "Abschluss"), diagram.edges)

    def test_mermaid_flowchart_with_shapes_labels_and_a_loop(self):
        text = "graph TD\n A[Problem] --> B{Ursache bekannt?}\n B -->|ja| C(Maßnahme)\n B -- nein --> D[Analyse]\n D --> B"
        diagram = diagrams.parse(text, "mermaid")
        self.assertEqual(diagram.nodes, ["Problem", "Ursache bekannt?", "Maßnahme", "Analyse"])
        self.assertEqual(diagram.edges, [(0, 1, ""), (1, 2, "ja"), (1, 3, "nein"), (3, 1, "")])
        layer, back = diagrams._layers(diagram)
        self.assertEqual(back, {3})
        self.assertFalse(diagrams.paint(diagram, 500, QColor("#111"), QColor("#fff")).isNull())

    def test_a_branch_with_a_colon_splits_into_leaves(self):
        root = diagrams.parse(SAMPLES["mindmap"][1], "mindmap").root
        self.assertEqual(root.label, "Bilanz")
        self.assertEqual([c.label for c in root.children], ["Aktiva", "Passiva"])
        self.assertEqual([c.label for c in root.children[0].children], ["Anlagevermögen", "Umlaufvermögen"])

    def test_the_kind_is_guessed_without_a_type_line(self):
        self.assertEqual(diagrams.parse("A -> B -> C").kind, "flow")
        self.assertEqual(diagrams.parse("| X | Y |\n| a | b |").kind, "compare")
        self.assertEqual(diagrams.parse("Miete: 500\nEssen: 300").kind, "bars")

    def test_what_cannot_be_drawn_stays_code(self):
        self.assertIsNone(diagrams.parse("sequenceDiagram\n A->>B: hi", "mermaid"))
        page, visuals = rich_text.reply_html("```mermaid\nsequenceDiagram\n A->>B: hi\n```", markdown_html)
        self.assertEqual(visuals, [])
        self.assertIn("sequenceDiagram", page)

    def test_a_diagram_without_its_fence_is_still_drawn(self):
        reply = ("Hier eine Übersicht:\n- type: compare\n  | | Operativ | Analytisch |\n  |---|---|---|\n"
                 "  | Fokus | Handeln | Auswerten |\n\n**Nächster Schritt:** weiter")
        page, visuals = rich_text.reply_html(reply, markdown_html)
        self.assertEqual([v.kind for v in visuals], ["compare"])
        self.assertNotIn("type: compare", page)
        self.assertIn("Nächster Schritt", page)
        page, visuals = rich_text.reply_html("```text\ntype: flow\nA -> B\n```", markdown_html)
        self.assertEqual(visuals, [])

    def test_the_browser_shows_a_diagram_as_a_picture(self):
        browser = rich_text.RichBrowser()
        browser.resize(500, 400)
        page = browser.reply_html("Ablauf:\n\n```diagram\ntype: flow\nA -> B -> C\n```\n\nfertig", markdown_html)
        self.assertIn("diagram:", page)
        browser.setHtml(page)
        url = page.split("src='")[1].split("'")[0]
        self.assertFalse(browser.loadResource(2, __import__("PySide6.QtCore", fromlist=["QUrl"]).QUrl(url)).isNull())


if __name__ == "__main__":
    unittest.main()
