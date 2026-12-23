"""What was deleted in UniVerse, kept for a while so it can come back.

Each deletion is a folder ``Subjects/.deleted/<time>-<id>/`` with ``entry.json`` (what it was and
where it belongs) and ``files/``. It is on the same disk as the originals, so deleting and restoring
only rename. After KEEP_DAYS the files go on to the macOS Trash: UniVerse itself never destroys them.

Subjects and lectures are remembered by their stable id, so a document finds its lecture again even
when that was renamed in the meantime.
"""

from __future__ import annotations

import shutil
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from .storage import IMPORTS_FILE, TAGS_FILE, Document, Lecture, Subject, Workspace, read_json, write_json

FOLDER = ".deleted"
KEEP_DAYS = 30
DOCUMENT, RECORDING, LECTURE, SUBJECT, PROFESSOR = "document", "recording", "lecture", "subject", "professor"


class RestoreError(Exception):
    """Why something cannot come back right now, in words for the user."""


@dataclass(frozen=True)
class Entry:
    path: Path
    data: dict

    @property
    def kind(self) -> str:
        return self.data.get("kind", "")

    @property
    def name(self) -> str:
        return self.data.get("name", "")

    @property
    def deleted(self) -> datetime:
        return datetime.fromisoformat(self.data["deleted"])

    @property
    def where(self) -> str:
        names = [self.data.get(owner, {}).get("name", "") for owner in ("subject", "lecture")]
        return " › ".join(name for name in names if name)

    def files(self) -> list[tuple[str, Path]]:
        """(folder it was in, where it is kept now) for everything still there."""
        listed = [(f["dir"], self.path / "files" / f["dir"] / f["name"]) for f in self.data["files"]]
        return [(folder, path) for folder, path in listed if path.exists()]

    def days_left(self, now: datetime | None = None) -> int:
        return max(0, KEEP_DAYS - ((now or datetime.now()) - self.deleted).days)


# --- deleting ---------------------------------------------------------------


def delete_document(doc: Document, subject: Subject, lecture: Lecture | None) -> Entry:
    """``lecture`` is the one ``doc`` belongs to, None for a document of the whole subject."""
    remembered = {}
    for key, sidecar in (("tags", TAGS_FILE), ("digest", IMPORTS_FILE)):
        saved = read_json(doc.path.parent / sidecar).get(doc.path.name)
        if saved is not None:
            remembered[key] = saved
    entry = _keep(DOCUMENT, doc.path.name, subject, lecture, [(doc.folder, doc.path)], **remembered)
    doc.forget()
    return entry


def delete_recording(lecture: Lecture, audio: Path) -> Entry:
    """The recording with its transcript and sidecars."""
    files = [(path.parent.name, path) for path in lecture.audio_bundle(audio)]
    return _keep(RECORDING, audio.stem, lecture.subject, lecture, files, stem=audio.stem)


def delete_lecture(lecture: Lecture) -> Entry:
    return _keep(LECTURE, lecture.name, lecture.subject, None, [("", lecture.path)])


def delete_subject(subject: Subject) -> Entry:
    return _keep(SUBJECT, subject.name, None, None, [("", subject.path)], root=subject.path.parent)


def delete_professor(profile: Path, name: str, root: Path) -> Entry:
    return _keep(PROFESSOR, name, None, None, [("", profile)], root=root, home=str(profile.parent))


def _keep(kind: str, name: str, subject: Subject | None, lecture: Lecture | None, files: list[tuple[str, Path]],
          root: Path | None = None, **extra) -> Entry:
    now = datetime.now()
    root = root or subject.path.parent
    path = root / FOLDER / f"{now:%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:8]}"
    data = {
        "kind": kind,
        "name": name,
        "deleted": now.isoformat(timespec="seconds"),
        "files": [{"dir": folder, "name": source.name} for folder, source in files],
        **{key: {"uid": owner.uid, "name": owner.name} for key, owner in (("subject", subject), ("lecture", lecture)) if owner},
        **extra,
    }
    path.mkdir(parents=True)
    write_json(path / "entry.json", data)  # first: a crash in the middle leaves nothing unaccounted for
    try:
        _move_all([(source, path / "files" / folder / source.name) for folder, source in files])
    except OSError:
        shutil.rmtree(path)  # everything is back in its place, only the entry is left
        raise
    return Entry(path, data)


