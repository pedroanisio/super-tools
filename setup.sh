#!/usr/bin/env sh
# Adds super-tools/bin to your PATH by appending a guarded block to your shell rc.
# Idempotent: running it twice does nothing the second time.
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
BIN="$ROOT/bin"
MARKER="# >>> super-tools PATH >>>"
LINE="export PATH=\"$BIN:\$PATH\"  $MARKER"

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
