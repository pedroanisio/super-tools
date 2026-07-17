# Architecture

This document explains how the `repo` CLI is structured today.

## Deployment Model

`repo` is a host tool vendored in super-tools (`tools/repo/`) and run via the `bin/repo` launcher, which builds it on first use and puts it on `PATH`. You run it inside any repository you want to manage; each repository keeps its own `.repo/` metadata directory and the binary itself is not copied per-codebase.

## High-Level Shape

The project is currently a single Rust binary crate:

- `tools/repo`

The crate compiles one executable:

- `repo`

## Entry Point

The binary entry point is `tools/repo/src/main.rs`, which calls into `lib.rs`.

### `lib.rs`

The library root. Parses CLI arguments via clap and dispatches to the appropriate command handler. It is responsible for:

- parsing top-level arguments
- honoring `--plain` and `--json` global flags
- dispatching built-in subcommands through the `commands/` layer
- attempting to match external plugin commands

## Command Dispatch Layer (`commands/`)

Thin handlers that sit between CLI argument parsing and the built-in plugin implementations. Each file receives parsed clap arguments and delegates to the corresponding `plugin::builtin::*` module.

| File | Dispatches to |
|------|---------------|
| `commands/docs.rs` | `plugin::builtin::docs` |
| `commands/health.rs` | `plugin::builtin::health` |
| `commands/skills.rs` | `plugin::builtin::skills` |
| `commands/prompt.rs` | `plugin::builtin::prompt` |
| `commands/ulid.rs` | `plugin::builtin::ulid` |
| `commands/plugins.rs` | Plugin discovery and listing |
| `commands/overview.rs` | Repository overview (default, no subcommand) |
| `commands/external.rs` | External plugin dispatch (runs the resolved executable) |

## Core Support Modules

### `config.rs`

Loads `.repo/config.toml` into a small `RepoConfig` model and provides repository root discovery.

### `output.rs`

Provides lightweight ANSI formatting helpers and honors `NO_COLOR`.

### `progress.rs`

Terminal spinner/progress indicator. Animates in TTY contexts, no-ops otherwise.

### `plugin/`

Contains plugin discovery and plugin manifest parsing.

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

The crate embeds default files with `include_str!` from:

- `tools/repo/defaults/prompts/`
- `tools/repo/defaults/skills/`
- `tools/repo/defaults/references/`
- `tools/repo/defaults/schemas/`
- `tools/repo/defaults/traits/`
- `tools/repo/defaults/templates/`
- `tools/repo/defaults/examples/`
- `tools/repo/defaults/scripts/`

These defaults are copied into `.repo/` by the relevant commands when needed.

## Current Constraints

The implementation is usable, but there are clear structural limits:

- command parsing and command logic are tightly coupled (clap structs are
  flattened back into `&[&str]` and re-parsed by the built-ins)
- large built-in modules mix parsing, filesystem I/O, rendering, and policy
- automated tests and a coverage threshold exist, but command-path coverage is
  still shallow in places

External plugin execution is implemented: discovery spans `.repo/plugins/`,
`[plugins] extra_paths`, and `repo-*` on `$PATH`/`$REPO_PLUGIN_PATH`, and
`repo <name>` runs the resolved executable.

## Recommended Refactoring Direction

If the codebase grows, the next clean split would be:

1. move pure parsing and domain logic into library-style modules
2. keep CLI argument handling thin
3. separate rendering from scanning/parsing logic
4. add tests around parsing and command behavior before larger feature work
