#!/usr/bin/env python3
"""
rdf_to_prose.py — Render an RDF graph as readable PROSE in a self-contained
HTML document, while staying a faithful reconstruction of the graph.

Built for graphs produced by POS-driven Open-IE, where every fact triple is
(noun-phrase subject) -- (verb[+adposition] predicate) -- (noun-phrase object)
and each node carries an rdfs:label giving its surface wording, plus an
rdf:type. Such a graph was *derived from* prose, so it can be read back as
prose: each triple becomes a clause "<subject> <verb> <object>".

Design — "as much as possible like prose":
  * Every machine identifier (IRIs, predicates, datatypes, types) is hidden
    inside invisible RDFa attributes. The visible text is only words.
  * Predicates are verb lemmas; the visible verb is free prose (the predicate
    IRI lives in @rel), so each verb is conjugated to PAST TENSE — the narrative
    tense — which reads naturally and, being number-invariant, stays correct
    regardless of subject. This does not affect round-trip.
  * Facts are grouped by subject into flowing sentences, and subjects are
    grouped into quiet book-like sections by entity type (People, Places, ...).
  * Cross-references between entities are rendered as understated links so the
    page reads as prose, not a web of blue links.

Faithfulness: the complete graph is embedded as JSON-LD in the page head, so a
parser reconstructs every triple exactly. The visible prose is *additionally*
annotated with RDFa, so the sentences themselves carry their facts.

Usage
-----
    rdf-to-prose graph.ttl -o prose.html
    rdf-to-prose graph.ttl --format turtle --no-embed   # smaller file, RDFa only
"""
# MANPAGE >>>
# NAME
#     rdf-to-prose — render an RDF graph as prose in a self-contained RDFa+JSON-LD HTML document (inverse of txt-to-rdf / pos-to-rdf)
# NEEDS
#     binary: python3; rdflib; optional lemminflect; credential: none; service: none.
# SYNOPSIS
#     rdf-to-prose INPUT [-o OUT.html] [-f FORMAT] [--no-embed]
#                  [--narrative | --by-subject]
# DESCRIPTION
#     Reads an RDF graph (Turtle by default; any rdflib-parseable format) and
#     writes an HTML page whose visible text is plain prose, while every machine
#     identifier (IRIs, predicates, datatypes, types) is carried invisibly in
#     RDFa attributes and the complete graph is embedded as JSON-LD. A parser
#     therefore reconstructs every triple exactly; a human just reads sentences.
#
#     Built for graphs from POS-driven Open-IE, where each fact triple is
#     (noun-phrase subject)--(verb predicate)--(noun-phrase object) and nodes
#     carry rdfs:label + rdf:type. Predicates are verb lemmas, conjugated to the
#     past (narrative) tense for display only — round-trip is unaffected.
#
#     Two layouts. NARRATIVE order follows the source's reading order via
#     prop:seq (auto-selected when the graph carries reified statements with
#     prop:seq). BY-SUBJECT groups facts per subject into book-like sections by
#     entity type (People, Places, ...). Output goes to stdout unless -o is given;
#     a one-line summary (triple count, chosen mode) is printed to stderr.
# OPTIONS
#     INPUT             path to an RDF file (Turtle, N-Triples, JSON-LD, RDF/XML)
#     -o, --output OUT  write HTML to OUT instead of stdout
#     -f, --format FMT  force the RDF input format (default: guess by extension)
#     --no-embed        omit the embedded JSON-LD (smaller file; RDFa only)
#     --narrative       force prop:seq reading order (default when present)
#     --by-subject      force grouping by subject instead of reading order
# EXAMPLES
#     rdf-to-prose graph.ttl -o prose.html
#     rdf-to-prose graph.ttl --by-subject --no-embed > prose.html
#     pos-to-rdf annotated.json --stdout | rdf-to-prose /dev/stdin -f turtle -o prose.html
# EXIT STATUS
#     0  ok      1  parse/IO error
#     2  usage error (bad option, missing argument, invalid value)
# ENVIRONMENT
#     ST_VAR, ST_RUN_ID, ST_LOG_LEVEL — set by the launcher (unused for output;
#     this tool writes only to -o or stdout).
# KEYWORDS
#     rdf rdfa json-ld jsonld turtle prose html render reconstruct round-trip
#     open-ie knowledge-graph narrative readable inverse triples graph
# SEE ALSO
#     pos-to-rdf - txt-to-rdf - st-man
# MANPAGE <<<
from __future__ import annotations

