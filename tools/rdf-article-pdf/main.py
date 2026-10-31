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
    rdf-article-pdf GRAPH.ttl [-o OUT.pdf] [--model NAME] [--save-json]

GRAPH is required; the PDF is written to article.pdf beside it unless -o is given.
"""

# MANPAGE >>>
# NAME
#     rdf-article-pdf — compose a publication-grade article from a pos-to-rdf graph and render it to PDF
# NEEDS
#     binary: python3; rdflib, reportlab, anthropic; credential: Anthropic API key; service: Anthropic API.
# SYNOPSIS
#     rdf-article-pdf GRAPH.ttl [-o OUT.pdf] [--model NAME] [--save-json]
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
#     GRAPH is required. The PDF is written to article.pdf beside the graph
#     unless -o is given. This tool calls the Anthropic API: it needs
#     ANTHROPIC_API_KEY in the environment or in the repo-root .env (located via
#     ST_ROOT).
# OPTIONS
#     GRAPH          source graph.ttl written by pos-to-rdf (required)
#     -o, --output   output PDF (default: article.pdf beside the graph)
#     --model NAME   Claude model id (default: claude-opus-4-8)
#     --save-json    also write the article JSON beside the PDF
# ENVIRONMENT
#     ANTHROPIC_API_KEY — required (env or repo-root .env). ST_ROOT, ST_VAR,
#     ST_RUN_ID are set by the launcher.
# EXIT STATUS
#     0  PDF written
#     1  no statements in graph
#     2  usage error (bad option, missing argument, invalid value)
#     3  the model's article failed validation (refused, truncated, malformed
#        JSON, unknown or missing fields, or out-of-range content); each
#        problem is listed on stderr and no PDF or JSON is written
# KEYWORDS
#     rdf turtle pos-to-rdf article journalism pdf reportlab claude anthropic llm
#     compose timeline pull-quote key-facts publication statement reified
# SEE ALSO
#     pos-to-rdf - rdf-prose-pdf - rdf-to-prose - st-man
# MANPAGE <<<

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from article import ArticleInvalid, compose_article
from rdflib import RDF, RDFS, Graph, Namespace
from rdflib.term import Literal

from cli import build_parser

PROP = Namespace("https://faz.ai/kb/prop/")
PROV = Namespace("http://www.w3.org/ns/prov#")
SKOS = Namespace("http://www.w3.org/2004/02/skos/core#")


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

# ARCHITECTURAL REQUIREMENT: LLMs will always produce some form of error.
# Absence of output verification is a design defect, not a runtime bug.
# All LLM output must be treated as untrusted and validated explicitly.
#
# The request, the article's typed form and the validation of the model's reply
# live in article.py; compose_article returns an Article or raises
# ArticleInvalid, so nothing unvalidated reaches the renderer.


# ════════════════════════════════════════════════════════════════════════ #
# 3. Render with ReportLab
# ════════════════════════════════════════════════════════════════════════ #

# render.py holds the layout. main() imports it only after compose_article has
# returned a validated Article, so the invalid-output path needs no ReportLab.


# ════════════════════════════════════════════════════════════════════════ #
# main
# ════════════════════════════════════════════════════════════════════════ #

def main(argv: list[str] | None = None) -> int:
    ap = build_parser(description=__doc__)
    args = ap.parse_args(argv)

    graph_path: Path = args.graph
    out_path = args.output or graph_path.with_name("article.pdf")
    # Repo root holds the .env with ANTHROPIC_API_KEY. Honor ST_ROOT from the
    # launcher; else walk up from tools/<name>/main.py to the repo root.
    repo_root = Path(os.environ.get("ST_ROOT") or Path(__file__).resolve().parents[2])

    facts = extract_facts(graph_path)
    if not facts["triples"]:
        print("rdf-article-pdf: no statements found in graph", file=sys.stderr)
        return 1
    print(f"cherry-picked {len(facts['triples'])} statements, "
          f"{len(facts['entities'])} entities", file=sys.stderr)

    try:
        article = compose_article(facts, model=args.model, repo_root=repo_root)
    except ArticleInvalid as exc:
        print("rdf-article-pdf: the model's article failed validation; "
              "no PDF written:", file=sys.stderr)
        for problem in exc.problems:
            print(f"  - {problem}", file=sys.stderr)
        return 3
    if args.save_json:
        out_path.with_suffix(".json").write_text(
            json.dumps(article.to_dict(), indent=2, ensure_ascii=False))
    from render import render
    render(article, out_path)

    print(out_path)
    print(f"sections: {len(article.sections)} · "
          f"timeline: {len(article.timeline)} · "
          f"key facts: {len(article.key_facts)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
