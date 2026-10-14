---
disclaimer:
  notice: >-
    No information within this document should be taken for granted.
    Any statement or premise not backed by a real logical definition
    or verifiable reference may be invalid, erroneous, or a hallucination.
  generated_by: "Claude Opus 5.5 via Claude Code (session render-frontend-js-e4)"
  date: "2026-10-11"
---

> **Superseded.** This is the pre-build design proposal for govern. The implemented tool differs in commands, state files and prompts; see [tools/govern/SKILL.md](../tools/govern/SKILL.md) and `st-man govern`.

# govern: design for review

**Built on 2026-10-11:** the conversation-first version.
- `bin/govern` and `tools/govern/`, with 28 tests.
- `tools/govern/SKILL.md` is the AI's operating manual, installed as `.claude/skills/govern/`.

Built so far:
- state and brief;
- background jobs with `wait`;
- the five Codex `ask` steps with verification;
- usage per work segment;
- the context warning;
- the publish check.

`govern tick` (the unattended timer) is not built: the creative loop came first.

Written for the owner, who asked for this on 2026-10-11:
- "a specialized cli wrapper to govern and master the video creation and publish workflow";
- with "a complete set of prompts, context engineering and master the codex cli";
- "more efficient than operating via chat conversation on the VS Code with Claude Code".

## Why the current way is expensive (measured)

Since 2026-10-10 the Claude Code sessions on this machine spent about **7.7 billion cache-read tokens and 376 million cache-write tokens, but only about 8.5 million output tokens**. 97% of the calls went to Opus. The median main-session call re-read about 468,000 tokens of context (see PALS-Notes/costs/token-analysis/REPORT-2026-10-11.md). The cost comes from re-reading long conversations, not from the work itself: coordination, waiting, layered reviews and messages between sessions.

## What govern is

`govern` is one command-line tool for the channel. It replaces the chat for production.

- **Deterministic steps call the existing tools directly and spend no AI tokens.** These are render, gates, sheets and package (film_build, on the VMs), voice (elevenlabs or Kokoro), the monetization gate (gate_check.py), the publish guard, smm (slots and publish) and the package index.
- **Judgement steps call Codex once each**, headless, with a small purpose-built context and a fixed output format. These are writing and checking the script, fact-checking, adapting to pt-BR, writing Shorts hooks, reading the frame sheet, fixing a scene generator, and writing titles and descriptions.
- **The owner acts in three places per video**: script approval, final-cut approval, and one yes/no for publishing. Studio-only tasks are printed as a checklist.

Commands:
- `govern new <channel> <slug> --kind long|short [--from <film>]`
- `govern status [slug]`
- `govern next <slug>`
- `govern approve <slug> script|final|publish --note "..."`
- `govern publish <slug> --next-slot`
- `govern publish --post-comment <slug>`
- `govern usage [--video] [--since] [--limits]`

### Who operates it: two modes

The work is iterative and creative: script, look, scenes and sound go back and forth with the owner. The measured cost does not come from that conversation. It comes from where the conversation runs and what each turn drags along:
- a coordinator chat carrying 468k tokens of every other project;
- renders and waits polled from inside the model;
- review and fix agent cascades that re-read everything.

govern therefore keeps the conversation and makes each turn cheap.

**1. Creative loop (interactive, the owner and the AI).** `govern work <slug> <stage>` opens an interactive session for one video and one stage (script, scene NN, sound, metadata), by default `codex` and optionally `claude`.
- The session starts in that video's context pack: brief, current script or scene, latest frame sheet, rule digest. That comes to about 30–50k tokens, not the whole history.
- Inside the session the AI has a few govern commands as tools:
  - `govern preview <slug> [scene]` renders at 720p on the VM and returns the frame-sheet path;
  - `govern gate <slug>` runs the checks and returns a one-line result;
  - `govern note <slug> "…"` records a decision in the video's state.
- A preview runs as a background job, and the model is not called while it waits. The owner looks at the sheet, says what to change, and the next turn starts.
- Iterations of the same stage continue the same thread (`codex resume`), so the shared prefix stays cached. The session shows its context size. Past about 150k tokens, `govern work` restarts it from a written summary and the current files.
- Each session is separate: one video, one stage, no other projects and no messages from other sessions.

**2. Mechanical tail (no conversation).** After `govern approve <slug> final`, a timer on a VM (`govern tick`) runs:
- the full render;
- the gates;
- the package and SHA index;
- waiting for the slot;
- publishing, after the owner's yes;
- the pinned comment.

