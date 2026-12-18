# super-tools

A personal swiss-knife: a home for lots of small, mostly-independent tools used in
day-to-day coding and research. Polyglot by design (shell, Python, Node, Rust, whatever
fits). Each tool has its own entry point. Tools may need credentials, binaries,
models or outside services; the tool index lists these requirements. Some tools
compose other tools for specific input modes.

## How it works

Everything in [`bin/`](bin/) is on your `PATH`. A "tool" is just an executable there.

- **Tiny tools** (one file) live directly in `bin/` as an executable script.
- **Bigger tools** (multi-file, a package, a Cargo crate) live in `tools/<name>/`,
  with a thin launcher in `bin/<name>` that invokes them.

<!-- BEGIN GENERATED: tree (make docs; do not edit by hand) -->
```text
super-tools/
  bin/                  # everything here is on PATH — each entry is one tool
  tools/                # source for multi-file tools; bin/<name> launches them
  lib/                  # shared shell helpers (common.sh: logging, var/ paths, run ids)
  super_tools/          # Python API for discovering and running tools
  tests/                # repo unittest suite (make test)
  scripts/              # repo maintenance scripts (readme_sync.py: make docs; md_links.py, changelog_check.py, docstring_ratchet.py: make conform; govern_architecture.py: the govern architecture frame)
  docs/                 # design notes and shared JSON schemas
  generated/            # output that tools and agents produce and the repo keeps (dir 700, files 600), e.g. the govern architecture frame
  frontend/             # Flask web app for document vaults (see frontend/README.md)
  var/                  # ALL ephemeral output — git-ignored, never committed
  _ingest_bin/          # landing zone: raw drops awaiting refactor into tools
  Makefile              # the gate: make check; make help lists every target
  setup.sh              # optional contributor setup; --path-only adds bin/ without the test venv
  requirements-dev.txt  # test dependencies of the gate; setup.sh installs them
  README.md             # this file
  CLAUDE.md             # binding rules for agents and contributors
```
<!-- END GENERATED: tree -->

There is intentionally **no central dispatcher**. Run each tool directly; check
its needs entry for runtime requirements and integrations.

## Ephemeral files (`var/`)

Every transient file a tool produces — outputs, intermediate/process results,
caches, logs, scratch temp — goes under [`var/`](var/). It can **never** land in a
commit by accident: `var/.gitignore` ignores everything inside it except itself, so
`git add -A` and even an explicit `git add var/foo` are no-ops. (Only a deliberate
`git add -f` can override that — true of any git-ignored file.) The directory still
exists after a fresh clone, so tools always have somewhere to write.

Conventional layout (subdirs are created on demand, namespaced by tool):

```text
var/out/<tool>/      outputs you may want to keep or inspect
var/cache/<tool>/    recomputable intermediate / process results
var/tmp/<tool>/      throwaway scratch, safe to wipe anytime
var/log/<tool>/      run logs
```

Get a path from any tool instead of hardcoding one:

<!-- readme-example: source=lib/common.sh -->
```sh
# shell (after sourcing lib/common.sh)
out=$(st_dir out);     echo "result" > "$out/report.txt"
tmp=$(st_tmpfile .json)                       # unique temp file under var/tmp/<tool>

# python / node tools get ST_VAR in the environment (set by their launcher);
# the st-new templates include an out_dir()/outDir() helper.
```

Relocate the whole tree (e.g. out of the repo) by setting `ST_VAR`:

<!-- readme-example: skip: mytool is a placeholder for a tool name -->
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

<!-- readme-example: source=lib/common.sh -->
```sh
log_debug "cache miss for $key"
log_info  "processed $n files"
log_warn  "retrying ($i/3)"
log_error "bad config"          # or:  die "bad config"   (logs at error + exits 1)
```

<!-- readme-example: skip: mytool is a placeholder for a tool name -->
```sh
ST_LOG_LEVEL=debug mytool        # show everything
ST_LOG_LEVEL=error mytool        # errors only
```

Persist logs under `var/log` (opt-in — one file per run, named by run id):

<!-- readme-example: source=lib/common.sh -->
```sh
log_to_var                       # in the tool: enables file logging (sets $ST_LOG_FILE)
# subsequent log_* lines also append to var/log/mytool/<run-id>.log
```

Other languages follow the same convention (stderr, level from `ST_LOG_LEVEL`); the
`st-new` python/node templates ship a logger wired up this way.

## Traceable output (run ids)

Every run stamps its output with a sortable, unique **run id**, so results never
collide and trace back to the run that produced them.

<!-- readme-example: source=lib/common.sh -->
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

