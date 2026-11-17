"""UniVerse as an MCP server: Claude reads the export and writes its reply back, no copy & paste.

    .venv/bin/python -m universe.mcp_server        # speaks MCP over stdin/stdout

Claude Desktop (or Claude Code) starts it as a local connector. The tools are the same steps as
the Claude tab, through the same functions: ``start_round`` writes the export and hands back the
prompt, ``read_material`` the files, ``submit_reply`` sends the JSON Lines through
``claude_reply``'s checks into the study store and answers with what to fix, so Claude can fix it
in the same conversation. ``pages_to_convert`` / ``submit_converted`` replace the Gemini/Copilot
step for PDFs: Claude sees the page images and writes the Markdown itself.

No SDK: the protocol is JSON-RPC 2.0, one message per line, and this file needs nothing beyond
what the app already has. stdout belongs to the protocol, so anything printed goes to stderr.
"""

from __future__ import annotations

import contextlib
import json
import sys
import traceback
from pathlib import Path
from typing import Callable

PROTOCOL = "2025-06-18"
CHUNK = 100_000  # characters per read_material call; a tool result much bigger gets cut by clients
PAGES_PER_CALL = 5  # page images per pages_to_convert call
MAX_PAGES_PER_CALL = 10
PENDING_FILE = "mcp reply parts.jsonl"  # parts of a reply with "more":true, until the last one arrives

REPLY_NOTE = """

---
You are connected to UniVerse through tools, so there is no file to download and no code block to paste.
Read every file with read_material (subject "{subject}", the names listed below; long files come in chunks,
keep reading with next_offset until it says done). Then send your JSON Lines with submit_reply, exactly the
format above. Send it in parts of at most about 10,000 tokens: each part starts with its head record and ends
with an end record, "more":true for all but the last. When submit_reply answers with a fix request or missing
pages, do what it says and submit again, until it reports no errors.

Files: {files}"""

TUTOR_NOTE = """

---
You are connected to UniVerse through tools. Send the JSON Lines with submit_reply (subject "{subject}")
instead of a code block, and fix what it reports."""

CONVERT_NOTE = """

---
You are connected to UniVerse through tools. The pages above are images of the PDF; the stamp of each page
is given before its image, as the PDF itself has none. Send the Markdown, every page starting with its stamp,
with submit_converted (subject "{subject}"). Then call pages_to_convert again for the next pages."""


class ToolError(Exception):
    """Shown to Claude as the tool's answer, marked as an error."""


# --- the steps ---------------------------------------------------------------


def _workspace():
    from .storage import Workspace

    return Workspace()


def _subject(name: str):
    subject = _workspace().subject(name)
    if subject is None:
        names = ", ".join(s.name for s in _workspace().subjects()) or "none yet"
        raise ToolError(f'No subject called "{name}". Subjects: {names}.')
    return subject


def _load(subject):
    from .professors import ProfessorStore
    from .services.subject_model import load_subject

    return load_subject(subject, ProfessorStore())


def list_subjects() -> str:
    from .services.study_store import StudyStore

    lines = []
    for subject in _workspace().subjects():
        knowledge = StudyStore(subject).knowledge()
        lectures = subject.lectures()
        exam = subject.exam.get("date") or "no exam date"
        lines.append(
            f"- {subject.name}: {len(lectures)} lectures ({', '.join(l.name for l in lectures) or 'none'}), "
            f"{len(knowledge.objectives)} objectives, {len(knowledge.questions)} questions, exam: {exam}"
        )
    return "\n".join(lines) or "No subjects yet. Create one in UniVerse first."


def _latest_export(subject) -> Path:
    from .services.claude_export import _FOLDER

    folders = sorted(p for p in subject.claude_dir.iterdir() if p.is_dir() and _FOLDER.match(p.name)) if subject.claude_dir.exists() else []
    if not folders:
        raise ToolError("No export yet for this subject: call start_round first.")
    return folders[-1]


