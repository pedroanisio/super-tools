#!/usr/bin/env python3
"""
pos-to-rdf — build an RDF graph of a text's CONTENT from its POS annotation.

Consumes a `pos-annotate` document (annotated.json: tokens with POS tags, named
entities, and noun-phrase chunks, all hung off doc-envelope addresses) and emits
the RDF form of the *original text* — NOT RDF about the tokens. The part-of-speech
layer is the lever, not the subject: noun phrases and named entities become RDF
resources, and the verbs between them become predicates, so the graph asserts what
the prose says about the world.

This is the deterministic, offline counterpart to `txt-to-rdf` (which asks Claude
to read the text and propose triples). Here the triples come from an explainable
Open-Information-Extraction pass over the DEPENDENCY PARSE that pos-annotate
serializes on each token (`dep` + `head`):

  - Mentions = noun-phrase chunks (+ named entities), with leading determiners
    stripped and bare pronouns dropped — these become IRIs typed from their NER
    label (PERSON -> schema:Person, ORG -> schema:Organization, ...) or skos:Concept.
  - Subject = the clause verb's nsubj/nsubjpass (a conj/xcomp/advcl verb with no
    subject of its own inherits the head verb's); object = its dobj/dative/attr/
    oprd or a prepositional object with the preposition folded into the predicate
    ("settle" + "to" -> prop:settle_to). Negation is the `neg` dependency.
  - Passive voice is resolved: agentive ("X was edited by Y") becomes the ACTIVE
    relation (Y edit X); agentless ("X was instituted") keeps X and tags the
    reified statement prop:voice "passive".
  - If the input predates this (tokens carry no `dep`/`head`), it falls back to
    the legacy linear POS heuristic with a warning.

rdflib builds and serializes the graph, so the output is guaranteed well-formed
RDF (Turtle, N-Triples, JSON-LD, or RDF/XML) — never a best-effort string.

super-tools conventions
-----------------------
- Diagnostics -> stderr (Python ``logging``; level via ``ST_LOG_LEVEL``). The one
  line on stdout is data: the output directory path (or, with --stdout, the RDF).
- Output lands run-stamped under ``var/out/pos-to-rdf/<run-id>/``: graph.<ext>,
  triples.json, meta.json, summary.md.

Dependencies
------------
    pip install rdflib

Exit codes
----------
    0    graph built
    1    no usable input (bad JSON / not a pos-annotate document)
    3    a dependency is missing (rdflib)
    130  interrupted
"""

from __future__ import annotations

# MANPAGE >>>
# NAME
#     pos-to-rdf — build an RDF graph of a text's content from its POS annotation
# NEEDS
#     binary: python3; rdflib; credential: none; service: none.
# SYNOPSIS
#     pos-to-rdf [FILE | -] [--format turtle|ntriples|jsonld|xml] [--base IRI]
#                [--entities-only] [--min-len N] [--provenance] [--ordered]
#                [--no-header] [-o DIR] [--stdout]
# DESCRIPTION
#     Reads a pos-annotate document (annotated.json, from FILE or stdin) and emits
#     the RDF form of the ORIGINAL TEXT — the subject-predicate-object content of
#     the prose, not RDF describing the POS tags. Triples are read off the token
#     DEPENDENCY PARSE (dep/head): the clause verb's nsubj is the subject and its
#     dobj/pobj the object. Noun-phrase chunks and named entities become resources
#     (IRIs minted under --base, typed from their NER label or as skos:Concept,
#     with an rdfs:label); verbs become predicates under <base>prop/, with a
#     governed preposition folded in and the `neg` dependency yielding prop:not_*.
#     Passive voice is resolved (agentive -> active relation; agentless ->
#     prop:voice "passive" on the reified statement). Inputs without dep/head fall
#     back to a legacy linear heuristic. rdflib builds/serializes valid RDF.
#
#     Output lands run-stamped under var/out/pos-to-rdf/<run-id>/ (graph.<ext>,
#     triples.json, meta.json, summary.md); the directory path is printed on stdout.
#     With --stdout the serialized graph is written to stdout instead.
# OPTIONS
#     --format KIND      RDF serialization: turtle (default) | ntriples | jsonld | xml
#     --base IRI         base namespace for minted IRIs (default https://faz.ai/kb/).
#                        A trailing / is ensured; predicates live under <base>prop/.
#     --entities-only    only use named entities as resources (skip plain noun
#                        phrases) — fewer, higher-precision triples.
#     --min-len N        drop mentions whose label is shorter than N chars (default 2).
#     --provenance       add prov:wasDerivedFrom from each resource to its
#                        doc-envelope paragraph IRI (links content back to the text).
#     --ordered, --reify preserve event order: reify each statement as an
#                        rdf:Statement with prop:seq (document index) and
#                        prop:occursAt (the verb's ordered token address), so the
#                        reading order is recoverable from the unordered graph.
#     --no-header        omit the leading provenance comment block (turtle/ntriples).
#     -o, --output DIR   output directory (default under var/out/pos-to-rdf/<run-id>/).
#     --stdout           print the serialized graph to stdout (no files written).
# EXAMPLES
#     pos-annotate out.json --stdout | pos-to-rdf -
#     pos-to-rdf annotated.json --format turtle
#     pos-to-rdf annotated.json --entities-only --provenance --stdout
# ENVIRONMENT
#     ST_VAR, ST_RUN_ID, ST_LOG_LEVEL — set by the launcher.
# EXIT STATUS
#     2  usage error (bad option, missing argument, invalid value)
#     0  graph built   1  no usable input   3  rdflib missing   130  interrupted
# KEYWORDS
#     rdf turtle ntriples json-ld knowledge-graph triples subject predicate object
#     dependency-parse dep head passive-voice open-information-extraction openie svo
#     noun-phrase entity ner rdflib schema.org skos semantic linked-data pos-annotate
# SEE ALSO
#     pos-annotate - txt-to-rdf - doc-envelope - st-man
# MANPAGE <<<

