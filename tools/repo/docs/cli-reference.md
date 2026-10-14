# CLI Reference

This document describes the `repo` CLI as defined in `src/cli.rs`. Run the binary inside the repository you want to inspect or manage. Every command heading below names a real command path; `tests/cli_reference_drift.rs` fails when a command or long flag is added, renamed, or removed without updating this page.

## `repo`

```text
repo [OPTIONS] [COMMAND]
```

With no command, `repo` prints an overview: the documentation inventory (plans from `.repo/storage/`, other kinds from `_docs/`) and the number of built-in and external plugins.

### Global Options

These options are accepted by every command.

- `--plain` disables ANSI styling in human-readable output
- `--json` emits machine-readable output where the command supports it
- `-h`, `--help` prints help
- `-V`, `--version` prints the version

### Commands

- `init`
- `docs`
- `health`
- `skills`
- `prompt`
- `ulid`
- `plugins`
- `completions`
- `<name>` dispatches to an external plugin (see `repo plugins`)

### Common Examples

```bash
repo
repo --json
repo init
repo docs designs --status accepted --json
repo health --verbose --json
repo prompt list --tag review --json
repo skills sync --json
repo completions zsh
```

## `repo init`

Initialize a repository with every built-in default in one step.

```text
repo init
```

Runs `repo health init`, `repo skills init`, and `repo prompt init` in that order, then writes `CLAUDE.md` and `DISCLAIMER.md` at the repository root if they are missing. Existing files are never overwritten. With `--json` it prints one aggregate object with `ok`, `exit_code`, `repo_root`, and a `steps` object holding `health`, `skills`, `prompts`, and `docs` results.

```bash
repo init
repo init --json
```

## `repo docs`

Browse repository documentation and stored plans.

```text
repo docs [COMMAND]
```

With no subcommand, `repo docs` shows an overview of all document kinds. `repo docs` itself takes no options besides the global ones; the listing options belong to its subcommands.

### `repo docs plans`, `repo docs designs`, `repo docs adrs`, `repo docs references`

List one kind of document, or show one document in detail.

```text
repo docs <plans|designs|adrs|references> [OPTIONS] [QUERY]
```

- `plans` reads `.repo/storage/` (`*.md` and `*.json`, recursively)
- `designs`, `adrs`, and `references` read `_docs/<kind>/*.md`
- `refs` is an alias for `references`

Options:

- `<QUERY>` shows details for a specific document by filename, stem, or title prefix
- `--status <STATUS>` filters listed documents by status
- `--sort <date|status|title|progress>` sorts the result set
- `--limit <N>` limits the number of listed documents
- `--details <none|incomplete|all>` expands phase details in human-readable output
- `--interactive` interactively chooses one document to inspect
- `--json` emits machine-readable output for the listed documents

```bash
repo docs
repo docs plans --json
repo docs plans plan-phase-0
repo docs designs --status accepted
repo docs plans --details incomplete --sort progress
repo docs refs --limit 5
```

## `repo health`

Validate the local development environment and repository setup.

```text
repo health [OPTIONS] [COMMAND]
```

Options:

- `-u`, `--check-updates` checks for newer available tool versions (queries external registries and tooling)
- `-v`, `--verbose` also shows optional checks that are not present

When `.repo/health.toml` exists, `repo health` validates against the declared requirements; without it, the command performs a best-effort scan. With `--json` it returns a structured report including sections, check status, details, and recommendations.

```bash
repo health
repo health --verbose
repo health --check-updates --json
```

### `repo health init`

Create a blank `.repo/health.toml` template if it does not already exist.

### `repo health export`

Snapshot the current environment into `.repo/health.toml`.

### `repo health fix`

Run the `fix_cmd` of every failing custom check in `.repo/health.toml`. A `fix_cmd` starting with `builtin:` is handled by the CLI itself; for example `builtin:copy-doc CLAUDE.md` copies the embedded template.