def _move_all(moves: list[tuple[Path, Path]]) -> None:
    """All or nothing."""
    done = []
    try:
        for source, target in moves:
            target.parent.mkdir(parents=True, exist_ok=True)
            source.rename(target)
            done.append((source, target))
    except OSError:
        for source, target in reversed(done):
            target.rename(source)
        raise


# --- looking and restoring --------------------------------------------------


def entries(root: Path) -> list[Entry]:
    """Newest first."""
    found = []
    for path in (root / FOLDER).glob("*/entry.json"):
        entry = Entry(path.parent, read_json(path))
        try:
            if entry.deleted and entry.files():
                found.append(entry)
        except (KeyError, TypeError, ValueError):  # not written by UniVerse, or damaged: leave it alone
            continue
    return sorted(found, key=lambda e: (e.deleted, e.path.name), reverse=True)


def restore(entry: Entry, workspace: Workspace) -> Subject | Lecture | None:
    """Put it back where it belongs; a name taken since then gets a number.
    Returns the lecture or subject it is in now (None for a professor)."""
    if entry.kind == PROFESSOR:
        home = Path(entry.data["home"])
        if any((home / path.name).exists() for _folder, path in entry.files()):
            raise RestoreError(f"The profile “{entry.name}” exists already.")
        _put_back(entry, [(path, home / path.name) for _folder, path in entry.files()])
        return None
    if entry.kind == SUBJECT:
        return _restore_folder(entry, workspace.root, Subject)
    subject = _owner(workspace.subjects(), entry, "subject")
    if entry.kind == LECTURE:
        return _restore_folder(entry, subject.lectures_dir, lambda path: Lecture(subject, path))
    lecture = _owner(subject.lectures(), entry, "lecture") if entry.data.get("lecture") else None
    owner = lecture or subject

    files = entry.files()
    old = entry.data.get("stem") or Path(entry.name).stem
    stem, n = old, 2
    while any((owner.dir(folder) / f"{stem}{path.name[len(old):]}").exists() for folder, path in files):
        stem, n = f"{old} ({n})", n + 1
    moves = [(path, owner.dir(folder) / f"{stem}{path.name[len(old):]}") for folder, path in files]
    _put_back(entry, moves)
    for _source, target in moves:
        if entry.kind == DOCUMENT:
            for key, sidecar in (("tags", TAGS_FILE), ("digest", IMPORTS_FILE)):
                if key in entry.data:
                    write_json(target.parent / sidecar, read_json(target.parent / sidecar) | {target.name: entry.data[key]})
        elif stem != old and target.parent.name == "transcripts" and target.suffix == ".json":
            audio = next((t.name for _s, t in moves if t.parent.name == "audio" and t.suffix != ".json"), "")
            write_json(target, read_json(target) | {"audio": audio})
    return owner


def _owner(candidates: list, entry: Entry, key: str):
    known = entry.data[key]
    for owner in candidates:
        if owner.meta.get("uid") == known["uid"]:
            return owner
    raise RestoreError(f"“{entry.name}” belongs to the {key} “{known['name']}”, which is deleted. Restore that first.")


def _restore_folder(entry: Entry, parent: Path, make: Callable):
    _folder, source = entry.files()[0]
    target, n = parent / source.name, 2
    while target.exists():
        target, n = parent / f"{source.name} ({n})", n + 1
    _put_back(entry, [(source, target)])
    restored = make(target)
    if n > 2:
        restored.update_meta(name=f"{entry.name} ({n - 1})")
    return restored


def _put_back(entry: Entry, moves: list[tuple[Path, Path]]) -> None:
    _move_all(moves)
    shutil.rmtree(entry.path)


# --- letting go -------------------------------------------------------------


def discard(entry: Entry, trash: Callable[[str], bool]) -> bool:
    """Hand the files to the macOS Trash. False if it refused one; that one stays here."""
    if not all([trash(str(path)) for _folder, path in entry.files()]):
        return False
    shutil.rmtree(entry.path)
    return True


def discard_expired(root: Path, trash: Callable[[str], bool], now: datetime | None = None) -> int:
    limit = (now or datetime.now()) - timedelta(days=KEEP_DAYS)
    return sum(discard(entry, trash) for entry in entries(root) if entry.deleted <= limit)
