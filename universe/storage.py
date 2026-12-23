"""Subject / lecture workspace on disk.

Layout::

    ~/.universe_data/Subjects/<Subject>/
        subject.json
        .index/                      LanceDB vector store for the subject
        exams/                       PDFs imported as past exams, shared by all lectures
        exercises/                   PDFs imported as tasks / exercise sheets, shared by all lectures
        converted/                   Markdown made from the PDFs, here or by Gemini or Copilot (see pdf_conversion.py)
        claude/                      .md exports for Claude, one folder per export (see claude_export.py)
        study/                       what came back from Claude and the learning history (see study_store.py)
        Lectures/<Lecture>/
            lecture.json
            notes.md                 Markdown notes with [▶ HH:MM:SS] stamps
            notes.anchors.json       hidden per-paragraph context: audio time, open PDF page
            audio/                   recordings ("BWL 2026-10-28 15.30.wav") and imported audio,
                                     plus "<recording>.timeline.json": clock time at start and after each pause
                                     and "<recording>.slides.json": which PDF page was open when
            slides/                  PDFs imported as slides
            transcripts/             whisper.cpp output (*.json, *.txt)
            figures/                 graphics clipped from PDFs into the notes (PNG + JSON with
                                     source, text and tables, which the Claude export uses)

``"archived": true`` in subject.json or lecture.json puts it in the sidebar's Archive: out of the way and
out of the to-dos, but nothing is moved or deleted, and an archived lecture still counts for its subject's exports.

``Subjects/.deleted/`` keeps what was deleted, see recently_deleted.py.

Every PDF folder may hold a ``tags.json``: {"file.pdf": ["Past exam", "Important"]}. A file
without an entry has just the type tag of its folder, so older data needs no migration.
Tag colours are in ``subject.json`` ("document_tags"). An ``imported.json`` next to it keeps each
PDF's SHA-256 as imported, so importing the same file again is noticed after notes were written on it.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from . import config

LECTURE_SUBDIRS = ("audio", "slides", "transcripts", "figures")
SUBJECT_SUBDIRS = ("exams", "exercises")
AUDIO_SUFFIXES = {".wav", ".mp3", ".m4a", ".ogg", ".flac"}
DOC_TYPES = {"slides": "Slides", "exams": "Past exam", "exercises": "Task"}  # PDF folder -> its type tag
TAGS_FILE = "tags.json"
IMPORTS_FILE = "imported.json"  # PDF name -> SHA-256 of the file as imported: writing on a page changes its bytes
TAG_PALETTE = {
    "Red": "#e5484d",
    "Orange": "#f76b15",
    "Yellow": "#f5c518",
    "Green": "#30a46c",
    "Teal": "#12a594",
    "Blue": "#3A72A8",  # the app's accent, so "Slides" chips don't compete with it
    "Purple": "#8e4ec6",
    "Pink": "#e93d82",
    "Grey": "#8b8d98",
}
TYPE_TAG_COLORS = {"Slides": TAG_PALETTE["Blue"], "Past exam": TAG_PALETTE["Red"], "Task": TAG_PALETTE["Orange"]}

_UNSAFE = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
# Names written by UniVerse before recordings were named "<abbr> <date> <time>".
_LEGACY_RECORDING = re.compile(r"recording_(\d{8}_\d{6})")
# "<abbr> 2026-10-28 15.30" or "... (2)": UniVerse's own recording names.
_RECORDING_NAME = re.compile(r"(?P<abbr>.*\S) (?P<when>\d{4}-\d{2}-\d{2} \d{2}\.\d{2})(?: \(\d+\))?")
# Date and time in other names, e.g. Voice Memos' "20261022 101500".
_COMPACT_TIME = re.compile(r"(?<!\d)(\d{8})[ _-](\d{6})(?!\d)")
# Words skipped when building an abbreviation from initials.
_FILLER_WORDS = {
    "einführung", "grundlagen", "in", "ins", "im", "in die", "der", "die", "das", "des", "und", "zur", "zum",
    "von", "für", "an", "am", "introduction", "intro", "to", "into", "of", "the", "and", "for", "a", "an",
}


def abbreviate(name: str) -> str:
    """Short subject code for file names: "Einführung ins BWL" → "BWL",
    "Corporate Finance" → "CF", "Mikroökonomie" → "MIKR"."""
    words = re.findall(r"\w+", name)
    acronyms = [w for w in words if len(w) >= 2 and w.isupper() and w.isalpha()]
    if acronyms:
        return acronyms[0][:6]
    meaningful = [w for w in words if w.lower() not in _FILLER_WORDS] or words
    if not meaningful:
        return "REC"
    if len(meaningful) == 1:
        return meaningful[0][:4].upper()
    return "".join(w[0] for w in meaningful[:4]).upper()


def safe_name(name: str) -> str:
    """Turn a user-facing name into a folder name, keeping it readable."""
    cleaned = _UNSAFE.sub("_", name).strip().strip(".")
    cleaned = re.sub(r"\s+", " ", cleaned)
    if not cleaned:
        raise ValueError("Name must contain at least one usable character.")
    return cleaned[:120]


def read_json(path: Path) -> dict:
    """Empty for a file that is missing, no longer parses, or holds something else: every sidecar is an object."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def atomic_write_text(path: Path, text: str) -> None:
    """Write through a temp file in the same folder, so a crash never leaves half a file."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(text)
            out.flush()
            os.fsync(out.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _set_aside_if_broken(path: Path) -> None:
    """A file that no longer parses may still be repaired by hand: the next write must not wipe it."""
    try:
        raw = path.read_bytes()
        if raw.strip() and not isinstance(json.loads(raw), dict):
            raise ValueError
    except OSError:
        pass
    except ValueError:
        path.replace(path.with_name(f"{path.stem}.broken-{datetime.now():%Y%m%d-%H%M%S}{path.suffix}"))


def write_json(path: Path, data: dict) -> None:
    _set_aside_if_broken(path)
    atomic_write_text(path, json.dumps(data, indent=2, ensure_ascii=False))


def recording_time(path: Path) -> datetime:
    """When a recording was made: from its name if UniVerse (or Voice Memos) named
    it, else the file's modification time. Used to keep recordings in order."""
    match = _RECORDING_NAME.fullmatch(path.stem)
    if match:
        return datetime.strptime(match.group("when"), "%Y-%m-%d %H.%M")
    for pattern, fmt in ((_LEGACY_RECORDING, "%Y%m%d_%H%M%S"), (_COMPACT_TIME, "%Y%m%d %H%M%S")):
        found = pattern.search(path.stem)
        if found:
            try:
                return datetime.strptime(" ".join(found.groups()) if pattern is _COMPACT_TIME else found.group(1), fmt)
            except ValueError:
                pass
    try:
        return datetime.fromtimestamp(path.stat().st_mtime)
    except OSError:
        return datetime.min


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def timeline_path(audio: Path) -> Path:
    return audio.with_name(f"{audio.stem}.timeline.json")


