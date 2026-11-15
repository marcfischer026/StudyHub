"""NSGlassEffectView capsule over a Qt widget (see floating.py)."""

from __future__ import annotations

import time
import weakref

import objc
from AppKit import (
    NSAnimationContext,
    NSBezierPath,
    NSBox,
    NSBoxSeparator,
    NSButton,
    NSFont,
    NSGlassEffectView,
    NSColor,
    NSEvent,
    NSImage,
    NSImageView,
    NSObject,
    NSSlider,
    NSStackView,
    NSTextField,
    NSUserInterfaceLayoutOrientationHorizontal,
)
from PySide6.QtCore import QEvent, QObject, QPoint
from PySide6.QtGui import QCursor

from .. import style
from . import reduce_motion
from ._mac_toolbar import IMAGE_LEADING, _ns_color, _symbol
from .floating import DIVIDER, LOW, MUST, Menu, Slider, Text

HEIGHT = 44  # points; the capsule's corners are half of it
BUBBLE = 30  # a symbol button: round, filled with the accent while its tool is on
MARGIN = 14  # above the host's bottom edge
TRACKED = {QEvent.Type.Move, QEvent.Type.Resize, QEvent.Type.Show, QEvent.Type.Hide}
# Motion, in seconds. Short: the capsule answers the hand, it does not perform.
APPEAR, LEAVE, RESIZE = 0.28, 0.14, 0.22
RISE = 8  # points the capsule comes up from while it fades in
DISABLED_ALPHA = 0.35
_BARS: weakref.WeakSet = weakref.WeakSet()  # every capsule, for a design switch


def refresh_all() -> None:
    for bar in list(_BARS):
        bar.refresh()


def _symbol_effects():
    """(bounce effect, replace transition) from the Symbols framework, or (None, None)."""
    try:
        objc.loadBundle("Symbols", {}, bundle_path="/System/Library/Frameworks/Symbols.framework")
        return objc.lookUpClass("NSSymbolBounceEffect").effect(), objc.lookUpClass("NSSymbolReplaceContentTransition").transition()
    except Exception:  # an older macOS: symbols simply do not move
        return None, None


BOUNCE, REPLACE = _symbol_effects()


def _swatch(color: str, size: float = 13.0):
    """A filled circle in ``color`` with a hairline rim, so yellow still shows on a white slide."""
    fill = _ns_color(color)

    def draw(rect) -> bool:
        circle = NSBezierPath.bezierPathWithOvalInRect_(((rect.origin.x + 0.5, rect.origin.y + 0.5), (size - 1, size - 1)))
        fill.setFill()
        circle.fill()
        NSColor.labelColor().colorWithAlphaComponent_(0.28).setStroke()
        circle.setLineWidth_(1.0)
        circle.stroke()
        return True

    return NSImage.imageWithSize_flipped_drawingHandler_((size, size), False, draw)


def _animate(seconds: float, changes, done=None) -> None:
    def group(context) -> None:
        context.setDuration_(seconds)
        context.setAllowsImplicitAnimation_(True)
        changes()  # may return something; an Objective-C block here must not

    NSAnimationContext.runAnimationGroup_completionHandler_(group, done)


class _Target(NSObject):
    def init(self):
        self = objc.super(_Target, self).init()
        self.handlers = {}
        return self

    def clicked_(self, sender):
        handler = self.handlers.get(sender.tag())
        if handler is not None:
            handler()


