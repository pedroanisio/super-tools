---
disclaimer:
  notice: >-
    No information within this document should be taken for granted.
    Any statement or premise not backed by a real logical definition
    or verifiable reference may be invalid, erroneous, or a hallucination.
  generated_by: "Claude Opus 4.6 via Claude Code"
  date: "2026-03-31"
---

# AGENTS.md — repo CLI Reference for AI Agents

This document enables any AI agent (Claude Code, Codex, Copilot, or custom)
to discover, bootstrap, and operate the `repo` CLI in any repository.

**Priority:** Read this file before running any `repo` command. It is the
canonical reference for programmatic CLI usage.

---

## 1. What `repo` Is

`repo` is a Rust CLI that standardizes repository maintenance metadata and
workflows. It operates on the current working directory — no server, no
cloud, no accounts. One binary manages any number of repositories.

**Binary name:** `repo`
**Global flags (available on every command):**

| Flag | Effect |
|------|--------|
| `--json` | Emit machine-readable JSON instead of human-readable output |
| `--plain` | Disable ANSI styling (useful when capturing output) |
| `-h, --help` | Print help |
| `-V, --version` | Print version |

**Always use `--json` when parsing output programmatically.**

---

## 2. Bootstrap a New Repository

Run these commands in order inside the target repository:

```bash
# 1. Write every built-in default: health.toml, skills.toml, skills,
#    references, schemas, prompts, CLAUDE.md, and DISCLAIMER.md
repo init

# 2. Deploy skills to agent directories (~/.agents/skills/)
repo skills deploy

# 3. Verify everything
repo --json
```

`repo init` runs `repo health init`, `repo skills init`, and `repo prompt init`
in that order, then writes `CLAUDE.md` and `DISCLAIMER.md` at the repository
root if they are missing. It never overwrites an existing file. Run the three
sub-steps individually to initialize only part of `.repo/`.

This creates:

```
CLAUDE.md               # Agent guidelines (written if missing)
DISCLAIMER.md           # Epistemic commitments (written if missing)
.repo/
  health.toml           # Tool versions and custom checks
  skills.toml           # Declared agent skills
  skills/               # Built-in skill definitions (49 entries: 48 skills + examples/)
  references/           # Reference documents (8 files)
  schemas/              # Formal schemas (2 files)
  prompts/              # Reusable prompt snippets (7 prompts)
  storage/              # Plans (created by repo and repo init)
```

`.repo/config.toml` and `.repo/plugins/` are optional and never created by the
CLI; write them by hand when you need repository settings or local plugins.

---

## 3. Command Reference

### 3.1 `repo` (no arguments) — Repository Overview

Shows a summary of the repository state: docs counts, plugin counts, config status.

```bash
repo              # human-readable
repo --json       # machine-readable
```

**JSON output shape:**
```json
{
  "name": "project-name",
  "builtin_plugins": 5,
  "external_plugins": 0,
  "config_present": true
}
```

---

### 3.2 `repo docs` — Browse Documentation

Navigates documents in `_docs/` (designs, ADRs, references) and `.repo/storage/` (plans).

```bash
repo docs                                  # Overview of all doc kinds
repo docs plans                            # List plans with progress tracking
repo docs plans --json                     # Machine-readable plan listing
repo docs plans <query>                    # Show details for a specific plan
repo docs designs                          # List design documents
repo docs designs --status accepted        # Filter by status
repo docs adrs                             # List Architecture Decision Records
repo docs references                       # List reference documents (alias: refs)
```

**Subcommands:** `plans`, `designs`, `adrs`, `references` (alias: `refs`)

**Flags on listing subcommands:**

| Flag | Effect |
|------|--------|
| `<query>` | Filter by filename, stem, or title prefix |
| `--status <STATUS>` | Filter by frontmatter status |
| `--sort <date\|status\|title\|progress>` | Sort results |
| `--limit <N>` | Limit number of results |
| `--details <none\|incomplete\|all>` | Expand phase details |
| `--interactive` | Interactively choose a document |
| `--json` | Emit JSON |

**Document format:** Markdown files with YAML frontmatter:
```yaml
---
title: "My Document"
version: "0.1.0"
status: "proposal"     # draft | proposal | accepted | active | deprecated
date: "2026-03-18"
---
```

Plans with `## Phase N` headings and `- [x]`/`- [ ]` checkboxes get
automatic progress tracking.

---

### 3.3 `repo health` — Environment & Repository Health

Validates tools, versions, configuration, and custom checks against `.repo/health.toml`.

