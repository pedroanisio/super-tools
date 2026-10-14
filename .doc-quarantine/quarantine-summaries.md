---
generated_by: "Claude Opus 5.5 (claude-opus-5-5) via Claude Code, doc-hygiene skill"
date: "2026-10-14"
---

# Quarantine Summaries

These documents were moved out of the live tree because they describe nothing in this
repository (orphaned) or describe a design that the built code superseded (deprecated).
Each one keeps its original path under `.doc-quarantine/<reason>/`.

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

## `docs/govern-design.md` (DEPRECATED)

This is the pre-build design proposal for govern, written on 2026-10-11 and
marked superseded in its own header. It proposed a conversation-first wrapper that
drives Codex and Claude through gated steps, with a JSON state file and a
versioned prompt set. The built tool kept the gated steps and the ledger, but
changed the command set and the state layout and dropped context packs and Codex
resume. It is superseded by the operating manual `tools/govern/SKILL.md` and the
`bin/govern` manpage. Its one inbound link, from `docs/govern-features.md`, now
points at those.

It is quarantined at `deprecated/docs/govern-design.md`.
