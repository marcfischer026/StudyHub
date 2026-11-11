"""Tests for the slide viewer: selecting and copying text, highlighting it into the PDF."""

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

import pymupdf  # noqa: E402
from PySide6.QtCore import QPointF  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

import universe  # noqa: E402,F401
from universe.ui.pdf_viewer import PdfViewer  # noqa: E402

app = QApplication.instance() or QApplication([])


def make_pdf(folder: Path, rotation: int = 0) -> Path:
    doc = pymupdf.open()
    page = doc.new_page(width=600, height=400)
    page.insert_text((50, 100), "Entropy measures disorder")
    page.insert_text((50, 130), "Second line here")
    page.set_rotation(rotation)
    path = folder / "lecture.pdf"
    doc.save(path)
    return path


class PdfViewerTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())

    def open_viewer(self, rotation: int = 0) -> PdfViewer:
        self.path = make_pdf(self.folder, rotation)
        viewer = PdfViewer()
        viewer.resize(700, 600)
        viewer.open_file(self.path)
        viewer._set_zoom(1.0)
        return viewer

    def widget_pos(self, viewer: PdfViewer, x: float, y: float) -> QPointF:
        """Unrotated PDF point -> widget position at the viewer's zoom."""
        p = pymupdf.Point(x, y) * viewer.doc[0].rotation_matrix * viewer.zoom
        return QPointF(p.x, p.y)

    def drag(self, viewer: PdfViewer, start: tuple, end: tuple) -> None:
        viewer._begin_drag(0, self.widget_pos(viewer, *start))
        viewer._continue_drag(0, self.widget_pos(viewer, *end))
        viewer._end_drag(0)

    def test_drag_selects_text_across_lines(self):
        viewer = self.open_viewer()
        self.drag(viewer, (60, 95), (80, 125))
        self.assertEqual(viewer.selected_text(), "Entropy measures disorder\nSecond")
        viewer.copy_selection()
        self.assertEqual(QApplication.clipboard().text(), "Entropy measures disorder\nSecond")

    def test_area_drag_selects_words_inside(self):
        viewer = self.open_viewer()
        self.drag(viewer, (40, 115), (300, 140))
        self.assertEqual(viewer.selected_text(), "Second line here")

    def test_highlight_is_saved_into_the_pdf(self):
        viewer = self.open_viewer()
        viewer.highlighter.setChecked(True)
        self.drag(viewer, (60, 95), (200, 95))
        with pymupdf.open(self.path) as doc:
            types = [a.type[0] for a in doc[0].annots()]
        self.assertEqual(types, [pymupdf.PDF_ANNOT_HIGHLIGHT])
        self.assertEqual(viewer.selected_text(), "")  # the selection becomes the mark

        point = pymupdf.Point(70, 95)
        viewer._remove_highlight(0, point)
        with pymupdf.open(self.path) as doc:
            self.assertEqual(len(list(doc[0].annots())), 0)

    def test_highlighting_an_area_without_text(self):
        viewer = self.open_viewer()
        viewer.highlighter.setChecked(True)
        self.drag(viewer, (300, 200), (450, 300))
        with pymupdf.open(self.path) as doc:
            self.assertEqual(len(list(doc[0].annots())), 1)

    def test_snip_clips_an_area_even_when_starting_on_text(self):
        viewer = self.open_viewer()
        clipped = []
        viewer.figureClipped.connect(clipped.append)
        viewer.snipper.setChecked(True)
        self.drag(viewer, (60, 95), (300, 140))  # starts on "Entropy": still a box, not a text selection
        self.assertEqual(len(clipped), 1)
        figure = clipped[0]
        self.assertTrue(figure["png"].startswith(b"\x89PNG"))
        self.assertEqual((figure["pdf"], figure["page"]), ("lecture.pdf", 1))
        self.assertIn("Second line here", figure["text"])
        with pymupdf.open(self.path) as doc:
            self.assertEqual(len(list(doc[0].annots())), 0)  # snipping leaves the PDF alone

    def test_unmark_by_click_and_by_box(self):
        viewer = self.open_viewer()
        viewer.highlighter.setChecked(True)
        self.drag(viewer, (60, 95), (200, 95))  # mark line 1
        self.drag(viewer, (60, 125), (150, 125))  # mark line 2
        self.drag(viewer, (300, 200), (450, 300))  # mark an empty area
        viewer.eraser.setChecked(True)
        self.assertFalse(viewer.highlighter.isChecked())  # one tool at a time
        self.drag(viewer, (70, 95), (70, 95))  # click on the first mark
        with pymupdf.open(self.path) as doc:
            self.assertEqual(len(list(doc[0].annots())), 2)
        self.drag(viewer, (40, 110), (460, 320))  # box over the rest
        with pymupdf.open(self.path) as doc:
            self.assertEqual(len(list(doc[0].annots())), 0)

    def test_selection_on_rotated_page(self):
        viewer = self.open_viewer(rotation=90)
        self.drag(viewer, (60, 95), (200, 95))
        self.assertEqual(viewer.selected_text(), "Entropy measures disorder")


