---
generated_by: "Claude Opus 5.5 (claude-opus-5-5) via Claude Code, doc-hygiene skill"
date: "2026-10-14"
---

# Quarantine Summaries

These documents were moved out of the live tree because they describe nothing in this
repository. Each one keeps its original path under `.doc-quarantine/<reason>/`.

## `tools/repo/docs/open/DOCSPACES.md` (ORPHANED)

This is repo-specific commentary on DOCSPACES, a doc-versioning protocol in which a
family of documents shares one version number. It was written for the
neutrons-repo-soul repository. It covers adding docs to a docspace, opting out
with an independent version, bumping versions, binding docspaces to each other,
frontmatter disclaimer rules, and a validator wired into pre-commit. It arrived
in super-tools when repo-cli was vendored as `tools/repo` (commit 689e9fc). It
relies on the protocol specification (`protocol/docspaces/`), the validator and
`scripts/doc_docspace_check.py`, none of which were brought over, so it
describes nothing in this repository. Nothing supersedes it here.

It is quarantined at `orphaned/tools/repo/docs/open/DOCSPACES.md`.

## `tools/repo/docs/open/DOCSPACES.toml` (ORPHANED)

This is the companion manifest from neutrons-repo-soul. It declares DOCSPACES protocol
1.0 and a single docspace, the protocol specification itself, at version 1.0.0.
That docspace's members live in a `protocol/docspaces/` directory that does not exist
here. No code in super-tools reads it. Nothing supersedes it.

It is quarantined at `orphaned/tools/repo/docs/open/DOCSPACES.toml`.
