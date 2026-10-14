# repo

## Disclaimer

This work is subject to the methodological caveats and commitments described in [@DISCLAIMER.md](./DISCLAIMER.md).
> No statement or premise not backed by a real logical definition or verifiable reference should be taken for granted.

## Overview

Part of [super-tools](../../README.md).

A general-purpose repository maintenance CLI with a plugin system.

`repo` gives you a single entry point for browsing documentation, checking
environment health, managing agent skills, running custom validations, and
extending your workflow with plugins, in any codebase.

## Quick start

`repo` ships as a [super-tools](../../README.md) tool: the `bin/repo` launcher
builds a release binary on first run and puts `repo` on your `PATH`. Run it from
inside any repository you want to manage:

<!-- readme-example: skip: bin/repo compiles the Rust crate on first use; the CLI is tested by the cargo suites in tools/repo/tests -->
```bash
repo --help
repo docs
repo health
```

To build the binary directly (e.g. to use it outside super-tools):

<!-- readme-example: skip: a release build of the Rust crate; the CLI is tested by the cargo suites in tools/repo/tests -->
```bash
cargo build --release --manifest-path tools/repo/Cargo.toml
./tools/repo/target/release/repo --help
```

## Commands

See [docs/cli-reference.md](docs/cli-reference.md) for every option and the
exit status table.

### `repo`

With no arguments, shows a repository overview: the repository name (from
`[repo] name` in `.repo/config.toml`, else the directory name), the document
inventory, and the plugin count. It creates `.repo/storage/` if missing.

```text
formal-schema

docs overview

  plans          2 doc(s)  2 complete  .repo/storage/
  designs        1 doc(s)  1 proposal  _docs/
  adrs           0 doc(s)  (empty)  _docs/
  references     2 doc(s)  1 draft, 1 —  _docs/

  Run repo docs <plans|designs|adrs|refs> for details.

  plugins 5 built-in, 0 external
  config  .repo/config.toml
```

### `repo init`

Initialize a repository with every built-in default in one step: runs
`repo health init`, `repo skills init`, and `repo prompt init`, then writes
`CLAUDE.md` and `DISCLAIMER.md` at the repository root if they are missing.
Existing files are never overwritten.

<!-- readme-example: skip: repo init writes .repo/ into the checkout -->
```bash
repo init
repo init --json                  # One aggregate object with per-step results
```

### `repo docs`

Browse plans stored in `.repo/storage/` and the documents under `_docs/`.

<!-- readme-example: skip: bin/repo compiles the Rust crate on first use; the CLI is tested by the cargo suites in tools/repo/tests -->
```bash
repo docs                         # Summary of all document kinds
repo docs plans                   # List plans (with phase progress tracking)
repo docs designs                 # List architecture/design documents
repo docs adrs                    # List ADRs
repo docs references              # List reference documents (alias: refs)
repo docs plans --status draft    # Filter by status
repo docs plans --sort date       # Sort by date, status, title, or progress
repo docs plans --limit 5         # Limit results
repo docs plans --details all     # Expand phase details (none, incomplete, all)
repo docs plans --interactive     # Choose a document interactively
repo docs plans myplan            # Show details for a specific plan by query
```

Plans are read recursively from `.repo/storage/` (`*.md` and `*.json`);
designs, ADRs, and references from `_docs/<kind>/*.md`. Markdown documents
carry YAML frontmatter:

```yaml
---
title: "My Plan"
version: "0.1.0"
status: "proposal"
date: "2026-03-18"
---
```

Plans with `## Phase N` headings and `- [x]`/`- [ ]` checkboxes get
automatic progress tracking.

### `repo health`

Check the development environment against `.repo/health.toml`.

<!-- readme-example: skip: repo health fix runs fix commands and --check-updates talks to the network -->
```bash
repo health                   # Validate tools, versions, config, custom checks
repo health --verbose         # Also show tools that are not installed
repo health --check-updates   # Query registries for newer versions
repo health init              # Create a blank .repo/health.toml template
repo health export            # Snapshot current environment into .repo/health.toml
repo health fix               # Auto-fix failed checks that have a fix_cmd
```

**What it checks:**

- **Tools** — git, rustc, cargo, clippy, rustfmt, node, npm, pnpm, bun,
  skills, python, pip, uv, docker, make, cmake, go, java, zsh, bash
- **Version constraints** — `min_version` (numeric semver comparison) and
  `exact_version` from config
- **Repository** — git branch, `.repo/config.toml`, `.repo/health.toml`,
  `_docs/` structure, Python virtualenv, Rust toolchain
- **Environment** — runtime cage detection (host, docker, podman, lxc, wsl,
  kubernetes), privilege escalation (sudo/doas/pkexec), available shells
