---
disclaimer:
  notice: >-
    No information within this document should be taken for granted.
    Any statement or premise not backed by a real logical definition
    or verifiable reference may be invalid, erroneous, or a hallucination.
  generated_by: "Claude Opus 5.5 via Claude Code"
  date: "2026-10-14"
---

# doc-envelope

Part of [super-tools](../../README.md).

Wraps a text document (FILE, or stdin) in an envelope. The envelope has one ULID
for the whole document, and every paragraph gets a sortable address of the form
`<ULID>/0001`. A paragraph is a block separated by blank lines. Output is JSON by
default, or plain text with `--format text`.

- `--tokens` adds a per-token structure. Each token gets its own ULID, a
  three-level address `<ULID>/<paragraph>/<token>`, and character offsets.
- `--lexicon` adds a type-level index: one entry per distinct word, compared
  case-insensitively, with its own ULID, a count and its token positions.
  [lexicon-html](../lexicon-html/README.md) renders this output.

Stdlib Python only; the launcher runs plain `python3`.

<!-- readme-example: skip: needs notes.md and doc.txt -->
```sh
doc-envelope notes.md                        # JSON envelope on stdout
doc-envelope --format text notes.md          # human-readable addresses
doc-envelope --tokens doc.txt                # + a ULID per token
doc-envelope --lexicon doc.txt               # + a ULID per distinct word
doc-envelope --tokens --tokenizer wordpunct doc.txt
doc-envelope --self-test
```

The other flags:

- `--ulid ULID` fixes the envelope ULID;
- `--separator SEP` sets the address separator (default `/`);
- `--start N` sets the first number (default 1);
- `--pad WIDTH` sets the zero-pad width (default auto);
- `--tokenizer word|wordpunct|whitespace` picks the tokenizer (default `word`).

Exit status is 0 on success and 1 on an input error.
Usage errors (bad option, missing argument, invalid value) exit 2.

The manpage is the `MANPAGE` block in [main.py](main.py). Read it with
`doc-envelope --help` or `st-man doc-envelope`.
