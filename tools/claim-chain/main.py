#!/usr/bin/env python3
"""
claim_chain.py
==============
General reader for pos-annotate annotated.json files.
Reconstructs text as logic-bound chains of claims.

Handles two fixture shapes automatically:
  • Single-paragraph investigative reports (IANDE-style)
    → bullet / line-level claim units, inline evidence tags [conf 0.90],
      section headers embedded in raw text
  • Multi-paragraph narrative corpora (novels, articles, books)
    → sentence-level claim units, discourse-marker connectors,
      paragraph-level section grouping

A "claim" is one atomic proposition: a sentence (or bullet) carrying
a subject/verb/object triple, entity anchors, a logical connector to
the next claim, and any available metadata (confidence, corroboration,
temporal anchor, evidence citations).

Claims are extracted with a mention-based Open-IE pass (shared with the sibling
pos-to-rdf tool): noun-phrase chunks and named entities are the subject/object
units and a verb's trailing adposition folds into the predicate ("nuzzle" +
"into"), with negation prefixing "not". This yields one atomic proposition per
claim with no empty slots, and degrades gracefully to a sentence-level SVO when
the annotation carries no noun-phrase layer.

Output modes
  --text   Reconstructed prose with inline [Cxxxx] claim IDs
  --chain  One claim per line with chain arrows, grouped by section
  --json   Machine-readable list of Claim objects
  --rdf    Reified claims in Turtle — pos-to-rdf's stmt: vocabulary (prop:seq,
           prop:occursAt, prov:wasDerivedFrom) plus cc:connector / cc:section,
           so a chain merges with a pos-to-rdf graph of the same document
  --all    All outputs

Usage
  claim-chain annotated.json [--text] [--chain] [--json] [--all]
  claim-chain annotated.json --chain --out report.txt
  claim-chain annotated.json --chain --para 6        # single paragraph
  claim-chain annotated.json --chain --limit 50      # first N claims
"""

# MANPAGE >>>
# NAME
#     claim-chain — reconstruct a pos-annotate annotated.json as logic-bound claim chains
# NEEDS
#     binary: python3; credential: none; service: none.
# SYNOPSIS
#     claim-chain FILE [--text] [--chain] [--json] [--rdf] [--all]
#                 [--para N] [--limit N] [--out FILE]
# DESCRIPTION
#     Reads a pos-annotate annotated.json document and reconstructs its text as a
#     chain of atomic claims — one subject/verb/object proposition per unit, with
#     entity anchors, a logical connector to the next claim, and any confidence,
#     corroboration, temporal or evidence metadata. Claims are extracted with the
#     same mention-based Open-IE pass as pos-to-rdf (noun-phrase chunks and named
#     entities as subject/object units, a verb's trailing adposition folded into
#     the predicate, negation prefixed), degrading to a sentence-level SVO when the
#     annotation carries no noun-phrase layer.
#
#     Two fixture shapes are detected automatically: single-paragraph
#     investigative reports (IANDE-style — bullet/line claim units with inline
#     [conf 0.90] evidence tags and embedded section headers) and multi-paragraph
#     narrative corpora (sentence-level units, discourse-marker connectors,
#     paragraph-level sections). With no output mode selected, --chain is used.
#     Diagnostics go to stderr; the chosen renderings to stdout (or --out FILE).
# OPTIONS
#     --text        prose with inline [Cxxxx] claim IDs
#     --chain       one claim per line with chain arrows, grouped by section (default)
#     --json        machine-readable list of Claim objects
#     --rdf         reified claims in Turtle (pos-to-rdf stmt: vocabulary plus
#                   cc:connector / cc:section) — merges with a pos-to-rdf graph
#     --all         emit every output mode
#     --para N      (narrative) restrict to a single paragraph index
#     --limit N     truncate to the first N claims
#     --out FILE    write to FILE instead of stdout
# EXIT STATUS
#     0  ok   1  input file not found
#     2  usage error (bad option, missing argument, invalid value)
# KEYWORDS
#     claim chain proposition open-ie svo triple reify turtle rdf pos-annotate
#     pos-to-rdf narrative investigative evidence confidence connector iande
# SEE ALSO
#     pos-annotate - pos-to-rdf - rdf-to-prose - st-man
# MANPAGE <<<

import json
import re
import sys
import argparse
from dataclasses import dataclass, field, asdict
from typing import Optional
from pathlib import Path


# ══════════════════════════════════════════════════════════ data model ════════

@dataclass
class Claim:
    id: str                           # C0001, C0002 …
    para_idx: int                     # source paragraph index (0-based)
    sent_idx: int                     # sentence index within paragraph
    section: str                      # inferred section label
    subjects: list[str] = field(default_factory=list)
    verbs:    list[str] = field(default_factory=list)
    objects:  list[str] = field(default_factory=list)
    entities: list[dict] = field(default_factory=list)   # {text, label}
    connector: str = "AND"            # logical link to the NEXT claim
    address: Optional[str] = None     # verb token address (ULID/para/token), if known
    # ── metadata present only in structured/investigative fixtures ────────────
    confidence:    Optional[float] = None
    corroboration: Optional[str]  = None
    origins:       Optional[int]  = None
    evidence:      list[str]      = field(default_factory=list)
    temporal:      Optional[str]  = None


