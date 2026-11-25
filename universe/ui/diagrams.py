"""Diagrams in AI replies and study sheets, painted with Qt: something to look at besides text.

A fenced block becomes a picture. Two ways to write one:

* ``diagram`` (or ``flow``, ``mindmap``, ``timeline``, …) with a ``type:`` line and a few plain lines::

      type: flow            A -> B -> C           (also "A -->|label| B")
      type: cycle           Plan -> Do -> Check -> Act
      type: mindmap / tree  an indented "- " list; "Aktiva: Anlagevermögen, Umlaufvermögen" splits
      type: compare         Aktiva | Passiva, one row per line
      type: timeline        1494: Pacioli beschreibt die Doppik
      type: bars / pie      Eigenkapital: 40

* ``mermaid``: the subset small models write by themselves: ``graph``/``flowchart``,
  ``mindmap``, ``pie`` and ``timeline``.

Anything that does not parse stays a code block, so nothing written is lost.
"""

from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass, field

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QImage, QPainter, QPainterPath, QPen, QPolygonF

KINDS = ("flow", "cycle", "mindmap", "tree", "compare", "timeline", "bars", "pie")
ALIASES = {
    "flowchart": "flow", "process": "flow", "ablauf": "flow", "prozess": "flow", "kreislauf": "cycle", "zyklus": "cycle",
    "mind map": "mindmap", "mind-map": "mindmap", "concept": "mindmap", "begriffe": "mindmap", "hierarchy": "tree",
    "hierarchie": "tree", "baum": "tree", "gliederung": "tree", "vergleich": "compare", "comparison": "compare",
    "table": "compare", "zeitstrahl": "timeline", "zeitleiste": "timeline", "bar": "bars", "balken": "bars",
    "chart": "bars", "kreis": "pie", "torte": "pie", "kuchen": "pie", "donut": "pie",
}
BLOCK_NAMES = {"diagram", "diagramm", "schaubild", "visual", *KINDS, *ALIASES}
PALETTE = ["#2f6fdf", "#e07b39", "#2e9e5b", "#b05cc8", "#d64f6a", "#1f9eaa", "#a8862b", "#5c6bc0"]
MAX_WIDTH = 640


@dataclass
class Node:
    label: str
    children: list[Node] = field(default_factory=list)


@dataclass
class Diagram:
    kind: str
    title: str = ""
    nodes: list[str] = field(default_factory=list)  # flow, cycle
    edges: list[tuple[int, int, str]] = field(default_factory=list)
    direction: str = ""  # flow: "LR" or "TD"; "" lets the layout choose
    root: Node | None = None  # mindmap, tree
    rows: list[list[str]] = field(default_factory=list)  # compare: the first row is the header
    values: list[tuple[str, float]] = field(default_factory=list)  # bars, pie
    events: list[tuple[str, str]] = field(default_factory=list)  # timeline

    @property
    def key(self) -> str:
        text = repr((self.kind, self.title, self.nodes, self.edges, self.direction, _tree_repr(self.root), self.rows, self.values, self.events))
        return hashlib.sha1(text.encode()).hexdigest()[:12]


def _tree_repr(node: Node | None):
    return None if node is None else (node.label, [_tree_repr(c) for c in node.children])


# --- parsing ----------------------------------------------------------------------

_ARROW = re.compile(r"\s*(?:-{1,3}>|=+>|→|⟶|⇒)(?:\s*\|([^|]*)\|)?\s*")
_LIST = re.compile(r"^(\s*)(?:[-*+•]|\d+[.)])\s+(.*)$")
_NUMBER = re.compile(r"^(.+?)\s*[:=|]\s*(-?\d[\d.,]*)\s*(%|[A-Za-z€$]{0,5})?\s*$")
_EVENT = re.compile(r"^\s*(?:[-*•]\s*)?([^:|–—]{1,40}?)\s*(?::|\||–|—| - )\s*(.+)$")


def parse(block: str, name: str = "diagram") -> Diagram | None:
    name = name.strip().lower()
    try:
        if name == "mermaid":
            return parse_mermaid(block)
        return _parse_plain(block, ALIASES.get(name, name if name in KINDS else ""))
    except (ValueError, IndexError, ZeroDivisionError):
        return None


def _parse_plain(block: str, kind: str) -> Diagram | None:
    title, direction, body = "", "", []
    for raw in block.splitlines():
        line = raw.rstrip()
        low = line.strip().lower()
        if not low or low.startswith(("#", "%%")):
            continue
        if m := re.match(r"^\s*(type|typ|art)\s*:\s*(.+)$", line, re.I):
            value = m.group(2).strip().lower()
            kind = ALIASES.get(value, value if value in KINDS else kind)
            continue
        if m := re.match(r"^\s*(title|titel|überschrift)\s*:\s*(.+)$", line, re.I):
            title = m.group(2).strip()[:90]
            continue
        if m := re.match(r"^\s*(direction|richtung)\s*:\s*(\w+)", line, re.I):
            direction = "LR" if m.group(2).upper() in ("LR", "RL", "HORIZONTAL") else "TD"
            continue
        if low in ("lr", "td", "tb"):
            direction = "LR" if low == "lr" else "TD"
            continue
        body.append(line)
    if not body:
        return None
    if not kind:
        kind = _guess(body)
    if kind in ("flow", "cycle"):
        diagram = _parse_flow(body, kind)
    elif kind in ("mindmap", "tree"):
        diagram = Diagram(kind, root=_parse_tree(body, title))
        if diagram.root is None or not diagram.root.children:
            return None
    elif kind == "compare":
        rows = [_cells(line) for line in body if "|" in line and not re.match(r"^[\s|:\-]+$", line)]
        rows = [r for r in rows if any(r)]
        if len(rows) < 2 or max(len(r) for r in rows) < 2:
            return None
        diagram = Diagram("compare", rows=rows[:12])
    elif kind == "timeline":
        events = [(m.group(1).strip(), m.group(2).strip()) for line in body if (m := _EVENT.match(line))]
        if len(events) < 2:
            return None
        diagram = Diagram("timeline", events=events[:14])
    elif kind in ("bars", "pie"):
        values = [(m.group(1).strip(" -*•\"'"), _number(m.group(2))) for line in body if (m := _NUMBER.match(line.strip()))]
        values = [(label, value) for label, value in values if label]
        if len(values) < 2 or (kind == "pie" and any(v < 0 for _, v in values)):
            return None
        diagram = Diagram(kind, values=values[:14])
    else:
        return None
    if diagram is None:
        return None
    diagram.title = title
    diagram.direction = diagram.direction or direction
    return diagram


