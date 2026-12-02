"""The Attention page of the activity popover, built on what learning psychology says matters.

Three things decide whether studying right now still pays off, and the page shows exactly those:

* **Alertness:** vigilance fades with time on task (Ariga & Lleras 2011); the camera's sign of it
  is how long the eyes stay shut (PERCLOS, Dinges et al. 1998), plus repeated yawning.
* **On task:** eyes on the screen or the notes. The phone costs most: switching to it and back
  costs time and accuracy (Monsell 2003), even its sight pulls attention (Ward et al. 2017).
* **Recall:** whether answers stay right is the most direct sign that learning still works.

On top the verdict with its one reason and what to do; then the focus block against the learned
length (spaced short breaks beat one long stretch); one chart of the last half hour. Waiting for
the tutor's reply is left out of every share. Nothing here is guessed: it is the meter's report.
"""

from __future__ import annotations

import time

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QToolTip, QVBoxLayout, QWidget

from ..services import focus_timer
from .efficiency_panel import section
from .style import qcolor, tokens

# One hue per meaning, validated for colour blindness (dataviz validator); off task is the grey of absence.
ON_TASK = ("#007AFF", "#0A84FF")
PHONE = ("#C26E00", "#CC780A")
OFF_TASK = ("#A1A1A6", "#636366")
GOOD, WARN, BAD = ("#248A3D", "#30D158"), ("#B25000", "#FF9F0A"), ("#D70015", "#FF453A")

VERDICTS = {
    "off": ("Camera check off", None, ""),
    "waiting": ("Starting", None, ""),
    "calibrating": ("Calibrating", WARN, "Keep going; the first verdict comes after about a minute at the screen."),
    "focused": ("Focused", GOOD, "Keep going. The break comes with the end of the block."),
    "drifting": ("Distracted", WARN, "Put the phone out of sight, or take the break now: half-attention learns little."),
    "tired": ("Getting tired", BAD, "Take a 5-minute break now: rest restores alertness, pushing on does not."),
}


def _pick(pair, dark: bool) -> QColor:
    return QColor(pair[1] if dark else pair[0])


def _pct(value: float | None) -> str:
    return "—" if value is None else f"{value * 100:.0f} %"


class Dot(QWidget):
    """A small filled status light."""

    def __init__(self, size: int = 10, parent=None):
        super().__init__(parent)
        self.setFixedSize(size, size)
        self.colour = QColor("#8E8E93")

    def set(self, colour: QColor) -> None:
        if colour != self.colour:
            self.colour = colour
            self.update()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(self.colour)
        p.drawEllipse(self.rect().adjusted(1, 1, -1, -1))


class Gauge(QWidget):
    """A thin bar from 0 to ``top``: the value filled, the limit as a tick."""

    def __init__(self, plain: bool = False, parent=None):
        super().__init__(parent)
        self.setFixedHeight(14)
        self.plain = plain  # progress, not a judgement: always the accent colour
        self.state: tuple = (None, None, 1.0, True)

    def set(self, value: float | None, limit: float | None, top: float, over_is_bad: bool = True) -> None:
        if (value, limit, top, over_is_bad) != self.state:
            self.state = (value, limit, top, over_is_bad)
            self.update()

    def paintEvent(self, _event) -> None:
        value, limit, top, over_is_bad = self.state
        t = tokens()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        width = self.width()
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(qcolor(t.border))
        p.drawRoundedRect(QRectF(0, 4, width, 6), 3, 3)
        if value and top > 0:
            bad = limit is not None and (value > limit if over_is_bad else value < limit)
            p.setBrush(qcolor(t.accent) if self.plain else _pick(BAD if bad else GOOD, t.dark))
            p.drawRoundedRect(QRectF(0, 4, max(6.0, width * min(1.0, value / top)), 6), 3, 3)
        if limit is not None and top > 0:
            x = width * max(0.0, min(1.0, limit / top))
            p.setPen(QPen(qcolor(t.text), 2))
            p.drawLine(QPointF(x, 1), QPointF(x, 13))


class Pillar(QFrame):
    """One of the three: name, value, gauge against the limit, and a short caption."""

    def __init__(self, title: str, tip: str, parent=None):
        super().__init__(parent, objectName="effGroup")
        self.setToolTip(tip)
        box = QVBoxLayout(self)
        box.setContentsMargins(10, 8, 10, 8)
        box.setSpacing(2)
        head = QHBoxLayout()
        head.setSpacing(6)
        self.dot = Dot(8)
        head.addWidget(QLabel(title.upper(), objectName="effSection"), 1)
        head.addWidget(self.dot)
        self.value = QLabel("—", objectName="attValue")
        self.gauge = Gauge()
        self.caption = QLabel("", objectName="effCaption", wordWrap=True)
        box.addLayout(head)
        for widget in (self.value, self.gauge, self.caption):
            box.addWidget(widget)

    def fill(self, value: str, caption: str, level, dark: bool) -> None:
        self.value.setText(value)
        self.caption.setText(caption)
        self.dot.set(qcolor(tokens().muted) if level is None else _pick(level, dark))