def slides_path(audio: Path) -> Path:
    return audio.with_name(f"{audio.stem}.slides.json")


def _sidecars(audio: Path) -> list[Path]:
    """Files next to a recording that belong to it."""
    return [timeline_path(audio), slides_path(audio)]


def write_slide_marks(audio: Path, marks: list[dict]) -> None:
    """``[{"offset": seconds, "doc": folder, "pdf": name, "page": n}, …]``: each page turn while recording."""
    write_json(slides_path(audio), {"marks": marks})


def read_slide_marks(audio: Path) -> list[dict]:
    marks = read_json(slides_path(audio)).get("marks", [])
    return sorted((m for m in marks if isinstance(m, dict) and "offset" in m), key=lambda m: m["offset"])


def write_timeline(audio: Path, points: list[tuple[float, datetime]]) -> None:
    write_json(timeline_path(audio), {"points": [{"offset": round(o, 2), "at": at.isoformat()} for o, at in points]})


def read_timeline(audio: Path) -> list[tuple[float, datetime]]:
    """``(seconds into the file, clock time)`` at the start and at each resume after a
    pause — pauses are not in the audio. Without a saved timeline (older or imported
    recordings) the start comes from the name, and pauses are unknown."""
    try:
        points = [(float(p["offset"]), datetime.fromisoformat(p["at"])) for p in read_json(timeline_path(audio)).get("points", [])]
    except (KeyError, TypeError, ValueError):
        points = []
    return sorted(points) or [(0.0, recording_time(audio))]


