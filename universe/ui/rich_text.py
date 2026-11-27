"""Formulas, graphs and diagrams in AI replies and study sheets.

``$…$`` and ``$$…$$`` hold LaTeX. It becomes HTML that Qt's text view can show: Greek letters
and symbols as Unicode, ``^``/``_`` as raised and lowered text, fractions and roots written out.
A fenced ``plot`` block draws function graphs, one ``y = …`` per line and an optional
``x = -3..5`` range; :func:`plot_image` paints them with Qt itself. Diagram blocks
(flowcharts, mind maps, comparisons, timelines, …) come from :mod:`diagrams`, and in a
:class:`RichBrowser` formulas are typeset as pictures by :mod:`formulas`. Anything that does not parse
stays visible as plain code, so nothing the AI wrote is lost.
"""

from __future__ import annotations

import ast
import hashlib
import html
import math
import re
from dataclasses import dataclass, field

import numpy as np
from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtCore import QUrl
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPainterPath, QPalette, QPen, QTextDocument
from PySide6.QtWidgets import QTextBrowser

from . import diagrams, formulas

# --- formulas -------------------------------------------------------------------

SYMBOLS = {
    # Greek
    **{name: chr(code) for name, code in {
        "alpha": 0x3B1, "beta": 0x3B2, "gamma": 0x3B3, "delta": 0x3B4, "epsilon": 0x3B5, "varepsilon": 0x3B5, "zeta": 0x3B6,
        "eta": 0x3B7, "theta": 0x3B8, "vartheta": 0x3D1, "iota": 0x3B9, "kappa": 0x3BA, "lambda": 0x3BB, "mu": 0x3BC, "nu": 0x3BD,
        "xi": 0x3BE, "pi": 0x3C0, "rho": 0x3C1, "sigma": 0x3C3, "tau": 0x3C4, "upsilon": 0x3C5, "phi": 0x3C6, "varphi": 0x3C6,
        "chi": 0x3C7, "psi": 0x3C8, "omega": 0x3C9, "Gamma": 0x393, "Delta": 0x394, "Theta": 0x398, "Lambda": 0x39B, "Xi": 0x39E,
        "Pi": 0x3A0, "Sigma": 0x3A3, "Phi": 0x3A6, "Psi": 0x3A8, "Omega": 0x3A9,
    }.items()},
    # operators and relations
    "cdot": "·", "times": "×", "div": "÷", "pm": "±", "mp": "∓", "leq": "≤", "le": "≤", "geq": "≥", "ge": "≥", "neq": "≠", "ne": "≠",
    "approx": "≈", "sim": "∼", "equiv": "≡", "propto": "∝", "infty": "∞", "to": "→", "rightarrow": "→", "leftarrow": "←",
    "Rightarrow": "⇒", "implies": "⇒", "Leftarrow": "⇐", "Leftrightarrow": "⇔", "iff": "⇔", "mapsto": "↦", "in": "∈", "notin": "∉",
    "subset": "⊂", "subseteq": "⊆", "supset": "⊃", "cup": "∪", "cap": "∩", "setminus": "∖", "emptyset": "∅", "varnothing": "∅",
    "forall": "∀", "exists": "∃", "neg": "¬", "lnot": "¬", "land": "∧", "wedge": "∧", "lor": "∨", "vee": "∨", "partial": "∂",
    "nabla": "∇", "sum": "∑", "prod": "∏", "int": "∫", "iint": "∬", "oint": "∮", "ldots": "…", "dots": "…", "cdots": "⋯",
    "vdots": "⋮", "circ": "∘", "degree": "°", "perp": "⊥", "parallel": "∥", "angle": "∠", "mid": "|", "ast": "∗", "star": "⋆",
    "langle": "⟨", "rangle": "⟩", "lfloor": "⌊", "rfloor": "⌋", "lceil": "⌈", "rceil": "⌉", "prime": "′", "hbar": "ℏ", "ell": "ℓ",
    "%": "%", "$": "$", "{": "{", "}": "}", "_": "_", "&": "&amp;", "#": "#",
    ",": " ", ";": " ", ":": " ", "!": "", " ": " ", "quad": " ", "qquad": "  ",
}
FUNCTIONS = {"sin", "cos", "tan", "cot", "arcsin", "arccos", "arctan", "sinh", "cosh", "tanh", "log", "ln", "lg", "exp", "lim",
             "max", "min", "sup", "inf", "det", "dim", "ker", "deg", "gcd", "arg", "Pr", "mod"}