def start_round(subject: str, scope: str = "next", lecture: str = "", include_side_talk: bool = False, long_context: bool = False) -> str:
    from .services import claude_export
    from .services.study_store import StudyStore

    if scope not in ("next", "all", "lecture"):
        raise ToolError('scope is "next", "all" or "lecture".')
    target = _subject(subject)
    view = _load(target)
    store = StudyStore(target)
    if scope == "lecture":
        found = view.lecture(lecture) or next((l for l in view.lectures if l.name == lecture), None)
        if found is None:
            raise ToolError(f'No lecture "{lecture}" in {target.name}: give its name or ref, e.g. L03.')
        lecture = found.ref
    budget = claude_export.LONG_BUDGET if long_context else claude_export.CHAT_BUDGET
    knowledge = store.knowledge()
    plan = claude_export.plan_export(view, knowledge, scope, lecture, budget, include_side_talk, store.events())
    result = claude_export.write_export(view, plan, knowledge, store.events())
    _pending_path(target).unlink(missing_ok=True)  # parts of an older round do not belong to this one
    files = ", ".join(f"{p.name} ({p.stat().st_size // 1000} kB)" for p in result.attach)
    warnings = "".join(f"\n(UniVerse: {w})" for w in plan.warnings)
    return result.prompt + REPLY_NOTE.format(subject=target.name, files=files) + warnings


def read_material(subject: str, file: str, offset: int = 0) -> str:
    folder = _latest_export(_subject(subject)) / "attach"
    path = folder / Path(file).name
    if not path.is_file():
        names = ", ".join(p.name for p in sorted(folder.glob("*.md")))
        raise ToolError(f'No file "{file}" in the latest export. Files: {names}.')
    text = path.read_text(encoding="utf-8")
    offset = max(0, int(offset))
    chunk = text[offset : offset + CHUNK]
    end = offset + len(chunk)
    tail = f"\n\n[done: end of {path.name}]" if end >= len(text) else f"\n\n[more: call read_material again with offset {end}, {len(text) - end} characters left]"
    return chunk + tail


def _pending_path(subject) -> Path:
    return subject.claude_dir / PENDING_FILE


def _issues(checked) -> str:
    lines = [f"- {i.level} line {i.line} {i.record}: {i.message}" for i in checked.issues[:40]]
    if len(checked.issues) > 40:
        lines.append(f"- … and {len(checked.issues) - 40} more.")
    return "\n".join(lines)


def submit_reply(subject: str, records: str) -> str:
    from .services.claude_reply import check_reply, follow_up_prompt, parse_reply, repair_prompt
    from .services.study_store import StudyStore

    target = _subject(subject)
    pending = _pending_path(target)
    parsed = parse_reply(records)
    if not parsed.records:
        raise ToolError("No records in this: send JSON Lines, one record per line, starting with a head record.")
    if not parsed.finished and not parsed.truncated:  # a part that ends with "more":true
        pending.parent.mkdir(parents=True, exist_ok=True)
        with pending.open("a", encoding="utf-8") as out:
            out.write(records.rstrip("\n") + "\n")
        return f"Part kept ({len(parsed.records)} records). Send the next part; the last one ends with \"more\":false."
    text = (pending.read_text(encoding="utf-8") if pending.exists() else "") + records
    parsed = parse_reply(text)
    view = _load(target)
    store = StudyStore(target)
    checked = check_reply(parsed, view, store.known_ids())
    summary = store.merge(checked, text, view)
    pending.unlink(missing_ok=True)
    out = ["Saved in UniVerse.", summary.describe()]
    if checked.issues:
        out += ["", f"{len(checked.errors)} errors, {len(checked.warnings)} warnings:", _issues(checked)]
    for request in (repair_prompt(checked), follow_up_prompt(checked)):
        if request:
            out += ["", "Next, from UniVerse:", request]
    if not checked.errors and not checked.uncovered:
        out += ["", "Nothing left to fix. The student sees the result in UniVerse (reopen the subject if it is open)."]
    return "\n".join(out)


