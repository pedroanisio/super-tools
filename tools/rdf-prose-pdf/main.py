#!/usr/bin/env python3
"""Cherry-pick statements from a pos-to-rdf graph and render extended prose to PDF.

The pos-to-rdf tool emits reified RDF statements (rdf:Statement with
rdf:subject / rdf:predicate / rdf:object), each carrying a document address
(prop:occursAt = ULID/paragraph/token), a global order (prop:seq) and a
provenance link (prov:wasDerivedFrom -> a doc: paragraph). Concepts and
properties carry human rdfs:label values.

This script "cherry-picks" those statements, resolves their labels, regroups
them by source paragraph in reading order, and weaves them into flowing prose
rendered as a styled PDF with ReportLab. It also appends an entity glossary and
a relation index built from the concept/property dictionaries in the graph.

Usage:
    rdf-prose-pdf GRAPH.ttl [-o OUT.pdf] [--title TITLE]

GRAPH is required; the PDF is written to prose.pdf beside it unless -o is given.
"""

# MANPAGE >>>
# NAME
#     rdf-prose-pdf — cherry-pick pos-to-rdf statements into extended prose rendered as PDF
# NEEDS
#     binary: python3; rdflib, reportlab; credential: none; service: none.
# SYNOPSIS
#     rdf-prose-pdf GRAPH.ttl [-o OUT.pdf] [--title TITLE]
# DESCRIPTION
#     Reads the reified RDF statements of a pos-to-rdf graph (rdf:Statement with
#     rdf:subject / rdf:predicate / rdf:object, each carrying prop:occursAt,
#     prop:seq and a prov:wasDerivedFrom link to a source paragraph), resolves
#     their concept and property labels, regroups them by source paragraph in
#     reading order, and weaves them into flowing prose rendered as a styled PDF
#     with ReportLab. An entity glossary and a relation index built from the
#     graph's concept/property dictionaries are appended. Deterministic and
#     offline — no LLM, no API key.
#
#     GRAPH is required. The PDF is written to prose.pdf beside the graph
#     unless -o is given.
# OPTIONS
#     GRAPH          source graph.ttl written by pos-to-rdf (required)
#     -o, --output   output PDF (default: prose.pdf beside the graph)
#     --title TITLE  document title (default: "Extended Prose — <run>")
# ENVIRONMENT
#     ST_VAR, ST_RUN_ID, ST_LOG_LEVEL — set by the launcher.
# EXIT STATUS
#     0  PDF written
#     1  unreadable/malformed graph or output not writable
#     2  usage error (bad option, missing argument, invalid value; GRAPH missing or not an
#        existing file: "graph not found")
# KEYWORDS
#     rdf turtle pos-to-rdf prose pdf reportlab statement reified glossary
#     relation-index paragraph deterministic offline cherry-pick
# SEE ALSO
#     pos-to-rdf - rdf-article-pdf - rdf-to-prose - st-man
# MANPAGE <<<

from __future__ import annotations

import re
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from rdflib import RDF, RDFS, Graph, Namespace
from rdflib.exceptions import ParserError
from rdflib.term import Literal, URIRef

from reportlab.lib import colors
from reportlab.lib.enums import TA_JUSTIFY, TA_LEFT
from reportlab.lib.pagesizes import LETTER
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.platypus import (
    HRFlowable,
    PageBreak,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
)

from cli import build_parser

PROP = Namespace("https://faz.ai/kb/prop/")
PROV = Namespace("http://www.w3.org/ns/prov#")
SKOS = Namespace("http://www.w3.org/2004/02/skos/core#")


# --------------------------------------------------------------------------- #
# Extraction
# --------------------------------------------------------------------------- #

class GraphError(ValueError):
    """The source graph cannot be parsed or contains invalid statement data."""


@dataclass
class Statement:
    subject: str
    predicate: str
    obj: str
    paragraph: str  # e.g. "0002"
    token: str      # e.g. "0016"
    seq: int


def header_metadata(path: Path) -> dict[str, str]:
    """Pull the leading `# key: value` comment block the serializer wrote."""
    meta: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not raw.startswith("#"):
            break
        body = raw.lstrip("#").strip()
        if ":" in body:
            key, val = body.split(":", 1)
            meta[key.strip()] = val.strip()
    return meta


