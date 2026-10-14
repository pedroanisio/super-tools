# pdf-extract

Part of [super-tools](../../README.md).

Extract bibliographic evidence from a PDF and emit a **formal DataCite
Metadata Schema 4.5 instance** — kernel XML that validates against the
official XSD (`schema.datacite.org/meta/kernel-4.5/metadata.xsd`), plus a
JSON extraction report with per-field provenance.

## Design guarantees
- **Closed vocabularies are Rust enums** (`ResourceTypeGeneral`, `DateType`,
  `TitleType`, …): an out-of-vocabulary instance is unrepresentable.
- **Schema-mandatory fields always present**: unknowns use DataCite's `:unav`
  (`0000` for `publicationYear`) and carry `source: unknown, confidence: 0`.
- **Nothing invented**: every populated value has a provenance row
  `{field, value, source, confidence}` — sources: `docinfo`, `xmp`,
  `catalog`, `text-scan`. Shape matches doc-ray's
  `document_metadata_suggestion` for direct ingestion.

## Evidence sources & precedence
XMP (dc:/prism:, 0.85–0.95) > DocInfo (0.7–0.8) > text scan (0.8–0.9).
Placeholder DocInfo values (`untitled`, `unknown`, `admin`, `()`, …) are
dropped as LaTeX/template boilerplate. DOI and arXiv are read from the front
matter only (first 2 pages) — DOIs deeper in the document are overwhelmingly
citations, not the work's own identifier; ISBN scans the first N pages.
Catalog `/Lang` → `language`. Merge is max-confidence per field, with ties
broken by document order (front matter wins over later occurrences).

## Complete content (`--ingest`)
Beyond metadata, `--ingest` emits the full-content bundle for the doc-ray
`acquired -> extracted` stages: `document` core (byte/content/text SHA-256,
page_count, char_count), `content.full_text`, per-page rows mirroring
`document_pages` (page_number, width/height from MediaBox, has_text,
text_run_count, text + char offsets), and `document_image`-shaped embedded
raster inventory (xref, dims, sha256, filter). The bundle validates against
`docs/shared/schemas/docray-ingest.schema.json` (draft-07), which encodes the
same CHECK constraints as the doc-ray DDL. Segmentation/NLP stay downstream by design.

