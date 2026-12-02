"""Which program has your attention during a focus block: UniVerse, a learning app, or something else.

macOS says which app is in front (NSWorkspace) without any permission prompt and at almost no
cost, so this works with the camera off too. Only the app's name is read, never window titles,
page addresses or content.

Three kinds:

* **learning:** UniVerse itself and apps you learn with (PDF readers, notes, calculators, Anki…).
  Time there counts as learning, typed or not.
* **distracting:** messengers, social media, games, streaming. Time there counts against focus at once.
* **other:** everything else, browsers too (research or YouTube, it can't tell). A short look is
  fine; after OTHER_GRACE seconds in a row it counts against focus.

The student can move any app between the lists; their choice wins over the built-in ones.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field

CHECK_EVERY = 5  # seconds between two looks at the front app
OTHER_GRACE = 2 * 60  # seconds in an "other" app before it counts as elsewhere
ELSEWHERE_SHARE = 0.3  # elsewhere this much of the last five minutes: focus drifts
DISTRACTING_SECONDS = 60  # or this long in a distracting app

LEARNING = (
    "UniVerse", "Preview", "Notes", "GoodNotes", "Goodnotes", "Notability", "Calculator", "Dictionary", "Books",
    "Skim", "PDF Expert", "Adobe Acrobat", "Acrobat Reader", "Microsoft Word", "Microsoft OneNote", "OneNote",
    "Obsidian", "Anki", "Notion", "Wolfram", "Mathematica", "GeoGebra", "MATLAB", "Zotero", "Freeform", "Pages",
    "Keynote", "Microsoft PowerPoint", "Microsoft Excel", "Numbers", "LaTeX", "TeXShop", "Overleaf", "Claude",
)
DISTRACTING = (
    "Messages", "Nachrichten", "WhatsApp", "Telegram", "Signal", "Discord", "Instagram", "TikTok", "Facebook",
    "Messenger", "Snapchat", "X", "Twitter", "Reddit", "Netflix", "Prime Video", "Disney+", "YouTube", "Twitch",
    "Steam", "Epic Games Launcher", "Battle.net", "Minecraft", "Photo Booth", "FaceTime", "Tinder", "Mail",
)


def kind(name: str, own: bool, learning: list | tuple = (), distracting: list | tuple = ()) -> str:
    """'learning', 'distracting' or 'other' for an app; the student's own lists come first."""
    if own:
        return "learning"
    key = name.casefold()
    if key in {a.casefold() for a in learning}:
        return "learning"
    if key in {a.casefold() for a in distracting}:
        return "distracting"
    if key in {a.casefold() for a in LEARNING}:
        return "learning"
    if key in {a.casefold() for a in DISTRACTING}:
        return "distracting"
    return "other"


@dataclass
class Look:
    t: float
    name: str
    kind: str
    elsewhere: bool  # counts against focus


