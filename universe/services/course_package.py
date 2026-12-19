"""Course packages (R1): process a lecture once, then share it, instead of everyone running the
same slides and transcripts through an AI again.

What may travel, and what never does:

* **Derived** (always in the package): topics, objectives, questions, guides, what the lecturer
  stressed (``said``), conflicts, the exam model, exam facts, the lecturer's rules (F1), key terms
  and confusable pairs. Quotes from a source that may not be shared are blanked; the id stays.
* **Raw** (only with the source's own ``share`` flag): converted slide text and sorted
  transcripts. Every source starts ``private``. ``course_only`` and ``allowed`` both travel in a
  course package; ``allowed`` would also be fine outside the course. PDFs and audio never travel:
  the receivers have their own copies of the slides from the course page, and a recording of
  words not spoken in public must not be passed on without consent (§ 201 StGB).
* **Private, never in a package:** the learning profile, answers and recall, own notes and
  handwritten scans, presence minutes, tutor chats, the study plan.

The lecturer's consent is a field of the package (``consent``): set it only after asking. Without
it, the package carries no raw transcript at all, whatever the flags say.

A package is a zip file ``<name>.universe``: ``manifest.json`` (format, course, version, the
SHA-256 of every file, the sources and their flags) and the files under ``derived/`` and ``raw/``.
Importing one merges it into a subject: new things are added, changed things replaced, the
receiver's own data is not touched. Re-importing a newer version reports what changed.
"""

from __future__ import annotations

import copy
import hashlib
import json
import zipfile
from datetime import datetime
from pathlib import Path

from ..professors import ProfessorProfile, ProfessorStore
from ..storage import read_json, safe_name, write_json
from . import didactics, exam_facts, lecturer_profile

FORMAT = "universe.package/1"
SUFFIX = ".universe"
SHARE = ("private", "course_only", "allowed")
SHARING_FILE = "sharing.json"
IMPORTS_FILE = "packages.json"
DERIVED_PARTS = ("topics", "objectives", "questions", "guides", "said", "conflicts", "aliases", "exam_model", "doc_notes")
PRIVATE_QUESTION_KEYS = ("suspended",)  # the receiver decides what to suspend


# --- the share flags, per source ---------------------------------------------------------


def sharing_path(subject) -> Path:
    return Path(subject.study_dir) / SHARING_FILE


def sharing(subject) -> dict:
    raw = read_json(sharing_path(subject))
    raw = raw if isinstance(raw, dict) else {}
    return {
        "sources": {k: v for k, v in (raw.get("sources") or {}).items() if v in SHARE},
        "course": raw.get("course") if isinstance(raw.get("course"), dict) else {},
        "consent": raw.get("consent") if isinstance(raw.get("consent"), dict) else {},
        "version": int(raw.get("version") or 0),
    }


def _save_sharing(subject, data: dict) -> None:
    write_json(sharing_path(subject), data)


def share_of(subject, key: str) -> str:
    return sharing(subject)["sources"].get(key, "private")


def set_share(subject, key: str, share: str) -> None:
    if share not in SHARE:
        raise ValueError(f"share is one of {', '.join(SHARE)}")
    data = sharing(subject)
    if share == "private":
        data["sources"].pop(key, None)
    else:
        data["sources"][key] = share
    _save_sharing(subject, data)


def set_course(subject, **course) -> None:
    """institution, course, semester, lecturer: what the package belongs to."""
    data = sharing(subject)
    data["course"].update({k: str(v).strip() for k, v in course.items() if v is not None})
    _save_sharing(subject, data)


def set_consent(subject, given: bool, by: str = "", note: str = "") -> None:
    """The lecturer's consent to share raw transcripts and slide text. Set only after asking."""
    data = sharing(subject)
    data["consent"] = {"given": bool(given), "by": by.strip(), "note": note.strip(), "at": datetime.now().isoformat(timespec="seconds")}
    _save_sharing(subject, data)


def sources(view) -> list[dict]:
    """Every source of the subject with its flag: documents (by content key) and recordings."""
    flags = sharing(view.subject)["sources"]
    found = []
    for document in view.documents:
        found.append({"key": document.key, "kind": "document", "ref": document.ref, "name": document.path.name,
                      "share": flags.get(document.key, "private")})
    for lecture in view.lectures:
        for recording in lecture.recordings:
            found.append({"key": recording.uid, "kind": "recording", "ref": recording.ref, "name": f"{lecture.name} · {recording.stem}",
                          "lecture": lecture.uid, "share": flags.get(recording.uid, "private")})
    return found


# --- export ------------------------------------------------------------------------------