## `repo skills`

Manage declared agent skills and the built-in skill assets.

```text
repo skills [COMMAND]
```

With no subcommand, `repo skills` checks the skills declared in `.repo/skills.toml` against the installed skills. The default check, `export`, `sync`, `install`, `fix`, and `deploy` support `--json`.

```bash
repo skills
repo skills --json
```

### `repo skills init`

Create `.repo/skills.toml` and copy the built-in assets into `.repo/skills/`, `.repo/references/`, and `.repo/schemas/`. The worked examples a built-in skill points at land in `.repo/skills/examples/`, beside the skill file. Existing files are not overwritten.

### `repo skills export`

Snapshot the installed skills into `.repo/skills.toml`.

### `repo skills sync`

Sync `.repo/skills.toml` with the installed skills.

### `repo skills install`

Install missing skills declared in `.repo/skills.toml` by delegating to `npx skills add`.

### `repo skills fix`

Remove entries that cannot be fixed from `.repo/skills.toml`.

### `repo skills deploy`

Install every built-in skill into `~/.agents/skills/` and create agent-specific symlinks for each detected agent.

- `-f`, `--force` overwrites already-installed skills and symlinks

```bash
repo skills deploy
repo skills deploy --force
```

## `repo prompt`

List, show, and materialize reusable prompt snippets.

```text
repo prompt [OPTIONS] [COMMAND]
repo prompt <NAME>
```

With no subcommand, `repo prompt` lists the available prompts. `repo prompt <NAME>` prints the named prompt to stdout. Built-in prompts are embedded at compile time; prompts in `.repo/prompts/` override built-ins by name.

- `--tag <TAG>` filters the listing by tag

```bash
repo prompt
repo prompt --tag review
repo prompt format-plan
```

### `repo prompt list`

List all available prompts.

- `--tag <TAG>` filters the listing by tag

```bash
repo prompt list --tag review --json
```

### `repo prompt init`

Write the built-in prompts into `.repo/prompts/` without replacing files that are already present.

## `repo ulid`

Generate one or more ULIDs.

```text
repo ulid [OPTIONS]
```

- `-n`, `--count <N>` sets how many ULIDs to generate (default 1)

```bash
repo ulid
repo ulid -n 3
```

## `repo plugins`

List discovered plugins and inspect individual plugin metadata.

```text
repo plugins [COMMAND]
```

With no subcommand, `repo plugins` behaves like `repo plugins list`.

External plugins are discovered from `.repo/plugins/`, from `[plugins] extra_paths` in `.repo/config.toml`, and from `repo-*` executables on `$REPO_PLUGIN_PATH` and then `$PATH`. The first source to provide a name wins, built-ins cannot be shadowed, and names in `[plugins] disabled` are skipped. `repo <name> [args...]` runs an external plugin's executable, forwards the arguments, exposes the repository root as `$REPO_ROOT`, and propagates the plugin's exit code.

### `repo plugins list`

List built-in and external plugins with version, type, capabilities, and description.

```bash
repo plugins list
repo plugins --json
```

### `repo plugins info`

Show details about one discovered plugin.

```text
repo plugins info <NAME>
```

```bash
repo plugins info docs
repo plugins info docs --json
```

## `repo completions`

Generate shell completion scripts on demand.

```text
repo completions <bash|elvish|fish|powershell|zsh>
```

```bash
repo completions zsh
repo completions bash
```

## Exit Status

| Code | Meaning |
|------|---------|
| 0 | Success, including `--help` and `--version` |
| 1 | Command failure: failed checks or validation, blocking parse errors, an unknown command with no matching external plugin, an external plugin with no executable, or `repo plugins info` with an unknown name |
| 2 | Usage error: invalid arguments or values rejected by the argument parser |
| 127 | An external plugin's executable could not be started |
| other | `repo <name>` returns the external plugin's own exit code |

Initialization paths are non-destructive and skip files that already exist.
