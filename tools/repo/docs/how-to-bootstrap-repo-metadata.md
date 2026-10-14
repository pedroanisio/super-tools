# How To Bootstrap Repository Metadata

This guide is for maintainers who have already installed the `repo` binary (a host tool, installed once) and want to initialize the `.repo/` metadata it expects inside a target project. The same binary manages any number of repositories — just `cd` into each one.

## Goal

Create the common `.repo/` files and directories used by the CLI.

## Steps

### 1. Initialize the repository

```bash
repo init
```

This runs the three init steps below in one command, then writes `CLAUDE.md`
and `DISCLAIMER.md` at the repository root if they are missing. It creates:

- `.repo/health.toml`
- `.repo/skills.toml`
- `.repo/skills/`
- `.repo/references/`
- `.repo/schemas/`
- `.repo/prompts/`
- `.repo/storage/`

Existing files are not overwritten.

To initialize one area at a time instead, run the steps individually:

- `repo health init` creates `.repo/health.toml`.
- `repo skills init` creates `.repo/skills.toml`, `.repo/skills/`,
  `.repo/references/`, and `.repo/schemas/`.
- `repo prompt init` writes the built-in prompt snippets into `.repo/prompts/`.

### 2. Deploy built-in skills to agent directories

```bash
repo skills deploy
```

This writes all 48 built-in skills into `~/.agents/skills/` and creates symlinks
for every detected AI agent (Claude Code, Codex, etc.) so they are immediately
available without an external registry. Safe to re-run; use `--force` to update
after upgrading the `repo` binary.

### 3. Review the generated files

At minimum, inspect:

- `.repo/health.toml`
- `.repo/skills.toml`
- `.repo/prompts/`

Adjust them to match the actual repository standards and workflow.

## Notes

- `.repo/storage/` is created by every command except `completions` and `help`. Plans live there, and `repo docs plans` lists them.
- `repo docs` reads designs, ADRs, and references from `_docs/designs/`, `_docs/adrs/`, and `_docs/references/`. No command creates `_docs/`; create those directories yourself if you want to use them.
- External plugins are discovered in this order: `.repo/plugins/`, then `[plugins] extra_paths`, then `$REPO_PLUGIN_PATH`, then `repo-*` executables on `$PATH`. The first source that provides a name wins. `repo <name>` runs the resolved executable and propagates its exit code.