def _shareable(source: dict, allowed: set[str]) -> bool:
    """A cited source whose text may travel: a shared document or recording. Own notes never."""
    kind = source.get("kind")
    if kind == "page":
        return source.get("doc") in allowed
    if kind == "line":
        return source.get("rec") in allowed
    return False


def _scrub(value, allowed: set[str]):
    """Blanks quotes from sources that may not travel; ids and labels stay so the item stays checkable."""
    if isinstance(value, list):
        out = []
        for item in value:
            if isinstance(item, dict) and item.get("kind") == "note":
                continue  # the student's own notes: private
            out.append(_scrub(item, allowed))
        return out
    if isinstance(value, dict):
        out = {k: _scrub(v, allowed) for k, v in value.items() if not (isinstance(v, dict) and v.get("kind") == "note")}
        if "kind" in out and "quote" in out and not _shareable(out, allowed):
            out["quote"] = ""
        if "signals" in out and isinstance(out["signals"], list):
            out["signals"] = [s for s in out["signals"] if not str(s).startswith("notes:")]
        return out
    return value


def derived(subject, knowledge, allowed: set[str]) -> dict:
    """The knowledge to share, without anything personal."""
    out = {}
    for part in DERIVED_PARTS:
        value = copy.deepcopy(getattr(knowledge, part, None))
        if part == "questions" and isinstance(value, dict):
            for question in value.values():
                for key in PRIVATE_QUESTION_KEYS:
                    question.pop(key, None)
        out[part] = _scrub(value, allowed)
    return out


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _transcript_files(lecture, stem: str) -> list[Path]:
    folder = lecture.lecture.dir("transcripts") if hasattr(lecture, "lecture") else None
    if folder is None:
        return []
    return [p for p in (folder / f"{stem}.json", folder / f"{stem}.txt") if p.exists()]


def build(subject, view, knowledge, professors: ProfessorStore | None = None) -> tuple[dict, dict[str, bytes]]:
    """(manifest, files) of a package of the subject as it stands."""
    info = sharing(subject)
    consent = bool(info["consent"].get("given"))
    listed = sources(view)
    raw_ok = {s["key"] for s in listed if s["share"] != "private" and (s["kind"] == "document" or consent)}
    files: dict[str, bytes] = {}

    def put(name: str, value) -> None:
        files[name] = json.dumps(value, ensure_ascii=False, indent=1).encode("utf-8")

    put("derived/knowledge.json", derived(subject, knowledge, raw_ok))
    put("derived/lecturer_profiles.json", read_json(lecturer_profile.path(subject)) or {})
    put("derived/exam_facts.json", exam_facts.stored(subject))
    stored = didactics.stored(subject)
    put("derived/didactics.json", {k: stored.get(k) for k in ("terms", "confusables", "kinds", "visual") if stored.get(k)})
    store = professors or ProfessorStore()
    lecturers = []
    for professor in view.professors:
        if (found := store.get(professor.profile.id)) is not None:
            lecturers.append(found.__dict__)
    put("derived/lecturers.json", lecturers)
    registry = read_json(Path(subject.study_dir) / "ids.json") or {}
    put("derived/ids.json", registry)
    lectures = []
    for lecture in view.lectures:
        lectures.append({"uid": lecture.uid, "name": lecture.name, "date": lecture.date, "professor_id": lecture.lecture.professor_id})
        for recording in lecture.recordings:
            if recording.uid not in raw_ok:
                continue
            for path in _transcript_files(lecture, recording.stem):
                files[f"raw/transcripts/{lecture.uid}/{path.name}"] = path.read_bytes()
    put("derived/lectures.json", lectures)
    for document in view.documents:
        if document.key not in raw_ok:
            continue
        converted = next(iter(sorted(Path(subject.converted_dir).glob(f"*.{document.key}.md"))), None)
        if converted is not None:
            files[f"raw/converted/{converted.name}"] = converted.read_bytes()
    version = info["version"] + 1
    manifest = {
        "format": FORMAT,
        "subject": view.name,
        "subject_uid": view.uid,
        "course": info["course"],
        "consent": info["consent"] or {"given": False},
        "version": version,
        "created": datetime.now().isoformat(timespec="seconds"),
        "sources": [{k: s[k] for k in ("key", "kind", "ref", "name", "share")} | {"raw": s["key"] in raw_ok} for s in listed],
        "files": {name: _digest(data) for name, data in sorted(files.items())},
    }
    return manifest, files


