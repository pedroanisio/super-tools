#!/usr/bin/env sh
# One-time setup for a super-tools checkout:
#   1. adds super-tools/bin to your PATH by appending a guarded line to your
#      shell rc (~/.bashrc when $SHELL is bash, ~/.zshrc otherwise);
#   2. creates the repo-root .venv the Makefile gate runs in (uv venv, or
#      python3 -m venv without uv) and installs requirements-dev.txt into it.
# Idempotent: a second run leaves the rc file and an existing .venv as they are
# (the install step only adds what requirements-dev.txt names and is missing).
set -eu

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
