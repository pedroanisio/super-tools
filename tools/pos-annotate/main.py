#!/usr/bin/env python3
"""
pos-annotate — add a POS / NER / noun-phrase layer to a doc-envelope document.

`doc-envelope` gives every paragraph (and optionally every token) a stable,
sortable address: ``<ULID>/<paragraph>`` and ``<ULID>/<paragraph>/<token>``.
This tool takes that envelope and runs spaCy over each paragraph's text, then
hangs a linguistic annotation off those SAME addresses:

  - POS : every token's coarse Universal POS (NOUN, VERB, ...), fine-grained
          tag (NN, VBD, ...), lemma, character offsets, and its dependency
          relation (``dep``) plus the ``head`` token's address — each token
          carries the ``<ULID>/<paragraph>/<token>`` address doc-envelope
          --tokens mints, so the two views (and the parse tree) line up exactly.
          Because tokens carry ``dep``/``head``, a model WITH a dependency parser
          is required whenever the per-token list is emitted.
  - NER : every named entity (PERSON, ORG, GPE, DATE, MONEY, ...) with label,
          a human description, and its character span within the paragraph.
  - NKP : noun (key) phrases — spaCy's noun_chunks — the headword-bearing noun
          spans, the usual unit for keyword / key-phrase extraction.

Per-paragraph annotations roll up into document-level ``pos_counts``,
``tag_counts``, ``entity_counts`` and a deduped ``unique_entities`` map, so the
output is both a fine-grained, addressable layer AND a corpus summary.

It is a sibling to `doc-envelope` (which addresses the paragraphs) and
`nlp-extract` (which runs the same spaCy pass over a *URL's* flat text). The
difference here: structure-preserving, address-anchored, paragraph by paragraph.

super-tools conventions
-----------------------
- Diagnostics -> stderr (Python ``logging``; level via ``ST_LOG_LEVEL``). The one
  line on stdout is data: the output directory path (or, with --stdout, the JSON).
- Output lands run-stamped under ``var/out/pos-annotate/<run-id>/``
  (``ST_VAR`` / ``ST_RUN_ID`` from the launcher): annotated.json, tokens.csv,
  entities.csv, summary.md.

Dependencies
------------
    pip install spacy spacy-transformers
    python -m spacy download en_core_web_trf     # default: RoBERTa transformer (accurate)
    python -m spacy download en_core_web_sm      # fast fallback if trf isn't installed
    # GPU is used automatically when available (cupy matching your CUDA).

Exit codes
----------
    0    annotated
    4    no usable input document (bad JSON / no paragraphs with text)
    3    the spaCy model is not installed (message says how to get it)
    130  interrupted
"""

from __future__ import annotations

