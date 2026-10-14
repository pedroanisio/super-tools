# rdf-prose-pdf

Part of [super-tools](../../README.md).

Cherry-pick the reified statements of a `pos-to-rdf` graph and render them as
**extended prose in a styled PDF**.

The `pos-to-rdf` tool emits `rdf:Statement` triples (`rdf:subject` /
`rdf:predicate` / `rdf:object`), each carrying a document address
(`prop:occursAt` = ULID / paragraph / token), a global order (`prop:seq`) and a
provenance link (`prov:wasDerivedFrom` → a `doc:` paragraph); concepts and
properties carry human `rdfs:label` values. This tool resolves those labels,
regroups the statements by source paragraph in reading order, and weaves them
into flowing prose rendered with ReportLab — then appends an entity glossary and
a relation index built from the graph's concept/property dictionaries.

Deterministic and offline — **no LLM, no API key**. (For an LLM-composed
journalistic article from the same graph, see the sibling `rdf-article-pdf`.)

## Usage

<!-- readme-example: skip: needs graph.ttl -->
```sh
rdf-prose-pdf graph.ttl                       # -> prose.pdf beside the graph
rdf-prose-pdf graph.ttl -o out.pdf --title "The Machinery of Oceania"
```

The graph argument is required. A missing graph, or a path that is not an existing
file, is a usage error (exit 2, `graph not found: PATH`).

## Install

<!-- readme-example: skip: creates a venv and installs packages -->
```sh
cd tools/rdf-prose-pdf && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
```

The launcher prefers this tool-local `.venv`, then the `rdf-to-prose` venv (which
also ships `rdflib`), then system `python3`. See `st-man rdf-prose-pdf` for the
full manpage.
