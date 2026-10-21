# docray-html

Part of [super-tools](../../README.md).

Schema-aware renderer for **pdf-extract** output. Give it any JSON that
pdf-extract emits and it figures out what the JSON *is* — by reading the
pdf-extract JSON Schemas as its source of truth — validates it against the
contract, and renders the shape it found.

This is the generalized successor to the one-off `rebuild_book_html.py`: it is
no longer tied to one bundle shape or one book's section markers.

## What it understands

pdf-extract has three related output shapes; docray-html detects and validates
all of them (schemas in [`docs/shared/schemas/`](../../docs/shared/schemas/)):

| shape | produced by | renders as |
|-------|-------------|------------|
| `docray-ingest` | `pdf-extract --ingest` | full HTML **book** (cover, per-page reconstruction, section TOC, image cards, diagnostics, provenance) |
| `extract-report` | `pdf-extract` (default) | metadata **record card** (no pages to render) |
| `datacite-resource` | an embedded/standalone resource | metadata record card |

Detection is structural (robust to slightly-off inputs), then the input is
validated against the matched schema and any off-contract issues are reported.
If the `jsonschema` package is importable it drives full draft-07 validation
(against a fully-inlined, ref-free copy of the schema); otherwise a built-in
validator covers the constructs these schemas use (type, required, enum, const,
pattern, bounds, items, `$ref`, `allOf`, `if/then`, `dependencies`,
`additionalProperties`).

## Schema location

Live repo copies win, so the renderer always reflects the current contract:
`$ST_ROOT/docs/shared/schemas` → `$ST_ROOT/tools/pdf-extract/schemas` →
the vendored fallback in [`schemas/`](schemas/) (so it also works standalone).
Override with `--schemas DIR`.

## Usage

    pdf-extract paper.pdf --ingest | docray-html - -o book.html
    docray-html report.json                 # interactive: writes var/out/docray-html/<run-id>/
    docray-html report.json --format md -o - # Markdown to stdout
    docray-html bundle.json --format json    # machine-readable summary
    docray-html bundle.json --validate       # contract check only (exit 0 valid / 1 not)
    docray-html bundle.json --strict         # render, but exit non-zero if invalid

Data goes to stdout when piped; interactively (a TTY, no `-o`) the file lands
under `var/out/docray-html/<run-id>/` and its path is logged to stderr.
Diagnostics always go to stderr; obey `ST_LOG_LEVEL` (`debug|info|warn|error`).

## Output formats

- **html** (default) — self-contained, theme-aware page. Book mode adds
  full-text search, page jump, and a raw/reconstructed text toggle. Surfaces
  the newer document fields (`scan_score`, `text_source`, word-span / layout-run
  counts, `text_quality`).
- **md** — metadata table, provenance table, auto-detected contents, and
  per-page text. Good for diffing or feeding another tool.
- **json** — `{shape, valid, violations, metadata, document, counts}` — the
  tool's "understanding" as data.

## Structure reconstruction

**Geometry path (preferred).** When the bundle carries `layout_runs` (from
`pdf-extract --geometry`), reconstruction is driven by real layout, not by
guessing from capitalization:

- word-runs are clustered into lines by baseline;
- the document body font size is the median run height;
- **headings** come from font size (a line taller than body → `h2`/`h3`), and
  the `h2` headings become the sidebar table of contents;
- **running headers/footers** (margin band + small font, or a `… | N`
  page-number pattern) are dropped;
- **tables** are found by x-column alignment across consecutive short lines and
  rendered as aligned blocks — so a data grid stays a grid instead of becoming
  a stack of giant headings;
- **table-of-contents / index entries** (`title | page`, the dot leader
  extracted as `|`, or a right-aligned trailing page number) are rendered as
  clean leader lines (title ⋯ page, indented by section depth) rather than being
  mistaken for a data table.

This exists because the flat text layer alone is ambiguous: a table row like
`1002 205 25-10-2016` and a running header like `7.1 Column-Wise Storage | 149`
are indistinguishable from headings by capitalization, and the earlier text-only
renderer mis-blew them up. Geometry resolves it.

**Text path (fallback).** Without `layout_runs`, page text is reassembled into
headings, paragraphs and code blocks (SQL/DDL and brace/`;`-balanced blocks
detected). Section markers are auto-detected: the dominant standalone
`Module|Chapter|Part|Section|Unit|Lesson|Appendix N` keyword becomes the TOC;
documents without them fall back to heading heuristics.

Either way nothing is invented — cleanup is limited to de-hyphenating wrapped
words and trimming whitespace.

## Layout

    tools/docray-html/
      main.py        CLI, logging, output routing (the launcher execs this)
      contract.py    locate/load schemas, detect shape, validate (jsonschema or built-in)
      normalize.py       flatten any shape into one uniform View
      geometry_layout.py layout_runs -> headings / tables / paragraphs (geometry path)
      structure.py       text-only page reconstruction + section detection (fallback)
      render.py          html / md / json renderers
      schemas/       vendored fallback copies of the pdf-extract schemas
      test_docray_html.py

## Tests

    python3 -m unittest discover -s tools/docray-html -p 'test_*.py'

Covers shape detection, valid/invalid validation (including the `if/then`
page CHECK and `additionalProperties`), and all three render formats.

## Exit status

0 success; 1 invalid bundle (`--validate`/`--strict`) or render error; 2 usage error (bad option, missing argument, invalid value); 3 unreadable, malformed or unrecognized input, or unavailable validation schemas.
