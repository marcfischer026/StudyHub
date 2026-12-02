"""App-wide design tokens and stylesheet.

Every colour, radius and spacing value the UI uses lives here (see
``docs/ui-overhaul.md``). Neutrals come from the system palette so light and
dark mode follow macOS; only the accent and the state colours are fixed.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QFontDatabase, QGuiApplication, QLinearGradient, QPainter, QPainterPath, QPalette, QRadialGradient
from PySide6.QtWidgets import QApplication, QProxyStyle, QStyle

# Muted blue, hue ~210°: calm enough for hours of reading, kept off the stock
# macOS blue and out of the indigo/violet band. Contrast ≥ 5:1 in both themes.
ACCENT_LIGHT = "#2F6497"
ACCENT_DARK = "#6FA0D0"  # text and icons on dark backgrounds
ACCENT_FILL_DARK = "#3A72A8"  # filled controls in dark mode, white text on top

# State colours: the only saturated colours in the app, so they stand out.
RECORD = "#E5484D"
WARNING = "#C27C0E"
SUCCESS = "#1A7F37"
DANGER = "#CF222E"
NEUTRAL = "#8A8F98"  # "not started yet", e.g. unseen topics
ATTENTION = "#D9622B"  # between warning and danger, e.g. other voices close to the microphone

# Back-compat for modules that still import the old names.
ACCENT = ACCENT_LIGHT

SPACE = (4, 8, 12, 16, 24)  # the only spacing values; index with SPACE[n]
RADIUS_S, RADIUS_M, RADIUS_L = 4, 6, 10  # controls / cards and inputs / popovers
RADIUS_PANEL, PANEL_INSET = 18, 6  # the floating panels; the inset keeps square content inside the curve

# Two designs. "glass" is the current one: a painted backdrop, frosted panels, filled capsule
# buttons. "heritage" is the look before Liquid Glass (stable up to 0.1, commit 75ac3c5): a
# quiet grey window, solid panels with smaller corners, tinted capsule symbols. Only the look
# differs; every function is the same. Dev offers both (View → Appearance), stable only glass.
DESIGNS = ("glass", "heritage")
_design = "glass"
HERITAGE_RADIUS_PANEL, HERITAGE_PANEL_INSET = 12, 4


def set_design(name: str) -> None:
    global _design
    _design = name if name in DESIGNS else "glass"


def heritage() -> bool:
    return _design == "heritage"


def panel_radius() -> int:
    return HERITAGE_RADIUS_PANEL if heritage() else RADIUS_PANEL


def panel_inset() -> int:
    return HERITAGE_PANEL_INSET if heritage() else PANEL_INSET


@dataclass(frozen=True)
class Tokens:
    dark: bool
    accent: str  # text, icons, focus
    accent_fill: str  # filled buttons and selection, white text on top
    accent_hover: str
    text: str
    muted: str
    card: str
    border: str
    hover: str
    separator: str  # opaque hairline
    raised: str  # the chosen segment of a segmented control
    rim: str  # edge of a floating panel
    window: str  # behind the panels, where the backdrop is not painted (dialogs)
    frost: str  # fill of a frosted panel: the backdrop's colour comes through
    frost_rim: str  # the bright edge glass catches
    backdrop: tuple  # (top-left, bottom-right) of the base, then (x, y, radius, colour) glows; fractions of the window
    mono: str  # font family for times and timestamps
    heritage: bool = False  # the pre-glass design: flat window, solid panels (see DESIGNS)
    leaves: tuple = ()  # (x, y, length, width, degrees, colour): big dark blades over the glows (dark mode)

    def accent_tint(self, alpha: int) -> QColor:
        """Translucent accent for backgrounds (drop targets, highlighted lines)."""
        colour = QColor(self.accent_fill)
        colour.setAlpha(alpha)
        return colour


def qcolor(css: str) -> QColor:
    """A token as a QColor; QColor itself doesn't read the ``rgba(r,g,b,a)`` form the tokens use."""
    if css.startswith("rgba("):
        r, g, b, a = (float(part) for part in css[5:-1].split(","))
        return QColor(int(r), int(g), int(b), round(a * 255))
    return QColor(css)


