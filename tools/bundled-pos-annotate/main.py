#!/usr/bin/env python3
"""
bundled-pos-annotate — annotate MANY doc-envelopes at once into one merged layer.

`pos-annotate` annotates a single doc-envelope; `lexicon-bundle` merges many
documents' lexicons. This tool is the missing fan-in for the annotation layer:
it takes N doc-envelopes (files, directories, or globs — exactly like
lexicon-bundle's inputs), loads the spaCy model ONCE, runs the same POS / NER /
noun-phrase / DEPENDENCY (dep+head) annotation over every paragraph of every
input, and emits ONE merged ``annotated.json`` whose ``annotation.paragraphs``
span all sources. Each paragraph keeps its own ``<ULID>/<paragraph>`` address, so
the documents stay distinguishable and globally addressable, and a ``sources``
manifest records every contributing envelope for trace-back.

Why merge rather than re-run pos-annotate N times: one model load (a big win for
the transformer pipeline), one corpus-wide aggregate (pos/tag/entity counts and
legends across the whole set), and a single artifact that flows straight into
``pos-to-rdf`` (which reads ``annotation.paragraphs`` and the per-token dep/head)
or back into ``lexicon-bundle``.

Inputs may be raw doc-envelopes (``paragraphs:[{address,text}]``) OR prior
pos-annotate outputs (their ``annotation.paragraphs`` still carry the text) — both
are re-annotated from text, so the dep/head layer is always freshly computed. A
``lexicon-bundle`` ``bundle.json`` is also accepted: it has no paragraph text, so
it is expanded to the source envelopes it was built from (``sources[].path``,
resolved relative to the cwd and the bundle's own directory).

super-tools conventions
-----------------------
- Diagnostics -> stderr (Python ``logging``; level via ``ST_LOG_LEVEL``). The one
  line on stdout is data: the output directory path (or, with --stdout, the JSON).
- Output lands run-stamped under ``var/out/bundled-pos-annotate/<run-id>/``:
  annotated.json, tokens.csv, entities.csv, summary.md.

Dependencies
------------
    pip install spacy   # a model WITH a parser is required (dep/head); see pos-annotate
    python -m spacy download en_core_web_sm

Exit codes
----------
    0    bundle annotated
    4    no usable input (no document carried paragraphs with text)
    3    the spaCy model is missing / has no dependency parser
    130  interrupted
"""

from __future__ import annotations

# MANPAGE >>>
# NAME
#     bundled-pos-annotate — annotate many doc-envelopes into one merged annotation
# NEEDS
#     binary: python3; spaCy packages and language model; credential: none; service: none.
# SYNOPSIS
#     bundled-pos-annotate [FILE|DIR ...] [--model NAME] [--separator SEP]
#                          [--token-pad WIDTH] [--no-tokens] [--no-entities]
#                          [--no-noun-phrases] [-o DIR] [--stdout]
# DESCRIPTION
#     Reads N doc-envelope documents (files, directories resolved to annotated.json,
#     or shell globs — the same inputs as lexicon-bundle) and runs spaCy ONCE over
#     every paragraph of every input, producing one merged annotation. For each
#     token it records the coarse Universal POS, fine tag, lemma, char offsets, and
#     its dependency relation (dep) + head token address — so the merged file feeds
#     pos-to-rdf directly. Named entities and noun phrases are recorded per
#     paragraph; corpus-wide pos/tag/entity counts, a deduped unique_entities map,
#     and legends roll up across all sources. A `sources` manifest lists every
#     contributing envelope (path, ULID, paragraph count) for trace-back.
#
#     Inputs may be raw doc-envelopes, prior pos-annotate outputs (text is
#     re-annotated either way), or a lexicon-bundle bundle.json (expanded to the
#     source envelopes it was built from). Emitting tokens requires a parser model.
#
#     Output lands run-stamped under var/out/bundled-pos-annotate/<run-id>/
#     (annotated.json, tokens.csv, entities.csv, summary.md); the directory path is
#     printed on stdout, diagnostics on stderr.
# OPTIONS
#     --model NAME        spaCy model (default: en_core_web_trf, falling back to
#                         en_core_web_sm if not installed)
#     --separator SEP     token-address separator (default: inferred, else '/')
#     --token-pad WIDTH   zero-pad width for the per-paragraph token sequence
#     --no-tokens         omit the per-token list (keep entities, phrases, counts)
#     --no-entities       skip named-entity recognition
#     --no-noun-phrases   skip noun-phrase (noun_chunks) extraction
#     -o, --output DIR    output directory (default under var/out/<tool>/<run-id>/)
#     --stdout            write annotated.json to stdout instead of the dir path
# EXAMPLES
#     bundled-pos-annotate env-*.json
#     bundled-pos-annotate out/*/annotated.json --model en_core_web_sm
#     bundled-pos-annotate a.json b.json --stdout | pos-to-rdf - --ordered
# ENVIRONMENT
#     ST_VAR, ST_RUN_ID, ST_LOG_LEVEL — set by the launcher.
# EXIT STATUS
#     0    annotated
#     1    dependency missing (spaCy missing)
#     2    usage error (bad option, missing argument, invalid value)
#     3    model/parser missing
#     4    no usable input
#     130  interrupted
# KEYWORDS
#     nlp spacy pos ner noun-phrase dependency dep head parse-tree bundle fan-in
#     merge corpus doc-envelope pos-annotate lexicon-bundle pos-to-rdf annotate
# SEE ALSO
#     pos-annotate - lexicon-bundle - doc-envelope - pos-to-rdf - st-man
# MANPAGE <<<

