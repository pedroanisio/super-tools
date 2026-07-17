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

If built locally only:

```bash
/path/to/repo-source/target/debug/repo --help
```

You should see the built-in command list:

- `docs`
- `health`
- `skills`
- `prompt`
- `ulid`
- `plugins`
- `completions`

## Try The Main Flows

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

### Initialize prompts

```bash
repo prompt init
```

### Initialize skills metadata

```bash
repo skills init
```

### Deploy built-in skills to your AI agents

```bash
repo skills deploy
```

Installs all 48 built-in skills into `~/.agents/skills/` and symlinks them for
every detected agent (Claude Code, Codex, etc.).

## What Gets Created

Some commands create or inspect metadata under your repository's `.repo/` directory:

- `.repo/config.toml`
- `.repo/health.toml`
- `.repo/skills.toml`
- `.repo/prompts/`
- `.repo/plugins/`
- `.repo/storage/`

The `docs` command also reads `_docs/` when present.

## When Something Looks Wrong

- Run `repo --help` to confirm the installed binary is available.
- If you built locally, run `/path/to/repo-source/target/debug/repo --help` to confirm the binary is runnable.
- Run subcommand help directly, for example `repo health --help`.
- If `health --check-updates` is used, network access is required for registry checks.