SF_MONO = Path("/System/Library/Fonts/SFNSMono.ttf")  # ships with macOS but Qt doesn't list it


@lru_cache(maxsize=1)
def _mono_family() -> str:
    """SF Mono on macOS (loaded from the system, not bundled); else the system monospace."""
    if SF_MONO.exists():
        families = QFontDatabase.applicationFontFamilies(QFontDatabase.addApplicationFont(str(SF_MONO)))
        if families:
            return families[0]
    return QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont).family()


def _is_dark() -> bool:
    scheme = QGuiApplication.styleHints().colorScheme()
    if scheme != Qt.ColorScheme.Unknown:  # macOS tells us; the palette may lag behind a switch
        return scheme == Qt.ColorScheme.Dark
    return QGuiApplication.palette().color(QPalette.ColorRole.Window).lightness() < 128


def tokens(dark: bool | None = None) -> Tokens:
    """Tokens for the current system appearance (or the one asked for)."""
    dark = _is_dark() if dark is None else dark
    t = _glass_tokens(dark)
    if not heritage():
        return t
    # Heritage: the same palette, a little softer secondary text, nothing painted behind the panels.
    return replace(t, heritage=True, muted="rgba(255,255,255,0.55)" if dark else "rgba(0,0,0,0.5)", backdrop=((t.window, t.window),), leaves=())


def _glass_tokens(dark: bool) -> Tokens:
    mono = _mono_family()
    if dark:
        return Tokens(
            dark=True,
            accent=ACCENT_DARK,
            accent_fill=ACCENT_FILL_DARK,
            accent_hover="#346A9E",
            text="rgba(255,255,255,0.88)",
            muted="rgba(255,255,255,0.68)",
            card="rgba(255,255,255,0.05)",
            border="rgba(255,255,255,0.12)",
            hover="rgba(255,255,255,0.08)",
            separator="#3A3A3C",
            raised="#636366",
            rim="#3A3A3C",
            window="#141416",
            frost="rgba(10,16,15,0.36)",
            frost_rim="rgba(255,255,255,0.30)",
            # Night foliage: almost black, deep green light from the corners, one warm bloom.
            backdrop=(
                ("#040A09", "#020504"),
                (0.10, 0.05, 0.70, "rgba(14,74,60,0.80)"),
                (0.95, 0.90, 0.65, "rgba(10,60,56,0.75)"),
                (0.50, 0.30, 0.26, "rgba(255,118,36,0.50)"),
                (0.46, 0.44, 0.14, "rgba(255,176,64,0.32)"),
            ),
            leaves=(
                (-0.04, 0.95, 1.05, 0.20, -62, "rgba(18,62,52,0.85)"),
                (0.16, 1.10, 0.80, 0.17, -78, "rgba(10,40,36,0.90)"),
                (1.02, 0.98, 1.10, 0.22, -118, "rgba(20,70,58,0.85)"),
                (0.80, 1.12, 0.85, 0.18, -100, "rgba(8,34,32,0.92)"),
                (0.42, 1.15, 0.70, 0.16, -40, "rgba(14,52,46,0.80)"),
                (0.02, -0.08, 0.75, 0.18, 70, "rgba(8,32,30,0.88)"),
                (0.98, -0.10, 0.80, 0.18, 112, "rgba(10,38,34,0.88)"),
            ),
            mono=mono,
        )
    return Tokens(
        dark=False,
        accent=ACCENT_LIGHT,
        accent_fill=ACCENT_LIGHT,
        accent_hover="#3A72A8",
        text="rgba(0,0,0,0.85)",
        muted="rgba(0,0,0,0.6)",
        card="rgba(0,0,0,0.035)",
        border="rgba(0,0,0,0.12)",
        hover="rgba(0,0,0,0.06)",
        separator="#D5D5D7",
        raised="#FFFFFF",
        rim="#DADADC",
        window="#E8E8EB",
        frost="rgba(255,255,255,0.76)",
        frost_rim="rgba(255,255,255,0.85)",
        backdrop=(
            ("#1877E8", "#0B4DB4"),
            (0.05, 0.0, 0.75, "rgba(70,200,250,0.85)"),
            (0.95, 0.35, 0.60, "rgba(140,104,244,0.80)"),
            (0.55, 1.05, 0.60, "rgba(244,130,200,0.60)"),
            (0.0, 1.0, 0.50, "rgba(8,58,150,0.75)"),
        ),
        mono=mono,
    )


