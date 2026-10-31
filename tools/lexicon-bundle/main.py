#!/usr/bin/env python3
"""
lexicon-bundle — merge many doc-envelope lexicons into one provenance-rich bundle.

Each `doc-envelope --lexicon` (and every `pos-annotate` output, which carries the
envelope through untouched) ships a *type-level* lexicon: one row per DISTINCT
word, with its casefolded form (`token` — the dedup key), a representative surface
(`canonical`), an occurrence `count`, and the global token `positions` where it
appears. This tool unifies the lexicons of N such documents into ONE lexicon,
deduplicating at the TOKEN (type) level — the same word seen across several
documents collapses to a single entry, with ONE canonical form and ONE canonical
`ulid` ELECTED from the source-minted type ULIDs (the one from its earliest
occurrence). Every reference is reorganized under that elected id while preserving
FULL provenance: each unified entry records, per source, that source's envelope
ULID, its own type ULID (kept only as a trace-back alias of the elected canonical),
the count and the positions, so any entry traces back to exactly where (which
document, which positions) it came from. Because doc-envelope already casefolds the
per-document `token`, case is unified corpus-wide by construction.

The result is a single bundled file meant to be turned into RDF later: one
deterministic resource per distinct word, an `rdfs:label` from its canonical
surface, a corpus-wide count, and `prov:wasDerivedFrom`-style links back to each
contributing envelope.

It accepts either document shape:
  - pos-annotate / doc-envelope output that nests the envelope under ``envelope``
    (``doc["envelope"]["lexicon"]``);
  - a raw ``doc-envelope --lexicon`` document with ``lexicon``/``ulid`` at the top
    level;
  - **its own bundle output** — a bundle is flattened back to one occurrence per
    provenance record, so the merge is ASSOCIATIVE and idempotent: you can bundle
    bundles freely and ``bundle(bundle(a, b), c)`` equals ``bundle(a, b, c)``, and
    re-feeding the same source twice changes nothing.
A directory argument is resolved to ``annotated.json`` inside it (a pos-annotate
run dir), so you can pass run directories straight from pos-annotate.

super-tools conventions
-----------------------
- Diagnostics -> stderr (Python ``logging``; level via ``ST_LOG_LEVEL``). The one
  line on stdout is data: the output directory path (or, with --stdout, the JSON).
- Output lands run-stamped under ``var/out/lexicon-bundle/<run-id>/``
  (``ST_VAR`` / ``ST_RUN_ID`` from the launcher): bundle.json, lexicon.csv,
  provenance.csv, summary.md.

Dependencies
------------
    none — Python standard library only (offline, deterministic).

Exit codes
----------
    0    bundle written
    1    no usable input (no document carried a non-empty lexicon)
    130  interrupted
"""

from __future__ import annotations

# MANPAGE >>>
# NAME
#     lexicon-bundle — merge many doc-envelope lexicons into one provenance-rich bundle
# NEEDS
#     binary: python3; credential: none; service: none.
# SYNOPSIS
#     lexicon-bundle [FILE|DIR ...] [--min-count N]
#                    [--sort count|token] [--no-positions] [-o DIR] [--stdout]
# DESCRIPTION
#     Reads the type-level lexicon of each input document and merges them into a
#     single unified lexicon, deduplicating at the TOKEN level: the same word seen
#     across several documents becomes one entry whose count is the sum and which
#     ELECTS one canonical `ulid` from the source-minted type ULIDs (its earliest
#     occurrence). Every reference is reorganized under that id; provenance lists,
#     per source, the envelope ULID, the source's own type ULID (a trace-back alias)
#     and the token positions — so every entry traces back to where it came from.
#     The dedup key is the casefolded `token` doc-envelope already mints (it
#     casefolds within each document), so case is unified corpus-wide by
#     construction. The single `canonical` surface kept is the most frequent casing
#     across the corpus (ties broken by the surface string), so it does not depend
#     on input order or bundle grouping; `surface_variants` records every casing
#     observed with its count.
#
#     Each FILE may be a pos-annotate / doc-envelope JSON document (lexicon nested
#     under `envelope`), a raw `doc-envelope --lexicon` document (lexicon at the top
#     level), or this tool's OWN bundle output — bundles are flattened back to their
#     source occurrences, so the merge is associative and idempotent: bundling
#     bundles gives the same result as bundling their original sources. A DIR is
#     resolved to annotated.json inside it (a pos-annotate run directory). Pass
#     several paths — globs work: lexicon-bundle out/*/annotated.json
#
#     The bundle is built to become RDF later: one deterministic resource per
#     distinct word, a label from its canonical surface, a corpus-wide count, and
#     links back to each contributing envelope.
#
#     Output lands run-stamped under var/out/lexicon-bundle/<run-id>/ (bundle.json,
#     lexicon.csv, provenance.csv, summary.md); the directory path is printed on
#     stdout, diagnostics on stderr. With --stdout, bundle.json goes to stdout
#     instead (pipeable into the next step).
# OPTIONS
#     --min-count N      drop unified entries whose total count is below N (default 1)
#     --sort KIND        order the unified lexicon: count (default, desc then token)
#                        | token (alphabetical)
#     --no-positions     omit per-source position lists from provenance (smaller
#                        file; envelope ULID, type ULID and counts are still kept)
#     -o, --output DIR   output directory (default under var/out/lexicon-bundle/<run-id>/)
#     --stdout           write bundle.json to stdout instead of the directory path
# ENVIRONMENT
#     ST_VAR, ST_RUN_ID, ST_LOG_LEVEL — set by the launcher.
# EXIT STATUS
#     2  usage error (bad option, missing argument, invalid value)
#     0  bundle written   1  no usable input   130  interrupted
# KEYWORDS
#     lexicon vocabulary concordance merge bundle dedup deduplicate token type
#     provenance trace doc-envelope pos-annotate ulid corpus rdf unified casefold
# SEE ALSO
#     doc-envelope - pos-annotate - pos-to-rdf - txt-to-rdf - st-man
# MANPAGE <<<