def export(subject, view, knowledge, target: Path, professors: ProfessorStore | None = None) -> dict:
    """Writes the package; returns its manifest. Each export raises the version by one."""
    manifest, files = build(subject, view, knowledge, professors)
    target = Path(target)
    if target.suffix != SUFFIX:
        target = target.with_suffix(SUFFIX)
    target.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=1))
        for name, data in sorted(files.items()):
            z.writestr(name, data)
    data = sharing(subject)
    data["version"] = manifest["version"]
    _save_sharing(subject, data)
    manifest["path"] = str(target)
    return manifest


def summary(manifest: dict) -> str:
    raw = [s for s in manifest.get("sources", []) if s.get("raw")]
    private = [s for s in manifest.get("sources", []) if s.get("share") == "private"]
    consent = manifest.get("consent") or {}
    return (f"{manifest.get('subject')} v{manifest.get('version')}: derived content (objectives, questions, exam signals, "
            f"lecturer rules) plus the text of {len(raw)} shared source{'s' * (len(raw) != 1)}; {len(private)} private "
            f"source{'s' * (len(private) != 1)} left out. Lecturer consent: {'yes' if consent.get('given') else 'not given (no transcripts)'}.")


# --- import ------------------------------------------------------------------------------


class PackageError(ValueError):
    pass


def read(path: Path) -> tuple[dict, dict[str, bytes]]:
    """Opens a package and checks every file against its hash."""
    try:
        with zipfile.ZipFile(path) as z:
            manifest = json.loads(z.read("manifest.json"))
            if manifest.get("format") != FORMAT:
                raise PackageError(f"Not a UniVerse course package ({manifest.get('format')!r}).")
            files = {}
            for name, digest in (manifest.get("files") or {}).items():
                if name.startswith("/") or ".." in Path(name).parts:
                    raise PackageError(f"Unsafe path in the package: {name}")
                data = z.read(name)
                if _digest(data) != digest:
                    raise PackageError(f"{name} does not match its hash: the package is damaged or was changed.")
                files[name] = data
    except (zipfile.BadZipFile, KeyError, json.JSONDecodeError) as exc:
        raise PackageError(f"Not a readable package: {exc}") from exc
    return manifest, files


def _json(files: dict, name: str, default):
    try:
        return json.loads(files[name]) if name in files else default
    except json.JSONDecodeError:
        return default


def _merge_dict(mine: dict, theirs: dict, kind: str, changes: dict) -> dict:
    out = dict(mine or {})
    for key, item in (theirs or {}).items():
        if key not in out:
            changes["added"].append(f"{kind} {key}")
        elif out[key] != item:
            changes["changed"].append(f"{kind} {key}")
            if isinstance(out[key], dict) and isinstance(item, dict) and kind == "question":
                item = {**item, **{k: out[key][k] for k in PRIVATE_QUESTION_KEYS if k in out[key]}}  # keep the receiver's own
        out[key] = item
    return out


