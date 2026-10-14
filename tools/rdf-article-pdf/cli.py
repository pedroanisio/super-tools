"""Command-line contract for rdf-article-pdf (stdlib only).

Kept apart from main.py so the argument contract can be parsed and tested without
rdflib, reportlab or anthropic installed. The source graph is a required argument:
there is no default graph, because any default would name a file that exists on
one host.
"""

from __future__ import annotations

import argparse
from pathlib import Path

MODEL = "claude-opus-4-8"


def existing_graph(value: str) -> Path:
    """argparse type: the path of an existing regular file, else a usage error."""
    path = Path(value)
    if not path.is_file():
        raise argparse.ArgumentTypeError(f"graph not found: {path}")
    return path


def build_parser(description: str | None = None) -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="rdf-article-pdf", description=description,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("graph", type=existing_graph,
                    help="source graph.ttl written by pos-to-rdf")
    ap.add_argument("-o", "--output", type=Path, default=None,
                    help="output PDF (default: article.pdf beside the graph)")
    ap.add_argument("--model", default=MODEL,
                    help=f"Claude model id (default: {MODEL})")
    ap.add_argument("--save-json", action="store_true",
                    help="also write the article JSON beside the PDF")
    return ap