# MANPAGE >>>
# NAME
#     pos-annotate — add a POS / NER / noun-phrase layer to a doc-envelope document
# NEEDS
#     binary: python3; spaCy packages and language model; credential: none; service: none.
# SYNOPSIS
#     pos-annotate [FILE | -] [--model NAME] [--separator SEP] [--token-pad WIDTH]
#                  [--no-tokens] [--no-entities] [--no-noun-phrases]
#                  [-o DIR] [--stdout]
# DESCRIPTION
#     Reads a doc-envelope JSON document (FILE, or stdin) — an object with a
#     `paragraphs` array whose items each carry an `address` and `text` — and runs
#     spaCy over every paragraph to produce a structure-preserving linguistic
#     annotation. The default model is the accurate RoBERTa transformer pipeline
#     en_core_web_trf (falling back to en_core_web_sm if it is not installed); a
#     GPU is used when available.
#
#     For each paragraph it records: every token's coarse Universal POS, fine
#     grained tag, lemma, character offsets, dependency relation (dep) and the
#     address of its head token — each token addressed <ULID>/<paragraph>/<token>
#     exactly as `doc-envelope --tokens` would; every named entity (label,
#     description, span); and every noun-phrase chunk (the "NKP" / key-phrase
#     layer). Emitting tokens therefore requires a model with a dependency parser.
#     These roll up into document-level pos_counts,
#     tag_counts, entity_counts and a deduped unique_entities map, with
#     self-documenting legends. The original envelope fields (ulid, counts,
#     lexicon, ...) are carried through untouched.
#
#     Output lands run-stamped under var/out/pos-annotate/<run-id>/
#     (annotated.json, tokens.csv, entities.csv, summary.md); the directory path
#     is printed on stdout, diagnostics on stderr.
# OPTIONS
#     --model NAME        spaCy model (default: en_core_web_trf, the transformer
#                         pipeline; falls back to en_core_web_sm if not installed)
#     --separator SEP     token-address separator (default: inferred from the
#                         envelope addresses, else '/')
#     --token-pad WIDTH   zero-pad width for the per-paragraph token sequence
#                         (default: inferred from the paragraph's token count)
#     --no-tokens         omit the per-token list (keep entities, phrases, counts)
#     --no-entities       skip named-entity recognition
#     --no-noun-phrases   skip noun-phrase (noun_chunks) extraction
#     -o, --output DIR    output directory (default under var/out/pos-annotate/<run-id>/)
#     --stdout            write annotated.json to stdout instead of the dir path
# ENVIRONMENT
#     ST_VAR, ST_RUN_ID, ST_LOG_LEVEL — set by the launcher.
# EXIT STATUS
#     0    annotated
#     1    dependency missing (spaCy missing)
#     2    usage error (bad option, missing argument, invalid value)
#     3    model not installed
#     4    no usable input
#     130  interrupted
# KEYWORDS
#     nlp spacy pos part-of-speech tagging ner named-entity noun-phrase noun-chunk
#     key-phrase keyword lemma tokenize dependency dep head parse-tree syntax
#     doc-envelope address ulid paragraph annotate enrich layer linguistics
#     transformer roberta en-core-web-trf
# SEE ALSO
#     doc-envelope - nlp-extract - txt-to-rdf - st-man
# MANPAGE <<<

import argparse
import csv
import json
import logging
import os
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

# ---------------------------------------------------------------------------
# super-tools runtime: var/ output, per-run id, stderr logging.
# ST_VAR / ST_RUN_ID are set by the launcher; fall back for direct invocation.
# ---------------------------------------------------------------------------
TOOL = "pos-annotate"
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

DEFAULT_MODEL = "en_core_web_trf"   # most accurate: a RoBERTa transformer pipeline
FALLBACK_MODEL = "en_core_web_sm"   # fast CNN model, used if the default isn't installed
_GPU_ACTIVE = False  # set by load_model(): True when a CUDA GPU (via cupy) is in use


def run_out_dir() -> Path:
    """Created, run-stamped output dir: var/out/pos-annotate/<run-id>/."""
    d = VAR / "out" / TOOL / RUN_ID
    d.mkdir(parents=True, exist_ok=True)
    return d


# --------------------------------------------------------------------------- #
# Input — a doc-envelope JSON from a file or stdin.
# --------------------------------------------------------------------------- #
def load_envelope(args: argparse.Namespace) -> tuple[dict, dict]:
    """Read the envelope JSON -> (document, provenance-meta)."""
    src = args.source
    if src in (None, "-"):
        if src is None and sys.stdin.isatty():
            raise ValueError("no FILE given and stdin is a terminal")
        raw = sys.stdin.read()
        meta = {"source": "stdin"}
    else:
        p = Path(src)
        if not p.exists():
            raise FileNotFoundError(f"no such file: {src}")
        raw = p.read_text(encoding="utf-8", errors="replace")
        meta = {"source": "file", "path": str(p)}
    try:
        doc = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"input is not valid JSON: {exc}") from exc
    if not isinstance(doc, dict):
        raise ValueError("input JSON must be an object (a doc-envelope document)")
    return doc, meta


def extract_paragraphs(doc: dict) -> list[dict]:
    """Pull the addressable paragraphs out of a doc-envelope (or tolerant variants).

    Accepts the canonical doc-envelope shape (``paragraphs: [{address, text}]``)
    and a couple of lenient fallbacks so it still does something useful on
    near-misses. Returns a list of {address, index, text}.
    """
    paras = doc.get("paragraphs")
    out: list[dict] = []
    if isinstance(paras, list):
        for i, p in enumerate(paras, start=1):
            if not isinstance(p, dict):
                continue
            text = p.get("text")
            if not isinstance(text, str) or not text.strip():
                continue
            out.append({
                "address": p.get("address") or str(p.get("index", i)),
                "index": p.get("index", i),
                "text": text,
            })
    return out