BLACKBOARD = {"R": "ℝ", "N": "ℕ", "Z": "ℤ", "Q": "ℚ", "C": "ℂ", "P": "ℙ"}
ACCENTS = {"vec": "⃗", "hat": "̂", "tilde": "̃", "dot": "̇", "ddot": "̈"}
IGNORED = {"left", "right", "big", "Big", "bigg", "Bigg", "displaystyle", "textstyle", "limits", "nolimits"}
_SIMPLE = re.compile(r"^[\w′.,]{1,6}$")
_SPACED = set("≤≥≠≈∼≡∝→←⇒⇐⇔↦∈∉⊂⊆⊃∪∩·×÷±∓∧∨")
_ATOM = re.compile(r"^(\d+(?:[.,]\d+)?|[^\W\d_]′?)$")


class _Latex:
    """A small recursive reader: ``group`` is a ``{…}`` or one token, ``run`` reads until a stop."""

    def __init__(self, source: str):
        self.s = source
        self.i = 0

    def run(self, stop: str = "") -> str:
        out = []
        while self.i < len(self.s):
            ch = self.s[self.i]
            if stop and ch == stop:
                self.i += 1
                return "".join(out)
            if ch in "^_":
                self.i += 1
                tag = "sup" if ch == "^" else "sub"
                out.append(f"<{tag}>{self.group()}</{tag}>")
            elif ch == "\\":
                out.append(self.command())
            elif ch == "{":
                self.i += 1
                out.append(self.run("}"))
            elif ch == "}":
                raise ValueError("unbalanced }")
            elif ch == "&":
                self.i += 1
                out.append(" ")
            else:
                self.i += 1
                out.append(self.char(ch))
        if stop:
            raise ValueError("missing }")
        return "".join(out)

    def group(self) -> str:
        while self.i < len(self.s) and self.s[self.i] == " ":
            self.i += 1
        if self.i >= len(self.s):
            raise ValueError("missing argument")
        ch = self.s[self.i]
        if ch == "{":
            self.i += 1
            return self.run("}")
        if ch == "\\":
            return self.command()
        self.i += 1
        return self.char(ch)

    def raw_group(self) -> str:
        """``{text}`` as it is written, for \\text and friends."""
        while self.i < len(self.s) and self.s[self.i] == " ":
            self.i += 1
        if self.i >= len(self.s) or self.s[self.i] != "{":
            return ""
        depth, start = 0, self.i
        while self.i < len(self.s):
            depth += {"{": 1, "}": -1}.get(self.s[self.i], 0)
            self.i += 1
            if depth == 0:
                return self.s[start + 1 : self.i - 1]
        raise ValueError("missing }")

    def command(self) -> str:
        self.i += 1  # the backslash
        if self.i < len(self.s) and not self.s[self.i].isalpha():
            ch = self.s[self.i]
            self.i += 1
            if ch == "\\":
                return "<br>"
            return SYMBOLS.get(ch, html.escape(ch))
        start = self.i
        while self.i < len(self.s) and self.s[self.i].isalpha():
            self.i += 1
        name = self.s[start : self.i]
        if name in ("frac", "dfrac", "tfrac"):
            top, bottom = self.group(), self.group()
            if _SIMPLE.match(_plain(top)) and _SIMPLE.match(_plain(bottom)):
                return f"<sup>{top}</sup>⁄<sub>{bottom}</sub>"
            wrap = lambda part: part if _ATOM.match(_plain(part)) else f"({part})"  # noqa: E731
            return f"{wrap(top)}/{wrap(bottom)}"
        if name == "sqrt":
            index = ""
            if self.i < len(self.s) and self.s[self.i] == "[":
                end = self.s.index("]", self.i)
                index = f"<sup>{html.escape(self.s[self.i + 1 : end])}</sup>"
                self.i = end + 1
            body = self.group()
            return f"{index}√{body}" if _SIMPLE.match(_plain(body)) else f"{index}√({body})"
        if name in ("text", "textrm", "mathrm", "operatorname", "textnormal", "mbox"):
            return f"<span style='font-style:normal'>{html.escape(self.raw_group())}</span>"
        if name in ("mathbf", "textbf", "boldsymbol", "bm"):
            return f"<b>{self.group()}</b>"
        if name in ("mathit", "textit", "emph"):
            return f"<i>{self.group()}</i>"
        if name in ("mathbb", "Bbb"):
            text = self.raw_group()
            return "".join(BLACKBOARD.get(c, c) for c in text)
        if name in ("overline", "bar"):
            return f"<span style='text-decoration:overline'>{self.group()}</span>"
        if name == "underline":
            return f"<u>{self.group()}</u>"
        if name in ACCENTS:
            body = self.group()
            return body + ACCENTS[name] if len(_plain(body)) == 1 else body
        if name in ("binom", "tbinom", "dbinom"):
            return f"({self.group()} über {self.group()})"
        if name in ("begin", "end"):
            self.raw_group()  # matrices and cases read fine as rows
            return "" if name == "begin" else ""
        if name in IGNORED:
            return ""
        if name in FUNCTIONS:
            return f"<span style='font-style:normal'>{name}</span> "
        if name in SYMBOLS:
            symbol = SYMBOLS[name]
            return f"\u2009{symbol}\u2009" if symbol in _SPACED else symbol
        return html.escape("\\" + name)

    @staticmethod
    def char(ch: str) -> str:
        if ch.isalpha() and ch.isascii():
            return f"<i>{ch}</i>"
        if ch in "=<>+":
            return f" {html.escape(ch)} "
        if ch == "-":
            return " − "
        if ch == "*":
            return "·"
        if ch == "'":
            return "′"
        if ch == "~":
            return " "
        if ch.isspace():
            return ""  # spaces in LaTeX maths mean nothing; the spacing comes from the symbols
        return html.escape(ch)