- **Custom checks** — arbitrary shell commands as assertions
- **Update detection** — with `-u`, queries npm registry, `rustup check`,
  etc. for newer versions

When `.repo/health.toml` exists, validates against it. Without it,
performs a best-effort scan.

### `repo skills`

Manage required agent skills (the [skills](https://www.npmjs.com/package/skills)
ecosystem).

<!-- readme-example: skip: repo skills install and deploy write outside the checkout and talk to the network -->
```bash
repo skills                   # Check installed vs. declared in .repo/skills.toml
repo skills init              # Create .repo/skills.toml + copy built-in skills, references, schemas
repo skills export            # Snapshot installed skills into .repo/skills.toml
repo skills sync              # Merge installed skills into config (keeps your edits)
repo skills install           # Install missing skills via npx skills add
repo skills fix               # Remove unfixable entries from .repo/skills.toml
repo skills deploy            # Deploy built-in skills to ~/.agents/skills/
repo skills deploy --force    # Overwrite already-installed skills
```

**`init` copies built-in assets** into `.repo/`:

| Directory | Contents |
|-----------|----------|
| `.repo/skills/` | Built-in skill definitions (48 skills: tsdoc-voice, mental-model, adv-planning, purpose-md, testing-standards, incremental-validation, review-plan, prompt-builder, behavioral-layer, doc-hygiene, cli-ux-patterns, anti-slop, doc-patch, conceptual-codebase-analysis, codebase-requirements, response-dispatch, drift-risk-map, arch-decision-analysis, agent-task-coordination, advanced-dataviz, bsl, cfs-mapper, code-patch, concept-cartographer, eng-drawing-extractor, engineering-svg, eng-schematic-renderer, experiment-lab, feedback-processor, formal-completeness-checker, gdrive-storage, iandeadv-dataviz, idea-lifecycle, logo-to-svg, multi-agent-deliberation, naming-conventions, pals-assessment, print-ready, problem-space-exploration, product-briefing, redaction-reconciliation, research-kb, schema-designer, solution-generalizability, solution-space-convergence, step-change-contributor, technical-howto, visual-explainer) |
| `.repo/references/` | Reference documents (8: tsdoc-spec, mental-model-schema, plan-schema-fields, schema-reference, trait-spec, detection-patterns, report-template, sync-checks) |
| `.repo/schemas/` | Formal schemas (2: plan-schema.ts, prompt-schema.ts) |

Existing files are never overwritten — run `init` again safely after updates.

**`sync` vs `export`:**

- `export` overwrites `.repo/skills.toml` with what's on disk (fresh start)
- `sync` merges — preserves your `source`, `agents`, `scope` edits, adds
  newly installed skills, removes skills no longer on disk

### `repo prompt`

List, print, and materialize reusable prompt snippets. Seven built-in prompts
are embedded at compile time; files in `.repo/prompts/` override built-ins of
the same name.

<!-- readme-example: skip: repo prompt init writes .repo/prompts/ into the checkout -->
```bash
repo prompt                   # List available prompts (same as: repo prompt list)
repo prompt --tag review      # List prompts with a tag
repo prompt format-plan       # Print a prompt to stdout
repo prompt init              # Write the built-in prompts into .repo/prompts/
```

### `repo ulid`

Generate ULIDs.

<!-- readme-example: skip: bin/repo compiles the Rust crate on first use; the CLI is tested by the cargo suites in tools/repo/tests -->
```bash
repo ulid                     # One ULID
repo ulid -n 3                # Three ULIDs
repo ulid --json
```

### `repo plugins`

List all discovered plugins (built-in and external).

<!-- readme-example: skip: bin/repo compiles the Rust crate on first use; the CLI is tested by the cargo suites in tools/repo/tests -->
```bash
repo plugins                  # or: repo plugins list
repo plugins info docs        # Show details about a specific plugin
repo plugins --json           # Machine-readable plugin listing
```

### `repo completions`

Generate a shell completion script for `bash`, `zsh`, `fish`, `elvish`, or
`powershell`.

<!-- readme-example: skip: bin/repo compiles the Rust crate on first use; the CLI is tested by the cargo suites in tools/repo/tests -->
```bash
repo completions zsh          # print a zsh completion script to stdout
repo completions bash > repo.bash
```

## Directory structure

```text
<repo-root>/
  .repo/
    config.toml               # Repo configuration
    health.toml               # Tool versions, constraints, custom checks
    skills.toml               # Required agent skills
    skills/                   # Built-in skill definitions and their examples/ (from repo skills init)
    references/               # Reference documents (from repo skills init)
    schemas/                  # Formal schemas (from repo skills init)
    prompts/                  # Prompt snippets (from repo prompt init)
    storage/                  # Plans (created by repo and repo init)
    plugins/                  # External plugins (create manually)
      my-check/
        plugin.toml
        my-check
  _docs/
    designs/                  # Architecture and design documents
    adrs/                     # Architecture Decision Records
    references/               # Specs, reviews, comparisons
```

## Configuration

### `.repo/config.toml`

```toml
[repo]
name = "my-project"

[plugins]
extra_paths = []
disabled = []
```

`[repo] name` sets the name shown by the overview. `[plugins]` is described
under [Discovery sources](#discovery-sources). The loader also accepts
`[hooks]` (`enabled`, `timeout`, `skip_in_ci`) and `[check]` (`fail_on`)
tables, but no command acts on them yet.

### `.repo/health.toml`

```toml
[environment]
privilege = "sudo"                # "auto", "sudo", "doas", "pkexec", "none"
allowed_runtimes = ["host"]       # "host", "docker", "podman", "lxc", "wsl", "kubernetes"
required_shell = "zsh"

[tools.node]
required = true
min_version = "18.0.0"
url = "https://nodejs.org/en/download"
install = "curl -fsSL https://fnm.vercel.app/install | bash && fnm install --lts"
latest_cmd = "npm"
latest_args = ["view", "node", "version"]

[tools.skills]
required = true
min_version = "1.4.0"
command = "npx"
version_args = ["skills", "--version"]
url = "https://www.npmjs.com/package/skills"
install = "npm install -g skills"

[checks.claude-md]
command = "test -f CLAUDE.md"
description = "CLAUDE.md exists at repo root"
severity = "error"
hint = "Create a CLAUDE.md with project instructions for Claude Code"
```

Run `repo health init` for a fully commented template, or `repo health export`
to snapshot your current environment.

### `.repo/skills.toml`

```toml
[[skills]]
name = "executing-plans"
source = "https://github.com/obra/superpowers"
skill = "executing-plans"
agents = []                       # empty = all detected agents
scope = "project"                 # "project" or "global"
description = "Structured plan execution"
```

Run `repo skills init` for a template, `repo skills sync` to auto-populate
from installed skills.

## Default templates

Templates and built-in assets for `repo init`, `health init`, `skills init`,
`skills deploy`, and `prompt init` live in [defaults/](defaults/) and are
embedded at compile time (`include_str!`, and `include_bytes!` for `.skill`
bundles). Edit those files to change what gets generated.

```text
defaults/
  docs/                       # CLAUDE.md and DISCLAIMER.md written by repo init
  health.toml                 # Health check template
  skills.toml                 # Skills config template
  prompts/                    # Built-in prompt snippets
  skills/                     # Built-in skills: Markdown files and .skill ZIP bundles
  references/                 # Built-in reference documents
  schemas/                    # Built-in formal schemas
  examples/ scripts/ templates/  # Files bundled with skills by repo skills deploy
```

## Writing a plugin

Create a directory under `.repo/plugins/<name>/` with a `plugin.toml` manifest:

```toml
[plugin]
name = "my-check"
version = "0.1.0"
description = "Validates something useful"
provides = ["command", "validation"]
# Executable to run for `repo my-check ...`, relative to the plugin directory.
# Defaults (by convention) to an executable named after the plugin.
command_path = "my-check"
```

`name`, `version`, `description`, and `provides` (`command`, `validation`,
`hook`) are shown by `repo plugins`. The manifest loader also accepts optional
`[command]`, `[validation]`, and `[hooks]` tables, but nothing acts on them yet:
the plugin's executable is the only part that runs.

Then drop an executable next to the manifest:

<!-- readme-example: skip: runs a plugin that the reader writes first -->
```bash
.repo/plugins/my-check/my-check   # chmod +x
```

Running `repo my-check foo bar` executes that program with `foo bar`, inherits
stdin/stdout/stderr, exposes the repository root as `$REPO_ROOT`, and exits with
the program's own exit code.

### Discovery sources

Plugins are discovered from, in priority order (a built-in always wins; the
first source to claim a name wins thereafter):

1. `.repo/plugins/<name>/` — a `plugin.toml` (optionally with `command_path`) or
   a same-named executable in the directory.
2. Directories listed in `[plugins] extra_paths` in `.repo/config.toml`.
3. `repo-<name>` executables on `$REPO_PLUGIN_PATH`, then on `$PATH`
   (git-style).

Disable any discovered plugin by name:

```toml
# .repo/config.toml
[plugins]
extra_paths = ["vendor/repo-plugins"]
disabled = ["my-check"]
```