## Page slicing (`--slice-pages DIR`)
Writes one single-page PDF per page (`page-NNNN.pdf`) via transitive-closure
object copy — inheritable attributes materialized, `Annots` dropped so link
targets don't drag the whole document into each slice. Every page row in the
bundle gains `slice_path` / `pdf_byte_size` / `pdf_sha256` (the storage-layer
object_key candidate for doc-ray's `full-page` stages). Fonts shared across
pages are duplicated per slice, so total slice size exceeds the source
(expected; slices are independent by design).

## Word spans (`--word-spans`)
Emits doc-ray `spans` rows at word granularity: UAX#29 words with doc-level
char offsets into `content.full_text` plus page_number. Invariant (tested on
every span): `full_text[char_start..char_end] == text` (char indices). bbox
is deliberately absent — nullable in the `spans` DDL; geometry belongs to the
layout-run stage. Opt-in: adds ~50-120K rows per book to the bundle.

## Geometry (`--geometry`)
pdfium backend for page-space geometry. Emits `layout_runs` in the
`document_layout_runs` shape (ordinal, doc-level char offsets, bbox in PDF
user space — points, origin bottom-left) and fills word-span bboxes.
When active, pdfium is the text authority for the whole bundle
(`text_source: "pdfium"`): full_text, pages, word spans and runs share one
offset space — and pdfium correctly decodes CID fonts lopdf garbles, so
`text_quality.plausible=false` documents come out clean. lopdf still handles
metadata, images, run counts and slicing, but its per-page text extraction is
skipped in this mode (pdfium supplies the text layer) — a large speedup on
producers where lopdf text extraction dominates (e.g. mPDF at ~650ms/page).
A title candidate is also recovered from page-1 layout geometry (upper-half
horizontal runs, tallest-band-first) for cover-page PDFs that carry no title
in metadata or text; it enters as a `text-scan` provenance row (confidence
0.6), so higher-confidence sources still win.

Runtime requirement: `libpdfium.so` (not bundled). Get it from
github.com/bblanchon/pdfium-binaries (BSD); resolve order:
`PDFIUM_LIB_PATH` (file or dir) → `./libpdfium.so` → beside the executable →
system. pdfium binds once per process (handled by a shared singleton) and is
not thread-safe: do not run geometry extraction concurrently.

## Batch at scale (`batch` subcommand)
    pdf-extract batch <dir> [--out DIR] [--jobs N] [--timeout-secs S]
                             [--force] [--slice] [--word-spans] [--geometry]

Corpus-scale orchestration around the one-document-per-process unit (pdfium
binds once per process and is not thread-safe; processes also contain
crashes/OOMs from pathological PDFs). Recursive discovery; largest-first
scheduling so the longest book never becomes a tail; N supervisor threads
each spawning one worker process; hard per-job timeout via a kill watchdog;
stdout gzip-streamed to `<out>/<relpath>.json.gz` (~8:1) with atomic rename —
no partial outputs survive a kill; append-only `manifest.ndjson` (one row per
job: status ok|failed|timeout|skipped, ms, bytes, stderr excerpt) ready for a
jobs table; idempotent resume — a rerun skips completed outputs unless
`--force`. Exit 0 only if nothing failed or timed out. Add a per-worker
memory ulimit/cgroup in production; sizing: jobs ≈ cores, wall ≈
(Σ per-doc time)/jobs, bounded below by the largest document.

## Usage
    pdf-extract paper.pdf              # JSON report (resource + provenance)
    pdf-extract paper.pdf --xml        # kernel-4.5 XML instance
    pdf-extract paper.pdf --scan-pages 5
    pdf-extract paper.pdf --ingest     # complete-content bundle (JSON)
    pdf-extract paper.pdf --slice-pages out/   # bundle + one PDF per page
    pdf-extract paper.pdf --word-spans         # bundle + spans-table word rows
    pdf-extract paper.pdf --word-spans --geometry  # + layout runs, word bboxes

Library: `pdf_extract::extract_datacite(path, scan_pages) -> ExtractionReport`.

## Output schemas

Every JSON pdf-extract emits is a formal JSON Schema (draft-07), published as a
shared contract under [`docs/shared/schemas/`](../../docs/shared/schemas/):

| output | schema | shape |
|--------|--------|-------|
| default (`pdf-extract file.pdf`) | [`extract-report.schema.json`](../../docs/shared/schemas/extract-report.schema.json) | `{ resource, provenance }` |
| `--ingest` (+ `--word-spans` / `--geometry` / `--slice-pages`) | [`docray-ingest.schema.json`](../../docs/shared/schemas/docray-ingest.schema.json) | full content bundle; embeds the same `resource` as `datacite` |
| shared | [`datacite-resource.schema.json`](../../docs/shared/schemas/datacite-resource.schema.json) | DataCite 4.5 kernel subset (closed vocabularies as enums) |
| shared | [`provenance-row.schema.json`](../../docs/shared/schemas/provenance-row.schema.json) | one `{field, value, source, confidence}` row |

`--xml` emits the `resource` as kernel-4.5 XML validating against the official
DataCite XSD (`vendor/specs/datacite/metadata.xsd`) instead of JSON.

Both output schemas `$ref` the two shared files, so the DataCite resource and
provenance shapes are defined once. Validate with any draft-07 validator that
resolves local refs — e.g. a `referencing` registry keyed by each file's `$id`.
The `docray-ingest` schema additionally encodes the doc-ray DDL CHECK
constraints (has_text ⇔ text_run_count>0, positive dimensions, sha256 shape,
image-source vocabulary); cross-property comparisons the DDL enforces
(char_end ≥ char_start, bbox ordering) hold by construction and are covered by
the crate's tests.

## doc-ray crosswalk
identifier→document_identifiers(scheme='DOI') · alternateIdentifiers→same
table (arXiv/ISBN) · creators→authors+document_authors(position) ·
titles/publisher/publicationYear/language→documents columns ·
provenance rows→document_metadata_suggestion.

## Limitations (known, low-priority)
XMP is read with targeted patterns, not a full RDF parser (structured
`rdf:Description`-per-property layouts may be missed); author splitting is
heuristic (`;`, `&`, " and "); `resourceTypeGeneral` defaults to `Text` —
refine upstream when doc_type is known; no OCR (born-digital text only).
Text fidelity depends on the
PDF's font encodings: some CID subset fonts extract as shifted mojibake under
lopdf even with ToUnicode present. `document.text_quality.plausible` flags
this (null below 500 chars); treat `false` as "re-extract with a
poppler/pdfium-class engine or OCR" — hashes and page geometry remain valid
either way. Verify low-confidence rows before trusting them — that's what the
provenance column is for.