def _plain(fragment: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", fragment)).strip()


def latex_html(source: str) -> str:
    """One formula as HTML; the source itself, as code, when it does not parse."""
    try:
        out = _Latex(source.strip()).run()
    except (ValueError, IndexError):
        return f"<code>{html.escape(source)}</code>"
    # A sign, not a subtraction: no spaces at the start, after "(" or after a relation.
    return re.sub(r"(^|[(\[{=≤≥≠≈±,]|<su[bp]>)\s*\u2009−\u2009", r"\1−", out).replace("\u2009\u2009", "\u2009")


# --- graphs ---------------------------------------------------------------------


@dataclass
class Plot:
    curves: list[tuple[str, object]] = field(default_factory=list)  # (label, compiled expression)
    x_range: tuple[float, float] = (-5.0, 5.0)
    y_range: tuple[float, float] | None = None
    points: list[tuple[float, float]] = field(default_factory=list)
    title: str = ""

    @property
    def key(self) -> str:
        text = repr((self.title, [c[0] for c in self.curves], self.x_range, self.y_range, self.points))
        return hashlib.sha1(text.encode()).hexdigest()[:12]


_ALLOWED_FUNCS = {
    "sin": np.sin, "cos": np.cos, "tan": np.tan, "asin": np.arcsin, "acos": np.arccos, "atan": np.arctan, "arcsin": np.arcsin,
    "arccos": np.arccos, "arctan": np.arctan, "sinh": np.sinh, "cosh": np.cosh, "tanh": np.tanh, "exp": np.exp, "ln": np.log,
    "log": np.log, "log10": np.log10, "log2": np.log2, "sqrt": np.sqrt, "abs": np.abs, "floor": np.floor, "ceil": np.ceil,
    "sign": np.sign,
}
_CONSTANTS = {"pi": math.pi, "e": math.e}
_NODES = (ast.Expression, ast.BinOp, ast.UnaryOp, ast.Constant, ast.Name, ast.Load, ast.Call,
          ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Pow, ast.Mod, ast.USub, ast.UAdd)
_RANGE = re.compile(r"^\s*x\s*(?:=|:|in)\s*\[?\s*(-?[\d.]+(?:e-?\d+)?)\s*(?:\.\.|,|to|bis|…)\s*(-?[\d.]+(?:e-?\d+)?)\s*\]?\s*$", re.I)
_YRANGE = re.compile(r"^\s*y\s*(?:=|:|in)\s*\[?\s*(-?[\d.]+)\s*(?:\.\.|,|to|bis|…)\s*(-?[\d.]+)\s*\]?\s*$", re.I)
_CURVE = re.compile(r"^\s*(?:([A-Za-z]\w*)\s*\(\s*x\s*\)|y)\s*=\s*(.+?)\s*$")
_POINT = re.compile(r"\(\s*(-?[\d.]+)\s*[,;|]\s*(-?[\d.]+)\s*\)")


def compile_expression(text: str):
    """A safe ``f(x)``: arithmetic, ``x``, pi, e and the usual functions; ValueError otherwise."""
    text = text.replace("^", "**").replace("·", "*").replace("×", "*").replace("−", "-").replace("²", "**2").replace("³", "**3")
    text = re.sub(r"(\d)\s*([a-zA-Z(])", r"\1*\2", text)  # 2x → 2*x, 3(x+1) → 3*(x+1)
    text = re.sub(r"\)\s*([\w(])", r")*\1", text)  # (x+1)(x-1)
    text = re.sub(r"\bx\s*\(", "x*(", text)
    try:
        tree = ast.parse(text, mode="eval")
    except SyntaxError as exc:
        raise ValueError(str(exc)) from exc
    for node in ast.walk(tree):
        if not isinstance(node, _NODES):
            raise ValueError(f"not allowed: {type(node).__name__}")
        if isinstance(node, ast.Name) and node.id not in _ALLOWED_FUNCS and node.id not in _CONSTANTS and node.id != "x":
            raise ValueError(f"unknown name {node.id}")
        if isinstance(node, ast.Call) and (not isinstance(node.func, ast.Name) or node.func.id not in _ALLOWED_FUNCS or node.keywords):
            raise ValueError("unknown function")
        if isinstance(node, ast.Constant) and not isinstance(node.value, (int, float)):
            raise ValueError("only numbers")
    code = compile(tree, "<plot>", "eval")

    def f(x: np.ndarray) -> np.ndarray:
        with np.errstate(all="ignore"):
            y = eval(code, {"__builtins__": {}}, {**_ALLOWED_FUNCS, **_CONSTANTS, "x": x})  # noqa: S307 - the tree is whitelisted above
        return np.broadcast_to(np.asarray(y, dtype=float), x.shape)

    f(np.linspace(-1, 1, 3))  # fails here, not while painting
    return f


def parse_plot(block: str) -> Plot | None:
    """A ``plot`` block, or None when no line in it can be drawn."""
    plot = Plot()
    for line in block.splitlines():
        line = line.strip().rstrip(";")
        if not line or line.startswith("#"):
            continue
        if m := _RANGE.match(line):
            low, high = float(m.group(1)), float(m.group(2))
            if high > low:
                plot.x_range = (low, high)
        elif m := _YRANGE.match(line):
            low, high = float(m.group(1)), float(m.group(2))
            if high > low:
                plot.y_range = (low, high)
        elif line.lower().startswith(("title:", "titel:")):
            plot.title = line.split(":", 1)[1].strip()[:80]
        elif line.lower().startswith(("points:", "punkte:")):
            plot.points += [(float(a), float(b)) for a, b in _POINT.findall(line)][:40]
        elif m := _CURVE.match(line):
            try:
                plot.curves.append((line.strip(), compile_expression(m.group(2))))
            except (ValueError, TypeError, ZeroDivisionError, OverflowError):
                continue
        if len(plot.curves) >= 5:
            break
    return plot if plot.curves or plot.points else None


PLOT_SIZE = (520, 320)
PALETTE = ["#2f6fdf", "#d9534f", "#2e9e5b", "#b26ad1", "#e08a1e"]


def plot_image(plot: Plot, text_color: QColor, scale: float = 2.0, width: int = PLOT_SIZE[0], height: int = PLOT_SIZE[1]) -> QImage:
    """The graph, painted at ``scale`` for sharp text on Retina screens."""
    image = QImage(int(width * scale), int(height * scale), QImage.Format_ARGB32_Premultiplied)
    image.fill(Qt.transparent)
    image.setDevicePixelRatio(scale)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.Antialiasing)
    font = QFont()
    font.setPointSizeF(9)
    painter.setFont(font)

    x0, x1 = plot.x_range
    xs = np.linspace(x0, x1, 600)
    ys = [np.where(np.isfinite(y := f(xs)), y, np.nan) for _, f in plot.curves]
    if plot.y_range:
        y0, y1 = plot.y_range
    else:
        values = np.concatenate([y[np.isfinite(y)] for y in ys] + [np.array([p[1] for p in plot.points] or [0.0])])
        values = values if values.size else np.array([-1.0, 1.0])
        y0, y1 = np.percentile(values, [2, 98]) if values.size > 20 else (values.min(), values.max())
        y0, y1 = float(y0), float(y1)
        if 0 < y0 < (y1 - y0) * 0.3:
            y0 = 0.0  # the x axis is nearly in view anyway: show it
        if -(y1 - y0) * 0.3 < y1 < 0:
            y1 = 0.0
        if y1 - y0 < 1e-9:
            y0, y1 = y0 - 1, y1 + 1
        pad = (y1 - y0) * 0.08
        y0, y1 = y0 - pad, y1 + pad

    left, top = 44.0, 28.0 if plot.title else 14.0
    area = QRectF(left, top, width - left - 14, height - top - 30 - 16 * min(len(plot.curves), 5) / 2)

    def to_px(x: float, y: float) -> QPointF:
        return QPointF(area.left() + (x - x0) / (x1 - x0) * area.width(), area.bottom() - (y - y0) / (y1 - y0) * area.height())

    muted = QColor(text_color)
    muted.setAlphaF(0.18)
    label = QColor(text_color)
    label.setAlphaF(0.75)
    for value in _ticks(x0, x1):
        p = to_px(value, y0)
        painter.setPen(QPen(muted, 1))
        painter.drawLine(QPointF(p.x(), area.top()), QPointF(p.x(), area.bottom()))
        painter.setPen(label)
        painter.drawText(QRectF(p.x() - 30, area.bottom() + 3, 60, 14), Qt.AlignHCenter, _fmt(value))
    for value in _ticks(y0, y1):
        p = to_px(x0, value)
        painter.setPen(QPen(muted, 1))
        painter.drawLine(QPointF(area.left(), p.y()), QPointF(area.right(), p.y()))
        painter.setPen(label)
        painter.drawText(QRectF(0, p.y() - 7, left - 5, 14), Qt.AlignRight | Qt.AlignVCenter, _fmt(value))
    axis = QPen(label, 1.3)
    painter.setPen(axis)
    if x0 <= 0 <= x1:
        painter.drawLine(to_px(0, y0), to_px(0, y1))
    if y0 <= 0 <= y1:
        painter.drawLine(to_px(x0, 0), to_px(x1, 0))

    painter.save()
    painter.setClipRect(area)
    span = y1 - y0
    for n, y in enumerate(ys):
        path, drawing = QPainterPath(), False
        for i, (x, value) in enumerate(zip(xs, y)):
            if not np.isfinite(value) or (i and np.isfinite(y[i - 1]) and abs(value - y[i - 1]) > span * 3):
                drawing = False  # a pole or a gap: lift the pen
                if not np.isfinite(value):
                    continue
            point = to_px(x, float(np.clip(value, y0 - span * 4, y1 + span * 4)))
            path.lineTo(point) if drawing else path.moveTo(point)
            drawing = True
        painter.setPen(QPen(QColor(PALETTE[n % len(PALETTE)]), 2.2))
        painter.drawPath(path)
    painter.setBrush(QColor(text_color))
    painter.setPen(Qt.NoPen)
    for x, y in plot.points:
        painter.drawEllipse(to_px(x, y), 3.5, 3.5)
    painter.restore()

    painter.setPen(QColor(text_color))
    if plot.title:
        bold = QFont(font)
        bold.setBold(True)
        painter.setFont(bold)
        painter.drawText(QRectF(0, 4, width, 18), Qt.AlignHCenter, plot.title)
        painter.setFont(font)
    legend_y = area.bottom() + 20
    x = left
    for n, (text, _) in enumerate(plot.curves):
        painter.setPen(QPen(QColor(PALETTE[n % len(PALETTE)]), 3))
        painter.drawLine(QPointF(x, legend_y + 7), QPointF(x + 16, legend_y + 7))
        painter.setPen(QColor(text_color))
        caption = text if len(text) <= 38 else text[:37] + "…"
        w = painter.fontMetrics().horizontalAdvance(caption)
        painter.drawText(QPointF(x + 21, legend_y + 11), caption)
        x += w + 40
        if x > width - 120 and n + 1 < len(plot.curves):
            x, legend_y = left, legend_y + 16
    painter.end()
    return image