import argparse
import csv
import json
import logging
import os
import re
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

# ---------------------------------------------------------------------------
# super-tools runtime: var/ output, per-run id, stderr logging.
# ST_VAR / ST_RUN_ID are set by the launcher; fall back for direct invocation.
# ---------------------------------------------------------------------------
TOOL = "lexicon-bundle"
VAR = Path(os.environ.get("ST_VAR") or Path(__file__).resolve().parents[2] / "var")
RUN_ID = os.environ.get("ST_RUN_ID") or (
    datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + os.urandom(3).hex()
)
os.environ["ST_RUN_ID"] = RUN_ID  # share the id with any child processes

logging.basicConfig(
    level=os.environ.get("ST_LOG_LEVEL", "info").upper(),
    format="%(levelname)s " + TOOL + ": %(message)s",
    stream=sys.stderr,
)
log = logging.getLogger(TOOL)


def run_out_dir() -> Path:
    d = VAR / "out" / TOOL / RUN_ID
    d.mkdir(parents=True, exist_ok=True)
    return d


def slug(text: str) -> str:
    s = re.sub(r"[^A-Za-z0-9]+", "_", (text or "").strip().lower()).strip("_")
    return s or "_blank"


# --------------------------------------------------------------------------- #
# Input: load each document and locate its envelope (with the lexicon).
# --------------------------------------------------------------------------- #
def resolve_path(arg: str) -> Path:
    """A FILE stays as-is; a DIR resolves to annotated.json inside it (pos-annotate
    run dir). Raise FileNotFoundError if neither exists."""
    p = Path(arg)
    if p.is_dir():
        cand = p / "annotated.json"
        if cand.exists():
            return cand
        raise FileNotFoundError(f"{arg} is a directory with no annotated.json")
    if p.exists():
        return p
    raise FileNotFoundError(f"no such file: {arg}")


def is_bundle(doc: dict) -> bool:
    """A document this tool itself produced: tagged with our TOOL name, or a
    top-level lexicon whose entries carry a `provenance` list."""
    if doc.get("tool") == TOOL:
        return True
    lex = doc.get("lexicon")
    return bool(isinstance(lex, list) and lex and isinstance(lex[0], dict)
                and "provenance" in lex[0])


def get_envelope(doc: dict) -> dict | None:
    """The dict carrying ulid + a LEAF lexicon (one row per type with positions):
    pos-annotate nests it under `envelope`; raw doc-envelope --lexicon puts it at
    the top level. Returns None when no non-empty leaf lexicon is present."""
    env = doc.get("envelope")
    if isinstance(env, dict) and env.get("lexicon"):
        return env
    if doc.get("lexicon"):
        return doc
    return None


