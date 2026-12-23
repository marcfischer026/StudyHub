"""Handwritten notes from the phone without the Mac's Finder (H1, way 2): a QR code, a web page.

The app starts a small web server on this Mac, reachable only in the same Wi-Fi, under an
address with a random key that works for SESSION_MINUTES and then stops. The QR code holds that
address. The phone's camera opens the page; it takes photos (or picks photos and PDFs) and sends
them one by one. They land in the subject's scan inbox and are filed like Continuity Camera scans
(note_scans.collect): with the right lecture, as "Handwritten notes", transcribed by Claude.

No app to install, works with any phone. Nothing leaves the local network; a wrong key gets
"not found"; only images and PDFs are taken, each up to MAX_BYTES. A file is written under a
temporary name and renamed when complete, so a broken upload is never filed.

The QR code comes from macOS itself (CoreImage), no extra package.
"""

from __future__ import annotations

import re
import secrets
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from . import note_scans

SESSION_MINUTES = 15
MAX_BYTES = 40 * 1024 * 1024
MAX_FILES = 60
SUFFIXES = note_scans.IMAGE_SUFFIXES | {".pdf"}
TYPES = {"image/jpeg": ".jpg", "image/png": ".png", "image/heic": ".heic", "image/heif": ".heif", "application/pdf": ".pdf"}

PAGE = """<!doctype html><html lang="de"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>UniVerse · Mitschrift</title>
<style>
body{font:17px -apple-system,system-ui,sans-serif;margin:0;padding:24px;background:#f6f5f2;color:#222}
h1{font-size:22px;margin:0 0 4px}p{color:#555;margin:4px 0 18px}
label{display:block;text-align:center;padding:18px;border-radius:14px;margin:12px 0;font-weight:600;cursor:pointer}
.cam{background:#2f6fde;color:#fff}.pick{background:#fff;border:1px solid #ccc}
input{display:none}#log{margin-top:18px;font-size:15px}#log div{padding:6px 0;border-bottom:1px solid #e4e2dc}
</style></head><body>
<h1>Mitschrift zu {lecture}</h1>
<p>{subject} · Die Fotos landen bei dieser Vorlesung. Claude liest sie mit dem nächsten Konvertieren.</p>
<label class="cam">📷 Seite fotografieren<input id="cam" type="file" accept="image/*" capture="environment"></label>
<label class="pick">Fotos oder PDFs auswählen<input id="pick" type="file" accept="image/*,application/pdf" multiple></label>
<div id="log"></div>
<script>
const log=document.getElementById('log');
async function send(files){for(const f of files){const row=document.createElement('div');row.textContent='⏳ '+f.name;log.prepend(row);
try{const r=await fetch('{base}/file?name='+encodeURIComponent(f.name),{method:'POST',headers:{'Content-Type':f.type||'application/octet-stream'},body:f});
row.textContent=(r.ok?'✅ ':'❌ ')+f.name+(r.ok?'':' ('+await r.text()+')');}catch(e){row.textContent='❌ '+f.name+' (keine Verbindung)';}}}
for(const id of ['cam','pick']){const el=document.getElementById(id);el.addEventListener('change',()=>{send([...el.files]);el.value='';});}
</script></body></html>"""


def lan_address() -> str:
    """This Mac's address in the local network; 127.0.0.1 when there is none. (A UDP "connect"
    sends nothing; it only asks the system which interface it would use.)"""
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("10.255.255.255", 1))
        return probe.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        probe.close()


def qr_png(text: str, scale: int = 10) -> bytes | None:
    """A QR code as PNG, from macOS's CoreImage; None off macOS."""
    try:
        import AppKit
        import Quartz
        from Foundation import NSData
    except ImportError:
        return None
    data = text.encode("utf-8")
    qr = Quartz.CIFilter.filterWithName_("CIQRCodeGenerator")
    qr.setValue_forKey_(NSData.dataWithBytes_length_(data, len(data)), "inputMessage")
    qr.setValue_forKey_("M", "inputCorrectionLevel")
    image = qr.outputImage().imageByApplyingTransform_(Quartz.CGAffineTransformMakeScale(scale, scale))
    rep = AppKit.NSBitmapImageRep.alloc().initWithCIImage_(image)
    png = rep.representationUsingType_properties_(AppKit.NSBitmapImageFileTypePNG, None)
    return bytes(png) if png is not None else None