def clock_time(audio: Path, offset: float, timeline: list[tuple[float, datetime]] | None = None) -> datetime:
    """The time of day at ``offset`` seconds into a recording."""
    points = timeline or read_timeline(audio)
    base_offset, base_at = max((p for p in points if p[0] <= offset), default=points[0], key=lambda p: p[0])
    return base_at + timedelta(seconds=offset - base_offset)


def pauses(timeline: list[tuple[float, datetime]]) -> list[tuple[float, datetime, datetime]]:
    """``(offset, paused at, resumed at)`` for each pause in a recording."""
    found = []
    for (o1, at1), (o2, at2) in zip(timeline, timeline[1:]):
        paused_at = at1 + timedelta(seconds=o2 - o1)
        if at2 > paused_at:
            found.append((o2, paused_at, at2))
    return found


@dataclass(frozen=True)
class Document:
    """A PDF of a lecture or subject. ``folder`` says where it is stored (and is what
    note links name); what kind of document it is, is up to its tags."""

    path: Path
    folder: str  # a key of DOC_TYPES
    lecture: str = ""  # the lecture it belongs to; empty: the whole subject

    @property
    def tags(self) -> list[str]:
        saved = read_json(self.path.parent / TAGS_FILE).get(self.path.name)
        if isinstance(saved, list):
            return [t for t in saved if isinstance(t, str)]
        return [DOC_TYPES[self.folder]]

    def set_tags(self, tags: list[str]) -> None:
        sidecar = self.path.parent / TAGS_FILE
        saved = read_json(sidecar)
        saved[self.path.name] = list(dict.fromkeys(tags))
        write_json(sidecar, saved)

    def forget(self) -> None:
        """Drop what is remembered about a deleted file, so a later one of the same name starts fresh."""
        for name in (TAGS_FILE, IMPORTS_FILE):
            sidecar = self.path.parent / name
            saved = read_json(sidecar)
            if saved.pop(self.path.name, None) is not None:
                write_json(sidecar, saved)

    @property
    def types(self) -> list[str]:
        return [t for t in DOC_TYPES.values() if t in self.tags]

    @property
    def type_label(self) -> str:
        return " / ".join(self.types) or "Document"

    @property
    def unit(self) -> str:
        return "slide" if DOC_TYPES["slides"] in self.types else "page"


def _documents(folder: Path, kind: str, lecture: str = "") -> list[Document]:
    return [Document(pdf, kind, lecture) for pdf in _pdfs(folder)]