# ══════════════════════════════════════════════════════════ constants ══════════

# ── investigative-report patterns (IANDE-style) ───────────────────────────────
_IANDE_TAG_RE = re.compile(
    r'\[(?P<status>[a-z]+),?\s*'
    r'(?:(?P<origins>\d+)\s+independent origins,?\s*)?'
    r'(?:conf\s+(?P<conf>[\d.]+))?\]',
    re.IGNORECASE,
)
_CITE_RE      = re.compile(r'(rel[A-Z]/cred\d)', re.IGNORECASE)
_TEMPORAL_RE  = re.compile(
    r'T0(?:\s*\+\s*(?:(?P<hrs>\d+)\s+hour[s]?(?:\s+and\s+)?)?(?P<mins>\d+)?\s*(?:minute[s]?)?)?'
)

# ── IANDE section headers ─────────────────────────────────────────────────────
_IANDE_SECTIONS = [
    ("What happened",        "SEQUENCE"),
    ("What the evidence",    "EVIDENCE"),
    ("What remains disputed","DISPUTED"),
    ("What remains uncertain","UNCERTAIN"),
    ("The actors",           "ACTORS"),
    ("Investigative narrative","NARRATIVE"),
    ("How to read",          "META"),
    ("Confidence",           "CONFIDENCE_POLICY"),
    ("Context",              "CONTEXT"),
]

# ── narrative section inference from paragraph-level signals ──────────────────
# Maps a regex (matched against the *first sentence* of a paragraph) to a label.
_NARRATIVE_SECTION_CUES = [
    (r'\bchapter\b',                   "CHAPTER"),
    (r'\bpart\s+(one|two|three|four|five|\d+)\b', "PART"),
    (r'\bsaid\b|\bthought\b|\basked\b|\banswered\b|\breplied\b', "DIALOGUE"),
    (r'\bhe\s+(said|thought|felt|knew|realized|wondered)\b',     "INTERIORITY"),
    (r'\bshe\s+(said|thought|felt|knew|realized|wondered)\b',    "INTERIORITY"),
    (r'\bwas\b.*\bday\b|\bnight\b|\bmorning\b|\bevening\b',     "SETTING"),
    (r'\bministry\b|\bparty\b|\bgovernment\b|\bstate\b',        "POLITICAL"),
    (r'\b(always|never|every|all)\b',                            "GENERAL"),
]

# ── logical connector signals (narrative discourse markers) ───────────────────
# Ordered: first match wins.
_CONNECTOR_LEXICAL = [
    # contrastive
    (r'^\s*(but|however|yet|nevertheless|although|though|whereas|while)',  "BUT"),
    (r'\b(but|however|yet|nevertheless)\b',                                "BUT"),
    # causal / inferential
    (r'^\s*(therefore|thus|hence|so|consequently|as a result)',            "THEREFORE"),
    (r'\b(therefore|thus|hence|consequently)\b',                           "THEREFORE"),
    # temporal sequence
    (r'^\s*(then|next|after(wards)?|later|finally|subsequently)',          "THEN"),
    (r'\b(then|next|afterwards|subsequently|finally)\b',                   "THEN"),
    # conditional / modal
    (r'\b(if|unless|provided that|assuming)\b',                            "IF"),
    # alternative / disjunction
    (r'\b(or|either|alternatively|otherwise)\b',                           "OR"),
    # additive (default)
    (r'^\s*(and|also|moreover|furthermore|in addition)',                   "AND"),
]

# Section-level default connector
_SECTION_DEFAULT_CONN = {
    "SEQUENCE":          "THEN",
    "DISPUTED":          "BUT",
    "UNCERTAIN":         "OR",
    "EVIDENCE":          "AND",
    "ACTORS":            "AND",
    "CONTEXT":           "AND",
    "NARRATIVE":         "AND",
    "META":              "AND",
    "CONFIDENCE_POLICY": "AND",
    "CHAPTER":           "THEN",
    "PART":              "THEN",
    "DIALOGUE":          "AND",
    "INTERIORITY":       "AND",
    "SETTING":           "AND",
    "POLITICAL":         "AND",
    "GENERAL":           "AND",
}

# Sentence-ending punctuation texts
_SENT_END = {".", "?", "!", "...", "…"}

# ── boilerplate / watermark tokens to strip before claim extraction ───────────
# OCR'd EPUB scans (Planet Ebook, Gutenberg, …) leak page-furniture strings into
# the prose. Any token whose text matches is dropped from S/V/O candidates; a
# sentence left with nothing after stripping yields no claim. Kept deliberately
# narrow — only non-words that never occur in real prose — to avoid over-removal.
_NOISE_TOKEN_RE = re.compile(
    r'^(?:ebooks?|ebook\.com|planet|figfree|gutenberg)$',
    re.IGNORECASE,
)

