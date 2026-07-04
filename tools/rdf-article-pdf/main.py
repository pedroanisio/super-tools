#!/usr/bin/env python3
"""Compose a publication-grade article from a pos-to-rdf graph and render it to PDF.

Pipeline:
  1. Cherry-pick the salient facts from the TTL — the reified rdf:Statement
     triples (subject/predicate/object, ordered by prop:seq) plus the concept
     and property label dictionaries.
  2. Hand that fact sheet to Claude (Opus 4.8, structured output) with a
     journalism brief; the model reconciles the facts into one coherent account,
     discards noise/contradictions, and writes a complete, extended article.
  3. Render the result with ReportLab — masthead, standfirst, a key-facts card,
     justified body with section heads and a pull quote, and a drawn timeline
     diagram of the key moments.

The finished PDF contains only the article: no provenance, run ids, model
names, or any commentary about how the source was processed.

Usage:
    rdf-article-pdf [GRAPH.ttl] [-o OUT.pdf] [--model NAME] [--save-json]
"""

# MANPAGE >>>
# NAME
#     rdf-article-pdf — compose a publication-grade article from a pos-to-rdf graph and render it to PDF
# SYNOPSIS
#     rdf-article-pdf [GRAPH.ttl] [-o OUT.pdf] [--model NAME] [--save-json]
# DESCRIPTION
#     Cherry-picks the salient facts from a pos-to-rdf TTL graph — the reified
#     rdf:Statement triples ordered by prop:seq, plus the concept and property
#     label dictionaries — hands that fact sheet to Claude (Opus 4.8, structured
#     output) with a journalism brief, and renders the returned article with
#     ReportLab: masthead, standfirst, a key-facts card, justified body with
#     section heads and a pull quote, and a drawn timeline of the key moments. The
#     finished PDF contains only the article — no provenance, run ids, model names
#     or processing commentary.
#
#     GRAPH defaults to the pos-to-rdf run referenced in the source; the PDF is
#     written to article.pdf beside the graph unless -o is given. This tool calls
#     the Anthropic API: it needs ANTHROPIC_API_KEY in the environment or in the
#     repo-root .env (located via ST_ROOT).
# OPTIONS
#     GRAPH          source graph.ttl (default: the referenced pos-to-rdf run)
#     -o, --output   output PDF (default: article.pdf beside the graph)
#     --model NAME   Claude model id (default: claude-opus-4-8)
#     --save-json    also write the article JSON beside the PDF
# ENVIRONMENT
#     ANTHROPIC_API_KEY — required (env or repo-root .env). ST_ROOT, ST_VAR,
#     ST_RUN_ID are set by the launcher.
# EXIT STATUS
#     0  PDF written   2  graph not found / no statements in graph
# KEYWORDS
#     rdf turtle pos-to-rdf article journalism pdf reportlab claude anthropic llm
#     compose timeline pull-quote key-facts publication statement reified
# SEE ALSO
#     pos-to-rdf - rdf-prose-pdf - rdf-to-prose - st-man
# MANPAGE <<<

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from rdflib import RDF, RDFS, Graph, Namespace
from rdflib.term import Literal

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_JUSTIFY, TA_LEFT
from reportlab.lib.pagesizes import LETTER
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.platypus import (
    Flowable,
    HRFlowable,
    KeepTogether,
    PageBreak,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

PROP = Namespace("https://faz.ai/kb/prop/")
PROV = Namespace("http://www.w3.org/ns/prov#")
SKOS = Namespace("http://www.w3.org/2004/02/skos/core#")

DEFAULT_GRAPH = Path(
    "/home/admin/codebases/super-tools/var/out/pos-to-rdf/"
    "20260630T231225Z-656448/graph.ttl"
)

MODEL = "claude-opus-4-8"

# --- palette -------------------------------------------------------------- #
INK = colors.HexColor("#15110d")
ACCENT = colors.HexColor("#9c2b1b")      # terracotta
ACCENT_DK = colors.HexColor("#6f1d12")
PAPER = colors.HexColor("#faf7f0")
RULE = colors.HexColor("#d8cfbe")
MUTED = colors.HexColor("#6a6055")


# ════════════════════════════════════════════════════════════════════════ #
# 1. Cherry-pick facts from the graph
# ════════════════════════════════════════════════════════════════════════ #

def extract_facts(graph_path: Path) -> dict:
    g = Graph()
    g.parse(graph_path, format="turtle")

    def label(node) -> str:
        if isinstance(node, Literal):
            return str(node)
        lbl = g.value(node, RDFS.label)
        if lbl:
            return str(lbl)
        local = str(node).rstrip("/").rsplit("/", 1)[-1].rsplit("#", 1)[-1]
        return local.replace("_", " ")

    statements = []
    for s in g.subjects(RDF.type, RDF.Statement):
        subj, pred, obj = (g.value(s, RDF.subject),
                           g.value(s, RDF.predicate),
                           g.value(s, RDF.object))
        if subj is None or pred is None or obj is None:
            continue
        seq = g.value(s, PROP.seq)
        statements.append((int(seq) if seq is not None else 0,
                           label(subj), label(pred).replace("_", " "), label(obj)))
    statements.sort(key=lambda t: t[0])

    entities = sorted({label(n) for n in g.subjects(RDF.type, SKOS.Concept)},
                      key=str.lower)
    predicates = sorted({label(n).replace("_", " ")
                         for n in g.subjects(RDF.type, RDF.Property)},
                        key=str.lower)

    return {
        "triples": [f"{s} — {p} — {o}" for _, s, p, o in statements],
        "entities": entities,
        "predicates": predicates,
    }


# ════════════════════════════════════════════════════════════════════════ #
# 2. Compose the article with Claude
# ════════════════════════════════════════════════════════════════════════ #

ARTICLE_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "kicker": {"type": "string"},
        "headline": {"type": "string"},
        "standfirst": {"type": "string"},
        "byline": {"type": "string"},
        "dateline": {"type": "string"},
        "sections": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "heading": {"type": "string"},
                    "body": {"type": "string"},
                },
                "required": ["heading", "body"],
            },
        },
        "key_facts": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "label": {"type": "string"},
                    "value": {"type": "string"},
                },
                "required": ["label", "value"],
            },
        },
        "timeline": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "marker": {"type": "string"},
                    "event": {"type": "string"},
                },
                "required": ["marker", "event"],
            },
        },
        "pull_quote": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "text": {"type": "string"},
                "attribution": {"type": "string"},
            },
            "required": ["text", "attribution"],
        },
    },
    "required": ["kicker", "headline", "standfirst", "byline", "dateline",
                 "sections", "key_facts", "timeline", "pull_quote"],
}