@dataclass
class AppMeter:
    looks: deque = field(default_factory=lambda: deque(maxlen=60 * 60 // CHECK_EVERY))
    _other_since: float | None = None
    _other_name: str = ""

    def add(self, t: float, name: str, what: str, waiting: bool = False) -> Look:
        """``waiting``: the tutor is writing its reply, so another app in front is no drifting."""
        if waiting:
            self._other_since, self._other_name = None, ""  # the grace for an "other" app starts after the wait
            look = Look(t, name, what, False)
            self.looks.append(look)
            return look
        if what == "other":
            if self._other_name != name or self._other_since is None:
                self._other_since, self._other_name = t, name
            elsewhere = t - self._other_since >= OTHER_GRACE
        else:
            self._other_since, self._other_name = None, ""
            elsewhere = what == "distracting"
        look = Look(t, name, what, elsewhere)
        self.looks.append(look)
        return look

    def recent(self, now: float, seconds: float = 5 * 60) -> list[Look]:
        return [look for look in self.looks if now - look.t <= seconds]

    def drifting(self, now: float) -> bool:
        return bool(self.drift_app(now))

    def drift_app(self, now: float) -> str:
        """The app pulling focus away in the last five minutes, '' when focus holds."""
        looks = self.recent(now)
        if len(looks) < 12:  # about a minute of looks
            return ""
        away = [look for look in looks if look.elsewhere]
        distracting = sum(1 for look in away if look.kind == "distracting") * CHECK_EVERY
        if len(away) / len(looks) <= ELSEWHERE_SHARE and distracting < DISTRACTING_SECONDS:
            return ""
        counts: dict[str, int] = {}
        for look in away:
            counts[look.name] = counts.get(look.name, 0) + 1
        return max(counts, key=counts.get) if counts else ""

    def learning_now(self) -> bool:
        return bool(self.looks) and self.looks[-1].kind == "learning"

    def summary(self, since: float) -> dict:
        """Share of the block elsewhere and the apps that took it, minutes each, for the export."""
        looks = [look for look in self.looks if look.t >= since]
        if not looks:
            return {}
        minutes: dict[str, float] = {}
        for look in looks:
            if look.elsewhere:
                minutes[look.name] = minutes.get(look.name, 0) + CHECK_EVERY / 60
        top = sorted(minutes.items(), key=lambda kv: -kv[1])[:3]
        return {
            "elsewhere": round(sum(1 for look in looks if look.elsewhere) / len(looks), 2),
            "apps": [[name, round(m, 1)] for name, m in top if m >= 0.5],
        }

    def reset(self) -> None:
        self.looks.clear()
        self._other_since, self._other_name = None, ""


def frontmost() -> tuple[str, bool] | None:
    """(name of the app in front, whether it is UniVerse itself); None off macOS."""
    try:
        from AppKit import NSRunningApplication, NSWorkspace
    except ImportError:
        return None
    app = NSWorkspace.sharedWorkspace().frontmostApplication()
    if app is None:
        return None
    own = app.processIdentifier() == NSRunningApplication.currentApplication().processIdentifier()
    return str(app.localizedName() or app.bundleIdentifier() or "?"), own


def describe(summary: dict) -> str:
    if not summary or not summary.get("elsewhere"):
        return ""
    text = f"in other apps {summary['elsewhere']:.0%}"
    if summary.get("apps"):
        text += " (" + ", ".join(f"{name} {m:g} min" for name, m in summary["apps"]) + ")"
    return text


# --- picking apps for the student's own lists -------------------------------------------

APP_FOLDERS = ("/Applications", "/System/Applications", "~/Applications", "/Applications/Utilities", "/System/Applications/Utilities")


def running_apps() -> list[tuple[str, str]]:
    """(name, path) of the apps open right now that have a window in the Dock, by name."""
    try:
        from AppKit import NSApplicationActivationPolicyRegular, NSRunningApplication, NSWorkspace
    except ImportError:
        return []
    own = NSRunningApplication.currentApplication().processIdentifier()
    found = {}
    for app in NSWorkspace.sharedWorkspace().runningApplications():
        if app.activationPolicy() != NSApplicationActivationPolicyRegular or app.processIdentifier() == own:
            continue
        name = str(app.localizedName() or "")
        url = app.bundleURL()
        if name:
            found[name] = str(url.path()) if url is not None else ""
    return sorted(found.items(), key=lambda kv: kv[0].casefold())


def installed_apps() -> list[tuple[str, str]]:
    """(name, path) of the apps in the usual folders, by name."""
    from pathlib import Path

    try:  # the name macOS shows (and reports for the front app), e.g. "Karten" for Maps.app
        from Foundation import NSFileManager

        def shown(path: Path) -> str:
            return str(NSFileManager.defaultManager().displayNameAtPath_(str(path))).removesuffix(".app").replace("\xad", "")
    except ImportError:
        def shown(path: Path) -> str:
            return path.stem

    found = {}
    for folder in APP_FOLDERS:
        base = Path(folder).expanduser()
        try:
            for app in base.glob("*.app"):
                found.setdefault(shown(app), str(app))
        except OSError:
            continue
    return sorted(found.items(), key=lambda kv: kv[0].casefold())