import argparse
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
# ---------------------------------------------------------------------------
TOOL = "pos-to-rdf"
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

FORMATS = {  # CLI name -> (rdflib serializer, file extension)
    "turtle": ("turtle", "ttl"),
    "ntriples": ("nt", "nt"),
    "jsonld": ("json-ld", "jsonld"),
    "xml": ("xml", "rdf"),
}

DEFAULT_BASE = "https://faz.ai/kb/"

# NER label -> rdf:type class (CURIE). Labels absent here fall back to skos:Concept,
# or — for the quantitative labels — to a typed literal in object position.
NER_CLASS = {
    "PERSON": "schema:Person",
    "ORG": "schema:Organization",
    "GPE": "schema:Place",
    "LOC": "schema:Place",
    "FAC": "schema:Place",
    "PRODUCT": "schema:Product",
    "EVENT": "schema:Event",
    "WORK_OF_ART": "schema:CreativeWork",
    "LAW": "schema:Legislation",
    "LANGUAGE": "schema:Language",
    "NORP": "skos:Concept",
}
# Quantitative entity labels: emit as typed literals when they land in object
# position rather than minting an opaque resource for a number.
LITERAL_LABELS = {"DATE", "TIME", "PERCENT", "MONEY", "QUANTITY", "CARDINAL",
                  "ORDINAL"}

# Leading determiners / possessives we strip so "the crew" and "crew" unify.
_DET = {"the", "a", "an", "this", "that", "these", "those", "its", "his", "her",
        "their", "our", "your", "my", "some", "any", "each", "every", "another",
        "such", "no"}
# Bare pronouns make poor RDF resources — drop a mention that reduces to one.
_PRONOUNS = {"it", "they", "he", "she", "we", "you", "i", "them", "him", "us",
             "me", "this", "that", "these", "those", "which", "who", "whom",
             "whose", "what", "there", "one", "ones", "itself", "themselves"}
_NEG = {"not", "n't", "never", "no", "none", "nor", "cannot"}
_SENT_END = {".", "!", "?", "…", "?!", "!?"}


def run_out_dir() -> Path:
    d = VAR / "out" / TOOL / RUN_ID
    d.mkdir(parents=True, exist_ok=True)
    return d


def slug(text: str) -> str:
    s = re.sub(r"[^A-Za-z0-9]+", "_", (text or "").strip().lower()).strip("_")
    return s or "_blank"


# --------------------------------------------------------------------------- #
# Input
# --------------------------------------------------------------------------- #
def load_annotation(args: argparse.Namespace) -> tuple[dict, dict]:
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
    if not isinstance(doc, dict) or "annotation" not in doc:
        raise ValueError("input is not a pos-annotate document "
                         "(missing top-level 'annotation')")
    return doc, meta


# --------------------------------------------------------------------------- #
# Mention normalization
# --------------------------------------------------------------------------- #
# Edge characters trimmed from both ends of a surface label / canonical: stray
# punctuation, quotes and bullet/dash glyphs that spaCy noun_chunks sometimes
# carry (the ", a thought" / "•Ingsoc" artifacts). Internal punctuation — e.g.
# the apostrophe in "O'Brien" or the hyphen in "thought-criminal" — is preserved.
# Note: hyphen-minus and underscore are deliberately NOT trimmed — they can be
# meaningful at a literal's edge (a negative number) and are rare label artifacts.
_EDGE = " \t\r\n'\"“”‘’.,;:!?·•*()[]{}<>«»—–"


def clean_surface(text: str) -> str:
    """The full NP text as an rdfs:label, with stray edge punctuation removed."""
    return re.sub(r"\s+", " ", (text or "").strip()).strip(_EDGE)


def normalize_phrase(text: str) -> str:
    """Lowercase, collapse whitespace, strip a leading determiner/possessive."""
    words = re.sub(r"\s+", " ", (text or "").strip()).split(" ")
    while words and words[0].lower() in _DET:
        words = words[1:]
    return " ".join(words).strip(_EDGE)


def has_alnum(text: str) -> bool:
    return any(ch.isalnum() for ch in text)


def is_pronominal(canonical: str, root_pos: str | None) -> bool:
    return root_pos == "PRON" or canonical.lower() in _PRONOUNS