# ── mention-based Open-IE vocabulary (shared with the pos-to-rdf sibling tool) ─
# Subjects/objects are noun-phrase chunks (+ named entities) rather than loose
# tokens, so a claim reads "[Winston Smith] —nuzzle into→ [breast]" instead of a
# bag of nouns. Leading determiners are stripped so "the crew"/"crew" unify;
# bare pronouns make poor resources and are dropped.
_DET = {"the", "a", "an", "this", "that", "these", "those", "its", "his", "her",
        "their", "our", "your", "my", "some", "any", "each", "every", "another",
        "such", "no"}
_PRONOUNS = {"it", "they", "he", "she", "we", "you", "i", "them", "him", "us",
             "me", "this", "that", "these", "those", "which", "who", "whom",
             "whose", "what", "there", "one", "ones", "itself", "themselves"}
_NEG = {"not", "n't", "never", "no", "none", "nor", "cannot"}
# Entity labels whose mentions are quantities/literals — never a subject.
_LITERAL_LABELS = {"DATE", "TIME", "PERCENT", "MONEY", "QUANTITY",
                   "CARDINAL", "ORDINAL"}


# ══════════════════════════════════════════════════════════ helpers ════════════

def _detect_iande_section(line: str) -> Optional[str]:
    s = line.strip()
    for kw, label in _IANDE_SECTIONS:
        if s.lower().startswith(kw.lower()):
            return label
    return None


def _infer_narrative_section(first_sentence_text: str) -> str:
    low = first_sentence_text.lower()
    for pattern, label in _NARRATIVE_SECTION_CUES:
        if re.search(pattern, low):
            return label
    return "NARRATIVE"


def _infer_connector(section: str, raw: str) -> str:
    low = raw.lower()
    for pattern, conn in _CONNECTOR_LEXICAL:
        if re.search(pattern, low):
            return conn
    return _SECTION_DEFAULT_CONN.get(section, "AND")


def _parse_iande_tag(raw: str) -> tuple[Optional[str], Optional[int], Optional[float]]:
    m = _IANDE_TAG_RE.search(raw)
    if not m:
        return None, None, None
    status  = m.group("status").lower() if m.group("status") else None
    origins = int(m.group("origins"))   if m.group("origins") else None
    conf    = float(m.group("conf"))    if m.group("conf")    else None
    return status, origins, conf


def _parse_temporal(raw: str) -> Optional[str]:
    m = _TEMPORAL_RE.search(raw)
    if not m:
        return None
    hrs  = int(m.group("hrs"))  if m.group("hrs")  else 0
    mins = int(m.group("mins")) if m.group("mins") else 0
    if hrs == 0 and mins == 0:
        return "T0"
    parts = []
    if hrs:  parts.append(f"{hrs}h")
    if mins: parts.append(f"{mins}m")
    return "T0+" + "".join(parts)


def _entities_in_span(entities: list[dict], c_start: int, c_end: int) -> list[dict]:
    return [e for e in entities if e["start"] >= c_start and e["end"] <= c_end]


def _is_noise(text: str) -> bool:
    """True for watermark / page-furniture tokens that must never enter a slot."""
    return bool(_NOISE_TOKEN_RE.match(text.strip()))


def _is_content_verb(t: dict) -> bool:
    """
    A usable verb token: VERB/AUX, non-stop, and a real lemma — at least two
    chars with a letter in it. Rejects OCR debris like a stray ' or m split out
    of a contraction (which otherwise produced bogus `—' / m→` relations).
    """
    if t["pos"] not in ("VERB", "AUX") or t["is_stop"]:
        return False
    lemma = t["lemma"]
    return len(lemma) >= 2 and any(c.isalpha() for c in lemma) and not _is_noise(lemma)


def _extract_svo(tokens: list[dict]) -> tuple[list[str], list[str], list[str]]:
    """
    Heuristic SVO from a token list.
      Subjects = PROPN/NOUN/PRON before the first content VERB
      Verbs    = VERB/AUX content tokens
      Objects  = PROPN/NOUN/PRON after the last content VERB
    Watermark/boilerplate tokens are excluded from every slot.
    """
    content_verb_indices = [i for i, t in enumerate(tokens) if _is_content_verb(t)]
    first_vi = content_verb_indices[0] if content_verb_indices else 0
    last_vi  = content_verb_indices[-1] if content_verb_indices else -1

    subjects, verbs, objects = [], [], []
    for i, t in enumerate(tokens):
        if _is_content_verb(t):
            verbs.append(t["lemma"])
        elif t["pos"] in ("PROPN", "NOUN", "PRON") and not t["is_stop"] \
                and not _is_noise(t["text"]):
            if last_vi == -1 or i < first_vi:
                subjects.append(t["text"])
            elif i > last_vi:
                objects.append(t["text"])

    def dedup(lst: list[str]) -> list[str]:
        seen: set[str] = set()
        return [x for x in lst if not (x in seen or seen.add(x))]  # type: ignore[func-returns-value]

    return dedup(subjects[:6]), dedup(verbs[:4]), dedup(objects[:6])