def paint_backdrop(painter: QPainter, rect: QRectF, t: Tokens | None = None) -> None:
    """The colour behind the panels: a deep base with a few wide, soft glows. Glass needs
    something to bend; on flat grey it is only a white pill."""
    t = t or tokens()
    (start, end), *glows = t.backdrop
    base = QLinearGradient(rect.topLeft(), rect.bottomRight())
    base.setColorAt(0.0, QColor(start))
    base.setColorAt(1.0, QColor(end))
    painter.fillRect(rect, base)
    reach = max(rect.width(), rect.height())
    for x, y, radius, colour in glows:
        centre = QPointF(rect.left() + x * rect.width(), rect.top() + y * rect.height())
        glow = QRadialGradient(centre, radius * reach)
        colour = qcolor(colour)
        glow.setColorAt(0.0, colour)
        colour.setAlpha(0)
        glow.setColorAt(1.0, colour)
        painter.fillRect(rect, glow)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    for x, y, length, width, degrees, colour in t.leaves:
        # A blade from its stem: dark along the midrib, a little light on the upper edge.
        long, wide = length * reach, width * reach
        blade = QPainterPath()
        blade.moveTo(0, 0)
        blade.cubicTo(long * 0.25, -wide, long * 0.75, -wide * 0.8, long, 0)
        blade.cubicTo(long * 0.75, wide * 0.8, long * 0.25, wide, 0, 0)
        painter.save()
        painter.translate(rect.left() + x * rect.width(), rect.top() + y * rect.height())
        painter.rotate(degrees)
        colour = qcolor(colour)
        shade = QLinearGradient(0, -wide * 0.6, 0, wide * 0.6)
        shade.setColorAt(0.0, colour.lighter(170))
        shade.setColorAt(0.5, colour.darker(160))
        shade.setColorAt(0.52, colour)
        shade.setColorAt(1.0, colour.darker(220))
        painter.setBrush(shade)
        painter.drawPath(blade)
        painter.restore()