```bash
repo health                    # Run all checks
repo health --verbose          # Also show tools not present
repo health --check-updates    # Query registries for newer versions
repo health --json             # Machine-readable health report
repo health init               # Create blank .repo/health.toml template
repo health export             # Snapshot current environment into .repo/health.toml
repo health fix                # Auto-fix failed checks that have a fix_cmd
```

**Flags:**

| Flag | Effect |
|------|--------|
| `-v, --verbose` | Show optional tools that are not installed |
| `-u, --check-updates` | Query npm/rustup/etc. for newer versions |
| `--json` | Emit JSON report |

**What it checks:**
- **Tools:** git, rustc, cargo, clippy, rustfmt, node, npm, pnpm, bun, skills, python, pip, uv, docker, make, cmake, go, java, zsh, bash
- **Version constraints:** `min_version` and `exact_version` from config
- **Repository state:** git branch, `.repo/config.toml`, `_docs/` structure, Python virtualenv, Rust toolchain
- **Environment:** runtime cage (host/docker/podman/lxc/wsl/kubernetes), privilege escalation, shells
- **Custom checks:** arbitrary shell commands as assertions (defined in `.repo/health.toml`)

**`.repo/health.toml` structure:**
```toml
[environment]
privilege = "auto"           # "auto", "sudo", "doas", "pkexec", "none"
allowed_runtimes = []        # "host", "docker", "podman", "lxc", "wsl", "kubernetes"
# required_shell = "zsh"

[tools.node]
required = true
min_version = "18.0.0"
url = "https://nodejs.org/en/download"
install = "curl -fsSL https://fnm.vercel.app/install | bash && fnm install --lts"

[checks.claude-md]
command = "test -f CLAUDE.md"
description = "CLAUDE.md exists at repo root"
severity = "error"           # "error" = fail check, "warning" = note
hint = "Create a CLAUDE.md with project instructions"
```

---

### 3.4 `repo skills` — Agent Skill Management

Manages the skills AI agents need to operate on this repository.

```bash
repo skills                    # Check installed vs. declared
repo skills --json             # Machine-readable check
repo skills init               # Create .repo/skills.toml + copy built-in assets
repo skills export             # Snapshot installed skills into .repo/skills.toml
repo skills sync               # Merge installed skills into config (preserves edits)
repo skills sync --json        # Machine-readable sync report
repo skills install            # Install missing skills via `npx skills add`
repo skills install --json     # Machine-readable install report
repo skills fix                # Remove unfixable entries from config
repo skills deploy             # Deploy skills to ~/.agents/skills/
repo skills deploy --force     # Overwrite existing skill files
```

**Subcommands:**

| Command | Effect |
|---------|--------|
| (none) | Check installed vs. declared |
| `init` | Create `.repo/skills.toml` + copy built-in assets to `.repo/` |
| `export` | Overwrite config with what is on disk (fresh start) |
| `sync` | Merge — preserves source/agents/scope edits, adds new, removes missing |
| `install` | Install missing skills via `npx skills add` |
| `fix` | Remove entries with no source or unresolvable |
| `deploy` | Copy built-in skills to `~/.agents/skills/` and symlink for all detected agents |

**`deploy` flag:** `--force` / `-f` — overwrite already-installed skills

**48 built-in skills:**