def _reconstruct_text(tokens: list[dict]) -> str:
    """
    Rebuild the surface text of a token list without relying on char offsets,
    by inserting spaces where the original text had them (approximated from
    the gap between token end and next token start, and punct rules).
    """
    parts = []
    for i, t in enumerate(tokens):
        text = t["text"]
        if i == 0:
            parts.append(text)
            continue
        prev = tokens[i - 1]
        # no space before closing punct or after opening punct
        no_space_before = t["is_punct"] and text in (".", ",", "!", "?", ":", ";", ")", "]", "}", "'s", "'")
        no_space_after  = prev["is_punct"] and prev["text"] in ("(", "[", "{", "``")
        if no_space_before or no_space_after:
            parts.append(text)
        else:
            parts.append(" " + text)
    return "".join(parts).strip()


# ═══════════════════════════════════════════ mention-based Open-IE (triples) ════
# A richer extractor than _extract_svo: noun-phrase chunks and named entities are
# the subject/object units, and a verb's trailing adposition is folded into the
# predicate ("nuzzle" + "into" → "nuzzle into"), with negation prefixing "not".
# Ported from the deterministic pos-to-rdf sibling so the chain and the RDF graph
# agree on what the prose asserts. Requires `noun_phrases` in the annotation
# (pos-annotate emits them); falls back to _extract_svo when absent.

def _normalize_phrase(text: str) -> str:
    """Collapse whitespace and strip a leading determiner/possessive."""
    words = re.sub(r"\s+", " ", (text or "").strip()).split(" ")
    while words and words[0].lower() in _DET:
        words = words[1:]
    return " ".join(words).strip(" \t\n'\"“”‘’.,;:")


def _is_pronominal(canonical: str, root_pos: Optional[str]) -> bool:
    return root_pos == "PRON" or canonical.lower() in _PRONOUNS


def _build_mentions(para: dict, min_len: int = 2) -> list[dict]:
    """Resource-bearing mentions for a paragraph: typed entities + noun phrases.

    Entities take precedence; a noun phrase overlapping an entity is dropped to
    avoid a near-duplicate for the same span. Each mention carries its char span,
    canonical (determiner-stripped) label, NER label (or None), and whether it is
    a literal/quantity (which can never be a subject).
    """
    ents = para.get("entities") or []
    nps  = para.get("noun_phrases") or []
    mentions: list[dict] = []
    ent_spans: list[tuple[int, int]] = []

    def add(text: str, start: int, end: int, ner: Optional[str],
            root_pos: Optional[str] = None) -> None:
        canonical = _normalize_phrase(text)
        if len(canonical) < min_len or _is_pronominal(canonical, root_pos) \
                or _is_noise(canonical):
            return
        mentions.append({
            "start": start, "end": end, "label": canonical,
            "ner": ner, "literal": (ner in _LITERAL_LABELS) if ner else False,
        })

    for e in ents:
        ent_spans.append((e["start"], e["end"]))
        add(e["text"], e["start"], e["end"], e.get("label"))
    for np in nps:
        s, en = np["start"], np["end"]
        if any(not (en <= es or s >= ee) for es, ee in ent_spans):
            continue
        add(np["text"], s, en, None, np.get("root_pos"))
    return mentions


def _extract_triples(para: dict) -> list[dict]:
    """Naive POS-driven Open-IE: one (subject, predicate, object) per content verb.

    For each VERB, subject = nearest non-literal mention ending at/before it,
    object = nearest mention starting after it. A trailing adposition folds into
    the predicate; a nearby negation prefixes "not ". Triples keep the sentence
    index and a first-in-sentence flag so connectors can be assigned downstream.
    Returned in reading order (by verb position).
    """
    tokens = para.get("tokens") or []
    if not tokens:
        return []
    sentences = _split_sentences(tokens)
    mentions  = _build_mentions(para)

    triples: list[dict] = []
    for s_idx, sent in enumerate(sentences):
        if not sent:
            continue
        s0, s1 = sent[0]["start"], sent[-1]["end"]
        ms = sorted((m for m in mentions if s0 <= m["start"] < s1),
                    key=lambda m: m["start"])
        first_in_sent = True
        for vt in sent:
            if vt.get("pos") != "VERB" or _is_noise(vt.get("lemma", "")):
                continue
            vstart, vend = vt["start"], vt["end"]
            subj = None
            for m in ms:
                if m["end"] <= vstart and not m["literal"]:
                    subj = m
                elif m["start"] >= vend:
                    break
            obj = next((m for m in ms if m["start"] >= vend), None)
            if subj is None or obj is None or subj is obj:
                continue

            pred_words = [vt.get("lemma") or vt.get("text")]
            for t in sent:
                if vend <= t["start"] < obj["start"] and t.get("pos") in ("ADP", "PART"):
                    pred_words.append(t.get("lemma") or t.get("text"))
                    break
            window  = [t for t in sent if 0 <= vstart - t["end"] <= 30]
            negated = any((t.get("lemma") or t.get("text", "")).lower() in _NEG
                          for t in window[-4:])
            predicate = ("not " if negated else "") + \
                        " ".join(w for w in pred_words if w)

            triples.append({
                "subject": subj["label"], "subj_ner": subj["ner"],
                "predicate": predicate,
                "object": obj["label"], "obj_ner": obj["ner"],
                "sent_idx": s_idx, "first_in_sent": first_in_sent,
                "raw": _reconstruct_text(sent),
                # verb's doc-envelope token address (ULID/para/token) — the
                # globally-ordered reading-order key, shared with pos-to-rdf.
                "address": vt.get("address"),
            })
            first_in_sent = False
    return triples


