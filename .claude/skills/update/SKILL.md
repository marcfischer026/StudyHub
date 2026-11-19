---
name: update
description: Fixed protocol for bringing UniVerse to the newest possible state (code, released app, Python packages, local tools). Use when the user says "update", "auf den neusten Stand", "aktualisieren", "neue Version", or /update.
---

# UniVerse update protocol

Work through the steps in order. Each step has a check, an action, and a rule for when to stop
and ask. Do not skip a step; if it does not apply, say so in the report.

## Facts this protocol relies on

| What | Where |
|---|---|
| Dev checkout (this repo) | `/Users/marcf/Freizeit/Coding/Learning hub`, env `.venv` |
| Installed everyday app | `~/Library/Application Support/UniVerse/app`, branch `stable`, env `.venv` |
| App updates itself from | `origin/stable` (at app start, see `universe/services/updater.py`) |
| Release script | `tools/release.sh [x.y.z]`: runs tests, pushes `main`, moves `stable` to `main` |
| PDF converters | `~/.universe_data/converters/{marker,mineru}` (uv envs, `tools/install_converters.sh`) |
| Version number | `universe/__init__.py` → `__version__` |

`?? .stable` in the installed app's `git status` is the channel marker, not a change.

## Step 1 · Code: what is newest?

```bash
cd "/Users/marcf/Freizeit/Coding/Learning hub"
git fetch -q
git status -sb | head -3
git log --oneline -1 main; git log --oneline -1 origin/main; git log --oneline -1 origin/stable
git rev-list --count origin/stable..origin/main
git -C "$HOME/Library/Application Support/UniVerse/app" log --oneline -1
git -C "$HOME/Library/Application Support/UniVerse/app" status --short
```

- `main` behind `origin/main` → `git pull --ff-only` (never merge or rebase over local work).
- Local `main` ahead of `origin/main`, or `origin/stable` behind `origin/main` → step 2.
- Installed app behind `origin/stable` → it updates itself at next start; tell the user to
  quit and reopen UniVerse (or *Tools → Check for Updates*). Only if it has local changes
  (other than `.stable`): stop and ask, never discard them.

## Step 2 · Release to the installed app (only if needed)

Releasing changes the app for real use, so **ask first** unless the user's request already said
to release. Then:

```bash
tools/release.sh            # or tools/release.sh 0.2.0 to bump the version and tag
```

It refuses on a dirty tree or failing tests; fix the cause, do not bypass it.
Uncommitted work from other sessions is not yours: do not commit it to make the release go
through (stage only your own files, never `git add -A`).

## Step 3 · Python packages (both environments)

```bash
A="$HOME/Library/Application Support/UniVerse/app"
for e in .venv "$A/.venv"; do echo "== $e"; "$e/bin/pip" list --outdated 2>/dev/null; done
```

Update rules:
- **Patch and minor versions** that `requirements.txt` allows: update without asking.
  ```bash
  for e in .venv "$A/.venv"; do "$e/bin/pip" install -q -U -r requirements.txt <package> ...; done
  ```
- **Pins with a reason comment** in `requirements.txt` (e.g. `PyMuPDF<2`: 2.x breaks removing
  highlights in the viewer): leave them. Lift a pin only if the user asks and the reason is fixed.
- **Major versions** of direct dependencies, or anything outside the allowed range: list them in
  the report and ask; do not install.
- `pip` itself: upgrade freely (`<env>/bin/python -m pip install -q -U pip`).

## Step 4 · Tests (both environments)

```bash
UNIVERSE_DATA_DIR="$(mktemp -d)" .venv/bin/python -m unittest discover -s tests 2>&1 | grep -E "^(Ran|OK|FAILED|ERROR:|FAIL:)"
cd "$A" && UNIVERSE_DATA_DIR="$(mktemp -d)" .venv/bin/python -m unittest discover -s tests 2>&1 | grep -E "^(Ran|OK|FAILED|ERROR:|FAIL:)"
```

Known noise: an `OSError: Directory not empty … /Subjects` after the run is temp-dir cleanup,
not a failure. Judge only by the `Ran … / OK / FAILED` lines.

If a package update made a test fail:
1. Find the package (re-run the failing test after `pip install <pkg>==<old version>`).
2. Keep the old version in both envs.
3. Add a pin with a one-line reason to `requirements.txt` (same style as the PyMuPDF line),
   commit it, and push `main` (release it with step 2 only after asking).

## Step 5 · Local tools (check, update only what is safe)

```bash
brew outdated whisper-cpp uv 2>/dev/null
ls ~/.universe_data/converters 2>/dev/null
```

- `whisper-cpp`, `uv` outdated → `brew upgrade whisper-cpp uv`, then confirm `whisper-cli --help` runs.
- Converters installed → re-running `tools/install_converters.sh` refreshes them within their
  pins (`marker-pdf<3`, `mineru<3`). It downloads ~2 GB: ask first.
- LM Studio and its model are updated by the user in LM Studio itself; just mention it.

## Step 6 · Report (in German, short)

One block, in this order:
- **Code:** commit on `main` / `stable` / installed app, and what changed (or "schon aktuell").
- **Release:** done (version) / not needed / waiting for OK.
- **Pakete:** what was updated, per env; what was left out and why (pins, majors).
- **Tests:** `Ran N … OK` for both envs, or the failures.
- **Tools:** brew / converters status.
- **Offen:** anything that needs the user (reopen app, approve a major, approve a release).

Commit only files this update touched (e.g. `requirements.txt`), message in English, ending with
the attribution line from the session's system reminder.