| Skill | Description |
|-------|-------------|
| tsdoc-voice | Enforce TSDoc voice guide |
| mental-model | Build structured mental models before planning |
| adv-planning | Generate formal PlanSchema JSON execution plans |
| purpose-md | Create/review PURPOSE.md files |
| testing-standards | Enforce testing coverage, TDD, and quality standards |
| incremental-validation | Continuous validation after every change |
| review-plan | Inspect, approve, or improve PlanSchema JSON plans |
| prompt-builder | Design valid PromptDocument artifacts |
| behavioral-layer | Define behavioral traits for agent reasoning |
| doc-hygiene | Discover, classify, and manage documentation |
| cli-ux-patterns | CLI UX patterns in Rust with clap |
| anti-slop | Review prose for low-substance writing using a two-tier diagnostic |
| doc-patch | Surgical patch-based editing for Markdown documents |
| conceptual-codebase-analysis | Perform deep conceptual analysis of codebases and infer design intent |
| codebase-requirements | Generate comprehensive REQUIREMENTS.md |
| response-dispatch | Route tasks to execution, artefact, or text paths |
| drift-risk-map | Audit codebase for silent drift-risk couplings |
| arch-decision-analysis | Analyze architecture decisions with structured frameworks |
| agent-task-coordination | Coordinate multi-agent edits with task locks on shared repositories |
| advanced-dataviz | Build interactive data exploration with drill-down and cross-filtering |
| bsl | Read, write, validate, and translate Behavior Spec Language specifications |
| cfs-mapper | Map content into Claim Formalization Schema (CFS) instances |
| code-patch | Apply structured JSON patch envelopes to source files (Py/JS/TS/Rust/HTML/CSS) |
| concept-cartographer | Classify concepts across decomposition, maturity, and strategic dimensions |
| eng-drawing-extractor | Extract engineering drawing data into EDIS JSON from docs and images |
| engineering-svg | Produce standards-aware 2D engineering schematics as SVG |
| eng-schematic-renderer | Render EDIS JSON into dimensioned engineering schematics |
| experiment-lab | Run iterative hypothesis-test-learn AI experiments with vision validation |
| feedback-processor | Evaluate feedback as claims before acting — prevents sycophantic compliance |
| formal-completeness-checker | Formalize propositions into logic and verify computable-case coverage |
| gdrive-storage | Route AI-generated files, memory, and session data to Google Drive |
| iandeadv-dataviz | Interactive data exploration with drill-down and correlation discovery |
| idea-lifecycle | Portfolio lifecycle management for a patchable idea/concept knowledge graph |
| logo-to-svg | Vectorize raster logos to SVG via computer vision and bitmap tracing |
| multi-agent-deliberation | Four-agent decomposition, strategy, critique, synthesis deliberation loop |
| naming-conventions | Design sound naming conventions across software, data, and abstract systems |
| pals-assessment | Audit artifacts for LLM output verification defects using PALS's Law |
| print-ready | Add print-optimized CSS and a print button to HTML or React artifacts |
| problem-space-exploration | Transform solution-centric briefs into rigorous problem-centric analyses |
| product-briefing | Synthesize stakeholder-ready product briefings from technical and market docs |
| redaction-reconciliation | Reconcile structural and content decay across multi-round document revisions |
| research-kb | Build source-grounded knowledge bases before solving or building |
| schema-designer | Design standards-compliant schemas for any domain |
| solution-generalizability | Assess whether a solution generalizes across a problem class or is ad-hoc |
| solution-space-convergence | Converge problem-space analyses into justified solution specifications |
| step-change-contributor | Produce a single high-leverage contribution via cross-domain synthesis |
| technical-howto | Write, review, or improve goal-oriented technical how-to guides |
| visual-explainer | Transform documents into production-ready animation scripts |

**`.repo/skills.toml` structure:**
```toml
[[skills]]
name = "executing-plans"
source = "https://github.com/obra/superpowers"
skill = "executing-plans"
agents = []                    # empty = all detected agents
scope = "project"              # "project" or "global"
description = "Structured plan execution"
```

---

### 3.5 `repo prompt` — Prompt Snippets

Reusable prompt templates for AI-assisted workflows.

```bash
repo prompt                          # List prompts (human-readable)
repo prompt --json                   # Machine-readable listing
repo prompt list                     # List all available prompts
repo prompt list --tag review        # Filter by tag
repo prompt list --tag review --json # Filtered listing as JSON
repo prompt <name>                   # Print prompt body to stdout
repo prompt format-plan              # Example: print the format-plan prompt
repo prompt init                     # Write built-in defaults to .repo/prompts/
```

**Flags:**

| Flag | Effect |
|------|--------|
| `--tag <TAG>` | Filter prompts by tag |
| `--json` | Emit JSON |

**7 built-in prompts:**

| Name | Tags | Purpose |
|------|------|---------|
| assess-corpus | review, assess, corpus | Formal document assessment against reference corpus |
| audit-repo | audit, inspect, codebase | Codebase comparative analysis and inspection |
| feedback-processor | feedback, review, process | Evaluate feedback as claims before acting |
| format-plan | plan, format, refactor, markdown | Format into phased markdown plans with progress |
| review-cycle | review, verify, reference | Formal verification against a reference corpus |
| review-internal | review, verify, coherence | Verify internal document coherence |
| validate-plan | plan, validate, review, compliance | Validate plan completeness and compliance |

**Usage pattern for agents:** Retrieve a prompt and use it as system context:
```bash
PROMPT=$(repo prompt format-plan --plain)
# Use $PROMPT as instructions for the current task
```

---

### 3.6 `repo ulid` — Generate ULIDs

```bash
repo ulid               # Generate 1 ULID
repo ulid -n 5          # Generate 5 ULIDs
repo ulid --json        # Machine-readable output
```