# ══════════════════════════════════════════════════════ fixture detection ══════

def _is_multi_paragraph(doc: dict) -> bool:
    """True when the fixture has >1 paragraph (narrative mode)."""
    return len(doc["annotation"]["paragraphs"]) > 1


# ══════════════════════════════════════════════════════ sentence splitter ══════

def _split_sentences(tokens: list[dict]) -> list[list[dict]]:
    """
    Split a paragraph's token list into sentence-level token lists.
    Sentence boundary = token whose text is in _SENT_END and pos=PUNCT.
    """
    sentences: list[list[dict]] = []
    current:   list[dict]       = []
    for t in tokens:
        current.append(t)
        if t["text"] in _SENT_END and t["is_punct"]:
            sentences.append(current)
            current = []
    if current:
        sentences.append(current)
    return sentences


# ══════════════════════════════════════════════════════ claim extractors ═══════

def _claim_from_sentence(
    tokens:    list[dict],
    entities:  list[dict],
    para_idx:  int,
    sent_idx:  int,
    section:   str,
    counter:   int,
) -> Optional[Claim]:
    """Build one Claim from a sentence token list."""
    # filter out noise-only sentences (pure punct / very short)
    content = [t for t in tokens if not t["is_punct"] and not t["is_stop"]]
    if len(content) < 2:
        return None

    text = _reconstruct_text(tokens)
    if len(text.strip()) < 6:
        return None

    subj, verb, obj = _extract_svo(tokens)
    # an empty subject AND verb AND object carries no proposition — drop it
    if not subj and not verb and not obj:
        return None
    connector = _infer_connector(section, text)

    # span: use first and last token char positions
    c_start = tokens[0]["start"]
    c_end   = tokens[-1]["end"]
    span_ents = _entities_in_span(entities, c_start, c_end)

    return Claim(
        id       = f"C{counter:04d}",
        para_idx = para_idx,
        sent_idx = sent_idx,
        section  = section,
        subjects = subj,
        verbs    = verb,
        objects  = obj,
        entities = [{"text": e["text"], "label": e["label"]} for e in span_ents],
        connector= connector,
    )


def _claims_from_triples(para: dict, p_idx: int, section: str) -> list[Claim]:
    """Build one Claim per Open-IE triple (mention-based extractor)."""
    out: list[Claim] = []
    for tr in _extract_triples(para):
        # first triple of a sentence carries the discourse connector; further
        # triples from the same sentence are additive (AND).
        connector = _infer_connector(section, tr["raw"]) if tr["first_in_sent"] else "AND"
        entities = []
        if tr["subj_ner"]:
            entities.append({"text": tr["subject"], "label": tr["subj_ner"]})
        if tr["obj_ner"]:
            entities.append({"text": tr["object"], "label": tr["obj_ner"]})
        out.append(Claim(
            id        = "C0000",                 # renumbered after all drops
            para_idx  = p_idx,
            sent_idx  = tr["sent_idx"],
            section   = section,
            subjects  = [tr["subject"]],
            verbs     = [tr["predicate"]],
            objects   = [tr["object"]],
            entities  = entities,
            connector = connector,
            address   = tr.get("address"),
        ))
    return out


