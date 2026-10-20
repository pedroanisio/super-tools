---
disclaimer:
  notice: >-
    No information within this document should be taken for granted.
    Any statement or premise not backed by a real logical definition
    or verifiable reference may be invalid, erroneous, or a hallucination.
  generated_by: "Claude Opus 5.5 via Claude Code"
  date: "2026-10-14"
---

# annotate-html

Part of [super-tools](../../README.md).

Renders a [pos-annotate](../pos-annotate/README.md) JSON document as one
self-contained HTML page. CSS and JS are inlined, so the page needs no network.

The page holds:

- a stats dashboard: tokens, entities, noun phrases, tag inventories and the NLP model used;
- bar charts for the part-of-speech mix, the entity-type mix and the most frequent noun-phrase heads;
- the source paragraphs, with tokens coloured by part of speech and entities underlined by type;
- a click-to-inspect panel for any token;
- a filterable, sortable table of the unique entities.

Stdlib Python only; the launcher runs plain `python3`.

<!-- readme-example: skip: needs out.json and annotated.json from pos-annotate -->
```sh
pos-annotate out.json | annotate-html > view.html
annotate-html annotated.json -o view.html --title "AF447 — POS/NER"
annotate-html --self-test
```

Flags: `--title`, `--top N` (rows in the noun-phrase chart, default 25),
`-o/--output FILE` (default stdout), `--self-test`. Exit status is 0 on success
and 1 on an input error: missing or invalid JSON, or no annotation.
Usage errors (bad option, missing argument, invalid value) exit 2.

The manpage is the `MANPAGE` block in [main.py](main.py). Read it with
`annotate-html --help` or `st-man annotate-html`.