def _guess(body: list[str]) -> str:
    if any(_ARROW.search(line) for line in body):
        return "flow"
    if sum("|" in line for line in body) >= 2:
        return "compare"
    if all(_NUMBER.match(line.strip()) for line in body):
        return "bars"
    if all(_EVENT.match(line) and re.match(r"^\s*(?:[-*•]\s*)?\d", line) for line in body):
        return "timeline"
    if any(_LIST.match(line) for line in body):
        return "mindmap"
    return ""


def _parse_flow(body: list[str], kind: str) -> Diagram | None:
    diagram = Diagram(kind)
    index: dict[str, int] = {}

    def node(label: str) -> int:
        label = _clean_label(label)
        key = label.casefold()
        if key not in index:
            index[key] = len(diagram.nodes)
            diagram.nodes.append(label)
        return index[key]

    listed: list[int] = []
    for line in body:
        text = line.strip()
        if _ARROW.search(text):
            parts = _ARROW.split(text)
            # split() puts each |label| capture between the node texts: [A, label|None, B, …]
            names, labels = parts[0::2], parts[1::2]
            ids = [node(n) for n in names if _clean_label(n)]
            if len(ids) != len(names):
                continue
            for n, (a, b) in enumerate(zip(ids, ids[1:])):
                if a != b:
                    diagram.edges.append((a, b, (labels[n] or "").strip()))
        elif m := _LIST.match(line):
            listed.append(node(m.group(2)))
        elif kind == "cycle" or not diagram.edges:
            listed.append(node(text))
    for a, b in zip(listed, listed[1:]):
        diagram.edges.append((a, b, ""))
    if kind == "cycle" and len(diagram.nodes) >= 2:
        order = _chain_order(diagram)
        diagram.nodes = [diagram.nodes[i] for i in order]
        diagram.edges = [(i, (i + 1) % len(order), "") for i in range(len(order))]
    if len(diagram.nodes) < 2 or len(diagram.nodes) > 16:
        return None
    return diagram


def _chain_order(diagram: Diagram) -> list[int]:
    """A cycle's nodes in the order its arrows go, starting with the first one written."""
    following = {}
    for a, b, _ in diagram.edges:
        following.setdefault(a, b)
    order, current = [0], following.get(0)
    while current is not None and current not in order:
        order.append(current)
        current = following.get(current)
    return order + [i for i in range(len(diagram.nodes)) if i not in order]


def _parse_tree(body: list[str], title: str) -> Node | None:
    items: list[tuple[int, str, bool]] = []  # (indent, text, is a list item)
    for line in body:
        expanded = line.replace("\t", "    ")
        if m := _LIST.match(expanded):
            items.append((len(m.group(1)), m.group(2).strip(), True))
        else:
            items.append((len(expanded) - len(expanded.lstrip()), expanded.strip(), False))
    if not items:
        return None
    if not items[0][2]:
        root, rest = Node(_clean_label(items[0][1])), items[1:]
    elif sum(1 for indent, _, _ in items if indent == min(i for i, _, _ in items)) == 1:
        root, rest = Node(_clean_label(items[0][1])), items[1:]
    else:
        root, rest = Node(title or ""), items
    stack: list[tuple[int, Node]] = [(-1, root)]
    for indent, text, _ in rest:
        while len(stack) > 1 and stack[-1][0] >= indent:
            stack.pop()
        node = Node(_clean_label(text))
        stack[-1][1].children.append(node)
        stack.append((indent, node))
    for child in root.children:  # "Aktiva: Anlagevermögen, Umlaufvermögen" is a branch with leaves
        if not child.children and (m := re.match(r"^([^:]{1,40}):\s*(.+)$", child.label)) and "," in m.group(2):
            child.label = m.group(1).strip()
            child.children = [Node(part.strip()) for part in m.group(2).split(",") if part.strip()]
    root.children = root.children[:10]
    return root


def _cells(line: str) -> list[str]:
    cells = [c.strip() for c in line.strip().strip("|").split("|")]
    return [re.sub(r"\*\*(.+?)\*\*", r"\1", c) for c in cells]


def _number(text: str) -> float:
    text = text.strip()
    if "," in text and "." in text:
        text = text.replace(".", "").replace(",", ".") if text.rfind(",") > text.rfind(".") else text.replace(",", "")
    elif "," in text:
        text = text.replace(",", ".") if len(text.split(",")[-1]) != 3 else text.replace(",", "")
    return float(text)


