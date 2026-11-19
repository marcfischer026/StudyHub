"""Tests for the PDF → Markdown round trip through Gemini or Copilot."""

from __future__ import annotations

import os
import re
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("UNIVERSE_DATA_DIR", tempfile.mkdtemp())

import pymupdf  # noqa: E402

from universe.professors import ProfessorStore  # noqa: E402
from universe.services import pdf_conversion, subject_model  # noqa: E402
from universe.services.pdf_conversion import check_page, parse_converted  # noqa: E402
from universe.storage import Workspace  # noqa: E402


def make_pdf(path: Path, pages: list[str], rotation: int = 0) -> Path:
    doc = pymupdf.open()
    for text in pages:
        page = doc.new_page()
        page.insert_text((50, 60), text)
        page.set_rotation(rotation)
    doc.save(path)
    doc.close()
    return path


class Fixture(unittest.TestCase):
    def setUp(self):
        self.subject = Workspace(Path(tempfile.mkdtemp())).create_subject("Finanzen")
        self.lecture = self.subject.create_lecture("Woche 1")
        self.store = ProfessorStore(Path(tempfile.mkdtemp()))

    def view(self, **options):
        return subject_model.load_subject(self.subject, self.store, **options)


class ExportTests(Fixture):
    def test_every_copy_is_stamped_and_big_decks_go_out_in_parts(self):
        pages = [f"Seite {n}" for n in range(1, 8)]
        original = make_pdf(self.lecture.dir("slides") / "Großes Deck.pdf", pages)
        before = original.read_bytes()
        result = pdf_conversion.export_pdfs(self.view(), part_pages=3)
        names = sorted(p.name for p in result.files)
        self.assertEqual(names, ["SL01 Großes Deck (p1-3).pdf", "SL01 Großes Deck (p4-6).pdf", "SL01 Großes Deck (p7-7).pdf"])
        with pymupdf.open(result.folder / "SL01 Großes Deck (p4-6).pdf") as part:
            self.assertEqual(part.page_count, 3)
            self.assertIn("[[SL01 p.5]]", part[1].get_text())
            self.assertIn("Seite 5", part[1].get_text())
        self.assertEqual(original.read_bytes(), before)  # the student's PDF stays as it was
        self.assertIn("[[SL04 p.12]]", (result.folder / pdf_conversion.PROMPT_FILE).read_text(encoding="utf-8"))

    def test_a_small_deck_stays_whole(self):
        make_pdf(self.lecture.dir("slides") / "VL.pdf", ["a", "b"])
        result = pdf_conversion.export_pdfs(self.view())
        self.assertEqual([p.name for p in result.files], ["SL01 VL.pdf"])

    def test_the_stamp_reads_upright_in_the_corner_of_a_rotated_page(self):
        make_pdf(self.lecture.dir("slides") / "Quer.pdf", ["Text"], rotation=90)
        result = pdf_conversion.export_pdfs(self.view())
        with pymupdf.open(result.files[0]) as copy:
            page = copy[0]
            found = page.search_for("[[SL01 p.1]]")[0] * page.rotation_matrix  # search reports unrotated coordinates
            self.assertLess(found.y1, 30)  # in the top margin as the page is shown
            self.assertGreater(found.x0, page.rect.width / 2)

    def test_only_what_is_still_missing_goes_out(self):
        make_pdf(self.lecture.dir("slides") / "VL.pdf", ["eins", "zwei", "drei"])
        make_pdf(self.lecture.dir("slides") / "Fertig.pdf", ["fertig"])
        view = self.view()
        self.assertEqual([d.title for d in view.documents], ["Fertig.pdf", "VL.pdf"])
        pdf_conversion.import_converted(view, "[[SL01 p.1]]\nfertig\n[[SL02 p.1]]\neins")
        result = pdf_conversion.export_pdfs(self.view())
        self.assertEqual([p.name for p in result.files], ["SL02 VL (p2-3).pdf"])
        self.assertEqual(result.already_converted, 1)
        self.assertEqual(pdf_conversion.export_pdfs(self.view(), only_missing=False).already_converted, 0)

    def test_old_copies_are_cleared_and_excluded_documents_stay_out(self):
        make_pdf(self.lecture.dir("slides") / "Mathe.pdf", ["Integral"])
        make_pdf(self.lecture.dir("slides") / "VL.pdf", ["Aktiva"])
        first = pdf_conversion.export_pdfs(self.view())
        self.assertEqual(len(first.files), 2)
        view = self.view()
        self.subject.set_document_excluded(next(d.key for d in view.documents if d.title == "Mathe.pdf"), True)
        second = pdf_conversion.export_pdfs(self.view())
        self.assertEqual(len(second.files), 1)
        self.assertEqual(len([p for p in second.folder.iterdir() if p.suffix == ".pdf"]), 1)


