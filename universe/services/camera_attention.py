"""The camera half of the attention check: the Mac's camera through Apple's Vision framework.

Vision finds the face and its landmarks on the Neural Engine, which costs far less battery
than running a model on the CPU. Frames are read at a few per second in low resolution, turned
into a ``Sample`` (where the face points, how open eyes and mouth are) and dropped at once:
no image is ever kept, written or sent anywhere.

macOS asks the student once whether UniVerse may use the camera (NSCameraUsageDescription in
the app's Info.plist). The green light shows whenever it runs. Without pyobjc's AVFoundation
and Vision packages, or off macOS, ``available()`` is False and the app simply offers no
camera check.
"""

from __future__ import annotations

import math
import threading
import time
from typing import Callable

from .attention import Sample, openness, where

try:  # macOS only
    import objc
    from AVFoundation import (
        AVCaptureDevice,
        AVCaptureDeviceInput,
        AVCaptureSession,
        AVCaptureSessionPreset640x480,
        AVCaptureVideoDataOutput,
        AVMediaTypeVideo,
    )
    from CoreMedia import CMTimeMake
    from dispatch import DISPATCH_QUEUE_SERIAL, dispatch_queue_create
    from Foundation import NSObject
    from Vision import VNClassifyImageRequest, VNDetectFaceLandmarksRequest, VNImageRequestHandler
except ImportError:  # pragma: no cover - not on macOS or packages missing
    objc = None

# AVAuthorizationStatus, and one of our own: the app may not ask at all
NOT_ASKED, RESTRICTED, DENIED, ALLOWED = 0, 1, 2, 3
NO_REASON = -1
FPS = 5  # what the camera delivers; Vision looks at every second or third of them
EVERY = 0.4  # seconds between two looks at a frame
CLASSIFY_EVERY = 4.0  # while looking down: seconds between two looks at what is in the frame
PHONE_LABELS = ("phone",)
PAPER_LABELS = ("handwriting", "pen", "document", "book", "newspaper", "checkbook")
SURE = 0.25  # Vision's confidence a label needs to count


def available() -> bool:
    return objc is not None and AVCaptureDevice.defaultDeviceWithMediaType_(AVMediaTypeVideo) is not None


def can_ask() -> bool:
    """macOS ends an app on the spot that asks for the camera without saying why in its Info.plist.
    The UniVerse launchers carry the reason since they were built with it (tools/install_app.py);
    an older launcher must not ask. Run from a terminal, the terminal app asks, and that is fine."""
    try:
        from Foundation import NSBundle
    except ImportError:
        return False
    bundle = NSBundle.mainBundle()
    ident = str(bundle.bundleIdentifier() or "")
    if not ident.startswith("app.universe."):
        return True
    return bundle.objectForInfoDictionaryKey_("NSCameraUsageDescription") is not None


def permission() -> int:
    if objc is None:
        return RESTRICTED
    state = int(AVCaptureDevice.authorizationStatusForMediaType_(AVMediaTypeVideo))
    if state == NOT_ASKED and not can_ask():
        return NO_REASON
    return state


def ask_permission(done: Callable[[bool], None]) -> None:
    """macOS's own question; ``done`` runs on a system thread with the answer."""
    if objc is None or not can_ask():
        done(False)
        return
    AVCaptureDevice.requestAccessForMediaType_completionHandler_(AVMediaTypeVideo, lambda granted: done(bool(granted)))


def sample_from(observations, t: float) -> Sample:
    """The biggest face in Vision's results as a Sample (no face: an empty one)."""
    faces = list(observations or ())
    if not faces:
        return Sample(t=t, face=False)
    face = max(faces, key=lambda f: f.boundingBox().size.width * f.boundingBox().size.height)
    yaw = _degrees(face.yaw())
    pitch = _degrees(face.pitch()) if hasattr(face, "pitch") else 0.0
    eyes = mouth = None
    marks = face.landmarks()
    if marks is not None:
        box = face.boundingBox().size
        scale = (box.width, box.height)  # landmark points are relative to the face box
        values = [v for v in (openness(_points(marks.leftEye(), scale)), openness(_points(marks.rightEye(), scale))) if v is not None]
        eyes = sum(values) / len(values) if values else None
        mouth = openness(_points(marks.outerLips(), scale))
    return Sample(t=t, face=True, yaw=yaw, pitch=pitch, eyes=eyes, mouth=mouth)


def held_from(observations) -> str:
    """'phone', 'paper' or '' from Vision's image labels; a phone wins over paper next to it."""
    found = {str(o.identifier()): float(o.confidence()) for o in (observations or ())}
    phone = max((found.get(label, 0.0) for label in PHONE_LABELS), default=0.0)
    paper = max((found.get(label, 0.0) for label in PAPER_LABELS), default=0.0)
    if phone >= SURE and phone >= paper * 0.7:
        return "phone"
    if paper >= SURE:
        return "paper"
    return ""


