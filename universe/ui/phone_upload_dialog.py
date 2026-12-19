"""Shows the QR code for uploading handwritten notes from the phone (H1, way 2)."""

from __future__ import annotations

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QLabel, QVBoxLayout

from ..services import note_scans, phone_upload


class PhoneUploadDialog(QDialog):
    def __init__(self, subject, lecture=None, parent=None, on_file=None):
        super().__init__(parent)
        self.setWindowTitle("Upload Notes from Phone")
        self.on_file = on_file
        self.upload = phone_upload.Upload(subject, lecture).start()
        layout = QVBoxLayout(self)
        target = lecture or note_scans.target_lecture(subject)
        intro = QLabel(
            f"Scan this code with the phone's camera (same Wi-Fi as this Mac). Photos go to "
            f"“{target.name if target else 'the newest lecture'}” in {subject.name} as Handwritten notes. "
            f"The code works for {phone_upload.SESSION_MINUTES} minutes. If macOS asks whether to accept incoming "
            "connections, allow it for this to work.",
            wordWrap=True,
        )
        layout.addWidget(intro)
        image = QLabel(alignment=Qt.AlignmentFlag.AlignCenter)
        png = phone_upload.qr_png(self.upload.url)
        if png:
            pixmap = QPixmap()
            pixmap.loadFromData(png, "PNG")
            image.setPixmap(pixmap.scaledToWidth(280, Qt.TransformationMode.FastTransformation))
        layout.addWidget(image)
        address = QLabel(self.upload.url, alignment=Qt.AlignmentFlag.AlignCenter)
        address.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(address)
        if self.upload.host.startswith("127."):
            layout.addWidget(QLabel("This Mac is in no network right now: the phone cannot reach it.", wordWrap=True))
        self.count = QLabel("Waiting for photos…", alignment=Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.count)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._seen = 0
        self._clock = QTimer(self, interval=1000, timeout=self._tick)
        self._clock.start()

    def _tick(self) -> None:
        received = len(self.upload.received)
        if received != self._seen:
            self._seen = received
            self.count.setText(f"{received} file{'s' * (received != 1)} received.")
            if self.on_file is not None:
                self.on_file()
        if not self.upload.open:
            self.count.setText(self.count.text() + " The code has expired.")
            self._clock.stop()
            self.upload.stop()

    def done(self, result: int) -> None:
        self._clock.stop()
        self.upload.stop()
        super().done(result)