# A type-entry contribution from one input: the dedup key and one occurrence per
# originating source envelope, each self-describing (it carries that source's own
# surface casing, so the variant distribution is derivable from deduped occurrences).
#   occurrence = {envelope_ulid, source_ulid, surface, count, first_index, positions}
def read_contributions(path: Path, sources_by_ulid: dict) -> list[dict] | None:
    """Read one input and return its per-type contributions, registering every
    originating source envelope in `sources_by_ulid`. Leaf documents
    (doc-envelope/pos-annotate) yield one occurrence per lexicon row; a bundle is
    FLATTENED back to one occurrence per provenance record — so merging bundles is
    associative with merging their original sources. Returns None (with a warning)
    when the input carries no usable lexicon."""
    try:
        doc = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except json.JSONDecodeError as exc:
        log.warning("skipping %s: not valid JSON (%s)", path, exc)
        return None
    if not isinstance(doc, dict):
        log.warning("skipping %s: top level is not a JSON object", path)
        return None

    contribs: list[dict] = []

    if is_bundle(doc):
        for s in doc.get("sources") or []:
            eul = s.get("envelope_ulid")
            if eul:
                sources_by_ulid.setdefault(eul, {
                    "path": s.get("path"), "tool": s.get("tool"),
                    "model": s.get("model"),
                    "paragraph_count": s.get("paragraph_count"),
                    "token_count": s.get("token_count"),
                    "unique_tokens": s.get("unique_tokens"),
                })
        for e in doc.get("lexicon") or []:
            surface = e.get("token") or e.get("canonical") or ""
            if not surface:
                continue
            occ = []
            for p in e.get("provenance") or []:
                occ.append({
                    "envelope_ulid": p.get("envelope_ulid"),
                    "source_ulid": p.get("source_ulid"),
                    # per-source casing: present on new bundles; older bundles fall
                    # back to the entry's elected canonical.
                    "surface": p.get("surface") or e.get("canonical") or surface,
                    "count": int(p.get("count") or 0),
                    "first_index": p.get("first_index"),
                    "positions": p.get("positions") or [],
                })
            contribs.append({"key": surface.casefold(), "occurrences": occ})
        return contribs

    env = get_envelope(doc)
    if env is None:
        log.warning("skipping %s: no lexicon found (run doc-envelope --lexicon, "
                    "or pos-annotate which carries it through)", path)
        return None
    eul = env.get("ulid") or f"file:{path}"
    sources_by_ulid.setdefault(eul, {
        "path": str(path), "tool": doc.get("tool"),
        "model": (doc.get("model") or {}).get("name"),
        "paragraph_count": env.get("paragraph_count"),
        "token_count": env.get("token_count"),
        "unique_tokens": env.get("unique_tokens"),
    })
    for le in env.get("lexicon") or []:
        surface = le.get("token") or le.get("canonical") or ""
        if not surface:
            continue
        contribs.append({
            "key": surface.casefold(),
            "occurrences": [{
                "envelope_ulid": eul,
                "source_ulid": le.get("ulid"),
                "surface": le.get("canonical") or surface,
                "count": int(le.get("count") or 0),
                "first_index": le.get("first_index"),
                "positions": le.get("positions") or [],
            }],
        })
    return contribs