def _degrees(value) -> float:
    if value is None:
        return 0.0
    try:
        return math.degrees(float(value))
    except (TypeError, ValueError):
        return 0.0


def _points(region, scale: tuple[float, float]) -> list[tuple[float, float]]:
    if region is None:
        return []
    count = int(region.pointCount())
    raw = region.normalizedPoints()
    return [(raw[i].x * scale[0], raw[i].y * scale[1]) for i in range(count)]


if objc is not None:

    class _FrameReader(NSObject, protocols=[objc.protocolNamed("AVCaptureVideoDataOutputSampleBufferDelegate")]):
        """Gets each camera frame on a background queue; looks at one every EVERY seconds."""

        def initWithCallback_(self, callback):
            self = objc.super(_FrameReader, self).init()
            if self is None:
                return None
            self.callback = callback
            self.last = 0.0
            self.last_classify = 0.0
            return self

        def captureOutput_didOutputSampleBuffer_fromConnection_(self, output, buffer, connection):
            now = time.monotonic()
            if now - self.last < EVERY:
                return
            self.last = now
            try:
                request = VNDetectFaceLandmarksRequest.alloc().init()
                handler = VNImageRequestHandler.alloc().initWithCMSampleBuffer_options_(buffer, {})
                ok, _error = handler.performRequests_error_([request], None)
                sample = sample_from(request.results() if ok else None, now)
                # Looking down: phone or paper? Only then, and only every few seconds: the classifier costs more.
                if where(sample) == "down" and now - self.last_classify >= CLASSIFY_EVERY:
                    self.last_classify = now
                    classify = VNClassifyImageRequest.alloc().init()
                    ok, _error = handler.performRequests_error_([classify], None)
                    sample.held = held_from(classify.results() if ok else None)
            except Exception:  # a frame Vision cannot read: skip it, never crash the queue
                return
            self.callback(sample)


class Camera:
    """Start and stop the camera; every reading goes to ``on_sample`` (from a background thread)."""

    def __init__(self, on_sample: Callable[[Sample], None]):
        self.on_sample = on_sample
        self.session = None
        self._reader = None
        self._queue = None
        self._lock = threading.Lock()

    @property
    def running(self) -> bool:
        return self.session is not None and bool(self.session.isRunning())

    def start(self) -> str:
        """'' when it runs, else why not: 'unavailable', 'denied', 'not asked'."""
        if not available():
            return "unavailable"
        state = permission()
        if state in (DENIED, RESTRICTED, NO_REASON):
            return "denied"
        if state == NOT_ASKED:
            return "not asked"
        with self._lock:
            if self.session is None:
                self._build()
            if self.session is None:
                return "unavailable"
            if not self.session.isRunning():
                self.session.startRunning()  # blocks a moment; callers run it off the UI thread
        return ""

    def stop(self) -> None:
        with self._lock:
            if self.session is not None and self.session.isRunning():
                self.session.stopRunning()

    def close(self) -> None:
        self.stop()
        with self._lock:
            self.session = self._reader = self._queue = None

    def _build(self) -> None:
        device = AVCaptureDevice.defaultDeviceWithMediaType_(AVMediaTypeVideo)
        if device is None:
            return
        camera_input, _error = AVCaptureDeviceInput.deviceInputWithDevice_error_(device, None)
        if camera_input is None:
            return
        session = AVCaptureSession.alloc().init()
        if session.canSetSessionPreset_(AVCaptureSessionPreset640x480):
            session.setSessionPreset_(AVCaptureSessionPreset640x480)  # faces need no more, and less is cheaper
        if not session.canAddInput_(camera_input):
            return
        session.addInput_(camera_input)
        output = AVCaptureVideoDataOutput.alloc().init()
        output.setAlwaysDiscardsLateVideoFrames_(True)
        self._reader = _FrameReader.alloc().initWithCallback_(self.on_sample)
        self._queue = dispatch_queue_create(b"app.universe.attention", DISPATCH_QUEUE_SERIAL)
        output.setSampleBufferDelegate_queue_(self._reader, self._queue)
        if not session.canAddOutput_(output):
            return
        session.addOutput_(output)
        _slow_down(device)
        self.session = session


def _slow_down(device) -> None:
    """Ask the camera for a few frames a second instead of 30: the sensor then draws less power."""
    try:
        ok, _error = device.lockForConfiguration_(None)
        if not ok:
            return
        try:
            for rate in device.activeFormat().videoSupportedFrameRateRanges():
                if rate.minFrameRate() <= FPS <= rate.maxFrameRate():
                    device.setActiveVideoMinFrameDuration_(CMTimeMake(1, FPS))
                    device.setActiveVideoMaxFrameDuration_(CMTimeMake(1, FPS))
                    break
        finally:
            device.unlockForConfiguration()
    except Exception:  # some cameras only run at fixed rates; then Vision just skips more frames
        pass