class LastPageTests(unittest.TestCase):
    """Each PDF opens on the page it was left on."""

    def make(self, name: str, pages: int) -> Path:
        doc = pymupdf.open()
        for n in range(pages):
            doc.new_page(width=600, height=400).insert_text((50, 100), f"Page {n + 1}")
        path = Path(self.folder) / name
        doc.save(path)
        return path

    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self.slides, self.exam = self.make("slides.pdf", 8), self.make("exam.pdf", 3)
        self.viewer = PdfViewer()
        self.viewer.resize(700, 600)

    def open(self, path: Path) -> None:
        self.viewer.open_file(path)
        QApplication.processEvents()  # the jump to the page runs once the pages are laid out

    def test_switching_away_and_back_lands_on_the_same_page(self):
        self.open(self.slides)
        self.viewer.go_to_page(6)
        self.open(self.exam)
        self.assertEqual(self.viewer.page.value(), 1)
        self.viewer.go_to_page(2)
        self.open(self.slides)
        self.assertEqual(self.viewer.page.value(), 6)
        self.open(self.exam)
        self.assertEqual(self.viewer.page.value(), 2)

    def test_position_survives_a_restart(self):
        self.open(self.slides)
        self.viewer.go_to_page(5)
        saved = self.viewer.saved_positions()
        again = PdfViewer()
        again.resize(700, 600)
        again.positions = saved
        again.open_file(self.slides)
        QApplication.processEvents()
        self.assertEqual(again.page.value(), 5)

    def test_shorter_file_under_the_same_name_opens_on_its_last_page(self):
        self.viewer.positions = {str(self.exam): 40}
        self.open(self.exam)
        self.assertEqual(self.viewer.page.value(), 3)

    def test_turning_back_to_the_start_is_remembered_too(self):
        self.open(self.slides)
        self.viewer.go_to_page(6)
        self.open(self.exam)
        self.open(self.slides)
        self.viewer.go_to_page(1)
        self.open(self.exam)
        self.open(self.slides)
        self.assertEqual(self.viewer.page.value(), 1)


def make_form(folder: Path) -> Path:
    doc = pymupdf.open()
    page = doc.new_page(width=600, height=400)
    name = pymupdf.Widget()
    name.field_type, name.field_name, name.rect = pymupdf.PDF_WIDGET_TYPE_TEXT, "Name", pymupdf.Rect(50, 50, 250, 70)
    page.add_widget(name)
    box = pymupdf.Widget()
    box.field_type, box.field_name, box.rect = pymupdf.PDF_WIDGET_TYPE_CHECKBOX, "Done", pymupdf.Rect(50, 90, 64, 104)
    page.add_widget(box)
    path = folder / "form.pdf"
    doc.save(path)
    return path


