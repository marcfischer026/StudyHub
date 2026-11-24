"""The MCP server, spoken to as Claude would: JSON-RPC lines in, answers out."""

from __future__ import annotations

import io
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("UNIVERSE_DATA_DIR", tempfile.mkdtemp())

from tests.test_claude_reply import END, HEAD, OBJECTIVE, TOPIC, build_subject, jsonl  # noqa: E402

from universe import mcp_server  # noqa: E402
from universe.services import local_conversion, pdf_conversion  # noqa: E402
from universe.services.study_store import StudyStore  # noqa: E402
from universe.storage import Workspace  # noqa: E402


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.name = f"Finanzen {self.id().rsplit('.', 1)[-1]}"
        self.subject = Workspace().create_subject(self.name)
        self.lecture = self.subject.create_lecture("Woche 1")
        build_subject(self.subject, self.lecture)
        self.addCleanup(lambda: Workspace().delete_subject(self.subject))

    def rpc(self, method: str, params: dict | None = None, id: int = 1) -> dict:
        out = io.StringIO()
        mcp_server.serve(io.StringIO(json.dumps({"jsonrpc": "2.0", "id": id, "method": method, "params": params or {}}) + "\n"), out)
        return json.loads(out.getvalue())

    def call(self, tool: str, **arguments) -> tuple[str, bool]:
        result = self.rpc("tools/call", {"name": tool, "arguments": arguments})["result"]
        return "\n".join(c.get("text", "") for c in result["content"]), result["isError"]

    def test_handshake_and_tool_list(self):
        init = self.rpc("initialize", {"protocolVersion": "2025-03-26"})["result"]
        self.assertEqual(init["protocolVersion"], "2025-03-26")
        self.assertIn("tools", init["capabilities"])
        names = {t["name"] for t in self.rpc("tools/list")["result"]["tools"]}
        self.assertLessEqual({"list_subjects", "start_round", "read_material", "submit_reply", "pages_to_convert", "submit_converted"}, names)
        out = io.StringIO()
        mcp_server.serve(io.StringIO('{"jsonrpc":"2.0","method":"notifications/initialized"}\n\nnot json\n'), out)
        self.assertEqual(json.loads(out.getvalue())["error"]["code"], -32700)  # the notification got no answer

    def test_a_whole_round_without_copy_and_paste(self):
        text, error = self.call("list_subjects")
        self.assertIn(self.name, text)
        prompt, error = self.call("start_round", subject=self.name, scope="all")
        self.assertFalse(error, prompt)
        self.assertIn("submit_reply", prompt)
        export_id = re.search(r"x\d{8}-\d{4}-[0-9a-f]{4}", prompt).group()
        files = sorted(p.name for p in mcp_server._latest_export(self.subject).joinpath("attach").glob("*.md"))
        material, error = self.call("read_material", subject=self.name, file=files[-1])
        self.assertFalse(error)
        self.assertIn("[done:", material)

        head = dict(HEAD, export=export_id)
        first, error = self.call("submit_reply", subject=self.name, records=jsonl(TOPIC, head=head, end={"t": "end", "records": 1, "more": True}))
        self.assertIn("Part kept", first)
        self.assertEqual(StudyStore(self.subject).knowledge().topics, {})
        answer, error = self.call("submit_reply", subject=self.name, records=jsonl(OBJECTIVE, head=dict(head, part=2), end=END))
        self.assertFalse(error, answer)
        self.assertIn("Saved in UniVerse", answer)
        knowledge = StudyStore(self.subject).knowledge()
        self.assertTrue(knowledge.topics)
        self.assertTrue(knowledge.objectives)
        self.assertFalse(mcp_server._pending_path(self.subject).exists())
        undone, _ = self.call("undo_last_import", subject=self.name)
        self.assertIn("undone", undone)

    def pages(self, **arguments) -> list[dict]:
        return self.rpc("tools/call", {"name": "pages_to_convert", "arguments": {"subject": self.name, **arguments}})["result"]["content"]

    def ref(self) -> str:
        return next(d.ref for d in mcp_server._load(self.subject).documents if d.title.startswith("VL"))

    def test_text_pages_go_as_text_images_only_where_needed(self):
        with mock.patch.object(local_conversion, "installed", return_value=False):
            content = self.pages(max_pages=4)
            ref = self.ref()
            stamps = [c["text"] for c in content if c["type"] == "text" and c["text"].startswith(f"[[{ref}")]
            self.assertEqual(len(stamps), 4)
            self.assertEqual(len([c for c in content if c["type"] == "image"]), 2)  # page 3 has no text, page 4 a drawing
            tight = self.pages(max_pages=4, tight=True)
            self.assertEqual(len([c for c in tight if c["type"] == "image"]), 1)  # only the page without any text
            self.assertTrue(any("Mittelherkunft" in c.get("text", "") for c in content))
            markdown = f"[[{ref} p.1]]\nDie Passivseite zeigt die Mittelherkunft\n\n[[{ref} p.2]]\nDie Aktivseite zeigt die Mittelverwendung\n"
            saved, error = self.call("submit_converted", subject=self.name, markdown=markdown)
        self.assertFalse(error, saved)
        document = next(d for d in mcp_server._load(self.subject).documents if d.ref == ref)
        self.assertLessEqual({1, 2}, set(pdf_conversion.load_pages(self.subject, document.key)))

    def test_with_local_converters_claude_only_gets_what_they_got_wrong(self):
        with mock.patch.object(local_conversion, "installed", return_value=True):
            text = "\n".join(c.get("text", "") for c in self.pages())
            self.assertIn("Nothing for you", text)
            self.assertIn("on this Mac", text)
            ref = self.ref()
            self.call("submit_converted", subject=self.name, markdown=f"[[{ref} p.1]]\nGanz etwas anderes 4711\n")
            content = self.pages()
        texts = "\n".join(c.get("text", "") for c in content)
        self.assertIn(f"[[{ref} p.1]]", texts)
        self.assertIn("does not match the PDF", texts)
        self.assertIn("Ganz etwas anderes", texts)  # the earlier Markdown, to correct
        self.assertNotIn(f"[[{ref} p.2]]", texts)  # missing, so left to this Mac
        self.assertEqual([c for c in content if c["type"] == "image"], [])

    def test_converters_switched_off_hand_every_missing_page_to_claude(self):
        from universe.config import Settings, settings_path

        Settings(pdf_mode="local", local_pdf=False).save()
        self.addCleanup(settings_path().unlink)
        with mock.patch.object(local_conversion, "installed", return_value=True):
            texts = "\n".join(c.get("text", "") for c in self.pages())
        ref = self.ref()
        self.assertIn(f"[[{ref} p.1]]", texts)
        self.assertIn(f"[[{ref} p.2]]", texts)
        self.assertNotIn("leave those alone", texts)
        description = next(t for t in self.rpc("tools/list")["result"]["tools"] if t["name"] == "pages_to_convert")["description"]
        self.assertNotIn("only you can convert", description)

    def test_tight_rounds_are_smaller(self):
        prompt, error = self.call("start_round", subject=self.name, scope="all", tight=True)
        self.assertFalse(error, prompt)
        self.assertIn("tokens to read", prompt)

    def test_every_chat_starts_with_a_model_recommendation(self):
        init = self.rpc("initialize")["result"]
        self.assertIn("next_step", init["instructions"])
        with mock.patch.object(local_conversion, "installed", return_value=False):
            pages, _ = self.call("next_step", subject=self.name)
        self.assertIn("pages_to_convert", pages)
        self.assertIn("Recommended model: Sonnet", pages)  # page 3 and 4 go as images
        self.assertNotIn("Optional", pages)  # missing pages are not optional
        with mock.patch.object(local_conversion, "installed", return_value=True):  # the Mac converts them
            normal, _ = self.call("next_step", subject=self.name)
            tight, _ = self.call("next_step", subject=self.name, tight=True)
        self.assertIn("start_round", normal)
        self.assertIn("Recommended model: Opus", normal)
        self.assertIn("Recommended model: Sonnet", tight)
        self.assertIn("tight: true", tight)

    def test_fixing_pages_that_are_converted_already_is_optional(self):
        with mock.patch.object(local_conversion, "installed", return_value=True):
            self.call("submit_converted", subject=self.name, markdown=f"[[{self.ref()} p.1]]\nGanz etwas anderes 4711\n")
            text, _ = self.call("next_step", subject=self.name)
        self.assertIn("1 PDF pages", text)
        self.assertIn("Optional", text)
        self.assertIn("tokens", text)

    def test_todos_plan_every_subject_at_once(self):
        self.subject.set_exam(date="2026-01-01")  # long past, but the nearest: first
        with mock.patch.object(local_conversion, "installed", return_value=True):
            text, error = self.call("todos")
        self.assertFalse(error, text)
        self.assertTrue(text.startswith(f"## {self.name} (exam 2026-01-01)"))
        self.assertIn("Recommended model", text)

    def test_autopilot_prompt_uses_the_tools_and_saves_when_tight(self):
        names = {t["name"] for t in self.rpc("tools/list")["result"]["tools"]}
        prompt, tight = mcp_server.autopilot_prompt(), mcp_server.autopilot_prompt(tight=True)
        for tool in ("todos", "pages_to_convert", "start_round", "read_material", "submit_reply", "next_step"):
            self.assertIn(tool, prompt)
            self.assertIn(tool, names)
        self.assertNotIn("tight", prompt)
        self.assertIn("tight: true", tight)
        self.assertNotIn("weak_spot_round", tight)
        self.assertNotIn("{", prompt + tight)
        self.assertIn("Subagent", prompt)
        self.assertIn("Höchstens 3", prompt)
        self.assertIn("Keine Subagents", tight)
        self.assertNotIn("Höchstens 3", tight)

    def test_mistakes_are_answers_not_crashes(self):
        for tool, arguments in (
            ("start_round", {"subject": "Nope"}),
            ("read_material", {"subject": self.name, "file": "x.md"}),
            ("submit_reply", {"subject": self.name, "records": "hello"}),
            ("start_round", {}),
            ("no_such_tool", {}),
        ):
            with self.subTest(tool=tool):
                text, error = self.call(tool, **arguments)
                self.assertTrue(error)
                self.assertTrue(text)


