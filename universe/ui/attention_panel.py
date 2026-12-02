"""The Attention page of the activity popover: what the focus check measures, and why it says what it says.

The break timer only ever hears "tired" or "drifting". This page opens that up: the verdict on
top with the one reason behind it, three numbers with the limit each one is held against, the
last half hour minute by minute, and every signal that can bring a break early with its own
state. Nothing here is guessed for the page: it is the meter's own report (attention.report).
"""

from __future__ import annotations

import time

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QToolTip, QVBoxLayout, QWidget

from .efficiency_panel import Group, section, setting_row
from .style import qcolor, tokens

# Where the face points: one hue each, validated for colour blindness (dataviz validator);
# away is the neutral grey of absence.
WHERE = (
    ("screen", "At the screen", "#007AFF", "#0A84FF"),
    ("down", "Notes / desk", "#2A9DB0", "#30B0C7"),
    ("phone", "Phone", "#C26E00", "#CC780A"),
    ("wait", "Waiting for tutor", "#8E5BD6", "#A47CE6"),
    ("away", "Away / no face", "#A1A1A6", "#636366"),
)
GOOD, WARN, BAD = ("#248A3D", "#30D158"), ("#B25000", "#FF9F0A"), ("#D70015", "#FF453A")
STATES = {
    "off": ("Camera check off", "muted"),
    "waiting": ("Waiting for the camera", "muted"),
    "calibrating": ("Calibrating", WARN),
    "focused": ("Focused", GOOD),
    "drifting": ("Drifting off", WARN),
    "tired": ("Tired", BAD),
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
    """A thin bar from 0 to ``top`` with the value filled and the limit as a tick."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(14)
        self.value: float | None = None
        self.limit: float | None = None
        self.top = 1.0
        self.over_is_bad = True

    def set(self, value: float | None, limit: float | None, top: float, over_is_bad: bool = True) -> None:
        state = (value, limit, top, over_is_bad)
        if state != (self.value, self.limit, self.top, self.over_is_bad):
            self.value, self.limit, self.top, self.over_is_bad = state
            self.update()

    def paintEvent(self, _event) -> None:
        t = tokens()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        track = QRectF(0, 4, self.width(), 6)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(qcolor(t.border))
        p.drawRoundedRect(track, 3, 3)
        if self.value and self.top > 0:
            share = max(0.0, min(1.0, self.value / self.top))
            bad = self.limit is not None and (self.value > self.limit if self.over_is_bad else self.value < self.limit)
            p.setBrush(_pick(BAD if bad else GOOD, t.dark))
            p.drawRoundedRect(QRectF(0, 4, max(6.0, track.width() * share), 6), 3, 3)
        if self.limit is not None and self.top > 0:
            x = track.width() * max(0.0, min(1.0, self.limit / self.top))
            p.setPen(QPen(qcolor(t.text), 2))
            p.drawLine(QPointF(x, 1), QPointF(x, 13))


class Metric(QFrame):
    """One number: name, value, a gauge against its limit, and the limit in words."""

    def __init__(self, title: str, parent=None):
        super().__init__(parent, objectName="effGroup")
        box = QVBoxLayout(self)
        box.setContentsMargins(10, 8, 10, 8)
        box.setSpacing(2)
        self.title = QLabel(title.upper(), objectName="effSection")
        self.value = QLabel("—", objectName="attValue")
        self.gauge = Gauge()
        self.caption = QLabel("", objectName="effCaption", wordWrap=True)
        for widget in (self.title, self.value, self.gauge, self.caption):
            box.addWidget(widget)

    def show_value(self, text: str, caption: str, tip: str) -> None:
        self.value.setText(text)
        self.caption.setText(caption)
        self.setToolTip(tip)


class Timeline(QWidget):
    """The last minutes, one bar each: where the face pointed (stacked shares, 2 px gaps)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(60)
        self.setMouseTracking(True)
        self.rows: list[dict] = []
        self._bars: list[tuple[QRectF, dict]] = []

    def set(self, rows: list[dict]) -> None:
        if rows != self.rows:
            self.rows = rows
            self.update()

    def paintEvent(self, _event) -> None:
        t = tokens()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        self._bars = []
        area = QRectF(0, 2, self.width(), self.height() - 3)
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
            index = slots - 1 - min(slots - 1, int(row["ago"] // 60))
            x = area.left() + index * slot + (slot - width) / 2
            y = area.bottom()
            for key, _name, light, dark in WHERE:
                h = area.height() * row.get(key, 0.0)
                if h < 0.5:
                    continue
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QColor(dark if t.dark else light))
                top = y - h
                p.drawRect(QRectF(x, top + 1, width, max(0.5, h - 2)))  # the 2 px gap between segments
                y = top
            self._bars.append((QRectF(index * slot, area.top(), slot, area.height()), row))

    def mouseMoveEvent(self, event) -> None:
        pos = event.position()
        for rect, row in self._bars:
            if rect.contains(pos):
                minutes = int(row["ago"] // 60)
                head = "This minute" if minutes == 0 else f"{minutes} min ago"
                lines = [f"<b>{head}</b>"] + [f"{name}: {row.get(key, 0.0) * 100:.0f} %" for key, name, _l, _d in WHERE]
                if row.get("perclos") is not None:
                    lines.append(f"Eyes closed: {row['perclos'] * 100:.0f} %")
                if row.get("yawns"):
                    lines.append(f"Yawns: {row['yawns']}")
                QToolTip.showText(event.globalPosition().toPoint(), "<br>".join(lines), self)
                return
        QToolTip.hideText()


class EyesChart(QWidget):
    """Eyes closed per minute, against the tired limit drawn across."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(56)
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
        area = QRectF(0, 4, self.width(), self.height() - 6)
        top = max(0.3, self.limit * 2)  # the limit sits halfway up, so both sides of it read
        p.setPen(QPen(qcolor(t.border), 1))
        p.drawLine(area.bottomLeft(), area.bottomRight())
        slots = 30
        slot = area.width() / slots
        width = max(3.0, slot - 3)
        for row in self.rows:
            value = row.get("perclos")
            if value is None:
                continue
            index = slots - 1 - min(slots - 1, int(row["ago"] // 60))
            x = area.left() + index * slot + (slot - width) / 2
            h = max(2.0, area.height() * min(1.0, value / top))
            colour = _pick(BAD if value > self.limit else GOOD, t.dark)
            path = QPainterPath()
            path.addRoundedRect(QRectF(x, area.bottom() - h, width, h), 2, 2)
            p.fillPath(path, colour)
            self._bars.append((QRectF(index * slot, area.top(), slot, area.height()), row))
        y = area.bottom() - area.height() * min(1.0, self.limit / top)
        pen = QPen(qcolor(t.text), 1, Qt.PenStyle.DashLine)
        p.setPen(pen)
        p.drawLine(QPointF(0, y), QPointF(self.width(), y))
        small = QFont(self.font())
        small.setPointSizeF(max(8.0, small.pointSizeF() - 2))
        p.setFont(small)
        p.setPen(qcolor(t.muted))
        p.drawText(QRectF(0, y - 15, self.width(), 13), Qt.AlignmentFlag.AlignLeft, f"tired above {self.limit * 100:.0f} %")

    def mouseMoveEvent(self, event) -> None:
        for rect, row in self._bars:
            if rect.contains(event.position()):
                minutes = int(row["ago"] // 60)
                head = "This minute" if minutes == 0 else f"{minutes} min ago"
                QToolTip.showText(event.globalPosition().toPoint(), f"<b>{head}</b><br>Eyes closed: {row['perclos'] * 100:.0f} %", self)
                return
        QToolTip.hideText()


class AttentionPanel(QWidget):
    """Reads the tutor's attention watch and focus timer; nothing here changes them."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.tutor = None  # set by the popover: the Tutor panel with .attention, .timer and .apps

        # The verdict, with the one reason behind it.
        hero = QFrame(objectName="effGroup")
        hero_box = QVBoxLayout(hero)
        hero_box.setContentsMargins(14, 12, 14, 12)
        hero_box.setSpacing(4)
        head = QHBoxLayout()
        head.setSpacing(8)
        self.dot = Dot(12)
        self.state = QLabel("", objectName="effHeadline")
        self.live = QLabel("", objectName="effCaption")
        head.addWidget(self.dot, 0, Qt.AlignmentFlag.AlignVCenter)
        head.addWidget(self.state, 1)
        head.addWidget(self.live)
        self.why = QLabel("", objectName="effTitle", wordWrap=True)
        self.progress = Gauge()
        hero_box.addLayout(head)
        hero_box.addWidget(self.why)
        hero_box.addWidget(self.progress)

        self.eyes = Metric("Eyes closed")
        self.screen = Metric("At the screen")
        self.yawns = Metric("Yawns")
        metrics = QHBoxLayout()
        metrics.setSpacing(8)
        for metric in (self.eyes, self.screen, self.yawns):
            metrics.addWidget(metric, 1)

        self.timeline = Timeline()
        self.eyes_chart = EyesChart()
        legend = QHBoxLayout()
        legend.setSpacing(10)
        self._legend_dots = []
        for _key, name, light, dark in WHERE:
            dot = Dot(8)
            self._legend_dots.append((dot, light, dark))
            legend.addWidget(dot)
            legend.addWidget(QLabel(name, objectName="effCaption"))
        legend.addStretch()
        charts = QFrame(objectName="effGroup")
        chart_box = QVBoxLayout(charts)
        chart_box.setContentsMargins(12, 10, 12, 10)
        chart_box.setSpacing(6)
        chart_box.addWidget(QLabel("Where you looked, per minute", objectName="effTitle"))
        chart_box.addWidget(self.timeline)
        axis = QHBoxLayout()
        axis.addWidget(QLabel("30 min ago", objectName="effCaption"))
        axis.addStretch()
        axis.addWidget(QLabel("now", objectName="effCaption"))
        chart_box.addLayout(axis)
        chart_box.addLayout(legend)
        chart_box.addSpacing(4)
        chart_box.addWidget(QLabel("Eyes closed, per minute (slow closures only)", objectName="effTitle"))
        chart_box.addWidget(self.eyes_chart)

        # Every signal that can bring a break early, each with its own state.
        signals = Group()
        self.signals: dict[str, tuple[Dot, QLabel]] = {}
        for key, symbol, colour, title, tip in (
            ("eyes", "camera", "#32ADE6", "Eyes", "Share of time the eyes stay shut 0.8 s or longer, last 3 minutes at the screen"),
            ("yawns", "message-circle", "#AF52DE", "Yawns", "Mouth wide open for 2.5 s or longer, last 5 minutes"),
            ("answers", "graduation-cap", "#FF9500", "Answers", "Three of the last four wrong, or clearly below your usual accuracy"),
            ("away", "move-horizontal", "#8E8E93", "Looking away", "Face away from screen and desk, last 5 minutes"),
            ("phone", "triangle-alert", "#FF3B30", "Phone", "Phone seen in the frame while looking down, last 5 minutes"),
            ("apps", "app-window", "#5856D6", "Other apps", "Time in apps that are not for learning"),
        ):
            row, line = setting_row(symbol, colour, title, tip)
            dot = Dot(8)
            text = QLabel("", objectName="effValueText")
            text.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            line.addWidget(text)
            line.addWidget(dot)
            signals.add(row)
            self.signals[key] = (dot, text)

        self.block = QLabel("", objectName="effCaption", wordWrap=True)
        method = QLabel(
            "Eyes are measured only while you face the screen; looking down at notes lowers the lids and never counts. "
            "Blinks are ignored: only closures of 0.8 s and longer add up. The first ~20 s learn how open your eyes are, "
            "and nothing is judged before about a minute at the screen. While the tutor writes its reply (and 15 s after), "
            "looking away, the phone and other apps are not counted: waiting is not drifting. The camera image is never kept.",
            objectName="effCaption",
            wordWrap=True,
        )
        method.setContentsMargins(12, 0, 12, 0)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        layout.addWidget(hero)
        layout.addLayout(metrics)
        layout.addWidget(section("Last 30 minutes"))
        layout.addWidget(charts)
        layout.addWidget(section("What can bring a break early"))
        layout.addWidget(signals)
        layout.addWidget(self.block)
        layout.addWidget(section("How it is measured"))
        layout.addWidget(method)

    # --- filling in -------------------------------------------------------------

    def refresh(self) -> None:
        t = tokens()
        for dot, light, dark in self._legend_dots:
            dot.set(QColor(dark if t.dark else light))
        tutor = self.tutor
        watch = getattr(tutor, "attention", None)
        timer = getattr(tutor, "timer", None)
        now = time.monotonic()
        on = watch is not None and watch.state == "on"
        report = watch.meter.report(now) if on else None
        state = report["state"] if report else "off"
        self._hero(state, report, watch, t.dark)
        self._metrics(report, t.dark)
        rows = report["timeline"] if report else []
        self.timeline.set(rows)
        self.eyes_chart.set(rows, report["limit"] if report else 0.15)
        self._signals(report, timer, tutor, now, t.dark)
        if timer is not None and timer.state in ("focus", "due"):
            minutes = int((now - timer.started) // 60)
            early = max(0, 10 - minutes)
            self.block.setText(
                f"Focus block: {minutes} of {timer.focus_minutes + timer.extra} min. "
                + (f"An early break can come after {early} more min." if early else "An early break can come now if a signal says so.")
            )
        else:
            self.block.setText("No focus block running: the tutor starts one with your first message.")
        self.block.setContentsMargins(12, 0, 12, 0)

    def _hero(self, state: str, report: dict | None, watch, dark: bool) -> None:
        title, colour = STATES[state]
        self.dot.set(qcolor(tokens().muted) if colour == "muted" else _pick(colour, dark))
        self.state.setText(title)
        self.progress.setVisible(state == "calibrating")
        if report is None:
            problem = {
                "denied": "macOS does not allow the camera: System Settings → Privacy & Security → Camera.",
                "unavailable": "No camera found on this Mac.",
                "outdated": "This launcher cannot ask for the camera: reinstall UniVerse.",
                "asking": "Waiting for your answer to the camera question.",
            }.get(getattr(watch, "state", ""), "")
            if watch is None or not watch.enabled:
                problem = "Switch on “Camera focus check” on the Efficiency page to see your attention here."
            elif not problem:
                problem = "The camera runs only during a focus block in the Tutor tab."
            self.why.setText(problem)
            self.live.setText("")
            return
        where = {"screen": "at the screen", "down": "looking down", "phone": "phone", "away": "away", "gone": "no face"}
        live = where.get(report["now"], "")
        if report["eyes_now"] is not None:
            live += f" · eyes {min(1.0, report['eyes_now']) * 100:.0f} % open"
        if report["waiting"]:
            live = "waiting for the tutor · " + live
        self.live.setText(live)
        if state == "calibrating":
            done = min(report["calibration"], report["evidence"])
            self.progress.set(done, None, 1.0)
            if report["calibration"] < 1:
                self.why.setText("Learning how open your eyes are. Look at the screen as usual; no verdict yet.")
            else:
                self.why.setText(f"Collecting a minute at the screen before judging: {report['eyes_seen']} of 150 looks.")
        elif state == "tired" and report["tired_why"] == "eyes":
            self.why.setText(
                f"Your eyes were closed {_pct(report['perclos'])} of the last 3 minutes at the screen; "
                f"the limit is {_pct(report['limit'])} (your usual: {_pct(report['usual'])})."
            )
        elif state == "tired":
            self.why.setText(f"{report['yawns']} yawns in the last 5 minutes (limit: {report['yawn_limit']}).")
        elif state == "drifting" and report["drift"] == "phone":
            self.why.setText(f"Phone seen for {report['shares'].get('phone_seconds', 0):.0f} s in the last 5 minutes (limit: {report['phone_limit']} s).")
        elif state == "drifting":
            sh = report["shares"]
            away = (sh.get("away", 0) + sh.get("phone", 0)) / max(1e-9, sh["judged"] / sh["samples"])
            self.why.setText(f"Away from screen and notes {_pct(away)} of the last 5 minutes (limit: {_pct(report['away_limit'])}).")
        elif state == "waiting":
            self.why.setText("The camera is starting; the first readings come in a moment.")
        elif report["waiting"]:
            self.why.setText("The tutor is writing its reply: looking away or at your phone while you wait is not counted.")
        else:
            self.why.setText("Eyes open, looking at the screen or your notes. No sign of fatigue.")

    def _metrics(self, report: dict | None, dark: bool) -> None:
        if report is None:
            for metric in (self.eyes, self.screen, self.yawns):
                metric.show_value("—", "", "")
                metric.gauge.set(None, None, 1.0)
            return
        perclos, limit = report["perclos"], report["limit"]
        self.eyes.show_value(
            _pct(perclos),
            f"limit {_pct(limit)}" if perclos is not None else f"{report['eyes_seen']}/150 looks",
            "Share of the last 3 minutes at the screen the eyes stayed shut 0.8 s or longer (PERCLOS).",
        )
        self.eyes.gauge.set(perclos, limit, max(0.3, limit * 2))
        shares = report["shares"]
        judged = shares["judged"] / shares["samples"] if shares and shares["judged"] else 0.0  # waiting for the tutor left out
        focus = (shares.get("screen", 0.0) + shares.get("down", 0.0)) / judged if judged else None
        self.screen.show_value(
            _pct(focus),
            f"notes {_pct(shares.get('down'))}" if shares else "",
            "Share of the last 5 minutes facing the screen or the notes on the desk. Time waiting for the tutor is left out of the limit.",
        )
        self.screen.gauge.set(focus, 1 - report["away_limit"], 1.0, over_is_bad=False)
        self.yawns.show_value(str(report["yawns"]), f"limit {report['yawn_limit']} in 5 min", "Mouth wide open 2.5 s or longer.")
        self.yawns.gauge.set(float(report["yawns"]), report["yawn_limit"] - 0.5, report["yawn_limit"] + 1.0)

    def _signals(self, report: dict | None, timer, tutor, now: float, dark: bool) -> None:
        muted = qcolor(tokens().muted)

        def put(key: str, text: str, level) -> None:
            dot, label = self.signals[key]
            label.setText(text)
            dot.set(muted if level is None else _pick(level, dark))

        if report is None:
            for key in ("eyes", "yawns", "away", "phone"):
                put(key, "camera off", None)
        else:
            perclos = report["perclos"]
            if perclos is None:
                put("eyes", "calibrating", None)
            else:
                put("eyes", f"{_pct(perclos)} of {_pct(report['limit'])}", BAD if report["tired_why"] == "eyes" else GOOD)
            put("yawns", f"{report['yawns']} of {report['yawn_limit']}", BAD if report["tired_why"] == "yawns" else GOOD)
            shares = report["shares"]
            if report["waiting"]:
                put("away", "paused: tutor replying", None)
                put("phone", "paused: tutor replying", None)
            elif shares.get("judged", 0) < 120:
                put("away", "collecting", None)
                put("phone", "collecting", None)
            else:
                judged = shares["judged"] / shares["samples"]  # the share not spent waiting for the tutor
                away = (shares.get("away", 0) + shares.get("phone", 0)) / judged
                put("away", f"{_pct(away)} of {_pct(report['away_limit'])}", WARN if report["drift"] == "away" else GOOD)
                phone = shares.get("phone_seconds", 0.0)
                put("phone", f"{phone:.0f} s of {report['phone_limit']} s", WARN if report["drift"] == "phone" else GOOD)
        results = list(getattr(timer, "results", []) or [])
        if not results:
            put("answers", "no answers yet", None)
        else:
            right = sum(results)
            recent = results[-4:]
            weak = len(recent) == 4 and recent.count(False) >= 3
            put("answers", f"{right} of {len(results)} right", WARN if weak else GOOD)
        apps = getattr(tutor, "apps", None)
        app = apps.drift_app(now) if apps is not None and timer is not None and timer.state in ("focus", "due") else ""
        if report is not None and report["waiting"] and not app:
            put("apps", "paused: tutor replying", None)
        else:
            put("apps", app or "none", WARN if app else (GOOD if apps is not None else None))
