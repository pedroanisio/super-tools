# deep-dive

Generate a two-host **"Audio Overview"-style deep-dive script** (NotebookLM-style
podcast) from one or more source documents, ready to hand to a dialogue TTS model.

Reverse-engineered from the "Audio Overview" format and re-architected for
**series-scale uniqueness**: structure (hook → grounding → sustained metaphor →
rhythm → callback → close) is enforced, while every surface string is invented
fresh per episode and policed against a cross-run **novelty ledger** and a
fingerprint banlist — so a whole series shares no detectable tells.

## Usage

```sh
deep-dive SOURCE...            # PDF, .txt, or .md — one or many
```

```sh
deep-dive spec.pdf --minutes 60 --critique      # a 60-minute deep dive
deep-dive a.pdf notes.md --room duo --lang pt   # two sources, PT-BR, max realism
deep-dive spec.pdf --format debate --minutes 15 # a 15-minute debate episode
deep-dive spec.pdf --dry-run                    # write prompts only, spend nothing
```

Full option reference: `deep-dive --help` (or `st-man deep-dive`).

## Pipeline

`EXTRACT` (map-reduce, full coverage of every source) → `PLAN` (best-of-N,
adversarially judged, novelty-constrained) → `SCRIPT` (beat-by-beat, critic-gated,
with a **hard length floor** that appends fresh deep-exploration beats until met)
→ optional `CRITIQUE` → `PERFORM` (disfluency layer) → style + novelty `LINT`.
Add `--evidence` for a grounding pass (claim coverage, requirements-traceability
matrix, orphan-number and fabricated-ID gates).

## Output

A run-stamped bundle under `var/out/deep-dive/<run-id>/` (the path is printed on
stdout; all diagnostics go to stderr):

| file | what it is |
|---|---|
| `script.txt` | the finished two-host transcript — the episode |
| `performed.txt` | same, with disfluencies / pauses layered in |
| `tts_script.txt` + `voice_direction.json` | dialogue-TTS hand-off (`[S1]`/`[S2]` tags) |
| `fact_sheet.md` | faithful facts extracted from the sources |
| `plan.json` / `plan_scores.json` | the chosen episode plan + judge scores |
| `lint.json` | rhythm, novelty, and **length** verdicts |
| `series_state.json` | the novelty ledger (reused across runs) |
| `evidence.json` / `rtm.md` | grounding report (with `--evidence`) |

## Length

`--length long` (default) samples 40–65 min; `standard` = 21, `brief` = 6. Use
`--minutes N` for an exact target. `--min-minutes N` is a hard floor — the engine
keeps adding beats until the script clears it (default: `min(target, 40)` for a
deep dive). Check `lint.json`'s `length` line for the `OK` / `UNDER FLOOR` verdict.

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

## Tests

```sh
cd tools/deep-dive
python3 test_deep_dive.py        # engine: JSON parsing, ledger novelty, lint, dry runs
python3 test_evidence_layer.py   # grounding layer
```
