"""What Claude makes while studying, kept in UniVerse instead of a Claude document (I7):
overviews, concept maps, mnemonics, formula sheets, current affairs, and the cheat-sheet planner.

Notes are plain Markdown files under ``study/notes/<kind>/`` (an SVG next to it if there is one)
with an index ``study/notes/index.json``, so the student can open them without the app. The
cheat-sheet planner lives in ``study/cheatsheet.json``: the pages allowed, what goes on each,
which objectives each covers, and whether the student's handwritten page was checked.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime
from pathlib import Path

from ..storage import read_json, write_json
from . import practice

KINDS = ("overview", "concept_map", "mnemonic", "formula_sheet", "cheatsheet_page", "current_affairs")
MAX_MD = 200_000


def folder(subject) -> Path:
    return Path(subject.study_dir) / "notes"


def _slug(text: str) -> str:
    plain = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", plain.lower()).strip("-")[:60] or "note"


def index(subject) -> list[dict]:
    raw = read_json(folder(subject) / "index.json")
    return [n for n in (raw or {}).get("notes", []) if isinstance(n, dict)] if isinstance(raw, dict) else []


def save(subject, kind: str, title: str, md: str, svg: str = "", objectives: list | None = None, source: str = "",
         date: str = "", now: datetime | None = None) -> str:
    now = now or datetime.now()
    if kind not in KINDS:
        raise ValueError(f"kind is one of {', '.join(KINDS)}")
    if not title.strip() or not md.strip():
        raise ValueError("a note needs a title and its Markdown")
    if kind == "current_affairs" and not (source.strip() and date.strip()):
        raise ValueError("current_affairs needs the source and the date of the news")
    if svg and "<svg" not in svg[:2000].lower():
        raise ValueError("svg is the SVG document itself")
    notes = index(subject)
    slug = _slug(title)
    existing = next((n for n in notes if n["kind"] == kind and n["slug"] == slug), None)
    base = folder(subject) / kind
    base.mkdir(parents=True, exist_ok=True)
    head = f"# {title.strip()}\n\n" if not md.lstrip().startswith("#") else ""
    meta = "".join(f"\n\n_{label}: {value}_" for label, value in (("Source", source), ("Date", date)) if value.strip())
    (base / f"{slug}.md").write_text(head + md.strip()[:MAX_MD] + meta + "\n", encoding="utf-8")
    if svg:
        (base / f"{slug}.svg").write_text(svg, encoding="utf-8")
    entry = {"kind": kind, "slug": slug, "title": title.strip(), "objectives": [str(o) for o in objectives or []], "source": source.strip(),
             "date": date.strip(), "svg": bool(svg) or bool(existing and existing.get("svg")), "updated": now.isoformat(timespec="seconds")}
    notes = [n for n in notes if n is not existing] + [entry]
    write_json(folder(subject) / "index.json", {"notes": notes})
    return f"{'Updated' if existing else 'Saved'} in UniVerse: {kind}/{slug}.md" + (" with its SVG" if svg else "") + "."


def render_list(subject, kind: str = "") -> str:
    notes = [n for n in index(subject) if not kind or n["kind"] == kind]
    if not notes:
        return "No notes saved yet."
    return "\n".join(f"- {n['kind']}/{n['slug']}: {n['title']}" + (f" (objectives {', '.join(n['objectives'])})" if n["objectives"] else "") for n in notes)


def read(subject, kind: str, slug: str) -> str:
    file = folder(subject) / kind / f"{_slug(slug)}.md"
    if not file.is_file():
        raise ValueError(f"No note {kind}/{slug}. Saved: {render_list(subject)}")
    return file.read_text(encoding="utf-8")


# --- cheat-sheet planner ---------------------------------------------------------------


def cheatsheet(subject) -> dict:
    raw = read_json(Path(subject.study_dir) / "cheatsheet.json")
    data = raw if isinstance(raw, dict) else {}
    return {"pages_allowed": int(data.get("pages_allowed") or 0), "pages": [p for p in data.get("pages") or [] if isinstance(p, dict)]}


def update_cheatsheet(subject, knowledge, page: int | None = None, title: str = "", md: str = "", objectives: list | None = None,
                      checked: bool | None = None, pages_allowed: int | None = None, note: str = "") -> str:
    data = cheatsheet(subject)
    if pages_allowed is not None:
        data["pages_allowed"] = max(0, int(pages_allowed))
    if page is not None:
        page = int(page)
        if page < 1 or (data["pages_allowed"] and page > data["pages_allowed"]):
            raise ValueError(f"page is 1 to {data['pages_allowed'] or 'the number allowed'}")
        entry = next((p for p in data["pages"] if p.get("page") == page), None)
        if entry is None:
            entry = {"page": page, "title": "", "md": "", "objectives": [], "checked": False}
            data["pages"].append(entry)
        if title:
            entry["title"] = title.strip()
        if md:
            entry["md"], entry["checked"] = md.strip()[:MAX_MD], False  # new content: check the handwritten page again
        if objectives is not None:
            known = practice._active_objectives(knowledge)
            unknown = [o for o in objectives if o not in known]
            if unknown:
                raise ValueError(f"Unknown objectives: {', '.join(map(str, unknown))}")
            entry["objectives"] = list(dict.fromkeys(str(o) for o in objectives))
        if checked is not None:
            entry["checked"] = bool(checked)
        if note:
            entry["note"] = note.strip()[:500]
        data["pages"].sort(key=lambda p: p.get("page", 0))
    write_json(Path(subject.study_dir) / "cheatsheet.json", data)
    return render_cheatsheet(subject, knowledge)


def render_cheatsheet(subject, knowledge) -> str:
    data = cheatsheet(subject)
    if not (data["pages"] or data["pages_allowed"]):
        return "No cheat sheet planned. Set pages_allowed (from the exam's aids) to start."
    covered = {o for p in data["pages"] for o in p.get("objectives", [])}
    central = [k for k, o in practice._active_objectives(knowledge).items() if practice._importance(o) >= 3]
    lines = [f"Cheat sheet: {len(data['pages'])} of {data['pages_allowed'] or '?'} pages planned."]
    for p in data["pages"]:
        mark = "✅ checked" if p.get("checked") else "⬜ not checked"
        lines.append(f"- Page {p['page']}: {p.get('title') or '(no title)'}, {mark}, objectives {', '.join(p.get('objectives', [])) or 'none'}")
    missing = [k for k in central if k not in covered]
    if missing:
        lines.append(f"Central objectives on no page yet: {', '.join(missing[:30])}" + (" …" if len(missing) > 30 else ""))
    return "\n".join(lines)
