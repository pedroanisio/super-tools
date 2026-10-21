# bundled-pos-annotate

Part of [super-tools](../../README.md).

Annotate **many doc-envelopes at once** into one merged annotation layer.

[`pos-annotate`](../pos-annotate/) annotates a single doc-envelope;
[`lexicon-bundle`](../lexicon-bundle/) merges many documents' *lexicons*. This tool
is the missing fan-in for the **annotation** layer: it takes N doc-envelopes
(files, run directories, or globs — the same input style as `lexicon-bundle`),
loads the spaCy model **once**, runs the full POS / NER / noun-phrase /
**dependency** (`dep`+`head`) annotation over every paragraph of every input, and
writes **one** `annotated.json` whose `annotation.paragraphs` span all sources.

Each paragraph keeps its own `<ULID>/<paragraph>` address, so documents stay
distinguishable and globally addressable, and a `sources` manifest records every
contributing envelope (path, ULID, paragraph count) for trace-back.

Sources are **deduped by envelope ULID**, so supplying the same envelope twice —
overlapping `lexicon-bundle`s, or a bundle plus one of its sources — includes it
once rather than minting colliding addresses and double-counting. The merge is
idempotent, matching `lexicon-bundle`.

## Why merge instead of running pos-annotate N times

- **One model load** — a big win for the transformer pipeline.
- **One corpus-wide aggregate** — `pos_counts` / `tag_counts` / `entity_counts`,
  a deduped `unique_entities` map, and legends across the whole set.
- **One artifact** that flows straight into [`pos-to-rdf`](../pos-to-rdf/) (which
  reads `annotation.paragraphs` and the per-token `dep`/`head`) or back into
  `lexicon-bundle`.

## Inputs

Each argument may be:

- a **raw doc-envelope** (`paragraphs:[{address, text}]`), or
- a **prior pos-annotate output** (its `annotation.paragraphs` still carry the
  text) — re-annotated from text either way, so the `dep`/`head` layer is always
  freshly computed, and
- a **directory** (resolved to `annotated.json` inside it), or a **glob**, or
- a **`lexicon-bundle` `bundle.json`** — it has no paragraph text itself, so it is
  automatically **expanded** to the source envelopes it was built from
  (`sources[].path`, resolved relative to the current directory and the bundle's
  own directory). Any source that can't be found is skipped with a warning.

Because tokens carry `dep`/`head`, a model **with a dependency parser** is
required (use `--no-tokens` to drop the token layer and skip the parser).

## Usage

<!-- readme-example: skip: needs env-*.json envelopes as input -->
```sh
bundled-pos-annotate env-*.json
bundled-pos-annotate out/*/annotated.json --model en_core_web_sm
bundled-pos-annotate a.json b.json --stdout | pos-to-rdf - --ordered --stdout
```

Output lands run-stamped under `var/out/bundled-pos-annotate/<run-id>/`
(`annotated.json`, `tokens.csv`, `entities.csv`, `summary.md`); the directory path
is printed on stdout, diagnostics on stderr. `--stdout` writes `annotated.json` to
stdout instead.

## Output shape

```jsonc
{
  "tool": "bundled-pos-annotate",
  "run_id": "…",
  "sources": [ {"source_id": 0, "path": "…", "envelope_ulid": "…", "paragraph_count": N}, … ],
  "model": { "name": "…", "pipeline": [...], "device": "cpu" },
  "annotation": {
    "annotation_counts": {...}, "pos_counts": {...}, "tag_counts": {...},
    "entity_counts": {...}, "unique_entities": {...}, "top_noun_phrases": [...],
    "legend": {...},
    "paragraphs": [ { "address": "<ULID>/<para>", "text": "…",
                      "tokens": [ {"address","text","lemma","pos","tag","dep","head",…} ],
                      "entities": [...], "noun_phrases": [...] }, … ]
  }
}
```

Unlike `pos-annotate`, there is no single passthrough `envelope` (the run spans
many) — the `sources` manifest carries per-envelope provenance instead.

## Install

The launcher reuses `tools/pos-annotate/.venv` (identical deps, already carrying
the model), so a separate venv is optional:

<!-- readme-example: skip: creates a venv and installs packages -->
```sh
cd tools/bundled-pos-annotate && python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m spacy download en_core_web_sm
```

## Exit codes

`2` usage error (bad option, missing argument, invalid value).

`1` dependency missing.

`0` annotated · `4` no usable input · `3` model/parser missing · `130` interrupted

## See also

[`pos-annotate`](../pos-annotate/) · [`lexicon-bundle`](../lexicon-bundle/) ·
[`doc-envelope`](../doc-envelope/) · [`pos-to-rdf`](../pos-to-rdf/)
