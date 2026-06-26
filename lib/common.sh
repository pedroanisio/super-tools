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

# --- Ephemeral storage --------------------------------------------------------
# All transient files live under $ST_VAR (default: <repo>/var), which is fully
# git-ignored. Override ST_VAR to relocate, e.g.:
#   ST_VAR=$HOME/.cache/super-tools mytool
# $0 is the calling tool (sourced files keep the caller's $0), and bin/ tools
# sit one level below the repo root.
ST_ROOT=${ST_ROOT:-$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)}
ST_VAR=${ST_VAR:-$ST_ROOT/var}
export ST_ROOT ST_VAR

# st_dir <category> [subpath] -> print an absolute, created dir under var/,
# namespaced by the calling tool. category is conventionally one of:
#   out | cache | tmp | log   (any name works).
#   d=$(st_dir out)        ->  <repo>/var/out/<tool>
#   d=$(st_dir cache runs) ->  <repo>/var/cache/<tool>/runs
st_dir() {
  [ -n "${1:-}" ] || { echo "st_dir: category required" >&2; return 1; }
  _st_d="$ST_VAR/$1/$(basename -- "$0")${2:+/$2}"
  mkdir -p "$_st_d"
  printf '%s\n' "$_st_d"
}

# st_tmpfile [suffix] -> create and print a unique temp file under var/tmp/<tool>/.
st_tmpfile() {
  mktemp "$(st_dir tmp)/XXXXXX${1:-}"
}