def extract_claims_narrative(doc: dict, para_filter: Optional[int] = None) -> list[Claim]:
    """
    Multi-paragraph narrative extractor.
    Unit of analysis: an Open-IE triple (subject, predicate, object) — one atomic
    proposition per claim. Falls back to a sentence-level SVO claim when the
    annotation lacks noun-phrase chunks or a sentence yields no triple.
    Section: inferred from paragraph-level discourse signals.
    """
    paras   = doc["annotation"]["paragraphs"]
    claims: list[Claim] = []
    counter = 0

    for p_idx, para in enumerate(paras):
        if para_filter is not None and p_idx != para_filter:
            continue

        tokens   = para["tokens"]
        entities = para["entities"]

        sentences = _split_sentences(tokens)
        if not sentences:
            continue

        # infer section from the first sentence of the paragraph
        first_text = _reconstruct_text(sentences[0])
        section    = _infer_narrative_section(first_text)

        if para.get("noun_phrases"):
            # preferred: mention-based triples (richer, no empty slots)
            claims.extend(_claims_from_triples(para, p_idx, section))
        else:
            # fallback: legacy one-claim-per-sentence SVO
            for s_idx, sent_tokens in enumerate(sentences):
                counter += 1
                claim = _claim_from_sentence(
                    tokens=sent_tokens, entities=entities, para_idx=p_idx,
                    sent_idx=s_idx, section=section, counter=counter,
                )
                if claim:
                    claims.append(claim)

    # renumber sequentially so the C-id space is contiguous after drops/filters.
    # Source provenance is not lost: every claim still carries para_idx/sent_idx.
    for new_idx, c in enumerate(claims, start=1):
        c.id = f"C{new_idx:04d}"

    # post-pass: set connector pointing at the next claim
    for i, c in enumerate(claims[:-1]):
        nxt = claims[i + 1]
        if c.para_idx != nxt.para_idx:
            c.connector = "→PARA"
        elif c.section != nxt.section:
            c.connector = "→SECTION"

    return claims


def extract_claims_iande(doc: dict) -> list[Claim]:
    """
    Single-paragraph investigative report extractor (IANDE-style).
    Unit of analysis: bullet line or narrative line.
    Section: detected from embedded section-header lines.
    """
    para     = doc["annotation"]["paragraphs"][0]
    text     = para["text"]
    tokens   = para["tokens"]
    entities = para["entities"]

    claims:  list[Claim] = []
    counter  = 0
    section  = "CONTEXT"
    pending: list[str]   = []

    def flush() -> Optional[Claim]:
        nonlocal counter
        if not pending:
            return None
        raw = " ".join(pending).strip()
        pending.clear()
        if len(raw) < 10:
            return None

        # locate span in text
        search = re.sub(r'^[•\-–—]\s*', '', raw).strip()[:60]
        c_start = text.find(search)
        c_end   = c_start + len(raw) if c_start >= 0 else -1

        # tokens in span (approximate via char offsets)
        span_toks = [t for t in tokens
                     if c_start >= 0 and t["start"] >= c_start and t["end"] <= c_end + 20]
        span_ents = _entities_in_span(entities, c_start, c_end + 20) if c_start >= 0 else []

        subj, verb, obj = _extract_svo(span_toks)
        status, origins, conf = _parse_iande_tag(raw)
        evidence = _CITE_RE.findall(raw)
        temporal = _parse_temporal(raw)
        connector = _infer_connector(section, raw)

        counter += 1
        return Claim(
            id            = f"C{counter:04d}",
            para_idx      = 0,
            sent_idx      = counter,
            section       = section,
            subjects      = subj,
            verbs         = verb,
            objects       = obj,
            entities      = [{"text": e["text"], "label": e["label"]} for e in span_ents],
            connector     = connector,
            confidence    = conf,
            corroboration = status,
            origins       = origins,
            evidence      = evidence,
            temporal      = temporal,
        )

    for line in text.split("\n"):
        stripped = line.strip()

        sec = _detect_iande_section(stripped)
        if sec:
            if pending:
                c = flush()
                if c: claims.append(c)
            section = sec
            continue

        # skip noise
        if not stripped:
            continue
        if re.match(r'^[0-9A-Fa-f]{60,}$', stripped):
            continue
        if stripped.startswith("Page ") or stripped.startswith("Case "):
            continue
        if stripped.startswith("Profile:"):
            continue

        is_bullet = stripped.startswith("•") or stripped.startswith("T0")

        if is_bullet:
            if pending:
                c = flush()
                if c: claims.append(c)
            pending.append(stripped)
        else:
            if pending:
                pending.append(stripped)
            else:
                pending.append(stripped)
                c = flush()
                if c: claims.append(c)

    if pending:
        c = flush()
        if c: claims.append(c)

    # post-pass connectors
    for i, c in enumerate(claims[:-1]):
        nxt = claims[i + 1]
        if c.section != nxt.section:
            c.connector = "→SECTION"
        elif c.section == "SEQUENCE" and nxt.section == "SEQUENCE":
            c.connector = "THEN"

    return claims


def extract_claims(doc: dict, para_filter: Optional[int] = None) -> list[Claim]:
    """Dispatch to the right extractor based on fixture shape."""
    if _is_multi_paragraph(doc):
        return extract_claims_narrative(doc, para_filter=para_filter)
    else:
        return extract_claims_iande(doc)


# ══════════════════════════════════════════════════════ output renderers ═══════