# --------------------------------------------------------------------------- #
# Sentence segmentation from the token stream + span assignment
# --------------------------------------------------------------------------- #
def segment_sentences(tokens: list[dict]) -> list[dict]:
    """Group tokens into sentences using sentence-final punctuation.

    Returns dicts with char span [start, end) and the token slice.
    """
    sents: list[dict] = []
    cur: list[dict] = []
    for tok in tokens:
        cur.append(tok)
        if tok.get("text") in _SENT_END or tok.get("tag") == ".":
            sents.append(cur)
            cur = []
    if cur:
        sents.append(cur)
    out = []
    for slice_ in sents:
        if not slice_:
            continue
        out.append({
            "start": slice_[0]["start"],
            "end": slice_[-1]["end"],
            "tokens": slice_,
        })
    return out


def assign_by_span(spans: list[dict], sentences: list[dict]) -> None:
    """Tag each span dict with the index of the sentence that contains its start."""
    j = 0
    for sp in sorted(spans, key=lambda s: s["start"]):
        while j < len(sentences) and sentences[j]["end"] <= sp["start"]:
            j += 1
        sp["_sent"] = j if j < len(sentences) else None


# --------------------------------------------------------------------------- #
# Core: build mentions and extract SVO triples per sentence
# --------------------------------------------------------------------------- #
def clean_literal(text: str) -> str:
    """Tidy an UNTYPED literal surface: collapse whitespace and strip a leading
    determiner/article so the lexical value is the bare phrase — "the 52nd minute"
    -> "52nd minute". Case is preserved; a one-word determiner ("the") is left as
    is rather than reduced to empty. Typed numeric literals never reach here."""
    s = re.sub(r"\s+", " ", (text or "").strip())
    parts = s.split(" ")
    while len(parts) > 1 and parts[0].lower() in _DET:
        parts = parts[1:]
    return " ".join(parts)


def literal_for(label: str, text: str):
    """Return (lexical, datatype-CURIE-or-None) for a quantitative entity."""
    t = text.strip()
    if label == "DATE" and re.fullmatch(r"\d{4}-\d{2}-\d{2}", t):
        return t, "xsd:date"
    if label == "PERCENT":
        m = re.search(r"-?\d+(?:\.\d+)?", t)
        if m:
            return m.group(0), "xsd:decimal"
    if label in ("CARDINAL", "ORDINAL", "MONEY", "QUANTITY"):
        m = re.search(r"-?\d+(?:\.\d+)?", t.replace(",", ""))
        if m:
            return m.group(0), "xsd:decimal"
    # Non-quantitative literal (e.g. a TIME like "1 p.m. ET"): keep it as a plain
    # string but tidy the surface.
    return clean_literal(t), None


def build_mentions(para: dict, *, entities_only: bool, min_len: int) -> list[dict]:
    """Resource-bearing mentions for a paragraph: entities (typed) + noun phrases.

    Entities take precedence; a noun phrase overlapping an entity inherits the
    entity's NER label. Returns mentions with char span, canonical label, ner
    label (or None), and whether it should be a literal.
    """
    ents = para.get("entities", []) or []
    nps = para.get("noun_phrases", []) or []

    mentions: list[dict] = []

    def add(text, start, end, ner, root_pos=None):
        canonical = normalize_phrase(text)
        if len(canonical) < min_len:
            return
        # No alphanumeric content -> would slug to the "_blank" junk node; drop it.
        if not has_alnum(canonical):
            return
        if is_pronominal(canonical, root_pos):
            return
        mentions.append({
            "start": start, "end": end,
            "label": canonical,
            "surface": clean_surface(text),
            "ner": ner,
            "literal": ner in LITERAL_LABELS if ner else False,
        })

    # Named entities first.
    ent_spans = []
    for e in ents:
        ent_spans.append((e["start"], e["end"]))
        add(e["text"], e["start"], e["end"], e.get("label"))

    # Noun phrases, unless an entity already covers (overlaps) the same span.
    if not entities_only:
        for np in nps:
            s, en = np["start"], np["end"]
            # If overlapped by an entity we already added that entity; skip the np
            # to avoid a near-duplicate resource for the same surface span.
            overlaps = any(not (en <= es or s >= ee) for es, ee in ent_spans)
            if overlaps:
                continue
            add(np["text"], s, en, None, np.get("root_pos"))
    return mentions


# --------------------------------------------------------------------------- #
# Dependency-tree Open-IE (§B0–B3): walk the serialized parse pos-annotate emits.
# Dep labels are lowercased by pos-annotate, so all sets below are lowercase.
# --------------------------------------------------------------------------- #
_CLAUSE_DEPS = {"root", "conj", "advcl", "ccomp", "relcl", "acl", "xcomp", "pcomp"}
_SUBJ_DEPS = {"nsubj", "nsubjpass", "csubj", "csubjpass"}
_SUBJ_INHERIT = {"nsubj", "nsubjpass"}      # only nominal subjects are inherited
_INHERIT_VERB_DEPS = {"conj", "xcomp", "advcl", "acl"}
_PASSIVE_MARKERS = {"auxpass", "nsubjpass", "csubjpass"}
_OBJ_DEPS = {"dobj", "dative", "attr", "oprd"}
_OBJ_POS = {"NOUN", "PROPN", "NUM", "PRON"}  # PRON accepted then dropped as a mention


