# Architecture

This document explains how the `repo` CLI is structured today.

## Deployment Model

`repo` is a host tool vendored in super-tools (`tools/repo/`) and run via the `bin/repo` launcher, which builds it on first use and puts it on `PATH`. You run it inside any repository you want to manage; each repository keeps its own `.repo/` metadata directory and the binary itself is not copied per-codebase.

## High-Level Shape

The project is a single Rust crate, `tools/repo`, with a library target
(`repo`, used by the binary and by the integration tests in `tests/`) and one
executable, `repo`.

## Entry Point

The binary entry point is `tools/repo/src/main.rs`, which calls `repo::run_cli` in `lib.rs` and exits with the code it returns.

### `cli.rs`

The clap derive definitions: the top-level `Cli` with the global `--plain` and `--json` flags, every subcommand and its arguments, and the help examples. It is the source of truth for the command surface; `tests/cli_reference_drift.rs` checks `docs/cli-reference.md` against it.

### `lib.rs`

The library root. It parses arguments with `Cli` and dispatches to a command handler. It is responsible for:

- returning clap's exit code for help, version, and usage errors
- honoring the `--plain` and `--json` global flags
- dispatching built-in subcommands through the `commands/` layer
- generating shell completions
- routing any other subcommand name to `commands/external.rs`, which runs a discovered external plugin or reports an unknown command

## Command Dispatch Layer (`commands/`)

Thin handlers that sit between CLI argument parsing and the built-in plugin implementations. Each file receives parsed clap arguments and delegates to the corresponding `plugin::builtin::*` module.

| File | Dispatches to |
|------|---------------|
| `commands/init.rs` | `health init`, `skills init`, and `prompt init` in turn, then writes `CLAUDE.md` and `DISCLAIMER.md` if missing |
| `commands/docs.rs` | `plugin::builtin::docs` |
| `commands/health.rs` | `plugin::builtin::health` |
| `commands/skills.rs` | `plugin::builtin::skills` |
| `commands/prompt.rs` | `plugin::builtin::prompt` |
| `commands/ulid.rs` | `plugin::builtin::ulid` |
| `commands/plugins.rs` | Plugin discovery and listing |
| `commands/overview.rs` | Repository overview (default, no subcommand) |
| `commands/external.rs` | External plugin dispatch: runs the executable a discovered plugin resolves to with `$REPO_ROOT` set, and returns its exit code (127 if it cannot start) |

## Core Support Modules

### `config.rs`

Loads `.repo/config.toml` into a small `RepoConfig` model and provides repository root discovery.

### `error.rs`

Defines `RepoError`, the typed error that the `health` and `skills` built-ins return for filesystem, lookup, and overwrite failures. Callers print it on stderr and map it to a non-zero exit code.

### `output.rs`

Provides lightweight ANSI formatting helpers and honors `NO_COLOR`.

### `progress.rs`

Terminal spinner/progress indicator. Animates in TTY contexts, no-ops otherwise.

### `plugin/`

Contains plugin discovery (`mod.rs`) and plugin manifest parsing (`manifest.rs`). External plugins are discovered from `.repo/plugins/`, then `[plugins] extra_paths` in `.repo/config.toml`, then `repo-*` executables on `$REPO_PLUGIN_PATH`, then on `$PATH`. The first source to provide a name wins, built-ins cannot be shadowed, and external plugins named in `[plugins] disabled` are dropped (built-ins cannot be disabled).

## Built-In Command Modules

Built-in command behavior lives under `tools/repo/src/plugin/builtin/`.

### `docs.rs`

Handles:

- scanning `_docs/`
- scanning `.repo/storage/`
- parsing frontmatter
- deriving plan progress
- table and JSON output

### `health.rs`

Handles:

- environment probing
- tool version checks
- update checks
- runtime and shell detection
- custom configured checks

### `health_config.rs`

Contains the config model and snapshot/template helpers used by `health`.

### `skills.rs`

Handles:

- `.repo/skills.toml`
- built-in asset initialization
- installed-skill scanning
- export, sync, install, and fix flows

### `prompt.rs`

Handles:

- embedded prompt defaults
- prompt parsing
- prompt listing and filtering
- prompt initialization into `.repo/prompts/`

### `ulid.rs`

Handles ULID generation.

## Embedded Defaults

The crate embeds default files with `include_str!` and `include_bytes!` from:

- `tools/repo/defaults/docs/` (`CLAUDE.md` and `DISCLAIMER.md`, written by `repo init` and `builtin:copy-doc`)
- `tools/repo/defaults/health.toml` (the `repo health init` template)
- `tools/repo/defaults/skills.toml` (the `repo skills init` template)
- `tools/repo/defaults/skills/` (Markdown skills and `.skill` bundles)
- `tools/repo/defaults/references/`
- `tools/repo/defaults/schemas/`
- `tools/repo/defaults/prompts/`
- `tools/repo/defaults/templates/` (supporting files for individual skills)
- `tools/repo/defaults/examples/` (supporting files for individual skills)
- `tools/repo/defaults/scripts/` (supporting files for individual skills)

These defaults are copied into `.repo/` (and, for `docs/`, the repository root) by the relevant commands. `tests/architecture_drift.rs` checks this list against the includes in `src/`.

## Current Constraints

The implementation is usable, but there are clear structural limits:

- command parsing and command logic are tightly coupled (clap structs are
  flattened back into `&[&str]` and re-parsed by the built-ins)
- large built-in modules mix parsing, filesystem I/O, rendering, and policy
- unit and integration tests exist, but no coverage threshold is configured
  or enforced, and command-path coverage is still shallow in places

## Recommended Refactoring Direction

If the codebase grows, the next clean split would be:

1. move pure parsing and domain logic into library-style modules
2. keep CLI argument handling thin
3. separate rendering from scanning/parsing logic
4. add tests around parsing and command behavior before larger feature work