class ParseTests(unittest.TestCase):
    def test_stamps_survive_what_tools_do_to_them(self):
        for marker in (
            "[[SL04 p.12]]",
            "\\[\\[SL04 p.12\\]\\]",
            "**[[SL04 p.12]]**",
            "## [[SL04 p.12]]",
            "[[ SL04 p. 12 ]]",
            "[[SL04 S.12]]",
            "[SL04 p.12]",
            "<!-- SL04 p.12 -->",
            "[[sl04, p12]]",
        ):
            with self.subTest(marker):
                pages, _ = parse_converted(f"{marker}\n\nHallo\n")
                self.assertEqual(pages, [(4, 12, "Hallo")])

    def test_pages_preamble_fence_and_continue_line(self):
        text = "```markdown\nGerne!\n\n[[SL04 p.1]]\n# A\n\n## [[SL04 p.2]]\n\n| x | y |\n[[CONTINUE AT SL04 p.3]]\n```"
        pages, preamble = parse_converted(text)
        self.assertEqual(pages, [(4, 1, "# A"), (4, 2, "| x | y |")])
        self.assertEqual(preamble, "Gerne!")

    def test_an_empty_page_is_a_page(self):
        pages, _ = parse_converted("[[SL04 p.1]]\n[[SL04 p.2]]\nText")
        self.assertEqual(pages, [(4, 1, ""), (4, 2, "Text")])

    def test_no_stamps_no_pages(self):
        pages, preamble = parse_converted("Just some text")
        self.assertEqual((pages, preamble), ([], "Just some text"))