def _ticks(low: float, high: float, target: int = 6) -> list[float]:
    raw = (high - low) / target
    magnitude = 10 ** math.floor(math.log10(raw)) if raw > 0 else 1
    step = next(m * magnitude for m in (1, 2, 2.5, 5, 10) if m * magnitude >= raw)
    first = math.ceil(low / step) * step
    return [round(first + i * step, 10) for i in range(int((high - first) / step) + 1)]


def _fmt(value: float) -> str:
    return f"{value:g}" if abs(value) < 1e5 else f"{value:.1e}"


# --- a whole reply ----------------------------------------------------------------

PLOT_NAMES = {"plot", "graph", "graphik", "grafik", "funktion", "function"}
_BLOCK = re.compile(r"^[ \t]*```+[ \t]*([A-Za-zäöüÄÖÜ][\w -]*?)[ \t]*\n(.*?)^[ \t]*```+[ \t]*$", re.S | re.M)
_LOOSE = re.compile(
    r"^[ \t]*(?:[-*•][ \t]+)?(?:\*\*)?(?:type|typ)(?:\*\*)?[ \t]*:[ \t]*("
    + "|".join(sorted((re.escape(k) for k in (*diagrams.KINDS, *diagrams.ALIASES)), key=len, reverse=True))
    + r")[ \t]*\n((?:[ \t]*\S[^\n]*(?:\n|$))+)",
    re.I | re.M,
)
_DISPLAY = re.compile(r"\$\$(.+?)\$\$|\\\[(.+?)\\\]", re.S)
_INLINE = re.compile(r"(?<![\\$\w])\$(?!\s)([^$\n]{1,300}?)(?<![\s\\])\$(?![\d$])|\\\((.+?)\\\)")
_CODE = re.compile(r"^[ \t]*```.*?^[ \t]*```[ \t]*$|`[^`\n]+`", re.S | re.M)
TOKEN = "zqxformula{}zqx"