def infer_separator(paragraphs: list[dict], override: str | None) -> str:
    """Token-address separator: explicit override, else inferred from addresses."""
    if override:
        return override
    for p in paragraphs:
        addr = p["address"]
        # doc-envelope addresses look like 01J.../0001 — the char after the
        # 26-char ULID is the separator.
        if len(addr) > 26 and not addr[26].isalnum():
            return addr[26]
        for sep in ("/", "-", ":", "."):
            if sep in addr:
                return sep
    return "/"


# --------------------------------------------------------------------------- #
# NLP — load the model, run POS + NER + noun phrases per paragraph.
# --------------------------------------------------------------------------- #
class ModelMissing(RuntimeError):
    """Raised when the requested spaCy model is not installed."""


def parser_required(*, include_tokens: bool, do_noun_phrases: bool) -> bool:
    """The dependency parser is needed whenever we emit token `dep`/`head` (the
    per-token list) OR noun phrases (spaCy `noun_chunks` derive from the parse)."""
    return include_tokens or do_noun_phrases


def load_model(name: str, *, need_parser: bool):
    """Load a spaCy model. Noun_chunks needs the parser; POS/NER do not."""
    try:
        import spacy
    except ImportError:
        sys.exit("Missing dependency 'spacy'. Install with: "
                 "pip install -r requirements.txt")
    global _GPU_ACTIVE
    try:
        _GPU_ACTIVE = bool(spacy.prefer_gpu())
    except Exception:
        _GPU_ACTIVE = False
    # The parser is the slowest component; only load it when noun phrases are
    # requested. A rule-based sentencizer still gives sentence counts cheaply.
    exclude = [] if need_parser else ["parser"]
    try:
        nlp = spacy.load(name, exclude=exclude)
    except OSError as exc:
        raise ModelMissing(name) from exc
    if "senter" not in nlp.pipe_names and "sentencizer" not in nlp.pipe_names:
        nlp.add_pipe("sentencizer")
    return nlp


def annotate_paragraph(para: dict, doc, *, separator: str, token_pad: int | None,
                       include_tokens: bool, do_entities: bool,
                       do_noun_phrases: bool, agg: dict) -> dict:
    """Annotate one paragraph's spaCy Doc; mutate the aggregate counters in `agg`."""
    import spacy  # for spacy.explain

    base = para["address"]
    # Auto-pad the token sequence to the paragraph's own token count, matching
    # doc-envelope's per-paragraph zero-padding behaviour.
    n_tok_est = sum(1 for t in doc if not t.is_space)
    pad = token_pad if token_pad else max(4, len(str(max(n_tok_est, 1))))

    # First pass: assign an address to every non-space token, keyed by the spaCy
    # doc index. The address `seq` skips whitespace and is re-counted per
    # paragraph, so `tok.head.i` (a full-doc index) CANNOT index it directly — we
    # resolve `head` through this map instead. Heads are never whitespace, so
    # every non-root head resolves; a root token points at its own address.
    addr_by_i: dict[int, str] = {}
    seq = 0
    for tok in doc:
        if tok.is_space:
            continue
        seq += 1
        addr_by_i[tok.i] = f"{base}{separator}{seq:0{pad}d}"

    tokens: list[dict] = []
    seq = 0
    for tok in doc:
        if tok.is_space:
            continue
        seq += 1
        agg["pos"][tok.pos_] += 1
        agg["tag"][tok.tag_] += 1
        if include_tokens:
            address = addr_by_i[tok.i]
            tokens.append({
                "address": address,
                "i": seq,
                "text": tok.text,
                "lemma": tok.lemma_,
                "pos": tok.pos_,            # coarse Universal POS
                "tag": tok.tag_,            # fine-grained (e.g. Penn Treebank)
                "dep": tok.dep_.lower(),    # dependency relation to the head
                # head as an emitted token address (root -> own address); resolved
                # through addr_by_i so the whitespace-skipping numbering lines up.
                "head": addr_by_i.get(tok.head.i, address),
                "start": tok.idx,
                "end": tok.idx + len(tok.text),
                "is_stop": tok.is_stop,
                "is_alpha": tok.is_alpha,
                "is_punct": tok.is_punct,
                "like_num": tok.like_num,
                "ent_type": tok.ent_type_ or None,
            })

    entities: list[dict] = []
    if do_entities:
        for ent in doc.ents:
            agg["ent"][ent.label_] += 1
            agg["unique"].setdefault(ent.label_, Counter())[ent.text] += 1
            entities.append({
                "text": ent.text,
                "label": ent.label_,
                "description": spacy.explain(ent.label_),
                "start": ent.start_char,
                "end": ent.end_char,
            })

    noun_phrases: list[dict] = []
    if do_noun_phrases:
        for chunk in doc.noun_chunks:
            agg["np"][chunk.root.lemma_.lower()] += 1
            noun_phrases.append({
                "text": chunk.text,
                "root": chunk.root.text,
                "root_lemma": chunk.root.lemma_,
                "root_pos": chunk.root.pos_,
                "start": chunk.start_char,
                "end": chunk.end_char,
            })

    out = {
        "address": base,
        "index": para["index"],
        "text": para["text"],
        "counts": {
            "tokens": seq,
            "entities": len(entities),
            "noun_phrases": len(noun_phrases),
        },
    }
    if include_tokens:
        out["tokens"] = tokens
    if do_entities:
        out["entities"] = entities
    if do_noun_phrases:
        out["noun_phrases"] = noun_phrases
    return out