class GlassBar(QObject):
    def __init__(self, host, items: list, visible):
        super().__init__(host)
        self.host = host
        self.items = items
        self.visible = visible
        self.glass = None
        self._shown = False  # as last placed: showing it again animates
        self._host_rect = None
        self._gliding = (None, 0.0)  # frame an animation is heading for, and until when
        self.target = _Target.alloc().init()
        self._refreshers = []
        self._layout_key = None  # what the last fitting was for
        _BARS.add(self)
        widget = host
        while widget is not None:  # a move of any parent (a splitter drag) moves the host on screen
            widget.installEventFilter(self)
            widget = widget.parentWidget()

    def eventFilter(self, obj, event) -> bool:
        if event.type() in TRACKED:
            if self.glass is None and event.type() == QEvent.Type.Show and self.host.isVisible():
                self._build()
            self.place()
        elif event.type() == QEvent.Type.EnabledChange:
            self.refresh()
        return False

    def _build(self) -> None:
        content = objc.objc_object(c_void_p=int(self.host.window().winId()))
        stack = NSStackView.alloc().init()
        stack.setOrientation_(NSUserInterfaceLayoutOrientationHorizontal)
        stack.setSpacing_(4)
        stack.setEdgeInsets_((0, 7, 0, 7))
        stack.setDetachesHiddenViews_(True)  # a hidden item gives its room back
        self.views = []
        for tag, spec in enumerate(self.items):
            view = self._view(tag, spec)
            stack.addArrangedSubview_(view)
            if isinstance(spec, (Text, Slider)):  # bubbles sit close; a number or a slider wants air
                stack.setCustomSpacing_afterView_(8, view)
                if self.views:
                    stack.setCustomSpacing_afterView_(8, self.views[-1][2])
            self.views.append((LOW if spec == DIVIDER else spec.keep, tag, view))
        self.glass = NSGlassEffectView.alloc().init()
        self.glass.setCornerRadius_(HEIGHT / 2)
        self.glass.setContentView_(stack)
        self.stack = stack
        content.addSubview_(self.glass)  # above everything Qt draws in the window
        self.refresh()

    def _view(self, tag: int, spec):
        if spec == DIVIDER:
            line = NSBox.alloc().initWithFrame_(((0, 0), (1, 20)))
            line.setBoxType_(NSBoxSeparator)
            return line
        if isinstance(spec, Slider):
            return self._slider(tag, spec)
        if isinstance(spec, Text):
            label = NSTextField.labelWithString_("")
            label.setFont_(NSFont.monospacedDigitSystemFontOfSize_weight_(12, 0))
            label.setToolTip_(spec.tooltip)
            if spec.on_click is None:
                self._refreshers.append(lambda: label.setStringValue_(spec.text()))
                for signal in spec.changed:
                    signal.connect(self.refresh)
                return label
            # Clickable text (e.g. "3 / 12" to jump to a page): a borderless button.
            button = NSButton.buttonWithTitle_target_action_("", self.target, "clicked:")
            button.setBordered_(False)
            button.setFont_(label.font())
            button.setToolTip_(spec.tooltip)
            button.setTag_(tag)
            self.target.handlers[tag] = spec.on_click
            self._refreshers.append(lambda: button.setTitle_(spec.text()))
            for signal in spec.changed:
                signal.connect(self.refresh)
            return button
        if isinstance(spec, Menu):
            image = _swatch(spec.color()) if spec.color else _symbol(spec.symbol, spec.tooltip)
            button = NSButton.buttonWithImage_target_action_(image, self.target, "clicked:")
            button.setBordered_(False)
            button.setTag_(tag)
            button.setToolTip_(spec.tooltip)
            button.setAccessibilityLabel_(spec.tooltip)
            self.target.handlers[tag] = lambda: spec.menu().popup(QCursor.pos())
            if spec.color:
                shown_color = [spec.color()]

                def recolor() -> None:
                    if spec.color() != shown_color[0]:
                        shown_color[0] = spec.color()
                        button.setImage_(_swatch(shown_color[0]))

                self._refreshers.append(recolor)
            return button
        symbol = spec.symbol if isinstance(spec.symbol, str) else spec.symbol()
        mirror = spec.mirror
        mirror.installEventFilter(self)  # enabled changes
        if mirror.isCheckable():
            mirror.toggled.connect(self.refresh)
        if spec.label:
            # Symbol and word: a plain native button (AppKit animates symbols only in image views).
            button = NSButton.buttonWithTitle_image_target_action_(spec.label, _symbol(symbol, ""), self.target, "clicked:")
            button.setImagePosition_(IMAGE_LEADING)
            button.setBordered_(False)
            button.setFont_(NSFont.systemFontOfSize_(12))
            button.setTag_(tag)
            self.target.handlers[tag] = mirror.click

            def refresh_labelled() -> None:
                button.setEnabled_(mirror.isEnabled())
                button.setToolTip_(mirror.toolTip())

            self._refreshers.append(refresh_labelled)
            return button
        # The button takes the click, the tooltip and VoiceOver; the symbol sits in an image
        # view on top of it, because that is where symbols can bounce and morph.
        picture = NSImageView.imageViewWithImage_(_symbol(symbol, ""))
        picture.setTranslatesAutoresizingMaskIntoConstraints_(False)
        picture.setAccessibilityElement_(False)  # VoiceOver reads the button, once
        button = NSButton.buttonWithTitle_target_action_("", self.target, "clicked:")
        button.setBordered_(False)
        button.setTransparent_(True)
        button.setTag_(tag)
        button.addSubview_(picture)
        button.widthAnchor().constraintEqualToConstant_(BUBBLE).setActive_(True)
        button.heightAnchor().constraintEqualToConstant_(BUBBLE).setActive_(True)
        fill = NSBox.alloc().initWithFrame_(((0, 0), (BUBBLE, BUBBLE)))  # the circle behind a tool that is on
        fill.setBoxType_(4)  # NSBoxCustom
        fill.setBorderWidth_(0)
        fill.setCornerRadius_(BUBBLE / 2)
        fill.setFillColor_(_ns_color("accent"))
        fill.setHidden_(True)
        button.addSubview_positioned_relativeTo_(fill, -1, picture)  # NSWindowBelow
        picture.centerXAnchor().constraintEqualToAnchor_(button.centerXAnchor()).setActive_(True)
        picture.centerYAnchor().constraintEqualToAnchor_(button.centerYAnchor()).setActive_(True)

        def pressed() -> None:
            if BOUNCE is not None and not reduce_motion():
                picture.addSymbolEffect_(BOUNCE)
            mirror.click()

        self.target.handlers[tag] = pressed
        shown_symbol = [symbol]

        def refresh() -> None:
            if not isinstance(spec.symbol, str) and spec.symbol() != shown_symbol[0]:
                shown_symbol[0] = spec.symbol()
                image = _symbol(shown_symbol[0], "")
                if REPLACE is not None and not reduce_motion():
                    picture.setSymbolImage_withContentTransition_(image, REPLACE)  # play melts into pause
                else:
                    picture.setImage_(image)
            button.setEnabled_(mirror.isEnabled())
            picture.setAlphaValue_(1.0 if mirror.isEnabled() else DISABLED_ALPHA)
            button.setToolTip_(mirror.toolTip())
            # VoiceOver reads the tool's name, not the symbol's ("scissors").
            button.setAccessibilityLabel_(mirror.text() or mirror.toolTip().split("\n")[0].split(":")[0])
            # A tool that is on sits on a filled accent circle, white on blue, like a control that is
            # on in Control Center. So does the capsule's main action.
            # Heritage: no circle; a tool that is on is drawn in the accent colour instead.
            if style.heritage():
                fill.setHidden_(True)
                picture.setContentTintColor_(_ns_color("accent") if mirror.isChecked() else None)
                return
            filled = spec.prominent or mirror.isChecked()
            fill.setHidden_(not filled)
            picture.setContentTintColor_(NSColor.whiteColor() if filled else None)

        self._refreshers.append(refresh)
        return button

    def _slider(self, tag: int, spec: Slider):
        slider = NSSlider.sliderWithTarget_action_(self.target, "clicked:")
        slider.setContinuous_(False)  # one seek when you let go, not dozens while dragging
        slider.setControlSize_(1)  # small
        slider.setTag_(tag)
        slider.widthAnchor().constraintEqualToConstant_(spec.width).setActive_(True)
        slider.setAccessibilityLabel_("Position")
        if hasattr(slider, "setTrackFillColor_"):
            slider.setTrackFillColor_(_ns_color("accent"))
        self.target.handlers[tag] = lambda: spec.released(int(slider.intValue()))

        def refresh() -> None:
            if NSEvent.pressedMouseButtons() & 1:  # don't pull the knob out from under the pointer
                return
            slider.setMinValue_(spec.mirror.minimum())
            slider.setMaxValue_(max(spec.mirror.maximum(), spec.mirror.minimum() + 1))
            slider.setIntValue_(spec.mirror.value())

        self._refreshers.append(refresh)
        return slider

    def refresh(self) -> None:
        if self.glass is None:
            return
        for refresh in self._refreshers:
            refresh()
        self.place()

    def _left(self) -> None:
        """The fade-out is over. Hidden, not just invisible: a clear capsule would still take clicks."""
        if not self._shown:
            self.glass.setHidden_(True)

    def place(self) -> None:
        if self.glass is None:
            return
        host = self.host
        # A panel a splitter squeezed to nothing still counts as visible to Qt: no capsule without room.
        shown = host.isVisible() and host.width() > 2 * MARGIN + HEIGHT and not host.visibleRegion().isEmpty() and self.visible()
        moving = not reduce_motion()
        if not shown:
            if self._shown and moving:  # fade out, then step out of the way of clicks
                _animate(LEAVE, lambda: self.glass.animator().setAlphaValue_(0.0), self._left)
            else:
                self.glass.setHidden_(True)
            self._shown = False
            return
        room = host.width() - 2 * MARGIN
        # Fitting is only redone when the room or a text changed, not on every playback tick.
        key = (room, tuple(len(spec.text()) for spec in self.items if isinstance(spec, Text)))
        if key != self._layout_key:
            self._layout_key = key
            # Too narrow for all: leave out what matters least, the later of equals first.
            for _keep, _tag, view in self.views:
                view.setHidden_(False)
            for keep, _tag, view in sorted(self.views, key=lambda v: (v[0], -v[1])):
                if self.stack.fittingSize().width <= room or keep >= MUST:
                    break
                view.setHidden_(True)
            self._width = min(self.stack.fittingSize().width, room)
        width = self._width
        corner = host.mapTo(host.window(), QPoint(0, 0))  # the window's view is flipped: y down, like Qt
        x = corner.x() + (host.width() - width) / 2
        y = corner.y() + host.height() - HEIGHT - MARGIN
        frame = ((x, y), (width, HEIGHT))
        host_rect = (corner.x(), corner.y(), host.width(), host.height())
        appearing, self._shown = not self._shown, True
        settled, self._host_rect = host_rect == self._host_rect, host_rect
        self.glass.setHidden_(False)
        if appearing and moving:  # comes up into place while it fades in
            self.glass.setAlphaValue_(0.0)
            self.glass.setFrame_(((x, y + RISE), (width, HEIGHT)))

            def arrive() -> None:
                self.glass.animator().setAlphaValue_(1.0)
                self.glass.animator().setFrame_(frame)

            _animate(APPEAR, arrive)
            self._gliding = (frame, time.monotonic() + APPEAR)
        elif settled and moving and abs(self.glass.frame().size.width - width) > 0.5:
            # Only its own content changed (an item stepped aside, a longer time): glide to the new
            # width. While the panel itself moves or resizes it follows at once, or it would lag behind.
            _animate(RESIZE, lambda: self.glass.animator().setFrame_(frame))
            self._gliding = (frame, time.monotonic() + RESIZE)
        elif self._gliding[0] == frame and time.monotonic() < self._gliding[1]:
            pass  # already on its way there: a playback tick must not cut the glide short
        else:
            self.glass.setAlphaValue_(1.0)
            self.glass.setFrame_(frame)