def install(path: Path, workspace, store_for, professors: ProfessorStore | None = None, subject_name: str = "") -> dict:
    """Imports a package into a subject of that name (created if missing). ``store_for(subject)`` gives
    its StudyStore. Returns {subject, version, added, changed, files}."""
    manifest, files = read(Path(path))
    name = subject_name or manifest.get("subject") or Path(path).stem
    subject = workspace.subject(name) or workspace.create_subject(name)
    changes: dict = {"added": [], "changed": [], "files": 0}
    # lecturers first: lectures and rules refer to their ids
    store = professors or ProfessorStore()
    for raw in _json(files, "derived/lecturers.json", []):
        if isinstance(raw, dict) and raw.get("id") and store.get(raw["id"]) is None:
            store.save(ProfessorProfile(**{k: v for k, v in raw.items() if k in ProfessorProfile.__dataclass_fields__}))
    # lectures keep the sender's ids, so every source in the knowledge still points at its lecture
    by_uid = {lecture.uid: lecture for lecture in subject.lectures()}
    for entry in _json(files, "derived/lectures.json", []):
        uid = entry.get("uid")
        if not uid or uid in by_uid:
            continue
        lecture_name = entry.get("name") or uid
        existing = next((lec for lec in subject.lectures() if lec.name == lecture_name and not lec.meta.get("uid")), None)
        lecture = existing or subject.create_lecture(lecture_name if not any(lec.name == lecture_name for lec in subject.lectures()) else f"{lecture_name} ({uid[-4:]})",
                                                     entry.get("professor_id") or "")
        lecture.update_meta(uid=uid)
        by_uid[uid] = lecture
        changes["added"].append(f"lecture {lecture_name}")
    # the id numbers: unknown keys keep the sender's number where it is free, so "SL04" means the same
    ids_path = Path(subject.study_dir) / "ids.json"
    mine = read_json(ids_path) or {}
    for kind, numbers in (_json(files, "derived/ids.json", {}) or {}).items():
        own = mine.setdefault(kind, {})
        used = set(own.values())
        for key, number in numbers.items():
            if key not in own:
                own[key] = number if number not in used else max(used | {0}) + 1
                used.add(own[key])
    write_json(ids_path, mine)
    # raw text: converted slides and transcripts
    for name, data in files.items():
        if name.startswith("raw/converted/"):
            target = Path(subject.converted_dir) / Path(name).name
        elif name.startswith("raw/transcripts/"):
            parts = Path(name).parts
            lecture = by_uid.get(parts[2])
            if lecture is None:
                continue
            target = lecture.dir("transcripts") / parts[3]
        else:
            continue
        if not target.exists() or target.read_bytes() != data:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            changes["files"] += 1
    # derived knowledge: merged by id, the receiver's attempts, notes and plan untouched
    study = store_for(subject)
    theirs = _json(files, "derived/knowledge.json", {})

    def apply(knowledge) -> None:
        for part in DERIVED_PARTS:
            value = theirs.get(part)
            if value is None:
                continue
            current = getattr(knowledge, part, None)
            if isinstance(value, dict) and part != "exam_model":
                setattr(knowledge, part, _merge_dict(current or {}, value, part.rstrip("s"), changes))
            elif isinstance(value, list):
                known = [json.dumps(x, sort_keys=True) for x in current or []]
                added = [x for x in value if json.dumps(x, sort_keys=True) not in known]
                if added:
                    changes["added"].append(f"{len(added)} {part}")
                setattr(knowledge, part, list(current or []) + added)
            elif value and value != current:
                changes["changed" if current else "added"].append(part)
                setattr(knowledge, part, value)

    study._change(apply)
    # the lecturer's rules and exam facts: the receiver's own confirmed values win
    _merge_sidecar(lecturer_profile.path(subject), _json(files, "derived/lecturer_profiles.json", {}), changes, "lecturer rule")
    _merge_sidecar(exam_facts.path(subject), _json(files, "derived/exam_facts.json", {}), changes, "exam fact")
    sent = _json(files, "derived/didactics.json", {})
    if sent:
        path = didactics.path(subject)
        data = read_json(path) or {}
        for key, value in sent.items():
            if isinstance(value, dict):
                data[key] = {**value, **(data.get(key) or {})}
            elif isinstance(value, list):
                data[key] = list(data.get(key) or []) + [v for v in value if v not in (data.get(key) or [])]
        write_json(path, data)
    # remember what came from where
    log_path = Path(subject.study_dir) / IMPORTS_FILE
    log = read_json(log_path) or {}
    previous = (log.get("packages") or {}).get(manifest.get("subject_uid") or name, {})
    log.setdefault("packages", {})[manifest.get("subject_uid") or name] = {
        "version": manifest.get("version"), "course": manifest.get("course"), "imported": datetime.now().isoformat(timespec="seconds"),
        "consent": manifest.get("consent"),
    }
    write_json(log_path, log)
    return {"subject": subject.name, "version": manifest.get("version"), "previous": previous.get("version"),
            "added": changes["added"], "changed": changes["changed"], "files": changes["files"]}


def _merge_sidecar(path: Path, theirs: dict, changes: dict, kind: str) -> None:
    if not isinstance(theirs, dict) or not theirs:
        return
    mine = read_json(path) or {}
    for key, value in theirs.items():
        if key not in mine:
            mine[key] = value
            changes["added"].append(f"{kind} {key}")
        elif isinstance(mine[key], dict) and isinstance(value, dict):
            merged = dict(value)
            merged.update(mine[key])  # what the receiver set stays
            if merged != mine[key]:
                changes["changed"].append(f"{kind} {key}")
            mine[key] = merged
    write_json(path, mine)


def describe_import(result: dict) -> str:
    step = f" (was v{result['previous']})" if result.get("previous") else ""
    lines = [f"Imported into {result['subject']}: v{result['version']}{step}, {len(result['added'])} new, "
             f"{len(result['changed'])} changed, {result['files']} text file{'s' * (result['files'] != 1)}."]
    if result["changed"]:
        lines.append("Changed: " + ", ".join(result["changed"][:30]) + (" …" if len(result["changed"]) > 30 else ""))
    return "\n".join(lines)


def default_name(view) -> str:
    course = sharing(view.subject)["course"]
    parts = [course.get("institution"), course.get("course"), view.name, course.get("semester")]
    return safe_name(" · ".join(p for p in parts if p).replace("·", "-")) + SUFFIX