def _clean_label(text: str) -> str:
    text = re.sub(r"<br\s*/?>", "\n", text or "")
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    return text.strip().strip("\"'`").strip()[:120]


# --- mermaid --------------------------------------------------------------------

_M_NODE = re.compile(
    r"\s*([\wÀ-ɏ.-]+)\s*(?:(\(\(|\[\[|\[\(|\(\[|\{\{|\[/|\[\\|\[|\(|\{|>)\s*(\"[^\"]*\"|[^\]\)\}]*?)\s*(\)\)|\]\]|\)\]|\]\)|\}\}|/\]|\\\]|\]|\)|\}))?"
)
_M_LINK = re.compile(r"\s*(?:--\s*([^->|][^->]*?)\s*-->|==\s*([^=>]+?)\s*==>|(-->|---|-\.->|-\.-|==>|===|--[xo]|<-->|~~~)(?:\s*\|([^|]*)\|)?)\s*")
_M_SKIP = re.compile(r"^\s*(classDef|class\s|style\s|linkStyle|click\s|subgraph|end\b|%%|direction\s)")


def parse_mermaid(block: str) -> Diagram | None:
    lines = [line for line in block.splitlines() if line.strip()]
    if not lines:
        return None
    head = lines[0].strip().split()
    kind = head[0].lower()
    if kind in ("graph", "flowchart"):
        direction = "LR" if len(head) > 1 and head[1].upper() in ("LR", "RL") else "TD"
        return _mermaid_flow(lines[1:], direction)
    if kind == "mindmap":
        root = _parse_tree([re.sub(r"^(\s*)(?:[\w-]+)?\s*(?:\(\(|\(\[|\[\[|\{\{|\[|\(|\)\)|\))(.*?)(?:\)\)|\]\)|\]\]|\}\}|\]|\)|\(\()\s*$", r"\1\2", ln)
                            for ln in lines[1:] if not ln.strip().startswith("::")], "")
        return Diagram("mindmap", root=root) if root and root.children else None
    if kind == "pie":
        title = " ".join(head[2:]) if len(head) > 2 and head[1].lower() == "title" else ""
        values = []
        for line in lines[1:]:
            if m := re.match(r"^\s*title\s+(.+)$", line, re.I):
                title = m.group(1).strip()
            elif m := re.match(r'^\s*"([^"]+)"\s*:\s*([\d.,]+)', line):
                values.append((m.group(1), _number(m.group(2))))
        return Diagram("pie", title=title, values=values[:14]) if len(values) >= 2 else None
    if kind == "timeline":
        title, events = "", []
        for line in lines[1:]:
            if m := re.match(r"^\s*title\s+(.+)$", line, re.I):
                title = m.group(1).strip()
            elif not line.strip().lower().startswith("section") and ":" in line:
                when, *what = [p.strip() for p in line.split(":")]
                if when and what:
                    events.append((when, "; ".join(w for w in what if w)))
        return Diagram("timeline", title=title, events=events[:14]) if len(events) >= 2 else None
    return None


def _mermaid_flow(lines: list[str], direction: str) -> Diagram | None:
    diagram = Diagram("flow", direction=direction)
    ids: dict[str, int] = {}

    def node(match: re.Match) -> int:
        name, label = match.group(1), match.group(3)
        if name not in ids:
            ids[name] = len(diagram.nodes)
            diagram.nodes.append(_clean_label(label) if label else name)
        elif label:
            diagram.nodes[ids[name]] = _clean_label(label)
        return ids[name]

    for raw in lines:
        for statement in raw.split(";"):
            if not statement.strip() or _M_SKIP.match(statement):
                continue
            pos = 0
            first = _M_NODE.match(statement, pos)
            if not first:
                continue
            previous, pos = node(first), first.end()
            while (link := _M_LINK.match(statement, pos)) and (target := _M_NODE.match(statement, link.end())):
                label = _clean_label(link.group(1) or link.group(2) or link.group(4) or "")
                current = node(target)
                diagram.edges.append((previous, current, label))
                previous, pos = current, target.end()
    return diagram if 2 <= len(diagram.nodes) <= 16 and diagram.edges else None


# --- painting -------------------------------------------------------------------


class _Style:
    def __init__(self, text: QColor, base: QColor):
        self.text, self.base = QColor(text), QColor(base)
        self.dark = text.lightnessF() > 0.5
        self.font = QFont()
        self.font.setPointSizeF(10.5)
        self.bold = QFont(self.font)
        self.bold.setBold(True)
        self.small = QFont(self.font)
        self.small.setPointSizeF(9)
        self.title = QFont(self.bold)
        self.title.setPointSizeF(11.5)
        self.fm, self.fm_bold, self.fm_small = QFontMetricsF(self.font), QFontMetricsF(self.bold), QFontMetricsF(self.small)

    def accent(self, n: int) -> QColor:
        return QColor(PALETTE[n % len(PALETTE)])

    def fill(self, n: int, strength: float = 1.0) -> QColor:
        color = self.accent(n)
        color.setAlphaF((0.22 if self.dark else 0.12) * strength)
        return color

    def muted(self, alpha: float = 0.55) -> QColor:
        color = QColor(self.text)
        color.setAlphaF(alpha)
        return color

    def measure(self, text: str, width: float, bold: bool = False, small: bool = False) -> QRectF:
        fm = self.fm_small if small else (self.fm_bold if bold else self.fm)
        return fm.boundingRect(QRectF(0, 0, width, 10_000), int(Qt.TextWordWrap | Qt.AlignCenter), text)


