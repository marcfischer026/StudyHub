#!/usr/bin/env python3
"""Put UniVerse into ~/Applications: one click on its icon starts it, no terminal, no Claude.

    python3 tools/install_app.py            # both apps
    python3 tools/install_app.py --stable   # only UniVerse (the everyday version)
    python3 tools/install_app.py --dev      # only UniVerse Dev (this checkout)

* **UniVerse** runs its own copy of the code in ``~/Library/Application Support/UniVerse/app``
  (a clone of this repository on the ``stable`` branch, with its own Python environment).
  It updates itself from the ``stable`` branch on GitHub; ``tools/release.sh`` moves that branch.
  Your lectures stay where they are, in ``~/.universe_data``.
* **UniVerse Dev** runs this checkout as it is, on a data folder of its own
  (``~/.universe_data_dev``, sharing only the speech models), so trying things out
  cannot touch your real lectures.

The apps are small launchers: an Info.plist, the icon and a tiny program (launcher.c) that runs
Python inside the app itself, so the Dock shows UniVerse and macOS asks for the microphone on
behalf of UniVerse, not of a terminal.
Run it again any time: it refreshes the launchers and leaves an existing stable copy alone.
"""

from __future__ import annotations

import argparse
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
ICONS = REPO / "universe" / "ui" / "assets" / "app"
STABLE_DIR = Path.home() / "Library" / "Application Support" / "UniVerse" / "app"
DATA, DEV_DATA = Path.home() / ".universe_data", Path.home() / ".universe_data_dev"
BRANCH, MARKER = "stable", ".stable"  # as in universe/services/updater.py
MIC_REASON = "UniVerse records your lectures. The audio stays on this Mac."
CAMERA_REASON = "If you switch on the camera focus check, UniVerse notices tired eyes and drifting off to time your breaks. No image is kept; it stays on this Mac."

LAUNCHER = Path(__file__).with_name("launcher.c")


