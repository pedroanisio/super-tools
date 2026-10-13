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
  _ingest_bin/    # landing zone: raw drops awaiting refactor into tools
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
# the st-new templates include an out_dir()/outDir() helper.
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

## Logging

All tools share one logging convention (helpers in [`lib/common.sh`](lib/common.sh)):

- **Diagnostics → stderr, data → stdout.** Keeps tools pipe-friendly — `mytool | jq`
  sees real output, never log noise.
- **Levels** via `ST_LOG_LEVEL` = `debug | info | warn | error` (default `info`).
- **Color** auto-enables on a TTY; disable with `NO_COLOR`.

```sh
log_debug "cache miss for $key"
log_info  "processed $n files"
log_warn  "retrying ($i/3)"
log_error "bad config"          # or:  die "bad config"   (logs at error + exits 1)
```

```sh
ST_LOG_LEVEL=debug mytool        # show everything
ST_LOG_LEVEL=error mytool        # errors only
```

Persist logs under `var/log` (opt-in — one file per run, named by run id):

```sh
log_to_var                       # in the tool: enables file logging (sets $ST_LOG_FILE)
# subsequent log_* lines also append to var/log/mytool/<run-id>.log
```

Other languages follow the same convention (stderr, level from `ST_LOG_LEVEL`); the
`st-new` python/node templates ship a logger wired up this way.

## Traceable output (run ids)

Every run stamps its output with a sortable, unique **run id**, so results never
collide and trace back to the run that produced them.

```sh
out=$(st_out)                    # var/out/mytool/<run-id>/  (created)
echo "result" > "$out/report.json"
```

`st_run_id` generates the id once per process and exports `ST_RUN_ID`, so:

- the **same id** names the output dir (`st_out`) *and* the log file (`log_to_var`)
  — a run's results and its logs line up by id;
- the format `<UTC timestamp>-<random>` (e.g. `20260626T142530Z-3f9a1c`) is
  ULID-like — lexicographically sortable, so `ls var/out/mytool` lists runs in
  time order;
- export `ST_RUN_ID` before calling another tool to **correlate a whole pipeline**
  of runs under one id.

Python/Node/Rust tools inherit `ST_RUN_ID` from their launcher's environment, so a
shell tool and the python tool it calls share one id automatically. (Want true
ULIDs/UUIDs? A tool can drop in a library — the default scheme is sortable and
dependency-free.)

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

### Ingesting a raw script (`_ingest_bin/`)