SYSTEM = """You are a senior staff writer and desk editor producing finished, \
publication-grade journalism. You write clean, authoritative, professional prose \
in the register of a quality national newspaper or magazine. You never mention \
data, datasets, triples, extraction, models, pipelines, or how any information \
was obtained — you write the article as a journalist who simply knows the story."""

PROMPT = """Below is a fact sheet of discrete statements about a single news \
event, followed by the named entities and the relationships that appear in them. \
Some statements are noisy, redundant, or mutually contradictory.

Write a COMPLETE, EXTENDED, publication-grade feature article that reports this \
event. Requirements:

- Cherry-pick the salient, newsworthy facts. Reconcile them into ONE coherent, \
internally consistent narrative; silently discard noise, fragments, and any \
statement that contradicts the dominant account. Do not hedge about \
inconsistencies — resolve them and write with authority.
- Professional journalistic style: a crisp headline, a one-line kicker \
(section/topic label), a compelling standfirst (dek), a plausible byline and \
dateline, and several titled sections of flowing, well-structured prose. Aim \
for a substantial article (roughly 700–1000 words across the sections).
- Each section's `body` is one or more full paragraphs; separate paragraphs \
with a blank line (\\n\\n). Write real sentences and real transitions — not \
bullet points or sentence fragments.
- Provide 5–8 `key_facts` (label/value pairs for an at-a-glance box), a \
chronological `timeline` of 5–8 key moments (each a short marker such as a \
minute, time, or phase, plus a one-line event), and one strong `pull_quote` \
with a plausible attribution drawn from the material.
- Absolutely no meta-commentary about sources, data, extraction, or processing. \
Output only the article content.

FACT SHEET (statements, in narrative order):
{triples}

ENTITIES:
{entities}

RELATIONSHIPS:
{predicates}
"""