def file_digest(path: Path) -> str:
    """SHA-256 of the file's bytes: same digest, same file, whatever it is called."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _pdfs(folder: Path) -> list[Path]:
    return sorted(p for p in folder.iterdir() if p.suffix.lower() == ".pdf" and p.is_file())


def _uid(owner: "Lecture | Subject", prefix: str) -> str:
    uid = owner.meta.get("uid")
    if not uid:
        uid = f"{prefix}{uuid.uuid4().hex[:12]}"
        owner.update_meta(uid=uid)
    return uid


@dataclass(frozen=True)
class Lecture:
    subject: "Subject"
    path: Path

    @property
    def name(self) -> str:
        return self.meta.get("name", self.path.name)

    @property
    def meta(self) -> dict:
        return read_json(self.path / "lecture.json")

    def update_meta(self, **changes) -> None:
        meta = self.meta
        meta.update(changes)
        write_json(self.path / "lecture.json", meta)

    @property
    def uid(self) -> str:
        """Stable id: survives renaming the lecture. Older lectures get theirs on first use."""
        return _uid(self, "l_")

    @property
    def archived(self) -> bool:
        return self.meta.get("archived") is True

    def set_archived(self, archived: bool) -> None:
        self.update_meta(archived=archived)

    @property
    def professor_id(self) -> str:
        """Lecture-level professor, falling back to the subject default."""
        return self.meta.get("professor_id") or self.subject.professor_id

    def dir(self, kind: str) -> Path:
        if kind not in LECTURE_SUBDIRS:
            raise ValueError(f"Unknown lecture folder: {kind}")
        path = self.path / kind
        path.mkdir(exist_ok=True)
        return path

    @property
    def notes_path(self) -> Path:
        return self.path / "notes.md"

    def read_notes(self) -> str:
        return self.notes_path.read_text(encoding="utf-8") if self.notes_path.exists() else ""

    def write_notes(self, markdown: str) -> None:
        atomic_write_text(self.notes_path, markdown)

    def read_anchors(self) -> list[dict]:
        """``[{"text": paragraph, "audio": stem, "t": seconds, "doc": kind, "pdf": name, "page": n}, …]``
        in note order; every key but "text" is optional."""
        return read_json(self.path / "notes.anchors.json").get("anchors", [])

    def write_anchors(self, anchors: list[dict]) -> None:
        write_json(self.path / "notes.anchors.json", {"anchors": anchors})

    def add_figure(self, png: bytes, source: dict) -> Path:
        """Store a graphic clipped from a PDF. ``source`` (pdf, page, text, tables, …)
        is kept next to it as JSON. Returns the PNG path."""
        folder = self.dir("figures")
        name = Path(source["pdf"]).stem if source.get("pdf") else source.get("name") or "figure"
        stem = re.sub(r"[^\w.-]+", "-", f"{name}-p{source['page']}" if source.get("page") else name).strip("-") or "figure"
        path, n = folder / f"{stem}.png", 2  # no spaces: Markdown image links break on them
        while path.exists():
            path, n = folder / f"{stem}-{n}.png", n + 1
        path.write_bytes(png)
        write_json(path.with_suffix(".json"), source)
        return path

    def figure_source(self, png: Path) -> dict:
        return read_json(png.with_suffix(".json"))

    def pdfs(self) -> list[Path]:
        return _pdfs(self.dir("slides"))

    def documents(self) -> list[Document]:
        return _documents(self.dir("slides"), "slides", self.name)

    def audio_files(self) -> list[Path]:
        """In the order they were recorded, so the newest recording is last."""
        files = [p for p in self.dir("audio").iterdir() if p.suffix.lower() in AUDIO_SUFFIXES]
        return sorted(files, key=lambda p: (recording_time(p), p.name))

    def new_recording_path(self, when: datetime | None = None) -> Path:
        """``audio/BWL 2026-10-28 15.30.wav`` — subject abbreviation, date, time."""
        when = when or datetime.now()
        base = f"{safe_name(self.subject.short_name)} {when:%Y-%m-%d %H.%M}"
        path, n = self.dir("audio") / f"{base}.wav", 2
        while path.exists():
            path, n = self.dir("audio") / f"{base} ({n}).wav", n + 1
        return path

    def rename_audio(self, audio: Path, new_stem: str) -> Path:
        """Rename a recording together with its transcripts."""
        target = audio.with_name(new_stem + audio.suffix)
        if target.exists() or (self.dir("transcripts") / f"{new_stem}.json").exists():
            raise FileExistsError(f"{target.name} already exists.")
        audio.rename(target)
        for old, new in zip(_sidecars(audio), _sidecars(target)):
            if old.exists():
                old.rename(new)
        transcripts = self.dir("transcripts")
        txt = transcripts / f"{audio.stem}.txt"
        if txt.exists():
            txt.rename(transcripts / f"{new_stem}.txt")
        js = transcripts / f"{audio.stem}.json"
        if js.exists():
            data = read_json(js)
            data["audio"] = target.name
            write_json(transcripts / f"{new_stem}.json", data)
            js.unlink()
        anchors = self.read_anchors()
        if any(a.get("audio") == audio.stem for a in anchors):  # note lines must keep finding their moment
            self.write_anchors([a | {"audio": new_stem} if a.get("audio") == audio.stem else a for a in anchors])
        return target

    def audio_bundle(self, audio: Path) -> list[Path]:
        """The recording and the transcript files made from it — what deleting it removes."""
        transcripts = self.dir("transcripts")
        extra = [transcripts / f"{audio.stem}{suffix}" for suffix in (".json", ".txt")] + _sidecars(audio)
        return [audio, *(p for p in extra if p.exists())]

    def move_audio(self, audio: Path, target: "Lecture") -> Path:
        """Move a recording and its transcripts to another lecture.

        A recording UniVerse named after this subject ("BWL 2026-10-28 15.30")
        takes the target subject's abbreviation, so names keep saying where it
        belongs. Returns the new path."""
        if target.path == self.path:
            return audio
        match = _RECORDING_NAME.fullmatch(audio.stem)
        if match and match.group("abbr") == safe_name(self.subject.short_name):
            stem = target.new_recording_path(recording_time(audio)).stem
            if audio.suffix.lower() != ".wav":  # new_recording_path de-duplicates .wav names only
                stem = _free_stem(target.dir("audio"), stem, audio.suffix)
        else:
            stem = _free_stem(target.dir("audio"), audio.stem, audio.suffix)
        new_audio = target.dir("audio") / f"{stem}{audio.suffix}"
        shutil.move(str(audio), str(new_audio))
        for old, new in zip(_sidecars(audio), _sidecars(new_audio)):
            if old.exists():
                shutil.move(str(old), str(new))
        source, dest = self.dir("transcripts"), target.dir("transcripts")
        txt = source / f"{audio.stem}.txt"
        if txt.exists():
            shutil.move(str(txt), str(dest / f"{stem}.txt"))
        js = source / f"{audio.stem}.json"
        if js.exists():
            data = read_json(js)
            data["audio"] = new_audio.name
            write_json(dest / f"{stem}.json", data)
            js.unlink()
        return new_audio

    def migrate_recording_names(self) -> bool:
        """Rename old ``recording_YYYYMMDD_HHMMSS`` files to the readable scheme.
        Returns True if anything was renamed."""
        changed = False
        for audio in self.audio_files():
            match = _LEGACY_RECORDING.fullmatch(audio.stem)
            if match:
                when = datetime.strptime(match.group(1), "%Y%m%d_%H%M%S")
                self.rename_audio(audio, self.new_recording_path(when).stem)
                changed = True
        return changed

    def transcripts(self) -> list[Path]:
        """whisper.cpp JSON transcripts, one per audio file, in recording order."""
        audio = {p.stem: p for p in self.audio_files()}
        return sorted(
            self.dir("transcripts").glob("*.json"),
            key=lambda t: (recording_time(audio.get(t.stem, t)), t.name),
        )

    def import_file(self, source: Path, kind: str) -> Path:
        """Copy an external file (PDF, audio) into this lecture."""
        return import_file(source, self.dir(kind))


def import_file(source: Path, folder: Path) -> Path:
    """Copy ``source`` into ``folder``, adding " (1)", " (2)"… if the name is taken. A stem counts
    as taken whatever its suffix: a recording's transcript goes by the stem alone."""
    target = folder / source.name
    stem, suffix, n = target.stem, target.suffix, 1
    taken = {path.stem for path in folder.iterdir()}
    while target.stem in taken:
        target = target.with_name(f"{stem} ({n}){suffix}")
        n += 1
    shutil.copy2(source, target)
    if target.suffix.lower() == ".pdf":  # so a second import is recognised even after notes were written onto it
        write_json(folder / IMPORTS_FILE, read_json(folder / IMPORTS_FILE) | {target.name: file_digest(target)})
    return target


