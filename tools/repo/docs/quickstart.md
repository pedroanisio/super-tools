# Quick Start

This guide is for developers who want to use the `repo` CLI inside a repository.

## Prerequisites

- Rust toolchain with `cargo`

## Get The Binary

Inside super-tools, `repo` is already on your `PATH` via the `bin/repo` launcher,
which builds a release binary on first use — nothing to install.

To build it directly (e.g. to use it elsewhere):

```bash
cargo build --release --manifest-path tools/repo/Cargo.toml
```

## Move To Your Repository

```bash
cd /path/to/your-repository
```

## Run The Help Command

If installed:

```bash
repo --help
```

If built locally only, run it from the super-tools checkout where you built it:

```bash
/path/to/super-tools/tools/repo/target/release/repo --help
```

You should see the built-in command list:

- `init`
- `docs`
- `health`
- `skills`
- `prompt`
- `ulid`
- `plugins`
- `completions`

## Try The Main Flows

### Initialize the repository

```bash
repo init
```

Creates the `.repo/` metadata and writes `CLAUDE.md` and `DISCLAIMER.md` if they
are missing. It runs `repo health init`, `repo skills init`, and
`repo prompt init`, which you can also run one at a time.

### Show the repository overview

```bash
repo
```

### Inspect documentation state

```bash
repo docs
```

### Check environment health

```bash
repo health
```

### Deploy built-in skills to your AI agents

```bash
repo skills deploy
```

Installs all 48 built-in skills into `~/.agents/skills/` and symlinks them for
every detected agent (Claude Code, Codex, etc.).

## What Gets Created

`repo init` creates this metadata under your repository's `.repo/` directory:

- `.repo/health.toml`
- `.repo/skills.toml`
- `.repo/skills/`
- `.repo/references/`
- `.repo/schemas/`
- `.repo/prompts/`
- `.repo/storage/`

Every command except `completions` and `help` creates `.repo/storage/`, where
plans live. Two optional inputs are never created and are read only when you add
them: `.repo/config.toml` (configuration, such as `[plugins]`) and
`.repo/plugins/` (repository-local plugins). The `docs` command also reads
`_docs/designs/`, `_docs/adrs/`, and `_docs/references/` when present.

## When Something Looks Wrong

- Run `repo --help` to confirm the installed binary is available.
- If you built locally, run `/path/to/super-tools/tools/repo/target/release/repo --help` to confirm the binary is runnable.
- Run subcommand help directly, for example `repo health --help`.
- If `health --check-updates` is used, network access is required for registry checks.