For govern, Node 24 or later and `bin/` on PATH are sufficient. Contributor setup
is optional. To add this clone to PATH without creating a venv, run
`./setup.sh --path-only`.

### Prerequisites

`make check` runs every suite in the repo, so it needs every toolchain they use:

| Toolchain | Needed by | Notes |
|---|---|---|
| Python 3.12, 3.12.8 or later | the repo `.venv`, every Python tool | Tool tests match argparse's "invalid choice" wording, which lists the choices unquoted only from 3.12.8 on in 3.12: Ubuntu 24.04's 3.12.3 and 3.13.18 quote them and fail. `uv venv --python '>=3.12.8,<3.13' .venv` picks a fitting one. `setup.sh` warns when the venv does not fit. |
| [uv](https://docs.astral.sh/uv/) (recommended) | `setup.sh`, tool-local venvs | Without uv, `setup.sh` falls back to `python3 -m venv` and pip. |
| Node.js 24 or newer, with npm | `make lint` (tsc), `make test-node` | `make ts-deps` installs each TypeScript tool's `node_modules`. |
| Rust (`cargo`, plus the `rustfmt` and `clippy` components) | `make lint`, `make test` | `cargo` must be on `PATH` (`~/.cargo/bin`), or lint fails. `rustup component add rustfmt clippy`. |
| JDK 17+ and an Android SDK (platform 35) | `make android` only | Set `ANDROID_HOME`, or write `sdk.dir=` in `tools/govern/android/local.properties`. |

Some launchers in `bin/` (`txt-to-rdf`, `transcribe`, `media-dl`, …) prefer a
tool-local `tools/<tool>/.venv` and fall back to the system `python3` without
one. On a system Python outside 3.12.8–3.12.x, or without the tool's
dependencies, create that venv: `uv venv --python '>=3.12.8,<3.13' tools/<tool>/.venv`,
then `uv pip install --python tools/<tool>/.venv/bin/python -r tools/<tool>/requirements.txt`.

For the contributor test environment, run once from the root of your clone:

<!-- readme-example: skip: setup.sh installs system and Python dependencies -->
```sh
./setup.sh            # see below; safe to re-run
exec $SHELL           # reload, or open a new terminal
```

`setup.sh` does two things, each skipped when already done:

- appends a guarded `export PATH=".../bin:$PATH"` line for this clone's `bin/` to
  `~/.bashrc` when your `$SHELL` is bash, and to `~/.zshrc` for any other shell;
- creates the repo-root `.venv` the `make` targets run in (`uv venv`, or
  `python3 -m venv` without uv) and installs
  [`requirements-dev.txt`](requirements-dev.txt), the test dependencies of
  `make test`, into it.

Or do it by hand, with your clone's path:

<!-- readme-example: skip: edits the shell profile; /path/to is a placeholder -->
```sh
export PATH="/path/to/super-tools/bin:$PATH"
uv venv .venv && uv pip install --python .venv/bin/python -r requirements-dev.txt
```

## Adding a tool

Scaffold one with the included tool:

<!-- readme-example: skip: st-new writes new tools into the checkout -->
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
st-man                   # whatis-style list of every tool + its summary
st-man --list            # the same list
st-man --search webpage  # find tools by keyword/tag (apropos over names + KEYWORDS)
st-man --apropos webpage # the same search
st-man snapshot          # render one tool's full manpage (bold headers on a TTY)
st-man --check           # exit non-zero if a tool lacks a manpage or --help (make conform runs it)
st-man --index TOOLS.md  # write a Markdown index of all tools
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

## Tool index

Every tool tracked in `bin/`, with the one-line summary from its manpage
(`st-man TOOL` renders the full page):

<!-- BEGIN GENERATED: tools (make docs; do not edit by hand) -->
| tool | summary | needs |
| --- | --- | --- |
| `android-nav` | install an Android app and capture all of its navigation | binary: python3, adb; Android device/emulator; credential: none; service: none. |
| `annotate-html` | render a pos-annotate document as a standalone HTML dashboard | binary: python3; credential: none; service: none. |
| `bundled-pos-annotate` | annotate many doc-envelopes into one merged annotation | binary: python3; spaCy packages and language model; credential: none; service: none. |
| `channel-study` | compare several video-analyze runs and write one consolidated PDF report | binary: python3; the video-analyze venv (weasyprint for the PDF); credential: configured API key for the model stage; service: Anthropic API for the model stage. |
| `claim-chain` | reconstruct a pos-annotate annotated.json as logic-bound claim chains | binary: python3; credential: none; service: none. |
| `confluence-export` | export every space, page, blog post, comment, label and attachment a Confluence Cloud account can read | binary: python3; credential: Atlassian email and API token; service: Confluence Cloud. |
| `deep-dive` | generate a two-host NotebookLM-style deep-dive podcast script from source documents, ready for TTS | binary: python3, pdftotext for PDFs; structlog; credential: Anthropic API key (except dry-run); service: Anthropic API (except dry-run). |
| `doc-envelope` | ULID-stamp a document and address its paragraphs | binary: python3; credential: none; service: none. |
| `docray-html` | schema-aware renderer for pdf-extract output bundles | binary: python3; schema packages for validation; credential: none; service: none. |
| `elevenlabs` | the ElevenLabs API: speech, sound effects, music, transcription and voices, with provenance | binary: python3; credential: ElevenLabs API key; service: ElevenLabs API. |
| `extract-url` | extract a URL's readable article text as provenance-stamped plain text | binary: python3; requirements.txt; Chromium for rendered pages; credential: none; service: target website. |
| `gdrive-rw` | read and write Google Drive files (Drive API v3) from the CLI | binary: Rust toolchain for first build; credential: Google service account or OAuth token; service: Google Drive API. |
| `gh-clone` | clone many GitHub repositories in parallel from a list file | binary: python3, git; credential: GitHub credentials for private repos; service: GitHub. |
| `govern` | run lanes of agent work (videos, software, ops, any process) through checked stages, with few tokens | binary: Node 24+; configured harnesses for agent commands; credential: harness credentials for agent commands; service: none for lanes; configured services for integrations. |
| `jira-cli` | read and change Jira Cloud issues and Confluence Cloud spaces, pages and comments over REST | binary: python3; credential: Atlassian email and API token; service: Jira/Confluence Cloud. |
| `karaoke-subs` | word-level karaoke ASS subtitles from audio (faster-whisper) | binary: python3; faster-whisper and model; credential: none; service: model download on first use. |
| `lexicon-bundle` | merge many doc-envelope lexicons into one provenance-rich bundle | binary: python3; credential: none; service: none. |
| `lexicon-html` | render a doc-envelope lexicon as a standalone HTML dashboard | binary: python3; credential: none; service: none. |
| `make-video` | render audio + subtitles into a subtitled, audio-reactive video | binary: python3, ffmpeg with libass; NVENC GPU for GPU mode; credential: none; service: none. |
| `media-dl` | download audio/video from YouTube and 1800+ sites (yt-dlp) | binary: python3, Docker; or yt-dlp, ffmpeg, deno locally; credential: site cookies where required; service: Docker daemon by default; source media sites. |
| `nlp-extract` | extract all POS tags and named entities (NER) from a URL or text | binary: python3; spaCy packages and language model; Chromium for render mode; credential: none; service: target website for URL inputs. |
| `notebook-dl` | back up Google NotebookLM notebooks (sources, notes, artifacts) to disk | binary: python3; notebooklm-py; browser for login; credential: Google browser session; service: NotebookLM. |
| `page-archive` | save a URL's rendered DOM and every asset it loaded, offline | binary: python3; Playwright and Chromium; credential: none; service: target website. |
| `pdf-extract` | extract DataCite 4.5 metadata & doc-ray content bundles from a PDF | binary: Rust toolchain for first build; pdfium for geometry; credential: none; service: none. |
| `pdf-ocr` | OCR scanned PDF pages into text + boxes (tesseract or oar-ocr) | binary: Rust toolchain for first build, pdftoppm; tesseract or oar-ocr; credential: none; service: none. |
| `pdf-to-text` | extract a PDF's text to plain text or JSON | binary: python3; PyMuPDF; credential: none; service: none. |
| `pos-annotate` | add a POS / NER / noun-phrase layer to a doc-envelope document | binary: python3; spaCy packages and language model; credential: none; service: none. |
| `pos-to-rdf` | build an RDF graph of a text's content from its POS annotation | binary: python3; rdflib; credential: none; service: none. |
| `psd-spec-fetch` | extract Adobe's PSD/PSB spec to provenance-stamped Markdown | binary: python3; requests, beautifulsoup4; credential: none; service: Adobe specification website. |
| `rdf-article-pdf` | compose a publication-grade article from a pos-to-rdf graph and render it to PDF | binary: python3; rdflib, reportlab, anthropic; credential: Anthropic API key; service: Anthropic API. |
| `rdf-prose-pdf` | cherry-pick pos-to-rdf statements into extended prose rendered as PDF | binary: python3; rdflib, reportlab; credential: none; service: none. |
| `rdf-to-prose` | render an RDF graph as prose in a self-contained RDFa+JSON-LD HTML document (inverse of txt-to-rdf / pos-to-rdf) | binary: python3; rdflib; optional lemminflect; credential: none; service: none. |
| `repo` | repository-maintenance CLI: .repo/ metadata, health, skills, docs, plugins | binary: Rust toolchain for first build; git for repository operations; credential: none for local operations; service: none for local operations. |
| `snapshot` | capture a complete, high-resolution, full-page image of a URL | binary: python3; Playwright and Chromium; credential: none; service: target website. |
| `spec-vendor` | vendor a catalog of specifications with SHA-256 provenance | binary: python3; adapter dependencies; credential: none; service: catalog source websites. |
| `st-clean` | wipe ephemeral files under var/ | binary: POSIX shell and standard utilities; credential: none; service: none. |
| `st-man` | show, search, and process the embedded manpages of super-tools | binary: POSIX shell, python3 and standard utilities; credential: none; service: none. |
| `st-new` | scaffold a new super-tool | binary: POSIX shell and standard utilities; credential: none; service: none. |
| `stmt` | versioned rule store, event gate and work queue for agents, on SQLite | binary: Node 24.12+ with built-in SQLite and ICU time-zone data; credential: none; service: none. |
| `to-mp3` | convert audio/video files to MP3 (ffmpeg) | binary: python3, ffmpeg; credential: none; service: none. |
| `transcribe` | transcribe audio/video to text/SRT/VTT/JSON (faster-whisper, local) | binary: python3; faster-whisper and model; ffmpeg for extra containers; credential: Hugging Face token for gated diarization models; service: model download on first use. |
| `tts-dialogue` | render a written dialogue into a produced, multi-voice audio program | binary: python3, ffmpeg; selected TTS engine and model; credential: Hugging Face token for gated models; service: model downloads as needed. |
| `txt-to-rdf` | map text (or a URL / file) into a validated RDF knowledge graph | binary: python3; anthropic, rdflib; extract-url for URL inputs; credential: Anthropic API key; service: Anthropic API. |
| `upscale-video` | upscale a video to a higher resolution (720p → 4K/8K) | binary: python3, ffmpeg, ffprobe; Real-ESRGAN and Vulkan GPU for AI mode; credential: none; service: none after dependencies are installed. |
| `video-analyze` | analyse a video's construction and execution: shots, sound, text, scores | binary: python3, ffmpeg, ffprobe, tesseract; requirements.txt; credential: configured API key for model stage; service: Anthropic API for model stage. |
| `video-rea` | reverse engineer a video interval into a procedural scene-render scene | binary: python3, ffmpeg, ffprobe; requirements.txt; scene-render for rendering; credential: none; service: none for local operations. |
| `web-search` | search the web, images, news, or videos via the Brave Search API | binary: curl, jq; credential: Brave Search API key; service: Brave Search API. |
| `yt-channel-stats` | public stats for any YouTube channel: views, cadence, outliers | binary: python3; yt-dlp; markdown and weasyprint for PDF; credential: none; service: YouTube. |
<!-- END GENERATED: tools -->

## Python API for third-party code

The CLI remains the primary contract, but the repo also exposes a small Python
API for code that wants to discover and run tools without shelling out manually.
The first layer is intentionally subprocess-backed: it uses the same `bin/<tool>`
launchers humans use, so tool independence and side-effect boundaries stay intact.

<!-- readme-example: skip: runs snapshot and extract-url, which talk to the network -->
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
- **Exit status 2 means a usage error, in every tool.** A bad option, a missing argument or an invalid value
  exits 2 (argparse's and clap's default; don't override it), and the tool's `EXIT STATUS` lists 2 as a usage
  error. A tool's own outcomes never use 2: they take 1 if the tool doesn't already use 1, otherwise the lowest
  free code from 3 up. 130 stays "interrupted". `tests/test_exit_status_convention.py` checks every manpage.
- Give each tool a `KEYWORDS` line in its manpage so `st-man --search` can find it.
- Keep each tool self-contained; share only via `lib/` and only when it earns its keep.

## Checks

One command gates the whole repo — run it before every commit (the repo has no CI
configuration, so nothing runs it for you):

<!-- readme-example: skip: is the make check that runs this test -->
```sh
make check        # conform + lint + test (bare `make` does the same)
```

It runs three phases and fails on the first problem:

- **conform** — every tool is strict to the concepts above: `st-man --check` (MANPAGE
  block + side-effect-free `--help`), `st-man --check-env` (every environment
  variable a tool reads is in its ENVIRONMENT section) and `st-man --check-flags`
  (every flag it defines is in its SYNOPSIS, OPTIONS or COMMANDS), the executable
  bit + shebang on each `bin/` entry, kebab-case names, a `bin/<name>` launcher
  for every `tools/<name>`, `var/` purity (nothing committed under `var/`), this
  README's generated blocks being current (`make docs` regenerates them), a link
  back to this README from every `README.md` below the root
  (`scripts/md_links.py backlinks`), every relative link in the tracked Markdown
  resolving to a tracked file or directory (`scripts/md_links.py relative`),
  every tracked `CHANGELOG.md` in Keep a Changelog form
  (`scripts/changelog_check.py`), and docstring coverage per Python package at
  its floor in `scripts/docstring_floors.json` (`scripts/docstring_ratchet.py`).
- **lint** — `ruff` error classes (syntax + logic), a Python byte-compile pass,
  `sh -n` over every launcher, `cargo clippy` for each Rust crate, and `tsc` for each
  `tools/*/tsconfig.json` project (Node runs TypeScript by stripping its types without
  checking them; this step is the check). The step needs each project's pinned
  `tsc`: `make ts-deps` installs them (`npm ci --ignore-scripts --prefix tools/<name>`).
- **test** — the repo `tests/` unittest suite (its imports come from
  `requirements-dev.txt`), each tool's Python self-test script
  (`tools/*/test_*.py`), the Node suites (`node --test` over
  `tools/*/test/*.test.ts`), and `cargo test` for each Rust crate.

The suite includes `tests/test_readme_examples.py`, which runs every `sh`, `bash`
and `python` block in every tracked `README.md` and fails on a non-zero exit, so a
README example that stops working fails the gate. Every code fence names its
language (`text` for output, trees and prose). A block that cannot run in the gate
carries a marker on the line directly above its fence, with the reason:

```text
<!-- readme-example: skip: talks to the network -->
<!-- readme-example: cwd=repo source=lib/common.sh requires=rdflib -->
```

`cwd=repo` runs the block from the repository root instead of an empty directory,
`source=` loads a repo shell file first, and `requires=` skips the block when a
Python module is missing. The full syntax is in the test's docstring.

Single phases: `make conform` / `make lint` / `make test`. Heavier per-tool `pytest`
suites run via `make test-tools` (`make deps-test` installs pytest first); `make
check-all` is the gate plus those. `make help` lists everything. The `_ingest_bin/`
landing zone is exempt by design.

Every target, from the `## target:` comment above it in the Makefile:

<!-- BEGIN GENERATED: make-targets (make docs; do not edit by hand) -->
| target | what it does |
| --- | --- |
| `make check` | the gate (default goal): conform + lint + test |
| `make check-all` | the gate + the heavier per-tool pytest suites (test-tools) |
| `make venv` | guard the other targets run first: fail unless .venv exists (./setup.sh creates it) |
| `make conform` | every tool is strict to the super-tools concepts (MANPAGE + --help, env vars and flags documented, bin/ hygiene, names, launchers, var/ purity), README.md is current, every sub-README links back to it, relative Markdown links resolve, every CHANGELOG.md is well formed and docstring coverage holds its floors |
| `make lint` | ruff error classes + python byte-compile + shell syntax + rust clippy + typescript (tsc) |
| `make test` | repo unittest suite + per-tool python self-tests + node suites + rust cargo test |
| `make test-selftests` | the per-tool Python self-tests (tools/*/test_*.py); a tool with its own Makefile runs its own `make check` in its own .venv instead |
| `make test-node` | the node suites (tools/*/test/*.test.ts and *.test.js); a failing suite prints node's failing-tests report |
| `make test-tools` | the README examples, then the heavier per-tool pytest suites (opt-in; run deps-test first, plus each tool's dev deps) |
| `make deps-test` | install pytest into .venv (for test-tools) |
| `make ts-deps` | npm ci --ignore-scripts each tools/*/tsconfig.json project (installs the tsc that lint runs) |
| `make android` | test and build the govern remote Android app (debug APK); needs a JDK 17+ and an Android SDK (ANDROID_HOME) |
| `make stmt-package` | build the standalone stmt archive and its SHA256SUMS in generated/stmt-package/ (Node alone runs it) |
| `make stmt-vendor` | replace tools/stmt with a clean copy of github.com/pedroanisio/stmt at REF (default main); records the commit in tools/stmt/VENDORED.md |
| `make docs` | regenerate README.md's generated blocks (tree, tool index, make targets) |
| `make help` | list these targets (read from the `## target:` comment above each one) |
<!-- END GENERATED: make-targets -->
