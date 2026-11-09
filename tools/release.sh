#!/bin/zsh
# Release what is on main to the everyday app: tools/release.sh [new version, e.g. 0.2.0]
#
# Runs the tests, optionally sets the version, then moves the "stable" branch on GitHub to
# main. Every installed UniVerse (not UniVerse Dev) picks that up by itself at its next start.
set -euo pipefail
cd "$(dirname "$0")/.."

[ "$(git branch --show-current)" = "main" ] || { echo "Release from main (now on $(git branch --show-current))."; exit 1; }
[ -z "$(git status --porcelain --untracked-files=no)" ] || { echo "Commit or stash your changes first."; exit 1; }

echo "Running the tests …"
UNIVERSE_DATA_DIR="$(mktemp -d)" .venv/bin/python -m unittest discover -s tests >/dev/null 2>&1 || {
  echo "Tests fail: not released. Run: .venv/bin/python -m unittest discover -s tests"; exit 1; }

if [ $# -ge 1 ]; then
  [[ "$1" =~ '^[0-9]+\.[0-9]+\.[0-9]+$' ]] || { echo "Version looks like 0.2.0, not “$1”."; exit 1; }
  sed -i '' "s/^__version__ = .*/__version__ = \"$1\"/" universe/__init__.py
  git commit -q -m "Version $1" universe/__init__.py
  git tag "v$1"
fi

git push origin main
git push origin main:stable
if [ $# -ge 1 ]; then git push origin "v$1"; fi
echo "Released $(sed -n 's/^__version__ = "\(.*\)"/\1/p' universe/__init__.py): stable is now $(git rev-parse --short HEAD)."