class CheckTests(unittest.TestCase):
    RAW = "Bilanz Aktiva Passiva Anlagevermögen Umlaufvermögen 1.200,50 Euro"

    def test_a_faithful_conversion_passes(self):
        result = check_page(self.RAW, "## Bilanz\n\n| Aktiva | Passiva |\n\nAnlagevermögen, Umlaufvermögen: **1.200,50** Euro")
        self.assertTrue(result.ok)
        self.assertEqual(result.missing_numbers, ())

    def test_dropped_words_and_numbers_are_caught(self):
        self.assertLess(check_page(self.RAW, "Bilanz").coverage, 0.7)
        missing = check_page(self.RAW, "Bilanz Aktiva Passiva Anlagevermögen Umlaufvermögen Euro")
        self.assertEqual(missing.missing_numbers, ("120050",))
        self.assertFalse(missing.ok)
        self.assertIn("numbers missing", missing.describe())

    def test_invented_text_is_caught_but_figure_lines_are_allowed(self):
        honest = self.RAW + "\n[Figure: Balkendiagramm mit drei Säulen über mehrere Jahre hinweg]"
        self.assertTrue(check_page(self.RAW, honest).ok)
        invented = self.RAW + " " + " ".join(f"erfunden{chr(97 + i)}wort" for i in range(10))
        self.assertGreater(check_page(self.RAW, invented).added, 0.3)

    def test_hyphenation_and_latex_do_not_count_against_a_page(self):
        raw = "Abschrei-\nbung lineare Nutzungsdauer"
        self.assertTrue(check_page(raw, "Abschreibung lineare Nutzungsdauer $\\frac{a}{b}$").ok)

    def test_a_scan_cannot_be_checked(self):
        result = check_page("", "Was auch immer")
        self.assertTrue(result.scanned)
        self.assertTrue(result.ok)
        self.assertIn("scan", result.describe())

    def test_footer_numbers_and_the_page_number_may_go(self):
        common = pdf_conversion.common_terms(["WS 2026 a", "WS 2026 b", "WS 2026 c", "WS 2026 d 7"])
        self.assertEqual(common, frozenset({"2026"}))
        self.assertEqual(pdf_conversion.printed_page_offset([f"Folie {n + 1}" for n in range(1, 7)]), 1)
        self.assertEqual(pdf_conversion.printed_page_offset(["Bilanz 1200", "Aktiva", "Passiva", "Umlauf 77"]), 0)
        self.assertEqual(pdf_conversion.printed_page_offset([f"Technik {n + 23}" for n in range(1, 10)]), 23)  # the second block of a lecture
        self.assertTrue(check_page("Bilanz 8", "Bilanz", page=7, printed_offset=1).ok)
        self.assertFalse(check_page("Bilanz 9", "Bilanz", page=7, printed_offset=1).ok)
        self.assertTrue(check_page("Bilanz 2026 7", "Bilanz", page=7, common=common).ok)

    def test_a_running_header_may_go(self):
        pages = [f"Prof. Dr. Christian Weitert | WS 2026\nThema{c}" for c in "abcd"]
        common = pdf_conversion.common_terms(pages)
        self.assertTrue({"christian", "weitert", "prof", "2026"} <= common)
        self.assertTrue(check_page(pages[0], "## Themaa", page=1, common=common).ok)
        self.assertFalse(check_page(pages[0] + " Umsatz Gewinn Kosten", "## Themaa", page=1, common=common).ok)

    def test_a_chapter_footer_on_slides_in_a_row_may_go(self):
        pages = [f"Thema {c}\nInhalt {c}{c}{c}\n1 Grundlagen\n1.1 Marke\n{n}" for n, c in enumerate("abcd", start=6)]
        terms = pdf_conversion.page_terms(pages)
        self.assertTrue(check_page(pages[1], "## Thema b\n\nInhalt bbb", page=2, common=terms[2], printed_offset=5).ok)
        self.assertFalse(check_page(pages[1], "## Thema b", page=2, common=terms[2], printed_offset=5).ok)  # the slide's own text still counts

    def test_lost_formula_symbols_are_caught(self):
        raw = "Eine Folge (𝑎𝑛) heißt monoton wachsend, wenn für alle Glieder 𝑎𝑛+1 ≥ 𝑎𝑛 gilt"
        broken = check_page(raw, "Eine Folge (��) heißt monoton wachsend, wenn für alle Glieder ��+1 ≥ �� gilt")
        self.assertFalse(broken.ok)
        self.assertEqual(broken.garbled, 6)
        self.assertIn("formula", broken.describe())
        self.assertTrue(check_page(raw, "Eine Folge $(a_n)$ heißt monoton wachsend, wenn für alle Glieder $a_{n+1} \\ge a_n$ gilt").ok)

    def test_slide_numbers_that_jump_are_still_page_numbers(self):
        # a deck joined from several: page 3 shows 429, its neighbours count on in step
        pages = [f"Logistik\n{n + 426}\nThema {chr(97 + n)}" for n in range(1, 8)]
        offsets = pdf_conversion.printed_page_offsets(pages)
        self.assertEqual(offsets[3], 426)
        self.assertTrue(check_page(pages[2], "Logistik Thema c", page=3, printed_offset=offsets[3]).ok)

    def test_chart_axes_are_not_page_numbers(self):
        axis = "\n".join(str(n) for n in range(0, 11))
        pages = [f"Umsatz\n{axis}" for _ in range(5)]
        default = pdf_conversion.printed_page_offset(pages)
        self.assertEqual(set(pdf_conversion.printed_page_offsets(pages).values()), {default})

    def test_words_read_off_a_picture_are_not_made_up(self):
        raw = "Überführung Inventar Bilanz Erstellen Sie aus dem Inventar eine Bilanz"
        read = raw + " " + " ".join(f"Posten{chr(97 + i)}x Lagerhaus{chr(97 + i)}y" for i in range(10))
        self.assertFalse(check_page(raw, read).ok)
        self.assertTrue(check_page(raw, read, visual=True).ok)


