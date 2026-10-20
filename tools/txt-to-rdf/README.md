# txt-to-rdf

Part of [super-tools](../../README.md).

Map free text into a **validated RDF knowledge graph**. Claude (Opus 4.8, using
structured outputs) reads the text and proposes subject-predicate-object triples;
[`rdflib`](https://rdflib.dev/) then builds the graph and serializes it, so the
output is guaranteed well-formed RDF — never a best-effort string.

It is the semantic sibling of the kit's other text tools:

| tool | gives you |
|------|-----------|
| `extract-url` | a URL's readable text |
| `nlp-extract` | the *linguistic* structure (POS tags + named entities) |
| **`txt-to-rdf`** | the *semantic* structure (RDF triples / knowledge graph) |

## Install

Both dependencies are small and may already be present; the launcher prefers a
tool-local venv and falls back to system `python3`.

<!-- readme-example: skip: creates a venv and installs packages -->
```sh
cd tools/txt-to-rdf
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
```

Set `ANTHROPIC_API_KEY` in the environment, or add an `ANTHROPIC_API_KEY=` line to
the repo's `.env` (the tool reads it from there as a fallback).

## Usage

<!-- readme-example: skip: calls an LLM API (network and credentials) -->
```sh
# From a pipe (compose with extract-url):
extract-url https://en.wikipedia.org/wiki/RDF --stdout | txt-to-rdf -

# From a local file, as JSON-LD, straight to stdout:
txt-to-rdf --file notes.txt --format jsonld --stdout

# From a URL (readable text is fetched via extract-url under the hood):
txt-to-rdf https://example.org/about --base https://acme.example/kb/
```

Run `txt-to-rdf --help` for the full manpage.

### Options

| flag | meaning |
|------|---------|
| `--format turtle\|ntriples\|jsonld\|xml` | RDF serialization (default `turtle`) |
| `--base IRI` | base namespace for minted entity IRIs (default `https://faz.ai/kb/`) |
| `--model NAME` | Claude model id (default `claude-opus-4-8`) |
| `--file PATH` | read text from a local file instead of a URL |
| `-` | read text from stdin |
| `--max-chars N` | cap input length (default: no cap; truncation is logged loudly) |
| `--no-header` | omit the leading provenance comment block (turtle/ntriples) |
| `--ontology [PATH]` | merge the OWL core ontology (TBox); bare flag uses the shipped `ontology.ttl`, or pass a custom `PATH` |
| `--reason` | materialize OWL 2 RL entailments with `owlrl` (implies `--ontology`) |
| `-o, --out DIR` | write outputs to `DIR` instead of the run-stamped default |
| `--stdout` | print the serialized graph to stdout (no files written) |

## The OWL core ontology

[`ontology.ttl`](ontology.ttl) is the hand-authored axiom layer (TBox) the extracted
instance data (ABox) is reasoned against. The LLM emits instances; the axioms — which
are unreliable to generate per-document — are fixed and version-controlled here. It
covers the must-have OWL set for extraction:

- **Structural:** `owl:Ontology`, `owl:Class`, `owl:ObjectProperty`,
  `owl:DatatypeProperty`, `owl:AnnotationProperty`, plus the RDFS backbone
  (`subClassOf`, `domain`, `range`, `label`).
- **Identity & resolution:** `owl:InverseFunctionalProperty` and `owl:hasKey` on
  identifying properties (email, ISBN, DOI, homepage) so a reasoner *derives*
  `owl:sameAs` and deduplicates entities; `owl:sameAs` itself is asserted by the
  extractor for recognized coreference.
- **Relation normalization:** `owl:inverseOf` (parent/children),
  `owl:SymmetricProperty` (spouse, sibling, shared-with),
  `owl:TransitiveProperty` (part-of, contained-in-place).
- **Quality / consistency:** `owl:FunctionalProperty` (one birth date → conflicts
  clash), `owl:disjointWith` (Person vs Organization → mis-type clash).
- **Alignment:** `owl:equivalentClass` / `owl:equivalentProperty` map the tool's
  minted `base:` terms onto schema.org / foaf.

Run `--reason` to apply it. On a passage naming the same person two ways with a
shared email, the reasoner infers `owl:sameAs` between them (entity resolution),
fills in inverse/symmetric/transitive relations, and aligns minted types — turning
a flat list of triples into an inferentially closed graph.

### Validating the ontology

[`validate_ontology.py`](validate_ontology.py) checks it three ways — RDF/OWL
syntax, presence of every must-have construct, and that an OWL 2 RL reasoner
produces the intended entailments (incl. `sameAs` from shared keys) and catches a
disjoint-class and a functional-property contradiction:

<!-- readme-example: cwd=repo requires=rdflib,owlrl -->
```sh
python3 tools/txt-to-rdf/validate_ontology.py    # 27 checks, exits non-zero on any failure
```

## How the triples are shaped

The model is instructed to produce graph-quality RDF, not loose tuples:

- **Standard vocabularies first** — `schema.org`, `foaf`, `dct`, `rdfs`, `owl`,
  `skos` are reused where they fit; novel predicates are minted under `base:` only
  when nothing standard applies.
- **Entities get IRIs, types, and labels** — each entity is a `base:`-namespaced
  IRI with an `rdf:type` (usually a schema.org class) and an `rdfs:label`.
- **Typed literals** — dates become `xsd:date`/`xsd:gYear`, counts `xsd:integer`,
  amounts `xsd:decimal`, flags `xsd:boolean`; plain strings carry a language tag.
- **Fidelity** — only facts the text supports; pronouns are resolved so triples
  are self-contained.

`rdflib` is the validation gate: any prefix the model declares is bound, CURIEs are
expanded, and a single malformed triple is skipped (logged) rather than sinking the
whole graph.

## Output

With `--stdout` the graph goes to stdout. Otherwise everything lands run-stamped
under `var/out/txt-to-rdf/<run-id>/`:

| file | contents |
|------|----------|
| `graph.<ext>` | the serialized RDF graph |
| `triples.json` | the model's raw structured output (namespaces + triples) |
| `source.txt` | the exact input text (for provenance / re-runs) |
| `meta.json` | source, model, base IRI, run id, source SHA-256, triple count |

The directory path is printed on stdout, so the tool stays pipe-friendly.

## Exit codes

| code | meaning |
|------|---------|
| 0 | graph built |
| 1 | no text could be obtained from the source |
| 2 | usage error (bad option, missing argument, invalid value) |
| 3 | a dependency or the API key is missing |
| 4 | the model declined the request (`stop_reason == "refusal"`) |
| 130 | interrupted |