def c_string(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def compile_launcher(target: Path, app_dir: Path, channel: str, data_dir: Path | None) -> None:
    """Build the app's executable (see launcher.c) against the Python the environment is made from."""
    python = app_dir / ".venv" / "bin" / "python"
    probe = "import sysconfig as s; print(s.get_path('include')); print(s.get_config_var('PYTHONFRAMEWORKPREFIX'))"
    include, frameworks = run(str(python), "-c", probe).splitlines()[:2]
    if not shutil.which("clang"):
        sys.exit("clang is missing (install the Xcode command line tools: xcode-select --install).")
    run(
        "clang", "-O1", "-o", str(target), str(LAUNCHER),
        f"-I{include}", f"-F{frameworks}", "-framework", "Python", f"-Wl,-rpath,{frameworks}",
        f"-DAPP_DIR={c_string(str(app_dir))}", f"-DCHANNEL={c_string(channel)}",
        f"-DDATA_DIR={c_string(str(data_dir) if data_dir else '')}",
    )  # fmt: skip


def run(*command: str, cwd: Path | None = None) -> str:
    done = subprocess.run(command, cwd=cwd, capture_output=True, text=True)
    if done.returncode != 0:
        sys.exit(f"{' '.join(command)} failed:\n{done.stderr.strip() or done.stdout.strip()}")
    return done.stdout.strip()


def version(folder: Path) -> str:
    match = re.search(r'^__version__\s*=\s*["\']([^"\']+)', (folder / "universe" / "__init__.py").read_text(), re.M)
    return match.group(1) if match else "0"


def make_icns(png: Path, target: Path) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        iconset = Path(tmp) / "icon.iconset"
        iconset.mkdir()
        for size in (16, 32, 128, 256, 512):
            for scale in (1, 2):
                name = f"icon_{size}x{size}{'@2x' if scale == 2 else ''}.png"
                run("sips", "-z", str(size * scale), str(size * scale), str(png), "--out", str(iconset / name))
        run("iconutil", "-c", "icns", str(iconset), "-o", str(target))


def make_app(dest: Path, name: str, app_dir: Path, channel: str, data_dir: Path | None) -> Path:
    app = dest / f"{name}.app"
    if app.exists():
        shutil.rmtree(app)  # only ever a launcher written by this script
    macos, resources = app / "Contents" / "MacOS", app / "Contents" / "Resources"
    macos.mkdir(parents=True)
    resources.mkdir()
    info = {
        "CFBundleName": name,
        "CFBundleDisplayName": name,
        "CFBundleIdentifier": "app.universe.UniVerse" + ("" if channel == "stable" else ".dev"),
        "CFBundleExecutable": "UniVerse",
        "CFBundleIconFile": "UniVerse",
        "CFBundlePackageType": "APPL",
        "CFBundleShortVersionString": version(app_dir),
        "CFBundleVersion": version(app_dir),
        "LSMinimumSystemVersion": "13.0",
        "NSHighResolutionCapable": True,
        "NSMicrophoneUsageDescription": MIC_REASON,
        "NSCameraUsageDescription": CAMERA_REASON,
        "LSApplicationCategoryType": "public.app-category.education",
    }
    (app / "Contents" / "Info.plist").write_bytes(plistlib.dumps(info))
    make_icns(ICONS / f"{name}.png", resources / "UniVerse.icns")
    compile_launcher(macos / "UniVerse", app_dir, channel, data_dir)
    # Signed for this Mac only: macOS then remembers the microphone permission for the app.
    subprocess.run(["codesign", "--force", "--sign", "-", str(app)], capture_output=True)
    subprocess.run(["touch", str(app)])  # Finder and the Dock pick up the new icon
    return app


def install_stable() -> Path:
    """The everyday copy of the code. An existing one is left as it is: it updates itself."""
    if (STABLE_DIR / ".git").exists():
        print(f"Stable copy already at {STABLE_DIR}; left as it is (it updates itself).")
    else:
        STABLE_DIR.parent.mkdir(parents=True, exist_ok=True)
        origin = run("git", "remote", "get-url", "origin", cwd=REPO)
        on_remote = bool(run("git", "ls-remote", "--heads", "origin", BRANCH, cwd=REPO))
        print(f"Copying the code to {STABLE_DIR} …")
        run("git", "clone", "--quiet", "--no-hardlinks", str(REPO), str(STABLE_DIR))
        run("git", "remote", "set-url", "origin", origin, cwd=STABLE_DIR)
        if on_remote:
            run("git", "fetch", "--quiet", "origin", BRANCH, cwd=STABLE_DIR)
            run("git", "checkout", "--quiet", "-B", BRANCH, f"origin/{BRANCH}", cwd=STABLE_DIR)
        else:  # not released yet: start from what is committed here; tools/release.sh creates the branch
            run("git", "checkout", "--quiet", "-B", BRANCH, cwd=STABLE_DIR)
            print(f"No “{BRANCH}” branch on GitHub yet. Run tools/release.sh once so updates have a source.")
    (STABLE_DIR / MARKER).write_text("The everyday copy of UniVerse. It updates itself from the stable branch.\n")
    python = STABLE_DIR / ".venv" / "bin" / "python"
    if not python.exists():
        print("Setting up its Python environment (a few minutes, once) …")
        run(sys.executable, "-m", "venv", str(STABLE_DIR / ".venv"))
        run(str(python), "-m", "pip", "install", "--quiet", "--upgrade", "pip")
        run(str(python), "-m", "pip", "install", "--quiet", "-r", "requirements.txt", cwd=STABLE_DIR)
    return STABLE_DIR


def prepare_dev_data() -> None:
    DEV_DATA.mkdir(exist_ok=True)
    models, shared = DEV_DATA / "models", DATA / "models"
    if not models.exists() and shared.is_dir():
        models.symlink_to(shared)  # gigabytes of speech models, needed by both


def main() -> int:
    parser = argparse.ArgumentParser(description="Install the UniVerse launchers into ~/Applications.")
    parser.add_argument("--stable", action="store_true", help="only UniVerse, the everyday version")
    parser.add_argument("--dev", action="store_true", help="only UniVerse Dev, this checkout")
    parser.add_argument("--dest", type=Path, default=Path.home() / "Applications")
    args = parser.parse_args()
    both = not (args.stable or args.dev)
    if sys.platform != "darwin":
        sys.exit("The launchers are macOS apps.")
    args.dest.mkdir(parents=True, exist_ok=True)
    if both or args.stable:
        print("Installed", make_app(args.dest, "UniVerse", install_stable(), "stable", None))
    if both or args.dev:
        if not (REPO / ".venv" / "bin" / "python").exists():
            sys.exit(f"No .venv in {REPO}: python3 -m venv .venv && .venv/bin/pip install -r requirements.txt")
        prepare_dev_data()
        print("Installed", make_app(args.dest, "UniVerse Dev", REPO, "dev", DEV_DATA))
    return 0


if __name__ == "__main__":
    sys.exit(main())
