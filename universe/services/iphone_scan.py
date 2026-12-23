"""Opens the iPhone's document scanner straight from the Mac (H1, the one-click way).

It is what "Import from iPhone → Scan Documents" in the Finder starts, without the Finder and its
menus: the scanner opens on the iPhone, "Save" there sends the pages back as one PDF. Apple has no
public call for it, so this uses macOS's own SidecarCore framework. Every use is guarded: when a
macOS update changes it, ``devices`` is empty (or ``Scan`` raises ``ScanError``) and the app offers the QR upload.

The iPhone has to be close by, unlocked, on the same Apple account, with Wi-Fi and Bluetooth on.
Nothing calls back; ask ``Scan.poll`` from the main thread, whose run loop does the work.
"""

from __future__ import annotations

import sys

FRAMEWORK = "/System/Library/PrivateFrameworks/SidecarCore.framework"
WAITING, DONE, CANCELLED, FAILED = "waiting", "done", "cancelled", "failed"
USER_CANCELLED = 3072  # NSUserCancelledError
SUFFIXES = {"com.adobe.pdf": ".pdf", "public.jpeg": ".jpg", "public.png": ".png", "public.tiff": ".tiff", "public.heic": ".heic"}


class ScanError(RuntimeError):
    pass


def _scanner():
    """macOS's document-scan service, or None where there is none."""
    if sys.platform != "darwin":
        return None
    try:
        import objc

        objc.loadBundle("SidecarCore", {}, bundle_path=FRAMEWORK, scan_classes=False)
        return objc.lookUpClass("SidecarService_Scanner").alloc().init()
    except Exception:  # pyobjc missing, or this macOS has no such class
        return None


def _devices() -> tuple[object, list]:
    service = _scanner()
    try:
        return service, [d for d in service.devices() or [] if str(d.model() or "").startswith("iPhone")]
    except Exception:
        return None, []


def devices() -> list[str]:
    """Names of the iPhones that can scan for this Mac."""
    return [str(d.name()) for d in _devices()[1]]


class Scan:
    """One scan on the iPhone called ``name``; starts at once."""

    def __init__(self, name: str):
        service, found = _devices()
        device = next((d for d in found if str(d.name()) == name), None)
        if device is None:
            raise ScanError(f"{name} is not available.")
        self.device, self.error = name, ""
        try:
            self._request = service.makeRequestToDevice_(device)
            self._request.start()
        except Exception as exc:
            raise ScanError(str(exc)) from exc

    def poll(self) -> str:
        """WAITING until the pages are here (DONE), the scan was called off, or it failed (``error``)."""
        try:
            if not self._request.isFinished():
                return WAITING
            error = self._request.error()
            if error is None:
                return DONE
            if error.code() == USER_CANCELLED:
                return CANCELLED
            self.error = str(error.localizedDescription())
        except Exception as exc:
            self.error = str(exc)
        return FAILED

    def files(self) -> list[tuple[str, bytes]]:
        """What the iPhone sent: (suffix, content), normally one PDF."""
        found = []
        for item in self._request.items() or []:
            suffix, data = SUFFIXES.get(str(item.type())), item.data()
            if suffix and data is not None:
                found.append((suffix, bytes(data)))
        return found

    def cancel(self) -> None:
        try:
            self._request.cancel()
        except Exception:
            pass