class ImportTests(Fixture):
    def setUp(self):
        super().setUp()
        make_pdf(self.lecture.dir("slides") / "VL.pdf", ["Aktiva Passiva Bilanz", "Eigenkapital Fremdkapital", "Gewinn 1200"])

    def test_parts_merge_page_by_page_in_any_order(self):
        report = pdf_conversion.import_converted(self.view(), "[[SL01 p.3]]\nGewinn 1200")
        self.assertEqual(report.documents[0].imported, [3])
        self.assertEqual(report.documents[0].missing, [1, 2])
        self.assertIn("p.1-2 still missing", report.summary())
        self.assertIn("SL01 pages p.1-2", report.fix_request())
        report = pdf_conversion.import_converted(self.view(), "[[SL01 p.1]]\nAktiva Passiva Bilanz\n[[SL01 p.2]]\nEigenkapital Fremdkapital")
        self.assertEqual(report.documents[0].missing, [])
        self.assertIn("complete", report.summary())
        self.assertEqual(report.fix_request(), "")
        document = self.view().documents[0]
        self.assertTrue(document.is_converted)
        self.assertEqual(document.page(3).markdown, "Gewinn 1200")

    def test_a_better_conversion_replaces_a_page_and_the_rest_stays(self):
        pdf_conversion.import_converted(self.view(), "[[SL01 p.1]]\nalt\n[[SL01 p.2]]\nbleibt")
        pdf_conversion.import_converted(self.view(), "[[SL01 p.1]]\nAktiva Passiva Bilanz")
        document = self.view().documents[0]
        self.assertEqual(document.page(1).markdown, "Aktiva Passiva Bilanz")
        self.assertEqual(document.page(2).markdown, "bleibt")

    def test_weak_pages_are_reported_but_still_imported(self):
        report = pdf_conversion.import_converted(self.view(), "[[SL01 p.3]]\nGewinn")
        self.assertEqual(report.imported_pages, 1)
        self.assertEqual(report.documents[0].weak[0][0], 3)
        self.assertIn("1200", report.summary())

    def test_problems_are_named(self):
        view = self.view()
        self.assertIn("No page stamps", pdf_conversion.import_converted(view, "ohne alles").summary())
        self.assertIn("No document number 9", pdf_conversion.import_converted(view, "[[SL09 p.1]]\nx").summary())
        self.assertIn("has 3 pages", pdf_conversion.import_converted(view, "[[SL01 p.8]]\nx").summary())

    def test_files_are_read_by_their_stamps_not_their_names(self):
        path = Path(tempfile.mkdtemp()) / "irgendwas.md"
        path.write_text("[[SL01 p.2]]\nEigenkapital Fremdkapital", encoding="utf-8")
        report = pdf_conversion.import_files(self.view(), [path, path.with_name("fehlt.md")])
        self.assertEqual(report.imported_pages, 1)
        self.assertIn("fehlt.md", report.summary())

    def test_a_conversion_is_a_plain_file_that_round_trips(self):
        pdf_conversion.import_converted(self.view(), "[[SL01 p.1]]\n# Titel\n\n- Punkt")
        document = self.view().documents[0]
        path = pdf_conversion.converted_path(self.subject, document.key)
        self.assertEqual(path.parent.name, "converted")
        self.assertTrue(path.name.startswith("VL."))
        self.assertTrue(re.search(r"\[\[SL01 p\.1\]\]\n\n# Titel\n\n- Punkt", path.read_text(encoding="utf-8")))
        self.assertEqual(pdf_conversion.load_pages(self.subject, document.key), {1: "# Titel\n\n- Punkt"})

    def test_a_retagged_document_still_finds_its_conversion(self):
        pdf_conversion.import_converted(self.view(), "[[SL01 p.1]]\nAktiva Passiva Bilanz")
        self.lecture.documents()[0].set_tags(["Task"])
        document = self.view().documents[0]
        self.assertEqual(document.ref, "TK01")
        self.assertEqual(document.page(1).markdown, "Aktiva Passiva Bilanz")
        report = pdf_conversion.import_converted(self.view(), "[[SL01 p.2]]\nEigenkapital Fremdkapital")  # a stamp from before
        self.assertEqual(report.imported_pages, 1)


