# Changelog

All notable changes to this project will be documented in this file.

The format is based on Keep a Changelog and this project is intended to follow Semantic Versioning.

## [Unreleased]

### Fixed

- `repo skills --help` hard-coded 19 skills and advertised a `--global` flag no
  subcommand accepts; it now derives the count from the bundle registry and
  lists only real flags
- README, AGENTS.md, CONTRIBUTING.md, `docs/cli-reference.md`,
  `docs/architecture.md`, `docs/quickstart.md`, and
  `docs/how-to-bootstrap-repo-metadata.md` corrected against the code: the
  `init` command, what `repo init` creates (never `.repo/config.toml` or
  `.repo/plugins/`), the plugin discovery order (`.repo/plugins/`,
  `[plugins] extra_paths`, `$REPO_PLUGIN_PATH`, `$PATH`), exit code 127, plans
  in `.repo/storage/`, and the embedded defaults
- the changelog test now requires a `## [<version>] - <date>` heading for the
  `Cargo.toml` version instead of a substring match, which `0.4.0-rc-5`
  satisfied for `0.4.0`

### Added

- drift tests that check the docs against the code: stated asset counts
  against the registries, the CLI reference against the clap tree, the README,
  AGENTS.md, quickstart, and bootstrap how-to commands against what they
  create, the exit-code tables, plugin discovery descriptions, and the
  architecture module list and embedded defaults against `src/`

### Removed

- the DOCSPACES commentary and manifest under `docs/open/`, which described a
  protocol from another repository and nothing in this one

## [0.4.0] - 2026-07-16

### Added

- external plugin dispatch: `repo <name> [args...]` runs an external plugin's
  executable (resolved from `plugin.toml` `command_path`, a same-named
  executable, or a `repo-<name>` on `$PATH`/`$REPO_PLUGIN_PATH`), forwarding
  args, exposing the repo root as `$REPO_ROOT`, and propagating its exit code
- external plugin discovery from `[plugins] extra_paths` and `repo-*` on
  `$PATH`/`$REPO_PLUGIN_PATH`; `[plugins] disabled` drops plugins by name
- `error.rs` / `RepoError` typed errors for built-in filesystem and fix
  operations, replacing information-losing `Result<(), ()>`

### Fixed

- `repo init --json` emitted mixed/multiple JSON documents; it now writes a
  single aggregate object (`ok`, `exit_code`, `repo_root`, `steps`)
- custom health check commands ran in the process working directory instead of
  the repository root, so `repo health` from a subdirectory checked the wrong
  place
- removed two fragile `expect`/`unwrap` panics in `health` report building

### Changed

- vendored into super-tools as `tools/repo/` (package renamed `therepo` → `repo`,
  version `0.4.0`); run via the `bin/repo` launcher. The standalone release
  pipeline (crates.io, `cargo-dist`, tagged GitHub releases) is retired.

## [0.4.0-rc-5] - 2026-04-24

### Added

- 29 new built-in ZIP skills imported from `aluminum-rabit`: `advanced-dataviz`, `bsl`, `cfs-mapper`, `code-patch`, `concept-cartographer`, `eng-drawing-extractor`, `engineering-svg`, `eng-schematic-renderer`, `experiment-lab`, `feedback-processor`, `formal-completeness-checker`, `gdrive-storage`, `iandeadv-dataviz`, `idea-lifecycle`, `logo-to-svg`, `multi-agent-deliberation`, `naming-conventions`, `pals-assessment`, `print-ready`, `problem-space-exploration`, `product-briefing`, `redaction-reconciliation`, `research-kb`, `schema-designer`, `solution-generalizability`, `solution-space-convergence`, `step-change-contributor`, `technical-howto`, `visual-explainer`
- `arch-decision-analysis.skill` and `agent-task-coordination.skill` as built-in ZIP skill bundles, including their embedded reference assets and helper scripts
- default `CLAUDE.md` guidance for PALS's LAW, making explicit that all LLM output must be treated as untrusted and verified
- a default `CLAUDE.md` skill-assertion gate that tells agents to check for matching skills before answering freeform

### Changed