def weak_spot_round(subject: str, kind: str = "questions") -> str:
    from .services import claude_export
    from .services.study_store import StudyStore

    target = _subject(subject)
    store = StudyStore(target)
    knowledge = store.knowledge()
    if not knowledge.objectives:
        raise ToolError("This subject has no objectives yet: do a start_round first.")
    build = {"questions": claude_export.tutor_questions_prompt, "session": claude_export.tutor_session_prompt}.get(kind)
    if build is None:
        raise ToolError('kind is "questions" or "session".')
    return build(_load(target), knowledge, store.events()) + TUTOR_NOTE.format(subject=target.name)


def _missing_pages(view) -> list[tuple[object, int]]:
    from .services import pdf_conversion

    missing = []
    for document in view.documents:
        if document.excluded:
            continue
        done = pdf_conversion.load_pages(view.subject, document.key)
        missing += [(document, n) for n in range(1, document.page_count + 1) if n not in done]
    return missing


def pages_to_convert(subject: str, max_pages: int = PAGES_PER_CALL) -> list[dict]:
    from .services import api_mode, pdf_conversion

    target = _subject(subject)
    missing = _missing_pages(_load(target))
    if not missing:
        return [_text("Every page of this subject is converted already.")]
    count = max(1, min(int(max_pages), MAX_PAGES_PER_CALL))
    document = missing[0][0]
    pages = [n for d, n in missing if d is document][:count]
    first, last = pages[0], pages[-1]
    content = [_text(pdf_conversion.PROMPT)]
    images = api_mode._page_images(document, first, last)
    for number, url in zip(range(first, last + 1), images):
        if number not in pages:
            continue
        content.append(_text(pdf_conversion.stamp(document.ref, number)))
        content.append({"type": "image", "mimeType": "image/jpeg", "data": url.split(",", 1)[1]})
    left = len(missing) - len(pages)
    content.append(_text(CONVERT_NOTE.format(subject=target.name) + f"\n{left} pages of {target.name} are left after these."))
    return content


def submit_converted(subject: str, markdown: str) -> str:
    from .services import pdf_conversion

    target = _subject(subject)
    report = pdf_conversion.import_converted(_load(target), markdown)
    left = len(_missing_pages(_load(target)))
    return f"{report.summary()}\n{left} pages still to convert." + ("" if left else " All done.")


def undo_last_import(subject: str) -> str:
    from .services.study_store import StudyStore

    return "The last import is undone." if StudyStore(_subject(subject)).undo_last_import() else "Nothing to undo."


# --- MCP ---------------------------------------------------------------------

_SUBJECT = {"type": "string", "description": "The subject's name, as list_subjects shows it."}

TOOLS: dict[str, tuple[Callable, str, dict, list[str]]] = {
    "list_subjects": (list_subjects, "The student's subjects in UniVerse, with lectures, objectives, questions and exam date.", {}, []),
    "start_round": (
        start_round,
        "Starts a study round for a subject, like Export in the Claude tab: writes the Markdown export and returns the full "
        "prompt with the instructions and the file names. Follow that prompt; read the files with read_material and send "
        "the reply with submit_reply.",
        {
            "subject": _SUBJECT,
            "scope": {"type": "string", "enum": ["next", "all", "lecture"], "description": "next: what has not been processed yet (default); all; one lecture."},
            "lecture": {"type": "string", "description": "For scope lecture: its name or ref, e.g. L03."},
            "include_side_talk": {"type": "boolean", "description": "Also send lines sorted out as side talk, to check them."},
            "long_context": {"type": "boolean", "description": "Plan for a long-context conversation instead of a normal chat."},
        },
        ["subject"],
    ),
    "read_material": (
        read_material,
        "One file of the latest export, in chunks of 100,000 characters. Keep calling with next offset until it says done.",
        {"subject": _SUBJECT, "file": {"type": "string", "description": "A file name start_round listed."}, "offset": {"type": "integer", "description": "Where to continue, 0 at first."}},
        ["subject", "file"],
    ),
    "submit_reply": (
        submit_reply,
        "Sends JSON Lines records (the reply format of the prompt) into UniVerse. Parts ending with \"more\":true are kept "
        "until the last part arrives; then everything is checked against the material and saved. Answers with what was "
        "saved and what to fix or add next.",
        {"subject": _SUBJECT, "records": {"type": "string", "description": "JSON Lines: head record, records, end record."}},
        ["subject", "records"],
    ),
    "weak_spot_round": (
        weak_spot_round,
        "A prompt for new questions on the student's weakest topics (kind questions), or for an interactive tutor session "
        "(kind session), from their practice history. The answer goes back with submit_reply.",
        {"subject": _SUBJECT, "kind": {"type": "string", "enum": ["questions", "session"]}},
        ["subject"],
    ),
    "pages_to_convert": (
        pages_to_convert,
        "The next PDF pages that have no Markdown yet, as images with their stamps and the conversion rules. Convert them "
        "and send the Markdown with submit_converted. Do this before start_round when pages are unconverted.",
        {"subject": _SUBJECT, "max_pages": {"type": "integer", "description": f"Pages per call, 1 to {MAX_PAGES_PER_CALL}, default {PAGES_PER_CALL}."}},
        ["subject"],
    ),
    "submit_converted": (
        submit_converted,
        "Saves Markdown for PDF pages; every page starts with its stamp, like [[SL04 p.12]]. Each page is checked against the PDF's own text.",
        {"subject": _SUBJECT, "markdown": {"type": "string"}},
        ["subject", "markdown"],
    ),
    "undo_last_import": (undo_last_import, "Undoes the last submit_reply for a subject, like Undo in the Claude tab.", {"subject": _SUBJECT}, ["subject"]),
}


