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

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("UNIVERSE_DATA_DIR", tempfile.mkdtemp())

from tests.test_claude_reply import END, HEAD, OBJECTIVE, TOPIC, build_subject, jsonl  # noqa: E402

from universe import mcp_server  # noqa: E402
from universe.services import pdf_conversion  # noqa: E402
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

    def test_pdf_pages_come_as_images_and_go_back_as_markdown(self):
        result = self.rpc("tools/call", {"name": "pages_to_convert", "arguments": {"subject": self.name, "max_pages": 2}})["result"]
        images = [c for c in result["content"] if c["type"] == "image"]
        self.assertEqual(len(images), 2)
        self.assertEqual(images[0]["mimeType"], "image/jpeg")
        stamps = [c["text"] for c in result["content"] if c["type"] == "text" and c["text"].startswith("[[")]
        ref = stamps[0][2:].split()[0]
        markdown = f"[[{ref} p.1]]\nDie Passivseite zeigt die Mittelherkunft\n\n[[{ref} p.2]]\nDie Aktivseite zeigt die Mittelverwendung\n"
        saved, error = self.call("submit_converted", subject=self.name, markdown=markdown)
        self.assertFalse(error, saved)
        view = mcp_server._load(self.subject)
        document = next(d for d in view.documents if d.ref == ref)
        self.assertEqual(sorted(pdf_conversion.load_pages(self.subject, document.key)), [1, 2])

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
