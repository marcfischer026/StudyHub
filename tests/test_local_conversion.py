"""Tests for converting PDFs on this Mac with Marker and MinerU. The converters themselves are
not run: their output is faked in the shapes they write."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("UNIVERSE_DATA_DIR", tempfile.mkdtemp())

from universe.services import local_conversion, pdf_conversion  # noqa: E402
from universe.services.local_conversion import MARKER, MATH, MINERU, TABLE, TEXT, _Page  # noqa: E402
from tests.test_pdf_conversion import Fixture, make_pdf  # noqa: E402
from universe.services import lmstudio  # noqa: E402

_NO_LMSTUDIO = mock.patch.object(lmstudio, "loaded_instances", return_value=None)  # never touch the real LM Studio


def setUpModule():
    _NO_LMSTUDIO.start()


def tearDownModule():
    _NO_LMSTUDIO.stop()


class FakePage:
    """Just what :func:`local_conversion.classify` reads."""

    def __init__(self, spans: list[tuple[str, str]], tables: int = 0):
        self.spans, self.tables = spans, tables

    def get_text(self, kind: str = "text"):
        if kind == "dict":
            return {"blocks": [{"lines": [{"spans": [{"text": t, "font": f} for t, f in self.spans]}]}]}
        return "\n".join(t for t, _f in self.spans)

    def get_images(self):
        return []

    def find_tables(self):
        return mock.Mock(tables=[object()] * self.tables)


class ClassifyTests(unittest.TestCase):
    def test_a_garbled_math_font_is_math(self):
        page = FakePage([("Aus (VI) folgt, dass ", "Calibri"), ("ݒଷ= 1", "Calibri")])
        self.assertEqual(local_conversion.classify(page), MATH)

    def test_a_math_font_is_math(self):
        page = FakePage([("Die Ableitung lautet ", "Calibri"), ("f'(x) = 2x", "CambriaMath")])
        self.assertEqual(local_conversion.classify(page), MATH)

    def test_wingdings_bullets_are_not_math(self):
        page = FakePage([(" Bilanz und Inventar im Überblick, mit allen Posten", "Wingdings")])
        self.assertEqual(local_conversion.classify(page), TEXT)

    def test_a_table_and_plain_text(self):
        self.assertEqual(local_conversion.classify(FakePage([("Kasse 900 €", "Arial")], tables=1)), TABLE)
        self.assertEqual(local_conversion.classify(FakePage([("Die Inventur ist eine Bestandsaufnahme.", "Arial")])), TEXT)


class ParseTests(unittest.TestCase):
    def test_marker_pages_and_their_images(self):
        folder = Path(tempfile.mkdtemp())
        (folder / "_page_1_Picture_3.jpeg").write_bytes(b"jpg")
        text = "{0}" + "-" * 48 + "\n\n# Bilanz\n\n{1}" + "-" * 48 + "\n\nText\n\n![](_page_1_Picture_3.jpeg)\n![](gone.jpeg)\n"
        pages = local_conversion.parse_marker(text, folder)
        self.assertEqual(pages[0].markdown, "# Bilanz")
        self.assertEqual(list(pages[1].images), ["_page_1_Picture_3.jpeg"])

    def test_mineru_blocks_by_page_without_headers_and_footers(self):
        content = [
            {"type": "header", "text": "MATHEMATIK", "page_idx": 0},
            {"type": "text", "text": "Schritt 3:", "text_level": 1, "page_idx": 0},
            {"type": "equation", "text": "$$\nA \\xrightarrow {\\text {G a u ß}} B\n$$", "page_idx": 0},
            {"type": "page_number", "text": "5", "page_idx": 0},
            {"type": "list", "list_items": ["- homogen", "- inhomogen"], "page_idx": 1},
            {"type": "table", "table_caption": ["Bilanz"], "table_body": "<table><tr><td>Kasse &amp; Bank</td></tr></table>", "page_idx": 1},
        ]
        pages = local_conversion.parse_mineru(content, Path(tempfile.mkdtemp()))
        self.assertEqual(pages[0].markdown, "## Schritt 3:\n\n$$\nA \\xrightarrow {\\text{Gauß}} B\n$$")
        self.assertIn("- homogen\n- inhomogen", pages[1].markdown)
        self.assertIn("Kasse & Bank", pages[1].markdown)


    def test_mineru_progress_comes_from_its_latest_bar(self):
        log = "Predict:   0%|          | 0/38 [00:00<?, ?it/s]\rPredict:  37%|███▋      | 14/38 [01:39<02:43,  6.83s/it]"
        self.assertEqual(local_conversion.mineru_progress(log), (14, 38))
        self.assertIsNone(local_conversion.mineru_progress("Using transformers as the inference engine"))

    def test_a_running_converter_reports_its_log(self):
        folder = Path(tempfile.mkdtemp())
        seen = []
        with mock.patch.object(local_conversion, "POLL_SECONDS", 0.05):
            local_conversion._run([sys.executable, "-c", "import time; print('Predict: 50%|##| 1/2', flush=True); time.sleep(0.5)"], folder / "x.log", None, seen.append)
        self.assertTrue(any("1/2" in tail for tail in seen))


class PickTests(unittest.TestCase):
    RAW = "Aus (VI) folgt, dass ݒଷ= 1. Eingesetzt in (IV) erhalten wir 9 und 12 als Lösung der Gleichung."

    def test_garbled_math_glyphs_do_not_count_as_words_or_numbers(self):
        check = pdf_conversion.check_page(self.RAW, "Aus (VI) folgt, dass $x_3 = 1$. Eingesetzt in (IV) erhalten wir 9 und 12 als Lösung der Gleichung.")
        self.assertTrue(check.ok, check.describe())

    def test_marker_wins_a_tie_and_a_clearly_better_mineru_wins(self):
        good = "Aus (VI) folgt, dass $x_3 = 1$. Eingesetzt in (IV) erhalten wir 9 und 12 als Lösung der Gleichung."
        self.assertEqual(local_conversion.pick(self.RAW, {MARKER: good, MINERU: good}, 1)[0], MARKER)
        dropped = "Aus (VI) folgt, dass $x_3 = 1$."
        self.assertEqual(local_conversion.pick(self.RAW, {MARKER: dropped, MINERU: good}, 1)[0], MINERU)

    def test_typos_broken_latex_and_leaked_glyphs_cost_points(self):
        good = "Aus (VI) folgt, dass $x_3 = 1$. Eingesetzt in (IV) erhalten wir 9 und 12 als Lösung der Gleichung."
        best = local_conversion.score(self.RAW, good, 1)
        self.assertLess(local_conversion.score(self.RAW, good.replace("Eingesetzt", "Eingesezt"), 1), best)
        self.assertLess(local_conversion.score(self.RAW, good.replace("$x_3", "$x_{3"), 1), best)
        self.assertLess(local_conversion.score(self.RAW, good + " ݒଷ", 1), best)
        self.assertEqual(local_conversion.score(self.RAW, "  ", 1), -1.0)


class ConvertTests(Fixture):
    def test_pages_are_saved_with_figures_and_the_better_version(self):
        make_pdf(self.lecture.dir("slides") / "Mathe.pdf", ["Die Inventur ist eine Bestandsaufnahme.", "Kasse 900 und Bank 14100 am Stichtag"])
        figure = Path(tempfile.mkdtemp()) / "_page_0_Figure_1.jpeg"
        figure.write_bytes(b"jpg")
        marker = {
            0: _Page("Die Inventur ist eine Bestandsaufnahme.\n\n![](_page_0_Figure_1.jpeg)", {"_page_0_Figure_1.jpeg": figure}),
            1: _Page("Kasse 900 am Stichtag", {}),
        }
        mineru = {0: _Page("| Kasse | 900 |\n| Bank | 14100 |\n\nam Stichtag", {})}
        kinds = {1: TEXT, 2: TABLE}
        with (
            mock.patch.object(local_conversion, "installed", return_value=True),
            mock.patch.object(local_conversion, "executable", return_value=Path(__file__)),
            mock.patch.object(local_conversion, "classify", side_effect=lambda page: kinds[page.number + 1]),
            mock.patch.object(local_conversion, "run_marker", return_value=marker),
            mock.patch.object(local_conversion, "run_mineru", return_value=mineru) as run_mineru,
        ):
            report = local_conversion.convert_subject(self.view())
        self.assertEqual(report.documents[0].imported, [1, 2])
        self.assertEqual(run_mineru.call_count, 1)  # only the table page gets a second opinion
        document = self.view().documents[0]
        pages = pdf_conversion.load_pages(self.subject, document.key)
        self.assertIn("](figures/SL01-p1-1.jpeg)", pages[1])
        self.assertTrue((self.subject.converted_dir / "figures" / "SL01-p1-1.jpeg").exists())
        self.assertIn("14100", pages[2])  # Marker dropped the bank line; MinerU's table is kept

    def test_a_text_page_marker_mangled_gets_a_second_opinion(self):
        make_pdf(self.lecture.dir("slides") / "Inventar.pdf", ["Das Inventar ist ein aufgrund der Inventur erstelltes Bestandsverzeichnis"])
        mangled = {0: _Page("| Inventur | erstelltes |", {})}
        whole = {0: _Page("Das Inventar ist ein aufgrund der Inventur erstelltes Bestandsverzeichnis", {})}
        with (
            mock.patch.object(local_conversion, "installed", return_value=True),
            mock.patch.object(local_conversion, "executable", return_value=Path(__file__)),
            mock.patch.object(local_conversion, "classify", return_value=TEXT),
            mock.patch.object(local_conversion, "run_marker", return_value=mangled),
            mock.patch.object(local_conversion, "run_mineru", return_value=whole),
        ):
            local_conversion.convert_subject(self.view())
        pages = pdf_conversion.load_pages(self.subject, self.view().documents[0].key)
        self.assertIn("Bestandsverzeichnis", pages[1])

    def test_without_marker_nothing_runs(self):
        with mock.patch.object(local_conversion, "installed", return_value=False):
            with self.assertRaises(local_conversion.ConverterError):
                local_conversion.convert_subject(self.view())

    def test_a_failing_converter_is_reported_and_keeps_earlier_pages(self):
        make_pdf(self.lecture.dir("slides") / "Deck.pdf", ["Seite eins mit Text", "Seite zwei mit Text"])
        with (
            mock.patch.object(local_conversion, "installed", return_value=True),
            mock.patch.object(local_conversion, "CHUNK_PAGES", 1),
            mock.patch.object(local_conversion, "run_marker", side_effect=[{0: _Page("Seite eins mit Text", {})}, local_conversion.ConverterError("out of memory")]),
        ):
            report = local_conversion.convert_subject(self.view())
        self.assertEqual(report.documents[0].imported, [1])
        self.assertIn("out of memory", report.problems[0])


    def test_converting_again_keeps_a_page_that_matches_the_pdf_better(self):
        make_pdf(self.lecture.dir("slides") / "Deck.pdf", ["Kasse 900 und Bank 14100 am Stichtag", "Inventur ist eine Bestandsaufnahme"])
        view = self.view()
        pdf_conversion.import_converted(view, "[[SL01 p.1]]\nKasse 900 und Bank 14100 am Stichtag\n\n[[SL01 p.2]]\nInventur\n")
        view = self.view()
        document = view.documents[0]
        done = pdf_conversion.load_pages(self.subject, document.key)
        self.assertEqual(local_conversion.pages_to_convert(document, done), [])
        self.assertEqual(local_conversion.pages_to_convert(document, done, local_conversion.WEAK), [2])
        self.assertEqual(local_conversion.pages_to_convert(document, done, local_conversion.EVERY), [1, 2])
        marker = {0: _Page("Kasse 900 am Stichtag", {}), 1: _Page("Inventur ist eine Bestandsaufnahme", {})}
        with (
            mock.patch.object(local_conversion, "installed", return_value=True),
            mock.patch.object(local_conversion, "executable", return_value=Path("/nonexistent")),
            mock.patch.object(local_conversion, "run_marker", return_value=marker),
        ):
            report = local_conversion.convert_subject(view, redo=local_conversion.EVERY)
        pages = pdf_conversion.load_pages(self.subject, document.key)
        self.assertIn("14100", pages[1])  # the earlier version stays
        self.assertIn("Bestandsaufnahme", pages[2])  # the better new one replaces it
        self.assertIn("kept the earlier version of p.1", report.summary())

    def test_several_documents_share_one_converter_run_and_progress_covers_the_whole_run(self):
        make_pdf(self.lecture.dir("slides") / "Eins.pdf", ["Bilanz Aktiva Passiva"])
        make_pdf(self.lecture.dir("slides") / "Zwei.pdf", ["Inventur Bestandsaufnahme", "Kasse Bank Stichtag"])
        marker = {0: _Page("Bilanz Aktiva Passiva", {}), 1: _Page("Inventur Bestandsaufnahme", {}), 2: _Page("Kasse Bank Stichtag", {})}
        seen = []
        with (
            mock.patch.object(local_conversion, "installed", return_value=True),
            mock.patch.object(local_conversion, "executable", return_value=Path("/nonexistent")),
            mock.patch.object(local_conversion, "run_marker", return_value=marker) as run_marker,
        ):
            report = local_conversion.convert_subject(self.view(), progress=seen.append)
        self.assertEqual(run_marker.call_count, 1)  # the models load once for both PDFs
        self.assertEqual(sorted(len(d.imported) for d in report.documents), [1, 2])
        self.assertTrue(seen[0].text.startswith("0% of 3 pages\nMarker reads 3 pages"))
        self.assertEqual(seen[-1].fraction, 1.0)

    def test_the_time_left_reads_plainly(self):
        statuses = []
        tracker = local_conversion._Tracker(100, statuses.append)
        tracker.started -= 600  # ten minutes in
        tracker.done = 40
        tracker.show("Marker reads 40 pages", 0.5, 40)
        self.assertEqual(statuses[-1].text, "60% of 100 pages · about 7 min left\nMarker reads 40 pages")

class GpuTests(unittest.TestCase):
    def test_lm_studio_models_are_unloaded_before_a_conversion(self):
        qwen = lmstudio.Instance("qwen3.5-9b", "qwen3.5-9b", "Qwen3.5 9B", "llm", 10.7, 8192)
        with (
            mock.patch.object(lmstudio, "loaded_instances", side_effect=lambda root: [qwen] if root == "http://localhost:1234" else None),
            mock.patch.object(lmstudio, "unload") as unload,
        ):
            self.assertEqual(local_conversion.free_gpu(), ["Qwen3.5 9B"])
        unload.assert_called_once_with("http://localhost:1234", "qwen3.5-9b")

    def test_a_refused_unload_does_not_stop_the_conversion(self):
        qwen = lmstudio.Instance("q", "q", "Q", "llm", 10.7, 8192)
        with (
            mock.patch.object(lmstudio, "loaded_instances", return_value=[qwen]),
            mock.patch.object(lmstudio, "unload", side_effect=RuntimeError("busy")),
        ):
            self.assertEqual(local_conversion.free_gpu(), [])

    def test_running_out_of_gpu_memory_says_what_to_do(self):
        folder = Path(tempfile.mkdtemp())
        crash = "print('MPS command buffer execution failed: Insufficient Memory (00000008:kIOGPUCommandBufferCallbackErrorOutOfMemory)'); raise SystemExit(1)"
        with self.assertRaises(local_conversion.ConverterError) as caught:
            local_conversion._run([sys.executable, "-c", crash], folder / "x.log", None)
        self.assertIn("ran out of GPU memory", str(caught.exception))
        self.assertIn("LM Studio", str(caught.exception))


class HelperTests(unittest.TestCase):
    def test_only_processes_from_the_converters_folder_are_stopped(self):
        folder = str(local_conversion.converters_dir())
        server = mock.Mock(info={"cmdline": [f"{folder}/marker/bin/python", "-m", "surya.fast_layout.server"]})
        other = mock.Mock(info={"cmdline": ["/opt/homebrew/bin/llama-server", "-m", "qwen.gguf"]})
        fake = mock.Mock(Error=Exception, process_iter=lambda attrs: [server, other], wait_procs=lambda procs, timeout: ([], procs))
        with mock.patch.object(local_conversion, "psutil", fake):
            self.assertEqual(local_conversion.stop_helpers(), 1)
        server.terminate.assert_called_once()
        server.kill.assert_called_once()  # still alive after the wait
        other.terminate.assert_not_called()

    def test_the_activity_view_shows_converters_apart_from_the_local_ai_server(self):
        from universe.services import system_monitor

        folder = str(local_conversion.converters_dir())

        def proc(pid, name, cmdline):
            p = mock.Mock(pid=pid, info={"pid": pid, "name": name, "exe": cmdline[0], "cmdline": cmdline})
            p.cpu_percent.return_value, p.memory_info.return_value = 50.0, mock.Mock(rss=2**30)
            return p

        procs = [
            proc(1, "llama-server", ["/opt/homebrew/bin/llama-server", "-m", f"{folder}/hf/surya.gguf"]),
            proc(2, "python3.12", [f"{folder}/marker/bin/python", f"{folder}/marker/bin/marker_single"]),
            proc(3, "llama-server", ["/opt/homebrew/bin/llama-server", "-m", "qwen.gguf"]),
        ]
        monitor = system_monitor.SystemMonitor.__new__(system_monitor.SystemMonitor)
        monitor._procs = {}
        with mock.patch.object(system_monitor, "psutil", mock.Mock(process_iter=lambda attrs: procs)):
            usage = {u.name: u for u in monitor._watched_processes()}
        self.assertEqual(usage["PDF converter"].ram_gb, 2.0)
        self.assertEqual(usage["Local AI server"].ram_gb, 1.0)


if __name__ == "__main__":
    unittest.main()