def has_dependencies(tokens: list[dict]) -> bool:
    """True iff every token record carries the dependency fields (`dep`+`head`)."""
    return bool(tokens) and all("dep" in t and "head" in t for t in tokens)


def _children_map(tokens: list[dict]) -> tuple[dict, dict]:
    """Return (by_addr, children). `children[addr]` lists the tokens whose head is
    `addr`; the root self-loop is excluded so a root is never its own child."""
    by_addr = {t["address"]: t for t in tokens}
    children: dict[str, list[dict]] = {}
    for t in tokens:
        head = t.get("head")
        if head is None or head == t["address"]:
            continue
        children.setdefault(head, []).append(t)
    return by_addr, children


def _covering(spans: list[dict], tok: dict) -> dict | None:
    """The first span whose char range covers the token, else None."""
    ts, te = tok.get("start"), tok.get("end")
    if ts is None or te is None:
        return None
    for s in spans:
        if s["start"] <= ts and te <= s["end"]:
            return s
    return None


def mention_for_token(tok: dict, ents: list[dict], nps: list[dict]) -> dict | None:
    """Resolve a subject/object head token to a mention by char-span overlap:
    a covering named entity (typed) first, else its noun phrase, else the bare
    token. Returns None for pronominal heads / empty labels (dropped as before)."""
    ner = surface = None
    e = _covering(ents, tok)
    if e is not None:
        ner, surface = e.get("label"), e.get("text")
    if surface is None:
        np = _covering(nps, tok)
        surface = np["text"] if np is not None else tok.get("text", "")
    canonical = normalize_phrase(surface)
    if not canonical or not has_alnum(canonical):
        return None
    if is_pronominal(canonical, tok.get("pos")):
        return None
    return {
        "label": canonical,
        "surface": clean_surface(surface),
        "ner": ner,
        "literal": (ner in LITERAL_LABELS) if ner else False,
    }


def _object_acceptable(tok: dict, ents: list[dict]) -> bool:
    """An object head must be a noun/proper-noun/number/pronoun, or a quantitative
    entity routed to a literal — never an adjective/determiner-only fragment."""
    if tok.get("pos") in _OBJ_POS:
        return True
    e = _covering(ents, tok)
    return bool(e and e.get("label") in LITERAL_LABELS)


def _passes(t: dict, min_len: int, entities_only: bool) -> bool:
    """Apply --min-len / --entities-only uniformly to every branch's output."""
    def good(m, allow_literal):
        if m is None:
            return False
        if allow_literal and m["literal"]:
            return True
        if len(m["label"]) < min_len:
            return False
        if entities_only and not m["ner"]:
            return False
        return True
    if not good(t["subject"], False):
        return False
    if t["object"] is None:
        return True  # objless passive: gated on the subject only
    return good(t["object"], True)