- built-in skill count raised from 19 to 48
- `agent-task-coordination`, `arch-decision-analysis`, `cli-ux-patterns`, `doc-patch`, and `response-dispatch` ZIP bundles refreshed from `aluminum-rabit` (new archives use a `<name>/` prefix inside the ZIP; both layouts are handled by `find_skill_md_in_zip`)
- `AGENTS.md` skill table expanded with the 30 newly catalogued skills (the previous `agent-task-coordination` entry was also added to the table); crate README and bootstrap docs updated to the new `48 built-in skills` count
- default `CLAUDE.md` reading order now prioritizes `CLAUDE.md`, file metadata, tests, and code without routing agents through `AGENTS.md`

### Notes

- `behavioral-layer.skill` (ZIP) was copied into `defaults/skills/` but is **not** registered. It would collide at deploy time with the existing plain-text `01KM1Z6WK23PJQJ5PM9E9B07BC-behavioral-layer.md` bundle, which already ships references, examples, and a template. The ZIP remains on disk as a reference copy only.

## [0.4.0-rc-4] - 2026-04-01

### Added

- `anti-slop.skill`, `doc-patch.skill`, `conceptual-codebase-analysis.skill` — three new built-in ZIP skills
- built-in skill count raised to 17 (was 14)
- `completions` command now listed in root README and quickstart command inventories
- `audit-repo.md` copied into checked-in `.repo/prompts/` mirror
- 20 `asset_count_drift` regression tests that fail at compile time when documentation counts, JSON schemas, CLI flag lists, plugin counts, deprecated-item deadlines, or command inventories drift from the code

### Fixed

- `AGENTS.md` JSON output shape corrected from `{name, docs, plugins, config}` to `{name, builtin_plugins, external_plugins, config_present}`, matching the actual `OverviewJson` struct
- `AGENTS.md` bootstrap tree no longer claims `.repo/config.toml` is auto-created
- `AGENTS.md` plugin count corrected from 7 to 5 (`plugins` and `completions` are CLI commands, not registered plugins)
- `AGENTS.md` skill count corrected from 12 to 17, prompt count from 6 to 7; `response-dispatch`, `drift-risk-map`, `anti-slop`, `doc-patch`, and `conceptual-codebase-analysis` added to skill table; `audit-repo` added to prompt table
- `AGENTS.md` now documents `repo health fix` subcommand
- crate README skill list expanded from 12 to 17, references from 3 to 8, schemas from 1 to 2
- crate README now documents `skills fix`, `skills deploy`, `health fix`, `plugins info`, and `docs` listing flags (`--sort`, `--limit`, `--details`, `--interactive`, `<query>`)
- `docs/cli-reference.md` now documents all `docs` listing flags
- `docs/quickstart.md` and `docs/how-to-bootstrap-repo-metadata.md` skill count corrected to 17
- removed four deprecated type aliases and function aliases from `prompt-schema.ts` that were past their v0.4.0 removal deadline
- `defaults/skills.toml` template now documents that built-in skills are managed separately via `repo skills deploy`

## [0.4.0-rc-3] - 2026-04-01

### Added

- `drift-risk-map.skill` — new built-in ZIP skill for documentation drift risk analysis
- built-in skill count raised to 14 (was 13)

### Fixed

- ZIP skill extraction now handles subdirectory layouts (e.g. `<name>/SKILL.md`) via `find_skill_md_in_zip` helper, fixing deploy failures for `codebase-requirements` and `response-dispatch`
- `repo skills deploy` now succeeds with 0 failures; deploy tests updated from expecting partial failure to expecting full success
- removed dead `bundled_skill_name` function

## [0.4.0-rc-2] - 2026-04-01

### Added

- `response-dispatch.skill` — new built-in ZIP skill for response dispatch patterns
- `audit-repo.md` — new built-in prompt for codebase comparative analysis and inspection
- built-in skill count raised to 13 (was 12), prompt count to 7 (was 6)

## [0.4.0-rc-1] - 2026-04-01

### Added

