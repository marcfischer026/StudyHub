"""Entry point: ``python -m universe``."""

from __future__ import annotations

import os
import sys
from datetime import datetime
from pathlib import Path

from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication

from . import __version__
from .config import Settings
from .services import updater
from .ui import style
from .ui.main_window import MainWindow

ICONS = Path(__file__).parent / "ui" / "assets" / "app"
TOOL_DIRS = ("/opt/homebrew/bin", "/usr/local/bin")  # whisper-cli, ffmpeg, git


def app_name() -> str:
    return "UniVerse" if updater.channel() == "stable" or "UNIVERSE_CHANNEL" not in os.environ else "UniVerse Dev"


def prepare_process(name: str) -> None:
    """Started from its icon the app gets a bare PATH and would call itself "Python" in the
    menu bar: add Homebrew's tools and give the process the app's name."""
    paths = os.environ.get("PATH", "").split(os.pathsep)
    os.environ["PATH"] = os.pathsep.join([*(d for d in TOOL_DIRS if d not in paths and Path(d).is_dir()), *paths])
    if sys.platform != "darwin":
        return
    try:
        from Foundation import NSBundle
    except ImportError:  # pyobjc missing: only the name in the menu bar is off
        return
    info = NSBundle.mainBundle().localizedInfoDictionary() or NSBundle.mainBundle().infoDictionary()
    if info is not None:
        info["CFBundleName"] = name


def main() -> int:
    name = app_name()
    prepare_process(name)
    print(f"{datetime.now():%Y-%m-%d %H:%M} {name} {__version__} · {updater.app_dir()} · {sys.executable}", flush=True)
    # Background work (search index, local models) runs in Python threads of this process. With the
    # default 5 ms the interface waits that long for the interpreter at every event it handles in
    # Python, and the window lags; 1 ms keeps it responsive at a small cost to that work.
    sys.setswitchinterval(0.001)
    app = QApplication(sys.argv)
    app.setApplicationName("UniVerse")  # also names the settings; the same for both versions
    app.setApplicationDisplayName(name)
    app.setOrganizationName("UniVerse")
    icon = ICONS / f"{name}.png"
    if icon.exists():
        app.setWindowIcon(QIcon(str(icon)))  # the Dock icon, however the app was started
    style.apply(app)
    settings = Settings.load()
    # Settings are shared with the other version: stable keeps to the new design whatever Dev picked.
    style.set_design(settings.design if updater.channel() == "dev" else "glass")
    style.restyle(app)
    style.set_appearance(settings.appearance)
    window = MainWindow(settings)
    window.show()
    window.raise_()  # started from a terminal, macOS would otherwise leave it behind
    window.activateWindow()
    window.start_catching_up()
    return app.exec()


def run() -> None:
    code = main()
    # Everything is saved by now (MainWindow.closeEvent). A background thread still stuck in a
    # network call or a native library would keep the process alive with no window: end it here.
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)


if __name__ == "__main__":
    run()