**Flag:** `-n, --count <N>` — number of ULIDs (default: 1)

---

### 3.7 `repo plugins` — Plugin Discovery

```bash
repo plugins             # List all discovered plugins
repo plugins list        # Same as above
repo plugins info <name> # Show details about a specific plugin
repo plugins --json      # Machine-readable listing
```

**5 built-in plugins:** docs, health, skills, prompt, ulid

`plugins` and `completions` are top-level CLI commands but not registered plugins.

External plugins are discovered from, in priority order: `.repo/plugins/<name>/`
(a `plugin.toml`, optionally with `command_path`, or a same-named executable),
directories in `[plugins] extra_paths` in `.repo/config.toml`, and `repo-<name>`
executables on `$REPO_PLUGIN_PATH`, then on `$PATH`. The first source to provide
a name wins, built-ins cannot be shadowed, and names in `[plugins] disabled` are
skipped. `repo <name> [args...]` runs the plugin's executable with `$REPO_ROOT`
set to the repository root and exits with the plugin's exit code.

---

### 3.8 `repo completions` — Shell Completions

```bash
repo completions bash
repo completions zsh
repo completions fish
repo completions powershell
repo completions elvish
```

Outputs completion script to stdout. Redirect to the appropriate file for your shell.

---

## 4. Agent Workflows

### 4.1 First-Time Setup (run once per repository)

```bash
repo init
repo skills deploy
```

### 4.2 Environment Validation (run at start of each session)

```bash
repo health --json
```

Parse the JSON output. If any check has `"status": "fail"`, resolve before proceeding.

### 4.3 Skill Synchronization (after installing or removing skills)

```bash
repo skills sync --json
```

### 4.4 Find a Prompt for the Current Task

```bash
repo prompt list --json
```

Then retrieve the relevant prompt body:
```bash
repo prompt <name> --plain
```

### 4.5 Browse Project Documentation

```bash
# Get structured overview
repo docs --json

# Find a specific plan
repo docs plans <query> --json

# List accepted designs
repo docs designs --status accepted --json
```

### 4.6 Generate IDs for New Documents

```bash
repo ulid
```

Use the output as a filename prefix for new plans, ADRs, or references.

---

## 5. JSON Output Patterns

Every command that supports `--json` emits valid JSON to stdout. Errors go to
stderr. Exit code 0 means success; non-zero means failure.

**Agent rule:** Always use `--json --plain` when parsing output. `--plain`
prevents ANSI escape codes from contaminating the output.

---

## 6. Bundled Assets (deployed by `repo skills init`)

### Skills (48)
Copied to `.repo/skills/` — agent capability definitions: 10 as single
Markdown files, 38 extracted from `.skill` bundles into `.repo/skills/<name>/`.
The examples a single-file skill points at (`examples/<file>`) are written to
`.repo/skills/examples/`, beside it.

### References (8)
Copied to `.repo/references/` — spec documents for schemas and patterns.

| Reference | Topic |
|-----------|-------|
| tsdoc-spec | TSDoc specification |
| mental-model-schema | Mental model JSON structure |
| plan-schema-fields | PlanSchema v0.3.0 field reference |
| schema-reference | Prompt schema field constraints |
| trait-spec | Behavioral trait specification |
| detection-patterns | Documentation discovery heuristics |
| report-template | Doc-hygiene report output structure |
| sync-checks | Doc validation checks |

### Schemas (2)
Copied to `.repo/schemas/` — formal TypeScript schema definitions.

| Schema | Defines |
|--------|---------|
| plan-schema.ts | PlanSchema v0.3.0 |
| prompt-schema.ts | PromptDocument v0.3.0 |

### Prompts (7)
Copied to `.repo/prompts/` — reusable prompt snippets (see section 3.5).

---

## 7. Exit Codes

| Code | Meaning |
|------|---------|
| 0 | Success, including `--help` and `--version` |
| 1 | Command failure: failed checks or validation, an unknown command with no matching external plugin, or an external plugin with no executable |
| 2 | CLI usage error: arguments rejected by the parser |
| 127 | An external plugin's executable could not be started |
| other | `repo <name>` returns the external plugin's own exit code |

---

## 8. Detecting `repo` Availability

Before running any command, verify the binary is available:

```bash
command -v repo >/dev/null 2>&1 && repo --version
```

Inside super-tools it is on `PATH` via `bin/repo` (built on first use). To build
the binary directly:

```bash
cargo build --release --manifest-path tools/repo/Cargo.toml
```