def annotate(paragraphs: list[dict], nlp, *, separator: str, token_pad: int | None,
             include_tokens: bool, do_entities: bool, do_noun_phrases: bool) -> dict:
    """Run the pipeline over every paragraph and assemble the annotation layer."""
    import spacy

    agg = {
        "pos": Counter(), "tag": Counter(), "ent": Counter(),
        "np": Counter(), "unique": {},
    }
    # nlp.pipe batches the (often many) short paragraphs efficiently — a big win
    # for the transformer model. Keep texts and metas aligned.
    texts = [p["text"] for p in paragraphs]
    longest = max((len(t) for t in texts), default=0)
    if longest + 1 > nlp.max_length:
        nlp.max_length = longest + 1
        log.warning("raised model max_length to %d for a long paragraph", nlp.max_length)

    annotated: list[dict] = []
    for para, sdoc in zip(paragraphs, nlp.pipe(texts)):
        annotated.append(annotate_paragraph(
            para, sdoc, separator=separator, token_pad=token_pad,
            include_tokens=include_tokens, do_entities=do_entities,
            do_noun_phrases=do_noun_phrases, agg=agg))

    unique = agg["unique"]
    result: dict = {
        "annotation_counts": {
            "paragraphs": len(annotated),
            "tokens": sum(agg["pos"].values()),
            "entities": sum(agg["ent"].values()),
            "unique_entities": sum(len(c) for c in unique.values()),
            "noun_phrases": sum(agg["np"].values()),
            "pos_tags": len(agg["pos"]),
            "entity_labels": len(agg["ent"]),
        },
        "pos_counts": dict(agg["pos"].most_common()),
        "tag_counts": dict(agg["tag"].most_common()),
        "entity_counts": dict(agg["ent"].most_common()),
        "unique_entities": {
            label: [{"text": t, "count": n} for t, n in c.most_common()]
            for label, c in sorted(unique.items())
        },
        "top_noun_phrases": [
            {"lemma": w, "count": n} for w, n in agg["np"].most_common(50)
        ],
        "legend": {
            "pos": {p: spacy.explain(p) for p in agg["pos"]},
            "tag": {t: spacy.explain(t) for t in agg["tag"]},
            "entity": {l: spacy.explain(l) for l in agg["ent"]},
        },
        "paragraphs": annotated,
    }
    return result


# --------------------------------------------------------------------------- #
# Output rendering
# --------------------------------------------------------------------------- #
# Heavy per-paragraph layers we relocate under `annotation`; everything else in
# the source envelope (ulid, lexicon, original paragraph list, ...) carries
# through untouched at the top level.
_ANNOTATION_KEYS = (
    "annotation_counts", "pos_counts", "tag_counts", "entity_counts",
    "unique_entities", "top_noun_phrases", "legend", "paragraphs",
)