- `repo health fix` subcommand that auto-fixes failed custom checks with a `fix_cmd` field
- `fix_cmd` field on custom health checks, supporting shell commands and `builtin:` handlers
- embedded CLAUDE.md and DISCLAIMER.md seed templates under `defaults/docs/`, copyable via `builtin:copy-doc`
- default health checks for CLAUDE.md, DISCLAIMER.md, and README disclaimer reference in the `health init` template
- `AGENTS.md` — complete `repo` CLI reference for AI agents, wired into `CLAUDE.md` reading order and `README.md` documentation map
- `PURPOSE.md` — project purpose document following the Golden Circle framework
- `repo skills init` now copies all 12 built-in skills (was 6), all 8 references (was 6), and both schemas (was 1)
- ZIP-packaged skill extraction in `repo skills init` for `cli-ux-patterns` and `codebase-requirements`
- 6 new `progress.rs` unit tests covering finish-with-state, drop cleanup, double-finish safety, and is_enabled

### Fixed

- coverage threshold default in `scripts/check-coverage.sh` changed from 75 to 91, matching the ADR policy
- ADR implementation notes now document the actual variable-based script instead of a hardcoded command
- skills count corrected from "10" to "12" in `quickstart.md`, `how-to-bootstrap-repo-metadata.md`, help text, and code comments
- crate README skills table expanded from 5 to all 12 built-in skills
- root README directory tree expanded to reflect actual repository layout
- `docs/architecture.md` now documents the `commands/` dispatch layer, `progress.rs`, `lib.rs`, and `defaults/examples/` and `defaults/scripts/`
- disclaimer references added to root README and crate README per project guidelines

## [0.3.0] - 2026-03-31

### Added

- richer `repo docs` browsing with document queries, sorting, limits, phase-detail modes, and interactive selection
- repo-local prompt templates for corpus assessment, feedback processing, plan formatting, and review workflows under `.repo/prompts/`
- `PURPOSE.md`, a doc hygiene audit report, and a quarantine helper script for repository documentation maintenance
- machine-readable JSON output for `repo completions`, `repo prompt init`, `repo health init`, `repo health export`, `repo ulid`, and `repo skills deploy`

### Changed

- built-in plugin discovery now reports `health` and `skills` consistently alongside the updated docs command surface
- architecture, release, and repository-bootstrap docs now describe the expanded `repo docs` filtering and sorting workflow
- root and crate READMEs now include disclaimer context, expanded repository layout details, and the full built-in skills inventory
- the default coverage gate is now 91% in `scripts/check-coverage.sh`, matching the ADR and contributor documentation

### Fixed

- regression coverage now protects global `--json`, targeted plan inspection, incomplete plan detail rendering, and `skills install` failure handling
- `--plain` now suppresses spinner output instead of only disabling ANSI color
- built-in command handlers now return consistent exit codes instead of terminating from deep library code paths
- `repo skills deploy` now exits non-zero on partial deployment failures and reports per-skill outcomes in JSON mode

## [0.2.0] - 2026-03-22

### Added

- clap-based command-line parsing with explicit subcommands and shared global flags
- JSON output support for `repo skills` and the top-level documentation overview
- progress spinner feedback for longer-running skill operations
- recommendation fields and follow-up guidance in `repo health` reports
- release automation, installer scripts, and starter `cargo-dist` configuration
- root-level project docs for quickstart, bootstrapping repository metadata, architecture, releasing, and contributing
- ADRs covering pre-commit quality gates and the test coverage threshold
- expanded automated coverage for CLI flows, health checks, docs output, prompt and ULID commands, and skills synchronization

### Changed

- plugin manifest handling and built-in asset packaging to support the current plugin discovery model
- repository documentation layout so project docs live at the root while crate-specific usage stays under `crates/repo-cli/`
- README and CLI reference guidance to clarify coverage expectations and the install-once, run-anywhere workflow for `repo`

### Fixed

- `repo skills install` now exits non-zero when required skills cannot be installed

## [0.1.0] - 2026-03-21

### Added

- initial Rust CLI implementation under `crates/repo-cli`
- built-in commands for `docs`, `health`, `skills`, `prompt`, `ulid`, and `plugins`
- embedded default assets for prompts, skills, schemas, references, and traits
- plugin discovery for built-in and repository-local plugins