def paint(diagram: Diagram, width: float, text: QColor, base: QColor, scale: float = 2.0) -> QImage:
    """The diagram ``width`` logical pixels wide (or narrower), on transparent ground."""
    style = _Style(text, base)
    width = max(280.0, min(float(width), MAX_WIDTH))
    layout = {
        "flow": _flow, "cycle": _cycle, "mindmap": _mindmap, "tree": _tree, "compare": _compare,
        "timeline": _timeline, "bars": _bars, "pie": _pie,
    }[diagram.kind]
    top = 0.0
    if diagram.title:
        top = style.measure(diagram.title, width - 20, bold=True).height() + 12
    used_width, height, draw = layout(diagram, width, style)
    total_h = top + height + 6
    image = QImage(int(math.ceil(used_width * scale)), int(math.ceil(total_h * scale)), QImage.Format_ARGB32_Premultiplied)
    image.fill(Qt.transparent)
    image.setDevicePixelRatio(scale)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.Antialiasing)
    painter.setRenderHint(QPainter.TextAntialiasing)
    if diagram.title:
        painter.setFont(style.title)
        painter.setPen(style.text)
        painter.drawText(QRectF(10, 2, used_width - 20, top - 6), int(Qt.TextWordWrap | Qt.AlignCenter), diagram.title)
    painter.translate(0, top)
    draw(painter)
    painter.end()
    return image


def _card(p: QPainter, style: _Style, rect: QRectF, text: str, color: int, bold: bool = False, strong: bool = False, align=Qt.AlignCenter) -> None:
    p.setPen(Qt.NoPen)
    p.setBrush(style.base)  # opaque under the tint: lines behind the card stay behind it
    p.drawRoundedRect(rect, 9, 9)
    p.setPen(QPen(style.accent(color), 1.6 if strong else 1.2))
    p.setBrush(style.fill(color, 1.8 if strong else 1.0))
    p.drawRoundedRect(rect, 9, 9)
    p.setPen(style.text)
    p.setFont(style.bold if bold else style.font)
    p.drawText(rect.adjusted(10, 6, -10, -6), int(Qt.TextWordWrap | align), text)


def _arrow(p: QPainter, path: QPainterPath, color: QColor, label: str = "", style: _Style | None = None) -> None:
    p.setPen(QPen(color, 1.6, Qt.SolidLine, Qt.RoundCap))
    p.setBrush(Qt.NoBrush)
    p.drawPath(path)
    end = path.pointAtPercent(1.0)
    before = path.pointAtPercent(max(0.0, 1.0 - 9.0 / max(path.length(), 9.0)))
    angle = math.atan2(end.y() - before.y(), end.x() - before.x())
    size = 8.0
    head = QPolygonF([
        end,
        QPointF(end.x() - size * math.cos(angle - 0.42), end.y() - size * math.sin(angle - 0.42)),
        QPointF(end.x() - size * math.cos(angle + 0.42), end.y() - size * math.sin(angle + 0.42)),
    ])
    p.setBrush(color)
    p.setPen(Qt.NoPen)
    p.drawPolygon(head)
    if label and style is not None:
        mid = path.pointAtPercent(0.5)
        box = style.measure(label, 130, small=True).adjusted(-5, -2, 5, 2)
        box.moveCenter(mid)
        p.setBrush(style.base)
        p.setPen(Qt.NoPen)
        p.drawRoundedRect(box, 5, 5)
        p.setPen(style.muted(0.9))
        p.setFont(style.small)
        p.drawText(box, int(Qt.TextWordWrap | Qt.AlignCenter), label)


def _edge_point(rect: QRectF, toward: QPointF, gap: float = 3.0) -> QPointF:
    """Where the line from the middle of ``rect`` toward ``toward`` leaves the box."""
    c = rect.center()
    dx, dy = toward.x() - c.x(), toward.y() - c.y()
    if abs(dx) < 1e-6 and abs(dy) < 1e-6:
        return c
    tx = (rect.width() / 2 + gap) / abs(dx) if dx else math.inf
    ty = (rect.height() / 2 + gap) / abs(dy) if dy else math.inf
    t = min(tx, ty)
    return QPointF(c.x() + dx * t, c.y() + dy * t)


# flow ---------------------------------------------------------------------------


def _layers(diagram: Diagram) -> tuple[list[int], set[int]]:
    """Each node's layer (longest path from a start), and the edges that point back (cycles)."""
    n = len(diagram.nodes)
    out: dict[int, list[int]] = {i: [] for i in range(n)}
    for k, (a, b, _) in enumerate(diagram.edges):
        out[a].append(k)
    back: set[int] = set()
    state = [0] * n  # 0 new, 1 on the stack, 2 done
    order: list[int] = []

    def visit(v: int) -> None:
        state[v] = 1
        for k in out[v]:
            w = diagram.edges[k][1]
            if state[w] == 1:
                back.add(k)
            elif state[w] == 0:
                visit(w)
        state[v] = 2
        order.append(v)

    targets = {b for _, b, _ in diagram.edges}
    for v in [i for i in range(n) if i not in targets] + list(range(n)):
        if state[v] == 0:
            visit(v)
    layer = [0] * n
    for v in reversed(order):
        for k in out[v]:
            if k not in back:
                w = diagram.edges[k][1]
                layer[w] = max(layer[w], layer[v] + 1)
    return layer, back