def _unicode_formula(latex: str, display: bool) -> str:
    body = latex_html(latex)
    return f"<span style='font-size:large'>{body}</span>" if display else body


def _plain_picture(visual) -> str:
    if isinstance(visual, Plot):
        return f"<img src='plot:{visual.key}' width='{PLOT_SIZE[0]}' height='{PLOT_SIZE[1]}'>"
    return f"<img src='diagram:{visual.key}'>"


def prepare(markdown: str, formula=_unicode_formula, picture=_plain_picture) -> tuple[str, dict[str, str], list]:
    """Markdown with formulas, graphs and diagrams swapped for tokens a Markdown reader leaves alone.

    ``formula(latex, display)`` and ``picture(plot_or_diagram)`` give the HTML for each.
    Returns the text, token → HTML, and the graphs and diagrams found.
    """
    pieces: dict[str, str] = {}
    visuals: list = []

    def keep(fragment: str) -> str:
        token = TOKEN.format(len(pieces))
        pieces[token] = fragment
        return token

    def block(match: re.Match) -> str:
        name = match.group(1).strip().lower()
        if name in PLOT_NAMES:
            visual = parse_plot(match.group(2))
        elif name == "mermaid" or name in diagrams.BLOCK_NAMES:
            visual = diagrams.parse(match.group(2), name)
        else:
            return match.group(0)
        if visual is None:
            return match.group(0)
        visuals.append(visual)
        return "\n\n" + keep(picture(visual)) + "\n\n"

    markdown = _BLOCK.sub(block, markdown)

    def loose(match: re.Match) -> str:
        visual = diagrams.parse(f"type: {match.group(1)}\n{match.group(2)}")
        if visual is None:
            return match.group(0)
        visuals.append(visual)
        return "\n\n" + keep(picture(visual)) + "\n\n"

    # A model now and then forgets the fence and writes "- type: compare" with the lines under it:
    # still a picture, but only outside code blocks.
    parts = re.split(r"(^[ \t]*```.*?^[ \t]*```[ \t]*$)", markdown, flags=re.S | re.M)
    markdown = "".join(part if i % 2 else _LOOSE.sub(loose, part) for i, part in enumerate(parts))
    # Code stays code: set it aside so a "$" inside it is not taken for a formula.
    code: dict[str, str] = {}

    def hide(match: re.Match) -> str:
        token = f"zqxcode{len(code)}zqx"
        code[token] = match.group(0)
        return token

    markdown = _CODE.sub(hide, markdown)
    markdown = _DISPLAY.sub(lambda m: "\n\n" + keep(formula(m.group(1) or m.group(2), True)) + "\n\n", markdown)
    markdown = _INLINE.sub(lambda m: keep(formula(m.group(1) or m.group(2), False)), markdown)
    for token, original in code.items():
        markdown = markdown.replace(token, original)
    return markdown, pieces, visuals