def _free_stem(folder: Path, stem: str, suffix: str) -> str:
    """``stem``, or ``stem (2)``, ``stem (3)``… — whichever is not taken in ``folder``."""
    candidate, n = stem, 2
    while (folder / f"{candidate}{suffix}").exists():
        candidate, n = f"{stem} ({n})", n + 1
    return candidate


@dataclass(frozen=True)
class Subject:
    path: Path

    @property
    def name(self) -> str:
        return self.meta.get("name", self.path.name)

    @property
    def meta(self) -> dict:
        return read_json(self.path / "subject.json")

    def update_meta(self, **changes) -> None:
        meta = self.meta
        meta.update(changes)
        write_json(self.path / "subject.json", meta)

    @property
    def uid(self) -> str:
        return _uid(self, "s_")

    @property
    def professor_id(self) -> str:
        return self.meta.get("professor_id", "")

    @property
    def archived(self) -> bool:
        return self.meta.get("archived") is True

    def set_archived(self, archived: bool) -> None:
        self.update_meta(archived=archived)

    @property
    def exam(self) -> dict:
        """``{"date": "2027-02-12", "duration_min": 90, "aids": "…", "notes": "…"}``; every key optional."""
        saved = self.meta.get("exam")
        return saved if isinstance(saved, dict) else {}

    def set_exam(self, **changes) -> None:
        self.update_meta(exam={k: v for k, v in (self.exam | changes).items() if v not in ("", None, 0)})

    @property
    def excluded_documents(self) -> set[str]:
        """Keys of documents left out of exports, e.g. a deck filed under the wrong course."""
        saved = self.meta.get("excluded_documents")
        return set(saved) if isinstance(saved, list) else set()

    def set_document_excluded(self, key: str, excluded: bool) -> None:
        keys = self.excluded_documents
        (keys.add if excluded else keys.discard)(key)
        self.update_meta(excluded_documents=sorted(keys))

    @property
    def study_dir(self) -> Path:
        path = self.path / "study"
        path.mkdir(exist_ok=True)
        return path

    @property
    def converted_dir(self) -> Path:
        path = self.path / "converted"
        path.mkdir(exist_ok=True)
        return path

    @property
    def claude_dir(self) -> Path:
        path = self.path / "claude"
        path.mkdir(exist_ok=True)
        return path

    @property
    def short_name(self) -> str:
        """Abbreviation used in recording file names; set by the user or derived from the name."""
        return self.meta.get("short_name") or abbreviate(self.name)

    def dir(self, kind: str) -> Path:
        if kind not in SUBJECT_SUBDIRS:
            raise ValueError(f"Unknown subject folder: {kind}")
        path = self.path / kind
        path.mkdir(exist_ok=True)
        return path

    def documents(self) -> list[Document]:
        """The documents of the whole subject, not of one lecture."""
        return [doc for kind in SUBJECT_SUBDIRS for doc in _documents(self.dir(kind), kind)]

    def copies_of(self, source: Path) -> list[Document]:
        """Documents of this subject (any lecture) with the same content as ``source``:
        as they were imported, or as they are now. Files of another size are not read."""
        size, digest, imported = source.stat().st_size, "", {}
        found = []
        for doc in [d for lec in self.lectures() for d in lec.documents()] + self.documents():
            folder = doc.path.parent
            if folder not in imported:
                imported[folder] = read_json(folder / IMPORTS_FILE)
            recorded = imported[folder].get(doc.path.name)
            same_size = doc.path.stat().st_size == size
            if not recorded and not same_size:
                continue
            digest = digest or file_digest(source)
            if recorded == digest or (same_size and file_digest(doc.path) == digest):
                found.append(doc)
        return found

    def tag_colors(self) -> dict[str, str]:
        """Every tag of this subject with its colour; the type tags are always there."""
        saved = self.meta.get("document_tags")
        return TYPE_TAG_COLORS | (saved if isinstance(saved, dict) else {})

    def set_tag_color(self, tag: str, color: str) -> None:
        self.update_meta(document_tags=self.meta.get("document_tags", {}) | {tag: color})

    def delete_tag(self, tag: str) -> None:
        """Take a tag off every document of the subject and forget it. Files stay."""
        for doc in [d for lec in self.lectures() for d in lec.documents()] + self.documents():
            if tag in doc.tags:
                doc.set_tags([t for t in doc.tags if t != tag])
        self.update_meta(document_tags={k: v for k, v in self.meta.get("document_tags", {}).items() if k != tag})

    @property
    def lectures_dir(self) -> Path:
        path = self.path / "Lectures"
        path.mkdir(exist_ok=True)
        return path

    @property
    def index_dir(self) -> Path:
        return self.path / ".index"

    def lectures(self) -> list[Lecture]:
        found = [Lecture(self, p) for p in self.lectures_dir.iterdir() if (p / "lecture.json").exists()]
        return sorted(found, key=lambda lec: (lec.meta.get("created", ""), lec.name))

    def active_lectures(self) -> list[Lecture]:
        """The lectures not archived: what the sidebar lists and the to-dos look at."""
        return [lec for lec in self.lectures() if not lec.archived]

    def lecture(self, name: str) -> Lecture | None:
        path = self.lectures_dir / safe_name(name)
        return Lecture(self, path) if (path / "lecture.json").exists() else None

    def create_lecture(self, name: str, professor_id: str = "") -> Lecture:
        path = self.lectures_dir / safe_name(name)
        if path.exists():
            raise FileExistsError(f"Lecture '{name}' already exists in {self.name}.")
        path.mkdir(parents=True)
        for sub in LECTURE_SUBDIRS:
            (path / sub).mkdir()
        write_json(path / "lecture.json", {"name": name, "created": _now(), "professor_id": professor_id})
        (path / "notes.md").write_text(f"# {name}\n\n", encoding="utf-8")
        return Lecture(self, path)

    def rename_lecture(self, lecture: Lecture, new_name: str) -> Lecture:
        target = self.lectures_dir / safe_name(new_name)
        if target.exists() and target != lecture.path:
            raise FileExistsError(f"Lecture '{new_name}' already exists.")
        lecture.path.rename(target)
        moved = Lecture(self, target)
        moved.update_meta(name=new_name)
        return moved

    def delete_lecture(self, lecture: Lecture) -> None:
        """It stays in Recently Deleted for a while."""
        from . import recently_deleted

        recently_deleted.delete_lecture(lecture)


