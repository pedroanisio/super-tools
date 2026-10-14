# deep-dive

Part of [super-tools](../../README.md).

Generate a two-host **"Audio Overview"-style deep-dive script** (NotebookLM-style
podcast) from one or more source documents, ready to hand to a dialogue TTS model.

Reverse-engineered from the "Audio Overview" format and re-architected for
**series-scale uniqueness**: structure (hook → grounding → sustained metaphor →
rhythm → callback → close) is enforced, while every surface string is invented
fresh per episode and policed against a cross-run **novelty ledger** and a
fingerprint banlist — so a whole series shares no detectable tells.

## Usage

<!-- readme-example: skip: synopsis, not a command -->
```sh
deep-dive SOURCE...            # PDF (via pdftotext) or any text file, e.g. .txt/.md
```

<!-- readme-example: skip: calls an LLM API (network and credentials) -->
```sh
deep-dive spec.pdf --minutes 60 --critique      # a 60-minute deep dive
deep-dive a.pdf notes.md --room duo --lang pt   # two sources, PT-BR, max realism
deep-dive spec.pdf --format debate --minutes 15 # a 15-minute debate episode
deep-dive spec.pdf --dry-run                    # write prompts only, spend nothing
```

`deep-dive --help` shows the manpage (`st-man deep-dive`).

## Options

| Flag | Default | Meaning |
|---|---|---|
| `SOURCE...` | none | Source files. Optional with `--manifest` or `--fact-sheet`. |
| `--format F` | `deep_dive` | `deep_dive`, `brief` (6 min), `debate` (15 min) or `critique` (30 min). |
| `--length L` | `long` | `deep_dive` only: `long` samples 40-65 min per episode, `standard` = 21, `brief` = 6. |
| `--minutes N` | `0` | Exact target length in minutes; overrides `--length` and the format default. |
| `--min-minutes N` | `0` | Hard length floor. `0` derives it: `min(target, 40)` for `deep_dive`, no floor otherwise. |
| `--fidelity F` | `uncanny` | `uncanny` (grounded realism) or `sanitized` (compliance mode). |
| `--lang L` | `en` | `en` or `pt` (Brazilian Portuguese). |
| `--room R` | `podagent` | `podagent` (host briefs + writer weave, 3 calls per beat), `duo` (live turn-by-turn agents, about 12x the calls) or `solo` (single writer, cheapest). |
| `--model ID` | `claude-sonnet-4-6` | Anthropic model. |
| `--critique` | off | Add the pass-3b showrunner cleanup. |
| `--plan-candidates N` | `3` | Best-of-N plans, adversarially judged. |
| `--focus TEXT` | empty | Steer the thesis toward a topic. |
| `--seed N` | `0` (random) | Series base seed; episode `i` uses `seed + i`. |
| `--batch N` | `1` | N unique episodes from the same sources. |
| `--manifest FILE` | none | One episode per line: `src1,src2[\|focus]`. Overrides `SOURCE...`, `--batch` and `--focus`. |
| `--ledger PATH` | `<outdir>/series_state.json` | Cross-run novelty ledger. |
| `--outdir DIR` | `var/out/deep-dive` | Base output directory (see Output). |
| `--fact-sheet FILE` | none | Skip EXTRACT and use this pre-built fact sheet; sources become optional. |
| `--source-chunk-chars N` | `80000` | Per-call extraction chunk size (map-reduce). |
| `--max-source-chars N` | `0` (unlimited) | Source budget. Exceeding it aborts unless `--allow-truncate`. |
| `--allow-truncate` | off | With a budget: truncate and stamp a provenance warning into the fact sheet. |
| `--evidence` | off | Grounding pass: claim coverage, requirements-traceability matrix, orphan-number and fabricated-ID gates. |
| `--evidence-strict` | off | With `--evidence`: exit non-zero if a gate fails. |
| `--dry-run` | off | Write the prompts only; no API calls, no key needed. |

## Pipeline