def finish(rendered: str, pieces: dict[str, str]) -> str:
    """The Markdown reader's HTML with the formulas and pictures put back; one alone in its
    paragraph is centred, like a displayed equation."""
    for token, fragment in pieces.items():
        alone = re.compile(rf"<p([^>]*)>(\s*<span[^>]*>)?{token}(</span>)?\s*</p>")
        rendered, count = alone.subn(lambda m, f=fragment: f"<p{m.group(1)} align='center'>{f}</p>", rendered, count=1)
        if not count:
            rendered = rendered.replace(token, fragment)
    return rendered


def formula_label_html(text: str) -> str | None:
    """Plain text with formulas (a question, an answer option) as label HTML; None without any."""
    pattern = re.compile(f"{_DISPLAY.pattern}|{_INLINE.pattern}", re.S)
    out, last, found = [], 0, False
    for match in pattern.finditer(text):
        latex = next((g for g in match.groups() if g), None)
        if latex is None:
            continue
        found = True
        out.append(html.escape(text[last : match.start()]).replace("\n", "<br>"))
        out.append(latex_html(latex))
        last = match.end()
    if not found:
        return None
    out.append(html.escape(text[last:]).replace("\n", "<br>"))
    return "".join(out)


def set_label_text(label, text: str) -> None:
    """A QLabel shows ``text`` as it is, or with its formulas readable when it has any."""
    from PySide6.QtCore import Qt as _Qt

    rich = formula_label_html(text)
    label.setTextFormat(_Qt.TextFormat.RichText if rich else _Qt.TextFormat.PlainText)
    label.setText(rich or text)