class Timeline(QWidget):
    """The last 30 minutes, one bar each: on task, phone, off task (waiting for the tutor left out).
    A red mark above a minute: the eyes were closed past the limit, or a yawn, then."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(64)
        self.setMouseTracking(True)
        self.rows: list[dict] = []
        self.limit = 0.15
        self._bars: list[tuple[QRectF, dict]] = []

    def set(self, rows: list[dict], limit: float) -> None:
        if (rows, limit) != (self.rows, self.limit):
            self.rows, self.limit = rows, limit
            self.update()

    def paintEvent(self, _event) -> None:
        t = tokens()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        self._bars = []
        area = QRectF(0, 10, self.width(), self.height() - 11)
        p.setPen(QPen(qcolor(t.border), 1))
        p.drawLine(area.bottomLeft(), area.bottomRight())
        if not self.rows:
            p.setPen(qcolor(t.muted))
            p.drawText(area, Qt.AlignmentFlag.AlignCenter, "No readings yet")
            return
        slots = 30
        slot = area.width() / slots
        width = max(3.0, slot - 3)
        for row in self.rows:
            judged = 1.0 - row.get("wait", 0.0)
            if judged <= 0.05:
                continue  # a minute spent waiting for the tutor: nothing to judge
            index = slots - 1 - min(slots - 1, int(row["ago"] // 60))
            x = area.left() + index * slot + (slot - width) / 2
            y = area.bottom()
            parts = (
                ((row.get("screen", 0.0) + row.get("down", 0.0)) / judged, ON_TASK),
                (row.get("phone", 0.0) / judged, PHONE),
                (row.get("away", 0.0) / judged, OFF_TASK),
            )
            p.setPen(Qt.PenStyle.NoPen)
            for share, colour in parts:
                h = area.height() * min(1.0, share)
                if h < 0.5:
                    continue
                p.setBrush(_pick(colour, t.dark))
                p.drawRect(QRectF(x, y - h + 1, width, max(0.5, h - 2)))  # the 2 px gap between segments
                y -= h
            if (row.get("perclos") is not None and row["perclos"] > self.limit) or row.get("yawns"):
                p.setBrush(_pick(BAD, t.dark))
                p.drawEllipse(QPointF(x + width / 2, 4), 3, 3)
            self._bars.append((QRectF(index * slot, 0, slot, self.height()), row))

    def mouseMoveEvent(self, event) -> None:
        for rect, row in self._bars:
            if rect.contains(event.position()):
                minutes = int(row["ago"] // 60)
                judged = max(1e-9, 1.0 - row.get("wait", 0.0))
                lines = [
                    "<b>" + ("This minute" if minutes == 0 else f"{minutes} min ago") + "</b>",
                    f"On task: {(row.get('screen', 0) + row.get('down', 0)) / judged * 100:.0f} %",
                    f"Phone: {row.get('phone', 0) / judged * 100:.0f} %",
                    f"Off task: {row.get('away', 0) / judged * 100:.0f} %",
                ]
                if row.get("perclos") is not None:
                    lines.append(f"Eyes closed: {row['perclos'] * 100:.0f} %")
                if row.get("yawns"):
                    lines.append(f"Yawns: {row['yawns']}")
                QToolTip.showText(event.globalPosition().toPoint(), "<br>".join(lines), self)
                return
        QToolTip.hideText()


class AttentionPanel(QWidget):
    """Reads the tutor's attention watch and focus timer; changes nothing."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.tutor = None  # set by the popover: the Tutor panel with .attention, .timer and .apps

        hero = QFrame(objectName="effGroup")
        hero_box = QVBoxLayout(hero)
        hero_box.setContentsMargins(14, 12, 14, 12)
        hero_box.setSpacing(4)
        head = QHBoxLayout()
        head.setSpacing(8)
        self.dot = Dot(12)
        self.verdict = QLabel("", objectName="effHeadline")
        self.live = QLabel("", objectName="effCaption")
        head.addWidget(self.dot, 0, Qt.AlignmentFlag.AlignVCenter)
        head.addWidget(self.verdict, 1)
        head.addWidget(self.live)
        self.why = QLabel("", objectName="effTitle", wordWrap=True)
        self.advice = QLabel("", objectName="effCaption", wordWrap=True)
        hero_box.addLayout(head)
        hero_box.addWidget(self.why)
        hero_box.addWidget(self.advice)

        # The focus block: time on task against the learned length.
        block = QFrame(objectName="effGroup")
        block_box = QVBoxLayout(block)
        block_box.setContentsMargins(12, 8, 12, 8)
        block_box.setSpacing(4)
        self.block_title = QLabel("", objectName="effTitle")
        self.block_gauge = Gauge(plain=True)
        self.block_note = QLabel("", objectName="effCaption", wordWrap=True)
        for widget in (self.block_title, self.block_gauge, self.block_note):
            block_box.addWidget(widget)

        self.alert = Pillar("Alertness", "Eyes shut 0.8 s or longer, share of the last 3 min at the screen (PERCLOS); yawns in 5 min.")
        self.on_task = Pillar("On task", "Eyes on the screen or the notes, last 5 min. Waiting for the tutor is left out.")
        self.recall = Pillar("Recall", "Your answers in this block. Three of the last four wrong means focus is fading.")
        pillars = QHBoxLayout()
        pillars.setSpacing(8)
        for pillar in (self.alert, self.on_task, self.recall):
            pillars.addWidget(pillar, 1)

        self.timeline = Timeline()
        chart = QFrame(objectName="effGroup")
        chart_box = QVBoxLayout(chart)
        chart_box.setContentsMargins(12, 10, 12, 10)
        chart_box.setSpacing(6)
        chart_box.addWidget(self.timeline)
        axis = QHBoxLayout()
        axis.addWidget(QLabel("30 min ago", objectName="effCaption"))
        axis.addStretch()
        axis.addWidget(QLabel("now", objectName="effCaption"))
        chart_box.addLayout(axis)
        legend = QHBoxLayout()
        legend.setSpacing(6)
        self._legend: list[tuple[Dot, tuple]] = []
        for name, colour in (("On task", ON_TASK), ("Phone", PHONE), ("Off task", OFF_TASK), ("Tired", BAD)):
            dot = Dot(8)
            self._legend.append((dot, colour))
            legend.addWidget(dot)
            legend.addWidget(QLabel(name, objectName="effCaption"))
            legend.addSpacing(6)
        legend.addStretch()
        chart_box.addLayout(legend)

        basis = QLabel(
            "Alertness fades with time on task and comes back with short rests. Every look at the phone costs a "
            "switch back. Right answers show learning still works. Eyes count only while you face the screen, "
            "blinks never, and nothing is judged in the first minute. Waiting for the tutor is not counted. "
            "No image is kept.",
            objectName="effCaption",
            wordWrap=True,
        )
        basis.setContentsMargins(12, 0, 12, 0)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        layout.addWidget(hero)
        layout.addWidget(block)
        layout.addLayout(pillars)
        layout.addWidget(section("Last 30 minutes"))
        layout.addWidget(chart)
        layout.addWidget(basis)

    # --- filling in -------------------------------------------------------------

    def refresh(self) -> None:
        t = tokens()
        for dot, colour in self._legend:
            dot.set(_pick(colour, t.dark))
        tutor = self.tutor
        watch = getattr(tutor, "attention", None)
        timer = getattr(tutor, "timer", None)
        now = time.monotonic()
        report = watch.meter.report(now) if watch is not None and watch.state == "on" else None
        app = ""
        apps = getattr(tutor, "apps", None)
        if apps is not None and timer is not None and timer.state in ("focus", "due"):
            app = apps.drift_app(now)
        self._hero(report, watch, app, t.dark)
        self._block(timer, now)
        self._pillars(report, timer, app, t.dark)
        self.timeline.set(report["timeline"] if report else [], report["limit"] if report else 0.15)

    def _hero(self, report: dict | None, watch, app: str, dark: bool) -> None:
        state = report["state"] if report else "off"
        if app and state in ("focused", "calibrating", "off"):
            state = "drifting"
        title, level, advice = VERDICTS[state]
        self.dot.set(qcolor(tokens().muted) if level is None else _pick(level, dark))
        self.verdict.setText(title)
        self.advice.setText(advice)
        self.advice.setVisible(bool(advice))
        if report is None:
            self.live.setText("")
            if app:
                self.why.setText(f"{app} has been in front much of the last 5 minutes.")
            elif watch is None or not watch.enabled:
                self.why.setText("Switch on “Camera focus check” on the Efficiency page to see alertness and focus here.")
            else:
                self.why.setText(
                    {
                        "denied": "macOS does not allow the camera: System Settings → Privacy & Security → Camera.",
                        "unavailable": "No camera found on this Mac.",
                        "outdated": "This launcher cannot ask for the camera: reinstall UniVerse.",
                        "asking": "Waiting for your answer to the camera question.",
                    }.get(watch.state, "The camera runs only during a focus block in the Tutor tab.")
                )
            return
        live = {"screen": "at the screen", "down": "at your notes", "phone": "phone", "away": "away", "gone": "no face"}.get(report["now"], "")
        self.live.setText("tutor replying · not counted" if report["waiting"] else live)
        shares = report["shares"]
        judged = shares["judged"] / shares["samples"] if shares and shares.get("judged") else 0.0
        if state == "calibrating":
            self.why.setText(f"Learning how open your eyes are: {report['eyes_seen']} of 150 looks at the screen.")
        elif state == "tired" and report["tired_why"] == "eyes":
            self.why.setText(f"Eyes closed {_pct(report['perclos'])} of the last 3 minutes; tired starts at {_pct(report['limit'])}.")
        elif state == "tired":
            self.why.setText(f"{report['yawns']} yawns in 5 minutes.")
        elif state == "drifting" and report["drift"] == "phone":
            self.why.setText(f"Phone out for {shares.get('phone_seconds', 0):.0f} s in the last 5 minutes (limit {report['phone_limit']} s).")
        elif state == "drifting" and report["drift"] == "away":
            off = (shares.get("away", 0) + shares.get("phone", 0)) / judged if judged else 0.0
            self.why.setText(f"Off task {_pct(off)} of the last 5 minutes (limit {_pct(report['away_limit'])}).")
        elif state == "drifting":
            self.why.setText(f"{app} has been in front much of the last 5 minutes.")
        elif state == "waiting":
            self.why.setText("The first readings come in a moment.")
        else:
            self.why.setText("Alert, on task, no phone.")

    def _block(self, timer, now: float) -> None:
        if timer is None or timer.state not in ("focus", "due"):
            self.block_title.setText("No focus block running")
            self.block_gauge.set(None, None, 1.0)
            self.block_note.setText("It starts with your first message to the tutor.")
            return
        length = timer.focus_minutes + timer.extra
        minutes = (now - timer.started) / 60
        early = focus_timer.EARLY_AFTER / 60
        self.block_title.setText(f"Focus block · {minutes:.0f} of {length} min")
        self.block_gauge.set(minutes, early, float(length))
        plan = timer.plan(now)
        if timer.state == "due":
            self.block_note.setText(f"Break is due: {plan['minutes']} min, take it after this answer.")
        elif plan["early"]:
            sign = "tiredness" if plan["why"] == "tired" else "slipping attention"
            self.block_note.setText(f"Signs of {sign}: the break moves to the {early:.0f}-min tick and lasts {plan['minutes']} min.")
        elif minutes < early:
            self.block_note.setText(f"No early break before {early:.0f} min (the tick): a slow start is not tiredness.")
        else:
            self.block_note.setText(f"A clear sign of tiredness or distraction now brings the break early. Block length {timer.focus_minutes} min, learned from your last blocks.")

    def _pillars(self, report: dict | None, timer, app: str, dark: bool) -> None:
        if report is None:
            self.alert.fill("—", "camera off", None, dark)
            self.alert.gauge.set(None, None, 1.0)
            self.on_task.fill("—", f"{app} in front" if app else "camera off", WARN if app else None, dark)
            self.on_task.gauge.set(None, None, 1.0)
        else:
            perclos, limit = report["perclos"], report["limit"]
            yawns = (f" · {report['yawns']} yawn" + ("s" if report["yawns"] != 1 else "")) if report["yawns"] else ""
            if perclos is None:
                self.alert.fill("…", f"calibrating{yawns}", None, dark)
            else:
                self.alert.fill(_pct(1 - perclos), f"eyes open · tired below {_pct(1 - limit)}{yawns}", BAD if report["tired_why"] else GOOD, dark)
            self.alert.gauge.set(None if perclos is None else 1 - perclos, 1 - limit, 1.0, over_is_bad=False)
            shares = report["shares"]
            judged = shares["judged"] / shares["samples"] if shares and shares.get("judged") else 0.0
            if judged and shares["judged"] >= 120:
                on = (shares.get("screen", 0) + shares.get("down", 0)) / judged
                phone = shares.get("phone_seconds", 0.0)
                caption = f"phone {phone:.0f} s of {report['phone_limit']} s" + (f" · {app} in front" if app else "")
                self.on_task.fill(_pct(on), caption, WARN if report["drift"] or app else GOOD, dark)
                self.on_task.gauge.set(on, 1 - report["away_limit"], 1.0, over_is_bad=False)
            else:
                self.on_task.fill("…", "collecting a minute", None, dark)
                self.on_task.gauge.set(None, None, 1.0)
        results = list(getattr(timer, "results", []) or [])
        if not results:
            self.recall.fill("—", "no answers yet", None, dark)
            self.recall.gauge.set(None, None, 1.0)
        else:
            recent = results[-4:]
            weak = len(recent) == 4 and recent.count(False) >= 3
            self.recall.fill(f"{sum(results)}/{len(results)}", "right in this block", WARN if weak else GOOD, dark)
            self.recall.gauge.set(sum(results) / len(results), 0.5, 1.0, over_is_bad=False)
