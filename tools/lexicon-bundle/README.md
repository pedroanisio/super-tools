# lexicon-bundle

Part of [super-tools](../../README.md).

Merge the **type-level lexicons** of many documents into **one unified lexicon** with
**full provenance** — a single bundled file ready to become RDF later.

Every [`doc-envelope --lexicon`](../doc-envelope/) (and every [`pos-annotate`](../pos-annotate/)
output, which carries the envelope through untouched) ships a *concordance*: one row per
**distinct word**, with its casefolded `token` (the dedup key), a representative `canonical`
surface, an occurrence `count`, and the global token `positions` where it appears.
`lexicon-bundle` unifies those lexicons across N documents, **deduplicating at the token
(type) level** — the same word seen in several documents collapses to a **single entry with
one canonical form and one elected canonical ID** — while preserving **full provenance** so
each entry traces back to exactly where it came from.

- **One canonical ID per type.** Each source already minted its own ULID for the word; the
  bundle **elects one** of them as the entry's canonical `ulid` — the one from its earliest
  occurrence (elected independently of the canonical surface, which may come from another
  source) — and reorganizes every reference under it. The other source ULIDs survive in provenance as `source_ulid` aliases,
  so nothing is lost.
- **One canonical form per type.** The dedup key is the casefolded `token` doc-envelope
  already mints (it casefolds within each document), so case is unified corpus-wide by
  construction. The single `canonical` kept is the **dominant casing** (most frequent across
  the corpus, ties broken by the surface string — a pure function of the aggregated counts,
  so it's stable however the sources were grouped); `surface_variants` records the other
  casings observed and how often.
- **Tracked across every document.** Each unified entry's `count` is the corpus-wide sum,
  `doc_frequency` is how many sources contain it, and `provenance` carries **one record per
  source**: that source's `envelope_ulid`, its own `source_ulid`, the `count`, the
  `first_index` and the full `positions` list. You can always answer *"where does this word
  occur, in which document, at which positions?"*.
- **RDF-ready.** Each entry has the elected `ulid` as a stable identity, a `slug` (`slug(token)`)
  for an IRI local name, a `canonical` for `rdfs:label`, a corpus `count`, and provenance
  links back to each contributing envelope — one resource per distinct word, ready for the
  RDF step.

It is stdlib-only: **offline, deterministic, no dependencies.**

## Input shapes

Accepts either document layout, and run directories:

- **`pos-annotate` / `doc-envelope` output** — lexicon nested under `envelope`
  (`doc["envelope"]["lexicon"]`).
- **raw `doc-envelope --lexicon`** — lexicon at the top level (`doc["lexicon"]`).
- **a run directory** — resolved to `annotated.json` inside it (so you can pass
  `pos-annotate` run dirs straight through).
- **another `bundle.json`** — a bundle is flattened back to one occurrence per
  provenance record before merging (see *Bundle of bundles* below).

A document with no lexicon is skipped with a warning.

## Bundle of bundles

The merge is **associative and idempotent**, so you can bundle bundles freely:

<!-- readme-example: skip: needs annotated run directories as input -->
```sh
lexicon-bundle a/ b/ > /dev/null              # AB
lexicon-bundle b/ c/ > /dev/null              # BC
lexicon-bundle AB/bundle.json c/              # == lexicon-bundle a/ b/ c/
lexicon-bundle AB/bundle.json BC/bundle.json  # b overlaps — still == a/ b/ c/, counted once
```

Sources are identified globally by their **envelope ULID**, and each provenance record
is deduped by `(envelope_ulid, source_ulid)` — so:

- `bundle(bundle(a, b), c)` == `bundle(a, bundle(b, c))` == `bundle(a, b, c)`, byte-for-byte
  (ignoring `run_id`/timestamp);
- re-feeding a source that's already present (overlapping sub-bundles, or the same file
  twice) **does not double-count** it;
- the elected canonical `ulid` (earliest envelope) and the canonical surface (dominant
  casing, derived from the deduped provenance) are independent of how you grouped the inputs.

This works because a bundle is *flattened* on read: each entry's `provenance` becomes the
per-source occurrences again, carrying the original `envelope_ulid`, `source_ulid`, `surface`
and `positions`.

## Pipeline