def stylesheet(t: Tokens | None = None) -> str:
    t = t or tokens()
    s, m, l = RADIUS_S, RADIUS_M, RADIUS_L
    return f"""
    QToolBar#mainToolbar {{
        spacing: 8px; padding: 4px 12px; border: none;
        border-bottom: 1px solid {t.border};
    }}
    QToolBar#mainToolbar::handle {{ image: none; width: 0px; }}
    QToolBar#formatBar {{ spacing: 2px; border: none; padding: 4px 0; }}
    QToolBar#formatBar QToolButton {{ padding: 4px 6px; border-radius: {s}px; }}
    QToolBar#formatBar QToolButton:hover {{ background: {t.hover}; }}
    QToolBar#formatBar QToolButton:checked {{ background: {t.accent_fill}; color: white; }}
    QToolBar#formatBar QToolButton[popupMode="1"] {{ padding-right: 16px; }}
    QToolBar#formatBar QToolButton::menu-button {{ border: none; background: transparent; width: 16px; }}
    QToolBar#formatBar QToolButton::menu-arrow {{ width: 9px; height: 9px; }}

    QSplitter#workbench::handle, QSplitter#centerSplit::handle {{ background: transparent; }}
    QWidget#inspectorHeader {{ border-bottom: 1px solid {t.separator}; }}
    QToolButton#segment {{ border: none; border-radius: {s}px; padding: 4px 8px; }}
    QToolButton#segment:hover {{ background: {t.hover}; }}
    QToolButton#segment:checked {{ background: {t.hover}; color: {t.accent}; font-weight: 600; }}
    QToolButton#chromeToggle, QToolButton#chromeToggle:checked {{
        border: none; border-radius: {s}px; padding: 4px; background: transparent;
    }}
    QToolButton#chromeToggle:hover {{ background: {t.hover}; }}
    QToolButton#sidebarAction {{ border: none; border-radius: {s}px; padding: 4px 8px; background: transparent; }}
    QToolButton#sidebarAction:hover {{ background: {t.hover}; }}
    QTabBar::tab {{ padding: 4px 12px; }}
    /* Floating panels (workbench.Panel) on a quiet window background; inside, no boxes in boxes. */
    QSplitter#workbench, QSplitter#centerSplit {{ background: transparent; }}
    {_window_rules(t)}
    QStatusBar::item {{ border: none; }}
    Panel QAbstractScrollArea {{ border: none; }}
    /* A scrolling area inside a panel is the panel's own surface, not a second, greyer box in it. */
    /* Only the viewport and what it shows: a rule that reaches the scroll bars turns them into Qt's own. */
    Panel QScrollArea, Panel QScrollArea > QWidget#qt_scrollarea_viewport,
    Panel QScrollArea > QWidget#qt_scrollarea_viewport > QWidget {{ background: transparent; }}

    /* A macOS segmented control (segmented.py): a light track, the chosen segment raised. */
    QFrame#segmentTrack {{ background: {t.hover}; border-radius: {m}px; }}
    QToolButton#segmentItem {{
        background: transparent; border: none; border-radius: {s}px; padding: 3px 12px; color: {t.text};
    }}
    QToolButton#segmentItem:checked {{ background: {t.raised}; font-weight: 600; }}
    QToolButton#segmentItem:hover:!checked {{ color: {t.accent}; }}
    QToolButton#segmentItem:disabled {{ color: {t.muted}; }}

    QPushButton#recordButton {{
        background: {RECORD}; color: white; border: none; border-radius: 13px;
        padding: 4px 16px; font-weight: 700; min-height: 18px;
    }}
    QPushButton#recordButton:hover {{ background: #F05A5F; }}
    QPushButton#recordButton[recording="true"] {{ background: #8F1D21; }}
    QPushButton#recordButton:disabled {{ background: {t.border}; color: {t.muted}; }}
    QPushButton#primaryButton {{
        background: {t.accent_fill}; color: white; border: none; border-radius: {m}px;
        padding: 4px 16px; font-weight: 600; min-height: 18px;
    }}
    QPushButton#primaryButton:hover {{ background: {t.accent_hover}; }}
    QPushButton#primaryButton:disabled {{ background: {t.border}; color: {t.muted}; }}
    QPushButton#warningButton {{
        background: transparent; color: {WARNING}; border: 1px solid {WARNING};
        border-radius: {m}px; padding: 4px 12px; font-weight: 600;
    }}
    QLabel#recordTime {{ font-family: "{t.mono}"; font-size: 14px; font-weight: 600; color: {RECORD}; }}
    QProgressBar#levelMeter {{ border: none; border-radius: {s}px; background: {t.border}; }}
    QProgressBar#levelMeter::chunk {{ border-radius: {s}px; background: #30A46C; }}
    QToolButton#micButton {{ padding: 4px; }}

    QLabel#muted {{ color: {t.muted}; }}
    QLabel#welcomeTitle {{ font-size: 28px; font-weight: 700; }}
    QLabel#welcomeSubtitle {{ font-size: 14px; color: {t.muted}; }}
    QLabel#lectureTitle {{ font-size: 20px; font-weight: 700; }}
    QFrame#card {{ background: {t.card}; border: 1px solid {t.border}; border-radius: {m}px; padding: 8px; }}
    QLabel#cardTitle {{ font-weight: 700; font-size: 13px; }}

    QListWidget#lectureList {{ border: none; background: transparent; }}
    QListWidget#lectureList::item {{
        background: {t.card}; border: 1px solid {t.border}; border-radius: {m}px;
        padding: 8px 12px; margin: 4px 0;
    }}
    QListWidget#lectureList::item:hover {{ border-color: {t.accent}; }}

    /* Every find and ask field: a soft filled capsule like the sidebar's, no hard frame. */
    QLineEdit#sidebarSearch, QLineEdit#searchField {{
        background: {t.hover}; border: none; border-radius: {m}px; padding: 4px 6px; min-height: 18px;
    }}
    QLineEdit#searchField:focus {{ background: {t.card}; border: 1px solid {t.accent}; padding: 3px 5px; }}
    QTreeWidget#subjectTree {{ border: none; background: transparent; }}
    QTreeWidget#subjectTree::item {{ padding: 4px; border-radius: {s}px; }}
    QTreeWidget#subjectTree::item:hover {{ background: {t.hover}; }}
    QTreeWidget#subjectTree::item:selected {{ background: {t.accent_fill}; color: white; }}
    /* A lecture's row starts in the indent: one pill across both, not two blues side by side. */
    QTreeWidget#subjectTree::branch {{ background: transparent; }}
    QTreeWidget#subjectTree::branch:selected {{
        background: {t.accent_fill}; border-top-left-radius: {s}px; border-bottom-left-radius: {s}px;
    }}
    QTreeWidget#subjectTree::item:!has-children:selected {{
        border-top-left-radius: 0; border-bottom-left-radius: 0;
    }}

    QTextEdit#notesEdit {{ border: none; font-size: 15px; }}
    QToolButton#activityLabel {{ border: none; padding: 0 4px; }}
    QToolButton#activityLabel:hover {{ background: {t.hover}; border-radius: {s}px; }}
    QToolButton#activityPause {{ border: none; padding: 0 4px; }}
    QProgressBar#activityBar {{ border: none; border-radius: {s}px; background: {t.border}; }}
    QProgressBar#activityBar::chunk {{ border-radius: {s}px; background: {t.accent_fill}; }}
    QFrame#activityPopup {{ background: palette(window); border: 1px solid {t.border}; border-radius: {l}px; }}
    QFrame#rule {{ color: {t.border}; }}
    /* Efficiency page (efficiency_panel.py): grouped lists like System Settings. */
    QFrame#effGroup {{ background: {t.card}; border: 1px solid {t.border}; border-radius: {l}px; }}
    QFrame#effSeparator {{ background: {t.border}; border: none; }}
    QWidget#effRow, QWidget#effRow QLabel {{ background: transparent; }}
    QLabel#effTitle {{ font-size: 13px; color: {t.text}; }}
    QLabel#effImpact {{ font-size: 11px; color: {t.muted}; }}
    QLabel#effHeadline {{ font-size: 15px; font-weight: 700; color: {t.text}; }}
    QPushButton#effAdd {{ border: none; background: transparent; color: {t.accent}; padding: 2px 4px; }}
    QPushButton#effAdd:hover {{ background: {t.hover}; border-radius: {s}px; }}
    QPushButton#effAdd:disabled {{ color: {t.muted}; }}
    QLabel#effSection {{ font-size: 10px; font-weight: 600; letter-spacing: 0.6px; color: {t.muted}; }}
    QLabel#effValueText {{ font-size: 13px; color: {t.muted}; }}
    QLabel#effCaption {{ font-size: 11px; color: {t.muted}; }}
    QLabel#attValue {{ font-size: 22px; font-weight: 600; color: {t.text}; }}
    QToolButton#effMode {{
        background: {t.hover}; border: 2px solid transparent; border-radius: {l}px;
        padding: 5px 3px; color: {t.text}; font-size: 12px;
    }}
    QToolButton#effMode:hover:!checked {{ border: 2px solid {t.border}; }}
    QToolButton#effMode:checked {{ background: {t.card}; border: 2px solid {t.accent}; color: {t.accent}; font-weight: 600; }}
    QToolButton#effAdd {{ border: none; background: transparent; color: {t.accent}; padding: 4px 2px; }}
    QToolButton#effAdd::menu-indicator {{ image: none; width: 0px; }}
    QToolButton#effRemove {{ border: none; background: transparent; padding: 2px; border-radius: {s}px; }}
    QToolButton#effRemove:hover {{ background: {t.hover}; }}
    QToolButton#effStep {{
        border: none; background: {t.hover}; border-radius: 9px; min-width: 18px; max-width: 18px;
        min-height: 18px; max-height: 18px; padding: 0; font-weight: 600; color: {t.text};
    }}
    QToolButton#effStep:hover {{ background: {t.border}; }}
    QToolButton#effStep:disabled {{ color: {t.border}; background: transparent; }}
    QListWidget#effAppList {{ border: 1px solid {t.border}; border-radius: {m}px; background: transparent; }}
    QListWidget#effAppList::item {{ padding: 3px 4px; border-radius: {s}px; }}
    QListWidget#effAppList::item:hover {{ background: {t.hover}; }}
    QComboBox#effValue {{ border: none; background: transparent; color: {t.muted}; padding: 0 4px; }}
    QComboBox#effValue:hover {{ background: {t.hover}; border-radius: {s}px; }}
    QComboBox#effValue::drop-down {{ border: none; width: 0px; }}
    QListWidget#documentList::item {{ border-radius: {s}px; }}
    QListWidget#documentList::item:hover {{ background: {t.hover}; }}
    QListWidget#documentList::item:selected {{ background: {t.hover}; border: 1px solid {t.accent}; }}
    QLabel#slidePage {{ background: white; border: 1px solid {t.border}; }}
    QWidget#playerBar {{ border-top: 1px solid {t.border}; }}
    QToolButton#playButton {{ min-width: 26px; }}
    QLabel#practiceHeader, QLabel#planLabel {{ font-weight: 600; }}
    QLabel#practiceToday {{ font-size: 17px; font-weight: 700; }}
    QLabel#statValue {{ font-size: 20px; font-weight: 700; }}
    QLabel#practiceStem {{ font-size: 15px; font-weight: 600; }}
    """


