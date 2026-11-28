"""The efficiency menu: every optional feature that costs battery, and three ready-made mixes.

Each feature names the setting it switches, what it does for learning, and roughly what it
costs (1 light, 2 medium, 3 heavy). The profiles:

* **Max learning:** everything on, the camera check continuous. Best plugged in.
* **Balanced:** everything on, the camera in short bursts.
* **Battery saver:** only what costs next to nothing. The heavy local AI work waits or goes to
  Claude through the connector; transcription waits until you start it.

The automatic saver switches to Battery saver on battery below ``saver_below`` percent and
remembers what it turned off (``saver_restore``), so plugging in brings it all back. A switch
the student flips by hand meanwhile is theirs: it is not undone later.

Pure logic on the settings object, no Qt.
"""

from __future__ import annotations

from dataclasses import dataclass

RESUME_MARGIN = 5  # percent above the limit before the saver lets go on battery


@dataclass(frozen=True)
class Feature:
    key: str  # the Settings field it switches
    title: str
    gives: str  # what it does for learning
    cost: int  # 1 light · 2 medium · 3 heavy
    group: str  # "learning" or "background"


FEATURES = (
    Feature("camera_focus", "Camera focus check", "Spots tired eyes, the phone in your hand and drifting off, so breaks come when they help most. No image is kept.", 2, "learning"),
    Feature("camera_pulsed", "Camera in short bursts", "Looks 6 seconds out of every 30: about a fifth of the power, rougher readings.", -1, "learning"),
    Feature("app_watch", "Notice other apps", "Counts time in messengers, social media or games during a focus block. Only the app's name is read.", 1, "learning"),
    Feature("ai_recheck", "Second look at wrong answers", "The local AI checks answers the automatic grader marked wrong.", 2, "learning"),
    Feature("tutor_spelling", "Spelling marks", "Underlines misspelled words in your answers.", 1, "learning"),
    Feature("live_check", "Live check while recording", "Transcribes a few seconds every 30 s to show what the microphone understands.", 2, "background"),
    Feature("auto_transcribe", "Transcribe after recording", "Starts whisper on the GPU as soon as a recording ends.", 3, "background"),
    Feature("local_ai", "Local AI sorting", "Sorts transcripts into lecture, questions and side talk on this Mac.", 3, "background"),
    Feature("local_pdf", "Local PDF conversion", "Turns slides into Markdown with the converters on this Mac.", 3, "background"),
)
KEYS = tuple(f.key for f in FEATURES)

PROFILES = {
    "max": {k: True for k in KEYS} | {"camera_pulsed": False},
    "balanced": {k: True for k in KEYS} | {"camera_pulsed": True},
    "saver": {k: False for k in KEYS} | {"tutor_spelling": True, "app_watch": True, "camera_pulsed": True},
}
PROFILE_NAMES = {"max": "Max learning", "balanced": "Balanced", "saver": "Battery saver"}


def feature(key: str) -> Feature:
    return next(f for f in FEATURES if f.key == key)


def current_profile(settings) -> str:
    """The profile the switches match right now, or "custom"."""
    values = {k: bool(getattr(settings, k, False)) for k in KEYS}
    for name, wanted in PROFILES.items():
        # with the camera off, its burst mode does not matter
        relevant = {k: v for k, v in wanted.items() if not (k == "camera_pulsed" and not wanted["camera_focus"])}
        if all(values[k] == v for k, v in relevant.items()):
            return name
    return "custom"


def apply_profile(settings, name: str) -> None:
    for key, value in PROFILES[name].items():
        setattr(settings, key, value)
    settings.saver_restore = {}  # a profile picked by hand is the student's own choice


def set_feature(settings, key: str, on: bool) -> None:
    """A switch flipped by hand: it stays as set, also after the automatic saver lets go."""
    setattr(settings, key, on)
    restore = dict(getattr(settings, "saver_restore", {}) or {})
    restore.pop(key, None)
    settings.saver_restore = restore


def energy(settings) -> int:
    """0–100: how much of the optional load is switched on, for the little meter in the menu."""
    total = on = 0
    for f in FEATURES:
        if f.cost <= 0:
            continue
        weight = f.cost
        total += weight
        if getattr(settings, f.key, False):
            on += weight * (0.35 if f.key == "camera_focus" and getattr(settings, "camera_pulsed", False) else 1)
    return round(100 * on / total) if total else 0


def auto_saver(settings, battery: int | None, plugged: bool | None) -> str:
    """Switch to Battery saver on low battery and back when there is power again.

    Returns "on" when it just switched to saving, "off" when it just brought things back, "" otherwise."""
    limit = int(getattr(settings, "saver_below", 0) or 0)
    restore = dict(getattr(settings, "saver_restore", {}) or {})
    if battery is None or plugged is None:
        return ""
    low = limit > 0 and not plugged and battery < limit
    if low and not restore:
        saved = {k: bool(getattr(settings, k)) for k in KEYS}
        if saved == {k: PROFILES["saver"][k] for k in KEYS}:
            return ""  # already saving: nothing to remember
        apply_profile(settings, "saver")
        settings.saver_restore = saved
        return "on"
    recovered = plugged or limit <= 0 or battery >= limit + RESUME_MARGIN
    if restore and recovered:
        for key, value in restore.items():
            if key in KEYS:
                setattr(settings, key, value)
        settings.saver_restore = {}
        return "off"
    return ""


def saving(settings) -> bool:
    """The automatic saver is holding things off right now."""
    return bool(getattr(settings, "saver_restore", None))