class WritingTests(unittest.TestCase):
    """The text tool and form fields: what is written lands in the PDF and in the export's marks."""

    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        self.viewer = PdfViewer()
        self.viewer.resize(700, 600)

    def open(self, path: Path) -> None:
        self.viewer.open_file(path)
        self.viewer._set_zoom(1.0)

    def type_and_close(self, text: str) -> None:
        editor = self.viewer._editor
        self.assertIsNotNone(editor)
        editor.setPlainText(text)
        editor.finish()

    def saved(self, path: Path):
        from universe.services import pdf_tools

        return [m for m in pdf_tools.page_marks(path).get(1, ()) if m.kind == "written"]

    def test_text_tool_writes_a_text_box_into_the_pdf(self):
        path = make_pdf(self.folder)
        self.open(path)
        self.viewer.writer.setChecked(True)
        self.viewer._begin_drag(0, QPointF(300, 250))
        self.type_and_close("Lösung: x = 4\nweil 2x = 8")
        self.assertEqual([m.text for m in self.saved(path)], ["Lösung: x = 4\nweil 2x = 8"])
        with pymupdf.open(path) as doc:
            page = doc[0]  # kept: an annot is only valid while its page lives
            annot = next(page.annots())
            self.assertGreaterEqual(annot.rect.width, pymupdf.get_text_length("weil 2x = 8", "helv", 11))

    def test_clicking_written_text_edits_it_and_unmark_removes_it(self):
        path = make_pdf(self.folder)
        self.open(path)
        self.viewer.writer.setChecked(True)
        self.viewer._begin_drag(0, QPointF(300, 250))
        self.type_and_close("first")
        self.viewer._begin_drag(0, QPointF(305, 247))
        self.assertEqual(self.viewer._editor.toPlainText(), "first")
        self.type_and_close("second")
        self.assertEqual([m.text for m in self.saved(path)], ["second"])
        self.viewer.eraser.setChecked(True)
        self.viewer._begin_drag(0, QPointF(305, 247))
        self.viewer._end_drag(0)
        self.assertEqual(self.saved(path), [])

    def test_escape_keeps_the_page_as_it_was(self):
        path = make_pdf(self.folder)
        self.open(path)
        self.viewer.write_at(0, pymupdf.Point(300, 250))
        self.viewer._editor.setPlainText("not this")
        self.viewer._editor.finish(save=False)
        self.assertEqual(self.saved(path), [])

    def test_form_fields_fill_in_with_a_click_without_a_tool(self):
        path = make_form(self.folder)
        self.open(path)
        self.viewer._begin_drag(0, QPointF(100, 60))
        self.type_and_close("Müller")
        self.viewer._begin_drag(0, QPointF(57, 97))  # the checkbox
        with pymupdf.open(path) as doc:
            values = {w.field_name: w.field_value for w in doc[0].widgets()}
        self.assertEqual(values["Name"], "Müller")
        self.assertNotEqual(values["Done"], "Off")
        self.assertEqual(sorted(m.text for m in self.saved(path)), ["Done: ☑", "Name: Müller"])
        self.viewer._begin_drag(0, QPointF(57, 97))  # and off again
        self.assertEqual([m.text for m in self.saved(path)], ["Name: Müller"])

    def written_annot(self, path: Path):
        from universe.ui.pdf_viewer import font_size_of

        with pymupdf.open(path) as doc:
            page = doc[0]
            annot = next(page.annots())
            return font_size_of(doc, annot), pymupdf.Rect(annot.rect)

    def test_font_size_steps_up_and_down_and_is_kept(self):
        path = make_pdf(self.folder)
        self.open(path)
        self.viewer.write_at(0, pymupdf.Point(300, 250))
        editor = self.viewer._editor
        editor.step_size(1)
        editor.step_size(1)
        self.assertEqual(editor.bar.label.text(), "14 pt")
        self.type_and_close("big")
        self.assertEqual(self.written_annot(path)[0], 14)
        self.viewer.write_at(0, pymupdf.Point(300, 120))  # the next text starts at the last size
        self.assertEqual(self.viewer._editor.size_pt, 14)
        self.viewer._editor.finish(save=False)
        self.viewer.write_at(0, pymupdf.Point(305, 245))  # reopening shows the size it was written in
        editor = self.viewer._editor
        self.assertEqual(editor.toPlainText(), "big")
        self.assertEqual(editor.size_pt, 14)
        editor.step_size(-1)
        editor.finish()
        self.assertEqual(self.written_annot(path)[0], 12)

    def test_a_box_sized_by_hand_wraps_its_text_and_keeps_its_size(self):
        from PySide6.QtCore import QSizeF

        path = make_pdf(self.folder)
        self.open(path)
        self.viewer.write_at(0, pymupdf.Point(50, 250))
        editor = self.viewer._editor
        editor.setPlainText("a rather long answer that will not fit on one line of a narrow box")
        editor.set_box(QSizeF(120, 30))
        self.assertTrue(editor.bar.fit.isVisible() or not editor.bar.isVisible())
        self.assertGreater(editor.height(), 30)  # grown to the wrapped lines
        editor.finish()
        size, rect = self.written_annot(path)
        self.assertAlmostEqual(rect.width, 120, delta=0.5)
        self.assertGreater(rect.height, 3 * 11)
        self.assertEqual([m.text for m in self.saved(path)], ["a rather long answer that will not fit on one line of a narrow box"])
        self.viewer.write_at(0, pymupdf.Point(rect.x0 + 5, rect.y0 + 5))
        self.assertIsNotNone(self.viewer._editor.box)  # still sized by hand
        self.viewer._editor.set_box(None)  # "Fit": one line again
        self.viewer._editor.finish()
        self.assertGreater(self.written_annot(path)[1].width, 200)

    def test_wrapped_lines(self):
        from universe.ui.pdf_viewer import wrapped_lines

        self.assertEqual(wrapped_lines("one", 200), 1)
        self.assertEqual(wrapped_lines("one\ntwo", 200), 2)
        self.assertGreater(wrapped_lines("word " * 40, 100), 5)

    def test_form_field_font_size(self):
        path = make_form(self.folder)
        self.open(path)
        self.viewer._begin_drag(0, QPointF(100, 60))
        editor = self.viewer._editor
        self.assertIsNone(editor.grip)  # a field keeps its own size
        editor.step_size(1)
        new = editor.size_pt
        self.type_and_close("Müller")
        with pymupdf.open(path) as doc:
            page = doc[0]
            field = next(w for w in page.widgets() if w.field_name == "Name")
            self.assertEqual((field.field_value, field.text_fontsize), ("Müller", new))

    def test_export_says_what_was_written(self):
        from universe.services import claude_export, pdf_tools

        line = claude_export._mark_line(pdf_tools.Mark("x = 4", kind="written"), "page")
        self.assertEqual(line, '✎ wrote on this page: "x = 4"')
        self.assertEqual(pdf_tools.highlights(make_form(self.folder)), {})


if __name__ == "__main__":
    unittest.main()