import argparse
import html as _html
import json
import re
import sys
import warnings as _warnings
from typing import Dict, List, Optional, Tuple

_warnings.filterwarnings("ignore")

RDFS_LABEL = "http://www.w3.org/2000/01/rdf-schema#label"

# Adpositions/particles that may trail a verb in the predicate local name.
_PARTICLES = {
    "to", "at", "of", "from", "in", "on", "over", "into", "with", "by", "for",
    "up", "out", "down", "off", "about", "through", "beneath", "under", "after",
    "before", "against", "upon", "around", "across", "along", "toward",
    "towards", "behind", "beyond", "without", "onto", "amongst", "among",
    "between", "beside", "near", "past", "throughout", "within",
}

# Section order and human titles, by the local name of rdf:type.
_SECTIONS: List[Tuple[str, str]] = [
    ("Person", "People"),
    ("Organization", "Organizations"),
    ("Place", "Places"),
    ("Event", "Events"),
    ("Legislation", "Legislation"),
    ("Language", "Languages"),
    ("Product", "Products"),
    ("CreativeWork", "Creative Works"),
    ("Concept", "Concepts"),
]
_PRONOUN = {"Person": "They"}  # resumptive pronoun for long entries; else "It"


# --------------------------------------------------------------------------- #
# Verb conjugation (past tense)
# --------------------------------------------------------------------------- #
try:
    import lemminflect

    def _past(verb: str) -> str:
        infl = lemminflect.getInflection(verb, "VBD")
        return infl[0] if infl else _past_rule(verb)
except Exception:  # pragma: no cover - fallback path
    lemminflect = None

    def _past(verb: str) -> str:
        return _past_rule(verb)


_IRREGULAR = {
    "be": "was", "have": "had", "do": "did", "go": "went", "say": "said",
    "make": "made", "take": "took", "come": "came", "see": "saw", "get": "got",
    "give": "gave", "find": "found", "think": "thought", "tell": "told",
    "become": "became", "leave": "left", "feel": "felt", "bring": "brought",
    "keep": "kept", "hold": "held", "write": "wrote", "stand": "stood",
    "hear": "heard", "mean": "meant", "run": "ran", "pay": "paid", "sit": "sat",
    "speak": "spoke", "lead": "led", "read": "read", "grow": "grew",
    "lose": "lost", "fall": "fell", "send": "sent", "build": "built",
    "draw": "drew", "break": "broke", "spend": "spent", "cut": "cut",
    "rise": "rose", "drive": "drove", "buy": "bought", "wear": "wore",
    "choose": "chose", "seek": "sought", "throw": "threw", "catch": "caught",
    "win": "won", "forget": "forgot", "fight": "fought", "teach": "taught",
    "shake": "shook", "sleep": "slept", "strike": "struck", "shrink": "shrank",
    "spring": "sprang", "cling": "clung", "sweep": "swept", "creep": "crept",
    "light": "lit", "set": "set", "put": "put", "let": "let", "begin": "began",
}


def _past_rule(verb: str) -> str:
    w = verb.lower()
    if w in _IRREGULAR:
        return _IRREGULAR[w]
    if not w:
        return w
    if w.endswith("e"):
        return w + "d"
    if len(w) > 1 and w[-1] == "y" and w[-2] not in "aeiou":
        return w[:-1] + "ied"
    # CVC doubling (stop -> stopped) only for monosyllables: a single vowel group.
    # Multisyllabic verbs stressed off the last syllable don't double
    # (edit -> edited, visit -> visited), so guard on the vowel-group count.
    if (len(w) >= 3 and len(re.findall(r"[aeiou]+", w)) == 1
            and w[-1] not in "aeiouwxy"
            and w[-2] in "aeiou" and w[-3] not in "aeiou"):
        return w + w[-1] + "ed"
    return w + "ed"