def extract_triples_tree(para: dict, *, entities_only: bool, min_len: int) -> list[dict]:
    """Dependency-driven Open-IE over one paragraph's serialized parse."""
    tokens = para.get("tokens") or []
    by_addr, children = _children_map(tokens)
    ents = para.get("entities") or []
    nps = para.get("noun_phrases") or []
    address = para.get("address")
    out: list[dict] = []

    def kids(tok):
        return children.get(tok["address"], [])

    def mention(tok):
        return mention_for_token(tok, ents, nps)

    def coord_chain(tok):
        """`tok` plus every token coordinated with it via the `conj` dependency,
        depth-first. Coordinated subjects/objects each share the verb's relation,
        so each takes part in its own triple — "Brazil and Japan won" yields two
        facts, "won the game and the title" yields two — without conflating them."""
        chain, stack, seen = [tok], [tok], {tok["address"]}
        while stack:
            for c in kids(stack.pop()):
                if c.get("dep") == "conj" and c["address"] not in seen:
                    seen.add(c["address"])
                    chain.append(c)
                    stack.append(c)
        return chain

    def emit(s_m, o_m, lemma, particle, prep, neg, passive, verb,
             allow_objless=False):
        if s_m is None or (o_m is None and not allow_objless):
            return False
        pred_core = lemma + particle + ((" " + prep) if prep else "")
        pred_slug = ("not_" if neg else "") + slug(pred_core)
        pred_label = ("not " if neg else "") + pred_core
        out.append({
            "subject": s_m, "object": o_m,
            "pred_slug": pred_slug, "pred_label": pred_label,
            "voice": "passive" if passive else "active",
            "paragraph": address,
            # the verb's doc-envelope token address — globally ordered, the natural
            # sort key for recovering reading order.
            "verb_address": verb.get("address"),
        })
        return True

    for verb in tokens:
        if verb.get("pos") not in ("VERB", "AUX"):
            continue
        if verb.get("dep") not in _CLAUSE_DEPS:
            continue
        vkids = kids(verb)
        subs = [c for c in vkids if c.get("dep") in _SUBJ_DEPS]
        if not subs and verb.get("dep") in _INHERIT_VERB_DEPS:
            head = by_addr.get(verb.get("head"))
            if head is not None:
                subs = [c for c in kids(head) if c.get("dep") in _SUBJ_INHERIT]
        if not subs:
            continue
        # Coordinated subjects ("Brazil and Japan won") each get their own fact.
        subj_tokens: list[dict] = []
        seen_s: set = set()
        for s in subs:
            for tok in coord_chain(s):
                if tok["address"] not in seen_s:
                    seen_s.add(tok["address"])
                    subj_tokens.append(tok)

        passive = any(c.get("dep") in _PASSIVE_MARKERS for c in vkids)
        agent_tok = None
        if passive:
            for c in vkids:
                if c.get("dep") == "agent":
                    agent_tok = next((g for g in kids(c)
                                      if g.get("dep") == "pobj"), None)
                    if agent_tok is not None:
                        break

        neg = any(c.get("dep") == "neg" for c in vkids)
        prt = next((c for c in vkids if c.get("dep") == "prt"), None)
        lemma = (verb.get("lemma") or verb.get("text") or "").lower()
        particle = (" " + (prt.get("text") or "").lower()) if prt is not None else ""

        # object candidates: direct objects + prepositional objects (prep folded
        # in), each expanded through coordination ("won the game and the title").
        cands: list[tuple[dict, str | None]] = []

        def add_cand(tok, prep):
            for t in coord_chain(tok):
                if _object_acceptable(t, ents):
                    cands.append((t, prep))

        for c in vkids:
            if c.get("dep") in _OBJ_DEPS:
                add_cand(c, None)
            elif c.get("dep") == "prep":
                pobj = next((g for g in kids(c) if g.get("dep") == "pobj"), None)
                if pobj is not None:
                    add_cand(pobj, (c.get("text") or "").lower())

        if passive and agent_tok is not None:
            # promote the by-agent(s) to subject; emit the ACTIVE relation
            for a in coord_chain(agent_tok):
                for s in subj_tokens:
                    emit(mention(a), mention(s), lemma, particle, None,
                         neg, False, verb)
            for s in subj_tokens:
                for head, prep in cands:
                    emit(mention(s), mention(head), lemma, particle, prep,
                         neg, True, verb)
            continue

        if passive and agent_tok is None:
            handled = False
            for s in subj_tokens:
                for head, prep in cands:
                    if (emit(mention(s), mention(head), lemma, particle, prep,
                             neg, True, verb)
                            and _passes(out[-1], min_len, entities_only)):
                        handled = True
            if not handled:  # e.g. "the committee was dissolved" — still a fact
                for s in subj_tokens:
                    emit(mention(s), None, lemma, particle, None, neg, True,
                         verb, allow_objless=True)
            continue

        for s in subj_tokens:
            s_m = mention(s)
            for head, prep in cands:
                emit(s_m, mention(head), lemma, particle, prep, neg, False, verb)

    return [t for t in out if _passes(t, min_len, entities_only)]


_warned_fallback = False


def extract_triples(para: dict, *, entities_only: bool, min_len: int) -> list[dict]:
    """Dispatch to the dependency-tree extractor when the parse is present, else
    fall back to the legacy linear extractor (warning once)."""
    if has_dependencies(para.get("tokens") or []):
        return extract_triples_tree(para, entities_only=entities_only,
                                    min_len=min_len)
    global _warned_fallback
    if not _warned_fallback:
        log.warning("input tokens lack dep/head; falling back to linear POS "
                    "extraction. Re-run pos-annotate for dependency-based triples.")
        _warned_fallback = True
    return extract_triples_linear(para, entities_only=entities_only,
                                  min_len=min_len)


