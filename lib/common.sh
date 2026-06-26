# Shared shell helpers for super-tools.
# Source this from a tool:  . "$(dirname "$0")/../lib/common.sh"
# Keep this minimal — shared code couples tools, so only add what earns its keep.
# Provides: logging (log_*/warn/die), ephemeral paths (st_dir/st_out/st_tmpfile),
# and a per-run id (st_run_id) shared across a tool's logs and outputs.

# --- Color (auto: on a TTY, off when piped or NO_COLOR is set) -----------------
if [ -t 2 ] && [ -z "${NO_COLOR+x}" ]; then
  _st_dim=$(printf '\033[2m');  _st_ylw=$(printf '\033[33m')
  _st_red=$(printf '\033[31m'); _st_rst=$(printf '\033[0m')
else
  _st_dim=''; _st_ylw=''; _st_red=''; _st_rst=''
fi

# --- Logging ------------------------------------------------------------------
# Convention: DIAGNOSTICS go to stderr, real OUTPUT (data) goes to stdout, so
# tools stay pipe-friendly. Lines are level-gated by ST_LOG_LEVEL (default info)
# and colored on a TTY. Set ST_LOG_FILE to also append plain, timestamped lines
# to a file — or call log_to_var to wire that into var/log automatically.
#   log_debug "cache miss for $key"   log_warn  "retrying ($i/3)"
#   log_info  "processed $n files"    log_error "bad config" ; die "fatal: ..."
ST_LOG_LEVEL=${ST_LOG_LEVEL:-info}

_st_lvlnum() {
  case "$1" in debug) echo 10;; info) echo 20;; warn) echo 30;; error) echo 40;; *) echo 20;; esac
}

_st_log() {
  _st_lv=$1; shift
  [ "$(_st_lvlnum "$_st_lv")" -ge "$(_st_lvlnum "$ST_LOG_LEVEL")" ] || return 0
  _st_tool=$(basename -- "$0")
  case "$_st_lv" in debug) _st_c=$_st_dim;; warn) _st_c=$_st_ylw;; error) _st_c=$_st_red;; *) _st_c='';; esac
  printf '%s%-5s%s %s: %s\n' "$_st_c" "$_st_lv" "$_st_rst" "$_st_tool" "$*" >&2
  if [ -n "${ST_LOG_FILE:-}" ]; then
    printf '%s %-5s %s: %s\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$_st_lv" "$_st_tool" "$*" \
      >>"$ST_LOG_FILE" 2>/dev/null || true
  fi
  return 0
}

log_debug() { _st_log debug "$@"; }
log_info()  { _st_log info  "$@"; }
log_warn()  { _st_log warn  "$@"; }
log_error() { _st_log error "$@"; }
die()  { log_error "$@"; exit 1; }
warn() { log_warn  "$@"; }            # back-compat shorthand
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

# --- Run id & stamped output --------------------------------------------------
# A per-run correlation id: sortable, unique, generated ONCE per process and
# exported so subshells, child processes, and python/node/rust tools (via their
# launcher) all share the SAME id. Format: <UTC compact timestamp>-<short random>
#   20260626T142530Z-3f9a1c   (ULID-like: lexicographically sortable by time).
# Export ST_RUN_ID before invoking another tool to correlate a whole pipeline.
_st_rand() {
  _st_r=$(od -An -N3 -tx1 /dev/urandom 2>/dev/null | tr -d ' \n')
  [ -n "$_st_r" ] && printf '%s' "$_st_r" || printf '%s' "$$"
}
# Assign once in THIS shell (not a subshell, so it persists), honoring any
# inherited id. This is why $(st_run_id) below is stable across calls.
: "${ST_RUN_ID:=$(date -u '+%Y%m%dT%H%M%SZ')-$(_st_rand)}"
export ST_RUN_ID

st_run_id() { printf '%s\n' "$ST_RUN_ID"; }

# st_out [subpath] -> a created output dir stamped with the run id:
#   var/out/<tool>/<run-id>[/subpath]
# Each run gets its own dir, so outputs never collide and trace back to their
# run — and to the matching log file from log_to_var (same id).
st_out() {
  st_dir out "$ST_RUN_ID${1:+/$1}"
}

# log_to_var -> also persist logs to var/log/<tool>/<run-id>.log (same id as
# st_out). Call it directly (NOT in $(...)), so the export sticks; afterwards
# the path is in $ST_LOG_FILE.
log_to_var() {
  ST_LOG_FILE="$(st_dir log)/$ST_RUN_ID.log"
  export ST_LOG_FILE
}