def _text(text: str) -> dict:
    return {"type": "text", "text": text}


def _tool_list() -> list[dict]:
    return [
        {"name": name, "description": description, "inputSchema": {"type": "object", "properties": properties, "required": required}}
        for name, (_, description, properties, required) in TOOLS.items()
    ]


def call_tool(name: str, arguments: dict) -> dict:
    if name not in TOOLS:
        return {"content": [_text(f"Unknown tool {name}.")], "isError": True}
    function, _, properties, required = TOOLS[name]
    missing = [key for key in required if key not in arguments]
    if missing:
        return {"content": [_text(f"Missing: {', '.join(missing)}.")], "isError": True}
    try:
        with contextlib.redirect_stdout(sys.stderr):
            result = function(**{key: value for key, value in arguments.items() if key in properties})
    except ToolError as exc:
        return {"content": [_text(str(exc))], "isError": True}
    except Exception as exc:  # the student's data stays as it was; Claude sees what broke
        traceback.print_exc(file=sys.stderr)
        return {"content": [_text(f"UniVerse failed: {type(exc).__name__}: {exc}")], "isError": True}
    return {"content": result if isinstance(result, list) else [_text(result)], "isError": False}


def handle(message: dict) -> dict | None:
    """One JSON-RPC message in, the answer out; None for notifications."""
    method = message.get("method")
    if "id" not in message:
        return None
    params = message.get("params") or {}
    if method == "initialize":
        result = {
            "protocolVersion": params.get("protocolVersion") or PROTOCOL,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "universe", "version": "1.0"},
            "instructions": "UniVerse is the student's study app. Start with list_subjects. Convert unconverted PDF pages "
            "with pages_to_convert, then start_round, read every file, and send the reply with submit_reply until it is clean.",
        }
    elif method == "tools/list":
        result = {"tools": _tool_list()}
    elif method == "tools/call":
        result = call_tool(str(params.get("name")), params.get("arguments") or {})
    elif method == "ping":
        result = {}
    else:
        return {"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32601, "message": f"Unknown method {method}"}}
    return {"jsonrpc": "2.0", "id": message["id"], "result": result}


def serve(stdin=None, stdout=None) -> None:
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    for line in stdin:
        if not line.strip():
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            answer = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        else:
            answer = handle(message) if isinstance(message, dict) else None
        if answer is not None:
            stdout.write(json.dumps(answer, ensure_ascii=False) + "\n")
            stdout.flush()


if __name__ == "__main__":
    protocol = sys.stdout
    sys.stdout = sys.stderr  # a library printing at import time would break the protocol
    serve(sys.stdin, protocol)