def render_text(claims: list[Claim]) -> str:
    lines: list[str] = []
    current_section = None
    for c in claims:
        if c.section != current_section:
            lines.append(f"\n{'═'*70}")
            lines.append(f"  § {c.section}  (para {c.para_idx})")
            lines.append(f"{'═'*70}\n")
            current_section = c.section
        conf_tag = f" [conf={c.confidence:.2f}]" if c.confidence is not None else ""
        corr_tag = f" [{c.corroboration}]"       if c.corroboration           else ""
        subj = " + ".join(c.subjects[:3]) if c.subjects else "—"
        vrb  = " / ".join(c.verbs[:2])   if c.verbs    else "—"
        obj  = " + ".join(c.objects[:3]) if c.objects  else "—"
        ent_labels: dict[str, list[str]] = {}
        for e in c.entities:
            ent_labels.setdefault(e["label"], []).append(e["text"])
        ent_str = ""
        if ent_labels:
            parts = [f"{lbl}:{','.join(v[:2])}" for lbl, v in list(ent_labels.items())[:4]]
            ent_str = f"  «{' | '.join(parts)}»"
        lines.append(f"[{c.id}]{conf_tag}{corr_tag} [{subj}] —{vrb}→ [{obj}]{ent_str}\n")
    return "\n".join(lines)


def render_chain(claims: list[Claim]) -> str:
    lines: list[str] = ["CLAIM CHAIN", "=" * 70, ""]
    current_section = None

    for i, c in enumerate(claims):
        label = f"§ {c.section}  (para {c.para_idx})"
        if c.section != current_section:
            if current_section is not None:
                lines.append("")
            pad = max(0, 62 - len(label))
            lines.append(f"┌─ {label} {'─' * pad}")
            current_section = c.section

        subj = " + ".join(c.subjects[:3]) if c.subjects else "—"
        vrb  = " / ".join(c.verbs[:2])   if c.verbs    else "—"
        obj  = " + ".join(c.objects[:3]) if c.objects  else "—"

        meta_parts: list[str] = []
        if c.temporal:       meta_parts.append(c.temporal)
        if c.confidence is not None: meta_parts.append(f"conf={c.confidence:.2f}")
        if c.corroboration:  meta_parts.append(c.corroboration)
        if c.origins:        meta_parts.append(f"n={c.origins}")
        meta = f"  [{', '.join(meta_parts)}]" if meta_parts else ""

        ent_labels: dict[str, list[str]] = {}
        for e in c.entities:
            ent_labels.setdefault(e["label"], []).append(e["text"])
        ent_str = ""
        if ent_labels:
            parts = [f"{lbl}:{','.join(v[:2])}" for lbl, v in list(ent_labels.items())[:4]]
            ent_str = f"  «{' | '.join(parts)}»"

        lines.append(f"│ {c.id}: [{subj}] —{vrb}→ [{obj}]{meta}{ent_str}")

        if i < len(claims) - 1:
            conn = c.connector
            arrow_map = {
                "THEN":      "│        ↓ THEN",
                "AND":       "│        ↓ AND",
                "BUT":       "│        ↓ BUT (contrast)",
                "OR":        "│        ↓ OR (alternative)",
                "THEREFORE": "│        ↓ THEREFORE",
                "IF":        "│        ↓ IF (conditional)",
                "→PARA":     "│        ↓ ─── paragraph boundary ───",
                "→SECTION":  "│        ↓ ─── section boundary ─────",
            }
            lines.append(arrow_map.get(conn, f"│        ↓ {conn}"))

    lines.append("└" + "─" * 69)
    return "\n".join(lines)


def render_json(claims: list[Claim]) -> str:
    return json.dumps([asdict(c) for c in claims], indent=2, ensure_ascii=False)


# ── RDF / Turtle output ───────────────────────────────────────────────────────
# Emits the chain as an ordered set of reified claims, bridging to the pos-to-rdf
# graph vocabulary (kb: resources, prop: predicates) while keeping what the flat
# graph drops: reading order (cc:order) and the logical connector (cc:connector).
# A self-contained Turtle writer — no rdflib dependency.

def _slug(text: str) -> str:
    s = re.sub(r"[^A-Za-z0-9]+", "_", (text or "").strip().lower()).strip("_")
    return s or "_blank"


def _ttl_str(text: str) -> str:
    """A double-quoted Turtle literal with the minimal escapes."""
    s = (text or "").replace("\\", "\\\\").replace('"', '\\"') \
                     .replace("\n", "\\n").replace("\t", "\\t").replace("\r", "")
    return f'"{s}"'


