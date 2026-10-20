# pos-annotate

Part of [super-tools](../../README.md).

Add a **POS / NER / noun-phrase layer** to a [`doc-envelope`](../doc-envelope/) document —
keeping every paragraph's stable address.

`doc-envelope` wraps a document in a ULID and gives each paragraph a sortable address
(`<ULID>/0001`), optionally each token a three-level address (`<ULID>/0001/0007`).
`pos-annotate` reads that envelope and runs spaCy over every paragraph, hanging a
linguistic annotation off those **same addresses**:

- **POS** — every token's coarse [Universal POS](https://universaldependencies.org/u/pos/)
  (`NOUN`, `VERB`, …), fine-grained tag (`NN`, `VBD`, …), lemma, char offsets, flags
  (`is_stop`, `is_alpha`, …), and its **dependency** relation (`dep`) plus the `head`
  token's address — so the parse tree is recoverable from the token list. Each token
  carries the `<ULID>/<paragraph>/<token>` address `doc-envelope --tokens` would mint, so
  the two views line up exactly. Because tokens carry `dep`/`head`, emitting the per-token
  list **requires a model with a dependency parser** (use `--no-tokens` to skip it).
- **NER** — every named entity (`PERSON`, `ORG`, `GPE`, `DATE`, `MONEY`, …) with label,
  description, and its span within the paragraph.
- **NKP** — noun (key) phrases via spaCy `noun_chunks`: the headword-bearing noun spans
  used for keyword / key-phrase extraction.

Per-paragraph annotations roll up into document-level `pos_counts`, `tag_counts`,
`entity_counts`, a deduped `unique_entities` map, and `top_noun_phrases`. The original
envelope fields (`ulid`, `lexicon`, counts, …) are carried through untouched under
`envelope`.

It is a sibling to [`doc-envelope`](../doc-envelope/) (addresses the paragraphs) and
[`nlp-extract`](../nlp-extract/) (runs the same spaCy pass over a *URL's* flat text). The
difference here is **structure-preserving**, address-anchored annotation, paragraph by
paragraph.

## Usage

<!-- readme-example: skip: needs report.txt and the NLP models -->
```sh
doc-envelope report.txt > out.json        # 1. address the paragraphs
pos-annotate out.json                     # 2. annotate them (POS + NER + noun phrases)
cat out.json | pos-annotate -             # pipe the envelope in via stdin

pos-annotate out.json --no-tokens         # entities + noun phrases + counts only
pos-annotate out.json --model en_core_web_sm   # fast CNN model (no torch)
pos-annotate out.json --stdout | jq '.annotation.entity_counts'
```

By default, output lands run-stamped under `var/out/pos-annotate/<run-id>/` and the
directory path is printed on stdout (diagnostics go to stderr). Artifacts:

| file | contents |
| --- | --- |
| `annotated.json` | the source `envelope` carried through + an `annotation` block: counts, `pos_counts`, `tag_counts`, `entity_counts`, `unique_entities`, `top_noun_phrases`, `legend`, and per-paragraph `tokens[]` / `entities[]` / `noun_phrases[]` (each token address-stamped) |
| `tokens.csv` | flat table: `address, text, lemma, pos, tag, start, end` |
| `entities.csv` | flat table: `paragraph_address, text, label, description, start, end` |
| `summary.md` | human-readable digest: counts, POS distribution, entities, top noun phrases |

## Input

A `doc-envelope` JSON object — an `paragraphs` array whose items each carry an `address`
and `text`. Other envelope fields pass through untouched. Token addresses are minted as
`<paragraph-address><sep><token-seq>`; the separator is inferred from the envelope's own
addresses (override with `--separator`), and the token sequence is zero-padded per
paragraph (override with `--token-pad`).

## Models

The default model is **`en_core_web_trf`** — spaCy's RoBERTa **transformer** pipeline, the
most accurate for POS/NER. It needs `spacy-transformers` (+ `torch`); a GPU is used
automatically when available. If `trf` isn't installed, the tool **falls back to
`en_core_web_sm`** with a warning.

| `--model` | what it is | use it for |
| --- | --- | --- |
| `en_core_web_trf` *(default)* | RoBERTa transformer | best accuracy |
| `en_core_web_sm` | small CNN, no torch | speed; CI; no transformer deps |

The per-token list (`dep`/`head`) and noun-phrase extraction both need a model **with a
parser** (both models above ship one). If a model lacks a parser, `pos-annotate` **exits 3**
when tokens are requested (a half-populated token contract is worse than a clean error);
noun phrases alone degrade with a warning. `--no-tokens` and `--no-noun-phrases` skip those
layers — passing both avoids loading the slower parser entirely.

## Setup

The launcher prefers a tool-local venv at `tools/pos-annotate/.venv`, then falls back to
`tools/nlp-extract/.venv` (identical deps):

<!-- readme-example: skip: creates a venv and installs packages -->
```sh
cd tools/pos-annotate
uv venv .venv && uv pip install -r requirements.txt
.venv/bin/python -m spacy download en_core_web_trf    # default (transformer)
.venv/bin/python -m spacy download en_core_web_sm     # fast fallback
```

If neither model is installed the tool exits with code 3 and prints the exact `spacy
download` command.

## Exit codes

`2` usage error (bad option, missing argument, invalid value).

`1` dependency missing.

| code | meaning |
| --- | --- |
| `0` | annotated |
| `4` | no usable input document (bad JSON / no paragraphs with text) |
| `3` | the spaCy model is not installed (message says how to get it) |
| `130` | interrupted |
