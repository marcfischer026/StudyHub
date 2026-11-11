"""Typing in the note editor: Markdown shortcuts, lists, checkboxes and find."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("UNIVERSE_DATA_DIR", tempfile.mkdtemp())
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtCore import QPoint, Qt  # noqa: E402
from PySide6.QtGui import QTextBlockFormat, QTextCharFormat, QTextCursor  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

import universe  # noqa: E402,F401
from universe.services import claude_export, slide_links, subject_model  # noqa: E402
from universe.storage import Workspace  # noqa: E402
from universe.ui.note_editor import HEADING_SIZE, LINE_CHARS, MARKER, NoteEditor, anchor_of  # noqa: E402

app = QApplication.instance() or QApplication([])


def make_pdf(path: Path) -> None:
    import pymupdf

    doc = pymupdf.open()
    for _ in range(12):
        doc.new_page()
    doc.save(path)


class NoteEditorTypingTests(unittest.TestCase):
    def setUp(self):
        self.notes = NoteEditor(time_source=lambda: None)
        self.notes.setEnabled(True)
        self.notes.resize(600, 400)
        self.notes.show()
        self.edit = self.notes.edit
        self.edit.setFocus()

    def type(self, text: str) -> None:
        QTest.keyClicks(self.edit, text)

    def key(self, key, modifier=Qt.KeyboardModifier.NoModifier) -> None:
        QTest.keyClick(self.edit, key, modifier)

    def markdown(self) -> str:
        return self.edit.toMarkdown().strip()

    def test_heading_shortcut_and_normal_text_after_enter(self):
        self.type("## Kapitalwert")
        self.key(Qt.Key.Key_Return)
        self.type("Text danach")
        self.assertEqual(self.markdown(), "## Kapitalwert\n\nText danach")

    def test_heading_button_on_empty_line_then_enter(self):
        self.notes._heading(2)
        self.type("Titel")
        self.key(Qt.Key.Key_Return)
        self.type("normal")
        self.assertEqual(self.markdown(), "## Titel\n\nnormal")

    def test_bullets_nest_with_tab_and_end_on_empty_item(self):
        self.type("- eins")
        self.key(Qt.Key.Key_Return)
        self.key(Qt.Key.Key_Tab)
        self.type("unterpunkt")
        self.key(Qt.Key.Key_Return)
        self.key(Qt.Key.Key_Backtab)
        self.type("zwei")
        self.key(Qt.Key.Key_Return)
        self.key(Qt.Key.Key_Return)  # empty item: leave the list
        self.type("danach")
        self.assertEqual(self.markdown(), "- eins\n  * unterpunkt\n- zwei\n\ndanach")  # Qt writes level 2 as *

    def test_numbered_list_keeps_counting_after_nesting(self):
        self.type("1. erstens")
        self.key(Qt.Key.Key_Return)
        self.key(Qt.Key.Key_Tab)
        self.type("detail")
        self.key(Qt.Key.Key_Return)
        self.key(Qt.Key.Key_Backtab)
        self.type("zweitens")
        lines = self.markdown().splitlines()
        self.assertTrue(lines[0].startswith("1.") and lines[0].endswith("erstens"))
        self.assertTrue(lines[2].startswith("2.") and lines[2].endswith("zweitens"))

    def test_checkbox_typed_and_ticked_by_click(self):
        self.type("[ ] Formel lernen")
        self.key(Qt.Key.Key_Return)
        self.type("[x] erledigt")
        self.assertEqual(self.markdown(), "- [ ] Formel lernen\n- [x] erledigt")
        first = self.edit.document().begin()
        left = self.edit.cursorRect(QTextCursor(first)).left()  # where the text starts; the box is left of it
        y = self.edit.document().documentLayout().blockBoundingRect(first).center().y()
        QTest.mouseClick(self.edit.viewport(), Qt.MouseButton.LeftButton, pos=QPoint(max(2, left - 10), int(y)))
        self.assertEqual(first.blockFormat().marker(), QTextBlockFormat.MarkerType.Checked)

    def test_enter_after_ticked_item_gives_empty_box(self):
        self.type("[x] fertig")
        self.key(Qt.Key.Key_Return)
        self.type("neu")
        self.assertEqual(self.markdown(), "- [x] fertig\n- [ ] neu")

    def test_bold_and_italic_while_typing(self):
        self.type("Das ist **wichtig** und *neu* hier")
        self.assertEqual(self.markdown(), "Das ist **wichtig** und *neu* hier")
        self.assertEqual(self.edit.toPlainText(), "Das ist wichtig und neu hier")

    def test_stars_in_math_stay_text(self):
        self.type("a * b * c")
        self.assertEqual(self.edit.toPlainText(), "a * b * c")

    def test_dash_inside_a_list_item_is_text(self):
        self.type("- Punkt - mit Strich")
        self.assertEqual(self.markdown(), "- Punkt - mit Strich")

    def test_backspace_at_start_removes_the_bullet_first(self):
        self.type("- eins")
        self.key(Qt.Key.Key_Home)
        self.key(Qt.Key.Key_Backspace)
        self.assertEqual(self.markdown(), "eins")

    def test_toolbar_shows_the_format_at_the_cursor(self):
        lit = lambda: {k for k, action in self.notes.format_actions.items() if action.isChecked()}  # noqa: E731
        self.assertEqual(lit(), set())
        self.notes.format_actions["bold"].trigger()
        self.assertEqual(lit(), {"bold"})
        self.type("fett")
        self.notes.format_actions["bold"].trigger()
        self.assertEqual(lit(), set())
        self.type(" normal")
        self.key(Qt.Key.Key_Home)
        self.key(Qt.Key.Key_Right)
        self.assertEqual(lit(), {"bold"})  # moving the cursor back into bold text
        self.key(Qt.Key.Key_End)
        self.assertEqual(lit(), set())
        self.key(Qt.Key.Key_Return)
        self.type("## Titel")
        self.assertIn("h2", lit())
        self.key(Qt.Key.Key_Return)
        self.assertEqual(lit(), set())
        self.type("[ ] box")
        self.assertEqual(lit(), {"checkbox"})

    def test_clicking_a_lit_button_again_turns_it_off(self):
        self.notes.format_actions["numbered"].trigger()
        self.assertTrue(self.notes.format_actions["numbered"].isChecked())
        self.notes.format_actions["numbered"].trigger()
        self.assertFalse(self.notes.format_actions["numbered"].isChecked())
        self.assertIsNone(self.edit.textCursor().currentList())

    def test_find_counts_and_cycles(self):
        self.type("NPV hier, NPV da, npv dort")
        self.notes._show_find()
        QTest.keyClicks(self.notes.find_field, "npv")
        self.assertEqual(self.notes.find_count.text().split("/")[1], "3")
        start = self.edit.textCursor().selectionStart()
        self.notes._find(1)
        self.assertGreater(self.edit.textCursor().selectionStart(), start)
        self.notes._hide_find()
        self.assertFalse(self.notes.find_bar.isVisible())
        self.assertEqual(self.edit.extraSelections(), [])


class SlideLinkTests(unittest.TestCase):
    TARGET = {"doc": "slides", "pdf": "VL 1 (neu).pdf", "page": 12}

    def setUp(self):
        self.lecture = Workspace(Path(tempfile.mkdtemp())).create_subject("Finance").create_lecture("Week 1")
        self.lecture.write_notes("")
        self.notes = NoteEditor(time_source=lambda: None, context_source=lambda: dict(self.TARGET))
        self.notes.set_lecture(self.lecture)
        self.notes.resize(600, 400)
        self.notes.show()
        self.edit = self.notes.edit

    def test_href_round_trip_with_odd_file_name(self):
        self.assertEqual(slide_links.parse_href(slide_links.make_href(self.TARGET)), self.TARGET)
        self.assertIsNone(slide_links.parse_href("https://example.com"))

    def test_link_survives_saving_and_click_opens_the_page(self):
        self.notes.insert_slide_link()
        QTest.keyClicks(self.edit, "danach")
        self.notes.save()
        self.notes.set_lecture(None)
        self.notes.set_lecture(self.lecture)
        self.assertEqual(self.edit.toPlainText(), "→ VL 1 (neu), slide 12 danach")
        opened = []
        self.notes.anchorActivated.connect(opened.append)
        cursor = QTextCursor(self.edit.document())
        cursor.setPosition(3)
        rect = self.edit.cursorRect(cursor)
        QTest.mouseClick(self.edit.viewport(), Qt.MouseButton.LeftButton, pos=rect.center())
        self.assertEqual(opened, [self.TARGET])

    def test_text_after_a_link_is_not_part_of_it(self):
        self.notes.insert_slide_link()
        QTest.keyClicks(self.edit, "x")
        self.assertTrue(self.edit.toMarkdown().strip().endswith(") x"))

    def test_export_names_the_pdf_and_keeps_the_line_tag(self):
        self.notes.insert_slide_link()
        QTest.keyClicks(self.edit, "wichtig")
        self.notes.save()
        text = self.exported_notes()  # the PDF is gone: its name still says what was meant
        self.assertIn("VL 1 (neu), slide 12) wichtig", text)
        self.assertNotIn("](slide:", text)
        self.assertIn("⟨VL 1 (neu).pdf p.12⟩", text)
        make_pdf(self.lecture.dir("slides") / "VL 1 (neu).pdf")
        text = self.exported_notes()
        self.assertIn("(→ SL01.p12) wichtig", text)
        self.assertIn("⟨SL01.p12⟩", text)

    def exported_notes(self) -> str:
        view = subject_model.load_subject(self.lecture.subject)
        return claude_export.render_notes(view.lectures[0])



class ReadingLayoutTests(unittest.TestCase):
    """Notes read like a page: calm headings, lines no longer than about 75 characters."""

    def setUp(self):
        self.lecture = Workspace(Path(tempfile.mkdtemp())).create_subject("Statistik").create_lecture("Woche 3")
        self.lecture.write_notes("# Regression\n\nKleinste Quadrate\n\n## Annahmen\n")
        self.notes = NoteEditor(time_source=lambda: None)
        self.notes.set_lecture(self.lecture)

    def size_adjustment(self, text: str) -> int:
        block = self.notes.edit.document().find(text).block()
        return QTextCursor(block).charFormat().property(QTextCharFormat.Property.FontSizeAdjustment) or 0

    def test_loaded_headings_get_the_calmer_sizes(self):
        self.assertEqual(self.size_adjustment("Regression"), HEADING_SIZE[1])
        self.assertEqual(self.size_adjustment("Annahmen"), HEADING_SIZE[2])
        self.assertEqual(self.size_adjustment("Kleinste"), 0)

    def test_sizing_headings_neither_saves_nor_changes_the_markdown(self):
        self.assertFalse(self.notes.dirty)
        self.assertIn("# Regression", self.notes.edit.toMarkdown())
        self.assertIn("## Annahmen", self.notes.edit.toMarkdown())

    def test_wide_panes_get_margins_not_longer_lines(self):
        edit = self.notes.edit
        self.notes.resize(2000, 600)
        self.notes.show()
        self.addCleanup(self.notes.hide)
        app.processEvents()
        longest = edit.fontMetrics().averageCharWidth() * LINE_CHARS + 2 * edit.document().documentMargin()
        self.assertLessEqual(edit.viewport().width(), longest + 2)
        self.notes.resize(400, 600)
        app.processEvents()
        self.assertEqual(edit.viewportMargins().left(), 0)


class MarkerTests(unittest.TestCase):
    """Marker pens colour text in the editor and are saved as <mark class="…">."""

    def setUp(self):
        self.lecture = Workspace(Path(tempfile.mkdtemp())).create_subject("Finance").create_lecture("Week 1")
        self.lecture.write_notes("")
        self.notes = NoteEditor(time_source=lambda: None)
        self.notes.set_lecture(self.lecture)
        self.notes.resize(600, 400)
        self.notes.show()
        self.addCleanup(self.notes.hide)
        self.edit = self.notes.edit
        self.edit.setFocus()

    def select(self, text: str) -> None:
        self.edit.setTextCursor(self.edit.document().find(text))

    def reload(self) -> str:
        self.notes.save()
        self.notes.set_lecture(None)
        self.notes.set_lecture(self.lecture)
        return self.lecture.read_notes().strip()

    def marker_of(self, text: str) -> str:
        return self.edit.document().find(text).charFormat().stringProperty(MARKER)

    def test_marking_a_selection_is_saved_and_shown_again(self):
        QTest.keyClicks(self.edit, "Der Kapitalwert ist positiv")
        self.select("Kapitalwert")
        self.notes.marker_action.trigger()
        self.assertTrue(self.notes.marker_action.isChecked())
        self.assertEqual(self.reload(), 'Der <mark class="yellow">Kapitalwert</mark> ist positiv')
        self.assertEqual(self.edit.toPlainText(), "Der Kapitalwert ist positiv")
        self.assertEqual(self.marker_of("Kapitalwert"), "yellow")
        self.assertEqual(self.marker_of("positiv"), "")
        self.assertFalse(self.notes.dirty)  # painting the marks after loading is not an edit

    def test_marking_again_takes_it_off_and_another_colour_replaces_it(self):
        QTest.keyClicks(self.edit, "Zins und Tilgung")
        self.select("Zins")
        self.notes.marker_action.trigger()
        self.select("Zins")
        self.notes.marker_choices["pink"].trigger()
        self.assertEqual(self.notes.marker_color, "pink")
        self.assertEqual(self.reload(), '<mark class="pink">Zins</mark> und Tilgung')
        self.select("Zins")
        self.notes.marker_action.trigger()
        self.assertEqual(self.reload(), "Zins und Tilgung")

    def test_pen_without_a_selection_marks_what_is_typed_next(self):
        QTest.keyClicks(self.edit, "normal ")
        self.notes.marker_action.trigger()
        QTest.keyClicks(self.edit, "wichtig")
        self.notes.marker_action.trigger()
        QTest.keyClicks(self.edit, " normal")
        self.assertEqual(self.reload(), 'normal <mark class="yellow">wichtig</mark> normal')

    def test_marks_nest_with_bold_and_survive_in_lists_and_headings(self):
        source = (
            '# <mark class="green">Titel</mark>\n\n'
            '<mark class="blue">vor **fett** nach</mark>\n\n'
            '**ganz <mark class="yellow">fett</mark> hier**\n\n'
            '- [ ] <mark class="pink">Aufgabe</mark> 3'
        )
        self.lecture.write_notes(source + "\n")
        self.notes.set_lecture(None)
        self.notes.set_lecture(self.lecture)
        self.assertNotIn("<mark", self.edit.toPlainText())
        self.assertEqual(self.notes.to_markdown().strip(), source)

    def test_a_line_keeps_its_anchor_when_part_of_it_is_marked(self):
        self.notes.context_source = lambda: {"pdf": "VL 1.pdf", "doc": "slides", "page": 3}
        QTest.keyClicks(self.edit, "Barwert merken")
        self.select("Barwert")
        self.notes.marker_action.trigger()
        self.reload()
        self.assertEqual(anchor_of(self.edit.document().firstBlock())["page"], 3)

    def test_export_names_what_was_marked_and_keeps_the_line_quotable(self):
        long = "Ein Satz mit vielen Worten, damit die Zeile umbricht und die Markierung"
        self.lecture.write_notes(
            f'Der <mark class="yellow">Kapitalwert</mark> ist positiv\n\n<mark class="pink">Ganze Zeile</mark>\n\n'
            f'{long} <mark class="green">über zwei\nZeilen</mark> geht\n'
        )
        view = subject_model.load_subject(self.lecture.subject)
        lines = claude_export.render_notes(view.lectures[0]).splitlines()
        self.assertEqual(lines[0], 'N01.1 Der Kapitalwert ist positiv ✎ highlighted (yellow): "Kapitalwert"')
        self.assertEqual(lines[1], "N01.2 Ganze Zeile ✎ highlighted (pink)")
        self.assertTrue(lines[2].endswith('✎ highlighted (green): "über zwei"'))
        self.assertEqual(lines[3], 'N01.4 Zeilen geht ✎ highlighted (green): "Zeilen"')
        self.assertEqual(view.lectures[0].notes[0].text, "Der Kapitalwert ist positiv")


if __name__ == "__main__":
    unittest.main()


class FigureSizeAndDropTests(unittest.TestCase):
    """Figures resize by their corner or the right-click menu; images drop or paste in."""

    def setUp(self):
        from PySide6.QtGui import QImage

        self.lecture = Workspace(Path(tempfile.mkdtemp())).create_subject("Finance").create_lecture("Week 1")
        self.lecture.write_notes("")
        self.notes = NoteEditor(time_source=lambda: None)
        self.notes.resize(900, 700)
        self.notes.show()
        self.notes.set_lecture(self.lecture)
        self.edit = self.notes.edit
        image = QImage(800, 400, QImage.Format.Format_RGB32)
        image.fill(Qt.GlobalColor.darkCyan)
        self.picture = Path(tempfile.mkdtemp()) / "Chart 1.2.png"
        image.save(str(self.picture))

    def reload(self) -> None:
        self.notes.save()
        self.notes.set_lecture(None)
        self.notes.set_lecture(self.lecture)

    def figure(self) -> tuple[int, float]:
        """(position, width) of the first image in the notes."""
        block = self.edit.document().begin()
        while block.isValid():
            it = block.begin()
            while not it.atEnd():
                fmt = it.fragment().charFormat()
                if fmt.isImageFormat():
                    return it.fragment().position(), fmt.toImageFormat().width()
                it += 1
            block = block.next()
        self.fail("no figure in the notes")

    def drop_picture(self) -> None:
        from PySide6.QtCore import QMimeData, QUrl

        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(self.picture))])
        self.assertTrue(self.edit.canInsertFromMimeData(mime))
        self.assertTrue(self.notes.insert_images(mime))

    def test_dropped_image_is_stored_and_shown(self):
        self.drop_picture()
        stored = list(self.lecture.dir("figures").glob("*.png"))
        self.assertEqual([p.name for p in stored], ["Chart-1.2.png"])
        self.assertIn("](figures/Chart-1.2.png)", self.notes.to_markdown())
        self.assertEqual(self.figure()[1], 400)  # half the pixels, like a clipped figure

    def test_pasted_picture_goes_in_too(self):
        from PySide6.QtCore import QMimeData
        from PySide6.QtGui import QImage

        mime = QMimeData()
        mime.setImageData(QImage(str(self.picture)))
        self.edit.insertFromMimeData(mime)
        self.assertEqual(len(list(self.lecture.dir("figures").glob("*.png"))), 1)

    def test_size_menu_width_survives_reload(self):
        self.drop_picture()
        position, _ = self.figure()
        self.notes._resize_figure_to(position, 0.33)
        width = self.figure()[1]
        self.assertLess(width, 400)
        self.reload()
        self.assertEqual(self.figure()[1], width)

    def test_dragging_the_corner_resizes(self):
        self.drop_picture()
        QApplication.processEvents()
        position, width = self.figure()
        rect = self.edit._figure_rect(position)
        self.assertIsNotNone(rect)
        corner = rect.bottomRight() - QPoint(2, 2)
        viewport = self.edit.viewport()
        QTest.mousePress(viewport, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, corner)
        QTest.mouseMove(viewport, corner - QPoint(150, 0))
        QTest.mouseRelease(viewport, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, corner - QPoint(150, 0))
        self.assertAlmostEqual(self.figure()[1], width - 150, delta=2)
        self.reload()
        self.assertAlmostEqual(self.figure()[1], width - 150, delta=2)
