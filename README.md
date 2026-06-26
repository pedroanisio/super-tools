# super-tools

A personal swiss-knife: a home for lots of small, mostly-independent tools used in
day-to-day coding and research. Polyglot by design (shell, Python, Node, Rust, whatever
fits), with **zero coupling between tools** — you can add or delete any one of them
without touching the rest.

## How it works

Everything in [`bin/`](bin/) is on your `PATH`. A "tool" is just an executable there.

- **Tiny tools** (one file) live directly in `bin/` as an executable script.
- **Bigger tools** (multi-file, a package, a Cargo crate) live in `tools/<name>/`,
  with a thin launcher in `bin/<name>` that invokes them.

```
super-tools/
  bin/            # everything here is on PATH — each entry is one tool
  tools/          # source for multi-file tools; bin/<name> launches them
  lib/            # optional shared helpers (e.g. common.sh)
  var/            # ALL ephemeral output — git-ignored, never committed
  setup.sh        # adds bin/ to your PATH (idempotent)
```

There is intentionally **no central dispatcher** — tools don't know about each other.

## Ephemeral files (`var/`)

Every transient file a tool produces — outputs, intermediate/process results,
caches, logs, scratch temp — goes under [`var/`](var/). It can **never** land in a
commit by accident: `var/.gitignore` ignores everything inside it except itself, so
`git add -A` and even an explicit `git add var/foo` are no-ops. (Only a deliberate
`git add -f` can override that — true of any git-ignored file.) The directory still
exists after a fresh clone, so tools always have somewhere to write.

Conventional layout (subdirs are created on demand, namespaced by tool):

```
var/out/<tool>/      outputs you may want to keep or inspect
var/cache/<tool>/    recomputable intermediate / process results
var/tmp/<tool>/      throwaway scratch, safe to wipe anytime
var/log/<tool>/      run logs
```

Get a path from any tool instead of hardcoding one:

```sh
# shell (after sourcing lib/common.sh)
out=$(st_dir out);     echo "result" > "$out/report.txt"
tmp=$(st_tmpfile .json)                       # unique temp file under var/tmp/<tool>

# python / node tools get ST_VAR in the environment (set by their launcher);
# the st-new templates include a var_dir()/varDir() helper.
```

Relocate the whole tree (e.g. out of the repo) by setting `ST_VAR`:

```sh
ST_VAR=$HOME/.cache/super-tools mytool        # per-run
export ST_VAR=$HOME/.cache/super-tools        # for the session
```

Clean up with `st-clean`:

```sh
st-clean              # wipe var/tmp (default, always safe)
st-clean cache        # wipe recomputable results
st-clean all --yes    # wipe everything under var/ (out/log included)
```

## Setup

Add `bin/` to your `PATH` once:

```sh
./setup.sh            # appends a guarded block to your shell rc (~/.zshrc)
exec $SHELL           # reload, or open a new terminal
```

Or do it manually:

```sh
export PATH="$HOME/codebases/super-tools/bin:$PATH"
```

## Adding a tool

Scaffold one with the included tool:

```sh
st-new myhello                 # shell tool -> bin/myhello
st-new fetchdata --type python # python tool -> tools/fetchdata/ + bin/fetchdata
st-new parse --type node       # node tool   -> tools/parse/ + bin/parse
st-new fastthing --type rust   # rust tool   -> tools/fastthing/ (cargo) + bin/fastthing
```

Or by hand: drop an executable file in `bin/` (`chmod +x`), give it a shebang, done.

## Conventions

- Tool names are short, lowercase, `kebab-case`.
- Every `bin/` entry has a shebang and the executable bit.
- Keep each tool self-contained; share only via `lib/` and only when it earns its keep.
- A tool should print useful `--help` / usage when run wrong.