def _safe_name(name: str, content_type: str) -> str:
    stem = Path(unquote(name or "")).name
    suffix = Path(stem).suffix.lower()
    if suffix not in SUFFIXES:
        suffix = TYPES.get((content_type or "").split(";")[0].strip().lower(), "")
    stem = re.sub(r"[^\w\- ]+", "_", Path(stem).stem)[:60] or "Foto"
    return f"{stem}{suffix}" if suffix in SUFFIXES else ""


class Upload:
    """One upload session for one subject and lecture. ``received`` lists the saved file names."""

    def __init__(self, subject, lecture=None, host: str | None = None, port: int = 0, minutes: int = SESSION_MINUTES):
        self.subject, self.lecture = subject, lecture
        self.inbox = note_scans.inbox(subject)
        self.key = secrets.token_urlsafe(16)
        self.received: list[str] = []
        self.until = time.monotonic() + minutes * 60
        self._lock = threading.Lock()
        self.server = ThreadingHTTPServer(("0.0.0.0", port), self._handler())
        self.server.daemon_threads = True
        self.host = host or lan_address()
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.server.server_address[1]}/u/{self.key}"

    @property
    def open(self) -> bool:
        return self._thread is not None and time.monotonic() < self.until

    def start(self) -> "Upload":
        self._thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.5}, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._thread is not None:
            self.server.shutdown()
            self._thread = None
        self.server.server_close()

    def _save(self, name: str, content_type: str, length: int, read) -> tuple[int, str]:
        if time.monotonic() > self.until:
            return 410, "Die Sitzung ist abgelaufen: in der App einen neuen QR-Code öffnen."
        if length <= 0 or length > MAX_BYTES:
            return 413, f"Höchstens {MAX_BYTES // (1024 * 1024)} MB pro Datei."
        safe = _safe_name(name, content_type)
        if not safe:
            return 415, "Nur Fotos und PDFs."
        with self._lock:
            if len(self.received) >= MAX_FILES:
                return 429, "Zu viele Dateien in dieser Sitzung."
            stamp = time.strftime("%H%M%S")
            target, n = self.inbox / f"{stamp} {safe}", 2
            while target.exists():
                target, n = self.inbox / f"{stamp} {Path(safe).stem} ({n}){Path(safe).suffix}", n + 1
            partial = target.with_name("." + target.name + ".part")
            partial.touch()
        remaining = length
        with partial.open("wb") as f:
            while remaining > 0:
                chunk = read(min(remaining, 1 << 16))
                if not chunk:
                    break
                f.write(chunk)
                remaining -= len(chunk)
        if remaining:
            partial.unlink(missing_ok=True)
            return 400, "Die Übertragung brach ab."
        partial.rename(target)
        with self._lock:
            self.received.append(target.name)
        return 200, "ok"

    def _page(self) -> str:
        import html

        lecture = self.lecture or note_scans.target_lecture(self.subject)
        return (PAGE.replace("{lecture}", html.escape(lecture.name if lecture else "der neuesten Vorlesung"))
                .replace("{subject}", html.escape(self.subject.name)).replace("{base}", f"/u/{self.key}"))

    def _handler(self):
        upload = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:  # nothing in the app's console
                pass

            def _reply(self, code: int, body: str, kind: str = "text/plain; charset=utf-8") -> None:
                data = body.encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)

            def _route(self) -> str:
                path = urlparse(self.path).path
                base = f"/u/{upload.key}"
                if path == base or path == base + "/":
                    return "page"
                if path == base + "/file":
                    return "file"
                return ""

            def do_GET(self) -> None:
                if self._route() != "page" or time.monotonic() > upload.until:
                    self._reply(404, "Nicht gefunden.")
                    return
                self._reply(200, upload._page(), "text/html; charset=utf-8")

            def do_POST(self) -> None:
                if self._route() != "file":
                    self._reply(404, "Nicht gefunden.")
                    return
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    length = 0
                name = (parse_qs(urlparse(self.path).query).get("name") or [""])[0]
                code, text = upload._save(name, self.headers.get("Content-Type", ""), length, self.rfile.read)
                self._reply(code, text)

        return Handler