# Past PARTICIPLES (for passive voice: "was written", not "was wrote"). Regular
# verbs fall through to _past_rule, where participle == simple past ("edited").
_IRR_PART = {
    "be": "been", "have": "had", "do": "done", "go": "gone", "say": "said",
    "make": "made", "take": "taken", "come": "come", "see": "seen", "get": "gotten",
    "give": "given", "find": "found", "think": "thought", "tell": "told",
    "become": "become", "leave": "left", "feel": "felt", "bring": "brought",
    "keep": "kept", "hold": "held", "write": "written", "stand": "stood",
    "hear": "heard", "mean": "meant", "run": "run", "pay": "paid", "sit": "sat",
    "speak": "spoken", "lead": "led", "read": "read", "grow": "grown",
    "lose": "lost", "fall": "fallen", "send": "sent", "build": "built",
    "draw": "drawn", "break": "broken", "spend": "spent", "cut": "cut",
    "rise": "risen", "drive": "driven", "buy": "bought", "wear": "worn",
    "choose": "chosen", "seek": "sought", "throw": "thrown", "catch": "caught",
    "win": "won", "forget": "forgotten", "fight": "fought", "teach": "taught",
    "shake": "shaken", "sleep": "slept", "strike": "struck", "begin": "begun",
    "set": "set", "put": "put", "let": "let", "give": "given", "know": "known",
    "show": "shown", "hide": "hidden", "bear": "borne", "swear": "sworn",
    "tear": "torn", "freeze": "frozen", "steal": "stolen", "forbid": "forbidden",
}


def _participle(verb: str) -> str:
    """Past participle of a verb lemma. lemminflect (VBN) when available, else an
    irregular table, else the regular rule (participle == simple past)."""
    w = (verb or "").lower()
    if not w:
        return w
    if lemminflect is not None:
        infl = lemminflect.getInflection(w, "VBN")
        if infl:
            return infl[0]
    if w in _IRR_PART:
        return _IRR_PART[w]
    return _past_rule(w)


# Subjects that take "were" in the passive aux. Best-effort: an explicit plural-cue
# set plus a light "ends in -s" heuristic; defaults to "was". The one place in the
# renderer without a clean grammatical signal (number is not stored on the noun).
_PLURAL_CUES = {
    "they", "we", "you", "men", "women", "children", "people", "police",
    "governments", "rights", "records", "powers", "laws", "forces", "states",
    "others", "they", "those", "these",
}


def _passive_aux(subject_label: str) -> str:
    words = re.findall(r"[A-Za-z']+", (subject_label or "").lower())
    last = words[-1] if words else ""
    if last in _PLURAL_CUES:
        return "were"
    if (len(last) > 3 and last.endswith("s")
            and not last.endswith(("ss", "us", "is", "as", "os", "ous"))):
        return "were"
    return "was"


def verbalize(pred_local: str, voice: str = "active",
              subject_label: str = "") -> str:
    """Turn a predicate local name into a verb phrase. Active is past tense
    ('did not seem to'); passive is aux + past participle conjugated to the
    subject's number ('was not written', 'were instituted')."""
    toks = [t for t in pred_local.split("_") if t]
    if not toks:
        return pred_local.replace("_", " ")
    neg = toks[0] == "not"
    if neg:
        toks = toks[1:]
    if not toks:
        return ("was not" if voice == "passive" else "did not")
    parts: List[str] = []
    while len(toks) > 1 and toks[-1] in _PARTICLES:
        parts.insert(0, toks.pop())
    if voice == "passive":
        aux = _passive_aux(subject_label)
        core = " ".join([_participle(toks[0])] + toks[1:])
        verb = f"{aux} not {core}" if neg else f"{aux} {core}"
    elif neg:
        verb = "did not " + " ".join(toks)
    else:
        verb = " ".join([_past(toks[0])] + toks[1:])
    if parts:
        verb += " " + " ".join(parts)
    return verb


# --------------------------------------------------------------------------- #
# HTML helpers
# --------------------------------------------------------------------------- #
def _esc(s: str) -> str:
    return _html.escape(s, quote=False)


def _att(s: str) -> str:
    return _html.escape(s, quote=True)