class EverySubjectTests(Fixture):
    """One export for every subject; each page finds its way home on import."""

    def setUp(self):
        super().setUp()
        self.workspace = Workspace(self.subject.path.parent)
        make_pdf(self.lecture.dir("slides") / "Bilanz.pdf", ["Aktiva Passiva Bilanz", "Eigenkapital"])
        self.other = self.workspace.create_subject("Mathematik")
        make_pdf(self.other.create_lecture("Woche 1").dir("slides") / "Analysis.pdf", ["Ableitung Integral", "Grenzwert"])
        self.folder = Path(tempfile.mkdtemp())

    def load(self, subject, **options):
        return subject_model.load_subject(subject, self.store, **options)

    def export(self):
        return pdf_conversion.export_all_pdfs([self.load(self.subject), self.load(self.other)], folder=self.folder)

    def test_codes_are_short_distinct_and_readable(self):
        codes = pdf_conversion.subject_codes(["Finanzen", "Fin", "Rechnungswesen 2", "Statistik und Ökonometrie", "X"])
        self.assertEqual(codes["Rechnungswesen 2"], "R2")
        self.assertEqual(codes["Statistik und Ökonometrie"], "SUO")
        self.assertEqual(len(set(codes.values())), 5)
        self.assertTrue(all(2 <= len(code) <= 6 and code[0].isalpha() for code in codes.values()))

    def test_the_open_subject_goes_first_and_every_stamp_names_its_subject(self):
        result = self.export()
        names = [p.name for p in result.files]
        self.assertEqual([n.split()[0] for n in names], ["FIN", "MAT"])
        with pymupdf.open(result.files[1]) as copy:
            self.assertIn("[[MAT SL01 p.2]]", copy[2].get_text())  # page 1 of the copy is the prompt
        self.assertEqual(pdf_conversion.saved_codes(self.folder), {"FIN": "Finanzen", "MAT": "Mathematik"})

    def test_every_file_starts_with_the_prompt_and_no_stamp(self):
        result = self.export()
        with pymupdf.open(result.files[0]) as copy:
            cover = copy[0].get_text()
            self.assertEqual(copy.page_count, 3)
        self.assertIn("Markdown", cover)
        self.assertIn("do not convert it", cover)
        self.assertFalse(pdf_conversion.parse_coded(cover.replace("[[SL04 p.12]]", "").replace("[[CONTINUE AT SL04 p.31]]", ""))[0])

    def test_files_split_into_one_folder_per_chat_and_the_next_export_clears_them(self):
        result = pdf_conversion.export_all_pdfs([self.load(self.subject), self.load(self.other)], folder=self.folder, files_per_chat=1)
        self.assertEqual([c.name for c in result.chats], ["Chat 01", "Chat 02"])
        self.assertEqual([p.parent.name for p in result.files], ["Chat 01", "Chat 02"])
        self.assertTrue(all(p.exists() for p in result.files))
        again = self.export()
        self.assertEqual(again.chats, [])
        self.assertFalse((self.folder / "Chat 01").exists())

    def test_every_chat_folder_has_the_prompt_to_copy(self):
        result = pdf_conversion.export_all_pdfs([self.load(self.subject), self.load(self.other)], folder=self.folder, files_per_chat=1)
        for chat in result.chats:
            self.assertEqual((chat / pdf_conversion.CHAT_PROMPT_FILE).read_text(encoding="utf-8"), pdf_conversion.PROMPT)

    def test_converted_copies_are_deleted_and_the_rest_stay(self):
        result = pdf_conversion.export_all_pdfs([self.load(self.subject), self.load(self.other)], folder=self.folder, files_per_chat=1)
        subjects = [self.subject, self.other]
        self.assertEqual(pdf_conversion.prune_export(subjects, self.folder), 0)
        pdf_conversion.import_anywhere(
            "[[MAT SL01 p.1]]\nAbleitung Integral",
            self.load(self.subject), subjects, lambda s: self.load(s, recordings=False), self.folder,
        )  # one page of two: the copy stays
        self.assertEqual(pdf_conversion.prune_export(subjects, self.folder), 0)
        pdf_conversion.import_anywhere(
            "[[MAT SL01 p.2]]\nGrenzwert", self.load(self.subject), subjects, lambda s: self.load(s, recordings=False), self.folder
        )
        self.assertEqual(pdf_conversion.prune_export(subjects, self.folder), 1)
        self.assertTrue(result.files[0].exists())
        self.assertFalse(result.files[1].exists())
        self.assertFalse((self.folder / "Chat 02").exists())
        self.assertTrue((self.folder / "Chat 01" / pdf_conversion.CHAT_PROMPT_FILE).exists())

    def test_files_per_chat_falls_back_to_the_tool_default(self):
        self.assertEqual(pdf_conversion.files_per_chat("gemini"), 10)
        self.assertEqual(pdf_conversion.files_per_chat("copilot", {"copilot": 3}), 3)
        self.assertEqual(pdf_conversion.files_per_chat("gemini", {"gemini": "x"}), 10)
        self.assertEqual(pdf_conversion.files_per_chat("unknown"), 10)

    def test_a_reply_covering_two_subjects_lands_in_both(self):
        self.export()
        reply = "[[FIN SL01 p.1]]\nAktiva Passiva Bilanz\n\n[[MAT SL01 p.1]]\nAbleitung Integral\n\n[[SL01 p.2]]\nEigenkapital"
        report = pdf_conversion.import_anywhere(reply, self.load(self.subject), self.workspace.subjects(), self.load, self.folder)
        mine = self.load(self.subject, pages=False).documents[0]
        theirs = self.load(self.other, pages=False).documents[0]
        self.assertEqual(pdf_conversion.load_pages(self.subject, mine.key), {1: "Aktiva Passiva Bilanz", 2: "Eigenkapital"})
        self.assertEqual(pdf_conversion.load_pages(self.other, theirs.key), {1: "Ableitung Integral"})
        self.assertIn("Mathematik · SL01", report.summary())
        self.assertIn("MAT SL01 pages p.2", report.fix_request())
        # stored conversions keep plain stamps, as before
        self.assertIn("[[SL01 p.1]]", pdf_conversion.converted_path(self.other, theirs.key).read_text(encoding="utf-8"))

    def test_pasted_in_another_subject_it_still_goes_home(self):
        self.export()
        report = pdf_conversion.import_anywhere("[[FIN SL01 p.2]]\nEigenkapital", self.load(self.other), self.workspace.subjects(), self.load, self.folder)
        self.assertEqual(report.imported_pages, 1)
        mine = self.load(self.subject, pages=False).documents[0]
        self.assertEqual(pdf_conversion.load_pages(self.subject, mine.key), {2: "Eigenkapital"})

    def test_codes_still_work_without_the_saved_list_and_unknown_ones_are_named(self):
        report = pdf_conversion.import_anywhere(
            "[[MAT SL01 p.2]]\nGrenzwert\n[[ZZ SL01 p.1]]\nx", self.load(self.subject), self.workspace.subjects(), self.load, self.folder
        )
        self.assertEqual(report.imported_pages, 1)
        self.assertIn("No subject has the code ZZ", report.summary())


