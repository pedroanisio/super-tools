# pos-to-rdf

Part of [super-tools](../../README.md).

Build the **RDF form of a text's content** from its dependency parse — deterministically.

It consumes a [`pos-annotate`](../pos-annotate/) document (`annotated.json`: tokens with
POS tags, **dependency relations** (`dep`/`head`), named entities, and noun-phrase chunks)
and emits subject–predicate–object triples about **what the prose says** — *not* RDF
describing the tokens. The parse tree is the lever, not the subject:

- **Resources** — noun-phrase chunks and named entities become IRIs minted under
  `--base`, each with an `rdfs:label` and an `rdf:type` mapped from its NER label
  (`PERSON` → `schema:Person`, `ORG` → `schema:Organization`, `GPE`/`LOC`/`FAC` →
  `schema:Place`, `EVENT` → `schema:Event`, …) or `skos:Concept` for a plain noun phrase.
- **Predicates** — each clause verb becomes a predicate. The subject is its
  `nsubj`/`nsubjpass` (a coordinated/subordinate verb with none inherits the head verb's);
  the object its `dobj`/`dative`/`attr`/`oprd` or a prepositional object with the
  preposition folded in (`settle` + `to` → `prop:settle_to`). The `neg` dependency yields
  a `prop:not_*` predicate.
- **Passive voice** — agentive (`X was edited by Y`) is rewritten to the ACTIVE relation
  (`Y edit X`); agentless (`X was instituted`) keeps `X` and tags the reified statement
  `prop:voice "passive"` (ordered mode), leaving the plain SPO triple clean.
- **Literals** — quantitative entities (`DATE`, `PERCENT`, `MONEY`, `CARDINAL`, …) in
  object position become typed `xsd` literals instead of opaque resources.

If the input predates this and its tokens carry no `dep`/`head`, `pos-to-rdf` **falls back**
to the legacy linear POS heuristic (subject = nearest preceding mention, object = nearest
following) with a warning — re-run `pos-annotate` to get the dependency-based triples.

`rdflib` builds and serializes the graph, so the output is **always well-formed RDF** —
Turtle, N-Triples, JSON-LD, or RDF/XML.

It is the deterministic, offline counterpart to [`txt-to-rdf`](../txt-to-rdf/), which asks
Claude to read the text and propose triples. `pos-to-rdf` needs no LLM, no API key, and no
spaCy at this stage — just `rdflib` and a `pos-annotate` file (the parse was computed once,
upstream). It is far more accurate than the old linear pass but still fully explainable.

## Pipeline

<!-- readme-example: skip: needs report.txt and the NLP models -->
```sh
doc-envelope report.txt > envelope.json          # 1. address the paragraphs
pos-annotate envelope.json --stdout > annotated.json   # 2. POS / NER / noun phrases
pos-to-rdf annotated.json                         # 3. RDF of the content

# or piped end to end:
doc-envelope report.txt | pos-annotate - --stdout | pos-to-rdf -
```

## Usage

<!-- readme-example: skip: needs annotated.json from a pos-annotate run -->
```sh
pos-to-rdf annotated.json                         # Turtle under var/out/pos-to-rdf/<run-id>/
pos-to-rdf annotated.json --stdout                # serialized graph to stdout
pos-to-rdf annotated.json --format jsonld --stdout
pos-to-rdf annotated.json --entities-only         # only NER mentions -> fewer, cleaner triples
pos-to-rdf annotated.json --provenance            # link each resource to its paragraph IRI
pos-to-rdf annotated.json --base https://acme.example/kb/
```

By default, output lands run-stamped under `var/out/pos-to-rdf/<run-id>/` and the directory
path is printed on stdout (diagnostics go to stderr). Artifacts:

| file | contents |
| --- | --- |
| `graph.<ext>` | the serialized RDF graph (`.ttl`/`.nt`/`.jsonld`/`.rdf`), with a provenance header comment for Turtle/N-Triples |
| `triples.json` | every extracted statement in document order, as `{seq, s, s_label, p, p_label, o, o_label, o_is_literal, voice, occurs_at, paragraph}` (`o`, `o_label`, `o_is_literal` are `null` for an objectless agentless passive) |
| `meta.json` | provenance: source, POS model, envelope ULID, base IRI, options, counts |
| `summary.md` | digest: counts, top predicates, sample statements |

## Options

| flag | effect |
| --- | --- |
| `--format` | `turtle` *(default)* \| `ntriples` \| `jsonld` \| `xml` |
| `--base IRI` | base namespace for minted IRIs (default `https://faz.ai/kb/`); predicates live under `<base>prop/` |
| `--entities-only` | only named entities become resources (skip plain noun phrases) — higher precision |
| `--min-len N` | drop mentions whose normalized label is shorter than N chars (default 2) |
| `--provenance` | add `prov:wasDerivedFrom` from each resource to its doc-envelope paragraph IRI |
| `--ordered` (`--reify`) | preserve event order: reify each statement as an `rdf:Statement` with `prop:seq` + `prop:occursAt` (see below) |
| `--no-header` | omit the leading provenance comment block (Turtle/N-Triples) |
| `-o DIR` / `--stdout` | write to DIR, or print the graph to stdout |

## How a triple is formed

Given the sentence *"Brazil beat Japan"*, the dependency parse makes `beat` the root verb,
`Brazil` its `nsubj`, and `Japan` its `dobj`. Both are `GPE` entities, so:

```turtle
kb:brazil a schema:Place ; rdfs:label "Brazil" ; prop:beat kb:japan .
kb:japan  a schema:Place ; rdfs:label "Japan" .
prop:beat a rdf:Property ; rdfs:label "beat" .
```

The extraction reads the `dep`/`head` fields that `pos-annotate` serializes on every
token. Only when a paragraph's tokens lack them does it fall back to the positional
heuristic (subject = nearest preceding mention, object = nearest following), which favors
recall over precision. Either way the triples are only as good as the parse — pair the
output with SHACL or `txt-to-rdf` when you need a cleaner graph.

## Event order

An RDF graph is an unordered **set** of triples, and serializers sort subjects
alphabetically — so a plain graph loses the reading / event order of the prose. That loss
is **not forced**: `doc-envelope` mints globally-ordered token addresses
(`<ULID>/<paragraph>/<token>`), and every statement here is generated by a verb that has
one.

- `triples.json` is **always** emitted in document order, each statement carrying its
  1-based `seq` and the verb's `occurs_at` token address.
- `--ordered` additionally reifies every statement *in the graph itself* as an
  `rdf:Statement` event resource (`stmt:<verb-address>`) with `prop:seq` (the document
  index) and `prop:occursAt` (the ordered token address), so order survives even though
  the graph is an unordered set:

```sparql
PREFIX rdf:  <http://www.w3.org/1999/02/22-rdf-syntax-ns#>
PREFIX prop: <https://faz.ai/kb/prop/>
SELECT ?s ?p ?o WHERE {
  ?e rdf:subject ?s ; rdf:predicate ?p ; rdf:object ?o ; prop:seq ?n .
} ORDER BY ?n
```

The token address is a total order across the whole document by construction, so sorting
on `?n` (or on `prop:occursAt`) reproduces the exact event order of the text.

## Setup

Only `rdflib` is needed. The launcher prefers a tool-local venv at `tools/pos-to-rdf/.venv`,
then falls back to `tools/txt-to-rdf/.venv` (which also ships `rdflib`), then system
`python3`:

<!-- readme-example: skip: creates a venv and installs packages -->
```sh
cd tools/pos-to-rdf
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
```

## Exit codes

`2` usage error (bad option, missing argument, invalid value).

| code | meaning |
| --- | --- |
| `0` | graph built |
| `1` | no usable input (bad JSON / not a pos-annotate document) |
| `3` | a dependency is missing (`rdflib`) |
| `130` | interrupted |