def build_document(envelope: dict, source_meta: dict, analysis: dict,
                   model_meta: dict) -> dict:
    """Carry the source envelope through and graft the annotation under one key."""
    passthrough = {k: v for k, v in envelope.items() if k != "paragraphs"}
    doc: dict = {
        "tool": TOOL,
        "run_id": RUN_ID,
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": source_meta,
        "model": model_meta,
        "envelope": passthrough,
        "annotation": {k: analysis[k] for k in _ANNOTATION_KEYS},
    }
    return doc


def write_tokens_csv(path: Path, paragraphs: list[dict]) -> None:
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["address", "text", "lemma", "pos", "tag", "start", "end"])
        for p in paragraphs:
            for t in p.get("tokens", []):
                w.writerow([t["address"], t["text"], t["lemma"], t["pos"],
                            t["tag"], t["start"], t["end"]])


def write_entities_csv(path: Path, paragraphs: list[dict]) -> None:
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["paragraph_address", "text", "label", "description", "start", "end"])
        for p in paragraphs:
            for e in p.get("entities", []):
                w.writerow([p["address"], e["text"], e["label"],
                            e["description"] or "", e["start"], e["end"]])


def render_summary_md(doc: dict) -> str:
    """A human-readable digest of the annotation."""
    ann = doc["annotation"]
    c = ann["annotation_counts"]
    env = doc["envelope"]
    legend = ann["legend"]
    src = doc["source"]
    lines = [
        f"# pos-annotate — {src.get('path') or src.get('source')}",
        "",
        f"- Run id: `{doc['run_id']}`",
        f"- Generated: {doc['generated_at_utc']}",
        f"- Envelope ULID: `{env.get('ulid', '—')}`",
        f"- Model: {doc['model'].get('name')} "
        f"(v{doc['model'].get('version', '?')}, spaCy {doc['model'].get('spacy_version', '?')}, "
        f"{doc['model'].get('device', '?')})",
        "",
        "## Counts",
        "",
        "| metric | value |",
        "| --- | ---: |",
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

    lines += ["", "## Named entities by label", "",
              "| label | description | total | unique |",
              "| --- | --- | ---: | ---: |"]
    for label, n in ann["entity_counts"].items():
        uniq = len(ann["unique_entities"].get(label, []))
        lines.append(f"| {label} | {legend['entity'].get(label) or '—'} | {n:,} | {uniq} |")
    if not ann["entity_counts"]:
        lines.append("| — | (no entities found) | 0 | 0 |")

    lines += ["", "## Top noun phrases (by head lemma)", ""]
    if ann["top_noun_phrases"]:
        lines += ["| head lemma | count |", "| --- | ---: |"]
        for np in ann["top_noun_phrases"][:25]:
            lines.append(f"| {np['lemma']} | {np['count']:,} |")
    else:
        lines.append("_None found._")
    lines.append("")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=TOOL,
        description="Add a POS / NER / noun-phrase layer to a doc-envelope document.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("source", nargs="?", default=None,
                   help="doc-envelope JSON file, or '-' for stdin "
                        "(default: read stdin if piped).")
    p.add_argument("--model", default=None,
                   help=f"spaCy model to load (default: {DEFAULT_MODEL}, "
                        f"falling back to {FALLBACK_MODEL} if not installed).")
    p.add_argument("--separator", default=None,
                   help="Token-address separator (default: inferred from the "
                        "envelope addresses, else '/').")
    p.add_argument("--token-pad", type=int, default=None,
                   help="Zero-pad width for the token sequence "
                        "(default: inferred per paragraph).")
    p.add_argument("--no-tokens", action="store_true",
                   help="Omit the per-token list (keep entities, phrases, counts).")
    p.add_argument("--no-entities", action="store_true",
                   help="Skip named-entity recognition.")
    p.add_argument("--no-noun-phrases", action="store_true",
                   help="Skip noun-phrase (noun_chunks) extraction.")
    p.add_argument("-o", "--output", type=Path, default=None,
                   help="Output directory. Defaults under var/out/pos-annotate/<run-id>/.")
    p.add_argument("--stdout", action="store_true",
                   help="Write annotated.json to stdout instead of printing the dir path.")
    return p


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)

    try:
        envelope, source_meta = load_envelope(args)
    except KeyboardInterrupt:
        log.warning("aborted")
        return 130
    except (FileNotFoundError, ValueError) as exc:
        log.error("%s", exc)
        return 4

    paragraphs = extract_paragraphs(envelope)
    if not paragraphs:
        log.error("no paragraphs with text found (expected a doc-envelope object "
                  "with a 'paragraphs' array of {address, text})")
        return 4
    log.info("loaded %d paragraphs from %s",
             len(paragraphs), source_meta.get("path") or source_meta.get("source"))

    separator = infer_separator(paragraphs, args.separator)
    include_tokens = not args.no_tokens
    do_noun_phrases = not args.no_noun_phrases
    need_parser = parser_required(include_tokens=include_tokens,
                                  do_noun_phrases=do_noun_phrases)

    requested = args.model or DEFAULT_MODEL
    log.info("loading model %s ...", requested)
    chosen = requested
    try:
        nlp = load_model(requested, need_parser=need_parser)
    except ModelMissing:
        py = sys.executable
        if args.model is None and requested != FALLBACK_MODEL:
            log.warning("model '%s' not installed; falling back to '%s' "
                        "(get the default with: %s -m spacy download %s)",
                        requested, FALLBACK_MODEL, py, requested)
            try:
                nlp = load_model(FALLBACK_MODEL, need_parser=need_parser)
                chosen = FALLBACK_MODEL
            except ModelMissing:
                log.error("neither '%s' nor '%s' is installed. Get one with:\n"
                          "    %s -m spacy download %s", requested, FALLBACK_MODEL,
                          py, requested)
                return 3
        else:
            log.error("spaCy model '%s' is not installed. Get it with:\n"
                      "    %s -m spacy download %s", requested, py, requested)
            return 3

    # Tokens now carry `dep`/`head`, which require the dependency parse. A model
    # without a parser cannot honor that contract, so fail loudly rather than emit
    # half-populated token records.
    if include_tokens and "parser" not in nlp.pipe_names:
        log.error("model '%s' has no dependency parser; cannot emit token "
                  "dep/head. Use a model with a parser (e.g. %s) or pass "
                  "--no-tokens.", chosen, FALLBACK_MODEL)
        return 3

    # noun_chunks also needs the parser; if it is somehow absent (only possible
    # now when --no-tokens drops the token-driven requirement), degrade instead.
    if do_noun_phrases and "parser" not in nlp.pipe_names:
        log.warning("model '%s' has no parser; disabling noun-phrase extraction", chosen)
        do_noun_phrases = False

    model_meta = {
        "name": chosen,
        "version": nlp.meta.get("version"),
        "spacy_version": nlp.meta.get("spacy_version"),
        "lang": nlp.meta.get("lang"),
        "pipeline": nlp.pipe_names,
        "device": "gpu" if _GPU_ACTIVE else "cpu",
    }
    log.info("model %s ready on %s", chosen, model_meta["device"])

    log.info("annotating %d paragraphs ...", len(paragraphs))
    try:
        analysis = annotate(
            paragraphs, nlp, separator=separator, token_pad=args.token_pad,
            include_tokens=include_tokens, do_entities=not args.no_entities,
            do_noun_phrases=do_noun_phrases)
    except KeyboardInterrupt:
        log.warning("aborted")
        return 130

    doc = build_document(envelope, source_meta, analysis, model_meta)

    out_dir = args.output or run_out_dir()
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "annotated.json"
    json_path.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    write_tokens_csv(out_dir / "tokens.csv", analysis["paragraphs"])
    write_entities_csv(out_dir / "entities.csv", analysis["paragraphs"])
    (out_dir / "summary.md").write_text(render_summary_md(doc), encoding="utf-8")

    c = analysis["annotation_counts"]
    log.info("%d tokens, %d entities (%d unique), %d noun phrases across %d POS tags",
             c["tokens"], c["entities"], c["unique_entities"],
             c["noun_phrases"], c["pos_tags"])

    if args.stdout:
        sys.stdout.write(json.dumps(doc, ensure_ascii=False, indent=2) + "\n")
        log.info("wrote artifacts to %s", out_dir)
    else:
        print(out_dir)  # data on stdout: the dir of artifacts we produced
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