def extract_triples_linear(para: dict, *, entities_only: bool, min_len: int) -> list[dict]:
    """Legacy fallback: naive POS-driven Open-IE, (subject, verb[, adp], object)
    per sentence. Used only when the input lacks dependency fields."""
    tokens = para.get("tokens") or []
    if not tokens:
        return []
    sentences = segment_sentences(tokens)
    mentions = build_mentions(para, entities_only=entities_only, min_len=min_len)
    assign_by_span(mentions, sentences)

    by_sent: dict[int, list[dict]] = {}
    for m in mentions:
        if m.get("_sent") is not None:
            by_sent.setdefault(m["_sent"], []).append(m)

    address = para.get("address")
    triples: list[dict] = []
    for si, sent in enumerate(sentences):
        ms = sorted(by_sent.get(si, []), key=lambda x: x["start"])
        if len(ms) < 1:
            continue
        toks = sent["tokens"]
        for vi, vtok in enumerate(toks):
            if vtok.get("pos") != "VERB":
                continue
            vstart, vend = vtok["start"], vtok["end"]
            # subject = nearest mention ending at/before the verb
            subj = None
            for m in ms:
                if m["end"] <= vstart and not m["literal"]:
                    subj = m
                else:
                    if m["start"] >= vend:
                        break
            # object = nearest mention starting at/after the verb
            obj = next((m for m in ms if m["start"] >= vend), None)
            if subj is None or obj is None or subj is obj:
                continue

            # Predicate phrase: verb lemma (+ a trailing adposition before object).
            pred_words = [vtok.get("lemma") or vtok.get("text")]
            for t in toks:
                if vend <= t["start"] < obj["start"] and t.get("pos") in ("ADP", "PART"):
                    pred_words.append(t.get("lemma") or t.get("text"))
                    break
            # Negation: a NEG token in the few tokens just before the verb.
            window = [t for t in toks if 0 <= vstart - t["end"] <= 30]
            negated = any((t.get("lemma") or t.get("text", "")).lower() in _NEG
                          for t in window[-4:])
            pred_label = " ".join(w for w in pred_words if w)
            pred_slug = ("not_" if negated else "") + slug(pred_label)

            triples.append({
                "subject": subj, "object": obj,
                "pred_slug": pred_slug,
                "pred_label": ("not " if negated else "") + pred_label,
                "paragraph": address,
                # The verb's doc-envelope token address — globally ordered by
                # construction (<ULID>/<paragraph>/<token>), so it is the natural
                # sort key for recovering the reading / event order of the prose.
                "verb_address": vtok.get("address"),
            })
    return triples


# --------------------------------------------------------------------------- #
# RDF assembly (rdflib)
# --------------------------------------------------------------------------- #
def ensure_slash(iri: str) -> str:
    return iri if iri.endswith(("/", "#")) else iri + "/"


def build_graph(triples: list[dict], base: str, *, provenance: bool,
                ordered: bool = False):
    """Assemble an rdflib Graph from the extracted triples; return (graph, stats).

    With ``ordered``, every statement is also reified as an event resource
    (rdf:Statement) carrying ``prop:seq`` (a 1-based document-order index) and
    ``prop:occursAt`` (the verb's doc-envelope token address), so the reading /
    event order of the prose is recoverable from an otherwise unordered graph:
    ``SELECT ?s ?p ?o WHERE { ?e rdf:subject ?s ; rdf:predicate ?p ;
    rdf:object ?o ; prop:seq ?n } ORDER BY ?n``.
    """
    try:
        from rdflib import Graph, Literal, Namespace, URIRef
        from rdflib.namespace import RDF, RDFS, SKOS, XSD, PROV
    except ImportError:
        sys.exit(3)

    base = ensure_slash(base)
    KB = Namespace(base)
    PROP = Namespace(base + "prop/")
    DOC = Namespace(base + "doc/")
    STMT = Namespace(base + "stmt/")
    SCHEMA = Namespace("https://schema.org/")
    NSMAP = {"kb": KB, "prop": PROP, "doc": DOC, "stmt": STMT, "schema": SCHEMA,
             "rdfs": RDFS, "rdf": RDF, "skos": SKOS, "xsd": XSD, "prov": PROV}

    g = Graph()
    for pfx, ns in NSMAP.items():
        g.namespace_manager.bind(pfx, ns, replace=True)

    def curie(c: str):
        pfx, local = c.split(":", 1)
        return URIRef(str(NSMAP[pfx]) + local)

    res_iri: dict[str, "URIRef"] = {}
    typed: set = set()
    pred_declared: set = set()

    def resource(m: dict):
        key = m["label"].lower()
        if key not in res_iri:
            iri = URIRef(KB[slug(m["label"])])
            res_iri[key] = iri
            g.add((iri, RDFS.label, Literal(m["surface"])))
        iri = res_iri[key]
        if m["ner"] and key not in typed:
            cls = NER_CLASS.get(m["ner"], "skos:Concept")
            g.add((iri, RDF.type, curie(cls)))
            typed.add(key)
        elif not m["ner"] and key not in typed:
            g.add((iri, RDF.type, SKOS.Concept))
            typed.add(key)
        if provenance and m.get("paragraph"):
            g.add((iri, PROV.wasDerivedFrom, URIRef(DOC[slug(m["paragraph"])])))
        return iri

    emitted = set()
    n_literal_obj = 0
    n_events = 0
    n_passive = 0
    for seq, t in enumerate(triples, start=1):
        obj = t["object"]
        if obj is None and not ordered:
            # An agentless objectless passive ("the inbox was inundated") cannot be
            # a binary triple; declaring only its subject + predicate would orphan
            # both. Skip it here (it is still present in triples.json); in --ordered
            # mode it is captured below as a reified event instead.
            continue

        s_iri = resource(dict(t["subject"], paragraph=t["paragraph"]))
        p_iri = URIRef(PROP[t["pred_slug"]])
        if t["pred_slug"] not in pred_declared:
            g.add((p_iri, RDF.type, RDF.Property))
            g.add((p_iri, RDFS.label, Literal(t["pred_label"])))
            pred_declared.add(t["pred_slug"])

        if t.get("voice") == "passive":
            n_passive += 1

        o_node = None
        if obj is not None:
            if obj.get("literal"):
                lex, dt = literal_for(obj["ner"], obj["surface"])
                o_node = Literal(lex, datatype=curie(dt)) if dt else Literal(lex)
                n_literal_obj += 1
            else:
                o_node = resource(dict(obj, paragraph=t["paragraph"]))
            spo = (s_iri, p_iri, o_node)
            if spo not in emitted:
                g.add(spo)
                emitted.add(spo)

        # Order-preserving reification: one rdf:Statement per fact, stamped with a
        # 1-based sequence. The IRI carries the verb's ordered address plus seq so
        # it stays unique even when one verb yields several objects; occursAt keeps
        # the bare verb address. Voice rides the statement, never the predicate IRI.
        # An objless passive is reified WITHOUT an rdf:object — its only graph form.
        if ordered:
            addr = t.get("verb_address") or t.get("paragraph") or "stmt"
            ev = URIRef(STMT[slug(f"{addr}#{seq}")])
            g.add((ev, RDF.type, RDF.Statement))
            g.add((ev, RDF.subject, s_iri))
            g.add((ev, RDF.predicate, p_iri))
            if o_node is not None:
                g.add((ev, RDF.object, o_node))
            g.add((ev, PROP["seq"], Literal(seq, datatype=XSD.integer)))
            if t.get("voice") == "passive":
                g.add((ev, PROP["voice"], Literal("passive")))
            if t.get("verb_address"):
                g.add((ev, PROP["occursAt"], Literal(t["verb_address"])))
            if t.get("paragraph"):
                g.add((ev, PROV.wasDerivedFrom, URIRef(DOC[slug(t["paragraph"])])))
            n_events += 1

    stats = {
        "triples_total": len(g),
        "content_triples": len(emitted),
        "resources": len(res_iri),
        "predicates": len(pred_declared),
        "literal_objects": n_literal_obj,
        "ordered_events": n_events,
        "passive_facts": n_passive,
    }
    return g, stats


