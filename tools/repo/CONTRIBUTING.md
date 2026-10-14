# Contributing

## Scope

This guide covers contributions to the `repo` CLI in this repository. It is aimed at Rust developers extending the CLI, its built-in commands, or its embedded default assets.

## Before You Change Code

1. Read the project overview in [`README.md`](./README.md).
2. Review the implementation layout in [`docs/architecture.md`](./docs/architecture.md).

## Local Workflow

Commands below run from the super-tools repository root.

### Build

```bash
cargo build --manifest-path tools/repo/Cargo.toml
```

### Run the CLI

```bash
cargo run --manifest-path tools/repo/Cargo.toml -- --help
```

### Run a focused command

```bash
cargo run --manifest-path tools/repo/Cargo.toml -- docs
cargo run --manifest-path tools/repo/Cargo.toml -- health
cargo run --manifest-path tools/repo/Cargo.toml -- skills
```

### Quality gates

The crate is checked by the super-tools root `Makefile`; there are no
crate-specific git hooks or scripts.

```bash
make check    # conform + lint + test, for every tool including this crate
make lint     # includes cargo clippy --all-targets for tools/repo
make test     # includes cargo test for tools/repo
```

Clippy runs with the crate's own lint table in `Cargo.toml` (`clippy::all`
denied, `clippy::pedantic` warned).

### Coverage

No coverage gate is configured for this crate: no coverage tool runs in
`make check`, and nothing enforces a threshold. The super-tools `CLAUDE.md`
sets branch coverage floors of 80% for libraries and 60% for CLIs; meeting
them for `tools/repo` is currently a manual check with a coverage tool such
as [cargo-llvm-cov](https://github.com/taiki-e/cargo-llvm-cov).

## Contribution Expectations

### Code

- Keep command behavior explicit and unsurprising.
- Prefer small parsing helpers over deeply nested command handlers.
- Avoid introducing panics on user-controlled inputs.
- Preserve existing plain-text CLI output style unless there is a strong reason to change it.

### Documentation

- Update user-facing docs when adding or changing commands.
- Keep examples runnable against the current CLI surface.
- Put long-form explanation or reference content in `docs/` rather than crowding the root README.

### Embedded Defaults

Defaults under `tools/repo/defaults/` are part of the product surface.

When changing them:

- keep generated output stable and intentional
- avoid overwriting user-managed files by default
- verify that any `include_str!` path still resolves correctly

## Suggested Change Process

1. Identify the command or module you are changing.
2. Update the implementation.
3. Build the crate with `cargo build` or `cargo check`.
4. Run the relevant command help and at least one realistic command path.
5. Ensure the quality gates pass:

```bash
cargo clippy --manifest-path tools/repo/Cargo.toml --all-targets
cargo test --manifest-path tools/repo/Cargo.toml
make check
```

6. Update documentation and examples in the same change. The test suite
   checks `docs/cli-reference.md` against the clap command tree, the README's
   command sections and config examples against the code, every stated asset
   count against the embedded registries, and every relative doc link.

## Areas That Need Extra Care

- `tools/repo/src/plugin/builtin/docs.rs`
- `tools/repo/src/plugin/builtin/health.rs`
- `tools/repo/src/plugin/builtin/skills.rs`

These files currently combine CLI parsing, filesystem access, rendering, and business logic. Changes there should stay disciplined to avoid making them harder to split later.

## Testing Status

The crate has unit tests (in `src/`) and integration tests (in `tests/`), most of which run the built binary. No coverage threshold is enforced (see [Coverage](#coverage)).

Manual command-path validation is still expected for CLI changes because passing unit tests do not fully cover user-facing command behavior.

When a change affects CLI output, filesystem interactions, or embedded defaults:

- run the affected command paths manually
- prefer incremental changes with clear behavior boundaries
- add or extend automated tests where practical

## Pull Request Checklist

- The crate builds successfully.
- Help text remains accurate.
- Examples in docs still match the code.
- New user-visible behavior is documented.
- New files and defaults use ASCII unless there is a strong reason not to.

## What To Document In PRs

Include:

- what changed
- why it changed
- how you validated it
- any known limitations or follow-up work
