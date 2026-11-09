"""Draw the app icons: ``universe/ui/assets/app/UniVerse.png`` and ``UniVerse Dev.png`` (1024 px).

    .venv/bin/python tools/make_icon.py

A page of notes with the record dot on its corner, on the app's blue. The Dev icon is the
same on graphite with a DEV tag, so the two are told apart in the Dock at a glance.
``tools/install_app.py`` turns the PNGs into .icns files for the app bundles.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPointF, QRectF, Qt  # noqa: E402
from PySide6.QtGui import QColor, QFont, QGuiApplication, QImage, QLinearGradient, QPainter, QPainterPath  # noqa: E402

OUT = Path(__file__).resolve().parents[1] / "universe" / "ui" / "assets" / "app"
SIZE = 1024
TILE = QRectF(100, 100, 824, 824)  # Apple's icon grid: the tile leaves room for its shadow
RECORD = "#E5484D"


def draw(top: str, bottom: str, line: str, tag: str = "") -> QImage:
    image = QImage(SIZE, SIZE, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    p = QPainter(image)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setPen(Qt.PenStyle.NoPen)

    tile = QPainterPath()
    tile.addRoundedRect(TILE, 186, 186)
    for offset, alpha in ((22, 14), (12, 22), (5, 30)):  # a short, soft shadow straight down
        p.setBrush(QColor(0, 0, 0, alpha))
        p.drawPath(tile.translated(0, offset))
    shade = QLinearGradient(0, TILE.top(), 0, TILE.bottom())
    shade.setColorAt(0, QColor(top))
    shade.setColorAt(1, QColor(bottom))
    p.setBrush(shade)
    p.drawPath(tile)

    page = QRectF(292, 232, 400, 520)
    p.setBrush(QColor(0, 0, 0, 40))
    p.drawRoundedRect(page.translated(0, 10), 44, 44)
    p.setBrush(QColor("#FFFFFF"))
    p.drawRoundedRect(page, 44, 44)
    p.setBrush(QColor(line))
    for i, width in enumerate((230, 280, 190, 250)):  # a heading and three lines of notes
        p.drawRoundedRect(QRectF(page.left() + 60, page.top() + 84 + i * 82, width, 34 if i else 44), 17, 17)

    dot = QPointF(page.right() - 10, page.bottom() - 30)  # the record dot sits on the page's corner
    p.setBrush(QColor(bottom))
    p.drawEllipse(dot, 148, 148)
    p.setBrush(QColor(RECORD))
    p.drawEllipse(dot, 116, 116)

    if tag:
        font = QFont("SF Pro Rounded")
        font.setPixelSize(104)
        font.setWeight(QFont.Weight.Black)
        font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 6)
        p.setFont(font)
        p.setPen(QColor(255, 255, 255, 235))
        p.drawText(QRectF(TILE.left(), TILE.bottom() - 168, 380, 120), Qt.AlignmentFlag.AlignCenter, tag)
    p.end()
    return image


def main() -> int:
    app = QGuiApplication.instance() or QGuiApplication(sys.argv)  # fonts need one
    OUT.mkdir(parents=True, exist_ok=True)
    draw("#3F79B0", "#2A5A8A", "#C5D6E6").save(str(OUT / "UniVerse.png"))
    draw("#4A4D54", "#2B2D31", "#CDD0D5", tag="DEV").save(str(OUT / "UniVerse Dev.png"))
    print(f"Wrote the icons to {OUT}")
    del app
    return 0


if __name__ == "__main__":
    sys.exit(main())