def _flow(diagram: Diagram, width: float, style: _Style):
    layer, back = _layers(diagram)
    count = max(layer) + 1
    rows: list[list[int]] = [[] for _ in range(count)]
    for v in range(len(diagram.nodes)):
        rows[layer[v]].append(v)
    widest = max(len(r) for r in rows)
    longest = max(style.fm_bold.horizontalAdvance(label) for label in diagram.nodes)
    starts = {v for v in range(len(diagram.nodes)) if not any(b == v for _, b, _ in diagram.edges)}
    horizontal = diagram.direction == "LR" or (diagram.direction != "TD" and widest == 1 and count <= 4)
    gap = 44.0
    if horizontal and (width - gap * (count - 1)) / count < 90:
        horizontal = False
    rects: dict[int, QRectF] = {}
    if horizontal:
        box_w = min(170.0, (width - gap * (count - 1)) / count, max(90.0, longest + 26))
        sizes = {v: style.measure(diagram.nodes[v], box_w - 20, bold=v in starts).height() + 16 for v in range(len(diagram.nodes))}
        col_h = [sum(sizes[v] for v in r) + 18 * (len(r) - 1) for r in rows]
        height = max(col_h) + 8
        used = count * box_w + (count - 1) * gap
        for c, r in enumerate(rows):
            y = (height - col_h[c]) / 2
            for v in r:
                rects[v] = QRectF(c * (box_w + gap), y, box_w, sizes[v])
                y += sizes[v] + 18
    else:
        box_w = min(200.0, (width - 20 * (widest - 1)) / widest, max(100.0, longest + 26))
        sizes = {v: style.measure(diagram.nodes[v], box_w - 20, bold=v in starts).height() + 16 for v in range(len(diagram.nodes))}
        has_back = bool(back)
        used = width
        x_pos: dict[int, float] = {}
        y = 4.0
        for r, members in enumerate(rows):
            if r:  # under the boxes they come from: fewer crossing lines
                preds = {v: [x_pos[a] for a, b, _ in diagram.edges if b == v and a in x_pos] for v in members}
                members.sort(key=lambda v: sum(preds[v]) / len(preds[v]) if preds[v] else 1e9)
            row_w = len(members) * box_w + (len(members) - 1) * 20
            x = (used - (40 if has_back else 0) - row_w) / 2
            row_h = max(sizes[v] for v in members)
            for v in members:
                rects[v] = QRectF(x, y + (row_h - sizes[v]) / 2, box_w, sizes[v])
                x_pos[v] = x + box_w / 2
                x += box_w + 20
            y += row_h + gap
        height = y - gap + 8

    def draw(p: QPainter) -> None:
        for k, (a, b, label) in enumerate(diagram.edges):
            ra, rb = rects[a], rects[b]
            path = QPainterPath()
            if k in back or (not horizontal and rb.top() <= ra.top()) or (horizontal and rb.left() <= ra.left()):
                if horizontal:  # loop back underneath
                    start, end = QPointF(ra.center().x(), ra.bottom() + 3), QPointF(rb.center().x(), rb.bottom() + 3)
                    dip = max(ra.bottom(), rb.bottom()) + 34
                    path.moveTo(start)
                    path.cubicTo(QPointF(start.x(), dip), QPointF(end.x(), dip), end)
                else:  # loop back along the right
                    start, end = QPointF(ra.right() + 3, ra.center().y()), QPointF(rb.right() + 3, rb.center().y())
                    side = max(ra.right(), rb.right()) + 36
                    path.moveTo(start)
                    path.cubicTo(QPointF(side, start.y()), QPointF(side, end.y()), end)
            elif horizontal:
                start, end = QPointF(ra.right() + 3, ra.center().y()), QPointF(rb.left() - 3, rb.center().y())
                path.moveTo(start)
                mid = (start.x() + end.x()) / 2
                path.cubicTo(QPointF(mid, start.y()), QPointF(mid, end.y()), end)
            else:
                start, end = QPointF(ra.center().x(), ra.bottom() + 3), QPointF(rb.center().x(), rb.top() - 3)
                path.moveTo(start)
                mid = (start.y() + end.y()) / 2
                path.cubicTo(QPointF(start.x(), mid), QPointF(end.x(), mid), end)
            _arrow(p, path, style.muted(0.65), label, style)
        for v, rect in rects.items():
            _card(p, style, rect, diagram.nodes[v], 1 if v in starts else 0, bold=v in starts)

    if back and horizontal:
        height += 40
    return used, height, draw


