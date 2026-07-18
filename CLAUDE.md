# CLAUDE.md — super-tools

## Scratch / POC code location — DO NOT code outside the repo

Never write code, POCs, experiments, or throwaway projects outside this
repository (e.g. under `/tmp`). Two reasons: `/tmp` is wiped on reboot (work is
lost), and out-of-repo code is invisible to the project. Put **all** scratch
code in a **git-ignored folder inside the repo** so it persists on disk but can
never land in a commit:

- **`scratchpad/`** (repo root) — git-ignored; use for POCs, benchmarks,
  throwaway cargo/python projects, rendered test assets.
- **`var/`** — git-ignored ephemeral home (`var/out|cache|tmp|log/<tool>/`, see
  `var/.gitignore`); tool outputs, caches, logs, temp.

Both are on persistent disk and are ignored even by `git add -A`. Use the repo's
`scratchpad/`, not `/tmp/...`, for anything you'd be sad to lose across a reboot.

## Repo conventions

The tool/layout conventions (bin/ launchers, MANPAGE blocks, `st-*` helpers,
`var/` + run-ids, `make check`) live in [README.md](README.md). Follow them for
anything that graduates from `scratchpad/` into a real tool.