import argparse
import csv
import glob
import importlib.util
import json
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

# ---------------------------------------------------------------------------
# super-tools runtime: var/ output, per-run id, stderr logging.
# ---------------------------------------------------------------------------
TOOL = "bundled-pos-annotate"
VAR = Path(os.environ.get("ST_VAR") or Path(__file__).resolve().parents[2] / "var")
RUN_ID = os.environ.get("ST_RUN_ID") or (
    datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + os.urandom(3).hex()
)
os.environ["ST_RUN_ID"] = RUN_ID

logging.basicConfig(
    level=os.environ.get("ST_LOG_LEVEL", "info").upper(),
    format="%(levelname)s " + TOOL + ": %(message)s",
    stream=sys.stderr,
)
log = logging.getLogger(TOOL)


# ---------------------------------------------------------------------------
# Reuse pos-annotate's annotation core so the dep/head pipeline stays in sync.
# (Sibling tool, hyphenated dir -> load by path rather than import-by-name.)
# ---------------------------------------------------------------------------
def _load_pos_annotate():
    path = Path(__file__).resolve().parents[1] / "pos-annotate" / "main.py"
    spec = importlib.util.spec_from_file_location("pos_annotate_main", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


PA = _load_pos_annotate()


def run_out_dir() -> Path:
    d = VAR / "out" / TOOL / RUN_ID
    d.mkdir(parents=True, exist_ok=True)
    return d


# --------------------------------------------------------------------------- #
# Input: resolve, load, and extract paragraphs from each contributing document.
# --------------------------------------------------------------------------- #
def resolve_path(arg: str) -> Path:
    """A FILE stays as-is; a DIR resolves to annotated.json inside it (a
    pos-annotate run dir), matching lexicon-bundle. Raise if neither exists."""
    p = Path(arg)
    if p.is_dir():
        cand = p / "annotated.json"
        if cand.exists():
            return cand
        raise FileNotFoundError(f"{arg} is a directory with no annotated.json")
    if p.exists():
        return p
    raise FileNotFoundError(f"no such file: {arg}")


def expand_args(args: list[str]) -> list[str]:
    """Resolve shell-style globs ourselves too, so quoted patterns still work."""
    out: list[str] = []
    for a in args:
        if any(ch in a for ch in "*?[") and not Path(a).exists():
            hits = sorted(glob.glob(a))
            out.extend(hits or [a])  # keep the literal so resolve_path reports it
        else:
            out.append(a)
    return out


def load_doc(path: Path) -> dict:
    raw = path.read_text(encoding="utf-8", errors="replace")
    doc = json.loads(raw)
    if not isinstance(doc, dict):
        raise ValueError("top level is not a JSON object")
    return doc


def is_lexicon_bundle(doc: dict) -> bool:
    """A lexicon-bundle output: tagged with that tool, or carrying a `sources`
    manifest + a provenance-bearing `lexicon` and NO paragraphs/annotation of its
    own (which would make it a doc-envelope / our merged output instead)."""
    if doc.get("tool") == "lexicon-bundle":
        return True
    if doc.get("paragraphs") or doc.get("annotation"):
        return False
    sources, lex = doc.get("sources"), doc.get("lexicon")
    return bool(isinstance(sources, list) and sources
                and isinstance(lex, list) and lex)


def _resolve_source(rel: str, bundle_path: Path) -> Path | None:
    """A bundle records sources by the path seen at bundle time; resolve it
    relative to cwd, then the bundle's own directory (and its parent), so a
    relocated bundle still finds its envelopes."""
    for cand in (Path(rel), bundle_path.parent / rel,
                 bundle_path.parent.parent / rel, Path.cwd() / rel):
        if cand.exists():
            return cand
    return None


def expand_bundle(doc: dict, bundle_path: Path) -> list[Path]:
    """Resolve a lexicon-bundle's `sources[].path` back to source envelopes."""
    out: list[Path] = []
    for s in doc.get("sources", []):
        rel = s.get("path") if isinstance(s, dict) else None
        if not rel:
            continue
        p = _resolve_source(rel, bundle_path)
        if p is None:
            log.warning("bundle source not found: %s (recorded in %s) — re-run "
                        "from where the sources live, or pass them directly",
                        rel, bundle_path.name)
            continue
        out.append(p)
    return out


def resolve_inputs(args: list[str]) -> list[Path]:
    """Resolve args to a flat list of source-envelope paths, expanding any
    lexicon-bundle into the envelopes it was built from."""
    out: list[Path] = []
    for arg in expand_args(args):
        try:
            path = resolve_path(arg)
            doc = load_doc(path)
        except (FileNotFoundError, ValueError) as exc:
            log.warning("skipping %s: %s", arg, exc)
            continue
        except json.JSONDecodeError as exc:
            log.warning("skipping %s: not valid JSON (%s)", arg, exc)
            continue
        if is_lexicon_bundle(doc):
            srcs = expand_bundle(doc, path)
            if not srcs:
                log.warning("skipping %s: lexicon bundle with no resolvable "
                            "sources", arg)
            out.extend(srcs)
        else:
            out.append(path)
    return out


def paragraphs_of(doc: dict) -> tuple[list[dict], dict]:
    """Pull {address, index, text} paragraphs out of either a raw doc-envelope
    (top-level ``paragraphs``) or a prior pos-annotate output
    (``annotation.paragraphs``, whose items still carry the text). Returns
    (paragraphs, source_meta) where source_meta has the envelope ULID + count."""
    if isinstance(doc.get("paragraphs"), list):
        paras = PA.extract_paragraphs(doc)
        ulid = doc.get("ulid")
        kind = "doc-envelope"
    else:
        ann = doc.get("annotation") or {}
        src = ann.get("paragraphs") or []
        paras = []
        for i, p in enumerate(src, start=1):
            if not isinstance(p, dict):
                continue
            text = p.get("text")
            if isinstance(text, str) and text.strip():
                paras.append({"address": p.get("address") or str(i),
                              "index": p.get("index", i), "text": text})
        ulid = (doc.get("envelope") or {}).get("ulid")
        kind = "pos-annotate"
    return paras, {"envelope_ulid": ulid, "paragraph_count": len(paras),
                   "kind": kind}


def collect_inputs(args: list[str]) -> tuple[list[dict], list[dict]]:
    """Resolve every input (expanding lexicon bundles to their source envelopes),
    extract paragraphs, and tag each with its source. Returns
    (all_paragraphs, sources). Bad/empty inputs are skipped with a warning.

    Sources are deduped by envelope ULID (falling back to the resolved path when an
    input carries no ULID), so supplying the same envelope twice — overlapping
    bundles, or a bundle plus one of its sources — does NOT duplicate paragraphs (it
    would otherwise mint colliding <ULID>/<paragraph> addresses and double the
    corpus counts). This mirrors lexicon-bundle's idempotent merge."""
    all_paras: list[dict] = []
    sources: list[dict] = []
    seen: set[str] = set()
    for path in resolve_inputs(args):
        try:
            doc = load_doc(path)
        except (ValueError, json.JSONDecodeError) as exc:
            log.warning("skipping %s: %s", path, exc)
            continue
        paras, meta = paragraphs_of(doc)
        if not paras:
            log.warning("skipping %s: no paragraphs with text", path)
            continue
        key = meta.get("envelope_ulid") or f"path:{path}"
        if key in seen:
            log.info("skipping %s: source %s already included", path, key)
            continue
        seen.add(key)
        sources.append({"source_id": len(sources), "path": str(path), **meta})
        all_paras.extend(paras)
    return all_paras, sources


# --------------------------------------------------------------------------- #
# Output assembly
# --------------------------------------------------------------------------- #
_ANNOTATION_KEYS = (
    "annotation_counts", "pos_counts", "tag_counts", "entity_counts",
    "unique_entities", "top_noun_phrases", "legend", "paragraphs",
)


def build_merged_document(sources: list[dict], analysis: dict,
                          model_meta: dict, options: dict | None = None) -> dict:
    """The merged annotation: one document whose annotation spans every source.
    Unlike pos-annotate there is no single passthrough ``envelope`` — a
    ``sources`` manifest carries per-envelope provenance instead."""
    return {
        "tool": TOOL,
        "run_id": RUN_ID,
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "sources": sources,
        "model": model_meta,
        "options": options or {},
        "annotation": {k: analysis[k] for k in _ANNOTATION_KEYS},
    }


def render_summary_md(doc: dict) -> str:
    ann = doc["annotation"]
    c = ann["annotation_counts"]
    legend = ann["legend"]
    lines = [
        f"# bundled-pos-annotate — {len(doc['sources'])} sources",
        "",
        f"- Run id: `{doc['run_id']}`",
        f"- Generated: {doc['generated_at_utc']}",
        f"- Model: {doc['model'].get('name')} "
        f"(v{doc['model'].get('version', '?')}, spaCy {doc['model'].get('spacy_version', '?')}, "
        f"{doc['model'].get('device', '?')})",
        "",
        "## Sources",
        "",
        "| # | envelope ULID | paragraphs | path |",
        "| ---: | --- | ---: | --- |",
    ]
    for s in doc["sources"]:
        lines.append(f"| {s['source_id']} | `{s.get('envelope_ulid') or '—'}` | "
                     f"{s.get('paragraph_count', 0):,} | {s.get('path', '')} |")
    lines += [
        "",
        "## Corpus counts",
        "",
        "| metric | value |",
        "| --- | ---: |",
        f"| sources | {len(doc['sources']):,} |",
        f"| paragraphs | {c['paragraphs']:,} |",
        f"| tokens | {c['tokens']:,} |",
        f"| entities | {c['entities']:,} |",
        f"| unique entities | {c['unique_entities']:,} |",
        f"| noun phrases | {c['noun_phrases']:,} |",
        "",
        "## Part-of-speech distribution (Universal POS)",
        "",
        "| POS | description | count |",
        "| --- | --- | ---: |",
    ]
    for pos, n in ann["pos_counts"].items():
        lines.append(f"| {pos} | {legend['pos'].get(pos) or '—'} | {n:,} |")
    lines.append("")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Model loading (reuse pos-annotate's loader + fallback semantics)
# --------------------------------------------------------------------------- #
def _load_model_or_exit(requested: str | None, *, need_parser: bool):
    """Returns (nlp, chosen_name) or raises SystemExit-style via (None, code)."""
    chosen = requested or PA.DEFAULT_MODEL
    py = sys.executable
    try:
        return PA.load_model(chosen, need_parser=need_parser), chosen
    except PA.ModelMissing:
        if requested is None and chosen != PA.FALLBACK_MODEL:
            log.warning("model '%s' not installed; falling back to '%s' "
                        "(get the default with: %s -m spacy download %s)",
                        chosen, PA.FALLBACK_MODEL, py, chosen)
            try:
                return PA.load_model(PA.FALLBACK_MODEL, need_parser=need_parser), \
                    PA.FALLBACK_MODEL
            except PA.ModelMissing:
                log.error("neither '%s' nor '%s' is installed. Get one with:\n"
                          "    %s -m spacy download %s", chosen, PA.FALLBACK_MODEL,
                          py, chosen)
                return None, None
        log.error("spaCy model '%s' is not installed. Get it with:\n"
                  "    %s -m spacy download %s", chosen, py, chosen)
        return None, None


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=TOOL,
        description="Annotate many doc-envelopes into one merged annotation.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("inputs", nargs="*",
                   help="doc-envelope JSON files, run dirs, or globs.")
    p.add_argument("--model", default=None,
                   help=f"spaCy model (default: {PA.DEFAULT_MODEL}, falling back "
                        f"to {PA.FALLBACK_MODEL}).")
    p.add_argument("--separator", default=None,
                   help="Token-address separator (default: inferred, else '/').")
    p.add_argument("--token-pad", type=int, default=None,
                   help="Zero-pad width for the token sequence (default: inferred).")
    p.add_argument("--no-tokens", action="store_true",
                   help="Omit the per-token list (keep entities, phrases, counts).")
    p.add_argument("--no-entities", action="store_true",
                   help="Skip named-entity recognition.")
    p.add_argument("--no-noun-phrases", action="store_true",
                   help="Skip noun-phrase (noun_chunks) extraction.")
    p.add_argument("-o", "--output", type=Path, default=None,
                   help="Output directory. Defaults under var/out/<tool>/<run-id>/.")
    p.add_argument("--stdout", action="store_true",
                   help="Write annotated.json to stdout instead of the dir path.")
    return p


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)

    if not args.inputs:
        log.error("no inputs given (pass doc-envelope files, run dirs, or globs)")
        return 4

    try:
        paragraphs, sources = collect_inputs(args.inputs)
    except KeyboardInterrupt:
        log.warning("aborted")
        return 130
    if not paragraphs:
        log.error("no paragraphs with text found across %d input(s)",
                  len(args.inputs))
        return 4
    log.info("loaded %d paragraphs from %d source(s)", len(paragraphs), len(sources))

    separator = PA.infer_separator(paragraphs, args.separator)
    include_tokens = not args.no_tokens
    do_noun_phrases = not args.no_noun_phrases
    need_parser = PA.parser_required(include_tokens=include_tokens,
                                     do_noun_phrases=do_noun_phrases)

    log.info("loading model %s ...", args.model or PA.DEFAULT_MODEL)
    nlp, chosen = _load_model_or_exit(args.model, need_parser=need_parser)
    if nlp is None:
        return 3

    if include_tokens and "parser" not in nlp.pipe_names:
        log.error("model '%s' has no dependency parser; cannot emit token "
                  "dep/head. Use a model with a parser (e.g. %s) or pass "
                  "--no-tokens.", chosen, PA.FALLBACK_MODEL)
        return 3
    if do_noun_phrases and "parser" not in nlp.pipe_names:
        log.warning("model '%s' has no parser; disabling noun-phrase extraction", chosen)
        do_noun_phrases = False

    model_meta = {
        "name": chosen,
        "version": nlp.meta.get("version"),
        "spacy_version": nlp.meta.get("spacy_version"),
        "lang": nlp.meta.get("lang"),
        "pipeline": nlp.pipe_names,
        "device": "gpu" if getattr(PA, "_GPU_ACTIVE", False) else "cpu",
    }
    log.info("model %s ready on %s", chosen, model_meta["device"])

    log.info("annotating %d paragraphs across %d sources ...",
             len(paragraphs), len(sources))
    try:
        analysis = PA.annotate(
            paragraphs, nlp, separator=separator, token_pad=args.token_pad,
            include_tokens=include_tokens, do_entities=not args.no_entities,
            do_noun_phrases=do_noun_phrases)
    except KeyboardInterrupt:
        log.warning("aborted")
        return 130

    options = {"entities_only": False, "no_tokens": args.no_tokens,
               "no_entities": args.no_entities, "no_noun_phrases": args.no_noun_phrases}
    doc = build_merged_document(sources, analysis, model_meta, options)

    out_dir = args.output or run_out_dir()
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "annotated.json").write_text(
        json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    PA.write_tokens_csv(out_dir / "tokens.csv", analysis["paragraphs"])
    PA.write_entities_csv(out_dir / "entities.csv", analysis["paragraphs"])
    (out_dir / "summary.md").write_text(render_summary_md(doc), encoding="utf-8")

    c = analysis["annotation_counts"]
    log.info("%d tokens, %d entities (%d unique), %d noun phrases across %d sources",
             c["tokens"], c["entities"], c["unique_entities"],
             c["noun_phrases"], len(sources))

    if args.stdout:
        sys.stdout.write(json.dumps(doc, ensure_ascii=False, indent=2) + "\n")
        log.info("wrote artifacts to %s", out_dir)
    else:
        print(out_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