<!-- readme-example: skip: needs input documents and runs the annotation pipeline -->
```sh
# annotate each input (each emits a run dir with annotated.json carrying the lexicon)
pos-annotate input_env_envelope-01.json      # -> var/out/pos-annotate/<run-a>/
pos-annotate input_env_envelope-02.json      # -> var/out/pos-annotate/<run-b>/
pos-annotate input_env_envelope-03.json      # -> var/out/pos-annotate/<run-c>/

# merge their lexicons into one provenance-rich bundle
lexicon-bundle var/out/pos-annotate/<run-a> \
               var/out/pos-annotate/<run-b> \
               var/out/pos-annotate/<run-c>
#  -> var/out/lexicon-bundle/<run-id>/   (bundle.json, lexicon.csv, provenance.csv, summary.md)

# globs work too:
lexicon-bundle var/out/pos-annotate/*/annotated.json

# or pipe straight into the next (RDF) step:
lexicon-bundle var/out/pos-annotate/*/ --stdout | <rdf-step> -
```

## Output

Run-stamped under `var/out/lexicon-bundle/<run-id>/`:

| file | what |
| --- | --- |
| `bundle.json` | the unified lexicon — the file to process as RDF later |
| `lexicon.csv` | one row per type: `ulid, slug, token, canonical, count, doc_frequency, source_ids, surface_variants` |
| `provenance.csv` | the full trace table: one row per (type × source), keyed by the elected `ulid`: `ulid, token, source_id, envelope_ulid, source_ulid, surface, count, first_index, positions` |
| `summary.md` | counts, the source table, and the most frequent shared types |

### A `bundle.json` entry

The elected `ulid` is the single canonical identity; each `provenance` record references it
and keeps the source's own `source_ulid` as an alias.

```json
{
  "ulid": "01KWD9ZXNN4FW3B4K277WSDH8W",
  "slug": "brazil",
  "token": "brazil",
  "canonical": "Brazil",
  "count": 47,
  "doc_frequency": 3,
  "surface_variants": { "Brazil": 47 },
  "provenance": [
    { "source_id": 0, "envelope_ulid": "01KWD9ZX…", "source_ulid": "01KWD9ZXNN4FW3B4K277WSDH8W",
      "surface": "Brazil", "count": 10, "first_index": 22, "positions": [22, 58, …] },
    { "source_id": 1, "envelope_ulid": "01KWDA1R…", "source_ulid": "01KWDA1R5N1PMYAQ49QE60SP32",
      "surface": "Brazil", "count": 17, "first_index": 40, "positions": [40, 71, …] },
    { "source_id": 2, "envelope_ulid": "01KWDA2X…", "source_ulid": "01KWDA2XKH5B19H3XQZJH2JHWQ",
      "surface": "Brazil", "count": 20, "first_index": 18, "positions": [18, 33, …] }
  ]
}
```

The elected `ulid` equals the `source_ulid` of the earliest occurrence (source 0 above).

The top-level `sources` array maps each `source_id` to its file path and envelope ULID, so
the bundle is self-describing.

## Options

| flag | effect |
| --- | --- |
| `--min-count N` | drop unified entries whose total count is below `N` (default 1) |
| `--sort count\|token` | order the lexicon by count (default, desc then token) or alphabetically |
| `--no-positions` | omit per-source position lists from provenance (smaller file; ULIDs and counts kept) |
| `-o, --output DIR` | output directory (default under `var/out/lexicon-bundle/<run-id>/`) |
| `--stdout` | write `bundle.json` to stdout instead of the directory path |

> **Note on case.** doc-envelope collapses case *within* each document before this tool sees
> it (the `token` field is already casefolded), so corpus-wide dedup is inherently
> case-insensitive and case-sensitive merging isn't recoverable from lexicon data. The
> different casings that *were* seen survive in each entry's `surface_variants`.

## See also

[`doc-envelope`](../doc-envelope/) · [`pos-annotate`](../pos-annotate/) ·
[`pos-to-rdf`](../pos-to-rdf/) · [`txt-to-rdf`](../txt-to-rdf/) · `st-man`

## Exit codes

`2` usage error (bad option, missing argument, invalid value).

`0` bundle written · `1` no usable input · `130` interrupted