def _slug(iri: str) -> str:
    local = re.split(r"[/#]", iri)[-1]
    return "n_" + re.sub(r"[^A-Za-z0-9_]+", "_", local).strip("_")


def _display(label: str) -> str:
    # Visible whitespace collapses naturally in HTML; we keep raw text so the
    # label literal still round-trips, but trim outer whitespace for layout.
    return label.strip() or label


def _ucfirst(label: str) -> str:
    """Escape a label for HTML and wrap its first character so CSS can
    uppercase it for display only — the element's text content (and thus the
    rdfs:label literal an RDFa parser reads) stays byte-for-byte the original.
    ``::first-letter`` can't be used because subjects are inline spans."""
    s = _display(label)
    if not s:
        return ""
    return f'<span class="uc">{_esc(s[0])}</span>{_esc(s[1:])}'


# --------------------------------------------------------------------------- #
# Core
# --------------------------------------------------------------------------- #
def load_graph(path: str, fmt: Optional[str]):
    from rdflib import Graph
    from rdflib.util import guess_format

    g = Graph()
    g.parse(path, format=fmt or guess_format(path) or "turtle")
    return g


def index_graph(g):
    from rdflib import RDFS, RDF, URIRef, Literal

    labels: Dict[str, str] = {}
    types: Dict[str, str] = {}          # node IRI -> type IRI
    facts: Dict[str, List[dict]] = {}   # subject IRI -> [fact dicts]
    for s, p, o in g:
        sp = str(s)
        if p == RDFS.label:
            labels[sp] = str(o)
        elif p == RDF.type:
            types[sp] = str(o)
        else:
            fact = {"pred": str(p), "pred_local": re.split(r"[/#]", str(p))[-1]}
            if isinstance(o, Literal):
                fact.update(kind="literal", value=str(o),
                            datatype=str(o.datatype) if o.datatype else "",
                            lang=o.language or "")
            else:
                fact.update(kind="iri", obj=str(o))
            facts.setdefault(sp, []).append(fact)
    return labels, types, facts


