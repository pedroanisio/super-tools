# rdf-to-prose

Part of [super-tools](../../README.md).

Render an RDF graph as **readable prose** in a self-contained HTML document — the
faithful inverse of [`txt-to-rdf`](../txt-to-rdf) and [`pos-to-rdf`](../pos-to-rdf).

The visible text is plain sentences. Every machine identifier (IRIs, predicates,
datatypes, types) is hidden inside RDFa attributes, and the complete graph is
embedded as JSON-LD in the page head. A parser reconstructs every triple exactly;
a human just reads.

## Usage

<!-- readme-example: skip: needs graph.ttl -->
```sh
rdf-to-prose graph.ttl -o prose.html
rdf-to-prose graph.ttl --by-subject --no-embed > prose.html
pos-to-rdf annotated.json --stdout | rdf-to-prose /dev/stdin -f turtle -o prose.html
```

Run `rdf-to-prose --help` for the full manpage (rendered by `st-man`).

## How it works

Built for graphs produced by POS-driven Open-IE, where each fact triple is
`(noun-phrase subject) -- (verb predicate) -- (noun-phrase object)` and each node
carries an `rdfs:label` (its surface wording) plus an `rdf:type`. Because such a
graph was *derived from* prose, it reads back as prose: each triple becomes a
clause "*subject verb object*".

- **Predicates are verb lemmas.** They are conjugated to the **past tense** (the
  narrative tense) for display only — the predicate IRI lives in `@rel`, so this
  never affects round-trip. `lemminflect` is used when available; otherwise a
  built-in irregular table + morphological rules handle conjugation.
- **Two layouts:**
  - **Narrative** (`--narrative`) — facts in the source's reading order via
    `prop:seq`; auto-selected when the graph carries reified statements with
    `prop:seq`, with paragraph breaks following the recorded source paragraphs.
  - **By subject** (`--by-subject`) — facts grouped per subject into quiet,
    book-like sections by entity type (People, Organizations, Places, …).
- **Faithfulness:** the visible sentences are live RDFa, *and* the full graph is
  embedded as JSON-LD (`--no-embed` drops the JSON-LD for a smaller, RDFa-only
  file).

## Output

HTML on stdout, or to a file with `-o`. A one-line summary (triple count, chosen
mode) is printed to stderr.

## Dependencies

`rdflib` (required) and `lemminflect` (optional, nicer conjugation). See
[requirements.txt](requirements.txt). The launcher falls back to the
`txt-to-rdf` venv (which already ships `rdflib`), then to system `python3`.