# --------------------------------------------------------------------------- #
# Merge: unify the contributions, token-level dedup, full provenance.
# --------------------------------------------------------------------------- #
def merge(contributions: list[dict], src_index: dict, *,
          keep_positions: bool) -> list[dict]:
    """Collapse every contribution into one entry per casefolded token.

    Each unified entry ELECTS exactly ONE canonical `ulid` from the source-minted
    type ULIDs — the one from its EARLIEST source envelope (ULIDs sort by time),
    tie-broken by first_index — and reorganizes every reference under it. `count`
    is the per-source sum and `provenance` carries one record per originating
    envelope, each keeping that source's own `source_ulid` as a trace-back alias.
    Occurrences are deduped by (envelope_ulid, source_ulid) so re-bundling the same
    source is idempotent; election by envelope ULID makes the merge associative and
    order-independent — bundle(bundle(a,b),c) == bundle(a,b,c). `src_index` maps an
    envelope ULID to its assigned source_id."""
    unified: dict[str, dict] = {}
    for c in contributions:
        key = c["key"]
        ent = unified.get(key)
        if ent is None:
            ent = unified[key] = {
                "token": key,
                "ulid": None,
                "count": 0,
                "prov": {},          # (envelope_ulid, source_ulid) -> record
                "_order": None,      # (envelope_ulid, first_index) of the elected
            }
        for o in c["occurrences"]:
            pk = (o["envelope_ulid"], o["source_ulid"])
            if pk in ent["prov"]:
                continue  # idempotent: same source occurrence already counted
            rec = {
                "source_id": src_index.get(o["envelope_ulid"]),
                "envelope_ulid": o["envelope_ulid"],
                "source_ulid": o["source_ulid"],
                "surface": o["surface"],
                "count": o["count"],
                "first_index": o["first_index"],
            }
            if keep_positions:
                rec["positions"] = o["positions"]
            ent["prov"][pk] = rec
            ent["count"] += o["count"]
            # Elect the canonical ID from the EARLIEST source envelope (ULIDs sort
            # by time). The canonical SURFACE is decided later from the deduped
            # provenance, so it survives re-bundling (per-envelope casing does not).
            order = (o["envelope_ulid"] or "", o["first_index"] or 0)
            if ent["_order"] is None or order < ent["_order"]:
                ent["_order"] = order
                ent["ulid"] = o["source_ulid"]

    out = []
    for token in sorted(unified):
        ent = unified[token]
        prov = sorted(ent["prov"].values(),
                      key=lambda r: (r["source_id"] is None, r["source_id"]))
        # Variant distribution derived from the deduped provenance — so it is the
        # same however the sources were grouped into (overlapping) bundles.
        variants = Counter()
        for r in prov:
            variants[r["surface"]] += r["count"]
        out.append({
            "ulid": ent["ulid"],            # the elected canonical ID for this token
            "slug": slug(ent["token"]),     # IRI-friendly handle (not an identity)
            "token": ent["token"],
            "canonical": dominant_surface(variants, ent["token"]),
            "count": ent["count"],
            "doc_frequency": len(prov),
            "surface_variants": dict(_variant_order(variants)),
            "provenance": prov,
        })
    return out


def _variant_order(variants: Counter) -> list[tuple[str, int]]:
    """Deterministic ordering of surface variants: by count desc, then surface."""
    return sorted(variants.items(), key=lambda kv: (-kv[1], kv[0]))


def dominant_surface(variants: Counter, fallback: str) -> str:
    """The single canonical surface: the most common casing, ties broken by the
    surface string. A pure function of the aggregated variants, so it is the same
    however the sources were grouped into (nested) bundles."""
    ordered = _variant_order(variants)
    return ordered[0][0] if ordered else fallback


# --------------------------------------------------------------------------- #
# Rendering
# --------------------------------------------------------------------------- #
def build_bundle(sources: list[dict], lexicon: list[dict], args) -> dict:
    shared = sum(1 for e in lexicon if e["doc_frequency"] > 1)
    return {
        "tool": TOOL,
        "run_id": RUN_ID,
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "dedup": {
            "unit": "token (type-level)",
            "key": "casefolded surface (doc-envelope token)",
            "min_count": args.min_count,
        },
        "counts": {
            "sources": len(sources),
            "total_tokens": sum(int(s.get("token_count") or 0) for s in sources),
            "unique_types": len(lexicon),
            "shared_types": shared,
        },
        "sources": sources,
        "lexicon": lexicon,
    }


def write_lexicon_csv(path: Path, lexicon: list[dict]) -> None:
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["ulid", "slug", "token", "canonical", "count", "doc_frequency",
                    "source_ids", "surface_variants"])
        for e in lexicon:
            src_ids = "|".join(str(p["source_id"]) for p in e["provenance"])
            variants = "|".join(f"{k}:{v}" for k, v in e["surface_variants"].items())
            w.writerow([e["ulid"], e["slug"], e["token"], e["canonical"], e["count"],
                        e["doc_frequency"], src_ids, variants])


def write_provenance_csv(path: Path, lexicon: list[dict]) -> None:
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["ulid", "token", "source_id", "envelope_ulid", "source_ulid",
                    "surface", "count", "first_index", "positions"])
        for e in lexicon:
            for p in e["provenance"]:
                pos = " ".join(str(x) for x in p.get("positions", []))
                w.writerow([e["ulid"], e["token"], p["source_id"],
                            p["envelope_ulid"], p["source_ulid"], p.get("surface"),
                            p["count"], p.get("first_index"), pos])