def serialize_prose_html(g, embed_jsonld: bool, source_name: str) -> str:
    labels, types, facts = index_graph(g)
    subject_set = set(facts)

    def label_of(iri: str) -> str:
        return labels.get(iri) or re.split(r"[/#]", iri)[-1].replace("_", " ")

    def type_local(iri: str) -> str:
        return re.split(r"[/#]", types.get(iri, ""))[-1]

    # ---- render a single fact as an inline clause -----------------------
    # By-subject mode has no reified statements, so voice is unavailable here;
    # predicates render active (past tense). See the colophon note.
    def clause(f: dict) -> Optional[str]:
        if f["kind"] == "iri":
            o = f["obj"]
            lab = _display(label_of(o))
            if not lab.strip():            # empty-object guard
                return None
            verb = _esc(verbalize(f["pred_local"]))
            lab_e = _esc(lab)
            # Object labels are NOT asserted here: `property` + `href` would make
            # the label resolve to the href IRI, not the text. Labels live in the
            # embedded JSON-LD and (for linked objects) in their own paragraph.
            inner = (
                f'<a class="ref" href="#{_att(_slug(o))}">{lab_e}</a>'
                if o in subject_set else
                f'<span class="np">{lab_e}</span>'
            )
            return (f'<span rel="{_att(f["pred"])}" resource="{_att(o)}">'
                    f'<span class="v">{verb}</span> {inner}</span>')
        # literal object: verb is prose (outside), value carries the triple
        val = _display(f["value"])
        if not val.strip():                # empty-object guard
            return None
        verb = _esc(verbalize(f["pred_local"]))
        val_e = _esc(val)
        dt = f' datatype="{_att(f["datatype"])}"' if f["datatype"] else ""
        lg = f' lang="{_att(f["lang"])}" xml:lang="{_att(f["lang"])}"' if f["lang"] else ""
        return (f'<span class="v">{verb}</span> '
                f'<span property="{_att(f["pred"])}"{dt}{lg}>{val_e}</span>')

    # ---- render one subject as an inline run of prose sentences ---------
    # Returns (html, clause_count). The run is subject-scoped with an inline
    # span carrying resource+typeof, so several runs can share one paragraph
    # and still round-trip. No bold headword: the subject simply starts a
    # sentence, as prose does. Long entities use longer sentences (fewer
    # resumptive pronouns) and the name only opens the first sentence.
    CH = 22  # clauses per sentence before starting another

    def entity_run(s: str, lead: bool = False) -> Tuple[str, int]:
        clauses = [c for c in (clause(f) for f in facts[s]) if c is not None]
        if not clauses:                    # every object was empty -> nothing to say
            return "", 0
        tlocal = type_local(s)
        pron = _PRONOUN.get(tlocal, "It")
        head = (f'<span class="subj" property="{RDFS_LABEL}">'
                f'{_ucfirst(label_of(s))}</span>')
        sentences: List[str] = []
        for i in range(0, len(clauses), CH):
            chunk = clauses[i:i + CH]
            opener = head if i == 0 else f'<span class="res">{pron}</span>'
            body = (chunk[0] if len(chunk) == 1
                    else ", ".join(chunk[:-1]) + ", and " + chunk[-1])
            sentences.append(f"{opener} {body}.")
        cls = "e lead" if lead else "e"
        return (f'<span class="{cls}" id="{_att(_slug(s))}" '
                f'resource="{_att(s)}" typeof="{_att(types.get(s, ""))}">'
                f'{" ".join(sentences)}</span>', len(clauses))

    def pack(members: List[str], lead_first: bool) -> str:
        # Flow entity runs into paragraphs; break on a clause budget or
        # sentence count so small entities share paragraphs and large ones
        # stand mostly alone — reading as continuous prose.
        BUDGET, MAXRUNS = 48, 7
        paras: List[List[str]] = []
        cur: List[str] = []
        budget = 0
        for idx, s in enumerate(members):
            run, n = entity_run(s, lead=(lead_first and idx == 0))
            if not run:                    # subject with no renderable clauses
                continue
            if cur and (budget + n > BUDGET or len(cur) >= MAXRUNS):
                paras.append(cur)
                cur, budget = [], 0
            cur.append(run)
            budget += n
            if budget >= BUDGET:
                paras.append(cur)
                cur, budget = [], 0
        if cur:
            paras.append(cur)
        return "\n".join(f'<p class="flow">{" ".join(p)}</p>' for p in paras)

    # ---- assemble sections ----------------------------------------------
    by_type: Dict[str, List[str]] = {}
    for s in subject_set:
        by_type.setdefault(type_local(s), []).append(s)

    sections_html: List[str] = []
    rendered_types = set()
    first_section = True
    for tlocal, title in _SECTIONS:
        members = by_type.get(tlocal)
        if not members:
            continue
        rendered_types.add(tlocal)
        members.sort(key=lambda s: (-len(facts[s]), label_of(s).lower()))
        body = pack(members, lead_first=first_section)
        sections_html.append(
            f'<section class="part">\n'
            f'  <h2 class="part-title">{_esc(title)}</h2>\n{body}\n</section>'
        )
        first_section = False
    # any unforeseen types after the known ones
    for tlocal in sorted(set(by_type) - rendered_types):
        members = by_type[tlocal]
        members.sort(key=lambda s: (-len(facts[s]), label_of(s).lower()))
        title = (tlocal or "Other") + "s"
        sections_html.append(
            f'<section class="part"><h2 class="part-title">{_esc(title)}</h2>\n'
            f'{pack(members, lead_first=False)}</section>'
        )

    n_subj = len(subject_set)
    n_facts = sum(len(v) for v in facts.values())

    # ---- embedded complete-graph JSON-LD --------------------------------
    jsonld_block = ""
    prefixes = {p: str(n) for p, n in g.namespaces()}
    if embed_jsonld:
        data = g.serialize(format="json-ld", context=prefixes, auto_compact=True)
        data = data if isinstance(data, str) else data.decode("utf-8")
        jsonld_block = f'<script type="application/ld+json">\n{data}\n</script>'

    prefix_attr = " ".join(f"{p}: {iri}" for p, iri in prefixes.items())

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>A Prose Reconstruction</title>
{jsonld_block}
<style>{_CSS}</style>
</head>
<body prefix="{_att(prefix_attr)}">
<article class="page">
<header class="masthead">
  <h1>A Prose Reconstruction</h1>