if __name__ == "__main__":
    unittest.main()


class PromptFollowingCheckTests(unittest.TestCase):
    """A conversion that follows PROMPT (rule 5: formulas in LaTeX; rule 7: no footer, page
    number or repeated header) passes the check."""

    @staticmethod
    def file(pages: list[str]) -> dict[int, frozenset[str]]:
        return pdf_conversion.page_terms(pages)

    def test_footer_and_slide_number_may_be_left_out(self):
        pages = [f"Thema {n}\n{n + 1}\nDr. Rudolf Schnee\nInhalt der Folie Nummer {chr(97 + n)}" for n in range(6)]
        pages[3] = "Historie\n5\nDr. Rudolf Schnee"
        terms = self.file(pages)
        self.assertTrue(check_page(pages[3], "# Historie", 4, terms[4]).ok, check_page(pages[3], "# Historie", 4, terms[4]).describe())

    def test_a_line_on_most_pages_is_ignored(self):
        pages = [f"Folie über Thema{chr(97 + n)} Beispielwort{chr(97 + n)}\nBetriebliche Anwendungssysteme Kurs" for n in range(9)]
        pages.append("Folie über Themaz Beispielwortz")  # the line is on 9 of 10 pages
        terms = self.file(pages)
        self.assertTrue(check_page(pages[0], f"Folie über Themaa Beispielworta", 1, terms[1]).ok)
        self.assertIn("anwendungssysteme", pdf_conversion.page_terms(pages)[1])

    def test_a_chapter_header_on_a_good_share_of_pages_is_ignored(self):
        header = "Internet of Things: Historie und Grundlagen"
        pages = [f"{n + 1}\nDr. Rudolf Schnee\nAufgabe{chr(97 + n)}\n" + (header + "\n" if n % 3 == 0 else "") + f"Diskutieren Sie Vorteil{chr(97 + n)}" for n in range(12)]
        terms = self.file(pages)
        result = check_page(pages[3], "# Aufgabed\n\nDiskutieren Sie Vorteild", 4, terms[4])
        self.assertTrue(result.ok, result.describe())

    def test_powers_of_ten_in_latex_html_or_unicode(self):
        raw = "Sensoren Sehen Licht wahrnehmen (2 * 108 Sensoren)"
        for written in ("$2 \\cdot 10^{8}$", "$2 \\cdot 10^8$", "2 * 10<sup>8</sup>", "2 * 10⁸"):
            result = check_page(raw, f"Sensoren\n\nSehen: Licht wahrnehmen ({written} Sensoren)")
            self.assertTrue(result.ok, f"{written}: {result.describe()}")
        self.assertTrue(check_page("Adressraum 2\n32 Byte", "Adressraum $2^{32}$ Byte").ok)  # exponent on its own text line

    def test_real_numbers_in_body_text_are_still_required(self):
        pages = [f"{n + 1}\nDr. Rudolf Schnee\nKapitel{chr(97 + n)} Seite{chr(97 + n)}" for n in range(6)]
        pages[2] += "\nLaudon et al. (2015) Kennziffer\n00391"  # last on the page, but no slide number
        terms = self.file(pages)
        dropped = check_page(pages[2], f"Laudon et al. Kapitelc Kennziffer Seitec", 3, terms[3])
        self.assertEqual(set(dropped.missing_numbers), {"2015", "00391"})
        self.assertFalse(dropped.ok)

    def test_hidden_text_from_the_text_layer_passes(self):
        raw = (
            "114\nDr. Rudolf Schnee\nDieses EUS erlaubt es Unternehmen, ihre Kundenbasis in Segmente zu unterteilen. "
            "Man kann sich z.B. an Stammkunden wenden, die in der Nähe eines Ladens wohnen.\nBeispiel: EUS für das CRM"
        )
        visible_only = "# Beispiel: EUS für das CRM\n\ndie in der Nähe eines Ladens wohnen."
        self.assertFalse(check_page(raw, visible_only, 114, visual=True).ok)
        with_hidden = "# Beispiel: EUS für das CRM\n\nDieses EUS erlaubt es Unternehmen, ihre Kundenbasis in Segmente zu unterteilen. Man kann sich z.B. an Stammkunden wenden, die in der Nähe eines Ladens wohnen."
        result = check_page(raw, with_hidden, 114, frozenset({"dr", "rudolf", "schnee"}), visual=True)
        self.assertTrue(result.ok, result.describe())