def load_api_key(repo_root: Path) -> None:
    if os.environ.get("ANTHROPIC_API_KEY"):
        return
    env = repo_root / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            line = line.strip()
            if line.startswith("ANTHROPIC_API_KEY="):
                os.environ["ANTHROPIC_API_KEY"] = line.split("=", 1)[1].strip()
                break


def compose_article(facts: dict, *, model: str, repo_root: Path) -> dict:
    import anthropic

    load_api_key(repo_root)
    client = anthropic.Anthropic()
    prompt = PROMPT.format(
        triples="\n".join(f"- {t}" for t in facts["triples"]),
        entities=", ".join(facts["entities"]),
        predicates=", ".join(facts["predicates"]),
    )
    response = client.messages.create(
        model=model,
        max_tokens=16000,
        thinking={"type": "adaptive"},
        output_config={"effort": "high",
                       "format": {"type": "json_schema", "schema": ARTICLE_SCHEMA}},
        system=SYSTEM,
        messages=[{"role": "user", "content": prompt}],
    )
    text = next(b.text for b in response.content if b.type == "text")
    return json.loads(text)


# ════════════════════════════════════════════════════════════════════════ #
# 3. Render with ReportLab
# ════════════════════════════════════════════════════════════════════════ #

class TimelineDiagram(Flowable):
    """A drawn vertical timeline: a spine with alternating marker/event nodes."""

    def __init__(self, items, width, row_h=46):
        super().__init__()
        self.items = items
        self.width = width
        self.row_h = row_h
        self.height = row_h * len(items) + 10

    def wrap(self, availWidth, availHeight):
        self.width = availWidth
        return availWidth, self.height

    def draw(self):
        c = self.canv
        spine_x = 1.35 * inch
        top = self.height - 6
        c.setStrokeColor(RULE)
        c.setLineWidth(2)
        c.line(spine_x, 10, spine_x, top)

        for i, item in enumerate(self.items):
            y = top - i * self.row_h - 6
            # node dot
            c.setFillColor(ACCENT)
            c.setStrokeColor(PAPER)
            c.setLineWidth(2)
            c.circle(spine_x, y - 6, 5, stroke=1, fill=1)
            # marker (left of spine)
            c.setFillColor(ACCENT_DK)
            c.setFont("Helvetica-Bold", 10)
            c.drawRightString(spine_x - 14, y - 9, str(item.get("marker", "")))
            # event (right of spine)
            c.setFillColor(INK)
            c.setFont("Helvetica", 10)
            text = str(item.get("event", ""))
            self._wrapped(c, text, spine_x + 14, y - 9,
                          self.width - spine_x - 18)

    def _wrapped(self, c, text, x, y, max_w):
        from reportlab.pdfbase.pdfmetrics import stringWidth
        words, line, ly = text.split(), "", y
        for w in words:
            trial = (line + " " + w).strip()
            if stringWidth(trial, "Helvetica", 10) > max_w and line:
                c.drawString(x, ly, line)
                ly -= 12
                line = w
            else:
                line = trial
        if line:
            c.drawString(x, ly, line)


