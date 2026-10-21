---
disclaimer:
  notice: >-
    No information within this document should be taken for granted.
    Any statement or premise not backed by a real logical definition
    or verifiable reference may be invalid, erroneous, or a hallucination.
  generated_by: "Claude Opus 5.5 via Claude Code"
  date: "2026-10-14"
---

# lexicon-html

Part of [super-tools](../../README.md).

Renders a [doc-envelope](../doc-envelope/README.md) `--lexicon` JSON document as
one self-contained HTML page. CSS and JS are inlined, so the page needs no
network.

The page holds:

- a stats dashboard: total tokens, unique types, type-token ratio, hapax share and the most frequent word;
- a top-words chart and a frequency-distribution histogram;
- bigram, trigram and quadgram charts, counted within paragraphs;
- the source paragraphs, where clicking a word traces every occurrence, with an opt-in frequency heatmap;
- a filterable, sortable lexicon table.

Stdlib Python only; the launcher runs plain `python3`.

<!-- readme-example: skip: needs notes.md, out.json and d.txt -->
```sh
doc-envelope --lexicon notes.md | lexicon-html > view.html
lexicon-html out.json -o view.html --title "AF447 report" --top 40
doc-envelope --lexicon --tokenizer wordpunct d.txt | lexicon-html --tokenizer wordpunct
lexicon-html --self-test
```

Pass the same `--tokenizer` you gave doc-envelope (default `word`), so the
highlights line up with the lexicon.

The other flags:

- `--title` (default "Lexicon view");
- `--top N` (default 25);
- `--phrases N`, the n-grams per chart (default 15);
- `-o/--output FILE` (default stdout).

Exit status is 0 on success. It is 1 on an input error: missing or invalid JSON,
or no lexicon. Usage errors (bad option, missing argument, invalid value) exit 2.

The manpage is the `MANPAGE` block in [main.py](main.py). Read it with
`lexicon-html --help` or `st-man lexicon-html`.