# --------------------------------------------------------------------------- #
# Rendering
# --------------------------------------------------------------------------- #
def header_block(doc: dict, source_meta: dict, base: str, fmt: str) -> str:
    env = doc.get("envelope", {}) or {}
    model = (doc.get("model") or {}).get("name", "?")
    lines = [
        f"# {TOOL} — RDF of the original text, derived from its POS annotation",
        f"# generated: {datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}",
        f"# run_id: {RUN_ID}",
        f"# source: {source_meta.get('path') or source_meta.get('source')}",
        f"# envelope_ulid: {env.get('ulid', '—')}",
        f"# pos_model: {model}",
        f"# base: {ensure_slash(base)}",
        "# method: dependency-parse Open-IE (subject=nsubj, "
        "predicate=verb[+particle/preposition], object=dobj/dative/attr/pobj; "
        "passive voice resolved)",
        "",
    ]
    return "\n".join(lines)


def triples_to_json(triples: list[dict], base: str) -> list[dict]:
    """Flatten the extracted statements in DOCUMENT ORDER (not graph order).

    The graph itself is an unordered set; this list keeps the reading / event
    order, with each statement carrying its 1-based ``seq`` and the verb's
    doc-envelope token address so order survives the round-trip.
    """
    base = ensure_slash(base)
    out = []
    for seq, t in enumerate(triples, start=1):
        subj, obj = t["subject"], t["object"]
        s_iri = base + slug(subj["label"])
        p_iri = base + "prop/" + t["pred_slug"]
        if obj is None:                       # objless agentless-passive fact
            o_val = o_label = o_is_literal = None
        elif obj.get("literal"):
            o_val, o_label, o_is_literal = obj["surface"], obj["surface"], True
        else:
            o_val, o_label, o_is_literal = base + slug(obj["label"]), obj["surface"], False
        out.append({
            "seq": seq,
            "s": s_iri, "s_label": subj["surface"],
            "p": p_iri, "p_label": t["pred_label"],
            "o": o_val, "o_label": o_label, "o_is_literal": o_is_literal,
            "voice": t.get("voice", "active"),
            "occurs_at": t.get("verb_address"),
            "paragraph": t.get("paragraph"),
        })
    return out