def _styles():
    ss = getSampleStyleSheet()
    ss.add(ParagraphStyle("Kicker", parent=ss["Normal"], fontName="Helvetica-Bold",
                          fontSize=10.5, textColor=ACCENT, leading=13,
                          spaceAfter=6, alignment=TA_LEFT,
                          # letter spacing emulated via uppercase in render
                          ))
    ss.add(ParagraphStyle("Head", parent=ss["Title"], fontName="Times-Bold",
                          fontSize=30, leading=33, textColor=INK,
                          spaceAfter=8, alignment=TA_LEFT))
    ss.add(ParagraphStyle("Standfirst", parent=ss["Normal"], fontName="Times-Italic",
                          fontSize=14.5, leading=20, textColor=colors.HexColor("#3a342c"),
                          spaceAfter=10, alignment=TA_LEFT))
    ss.add(ParagraphStyle("Byline", parent=ss["Normal"], fontName="Helvetica-Bold",
                          fontSize=9.5, textColor=INK, leading=13, spaceAfter=1))
    ss.add(ParagraphStyle("Dateline", parent=ss["Normal"], fontName="Helvetica",
                          fontSize=9.5, textColor=MUTED, leading=13, spaceAfter=14))
    ss.add(ParagraphStyle("SectionHead", parent=ss["Heading2"], fontName="Times-Bold",
                          fontSize=15, leading=19, textColor=ACCENT_DK,
                          spaceBefore=16, spaceAfter=6))
    ss.add(ParagraphStyle("Body", parent=ss["BodyText"], fontName="Times-Roman",
                          fontSize=11.5, leading=16.5, alignment=TA_JUSTIFY,
                          spaceAfter=9, firstLineIndent=16))
    ss.add(ParagraphStyle("BodyLead", parent=ss["Body"], firstLineIndent=0))
    ss.add(ParagraphStyle("CardTitle", parent=ss["Normal"], fontName="Helvetica-Bold",
                          fontSize=11, textColor=PAPER, leading=14))
    ss.add(ParagraphStyle("CardLabel", parent=ss["Normal"], fontName="Helvetica-Bold",
                          fontSize=8.5, textColor=MUTED, leading=11))
    ss.add(ParagraphStyle("CardValue", parent=ss["Normal"], fontName="Times-Roman",
                          fontSize=10.5, textColor=INK, leading=13))
    ss.add(ParagraphStyle("Quote", parent=ss["Normal"], fontName="Times-Italic",
                          fontSize=17, leading=23, textColor=ACCENT_DK,
                          alignment=TA_CENTER, spaceBefore=6, spaceAfter=4,
                          leftIndent=20, rightIndent=20))
    ss.add(ParagraphStyle("QuoteAttr", parent=ss["Normal"], fontName="Helvetica-Bold",
                          fontSize=9.5, textColor=MUTED, alignment=TA_CENTER,
                          spaceAfter=6))
    ss.add(ParagraphStyle("DiagramTitle", parent=ss["Normal"], fontName="Helvetica-Bold",
                          fontSize=12, textColor=ACCENT_DK, leading=15, spaceAfter=8))
    return ss


def esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def key_facts_card(article, ss, width):
    rows = [[Paragraph("AT A GLANCE", ss["CardTitle"])]]
    body_rows = []
    for f in article.get("key_facts", []):
        body_rows.append([
            Paragraph(esc(f["label"]).upper(), ss["CardLabel"]),
            Paragraph(esc(f["value"]), ss["CardValue"]),
        ])
    inner = Table(body_rows, colWidths=[width * 0.42, width * 0.58])
    inner.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("LINEBELOW", (0, 0), (-1, -2), 0.4, RULE),
    ]))
    card = Table([[Paragraph("AT A GLANCE", ss["CardTitle"])], [inner]],
                 colWidths=[width])
    card.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (0, 0), ACCENT),
        ("TOPPADDING", (0, 0), (0, 0), 6),
        ("BOTTOMPADDING", (0, 0), (0, 0), 6),
        ("LEFTPADDING", (0, 0), (0, 0), 10),
        ("BACKGROUND", (0, 1), (0, 1), colors.HexColor("#f0eadd")),
        ("TOPPADDING", (0, 1), (0, 1), 8),
        ("BOTTOMPADDING", (0, 1), (0, 1), 8),
        ("LEFTPADDING", (0, 1), (0, 1), 10),
        ("RIGHTPADDING", (0, 1), (0, 1), 10),
        ("BOX", (0, 0), (-1, -1), 0.5, ACCENT),
    ]))
    return card