Got a script you want to *become* a tool but don't have time to conform now? Drop
it in [`_ingest_bin/`](_ingest_bin/) — a git-ignored landing zone (so unfinished
drops can't contaminate the repo). When you're ready, refactor it into a real tool
(`tools/<name>/` + a `bin/<name>` launcher, wired into the logging / `var/` / run-id
conventions) and delete the original. See [`_ingest_bin/README.md`](_ingest_bin/README.md).

## Tool manpages

Every tool embeds its own manpage as a comment block, so documentation lives next
to the code and a repo-wide tool can read it **without executing anything**.

The block is delimited by `MANPAGE >>>` … `MANPAGE <<<` and uses classic man
sections (`NAME`, `SYNOPSIS`, `DESCRIPTION`, `OPTIONS`, `EXAMPLES`, `EXIT STATUS`,
`ENVIRONMENT`, `KEYWORDS`, `SEE ALSO`). The comment leader (`#` or `//`) is stripped
on render, so the same format works in shell, Python, Node, and Rust. The first line
under `NAME` must read `tool — one-line summary`; the optional `KEYWORDS` section
holds space-separated search tags (see "Finding tools" below).

```sh
# MANPAGE >>>
# NAME
#     mytool — do the thing
# SYNOPSIS
#     mytool [--flag] ARG
# DESCRIPTION
#     A short paragraph on what it does.
# OPTIONS
#     --flag   what it changes
# KEYWORDS
#     example demo searchable tags
# MANPAGE <<<
```

`st-man` is the repo-wide processor:

```sh
st-man                  # whatis-style list of every tool + its summary
st-man --search webpage # find tools by keyword/tag (apropos over names + KEYWORDS)
st-man mytool           # render one tool's full manpage (bold headers on a TTY)
st-man --check          # exit non-zero if any tool lacks a manpage (CI gate)
st-man --index TOOLS.md # regenerate a Markdown index of all tools
```

It looks for the block in `bin/<tool>` first, then the tool's source under
`tools/<tool>/`. `st-new` scaffolds the block automatically, and scaffolded tools
route `--help` to `st-man`, so following the format is the path of least resistance.

### Finding tools by keyword

Tag each tool with a `KEYWORDS` line in its manpage, then search the whole toolset —
`st-man --search` is the `apropos` to `st-man`'s `man`:

```sh
st-man --search screenshot      # tools tagged or named "screenshot"
st-man --search web capture     # AND-ed: tools matching BOTH terms
```

Matching is case-insensitive over each tool's name, its one-line summary, and its
`KEYWORDS`. The generated index (`st-man --index`) carries a keywords column too.

## Python API for third-party code

The CLI remains the primary contract, but the repo also exposes a small Python
API for code that wants to discover and run tools without shelling out manually.
The first layer is intentionally subprocess-backed: it uses the same `bin/<tool>`
launchers humans use, so tool independence and side-effect boundaries stay intact.

```python
from super_tools import discover_tools, get_tool, run_tool

for spec in discover_tools():
    print(spec.name, spec.summary, spec.keywords)

snapshot = get_tool("snapshot")
result = snapshot.run(
    "https://example.com",
    options={"scale": 2, "format": "png"},
    env_file=True,          # load <repo>/.env for this run
    run_id="example-run",
)

if result.ok:
    print(result.artifacts[0].path)
else:
    print(result.error)

# One-shot convenience:
result = run_tool(
    "extract-url",
    "https://example.com",
    options={"stdout": True},
    env_file="research.env",
)
```

API guarantees:

- discovery reads embedded manpage blocks from source files and does not execute
  tools;
- every run receives `ST_ROOT`, `ST_VAR`, and `ST_RUN_ID`;
- diagnostics and data keep the CLI convention: stderr and stdout are captured
  separately;
- `.env` loading is opt-in via `env_file=True` for `<repo>/.env` or
  `env_file="path/to/file.env"` for a specific file;
- environment precedence is: current process environment, then `env_file`, then
  explicit `env={...}`, then super-tools runtime values (`ST_ROOT`, `ST_VAR`,
  `ST_RUN_ID`, `PATH`);
- non-zero exits return a structured `ToolResult` by default, or raise
  `ToolExecutionError` when `check=True`;
- stdout lines that point at produced files/directories are returned as
  `Artifact` objects.

## Conventions

- Tool names are short, lowercase, `kebab-case`.
- Every `bin/` entry has a shebang and the executable bit.
- Every tool embeds a `MANPAGE` block and **must respond to `-h`/`--help`** by
  rendering it (side-effect-free). `st-man --check` enforces both. Multi-file
  tools intercept `--help` in their launcher, so it works even if the runtime's
  dependencies are missing.
- Give each tool a `KEYWORDS` line in its manpage so `st-man --search` can find it.
- Keep each tool self-contained; share only via `lib/` and only when it earns its keep.

## Checks

One command gates the whole repo — run it before a commit and in CI:

```sh
make check        # conform + lint + test (bare `make` does the same)
```

It runs three phases and fails on the first problem:

- **conform** — every tool is strict to the concepts above: `st-man --check` (MANPAGE
  block + side-effect-free `--help`), the executable bit + shebang on each `bin/`
  entry, kebab-case names, a `bin/<name>` launcher for every `tools/<name>`, and
  `var/` purity (nothing committed under `var/`).
- **lint** — `ruff` error classes (syntax + logic), a Python byte-compile pass,
  `sh -n` over every launcher, `cargo clippy` for each Rust crate, and `tsc` for each
  `tools/*/tsconfig.json` project (Node runs TypeScript by stripping its types without
  checking them; this step is the check). The step needs each project's pinned
  `tsc`: `make ts-deps` installs them (`npm ci --ignore-scripts --prefix tools/<name>`).
- **test** — the repo `tests/` unittest suite plus each tool's self-test script.

Single phases: `make conform` / `make lint` / `make test`. Heavier per-tool `pytest`
suites run via `make test-tools` (`make deps-test` installs pytest first); `make
check-all` is the gate plus those. `make help` lists everything. The `_ingest_bin/`
landing zone is exempt by design.