class Workspace:
    """All subjects under the data root."""

    def __init__(self, root: Path | None = None):
        self.root = root or config.subjects_dir()
        self.root.mkdir(parents=True, exist_ok=True)

    def subjects(self) -> list[Subject]:
        found = [Subject(p) for p in self.root.iterdir() if (p / "subject.json").exists()]
        return sorted(found, key=lambda s: s.name.lower())

    def active_subjects(self) -> list[Subject]:
        """The subjects not archived, e.g. a past semester's courses."""
        return [s for s in self.subjects() if not s.archived]

    def subject(self, name: str) -> Subject | None:
        path = self.root / safe_name(name)
        return Subject(path) if (path / "subject.json").exists() else None

    def create_subject(self, name: str, description: str = "", professor_id: str = "") -> Subject:
        path = self.root / safe_name(name)
        if path.exists():
            raise FileExistsError(f"Subject '{name}' already exists.")
        (path / "Lectures").mkdir(parents=True)
        write_json(
            path / "subject.json",
            {"name": name, "description": description, "created": _now(), "professor_id": professor_id},
        )
        return Subject(path)

    def rename_subject(self, subject: Subject, new_name: str) -> Subject:
        target = self.root / safe_name(new_name)
        if target.exists() and target != subject.path:
            raise FileExistsError(f"Subject '{new_name}' already exists.")
        subject.path.rename(target)
        moved = Subject(target)
        moved.update_meta(name=new_name)
        return moved

    def delete_subject(self, subject: Subject) -> None:
        """It stays in Recently Deleted for a while."""
        from . import recently_deleted

        recently_deleted.delete_subject(subject)