def render(article: dict, out_path: Path) -> None:
    ss = _styles()
    doc = SimpleDocTemplate(
        str(out_path), pagesize=LETTER,
        leftMargin=0.95 * inch, rightMargin=0.95 * inch,
        topMargin=0.8 * inch, bottomMargin=0.8 * inch,
        title=article.get("headline", "Article"),
    )
    content_w = doc.width
    flow = []

    flow.append(Paragraph(esc(article.get("kicker", "")).upper(), ss["Kicker"]))
    flow.append(HRFlowable(width="100%", thickness=2, color=ACCENT,
                           spaceBefore=0, spaceAfter=8))
    flow.append(Paragraph(esc(article["headline"]), ss["Head"]))
    flow.append(Paragraph(esc(article["standfirst"]), ss["Standfirst"]))
    byline = article.get("byline", "").strip()
    byline = byline[3:].lstrip() if byline[:3].lower() == "by " else byline
    flow.append(Paragraph("By " + esc(byline), ss["Byline"]))
    flow.append(Paragraph(esc(article.get("dateline", "")), ss["Dateline"]))

    # Key-facts card floated as a full-width band under the masthead.
    flow.append(key_facts_card(article, ss, content_w))
    flow.append(Spacer(1, 14))

    # Body sections.
    sections = article.get("sections", [])
    for si, sec in enumerate(sections):
        if sec.get("heading"):
            flow.append(Paragraph(esc(sec["heading"]), ss["SectionHead"]))
        paras = [p for p in sec.get("body", "").split("\n\n") if p.strip()]
        for pi, para in enumerate(paras):
            style = ss["BodyLead"] if (si == 0 and pi == 0) else ss["Body"]
            flow.append(Paragraph(esc(para.strip()), style))

        # Drop a pull quote in after the first section.
        if si == 0 and article.get("pull_quote", {}).get("text"):
            pq = article["pull_quote"]
            flow.append(Spacer(1, 4))
            flow.append(HRFlowable(width="40%", thickness=1.5, color=ACCENT))
            flow.append(Paragraph("“" + esc(pq["text"]) + "”", ss["Quote"]))
            flow.append(Paragraph("— " + esc(pq["attribution"]), ss["QuoteAttr"]))
            flow.append(HRFlowable(width="40%", thickness=1.5, color=ACCENT))
            flow.append(Spacer(1, 8))

    # Timeline diagram.
    if article.get("timeline"):
        block = [Paragraph("How it unfolded", ss["DiagramTitle"]),
                 HRFlowable(width="100%", thickness=0.7, color=RULE,
                            spaceAfter=8),
                 TimelineDiagram(article["timeline"], content_w)]
        flow.append(Spacer(1, 10))
        flow.append(KeepTogether(block))

    def paint_bg(canvas, _doc):
        canvas.saveState()
        canvas.setFillColor(PAPER)
        canvas.rect(0, 0, LETTER[0], LETTER[1], stroke=0, fill=1)
        canvas.restoreState()

    doc.build(flow, onFirstPage=paint_bg, onLaterPages=paint_bg)


# ════════════════════════════════════════════════════════════════════════ #
# main
# ════════════════════════════════════════════════════════════════════════ #

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("graph", nargs="?", type=Path, default=DEFAULT_GRAPH)
    ap.add_argument("-o", "--output", type=Path, default=None)
    ap.add_argument("--model", default=MODEL)
    ap.add_argument("--save-json", action="store_true",
                    help="also write the article JSON beside the PDF")
    args = ap.parse_args()

    graph_path: Path = args.graph
    if not graph_path.is_file():
        ap.error(f"graph not found: {graph_path}")
    out_path = args.output or graph_path.with_name("article.pdf")
    # Repo root holds the .env with ANTHROPIC_API_KEY. Honor ST_ROOT from the
    # launcher; else walk up from tools/<name>/main.py to the repo root.
    repo_root = Path(os.environ.get("ST_ROOT") or Path(__file__).resolve().parents[2])

    facts = extract_facts(graph_path)
    if not facts["triples"]:
        ap.error("no statements found in graph")
    print(f"cherry-picked {len(facts['triples'])} statements, "
          f"{len(facts['entities'])} entities", file=sys.stderr)

    article = compose_article(facts, model=args.model, repo_root=repo_root)
    if args.save_json:
        out_path.with_suffix(".json").write_text(json.dumps(article, indent=2))
    render(article, out_path)

    print(out_path)
    print(f"sections: {len(article.get('sections', []))} · "
          f"timeline: {len(article.get('timeline', []))} · "
          f"key facts: {len(article.get('key_facts', []))}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