`EXTRACT` (map-reduce, full coverage of every source) → `PLAN` (best-of-N,
adversarially judged, novelty-constrained) → `SCRIPT` (beat-by-beat, critic-gated,
with a **hard length floor** that appends fresh deep-exploration beats until met)
→ optional `CRITIQUE` → `PERFORM` (disfluency layer) → style + novelty `LINT`.
Add `--evidence` for a grounding pass (claim coverage, requirements-traceability
matrix, orphan-number and fabricated-ID gates).

## Output

The bundle path is printed on stdout; all diagnostics go to stderr. The base
directory is `--outdir` (default `var/out/deep-dive/`). Each run writes a
run-stamped bundle to `<base>/<run-id>/`; with several episodes (`--batch`
greater than 1, or a multi-line `--manifest`) episode `i` goes to
`<base>/ep_NNN/<run-id>/`. The run id is the launcher's `ST_RUN_ID`.

| file | where | what it is |
|---|---|---|
| `script.txt` | bundle | the finished two-host transcript, the episode |
| `performed.txt` | bundle | same, with disfluencies and pauses layered in |
| `tts_script.txt` + `voice_direction.json` | bundle | dialogue-TTS hand-off (`[S1]`/`[S2]` tags) |
| `fact_sheet.md` | bundle | faithful facts extracted from the sources (or the `--fact-sheet` copy) |
| `plan_candidates.json` | bundle | every candidate plan |
| `plan.json` / `plan_scores.json` | bundle | the chosen plan, and the judge scores (only with more than one candidate) |
| `lint.json` | bundle | rhythm, novelty and **length** verdicts |
| `run.json` | bundle | manifest: config, result, every artifact with its sha256 |
| `evidence.json` / `rtm.md` | bundle | grounding report (with `--evidence`); `evidence_selection.json` too when the fact sheet has at most 220 claims |
| `prompt_NN.txt` | bundle | the prompts (with `--dry-run`) |
| `runs.jsonl` | `<base>/` (or `ep_NNN/`) | append-only index of runs |
| `series_state.json` | `<base>/` | the novelty ledger, reused across runs; `--ledger` moves it |

The ledger sits at the base, never in a bundle, so later runs into the same
`--outdir` see every earlier episode.

## Length

For `--format deep_dive`, `--length long` (default) samples 40–65 min;
`standard` = 21, `brief` = 6. The other formats have fixed lengths (brief 6,
debate 15, critique 30). Use `--minutes N` for an exact target. `--min-minutes N`
is a hard floor: the engine appends fresh beats until the script clears it, up
to 8 extension beats (default: `min(target, 40)` for a deep dive, none for other
formats). Check `lint.json`'s `length` line for the `OK` / `UNDER FLOOR` verdict.

## Cost & realism notes

- A 60-minute episode is a large, sequential run (~90+ Anthropic calls). `--room`
  trades realism for cost: `podagent` (default, brief+weave) < `duo` (live
  turn-by-turn agents, ~12× calls, most conversational) — `solo` is cheapest.
- `claude-sonnet-4-6` is the default model; `--model claude-sonnet-5` for higher
  quality at higher cost.

## Dependencies

- `structlog` (pip) — see [requirements.txt](requirements.txt).
- `pdftotext` (poppler-utils) — for PDF sources.
- `ANTHROPIC_API_KEY` in the environment or the repo-root `.env` (skip with
  `--dry-run`).
- Logging: `DEEPDIVE_LOG_LEVEL` (else `ST_LOG_LEVEL`, else `INFO`) and
  `DEEPDIVE_LOG_JSON=1` for line-delimited JSON on stderr.

## Exit status

`0` on success. `1` when the API key is missing, no sources are given, a PDF
cannot be converted, the source budget is exceeded without `--allow-truncate`,
every plan candidate fails to parse, the Anthropic API returns an error, or an
`--evidence-strict` gate fails. `2` on an argument error.

## Tests

<!-- readme-example: cwd=repo -->
```sh
cd tools/deep-dive
python3 test_deep_dive.py        # engine: JSON parsing, ledger novelty, lint, dry runs
python3 test_evidence_layer.py   # grounding layer
```
