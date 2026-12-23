"""Handwritten notes from the phone (H1, way 1: macOS Continuity Camera, no app of our own).

Each subject has an inbox folder, ``Mitschriften-Eingang``. In the Finder, right-click inside it
→ "Import from iPhone or iPad" → "Scan Documents": the iPhone's document scanner straightens the
pages and the Mac saves one PDF there. Photos (JPEG, PNG, HEIC) dropped in work as well.

``collect`` moves what is in the inbox into the lecture it belongs to, as one PDF tagged
"Handwritten notes" in the lecture's PDF folder (so it is no slide: its id is DO, ranked like the
student's own notes). The lecture: the one recording today, else the one dated today, else the
latest. The student can move it like any document. A scan has no text layer, so
``pages_to_convert`` serves its pages as images and Claude transcribes the handwriting.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path

INBOX = "Mitschriften-Eingang"
TAG = "Handwritten notes"
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".tif", ".tiff"}
SETTLE_SECONDS = 3  # the Finder writes the scan in pieces: leave a file alone until it stopped growing


def inbox(subject) -> Path:
    folder = Path(subject.path) / INBOX
    folder.mkdir(exist_ok=True)
    return folder


def target_lecture(subject, now: datetime | None = None):
    """The lecture with a recording from today, else the one dated today, else the newest."""
    from ..storage import recording_time

    now = now or datetime.now()
    lectures = list(subject.active_lectures()) or list(subject.lectures())
    if not lectures:
        return None
    for lecture in reversed(lectures):
        if any(recording_time(p).date() == now.date() for p in lecture.audio_files() if recording_time(p)):
            return lecture
    dated = [(str(lecture.meta.get("date") or lecture.meta.get("created") or "")[:10], i, lecture) for i, lecture in enumerate(lectures)]
    today = [lecture for day, _, lecture in dated if day == now.date().isoformat()]
    if today:
        return today[-1]
    return max(dated, key=lambda item: (item[0], item[1]))[2]


def _image_pdf(images: list[Path]):
    import pymupdf

    out = pymupdf.open()
    with tempfile.TemporaryDirectory() as scratch:
        for image in images:
            source = image
            if image.suffix.lower() in (".heic", ".heif"):  # MuPDF cannot read HEIC; macOS can turn it into JPEG
                source = Path(scratch) / f"{image.stem}.jpg"
                subprocess.run(["sips", "-s", "format", "jpeg", str(image), "--out", str(source)], check=True, capture_output=True)
            with pymupdf.open(source) as picture:
                out.insert_pdf(pymupdf.open("pdf", picture.convert_to_pdf()))
    return out


def _settled(path: Path, now: float) -> bool:
    try:
        return now - path.stat().st_mtime >= SETTLE_SECONDS
    except OSError:
        return False


def collect(subject, lecture=None, now: datetime | None = None) -> list[str]:
    """Moves settled scans and photos from the inbox to the lecture; returns what was filed where."""
    import time

    from ..storage import Document

    now = now or datetime.now()
    folder = Path(subject.path) / INBOX
    if not folder.is_dir():
        return []
    clock = time.time()
    pdfs = sorted(p for p in folder.iterdir() if p.suffix.lower() == ".pdf" and _settled(p, clock))
    images = sorted(p for p in folder.iterdir() if p.suffix.lower() in IMAGE_SUFFIXES and _settled(p, clock))
    if not (pdfs or images):
        return []
    lecture = lecture or target_lecture(subject, now)
    if lecture is None:
        return []
    slides = lecture.dir("slides")
    filed = []
    stamp = now.strftime("%Y-%m-%d %H-%M")

    def free(name: str) -> Path:
        path, n = slides / f"{name}.pdf", 2
        while path.exists():
            path, n = slides / f"{name} ({n}).pdf", n + 1
        return path

    for pdf in pdfs:
        target = free(f"Mitschrift {stamp}")
        shutil.move(str(pdf), target)
        Document(target, "slides", lecture.name).set_tags([TAG])
        filed.append(f"{target.name} → {lecture.name}")
    if images:
        target = free(f"Mitschrift {stamp} Fotos")
        document = _image_pdf(images)
        document.save(target)
        document.close()
        Document(target, "slides", lecture.name).set_tags([TAG])
        for image in images:
            image.unlink()
        filed.append(f"{target.name} ({len(images)} photos) → {lecture.name}")
    return filed
