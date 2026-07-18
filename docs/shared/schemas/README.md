# Shared schemas

Formal JSON Schemas (draft-07) for the JSON contracts exchanged between tools —
published here so producers and consumers reference one canonical copy rather
than a per-tool mirror.

## pdf-extract → doc-ray

`pdf-extract` (super-tools) emits these; doc-ray's `acquired → extracted` stages
consume them. See [`tools/pdf-extract`](../../../tools/pdf-extract/).

| file | contract | emitted by |
|------|----------|------------|
| [`extract-report.schema.json`](extract-report.schema.json) | default output: `{ resource, provenance }` | `pdf-extract file.pdf` |
| [`docray-ingest.schema.json`](docray-ingest.schema.json) | full content bundle (pages, images, word-spans, layout-runs, slices) | `pdf-extract file.pdf --ingest …` |
| [`datacite-resource.schema.json`](datacite-resource.schema.json) | DataCite 4.5 kernel subset (shared def) | — |
| [`provenance-row.schema.json`](provenance-row.schema.json) | one `{field, value, source, confidence}` row (shared def) | — |

Both output schemas `$ref` the two shared defs, so the DataCite resource and the
provenance row are defined once. `docray-ingest` embeds the same resource as its
`datacite` member and additionally encodes the doc-ray DDL CHECK constraints
(`has_text ⇔ text_run_count>0`, positive dimensions, sha256 shape, image-source
vocabulary).

## Validating

Cross-file `$ref`s resolve by `$id` (each file's `$id` is
`https://example.invalid/pdf-extract/<name>.schema.json`), so load all four into
a resolver registry keyed by `$id` — e.g. with Python `jsonschema` + `referencing`:

```python
import glob, json
from jsonschema import Draft7Validator
from referencing import Registry
from referencing.jsonschema import DRAFT7

schemas = {json.load(open(p))["$id"]: json.load(open(p))
           for p in glob.glob("docs/shared/schemas/*.schema.json")}
registry = Registry().with_resources(
    [(sid, DRAFT7.create_resource(s)) for sid, s in schemas.items()])

report = json.load(open("out.json"))               # e.g. `pdf-extract file.pdf`
Draft7Validator(
    schemas["https://example.invalid/pdf-extract/extract-report.schema.json"],
    registry=registry,
).validate(report)
```

The `example.invalid` `$id` base is a placeholder — swap it for a real URL if
these are ever published to a resolvable location.