def render_rdf(claims: list[Claim]) -> str:
    """Reified claims in the pos-to-rdf vocabulary, plus the chain's connectors.

    Each claim becomes an `rdf:Statement` keyed by its verb's token address (so it
    merges with a pos-to-rdf `graph.ttl` of the same document), carrying `prop:seq`
    reading order and `prov:wasDerivedFrom` the paragraph — and adds `cc:connector`
    and `cc:section`, the logical/structural layer the flat graph drops.
    """
    lines = [
        "@prefix kb: <https://faz.ai/kb/> .",
        "@prefix prop: <https://faz.ai/kb/prop/> .",
        "@prefix doc: <https://faz.ai/kb/doc/> .",
        "@prefix stmt: <https://faz.ai/kb/stmt/> .",
        "@prefix cc: <https://faz.ai/cc/> .",
        "@prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> .",
        "@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .",
        "@prefix prov: <http://www.w3.org/ns/prov#> .",
        "@prefix skos: <http://www.w3.org/2004/02/skos/core#> .",
        "",
    ]
    labelled: dict[str, str] = {}   # resource local-name -> label, declared once

    def resource(label: str) -> str:
        sl = _slug(label)
        labelled.setdefault(sl, label)
        return f"kb:{sl}"

    for i, c in enumerate(claims, start=1):
        subj = c.subjects[0] if c.subjects else ""
        pred = c.verbs[0] if c.verbs else ""
        obj  = c.objects[0] if c.objects else ""
        if not (subj and pred and obj):
            continue
        # statement IRI + paragraph provenance, derived from the token address
        # "ULID/para/token" when present; otherwise fall back to the claim id.
        addr = c.address or ""
        stmt_local = _slug(addr) if addr else c.id.lower()
        para_iri = None
        if addr.count("/") >= 2:
            ulid, para, _ = addr.split("/", 2)
            para_iri = f"doc:{_slug(ulid + '_' + para)}"
        s_iri, o_iri, p_iri = resource(subj), resource(obj), f"prop:{_slug(pred)}"
        block = [
            f"stmt:{stmt_local} a rdf:Statement ;",
            f"    rdf:subject {s_iri} ;",
            f"    rdf:predicate {p_iri} ;",
            f"    rdf:object {o_iri} ;",
            f"    prop:seq {i} ;",
            f"    cc:connector {_ttl_str(c.connector)} ;",
            f"    cc:section {_ttl_str(c.section)} ;",
        ]
        if addr:
            block.append(f"    prop:occursAt {_ttl_str(addr)} ;")
        if para_iri:
            block.append(f"    prov:wasDerivedFrom {para_iri} ;")
        block[-1] = block[-1].rstrip(" ;") + " ."   # close the statement
        lines += block + [""]

    for sl, label in sorted(labelled.items()):
        lines.append(f"kb:{sl} a skos:Concept ; rdfs:label {_ttl_str(label)} .")
    return "\n".join(lines) + "\n"


# ══════════════════════════════════════════════════════════ entry point ════════

def _positive_int(value: str) -> int:
    try:
        n = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid int value: '{value}'") from None
    if n < 1:
        raise argparse.ArgumentTypeError(f"must be a positive integer (got: {n})")
    return n


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Reconstruct pos-annotate annotated.json as logic-bound claim chains."
    )
    ap.add_argument("input",         help="Path to annotated.json")
    ap.add_argument("--text",        action="store_true", help="Prose output with claim IDs")
    ap.add_argument("--chain",       action="store_true", help="Chain-arrow claim view")
    ap.add_argument("--json",        action="store_true", help="JSON claim list")
    ap.add_argument("--rdf",         action="store_true", help="RDF/Turtle reified claims")
    ap.add_argument("--all",         action="store_true", help="All outputs")
    ap.add_argument("--para",        type=int, default=None,
                                     help="(narrative) restrict to a single paragraph index")
    ap.add_argument("--limit",       type=_positive_int, default=None,
                                     help="Truncate output to the first N claims")
    ap.add_argument("--out",         default=None, help="Write to file (default: stdout)")
    args = ap.parse_args()

    if not (args.text or args.chain or args.json or args.rdf or args.all):
        args.chain = True

    path = Path(args.input)
    if not path.exists():
        print(f"Error: file not found: {path}", file=sys.stderr)
        sys.exit(1)

    with open(path, encoding="utf-8") as f:
        doc = json.load(f)

    mode = "narrative" if _is_multi_paragraph(doc) else "iande"
    para_count = len(doc["annotation"]["paragraphs"])
    token_count = (doc.get("envelope") or {}).get("token_count", "?")
    print(f"[claim_chain] fixture={path.name}  mode={mode}  "
          f"paragraphs={para_count}  tokens={token_count}", file=sys.stderr)

    claims = extract_claims(doc, para_filter=args.para)
    if args.limit is not None:
        claims = claims[: args.limit]

    print(f"[claim_chain] extracted {len(claims)} claims", file=sys.stderr)

    sections_out: list[str] = []
    if args.all or args.chain:
        sections_out.append(render_chain(claims))
    if args.all or args.text:
        sections_out.append(render_text(claims))
    if args.all or args.json:
        sections_out.append(render_json(claims))
    if args.all or args.rdf:
        sections_out.append(render_rdf(claims))

    output = "\n\n".join(sections_out)

    if args.out:
        out_path = Path(args.out)
        out_path.write_text(output, encoding="utf-8")
        print(f"[claim_chain] written → {out_path}", file=sys.stderr)
    else:
        print(output)


if __name__ == "__main__":
    main()