def _window_rules(t: Tokens) -> str:
    if t.heritage:  # a plain grey window; the status bar in the normal text colour
        return f"QMainWindow {{ background: {t.window}; }} QStatusBar {{ background: {t.window}; border: none; }}"
    # The status bar lies on the backdrop (main_window paints it), which is deep at the bottom in both modes.
    return (
        "QStatusBar { background: transparent; border: none; color: rgba(255,255,255,0.92); }"
        " QStatusBar QLabel, QStatusBar QToolButton { color: rgba(255,255,255,0.92); }"
    )


def status_text_colour(t: Tokens | None = None) -> QColor:
    """Status bar messages: white on the glass backdrop, the window's text colour on heritage grey."""
    t = t or tokens()
    return qcolor(t.text) if t.heritage else QColor(255, 255, 255, 235)


TOOLTIP_DELAY_MS = 400  # hovering this long over a button explains it (Qt's default is 700)


class _QuickTips(QProxyStyle):
    """The platform style, with tooltips that come up sooner."""

    def styleHint(self, hint, option=None, widget=None, returnData=None) -> int:
        if hint == QStyle.StyleHint.SH_ToolTip_WakeUpDelay:
            return TOOLTIP_DELAY_MS
        return super().styleHint(hint, option, widget, returnData)


APPEARANCES = {"system": Qt.ColorScheme.Unknown, "light": Qt.ColorScheme.Light, "dark": Qt.ColorScheme.Dark}


def set_appearance(mode: str) -> None:
    """Light, dark, or whatever macOS is set to. The native toolbar and glass follow."""
    QGuiApplication.styleHints().setColorScheme(APPEARANCES.get(mode, Qt.ColorScheme.Unknown))


def restyle(app: QApplication | None = None) -> None:
    """Rebuild the stylesheet after the design or the appearance changed."""
    app = app or QApplication.instance()
    if app is not None:
        app.setStyleSheet(stylesheet())


def apply(app: QApplication) -> None:
    from .platform import quick_tooltips

    app.setStyle(_QuickTips())  # the app takes ownership
    quick_tooltips(TOOLTIP_DELAY_MS)
    app.setStyleSheet(stylesheet())
    # Switching macOS between light and dark while the app runs: rebuild with the new tokens.
    # Icons look their colour up when painted, so they follow by themselves.
    app.styleHints().colorSchemeChanged.connect(lambda _scheme: QTimer.singleShot(0, lambda: restyle(app)))