</header>
{chr(10).join(sections_html)}
<footer class="colophon">
  <p>This text is a reconstruction of <span class="mono">{_esc(source_name)}</span>,
  an RDF graph built by deterministic POS-driven Open-IE over a narrative source.
  Its {n_facts} statements about {n_subj} subjects are read back here as prose,
  grouped by subject — the graph preserves no original word order, so the sequence
  is by entity, not by the source's narrative. Verbs were stored as lemmas and are
  rendered in the past tense; this subject-grouped view carries no reified statements,
  so passive voice is not distinguished here (use the narrative view for that). The prose
  reads telegraphically and inherits the extraction's noise. Every sentence is live RDFa,
  and the complete graph is
  embedded as JSON-LD in this page, so a parser reconstructs the original triples
  exactly.</p>
</footer>
</article>
</body>
</html>
"""


_CSS = """
:root{
  --paper:#f6f3ec; --ink:#211d17; --faint:#6b6357; --hair:#ddd6c8;
  --link:#7a5a2e; --link-line:rgba(122,90,46,.28);
  --serif:"Charter","Iowan Old Style","Palatino Linotype",Georgia,"Times New Roman",serif;
  --sans:ui-sans-serif,system-ui,-apple-system,"Segoe UI",Helvetica,Arial,sans-serif;
  --mono:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
}
*{box-sizing:border-box}
body{margin:0;background:var(--paper);color:var(--ink);font-family:var(--serif);
  line-height:1.72;font-size:1.16rem;-webkit-font-smoothing:antialiased;
  text-rendering:optimizeLegibility}
.page{max-width:40rem;margin:0 auto;padding:4.5rem 1.4rem 6rem}
.masthead{text-align:center;margin-bottom:3.2rem}
.eyebrow{font-family:var(--sans);font-size:.7rem;letter-spacing:.22em;
  text-transform:uppercase;color:var(--faint);margin:0 0 1rem}
.masthead h1{font-weight:600;font-size:clamp(2rem,6vw,2.9rem);line-height:1.08;
  margin:0;letter-spacing:-.012em}
.dek{font-family:var(--sans);font-size:.86rem;color:var(--faint);margin:.9rem 0 0}
.part{margin:0}
.part-title{font-family:var(--sans);font-weight:600;font-size:.74rem;
  letter-spacing:.2em;text-transform:uppercase;color:var(--faint);
  text-align:center;margin:3.4rem 0 1.7rem;position:relative}
.part-title::before,.part-title::after{content:"";position:absolute;top:50%;
  width:18%;height:1px;background:var(--hair)}
.part-title::before{left:6%} .part-title::after{right:6%}
/* flowing prose: indented paragraphs, several subjects each, justified */
.flow{margin:0;text-indent:1.5rem;text-align:justify;hyphens:auto;
  hanging-punctuation:first}
.part > .flow:first-of-type{text-indent:0}
.subj{font-weight:400}                     /* no headword bolding — read as prose */
.uc{text-transform:uppercase}              /* display-only sentence-start capital */
.v{font-style:normal}
a.ref{color:inherit;text-decoration:none;
  border-bottom:1px solid var(--link-line);
  transition:color .12s,border-color .12s}
a.ref:hover{color:var(--link);border-bottom-color:var(--link)}
a.ref:focus-visible{outline:2px solid var(--link);outline-offset:2px;border-radius:2px}
/* a single opening flourish: drop cap on the first word of the text */
.e.lead .uc{float:left;font-size:3.3rem;line-height:.72;padding:.04em .08em 0 0;
  font-weight:500}
.colophon{margin-top:4rem;padding-top:1.6rem;border-top:1px solid var(--hair);
  font-family:var(--sans);font-size:.78rem;line-height:1.6;color:var(--faint)}
.colophon .mono{font-family:var(--mono);font-size:.92em}
@media(max-width:560px){
  body{font-size:1.08rem;line-height:1.66}
  .page{padding:3rem 1.15rem 4rem}
  .flow{text-align:left;hyphens:manual}
}
@media(prefers-reduced-motion:reduce){a.ref{transition:none}}
.dek{font-family:var(--sans);font-size:.82rem;color:var(--faint);
  text-align:center;margin:.9rem 0 0;letter-spacing:.02em}