if __name__ == "__main__":
    unittest.main()


class QueueTests(unittest.TestCase):
    """File A with one page Claude cannot get right, file B with 20 open pages."""

    def setUp(self):
        from tests.test_pdf_conversion import make_pdf

        self.name = f"Technik {self.id().rsplit('.', 1)[-1]}"
        self.subject = Workspace().create_subject(self.name)
        self.addCleanup(lambda: Workspace().delete_subject(self.subject))
        lecture = self.subject.create_lecture("Woche 1")
        make_pdf(lecture.dir("slides") / "A.pdf", ["Kundensegmente Stammkunden Rabattgutscheine Data Mining Marketingstrategien"])
        make_pdf(lecture.dir("slides") / "B.pdf", [f"Seite{chr(97 + n % 26)}{chr(97 + n // 26)} Inhalt Beispiel Thema{chr(97 + n)}" for n in range(20)])
        patch = mock.patch.object(local_conversion, "installed", return_value=False)
        patch.start()
        self.addCleanup(patch.stop)
        view = mcp_server._load(self.subject)
        self.a = next(d.ref for d in view.documents if d.title.startswith("A"))
        self.b = next(d.ref for d in view.documents if d.title.startswith("B"))

    def stamps(self, max_pages: int) -> list[str]:
        result = mcp_server.pages_to_convert(self.name, max_pages=max_pages)
        return re.findall(r"^\[\[(\S+ p\.\d+)\]\]", "\n".join(c.get("text", "") for c in result), re.MULTILINE)

    def fail_a(self, **options) -> str:
        return mcp_server.submit_converted(self.name, f"[[{self.a} p.1]]\nKundensegmente\n", **options)

    def open_count(self, text: str) -> int:
        return int(re.search(r"(\d+) pages are open for you", text).group(1))

    def queued(self) -> list[str]:
        return [f"{d.ref} p.{n}" for d, n, _why in mcp_server._for_claude(mcp_server._load(self.subject))[0]]

    def test_a_page_failing_twice_is_accepted_with_a_warning_and_not_served_again(self):
        self.assertNotIn("Accepted with a warning", self.fail_a())
        self.assertIn(f"{self.a} p.1", self.queued())  # one failure: still open, behind the rest
        second = self.fail_a()
        self.assertIn(f"Accepted with a warning, not served again: {self.a} p.1", second)
        self.assertNotIn(f"{self.a} p.1", self.queued())
        key = next(d.key for d in mcp_server._load(self.subject).documents if d.ref == self.a)
        self.assertEqual(pdf_conversion.claude_pages(self.subject)[key][1]["status"], pdf_conversion.ACCEPTED_WITH_WARNING)

    def test_a_better_earlier_submission_is_kept(self):
        mcp_server.submit_converted(self.name, f"[[{self.a} p.1]]\nKundensegmente Stammkunden Rabattgutscheine\n")
        self.fail_a()
        key = next(d.key for d in mcp_server._load(self.subject).documents if d.ref == self.a)
        self.assertIn("Stammkunden", pdf_conversion.load_pages(self.subject, key)[1])

    def test_accept_partial_accepts_at_once(self):
        self.assertIn("Accepted with a warning", self.fail_a(accept_partial=True))
        self.assertNotIn(f"{self.a} p.1", self.stamps(10))

    def test_batches_fill_across_files_and_tried_pages_come_last(self):
        self.fail_a()
        batch = self.stamps(10)
        self.assertEqual(len(batch), 10)
        self.assertTrue(all(s.startswith(self.b) for s in batch), batch)
        everything = mcp_server._for_claude(mcp_server._load(self.subject))[0]
        self.assertEqual((everything[-1][0].ref, everything[-1][1]), (self.a, 1))

    def test_a_submit_never_raises_the_open_count(self):
        before = self.open_count("\n".join(c.get("text", "") for c in mcp_server.pages_to_convert(self.name, max_pages=1)))
        first = self.open_count(self.fail_a())
        second = self.open_count(self.fail_a())
        self.assertLessEqual(first, before)
        self.assertLessEqual(second, first)
        records = pdf_conversion.claude_pages(self.subject)
        self.assertEqual(sum(len(pages) for pages in records.values()), 1)  # one record per page, however often sent

    def test_image_pages_also_carry_the_text_layer(self):
        with mock.patch.object(mcp_server, "_needs_image", return_value=True):
            result = mcp_server.pages_to_convert(self.name, max_pages=1)
        texts = "\n".join(c.get("text", "") for c in result)
        self.assertTrue(any(c["type"] == "image" for c in result))
        self.assertIn("Text layer (may include text hidden under figures)", texts)
        self.assertIn("Rabattgutscheine", texts)