def render_summary_md(doc: dict, source_meta: dict, stats: dict, base: str,
                      pred_counter: Counter, sample: list[dict]) -> str:
    env = doc.get("envelope", {}) or {}
    lines = [
        f"# pos-to-rdf — {source_meta.get('path') or source_meta.get('source')}",
        "",
        f"- Run id: `{RUN_ID}`",
        f"- Envelope ULID: `{env.get('ulid', '—')}`",
        f"- POS model: {(doc.get('model') or {}).get('name', '?')}",
        f"- Base IRI: `{ensure_slash(base)}`",
        "",
        "## Counts",
        "",
        "| metric | value |",
        "| --- | ---: |",
        f"| content triples | {stats['content_triples']:,} |",
        f"| total triples (incl. type/label) | {stats['triples_total']:,} |",
        f"| resources | {stats['resources']:,} |",
        f"| predicates | {stats['predicates']:,} |",
        f"| literal objects | {stats['literal_objects']:,} |",
        f"| passive facts | {stats.get('passive_facts', 0):,} |",
        f"| ordered statements (reified) | {stats['ordered_events']:,} |",
        "",
        "## Top predicates",
        "",
        "| predicate | count |",
        "| --- | ---: |",
    ]
    for pred, n in pred_counter.most_common(20):
        lines.append(f"| {pred} | {n:,} |")
    lines += ["", "## Sample statements", ""]
    if sample:
        lines += ["| subject | predicate | object |", "| --- | --- | --- |"]
        for t in sample[:25]:
            s = t["subject"]["label"]
            obj = t["object"]
            o = "—" if obj is None else (obj["surface"] if obj.get("literal")
                                         else obj["label"])
            lines.append(f"| {s} | {t['pred_label']} | {o} |")
    else:
        lines.append("_No triples extracted._")
    lines.append("")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=TOOL,
        description="Build an RDF graph of a text's content from its POS annotation.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("source", nargs="?", default=None,
                   help="pos-annotate JSON file, or '-' for stdin.")
    p.add_argument("--format", choices=list(FORMATS), default="turtle",
                   help="RDF serialization.")
    p.add_argument("--base", default=DEFAULT_BASE,
                   help="Base namespace for minted IRIs.")
    p.add_argument("--entities-only", action="store_true",
                   help="Only use named entities as resources (skip plain noun phrases).")
    p.add_argument("--min-len", type=int, default=2,
                   help="Drop mentions whose normalized label is shorter than N chars.")
    p.add_argument("--provenance", action="store_true",
                   help="Add prov:wasDerivedFrom from each resource to its paragraph IRI.")
    p.add_argument("--ordered", "--reify", action="store_true", dest="ordered",
                   help="Preserve event order: reify each statement as an "
                        "rdf:Statement with prop:seq (document index) and "
                        "prop:occursAt (the verb's ordered token address).")
    p.add_argument("--no-header", action="store_true",
                   help="Omit the leading provenance comment block (turtle/ntriples).")
    p.add_argument("-o", "--output", type=Path, default=None,
                   help="Output directory. Defaults under var/out/pos-to-rdf/<run-id>/.")
    p.add_argument("--stdout", action="store_true",
                   help="Print the serialized graph to stdout (no files written).")
    return p


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)

    try:
        import rdflib  # noqa: F401  (early, friendly failure)
    except ImportError:
        log.error("missing dependency 'rdflib'. Install with: pip install rdflib")
        return 3

    try:
        doc, source_meta = load_annotation(args)
    except KeyboardInterrupt:
        log.warning("aborted")
        return 130
    except (FileNotFoundError, ValueError) as exc:
        log.error("%s", exc)
        return 1

    paragraphs = (doc.get("annotation") or {}).get("paragraphs") or []
    if not paragraphs:
        log.error("no annotated paragraphs found in the input")
        return 1
    log.info("loaded %d annotated paragraphs from %s", len(paragraphs),
             source_meta.get("path") or source_meta.get("source"))

    all_triples: list[dict] = []
    for para in paragraphs:
        all_triples.extend(extract_triples(
            para, entities_only=args.entities_only, min_len=args.min_len))
    log.info("extracted %d candidate statements", len(all_triples))

    g, stats = build_graph(all_triples, args.base, provenance=args.provenance,
                           ordered=args.ordered)
    pred_counter = Counter(t["pred_label"] for t in all_triples)
    log.info("graph: %d content triples, %d resources, %d predicates (%d total triples)%s",
             stats["content_triples"], stats["resources"], stats["predicates"],
             stats["triples_total"],
             f", {stats['ordered_events']} ordered statements" if args.ordered else "")

    serializer, ext = FORMATS[args.format]
    body = g.serialize(format=serializer)
    if isinstance(body, bytes):
        body = body.decode("utf-8")
    header = ""
    if not args.no_header and args.format in ("turtle", "ntriples"):
        header = header_block(doc, source_meta, args.base, args.format)
    graph_text = header + body

    if args.stdout:
        sys.stdout.write(graph_text if graph_text.endswith("\n") else graph_text + "\n")
        return 0

    out_dir = args.output or run_out_dir()
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / f"graph.{ext}").write_text(graph_text, encoding="utf-8")
    (out_dir / "triples.json").write_text(
        json.dumps(triples_to_json(all_triples, args.base), ensure_ascii=False,
                   indent=2), encoding="utf-8")
    (out_dir / "meta.json").write_text(json.dumps({
        "tool": TOOL, "run_id": RUN_ID,
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": source_meta,
        "pos_model": (doc.get("model") or {}).get("name"),
        "envelope": {k: v for k, v in (doc.get("envelope") or {}).items()
                     if k != "lexicon"},
        "base": ensure_slash(args.base),
        "format": args.format,
        "options": {"entities_only": args.entities_only, "min_len": args.min_len,
                    "provenance": args.provenance, "ordered": args.ordered},
        "stats": stats,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "summary.md").write_text(
        render_summary_md(doc, source_meta, stats, args.base, pred_counter,
                          all_triples), encoding="utf-8")

    print(out_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