"""


# --------------------------------------------------------------------------- #
# Narrative mode: render facts in prop:seq order (source reading order)
# --------------------------------------------------------------------------- #
PROP_SEQ = "https://faz.ai/kb/prop/seq"
PROP_OCCURS = "https://faz.ai/kb/prop/occursAt"
PROP_VOICE = "https://faz.ai/kb/prop/voice"


def statement_stream(g):
    """Facts ordered by prop:seq, grouped-ready by source paragraph. Returns a
    list of (seq, subj_iri, pred_iri, pred_local, obj_dict, para, voice)."""
    from rdflib import RDF, URIRef, Literal
    SEQ = URIRef(PROP_SEQ)
    OCC = URIRef(PROP_OCCURS)
    VOICE = URIRef(PROP_VOICE)
    out = []
    for st in g.subjects(RDF.type, RDF.Statement):
        s = g.value(st, RDF.subject)
        p = g.value(st, RDF.predicate)
        o = g.value(st, RDF.object)
        sq = g.value(st, SEQ)
        if s is None or p is None or o is None or sq is None:
            continue
        para = None
        occ = g.value(st, OCC)
        if occ is not None:
            m = re.search(r"/(\d+)/\d+\s*$", str(occ))
            if m:
                para = m.group(1)
        if isinstance(o, Literal):
            od = {"kind": "literal", "value": str(o),
                  "datatype": str(o.datatype) if o.datatype else "",
                  "lang": o.language or ""}
        else:
            od = {"kind": "iri", "obj": str(o)}
        v = g.value(st, VOICE)
        voice = str(v) if v is not None else "active"
        out.append((int(sq), str(s), str(p), re.split(r"[/#]", str(p))[-1],
                    od, para, voice))
    out.sort(key=lambda r: r[0])
    return out


def has_sequence(g) -> bool:
    from rdflib import RDF, URIRef
    SEQ = URIRef(PROP_SEQ)
    for st in g.subjects(RDF.type, RDF.Statement):
        if g.value(st, SEQ) is not None:
            return True
    return False


def serialize_narrative_html(g, embed_jsonld: bool, source_name: str) -> str:
    labels, types, _ = index_graph(g)

    def label_of(iri):
        return labels.get(iri) or re.split(r"[/#]", iri)[-1].replace("_", " ")

    def type_iri(iri):
        return types.get(iri, "")

    def clause(pred_iri, pred_local, od, voice="active", subject_label=""):
        if od["kind"] == "iri":
            lab = _display(label_of(od["obj"]))
            if not lab.strip():           # empty-object guard: skip, don't strand
                return None
            verb = _esc(verbalize(pred_local, voice, subject_label))
            lab_e = _esc(lab)
            return (f'<span rel="{_att(pred_iri)}" resource="{_att(od["obj"])}">'
                    f'<span class="v">{verb}</span> <span class="np">{lab_e}</span></span>')
        val = _display(od["value"])
        if not val.strip():               # empty-object guard
            return None
        verb = _esc(verbalize(pred_local, voice, subject_label))
        val_e = _esc(val)
        dt = f' datatype="{_att(od["datatype"])}"' if od["datatype"] else ""
        lg = f' lang="{_att(od["lang"])}"' if od["lang"] else ""
        return (f'<span class="v">{verb}</span> '
                f'<span property="{_att(pred_iri)}"{dt}{lg}>{val_e}</span>')

    def sentence(subj_iri, clauses):
        head = (f'<span class="subj" property="{RDFS_LABEL}">'
                f'{_ucfirst(label_of(subj_iri))}</span>')
        body = (clauses[0] if len(clauses) == 1
                else ", ".join(clauses[:-1]) + ", and " + clauses[-1])
        t = type_iri(subj_iri)
        ta = f' typeof="{_att(t)}"' if t else ""
        return (f'<span class="e" resource="{_att(subj_iri)}"{ta}>'
                f'{head} {body}.</span>')

    # walk the ordered stream; break paragraphs on source paragraph change;
    # merge consecutive same-subject facts into one sentence.
    paras: List[List[str]] = []
    cur_para = object()
    sents: List[str] = []
    subj = None
    clauses: List[str] = []

    def flush_sentence():
        nonlocal subj, clauses
        if subj is not None and clauses:   # skip subjects whose clauses all dropped
            sents.append(sentence(subj, clauses))
        subj, clauses = None, []

    def flush_para():
        nonlocal sents
        flush_sentence()
        if sents:
            paras.append(sents)
        sents = []

    for seq, s_iri, pred_iri, pl, od, para, voice in statement_stream(g):
        if para != cur_para:
            flush_para()
            cur_para = para
        c = clause(pred_iri, pl, od, voice, label_of(s_iri))
        if c is None:                      # empty-object clause: drop it
            continue
        if s_iri == subj:
            clauses.append(c)
        else:
            flush_sentence()
            subj = s_iri
            clauses = [c]
    flush_para()

    body = "\n".join(f'<p class="flow">{" ".join(s)}</p>' for s in paras)
    body = body.replace('<span class="e"', '<span class="e lead"', 1)  # drop cap
    n_facts = sum(len(s) for s in paras)

    jsonld_block = ""
    prefixes = {p: str(n) for p, n in g.namespaces()}
    if embed_jsonld:
        data = g.serialize(format="json-ld", context=prefixes, auto_compact=True)
        data = data if isinstance(data, str) else data.decode("utf-8")
        jsonld_block = f'<script type="application/ld+json">\n{data}\n</script>'
    prefix_attr = " ".join(f"{p}: {iri}" for p, iri in prefixes.items())

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>A Prose Reconstruction</title>
{jsonld_block}
<style>{_CSS}</style>
</head>
<body prefix="{_att(prefix_attr)}">
<article class="page">
<header class="masthead">
  <h1>A Prose Reconstruction</h1>
  <p class="dek">in the reading order of the source</p>
</header>
{body}
<footer class="colophon">
  <p>Reconstructed from <span class="mono">{_esc(source_name)}</span> and rendered in
  the source's own order: each fact is placed by its <span class="mono">prop:seq</span>
  in the RDF, and paragraph breaks follow the source paragraphs recorded in the
  graph's provenance. {n_facts} statements are read back as prose; verbs were stored
  as lemmas and rendered in the past tense — active clauses directly, passive clauses
  (tagged <span class="mono">prop:voice</span>) as "was/were" + past participle — so the
  text is telegraphic and carries the extraction's noise. Every sentence is live RDFa.</p>
</footer>
</article>
</body>
</html>
"""


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="rdf-to-prose",
                                 description="Render an RDF graph as prose HTML.")
    ap.add_argument("input", help="path to an RDF file (Turtle, etc.)")
    ap.add_argument("-o", "--output", help="write HTML here instead of stdout")
    ap.add_argument("-f", "--format", help="RDF input format (default: guess from extension)")
    ap.add_argument("--no-embed", action="store_true",
                    help="do not embed the full graph as JSON-LD (smaller file; RDFa only)")
    order = ap.add_mutually_exclusive_group()
    order.add_argument("--narrative", action="store_true",
                       help="force reading order via prop:seq (default when present)")
    order.add_argument("--by-subject", action="store_true",
                       help="force grouping by subject instead of reading order")
    args = ap.parse_args(argv)

    import os
    g = load_graph(args.input, args.format)
    narrative = args.narrative or (has_sequence(g) and not args.by_subject)
    if narrative:
        html_out = serialize_narrative_html(
            g, embed_jsonld=not args.no_embed, source_name=os.path.basename(args.input))
        mode = "narrative (prop:seq order)"
    else:
        html_out = serialize_prose_html(
            g, embed_jsonld=not args.no_embed, source_name=os.path.basename(args.input))
        mode = "grouped by subject"

    print(f"[info] {len(g)} triples in; mode: {mode}", file=sys.stderr)
    if args.output:
        with open(args.output, "w", encoding="utf-8") as fh:
            fh.write(html_out)
        print(f"[info] wrote {args.output} ({len(html_out)/1024:.0f} KB)", file=sys.stderr)
    else:
        sys.stdout.write(html_out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())