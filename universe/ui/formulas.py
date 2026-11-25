"""Typeset formulas: LaTeX → a picture, with real fractions, roots, limits and big operators.

matplotlib's mathtext does the typesetting (Computer Modern, like LaTeX). It loads once, on the
first formula. What mathtext cannot set (``cases``, matrices, …) or a machine without matplotlib
falls back to :func:`rich_text.latex_html`, readable text with Unicode symbols.
"""

from __future__ import annotations

import re
import threading
from functools import lru_cache

import numpy as np
from PySide6.QtGui import QColor, QImage

_lock = threading.Lock()
_parser = None
_UNSUPPORTED = re.compile(r"\\begin\{|\\end\{|\\\\|&")
_DROP = re.compile(r"\\(displaystyle|textstyle|limits|nolimits)\b")
_SWAP = {r"\dfrac": r"\frac", r"\tfrac": r"\frac", r"\dbinom": r"\binom", r"\tbinom": r"\binom",
         r"\le ": r"\leq ", r"\ge ": r"\geq ", r"\implies": r"\Rightarrow", r"\iff": r"\Leftrightarrow",
         r"\lvert": "|", r"\rvert": "|", r"\varnothing": r"\emptyset", r"\textrm": r"\mathrm", r"\textbf": r"\mathbf",
         r"\textit": r"\mathit", r"\mbox": r"\text", r"\bm": r"\mathbf", r"\boldsymbol": r"\mathbf"}


def available() -> bool:
    return _get_parser() is not None


def _get_parser():
    global _parser
    with _lock:
        if _parser is None:
            try:
                import matplotlib

                matplotlib.use("Agg", force=False)
                matplotlib.rcParams["mathtext.fontset"] = "cm"
                matplotlib.rcParams["mathtext.default"] = "it"
                from matplotlib.mathtext import MathTextParser

                _parser = MathTextParser("agg")
            except Exception:  # not installed or broken: the Unicode fallback takes over
                _parser = False
        return _parser or None


def clean(latex: str) -> str:
    text = _DROP.sub("", latex.strip())
    for old, new in _SWAP.items():
        text = text.replace(old, new)
    return text


class Formula:
    """A typeset formula: an alpha mask, its size in logical pixels and how far it reaches below the baseline."""

    __slots__ = ("mask", "width", "height", "depth", "scale")

    def __init__(self, mask: np.ndarray, depth: float, scale: float):
        self.mask, self.scale = mask, scale
        self.height, self.width = mask.shape[0] / scale, mask.shape[1] / scale
        self.depth = depth / scale

    def image(self, color: QColor) -> QImage:
        """The formula in ``color`` on transparent ground, at ``scale`` device pixels per point."""
        h, w = self.mask.shape
        rgba = np.empty((h, w, 4), dtype=np.uint8)
        alpha = self.mask.astype(np.uint16)
        # Premultiplied BGRA, the byte order QImage.Format_ARGB32_Premultiplied uses on little-endian machines.
        rgba[..., 0] = (alpha * color.blue() // 255).astype(np.uint8)
        rgba[..., 1] = (alpha * color.green() // 255).astype(np.uint8)
        rgba[..., 2] = (alpha * color.red() // 255).astype(np.uint8)
        rgba[..., 3] = self.mask
        image = QImage(rgba.data, w, h, w * 4, QImage.Format_ARGB32_Premultiplied).copy()
        image.setDevicePixelRatio(self.scale)
        return image


@lru_cache(maxsize=512)
def typeset(latex: str, size: float, scale: float = 2.0, axis: float = 0.3) -> Formula | None:
    """``latex`` at ``size`` points, or None when mathtext cannot set it.

    The picture is padded so that its middle sits ``axis`` em above the baseline: shown with
    ``vertical-align: middle`` it then lines up with the text around it.
    """
    source = clean(latex)
    if not source or _UNSUPPORTED.search(source):
        return None
    parser = _get_parser()
    if parser is None:
        return None
    from matplotlib.font_manager import FontProperties

    try:
        with _lock:
            result = parser.parse(f"${source}$", dpi=72 * scale, prop=FontProperties(size=size))
    except Exception:
        return None
    mask = np.asarray(result.image, dtype=np.uint8)
    if mask.size == 0 or not mask.any():
        return None
    depth = float(result.depth)
    pad = 2
    mask = np.pad(mask, pad)
    depth += pad
    above, below = mask.shape[0] - depth, depth
    shift = axis * size * scale  # where the middle should be, above the baseline
    extra = (above - below) - 2 * shift  # >0: too much on top, pad the bottom
    if extra > 0:
        mask = np.pad(mask, ((0, int(round(extra))), (0, 0)))
        depth += int(round(extra))
    elif extra < 0:
        mask = np.pad(mask, ((int(round(-extra)), 0), (0, 0)))
    return Formula(np.ascontiguousarray(mask), depth, scale)
