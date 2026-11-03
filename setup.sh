#!/usr/bin/env sh
# Optional contributor setup for a super-tools checkout (govern does not need it).
# --path-only adds bin/ to PATH without creating a venv or installing dependencies.
#   1. adds super-tools/bin to your PATH by appending a guarded line to your
#      shell rc (~/.bashrc when $SHELL is bash, ~/.zshrc otherwise);
#   2. creates the repo-root .venv the Makefile gate runs in (uv venv, or
#      python3 -m venv without uv) and installs requirements-dev.txt into it.
# Warns (and still succeeds) when the venv's Python is not 3.12.8 or a later 3.12.
# Idempotent: a second run leaves the rc file and an existing .venv as they are
# (the install step only adds what requirements-dev.txt names and is missing).
set -eu
PATH_ONLY=0
case "${1-}" in
  --path-only) PATH_ONLY=1; shift ;;
  -h|--help) echo "usage: setup.sh [--path-only] (optional for govern)"; exit 0 ;;
esac
if [ "$#" -ne 0 ]; then
  echo "usage: setup.sh [--path-only] (optional for govern)" >&2
  exit 2
fi

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
BIN="$ROOT/bin"
MARKER="# >>> super-tools PATH >>>"
LINE="export PATH=\"$BIN:\$PATH\"  $MARKER"
VENV="$ROOT/.venv"
PY="$VENV/bin/python"
REQS="$ROOT/requirements-dev.txt"

# Pick the rc file for the current shell, defaulting to zsh.
case "${SHELL##*/}" in
  bash) RC="$HOME/.bashrc" ;;
  *)    RC="$HOME/.zshrc"  ;;
esac

if [ -f "$RC" ] && grep -qF "$MARKER" "$RC"; then
  echo "Already set up in $RC — nothing to do."
else
  printf '\n%s\n' "$LINE" >> "$RC"
  echo "Added super-tools/bin to PATH in $RC"
  echo "Run 'exec \$SHELL' or open a new terminal to pick it up."
fi

[ "$PATH_ONLY" -eq 0 ] || exit 0

if command -v uv >/dev/null 2>&1; then
  HAVE_UV=1
elif command -v python3 >/dev/null 2>&1; then
  HAVE_UV=0
else
  echo "setup.sh: need uv or python3 to create $VENV" >&2
  exit 1
fi

if [ -x "$PY" ]; then
  echo "Using the existing venv at $VENV"
elif [ "$HAVE_UV" -eq 1 ]; then
  uv venv --quiet "$VENV"
  echo "Created $VENV (uv venv)"
else
  python3 -m venv "$VENV"
  echo "Created $VENV (python3 -m venv)"
fi

if [ "$HAVE_UV" -eq 1 ]; then
  uv pip install --quiet --python "$PY" -r "$REQS"
else
  "$PY" -m pip install --quiet -r "$REQS"
fi
echo "Installed the test dependencies ($REQS) into $VENV"

# Tool tests match argparse's "invalid choice" wording, which prints the choices
# unquoted from 3.12.8 on in 3.12 but quoted before it and in 3.13.18: another
# interpreter still works, but `make check` fails those tests.
if ! "$PY" -c 'import sys; sys.exit(not (3, 12, 8) <= sys.version_info < (3, 13))'; then
  echo "setup.sh: $VENV is Python $("$PY" -c 'import platform; print(platform.python_version())'); make check needs Python 3.12 (3.12.8 or later)." >&2
  echo "  Recreate it with: rm -rf $VENV && uv venv --python '>=3.12.8,<3.13' $VENV && ./setup.sh" >&2
fi