def humanize(label: str, node: URIRef | Literal) -> str:
    """Prefer the rdfs:label; otherwise derive a readable form from the IRI."""
    if label:
        return label
    if isinstance(node, Literal):
        return str(node)
    local = str(node).rstrip("/").rsplit("/", 1)[-1].rsplit("#", 1)[-1]
    return local.replace("_", " ")


def load_statements(g: Graph) -> list[Statement]:
    def label(node) -> str:
        if isinstance(node, Literal):
            return str(node)
        lbl = g.value(node, RDFS.label)
        return humanize(str(lbl) if lbl else "", node)

    out: list[Statement] = []
    for s in g.subjects(RDF.type, RDF.Statement):
        subj = g.value(s, RDF.subject)
        pred = g.value(s, RDF.predicate)
        obj = g.value(s, RDF.object)
        if subj is None or pred is None or obj is None:
            continue
        occurs = str(g.value(s, PROP.occursAt) or "")
        seq = g.value(s, PROP.seq)
        parts = occurs.split("/")
        paragraph = parts[1] if len(parts) >= 2 else "0000"
        token = parts[2] if len(parts) >= 3 else "0000"
        try:
            int(paragraph)
            int(token)
        except ValueError as exc:
            raise GraphError(
                f"statement {s}: prop:occursAt must have integer "
                f"paragraph/token parts (got: {occurs!r})"
            ) from exc
        try:
            sequence = int(str(seq)) if seq is not None else 0
        except ValueError as exc:
            raise GraphError(
                f"statement {s}: prop:seq must be an integer (got: {str(seq)!r})"
            ) from exc
        out.append(Statement(
            subject=label(subj),
            predicate=label(pred),
            obj=label(obj),
            paragraph=paragraph,
            token=token,
            seq=sequence,
        ))
    out.sort(key=lambda st: (st.paragraph, st.seq, st.token))
    return out


def dictionary(g: Graph, rdf_type) -> list[tuple[str, str]]:
    """(label, localname) pairs for every node of a given rdf:type, sorted."""
    rows: list[tuple[str, str]] = []
    for node in g.subjects(RDF.type, rdf_type):
        lbl = g.value(node, RDFS.label)
        local = str(node).rstrip("/").rsplit("/", 1)[-1]
        rows.append((humanize(str(lbl) if lbl else "", node), local))
    rows.sort(key=lambda r: r[0].lower())
    return rows


# --------------------------------------------------------------------------- #
# Prose weaving
# --------------------------------------------------------------------------- #

_PRED_FIXUPS = {
    "be": "is",
    "have": "has",
}


def predicate_phrase(pred: str) -> str:
    pred = pred.replace("_", " ").strip()
    first = pred.split(" ", 1)[0]
    return _PRED_FIXUPS.get(first, pred)


def sentence(st: Statement) -> str:
    subj = st.subject.strip()
    subj = subj[0].upper() + subj[1:] if subj else subj
    return f"{subj} {predicate_phrase(st.predicate)} {st.obj.strip()}."


def weave_paragraph(stmts: list[Statement]) -> str:
    """Join statements into one flowing prose block, merging shared subjects."""
    sentences: list[str] = []
    prev_subject: str | None = None
    for st in stmts:
        if st.subject == prev_subject and sentences:
            # Continue the same subject with a semicolon clause.
            clause = f"{predicate_phrase(st.predicate)} {st.obj.strip()}"
            sentences[-1] = sentences[-1][:-1] + f"; it {clause}."
        else:
            sentences.append(sentence(st))
        prev_subject = st.subject
    return " ".join(sentences)


def esc(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


# --------------------------------------------------------------------------- #
# PDF rendering
# --------------------------------------------------------------------------- #

def build_styles():
    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(
        "DocTitle", parent=styles["Title"], fontSize=24, leading=28,
        spaceAfter=6, textColor=colors.HexColor("#1a2a4a"),
    ))
    styles.add(ParagraphStyle(
        "Sub", parent=styles["Normal"], fontSize=10, leading=14,
        textColor=colors.HexColor("#667085"), spaceAfter=2,
    ))
    styles.add(ParagraphStyle(
        "H2", parent=styles["Heading2"], fontSize=15, leading=19,
        spaceBefore=18, spaceAfter=8, textColor=colors.HexColor("#1f3a68"),
    ))
    styles.add(ParagraphStyle(
        "Body", parent=styles["BodyText"], fontSize=11.5, leading=17,
        alignment=TA_JUSTIFY, spaceAfter=10,
    ))
    styles.add(ParagraphStyle(
        "Meta", parent=styles["Normal"], fontSize=9.5, leading=14,
        textColor=colors.HexColor("#475467"),
    ))
    styles.add(ParagraphStyle(
        "Gloss", parent=styles["Normal"], fontSize=10.5, leading=15,
        leftIndent=10, spaceAfter=3,
    ))
    return styles


