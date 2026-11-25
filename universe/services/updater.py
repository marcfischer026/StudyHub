"""Two versions side by side, and updates for the one used every day.

* **Stable** is its own copy of the code (a git clone made by ``tools/install_app.py``,
  marked with a ``.stable`` file) that follows the ``stable`` branch. It updates
  itself: fetch, and if the branch has moved, fast-forward to it and install new
  requirements. The running app keeps its old code until it is started again.
* **Dev** is the working checkout. It never updates itself; work there reaches
  stable only when it is released (``tools/release.sh`` moves ``stable`` to it).

No Qt here. Everything is plain ``git`` in the app's own folder, fast-forward only,
and only when that folder has no changes of its own, so an update cannot lose work.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

BRANCH = "stable"
MARKER = ".stable"  # in the app folder of the installed stable copy
_VERSION = re.compile(r'^__version__\s*=\s*["\']([^"\']+)["\']', re.M)


class UpdateError(RuntimeError):
    pass


@dataclass
class Update:
    version: str  # the version waiting on the stable branch
    commits: int
    notes: list[str] = field(default_factory=list)  # newest first, one line per change


def app_dir() -> Path:
    """The folder this copy of the code lives in (holds ``universe/`` and ``.venv``)."""
    return Path(__file__).resolve().parents[2]


def channel(folder: Path | None = None) -> str:
    """"stable" for the installed everyday copy, otherwise "dev"."""
    named = os.environ.get("UNIVERSE_CHANNEL", "").strip().lower()
    if named in ("stable", "dev"):
        return named
    return "stable" if ((folder or app_dir()) / MARKER).exists() else "dev"


def _git(folder: Path, *args: str, timeout: float = 60) -> str:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}  # never sit waiting for a password
    try:
        done = subprocess.run(["git", *args], cwd=folder, capture_output=True, text=True, timeout=timeout, env=env)
    except FileNotFoundError as exc:
        raise UpdateError("git is not installed.") from exc
    except subprocess.TimeoutExpired as exc:
        raise UpdateError(f"git {args[0]} took too long (no connection?).") from exc
    if done.returncode != 0:
        detail = (done.stderr or done.stdout).strip().splitlines()
        raise UpdateError(f"git {args[0]} failed: {detail[-1] if detail else done.returncode}")
    return done.stdout.strip()


def check(folder: Path | None = None) -> Update | None:
    """Ask the remote whether the stable branch is ahead of this copy. ``None``: up to date."""
    folder = folder or app_dir()
    _git(folder, "fetch", "--quiet", "origin", BRANCH)
    remote = f"origin/{BRANCH}"
    commits = int(_git(folder, "rev-list", "--count", f"HEAD..{remote}") or 0)
    if not commits:
        return None
    match = _VERSION.search(_git(folder, "show", f"{remote}:universe/__init__.py"))
    notes = _git(folder, "log", "--format=%s", "--max-count=8", f"HEAD..{remote}").splitlines()
    return Update(match.group(1) if match else "", commits, notes)


def apply(folder: Path | None = None, python: str | None = None) -> str:
    """Move this copy to what :func:`check` found. Returns the new commit. Raises
    :class:`UpdateError` and leaves everything as it was if the folder has changes of
    its own, history has diverged, or new requirements cannot be installed."""
    folder = folder or app_dir()
    if _git(folder, "status", "--porcelain", "--untracked-files=no"):
        raise UpdateError("This copy has changes of its own; not updating over them.")
    before = _git(folder, "rev-parse", "HEAD")
    _git(folder, "merge", "--ff-only", "--quiet", f"origin/{BRANCH}")
    changed = _git(folder, "diff", "--name-only", before, "HEAD").splitlines()
    if "requirements.txt" in changed:
        try:
            install_requirements(folder, python)
        except UpdateError:
            _git(folder, "reset", "--quiet", "--hard", before)  # new code without its packages would not start
            raise
    return _git(folder, "rev-parse", "HEAD")


def install_requirements(folder: Path, python: str | None = None) -> None:
    own = folder / ".venv" / "bin" / "python"  # not sys.executable: inside the app bundle that may be the app
    command = [python or (str(own) if own.exists() else sys.executable), "-m", "pip", "install", "--quiet", "-r", "requirements.txt"]
    try:
        done = subprocess.run(command, cwd=folder, capture_output=True, text=True, timeout=1800)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise UpdateError(f"Could not install the new requirements: {exc}") from exc
    if done.returncode != 0:
        detail = done.stderr.strip().splitlines()
        raise UpdateError(f"Could not install the new requirements: {detail[-1] if detail else done.returncode}")


def update(folder: Path | None = None) -> Update | None:
    """Check and, if there is something, install it. The :class:`Update` installed, or ``None``."""
    found = check(folder)
    if found is not None:
        apply(folder)
    return found


def app_bundle(executable: str) -> Path | None:
    """The ``.app`` the running program lives in, or None (started from a terminal)."""
    for parent in Path(executable).resolve().parents:
        if parent.suffix == ".app":
            return parent
    return None


def reopen_after_exit(bundle: Path, pid: int) -> None:
    """Open ``bundle`` again once process ``pid`` has ended, from a shell that outlives it."""
    script = f'while kill -0 {pid} 2>/dev/null; do sleep 0.3; done; open "$1"'
    subprocess.Popen(["/bin/sh", "-c", script, "reopen", str(bundle)], start_new_session=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