class SkipAndHiddenTextTests(QueueTests):
    """The rest of the stuck-page report: skipping, distinct pages per batch, hidden text."""

    def test_max_pages_gives_distinct_pages(self):
        batch = self.stamps(5)
        self.assertEqual(len(batch), 5)
        self.assertEqual(len(set(batch)), 5)

    def test_two_failures_let_other_pages_through_and_the_count_drops(self):
        before = len(self.queued())
        self.fail_a()
        self.fail_a()
        self.assertNotIn(f"{self.a} p.1", self.stamps(10))
        self.assertLess(len(self.queued()), before)

    def test_skip_page_takes_it_out_and_todos_names_it(self):
        self.assertIn(f"{self.a} p.1", self.queued())
        answer = mcp_server.skip_page(self.name, f"[[{self.a} p.1]]", "2940 is not on the page")
        self.assertIn("Skipped", answer)
        self.assertNotIn(f"{self.a} p.1", self.queued())
        self.assertIn(f"Skipped, keeping their earlier conversion: {self.a} p.1 (2940 is not on the page)", mcp_server.todos())

    def test_skip_page_rejects_an_unknown_page(self):
        with self.assertRaises(mcp_server.ToolError):
            mcp_server.skip_page(self.name, f"[[{self.a} p.99]]")
        with self.assertRaises(mcp_server.ToolError):
            mcp_server.skip_page(self.name, "irgendwas")