These are programs, so they cost no tokens. When a step fails twice, the video is marked `blocked` with a small error pack, and the owner fixes it in a `govern work` session.

**Codex in one-shot mode** (`codex exec`, fixed JSON) stays for the non-creative AI steps inside both modes: fact-check, digest building, metadata drafts and frame-sheet pre-screening. Its output is offered to the owner in the creative loop, not decided alone.

Each video keeps its state in `project/govern-state.json`: stage, outputs, hashes, approvals and ledger references. A step refuses to run if a gate before it has not passed.

## Prompts (complete set, versioned)

`prompts/<stage>.md` holds one file per AI step, each with the same sections:
- role;
- task;
- inputs (named placeholders);
- house rules (from the digest, see below);
- what not to do;
- output.

The stages are:
- script draft;
- script review;
- fact-check;
- pt-BR adaptation;
- Shorts hook options;
- frame-sheet review;
- fix (generator code);
- release metadata (title, description, chapters, pinned comment);
- Studio checklist text.

Every AI step returns JSON checked against `schemas/<stage>.json` through Codex's `--output-schema`. Code then validates the content: claims carry sources, hooks fit 2–3 s, the title fits the length limit. When validation fails, one repair run gets only the error and the failing field, never the whole context again.

Tests check that every placeholder is filled, every schema compiles, and every prompt fits its token budget.

## Context engineering

- **Context packs.** For each step, govern copies only the inputs that step needs into a small working folder (the brief, sources, the timings file, the frame-sheet image, one scene file). Codex then runs there (`-C <pack>`, `-s read-only`), never across the whole repository. Code steps get `--add-dir` limited to the one file they may change, or `--worktree`.
- **Rule digests.** The long house documents are compiled once into a short digest per step: WORKFLOW.md, CHECKLIST.md, the script style guide, the sound and narration rules, and the monetization policy. Each digest is a few hundred words, keyed by the hash of its sources and rebuilt only when a source changes. Prompts include the digest, not the documents.
- **Lean base prompt.** A trivial `codex exec` run on this machine read about **18,500 input tokens** (12,288 of them cached) before any work. That is the user configuration and the rules. govern runs with its own Codex profile (`-c` model, effort and sandbox) and tests whether `--ignore-user-config` and `--ignore-rules` cut that overhead. It keeps them only if the output quality holds.
- **Cache reuse.** Steps that belong together, such as fact-check followed by its repair, continue the same Codex thread (`codex exec resume <id>`) so the shared prefix is cached. Unrelated steps start fresh and `--ephemeral`.
- **Images, not descriptions.** Frame-sheet review passes the sheet PNG with `-i`, instead of asking a model to read files.

## Mastering the Codex CLI

The Codex CLI is codex-cli 0.160.1 on this machine. govern encapsulates every `codex exec` and `codex review` option as validated flags. Each step's profile sets:
- model and reasoning effort;
- sandbox;
- approvals;
- directories;
- output schema;
- budget and timeout.

For example, effort is low for metadata and higher for fact-check and code fixes.

govern parses the `--json` event stream, whose fields are verified: `thread.started` gives the thread id, and `turn.completed.usage` gives input, cached input, cache-write input, output and reasoning tokens. From that stream it:
- enforces the token budget;
- writes the ledger;
- keeps the thread id for resume.

Code steps run `codex review` before anything reaches the owner.

## Governance and measurement

- **Ledger.** Every AI call writes one ledger line: video, step, model, tokens, cache share, turns, time, estimated cost and outcome. Deterministic steps write their own costs: ElevenLabs characters and VM time.
- **`govern usage`.** Cost per video and per step, cache hit ratio, failures and retries ("waste"), the trend, and daily and weekly caps that block new runs when they would be exceeded.
- **Proof against the chat way.** Per video, compare tokens and owner touches with the chat way, using these sessions' logs as the baseline.

## What it does not do

- It does not publish without the owner's single yes.
- It does not run heavy work on WSL.
- It does not reimplement film_build or smm.
- It does not replace Claude Code for engine and schema work. That stays a separate, occasional job.

## Build order (complexity)

1. **(M)** State, `status`, `approve` and `publish`, all deterministic. This removes most of today's back-and-forth at once.
2. **(M)** Prompt set, schemas, rule digests and context packs for the script, fact-check, pt-BR and metadata steps.
3. **(M)** Frame-sheet review and the fix loop, with `codex review`.
4. **(S)** `govern usage`, caps and the comparison against the chat baseline.
5. **(S)** A second channel as configuration only.

Each phase is test-first, uses fake Codex, ssh and smm in tests, and gets a short report.