def _cycle(diagram: Diagram, width: float, style: _Style):
    n = len(diagram.nodes)
    box_w = min(150.0, width / 3.2)
    sizes = [style.measure(label, box_w - 20).height() + 16 for label in diagram.nodes]
    radius_x = min((width - box_w) / 2 - 4, 60 + 26 * n)
    radius_y = max(64.0, min(radius_x * 0.62, 30 + 20 * n))
    cx, cy = width / 2, radius_y + max(sizes) / 2 + 6
    centers = [QPointF(cx + radius_x * math.sin(2 * math.pi * i / n), cy - radius_y * math.cos(2 * math.pi * i / n)) for i in range(n)]
    rects = []
    for i, c in enumerate(centers):
        rect = QRectF(0, 0, box_w, sizes[i])
        rect.moveCenter(c)
        rects.append(rect)
    height = cy + radius_y + max(sizes) / 2 + 8

    def draw(p: QPainter) -> None:
        # a faint ring, then the arrows bending outward along it
        p.setPen(QPen(style.muted(0.12), 10))
        p.setBrush(Qt.NoBrush)
        p.drawEllipse(QPointF(cx, cy), radius_x, radius_y)
        for i in range(n):
            j = (i + 1) % n
            mid_angle = 2 * math.pi * (i + 0.5) / n
            control = QPointF(cx + radius_x * 1.12 * math.sin(mid_angle), cy - radius_y * 1.12 * math.cos(mid_angle))
            path = QPainterPath(_edge_point(rects[i], control))
            path.quadTo(control, _edge_point(rects[j], control))
            _arrow(p, path, style.accent(i), "", style)
        for i, rect in enumerate(rects):
            _card(p, style, rect, diagram.nodes[i], i)
        p.setPen(style.muted(0.4))
        p.setFont(style.title)
        p.drawText(QRectF(cx - 20, cy - 14, 40, 28), Qt.AlignCenter, "↻")

    return width, height, draw


# mindmap and tree ----------------------------------------------------------------


def _branch_text(node: Node) -> str:
    lines = []
    for child in node.children[:8]:
        lines.append("• " + child.label)
        lines += ["   – " + grand.label for grand in child.children[:4]]
    return "\n".join(lines)


def _branch_card(style: _Style, node: Node, width: float) -> tuple[float, float, float]:
    """(height, head height, body height) of a branch card ``width`` wide."""
    head = style.measure(node.label, width - 20, bold=True).height()
    body = _measure_left(style, _branch_text(node), width - 22) if node.children else 0.0
    return head + body + (22 if node.children else 14), head, body


def _measure_left(style: _Style, text: str, width: float) -> float:
    return style.fm.boundingRect(QRectF(0, 0, width, 10_000), int(Qt.TextWordWrap | Qt.AlignLeft), text).height()


def _draw_branch(p: QPainter, style: _Style, rect: QRectF, node: Node, color: int, head: float) -> None:
    p.setPen(Qt.NoPen)
    p.setBrush(style.base)
    p.drawRoundedRect(rect, 10, 10)
    p.setPen(QPen(style.accent(color), 1.3))
    p.setBrush(style.fill(color))
    p.drawRoundedRect(rect, 10, 10)
    p.setPen(style.text)
    p.setFont(style.bold)
    p.drawText(QRectF(rect.left() + 10, rect.top() + 7, rect.width() - 20, head), int(Qt.TextWordWrap | Qt.AlignHCenter), node.label)
    if node.children:
        p.setPen(QPen(style.accent(color), 1))
        y = rect.top() + head + 11
        p.drawLine(QPointF(rect.left() + 12, y), QPointF(rect.right() - 12, y))
        p.setPen(style.text)
        p.setFont(style.font)
        p.drawText(QRectF(rect.left() + 11, y + 4, rect.width() - 22, rect.bottom() - y), int(Qt.TextWordWrap | Qt.AlignLeft), _branch_text(node))