def reply_html(markdown: str, to_html) -> tuple[str, list]:
    """A reply as HTML, formulas as Unicode text; ``to_html`` is the plain Markdown reader.
    :meth:`RichBrowser.reply_html` typesets formulas and paints the pictures."""
    text, pieces, visuals = prepare(markdown)
    return finish(to_html(text), pieces), visuals


class RichBrowser(QTextBrowser):
    """A text view that shows typeset formulas (``math:``), graphs (``plot:``) and diagrams (``diagram:``)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._sources: dict[str, object] = {}  # url → Formula, Plot or (Diagram, width)
        self._images: dict[str, QImage] = {}

    @property
    def scale(self) -> float:
        """Device pixels per point: pictures drawn at the screen's own density, so Qt never shrinks
        them (shrinking loses the thin strokes of "=" and "+")."""
        return max(1.0, self.devicePixelRatioF())

    def content_width(self) -> float:
        margin = self.document().documentMargin()
        return max(300.0, min(float(diagrams.MAX_WIDTH), self.viewport().width() - 2 * margin - 28))

    def reply_html(self, markdown: str, to_html) -> str:
        text, pieces, _ = prepare(markdown, self._formula, self._picture)
        return finish(to_html(text), pieces)

    def add_plots(self, visuals: list) -> None:
        """For HTML built by the module's :func:`reply_html`."""
        for visual in visuals:
            self._picture(visual)

    def _formula(self, latex: str, display: bool) -> str:
        # Computer Modern looks smaller than the interface font at the same size.
        # mathtext counts 72 points per inch; Qt's text follows the screen's logical dpi.
        size = self.font().pointSizeF() * self.logicalDpiY() / 72 * (1.5 if display else 1.22)
        typeset = formulas.typeset(latex, round(size, 1), self.scale)
        if typeset is None:
            return _unicode_formula(latex, display)
        url = "math:" + hashlib.sha1(f"{latex}|{size:.1f}|{self.scale}".encode()).hexdigest()[:14]
        self._sources[url] = typeset
        alt = html.escape(latex, quote=True)
        return f"<img src='{url}' width='{typeset.width:.0f}' height='{typeset.height:.0f}' style='vertical-align: middle' alt='{alt}'>"

    def _picture(self, visual) -> str:
        if isinstance(visual, Plot):
            url = f"plot:{visual.key}"
            self._sources[url] = visual
            return f"<img src='{url}' width='{PLOT_SIZE[0]}' height='{PLOT_SIZE[1]}'>"
        width = self.content_width()
        url = f"diagram:{visual.key}-{int(width)}"
        self._sources[url] = (visual, width)
        image = self._image(url)
        if image is None:
            return ""
        return f"<img src='{url}' width='{image.width() / image.devicePixelRatio():.0f}' height='{image.height() / image.devicePixelRatio():.0f}'>"

    def _image(self, url: str) -> QImage | None:
        if url in self._images:
            return self._images[url]
        source = self._sources.get(url)
        text = self.palette().color(QPalette.ColorRole.Text)
        if isinstance(source, formulas.Formula):
            image = source.image(text)
        elif isinstance(source, Plot):
            image = plot_image(source, text, self.scale)
        elif isinstance(source, tuple):
            diagram, width = source
            image = diagrams.paint(diagram, width, text, self.palette().color(QPalette.ColorRole.Base), self.scale)
        else:
            return None
        self._images[url] = image
        return image

    def changeEvent(self, event) -> None:
        if event.type() == event.Type.PaletteChange:
            self._images.clear()  # light/dark switch: repaint in the new colours
        if event.type() == event.Type.DevicePixelRatioChange:
            self._images.clear()
        super().changeEvent(event)

    def loadResource(self, kind: int, url: QUrl):
        if url.scheme() in ("plot", "math", "diagram") and kind == QTextDocument.ResourceType.ImageResource.value:
            image = self._image(url.toString())
            if image is not None:
                return image
        return super().loadResource(kind, url)
