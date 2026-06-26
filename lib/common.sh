# Shared shell helpers for super-tools.
# Source this from a tool:  . "$(dirname "$0")/../lib/common.sh"
# Keep this minimal — shared code couples tools, so only add what earns its keep.

# Colorized log helpers (no-ops when not a TTY).
if [ -t 2 ]; then
  _st_red=$(printf '\033[31m'); _st_ylw=$(printf '\033[33m'); _st_rst=$(printf '\033[0m')
else
  _st_red=''; _st_ylw=''; _st_rst=''
fi

die()  { printf '%s%s%s\n' "$_st_red" "$*" "$_st_rst" >&2; exit 1; }
warn() { printf '%s%s%s\n' "$_st_ylw" "$*" "$_st_rst" >&2; }
have() { command -v "$1" >/dev/null 2>&1; }
