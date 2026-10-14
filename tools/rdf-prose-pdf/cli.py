"""Command-line contract for rdf-prose-pdf (stdlib only).

Kept apart from main.py so the argument contract can be parsed and tested without
rdflib or reportlab installed. The source graph is a required argument: there is
no default graph, because any default would name a file that exists on one host.
"""

from __future__ import annotations

import argparse
from pathlib import Path


def existing_graph(value: str) -> Path:
    """argparse type: the path of an existing regular file, else a usage error."""
    path = Path(value)
    if not path.is_file():
        raise argparse.ArgumentTypeError(f"graph not found: {path}")
    return path


def build_parser(description: str | None = None) -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="rdf-prose-pdf", description=description,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("graph", type=existing_graph,
                    help="source graph.ttl written by pos-to-rdf")
    ap.add_argument("-o", "--output", type=Path, default=None,
                    help="output PDF (default: prose.pdf beside the graph)")
    ap.add_argument("--title", default=None, help="document title")
    return ap