class FalseAlarmTests(unittest.TestCase):
    """Checks that flagged correct pages: footers, doubled math symbols, chart scales, chapter headers."""

    def test_a_seite_footer_number_is_not_required(self):
        raw = "MATHEMATIK\nS e i t e | 30\nDie Determinante ist 44.\n"
        self.assertNotIn("numbers missing", pdf_conversion.check_page(raw, "Die Determinante ist 44.", 31).describe())

    def test_doubled_math_digits_match_the_plain_number(self):
        raw = "Grenzwert ab Index 𝟐𝟐𝟓𝟓𝟎𝟎 erreicht\n"
        check = pdf_conversion.check_page(raw, "Grenzwert ab Index 250 erreicht", 3)
        self.assertTrue(check.ok, check.describe())

    def test_a_number_doubled_whole_matches(self):
        raw = "Agenda\n1212\nORIENTIERUNG MEGATRENDS\n4747\nDATEN ENTSTEHEN\n"
        check = pdf_conversion.check_page(raw, "Agenda\n1. ORIENTIERUNG MEGATRENDS (12)\n2. DATEN ENTSTEHEN (47)", 3)
        self.assertNotIn("numbers missing", check.describe())

    def test_a_chart_scale_summed_up_in_a_figure_line_passes(self):
        raw = "Zustimmung Marken\n" + "\n".join(str(n) for n in range(0, 80, 5)) + "\n2025\nAnteil in Prozent\n"
        markdown = "Zustimmung Marken\n\n[Figure: Balken, Achse Anteil in Prozent von 0 bis 75 in 5er-Schritten, Jahr 2025]"
        self.assertNotIn("numbers missing", pdf_conversion.check_page(raw, markdown, 9).describe())

    def test_a_number_only_in_a_figure_line_counts(self):
        raw = "Marktanteil Wachstum\nWert 75\n"
        self.assertTrue(pdf_conversion.check_page(raw, "Marktanteil Wachstum\n[Figure: Säule mit dem Wert 75]", 2).ok)

    def test_a_real_missing_number_is_still_reported(self):
        raw = "Gesamtkosten betragen 200.000 Euro\n"
        self.assertIn("200000", pdf_conversion.check_page(raw, "Gesamtkosten betragen Euro", 2).missing_numbers)

    def test_chapter_headers_and_numbered_running_headers_may_be_left_out(self):
        pages = [
            f"{n}   |   Ausgewählte Technologien  |  © 2026 Prof. Mitschele\nThema{chr(97 + n)} Inhalt{chr(97 + n)}\n2.1 Situationsanalyse\n{n}"
            for n in range(1, 9)
        ]
        terms = pdf_conversion.page_terms(pages)
        check = pdf_conversion.check_page(pages[4], "Themaf Inhaltf", 5, terms[5])
        self.assertNotIn("numbers missing", check.describe())

    def test_an_agenda_list_is_not_a_header(self):
        agenda = "Semesterüberblick\n1. Einführung\n2. Binäres Rechnen\n3. Grundlagen Netzwerke\n"
        pages = [agenda if n % 3 == 0 else f"Folie{chr(97 + n)} Inhalt{chr(97 + n)}" for n in range(10)]  # on 4 of 10, never next door
        terms = pdf_conversion.page_terms(pages)
        self.assertNotIn("netzwerke", terms[4])
