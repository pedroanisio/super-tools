# nlp-extract

Part of [super-tools](../../README.md).

Extract **all POS tags and named entities (NER)** from a URL — or any text — with spaCy.

It takes the readable text of a page and runs a part-of-speech tagging + named-entity
recognition pass, emitting structured, provenance-stamped output: every token with its
coarse Universal POS and fine-grained tag, every entity with its label and span, plus
aggregate counts and self-documenting legends.

It is a sibling to [`extract-url`](../extract-url/) (a URL's readable text),
[`page-archive`](../page-archive/) (the full offline page), and
[`snapshot`](../snapshot/) (a picture of the page).

## Usage

<!-- readme-example: skip: talks to the network -->
```sh
nlp-extract https://example.com/article          # fetch + analyze a URL
nlp-extract https://example.com --render         # add a headless-Chrome fallback
nlp-extract --file article.html                  # a local .html (text extracted) or .txt
extract-url https://example.com --stdout | nlp-extract -   # pipe text in via stdin
nlp-extract URL --stdout | jq '.entity_counts'   # JSON to stdout for piping
nlp-extract URL --no-tokens                       # entities + counts only (smaller json)
```

By default, output lands run-stamped under `var/out/nlp-extract/<run-id>/` and the
directory path is printed on stdout (diagnostics go to stderr). Artifacts:

| file | contents |
| --- | --- |
| `nlp.json` | full analysis: provenance, counts, `pos_counts`, `tag_counts`, `entity_counts`, `unique_entities`, `entities[]`, `tokens[]`, and a `legend` mapping each code to a description |
| `entities.csv` | flat table: `text, label, description, start, end` |
| `summary.md` | human-readable digest: counts, POS distribution, entities, top mentions |
| `text.txt` | the exact text that was analyzed (reproducibility) |

`--include-text` also embeds the analyzed text inside `nlp.json`; `--max-chars N` caps how
much is analyzed.

## Models

The default model is **`en_core_web_trf`** — spaCy's RoBERTa **transformer** pipeline,
trained on a large corpus and the most accurate for POS/NER (NER F1 ≈ 0.90, POS ≈ 0.98).
It needs `spacy-transformers` (+ `torch`) and a GPU is used automatically when available
(falls back to CPU — ~14 s for a long article here). If `trf` isn't installed, the tool
**falls back to `en_core_web_sm`** with a warning.

| `--model` | what it is | use it for |
| --- | --- | --- |
| `en_core_web_trf` *(default)* | RoBERTa transformer | best accuracy; the "powerful corpus" |
| `en_core_web_sm` | small CNN, no torch | speed; CI; no transformer deps |
| `en_core_web_lg` | large word vectors | similarity/vectors (not more accurate for NER) |

Because the transformer is more *precise*, it typically reports **fewer, cleaner**
entities than `sm` (which over-tags). The `model` block in `nlp.json` records which model
and device (`cpu`/`gpu`) actually ran.

## What it extracts

- **POS** — for every (non-whitespace) token: the coarse [Universal POS](https://universaldependencies.org/u/pos/)
  (`NOUN`, `VERB`, `ADJ`, …), the fine-grained tag (`NN`, `VBD`, …), the lemma, character
  offsets, and flags (`is_stop`, `is_alpha`, `is_punct`, `like_num`). Plus `pos_counts` /
  `tag_counts`.
- **NER** — every entity spaCy's model recognizes (`PERSON`, `ORG`, `GPE`, `DATE`, `MONEY`,
  …) with a human description, character span, and token span. Plus `entity_counts` and a
  deduped `unique_entities` map (entity → frequency, per label).

The set of POS tags and entity labels depends on the loaded model — `--model` selects it.

## Setup

The launcher prefers a tool-local venv at `tools/nlp-extract/.venv`:

<!-- readme-example: skip: creates a venv and installs packages -->
```sh
cd tools/nlp-extract
uv venv .venv && uv pip install -r requirements.txt
.venv/bin/python -m spacy download en_core_web_trf    # default (transformer, accurate)
.venv/bin/python -m spacy download en_core_web_sm     # fast fallback
```

(or the stdlib equivalent: `python3 -m venv .venv && .venv/bin/pip install -r
requirements.txt && ...`.)

If neither model is installed the tool exits with code 3 and prints the exact `spacy
download` command. A CUDA GPU is used automatically when `cupy` is installed
(`pip install "cupy-cuda12x"` matching your CUDA); otherwise it runs on CPU.

`--render` is optional and only needed for JavaScript-heavy or bot-walled pages; it
requires `playwright` (`pip install playwright && playwright install chromium`).

## Exit codes

`2` usage error (bad option, missing argument, invalid value).

`1` dependency missing.

| code | meaning |
| --- | --- |
| `0` | analyzed |
| `4` | no text could be obtained from the source |
| `3` | the spaCy model is not installed (message says how to get it) |
| `130` | interrupted |