def render_summary_md(bundle: dict) -> str:
    c = bundle["counts"]
    lines = [
        f"# {TOOL} — unified lexicon over {c['sources']} document(s)",
        "",
        f"- Run id: `{bundle['run_id']}`",
        f"- Dedup: {bundle['dedup']['key']} (token-level)",
        "",
        "## Counts",
        "",
        "| metric | value |",
        "| --- | ---: |",
        f"| source documents | {c['sources']:,} |",
        f"| total tokens (corpus) | {c['total_tokens']:,} |",
        f"| unique types (unified) | {c['unique_types']:,} |",
        f"| types shared across >1 source | {c['shared_types']:,} |",
        "",
        "## Sources",
        "",
        "| id | envelope ULID | tokens | unique | path |",
        "| ---: | --- | ---: | ---: | --- |",
    ]
    for s in bundle["sources"]:
        lines.append(f"| {s['source_id']} | `{s['envelope_ulid']}` | "
                     f"{s['token_count'] or 0:,} | {s['unique_tokens'] or 0:,} | "
                     f"{s['path']} |")
    lines += ["", "## Most frequent shared types", "",
              "| token | count | docs | sources |", "| --- | ---: | ---: | --- |"]
    shared = [e for e in bundle["lexicon"] if e["doc_frequency"] > 1]
    shared.sort(key=lambda e: (-e["count"], e["token"]))
    for e in shared[:25]:
        src_ids = ",".join(str(p["source_id"]) for p in e["provenance"])
        lines.append(f"| {e['canonical']} | {e['count']:,} | "
                     f"{e['doc_frequency']} | {src_ids} |")
    if not shared:
        lines.append("| _(no token appears in more than one source)_ | | | |")
    lines.append("")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=TOOL,
        description="Merge many doc-envelope lexicons into one provenance-rich bundle.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("sources", nargs="+", metavar="FILE|DIR",
                   help="pos-annotate/doc-envelope documents (or run dirs) to merge.")
    p.add_argument("--min-count", type=int, default=1,
                   help="Drop unified entries whose total count is below N.")
    p.add_argument("--sort", choices=("count", "token"), default="count",
                   help="Order of the unified lexicon.")
    p.add_argument("--no-positions", action="store_true",
                   help="Omit per-source position lists from provenance.")
    p.add_argument("-o", "--output", type=Path, default=None,
                   help="Output directory. Defaults under var/out/lexicon-bundle/<run-id>/.")
    p.add_argument("--stdout", action="store_true",
                   help="Write bundle.json to stdout (no files written).")
    return p


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)

    sources_by_ulid: dict[str, dict] = {}
    contributions: list[dict] = []
    inputs = 0
    for arg in args.sources:
        try:
            path = resolve_path(arg)
        except FileNotFoundError as exc:
            log.warning("%s", exc)
            continue
        contribs = read_contributions(path, sources_by_ulid)
        if contribs is not None:
            contributions.extend(contribs)
            inputs += 1

    if not sources_by_ulid:
        log.error("no usable input: no document carried a non-empty lexicon")
        return 1

    # Assign a stable source_id per originating envelope (sorted by ULID = by time).
    ordered_ulids = sorted(sources_by_ulid)
    src_index = {eul: i for i, eul in enumerate(ordered_ulids)}
    sources = [dict(source_id=i, envelope_ulid=eul, **sources_by_ulid[eul])
               for i, eul in enumerate(ordered_ulids)]
    log.info("loaded %d input(s) covering %d source envelope(s)",
             inputs, len(sources))

    lexicon = merge(contributions, src_index, keep_positions=not args.no_positions)
    if args.min_count > 1:
        before = len(lexicon)
        lexicon = [e for e in lexicon if e["count"] >= args.min_count]
        log.info("dropped %d entries below --min-count %d",
                 before - len(lexicon), args.min_count)

    if args.sort == "token":
        lexicon.sort(key=lambda e: e["token"])
    else:
        lexicon.sort(key=lambda e: (-e["count"], e["token"]))

    bundle = build_bundle(sources, lexicon, args)
    c = bundle["counts"]
    log.info("unified %d tokens -> %d types (%d shared across sources)",
             c["total_tokens"], c["unique_types"], c["shared_types"])

    if args.stdout:
        sys.stdout.write(json.dumps(bundle, ensure_ascii=False, indent=2) + "\n")
        return 0

    out_dir = args.output or run_out_dir()
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "bundle.json").write_text(
        json.dumps(bundle, ensure_ascii=False, indent=2), encoding="utf-8")
    write_lexicon_csv(out_dir / "lexicon.csv", lexicon)
    write_provenance_csv(out_dir / "provenance.csv", lexicon)
    (out_dir / "summary.md").write_text(render_summary_md(bundle), encoding="utf-8")

    print(out_dir)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        log.warning("aborted")
        raise SystemExit(130)