def render_pdf(
    out_path: Path,
    title: str,
    meta: dict[str, str],
    by_paragraph: dict[str, list[Statement]],
    concepts: list[tuple[str, str]],
    predicates: list[tuple[str, str]],
    total: int,
) -> None:
    styles = build_styles()
    doc = SimpleDocTemplate(
        str(out_path), pagesize=LETTER,
        leftMargin=0.9 * inch, rightMargin=0.9 * inch,
        topMargin=0.85 * inch, bottomMargin=0.85 * inch,
        title=title, author="rdf_prose_pdf",
    )
    flow = []

    flow.append(Paragraph(esc(title), styles["DocTitle"]))
    flow.append(Paragraph(
        f"A prose reconstruction woven from {total} extracted statements "
        f"across {len(by_paragraph)} paragraphs.", styles["Sub"]))
    flow.append(Spacer(1, 6))
    flow.append(HRFlowable(width="100%", thickness=1,
                           color=colors.HexColor("#d0d5dd")))
    flow.append(Spacer(1, 8))

    interesting = ("source", "generated", "pos_model", "method", "base",
                   "run_id")
    for key in interesting:
        if key in meta:
            flow.append(Paragraph(
                f"<b>{esc(key)}:</b> {esc(meta[key])}", styles["Meta"]))
    flow.append(Spacer(1, 4))

    # --- Narrative ---
    flow.append(Paragraph("Narrative", styles["H2"]))
    for para in sorted(by_paragraph):
        stmts = by_paragraph[para]
        flow.append(Paragraph(
            f"Paragraph {int(para)} "
            f"<font color='#98a2b3'>({len(stmts)} statements)</font>",
            styles["Sub"]))
        flow.append(Paragraph(esc(weave_paragraph(stmts)), styles["Body"]))

    # --- Entity glossary ---
    flow.append(PageBreak())
    flow.append(Paragraph(f"Entity glossary ({len(concepts)})", styles["H2"]))
    flow.append(Paragraph(
        "Every concept the extractor identified, with its knowledge-base id.",
        styles["Sub"]))
    flow.append(Spacer(1, 4))
    for lbl, local in concepts:
        flow.append(Paragraph(
            f"<b>{esc(lbl)}</b> &nbsp;<font color='#98a2b3' size='9'>"
            f"kb:{esc(local)}</font>", styles["Gloss"]))

    # --- Relation index ---
    flow.append(Paragraph(f"Relation index ({len(predicates)})", styles["H2"]))
    flow.append(Paragraph(
        "Predicates linking the entities above.", styles["Sub"]))
    flow.append(Spacer(1, 4))
    for lbl, local in predicates:
        flow.append(Paragraph(
            f"<b>{esc(lbl)}</b> &nbsp;<font color='#98a2b3' size='9'>"
            f"prop:{esc(local)}</font>", styles["Gloss"]))

    doc.build(flow)


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

def main() -> int:
    args = build_parser(description=__doc__).parse_args()

    graph_path: Path = args.graph
    out_path: Path = args.output or graph_path.with_name("prose.pdf")

    try:
        g = Graph()
        try:
            g.parse(graph_path, format="turtle")
        except (SyntaxError, ParserError, UnicodeError) as exc:
            raise GraphError(f"cannot parse {graph_path} as Turtle: {exc}") from exc
        meta = header_metadata(graph_path)

        statements = load_statements(g)
        by_paragraph: dict[str, list[Statement]] = defaultdict(list)
        for st in statements:
            by_paragraph[st.paragraph].append(st)

        concepts = dictionary(g, SKOS.Concept)
        predicates = dictionary(g, RDF.Property)

        title = args.title or f"Extended Prose — {graph_path.parent.name}"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        render_pdf(out_path, title, meta, dict(by_paragraph),
                   concepts, predicates, len(statements))
    except (GraphError, OSError) as exc:
        print(f"rdf-prose-pdf: error: {exc}", file=sys.stderr)
        return 1

    print(out_path)
    print(f"statements: {len(statements)} · paragraphs: {len(by_paragraph)} "
          f"· concepts: {len(concepts)} · predicates: {len(predicates)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
