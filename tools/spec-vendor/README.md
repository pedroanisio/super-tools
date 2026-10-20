# spec-vendor

Part of [super-tools](../../README.md).

Vendor a **catalog of specifications** into a directory tree, stamping every
file with SHA-256 provenance so downstream claims are auditable against the
exact bytes of the spec they encode — with fetch robustness (fallback URLs, a
two-User-Agent strategy, a wrong-page marker gate) and an optional mechanical
HTML → Markdown derived layer.

It ships **no project-specific knowledge** — you point `--catalog` at your own
JSON. (This is the merged successor of typecarta's `download-specs.py` and the
`psd-spec-fetch` transcription tool.)

<!-- readme-example: skip: talks to the network -->
```sh
spec-vendor --catalog specs.json --dest vendor/specs          # fetch missing
spec-vendor --catalog specs.json --dest vendor/specs --check  # verify SHAs
spec-vendor --catalog specs.json --dest vendor/specs --force  # re-fetch all
spec-vendor --catalog specs.json --adapter epub --adapter avro
spec-vendor --catalog specs.json --list                       # list adapters
```

Diagnostics go to stderr (level via `ST_LOG_LEVEL`); the one line on stdout is
the destination directory (or, with `--list`, the adapter listing). With
`--dest` omitted, output lands run-stamped under `var/out/spec-vendor/<run-id>/`
as a throwaway preview — pass `--dest` to vendor into a tracked location you
intend to commit.

## What it writes

For each adapter `<key>` in the catalog:

```text
<dest>/<key>/
  <filename>            pristine bytes, exactly as served — the SHA-256 of record
  derived/<name>.md     optional HTML→Markdown transcription (if "derive": "markdown")
  _meta.json            provenance for both layers
```

Adapters that declare `no_spec_reason` get a `_NO_SPEC.md` stub instead of
downloads, so a genuine "there is no formal spec" gap is visible rather than
silently missing.

**Idempotent.** A file already present whose hash still matches its `_meta.json`
record is kept, not refetched. A file whose on-disk bytes have **drifted** from
the record is reported as an error (not silently overwritten) — use `--force`.
The derived layer is regenerated from the pristine bytes whenever the source was
refetched or the derived file drifted.

## Robustness

- **`fallback_urls`** — if the primary URL fails, each fallback (e.g. an Internet
  Archive snapshot) is tried in order.
- **Two-User-Agent strategy** — each URL is fetched with an honest tool UA first,
  then retried with a browser UA on a 403/406/503 (some hosts reject spoofed
  browser UAs; some CDNs reject non-browser ones). Which UA won is recorded.
- **Marker gate** — `markers` are strings that must appear in the fetched page's
  text. A page missing any is **refused** (not vendored), so a login/error page
  that returned HTTP 200 can't masquerade as the spec. Override with
  `--allow-unverified`.

## Derived Markdown layer

A file marked `"derive": "markdown"` also gets `derived/<name>.md`: a mechanical
transcription of the HTML's headings, paragraphs, lists, definition lists,
`<pre>`, and tables, with a provenance frontmatter block, a disclaimer, and a
measured **coverage ratio** (transcribed chars ÷ total) so content loss is
visible. It's stdlib-only (`html.parser`, no BeautifulSoup) and does not
interpret or validate the spec. The pristine bytes are always authoritative;
derived files are generated — never hand-edit them. Disable globally with
`--no-derive`.

## Catalog format

A catalog is a JSON object with an `adapters` array. See
[`catalog.example.json`](catalog.example.json) for a complete, working example.

```json
{
  "adapters": [
    {
      "key": "avro",                        // required, unique slug → subdir name
      "name": "Apache Avro",                // required, human label
      "spec_version": "1.11",               // required
      "files": [
        { "url": "https://avro.apache.org/docs/1.11.1/specification/",
          "filename": "specification.html", // optional; derived from url if absent
          "description": "Avro 1.11 spec",  // optional
          "fallback_urls": ["https://..."], // optional; tried if primary fails
          "markers": ["Apache Avro"],       // optional; must appear in the page
          "derive": "markdown" }            // optional; null | "markdown"
      ]
    },
    {
      "key": "graphql",
      "name": "GraphQL",
      "spec_version": "October 2021",
      "base_url": "https://raw.githubusercontent.com/graphql/graphql-spec/October2021/spec/",
      "files": [
        { "path": "GraphQL.md" },                       // joined onto base_url
        { "path": "Section%201%20--%20Overview.md" }    // filename → "Section 1 -- Overview.md"
      ]
    },
    {
      "key": "typescript",
      "name": "TypeScript",
      "spec_version": "5.7",
      "no_spec_reason": "TypeScript has no formal language specification. …",
      "no_spec_closest_reference": "Closest reference: the TypeScript Handbook …"
    }
  ]
}
```

Rules the loader enforces:

- each file entry has **exactly one** of `url` (absolute) or `path` (joined onto
  the adapter's `base_url`);
- `filename` defaults to the URL-decoded last path segment (`%20` → space) and
  must be a plain name — no `/`, `\`, `.`, `..`, and no leading `_` (reserved for
  `_meta.json` / `_NO_SPEC.md`);
- `markers` and `fallback_urls` are lists of strings; `derive` is `null` or
  `"markdown"`;
- an adapter has either `files` **or** `no_spec_reason`, never both;
- adapter `key`s are unique across the catalog, and filenames are unique within
  an adapter.

## Exit codes

| code | meaning |
| ---- | ------- |
| 0 | ok / all present / `--check` passed |
| 1 | a download, marker gate, or derivation failed |
| 2 | usage error (bad option, missing argument, invalid value) |
| 3 | invalid catalog |
| 4 | `--check` found a hash mismatch or on-disk drift |

## Layout

```text
tools/spec-vendor/
  main.py                CLI, super-tools runtime wiring, orchestration
  catalog.py             catalog schema + loader/validator
  fetch.py               fallback + dual-UA fetch engine (injectable downloader)
  derive.py              stdlib HTML→Markdown extractor + renderer
  vendor.py              per-adapter engine: marker gate, layers, _meta.json, check
  catalog.example.json   a real, working catalog (15 schema/format adapters)
  test_spec_vendor.py    offline self-test (runs under `make test`)
```

No third-party dependencies — standard library only.