class HiddenTextTests(unittest.TestCase):
    def test_text_under_a_white_box_is_not_checked(self):
        import pymupdf

        from universe.services import pdf_tools

        doc = pymupdf.open()
        page = doc.new_page()
        page.insert_text((50, 60), "Gewinn- und Verlustkonto Umsatz 1500")
        page.insert_text((400, 600), "Saldo 2940")
        page.draw_rect(pymupdf.Rect(390, 580, 520, 610), color=None, fill=(1, 1, 1))
        page.insert_text((400, 700), "Summe 777")  # drawn after the box: visible
        visible = pdf_tools.visible_text(page)
        self.assertNotIn("2940", visible)
        self.assertIn("777", visible)
        self.assertIn("2940", pdf_tools.hidden_text(page))
        check = pdf_conversion.check_page(visible, "Gewinn- und Verlustkonto\nUmsatz 1500\nSumme 777", 1)
        self.assertNotIn("numbers missing", check.describe())
        self.assertEqual(mcp_server._where_numbers(page, ("2940",)), "2940 bottom right (covered by a shape)")

    def test_text_on_a_coloured_box_stays_visible(self):
        import pymupdf

        from universe.services import pdf_tools

        doc = pymupdf.open()
        page = doc.new_page()
        page.draw_rect(pymupdf.Rect(40, 40, 200, 70), color=None, fill=(0.9, 0.9, 1))  # a background, drawn first
        page.insert_text((50, 60), "Saldo 2940")
        self.assertIn("2940", pdf_tools.visible_text(page))
        self.assertEqual(pdf_tools.hidden_text(page), "")