def _mindmap(diagram: Diagram, width: float, style: _Style):
    root = diagram.root
    branches = root.children
    if width < 520 or len(branches) > 8:
        return _tree(diagram, width, style)
    root_w = min(150.0, max(90.0, style.fm_bold.horizontalAdvance(root.label) + 28))
    col_w = (width - root_w - 2 * 46) / 2
    right, left = branches[: (len(branches) + 1) // 2], branches[(len(branches) + 1) // 2 :]
    sizes = [_branch_card(style, b, col_w) for b in branches]

    def column(members: list[Node], offset: int) -> list[float]:
        return [sizes[offset + i][0] for i in range(len(members))]

    right_h, left_h = column(right, 0), column(left, len(right))
    gap = 14.0
    height = max(sum(right_h) + gap * (len(right_h) - 1), sum(left_h) + gap * (max(len(left_h), 1) - 1), 60) + 8
    root_h = style.measure(root.label, root_w - 20, bold=True).height() + 22
    root_rect = QRectF((width - root_w) / 2, (height - root_h) / 2, root_w, root_h)
    rects: list[QRectF] = []
    for members, heights, x in ((right, right_h, width - col_w), (left, left_h, 0.0)):
        y = (height - (sum(heights) + gap * (len(heights) - 1))) / 2
        for h in heights:
            rects.append(QRectF(x, y, col_w, h))
            y += h + gap

    def draw(p: QPainter) -> None:
        for i, rect in enumerate(rects):
            to_right = rect.left() > root_rect.right()
            start = QPointF(root_rect.right() if to_right else root_rect.left(), root_rect.center().y())
            end = QPointF(rect.left() if to_right else rect.right(), rect.top() + sizes[i][1] / 2 + 8)
            path = QPainterPath(start)
            mid = (start.x() + end.x()) / 2
            path.cubicTo(QPointF(mid, start.y()), QPointF(mid, end.y()), end)
            p.setPen(QPen(style.accent(i), 2.2, Qt.SolidLine, Qt.RoundCap))
            p.setBrush(Qt.NoBrush)
            p.drawPath(path)
        for i, rect in enumerate(rects):
            _draw_branch(p, style, rect, branches[i], i, sizes[i][1])
        p.setPen(QPen(style.text, 1.6))
        p.setBrush(style.base)
        p.drawRoundedRect(root_rect, root_rect.height() / 2, root_rect.height() / 2)
        p.setFont(style.bold)
        p.drawText(root_rect.adjusted(10, 4, -10, -4), int(Qt.TextWordWrap | Qt.AlignCenter), root.label)

    return width, height, draw


def _tree(diagram: Diagram, width: float, style: _Style):
    """The root on top, its branches as cards below (in rows when they do not fit), their children inside."""
    root = diagram.root
    branches = root.children
    per_row = max(1, min(len(branches), int((width + 14) // 150)))
    rows = [branches[i : i + per_row] for i in range(0, len(branches), per_row)]
    card_w = (width - 14 * (per_row - 1)) / per_row
    sizes = [_branch_card(style, b, card_w) for b in branches]
    has_root = bool(root.label)
    root_w = min(width * 0.6, max(110.0, style.fm_bold.horizontalAdvance(root.label) + 34))
    root_h = style.measure(root.label, root_w - 20, bold=True).height() + 20 if has_root else 0
    root_rect = QRectF((width - root_w) / 2, 2, root_w, root_h)
    y = root_h + (36 if has_root else 4)
    rects: list[QRectF] = []
    row_tops = []
    index = 0
    for members in rows:
        row_w = len(members) * card_w + (len(members) - 1) * 14
        x = (width - row_w) / 2
        row_tops.append(y)
        row_h = max(sizes[index + i][0] for i in range(len(members)))
        for i in range(len(members)):
            rects.append(QRectF(x, y, card_w, sizes[index][0]))
            x += card_w + 14
            index += 1
        y += row_h + 22
    height = y - 22 + 6

    def draw(p: QPainter) -> None:
        if has_root:
            p.setPen(QPen(style.muted(0.5), 1.5))
            bus = root_rect.bottom() + 18
            p.drawLine(QPointF(root_rect.center().x(), root_rect.bottom()), QPointF(root_rect.center().x(), bus))
            first_row = [r for r in rects if r.top() == row_tops[0]]
            if first_row:
                p.drawLine(QPointF(first_row[0].center().x(), bus), QPointF(first_row[-1].center().x(), bus))
                for r in first_row:
                    p.drawLine(QPointF(r.center().x(), bus), QPointF(r.center().x(), r.top()))
            for r in rects:
                if r.top() != row_tops[0]:  # later rows hang from a line down the left
                    p.drawLine(QPointF(r.center().x(), r.top() - 14), QPointF(r.center().x(), r.top()))
        for i, rect in enumerate(rects):
            _draw_branch(p, style, rect, branches[i], i, sizes[i][1])
        if has_root:
            p.setPen(QPen(style.text, 1.6))
            p.setBrush(style.base)
            p.drawRoundedRect(root_rect, root_rect.height() / 2, root_rect.height() / 2)
            p.setFont(style.bold)
            p.drawText(root_rect.adjusted(10, 4, -10, -4), int(Qt.TextWordWrap | Qt.AlignCenter), root.label)

    return width, height, draw


# compare, timeline, bars, pie -----------------------------------------------------


def _compare(diagram: Diagram, width: float, style: _Style):
    header, *rows = diagram.rows
    columns = max(len(r) for r in diagram.rows)
    header = header + [""] * (columns - len(header))
    rows = [r + [""] * (columns - len(r)) for r in rows]
    labels = not header[0]  # an empty first header cell: the first column names the rows
    label_w = min(150.0, width * 0.26) if labels else 0.0
    data_cols = columns - (1 if labels else 0)
    gap = 10.0
    col_w = (width - label_w - gap * (data_cols - (0 if labels else 1))) / data_cols
    heads = header[1:] if labels else header
    head_h = max(style.measure(h, col_w - 20, bold=True).height() for h in heads) + 16
    layout_rows = []
    for row in rows:
        cells = row[1:] if labels else row
        h = max([style.measure(c, col_w - 20).height() for c in cells] + [style.measure(row[0], label_w - 12, bold=True).height() if labels else 0]) + 16
        layout_rows.append((row, h))
    height = head_h + 8 + sum(h + 6 for _, h in layout_rows) + 2

    def draw(p: QPainter) -> None:
        x0 = label_w + (gap if labels else 0)
        for c, text in enumerate(heads):
            rect = QRectF(x0 + c * (col_w + gap), 0, col_w, head_h)
            p.setPen(Qt.NoPen)
            p.setBrush(style.accent(c))
            p.drawRoundedRect(rect, 9, 9)
            p.setPen(QColor("white"))
            p.setFont(style.bold)
            p.drawText(rect.adjusted(10, 4, -10, -4), int(Qt.TextWordWrap | Qt.AlignCenter), text)
        y = head_h + 8
        for row, h in layout_rows:
            if labels:
                p.setPen(style.text)
                p.setFont(style.bold)
                p.drawText(QRectF(0, y, label_w, h), int(Qt.TextWordWrap | Qt.AlignVCenter | Qt.AlignLeft), row[0])
            for c, text in enumerate(row[1:] if labels else row):
                rect = QRectF(x0 + c * (col_w + gap), y, col_w, h)
                p.setPen(Qt.NoPen)
                p.setBrush(style.fill(c))
                p.drawRoundedRect(rect, 8, 8)
                p.setPen(style.text)
                p.setFont(style.font)
                p.drawText(rect.adjusted(10, 6, -10, -6), int(Qt.TextWordWrap | Qt.AlignCenter), text)
            y += h + 6

    return width, height, draw


def _timeline(diagram: Diagram, width: float, style: _Style):
    when_w = min(130.0, max(style.fm_bold.horizontalAdvance(w) for w, _ in diagram.events) + 8)
    line_x = when_w + 18
    text_x = line_x + 18
    text_w = width - text_x
    heights = [max(style.measure(what, text_w - 20).height() + 14, style.measure(when, when_w, bold=True).height() + 4) for when, what in diagram.events]
    height = sum(heights) + 10 * (len(heights) - 1) + 4

    def draw(p: QPainter) -> None:
        p.setPen(QPen(style.muted(0.3), 3, Qt.SolidLine, Qt.RoundCap))
        p.drawLine(QPointF(line_x, heights[0] / 2), QPointF(line_x, height - heights[-1] / 2))
        y = 0.0
        for i, ((when, what), h) in enumerate(zip(diagram.events, heights)):
            mid = y + h / 2
            p.setPen(style.text)
            p.setFont(style.bold)
            p.drawText(QRectF(0, y, when_w, h), int(Qt.TextWordWrap | Qt.AlignRight | Qt.AlignVCenter), when)
            p.setPen(QPen(style.base, 2))
            p.setBrush(style.accent(i))
            p.drawEllipse(QPointF(line_x, mid), 6.5, 6.5)
            rect = QRectF(text_x, y, text_w, h)
            p.setPen(Qt.NoPen)
            p.setBrush(style.fill(i))
            p.drawRoundedRect(rect, 8, 8)
            p.setPen(style.text)
            p.setFont(style.font)
            p.drawText(rect.adjusted(10, 5, -10, -5), int(Qt.TextWordWrap | Qt.AlignVCenter | Qt.AlignLeft), what)
            y += h + 10

    return width, height, draw


def _fmt(value: float) -> str:
    text = f"{value:,.2f}".rstrip("0").rstrip(".") if abs(value) < 1e6 else f"{value:.3g}"
    return text.replace(",", " ")


def _bars(diagram: Diagram, width: float, style: _Style):
    label_w = min(width * 0.38, max(style.fm.horizontalAdvance(label) for label, _ in diagram.values) + 12)
    value_w = max(style.fm_small.horizontalAdvance(_fmt(v)) for _, v in diagram.values) + 10
    area_x, area_w = label_w + 8, width - label_w - 8 - value_w
    low = min(0.0, min(v for _, v in diagram.values))
    high = max(0.0, max(v for _, v in diagram.values)) or 1.0
    heights = [max(26.0, style.measure(label, label_w - 4).height() + 8) for label, _ in diagram.values]
    height = sum(heights) + 4 * len(heights)

    def x_of(value: float) -> float:
        return area_x + (value - low) / (high - low) * area_w

    def draw(p: QPainter) -> None:
        zero = x_of(0.0)
        best = max(range(len(diagram.values)), key=lambda i: diagram.values[i][1])
        y = 0.0
        for i, ((label, value), h) in enumerate(zip(diagram.values, heights)):
            p.setPen(style.text)
            p.setFont(style.font)
            p.drawText(QRectF(0, y, label_w, h), int(Qt.TextWordWrap | Qt.AlignRight | Qt.AlignVCenter), label)
            bar = QRectF(min(zero, x_of(value)), y + h * 0.18, abs(x_of(value) - zero), h * 0.64)
            color = style.accent(0)
            if i != best:
                color.setAlphaF(0.7)
            p.setPen(Qt.NoPen)
            p.setBrush(color)
            p.drawRoundedRect(bar, 4, 4)
            p.setPen(style.muted(0.85))
            p.setFont(style.small)
            p.drawText(QRectF(bar.right() + 5, y, value_w + 20, h), int(Qt.AlignLeft | Qt.AlignVCenter), _fmt(value))
            y += h + 4
        p.setPen(QPen(style.muted(0.5), 1))
        p.drawLine(QPointF(zero, 0), QPointF(zero, height - 4))

    return width, height, draw


def _pie(diagram: Diagram, width: float, style: _Style):
    total = sum(v for _, v in diagram.values) or 1.0
    size = min(220.0, width * 0.45)
    legend_x = size + 30
    legend_w = width - legend_x
    rows = [style.measure(f"{label}  {v / total:.0%}", legend_w - 22).height() + 8 for label, v in diagram.values]
    height = max(size + 8, sum(rows) + 4)

    def draw(p: QPainter) -> None:
        rect = QRectF(4, (height - size) / 2, size, size)
        start = 90 * 16
        for i, (_, value) in enumerate(diagram.values):
            span = -int(round(value / total * 360 * 16))
            p.setPen(QPen(style.base, 2))
            p.setBrush(style.accent(i))
            p.drawPie(rect, start, span)
            start += span
        hole = rect.adjusted(size * 0.27, size * 0.27, -size * 0.27, -size * 0.27)
        p.setPen(Qt.NoPen)
        p.setBrush(style.base)
        p.drawEllipse(hole)
        y = (height - sum(rows)) / 2
        for i, ((label, value), h) in enumerate(zip(diagram.values, rows)):
            p.setPen(Qt.NoPen)
            p.setBrush(style.accent(i))
            p.drawRoundedRect(QRectF(legend_x, y + h / 2 - 6, 12, 12), 3, 3)
            p.setPen(style.text)
            p.setFont(style.font)
            p.drawText(QRectF(legend_x + 20, y, legend_w - 22, h), int(Qt.TextWordWrap | Qt.AlignVCenter | Qt.AlignLeft), f"{label}  ·  {value / total:.0%}")
            y += h

    return width, height, draw
