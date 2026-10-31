#!/usr/bin/env python3
"""
psd-spec-fetch
==============

Generate a Markdown reference of the Adobe Photoshop PSD/PSB file format by
extracting it directly from Adobe's **authoritative** specification, rather than
from any model's memory or a third-party paraphrase.

Source of truth
---------------
Adobe Photoshop File Formats Specification (FrameMaker-generated HTML):

    https://www.adobe.com/devnet-apps/photoshop/fileformatashtml/

The page is a single self-contained HTML document. Its byte-layout data lives in
``<table>`` elements; its section hierarchy is carried by ``<h1>``..``<h6>``.
This script walks that DOM in document order and re-emits it as Markdown, with a
full provenance block (URL, redirect chain, HTTP status, retrieval timestamp,
SHA-256 of the exact bytes parsed, the run id, and the spec's own stated
revision/copyright).

What this script does NOT do
----------------------------
It does not interpret, validate, or "correct" the specification. It is a faithful
mechanical transcription of whatever the source served at fetch time. Any semantic
claim in the output is Adobe's, not this script's. Verify against the live source.

super-tools conventions
-----------------------
- Diagnostics go to stderr (Python ``logging``; level via ``ST_LOG_LEVEL``);
  the one line on stdout is the path of the Markdown file produced (data).
- By default, output lands run-stamped under ``var/out/psd-spec-fetch/<run-id>/``
  (``ST_VAR`` / ``ST_RUN_ID`` from the launcher) — never the CWD. ``-o`` overrides.

Dependencies
------------
    pip install requests beautifulsoup4

Exit codes
----------
    0  success
    1  missing dependency
    4  could not retrieve the source from any URL
    2  usage error (bad option, missing argument, invalid value)
    3  retrieved content did not look like the expected specification
"""

from __future__ import annotations

# MANPAGE >>>
# NAME
#     psd-spec-fetch — extract Adobe's PSD/PSB spec to provenance-stamped Markdown
# NEEDS
#     binary: python3; requests, beautifulsoup4; credential: none; service: Adobe specification website.
# SYNOPSIS
#     psd-spec-fetch [-o|--output FILE] [--url URL] [--no-fallback]
#                    [--save-html] [--json] [--timeout S] [--allow-unverified]
# DESCRIPTION
#     Fetches Adobe's authoritative Photoshop file-format specification and
#     mechanically transcribes its headings, paragraphs, and tables to Markdown
#     with a full provenance block (URL, HTTP status, SHA-256, run id, revision).
#     It does NOT interpret or validate the spec. By default output lands in
#     var/out/psd-spec-fetch/<run-id>/; the md path is printed on stdout.
# OPTIONS
#     -o, --output FILE  output path (default: run-stamped under var/out)
#     --url URL          source URL to fetch
#     --no-fallback      do not fall back to the Internet Archive snapshot
#     --save-html        also write the exact fetched bytes (source.html)
#     --json             also write a provenance.json sidecar
#     --timeout S        HTTP timeout in seconds (default 30)
#     --allow-unverified emit output even if expected spec markers are absent
# EXIT STATUS
#     0  ok
#     1  missing dependency
#     2  usage error (bad option, missing argument, invalid value)
#     3  not the expected spec
#     4  could not retrieve source
# ENVIRONMENT
#     ST_VAR, ST_RUN_ID, ST_LOG_LEVEL — set by the launcher (see README).
# KEYWORDS
#     photoshop psd psb adobe spec specification file-format binary markdown
#     fetch download reference provenance documentation
# SEE ALSO
#     st-man - README.md
# MANPAGE <<<

import argparse
import datetime as _dt
import hashlib
import json
import logging
import math
import os
import re
import sys
import textwrap
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Optional

# ---------------------------------------------------------------------------
# Third-party imports, with an actionable message if they are absent.
# ---------------------------------------------------------------------------
try:
    import requests
except ImportError:  # pragma: no cover
    sys.exit("Missing dependency 'requests'. Install with: pip install requests")

try:
    from bs4 import BeautifulSoup, Tag
except ImportError:  # pragma: no cover
    sys.exit(
        "Missing dependency 'beautifulsoup4'. "
        "Install with: pip install beautifulsoup4"
    )

TOOL = "psd-spec-fetch"
GENERATOR_NAME = TOOL
GENERATOR_VERSION = "1.1.0"

# ---------------------------------------------------------------------------
# super-tools runtime: var/ output, per-run id, and stderr logging.
# ST_VAR / ST_RUN_ID are set by the launcher; fall back for direct invocation.
# ---------------------------------------------------------------------------
VAR = Path(os.environ.get("ST_VAR") or Path(__file__).resolve().parents[2] / "var")
RUN_ID = os.environ.get("ST_RUN_ID") or (
    _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    + "-" + os.urandom(3).hex()
)
os.environ["ST_RUN_ID"] = RUN_ID

logging.basicConfig(
    level=os.environ.get("ST_LOG_LEVEL", "info").upper(),
    format="%(levelname)s " + TOOL + ": %(message)s",
    stream=sys.stderr,
)
log = logging.getLogger(TOOL)


def run_out_dir() -> Path:
    """Created, run-stamped output dir: var/out/psd-spec-fetch/<run-id>/."""
    d = VAR / "out" / TOOL / RUN_ID
    d.mkdir(parents=True, exist_ok=True)
    return d


# The canonical Adobe page, plus a read-only Internet Archive snapshot used only
# if the live page is unreachable. Both were observed to carry the full spec.
DEFAULT_SOURCE_URL = "https://www.adobe.com/devnet-apps/photoshop/fileformatashtml/"
ARCHIVE_FALLBACK_URL = (
    "https://web.archive.org/web/2id_/"
    "https://www.adobe.com/devnet-apps/photoshop/fileformatashtml/"
)

# A browser-like UA; Adobe's CDN may reject the default urllib/requests agent.
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36 "
    f"{GENERATOR_NAME}/{GENERATOR_VERSION}"
)

# Strings that should appear in the genuine specification. Used as a sanity gate
# so the script fails loudly rather than emitting a wrong-page (e.g. a login or
# error page) as if it were the spec.
EXPECTED_MARKERS = ("8BPS", "Color Mode Data", "File Header")


# ---------------------------------------------------------------------------
# Provenance
# ---------------------------------------------------------------------------
@dataclass
class Provenance:
    """Everything needed to audit where the output came from."""

    requested_url: str
    final_url: str
    http_status: Optional[int]
    retrieved_at_utc: str
    content_sha256: str
    content_bytes: int
    used_fallback: bool
    run_id: str = RUN_ID
    spec_revision_label: str = "unknown"
    spec_copyright: str = "unknown"
    generator: str = GENERATOR_NAME
    generator_version: str = GENERATOR_VERSION


# ---------------------------------------------------------------------------
# Fetching
# ---------------------------------------------------------------------------
def _fetch_one(url: str, timeout: float) -> tuple[bytes, str, int]:
    """Return (raw_bytes, final_url, status_code) or raise on failure."""
    resp = requests.get(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "text/html,*/*"},
        timeout=timeout,
        allow_redirects=True,
    )
    resp.raise_for_status()
    return resp.content, resp.url, resp.status_code


def fetch_spec(
    url: str,
    *,
    allow_fallback: bool = True,
    timeout: float = 30.0,
) -> tuple[bytes, Provenance]:
    """Fetch the spec, optionally falling back to the Internet Archive.

    The SHA-256 and byte count are computed on the *exact* bytes that are then
    parsed, so the provenance hash always matches the rendered content.
    """
    attempts: list[tuple[str, bool]] = [(url, False)]
    if allow_fallback and url == DEFAULT_SOURCE_URL:
        attempts.append((ARCHIVE_FALLBACK_URL, True))

    last_error: Optional[Exception] = None
    for candidate, is_fallback in attempts:
        log.info("fetching %s%s", candidate, " (archive fallback)" if is_fallback else "")
        try:
            raw, final_url, status = _fetch_one(candidate, timeout)
        except Exception as exc:  # network error, 4xx/5xx, timeout, etc.
            last_error = exc
            log.warning("fetch failed for %s: %s", candidate, exc)
            continue

        return raw, Provenance(
            requested_url=candidate,
            final_url=final_url,
            http_status=status,
            retrieved_at_utc=_dt.datetime.now(_dt.timezone.utc).isoformat(),
            content_sha256=hashlib.sha256(raw).hexdigest(),
            content_bytes=len(raw),
            used_fallback=is_fallback,
        )

    raise RuntimeError(
        f"Could not retrieve the specification from any source. Last error: {last_error}"
    )


# ---------------------------------------------------------------------------
# Parsing: walk the DOM in document order, capturing headings / paragraphs /
# tables. Tables and paragraphs are not descended into, to avoid duplicating
# their inner text as stray fragments.
# ---------------------------------------------------------------------------
_WS = re.compile(r"\s+")


def _clean(text: str) -> str:
    return _WS.sub(" ", text.replace("\xa0", " ")).strip()


def _cell_text(node: Tag) -> str:
    """Cell text safe for a Markdown table cell."""
    txt = _clean(node.get_text(separator=" "))
    return txt.replace("|", r"\|")


def _table_to_markdown(table: Tag) -> Optional[str]:
    """Render an HTML table as a GitHub-flavoured Markdown table.

    The first row becomes the header. If a table is empty it is skipped.
    Multi-line cell content is folded with <br> so rows stay on one line.
    """
    rows: list[list[str]] = []
    for tr in table.find_all("tr", recursive=True):
        cells = tr.find_all(["td", "th"], recursive=False)
        if not cells:
            continue
        rows.append([_cell_text(c).replace("\n", "<br>") for c in cells])

    rows = [r for r in rows if any(cell for cell in r)]
    if not rows:
        return None

    width = max(len(r) for r in rows)
    rows = [r + [""] * (width - len(r)) for r in rows]

    header, *body = rows
    out = ["| " + " | ".join(header) + " |",
           "| " + " | ".join(["---"] * width) + " |"]
    out += ["| " + " | ".join(r) + " |" for r in body]
    return "\n".join(out)


@dataclass
class Block:
    kind: str          # "heading" | "para" | "table"
    level: int = 0     # heading depth (1..6) when kind == "heading"
    text: str = ""     # for heading/para
    table_md: str = "" # for table


def _walk(node: Tag, out: list[Block]) -> None:
    for child in node.children:
        if not isinstance(child, Tag):
            continue
        name = child.name.lower()
        if name in ("h1", "h2", "h3", "h4", "h5", "h6"):
            text = _clean(child.get_text(separator=" "))
            if text:
                out.append(Block(kind="heading", level=int(name[1]), text=text))
        elif name == "table":
            md = _table_to_markdown(child)
            if md:
                out.append(Block(kind="table", table_md=md))
            # do not descend into a captured table
        elif name == "p":
            text = _clean(child.get_text(separator=" "))
            if text:
                out.append(Block(kind="para", text=text))
            # paragraph inline content already captured; do not descend
        elif name in ("script", "style", "head", "nav"):
            continue
        else:
            _walk(child, out)


def parse_spec(raw: bytes) -> tuple[list[Block], dict[str, str]]:
    """Parse HTML into an ordered block list and a few spec-level metadata fields."""
    soup = BeautifulSoup(raw, "html.parser")

    full_text = soup.get_text(separator=" ")
    meta: dict[str, str] = {}

    # Revision label, e.g. "November 2019" appearing near the title block.
    m_rev = re.search(
        r"\b(January|February|March|April|May|June|July|August|"
        r"September|October|November|December)\s+(\d{4})\b",
        full_text,
    )
    if m_rev:
        meta["spec_revision_label"] = f"{m_rev.group(1)} {m_rev.group(2)}"

    # Copyright line, e.g. "Copyright © 1991-2019 Adobe Systems Incorporated".
    m_cr = re.search(r"Copyright\s+©\s*([0-9]{4}\s*-\s*[0-9]{4})", full_text)
    if m_cr:
        meta["spec_copyright"] = _clean(m_cr.group(0))

    body = soup.body or soup
    blocks: list[Block] = []
    _walk(body, blocks)
    return blocks, meta


def looks_like_spec(blocks: list[Block]) -> bool:
    joined = " ".join(
        b.text if b.kind != "table" else b.table_md for b in blocks
    )
    return all(marker in joined for marker in EXPECTED_MARKERS)


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------
DISCLAIMER = (
    "This document is a MECHANICAL EXTRACTION from the cited source at the cited "
    "timestamp. Nothing here should be taken for granted. The generator does not "
    "interpret, validate, or correct the specification's content; it only "
    "transcribes the source's headings, paragraphs, and tables. Any statement or "
    "premise not backed by a real logical definition or a verifiable reference may "
    "be invalid, erroneous, or the product of upstream error. The single "
    "authoritative reference is the live source URL recorded below; verify every "
    "detail against it. The content of the specification is Adobe's; this file's "
    "structure is the only thing produced by the generator."
)


def _yaml_escape(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def render_markdown(blocks: list[Block], prov: Provenance) -> str:
    fm: list[str] = ["---"]
    fm.append(f"title: {_yaml_escape('Adobe Photoshop PSD/PSB File Format - Extracted Reference')}")
    fm.append(f"requested_url: {_yaml_escape(prov.requested_url)}")
    fm.append(f"final_url: {_yaml_escape(prov.final_url)}")
    fm.append(f"retrieved_at_utc: {_yaml_escape(prov.retrieved_at_utc)}")
    fm.append(f"http_status: {prov.http_status if prov.http_status is not None else 'null'}")
    fm.append(f"content_sha256: {_yaml_escape(prov.content_sha256)}")
    fm.append(f"content_bytes: {prov.content_bytes}")
    fm.append(f"used_archive_fallback: {str(prov.used_fallback).lower()}")
    fm.append(f"run_id: {_yaml_escape(prov.run_id)}")
    fm.append(f"spec_revision_label: {_yaml_escape(prov.spec_revision_label)}")
    fm.append(f"spec_copyright: {_yaml_escape(prov.spec_copyright)}")
    fm.append(f"generator: {_yaml_escape(prov.generator)}")
    fm.append(f"generator_version: {_yaml_escape(prov.generator_version)}")
    fm.append("disclaimer: >")
    for line in textwrap.wrap(DISCLAIMER, width=88):
        fm.append(f"  {line}")
    fm.append("---")
    fm.append("")

    # A short, visible provenance banner in the body as well (frontmatter is not
    # always rendered by Markdown viewers).
    banner = [
        "# Adobe Photoshop PSD/PSB File Format — Extracted Reference",
        "",
        "> **Provenance.** "
        f"Extracted from `{prov.final_url}` "
        f"on {prov.retrieved_at_utc} "
        f"(HTTP {prov.http_status}; "
        f"SHA-256 `{prov.content_sha256[:16]}…`; "
        f"{prov.content_bytes} bytes; "
        f"run `{prov.run_id}`; "
        f"revision: {prov.spec_revision_label}; {prov.spec_copyright}). "
        + ("Retrieved via Internet Archive fallback. " if prov.used_fallback else "")
        + "This is a mechanical transcription; see the `disclaimer` in the frontmatter.",
        "",
    ]

    out: list[str] = ["\n".join(fm), "\n".join(banner)]

    for b in blocks:
        if b.kind == "heading":
            # Re-base headings to start at level 2 so the document has a single H1.
            level = min(b.level + 1, 6)
            out.append(f"{'#' * level} {b.text}")
        elif b.kind == "para":
            out.append(b.text)
        elif b.kind == "table":
            out.append(b.table_md)
        out.append("")  # blank line between blocks

    return "\n".join(out).rstrip() + "\n"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _positive_seconds(value: str) -> float:
    """argparse type: a finite timeout greater than zero."""
    try:
        seconds = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid float value: '{value}'") from None
    if not (math.isfinite(seconds) and seconds > 0):
        raise argparse.ArgumentTypeError(f"must be a positive number of seconds (got: {value})")
    return seconds


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog=TOOL,
        description="Generate a provenance-stamped Markdown reference of the PSD/PSB "
        "format from Adobe's authoritative specification.",
    )
    parser.add_argument("--url", default=DEFAULT_SOURCE_URL, help="source URL to fetch")
    parser.add_argument("-o", "--output", default=None,
                        help="Markdown output path (default: var/out/%s/<run-id>/psd_spec.md)" % TOOL)
    parser.add_argument("--no-fallback", action="store_true",
                        help="do not fall back to the Internet Archive snapshot")
    parser.add_argument("--save-html", action="store_true",
                        help="also write the exact fetched bytes (source.html) beside the output")
    parser.add_argument("--json", action="store_true",
                        help="also write a JSON provenance sidecar (provenance.json) beside the output")
    parser.add_argument("--timeout", type=_positive_seconds, default=30.0, help="HTTP timeout (s)")
    parser.add_argument("--allow-unverified", action="store_true",
                        help="emit output even if expected spec markers are absent")
    args = parser.parse_args(argv)

    # Resolve where this run writes. Default: a run-stamped dir under var/out.
    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
    else:
        out_path = run_out_dir() / "psd_spec.md"
    base = out_path.parent

    try:
        raw, prov = fetch_spec(
            args.url, allow_fallback=not args.no_fallback, timeout=args.timeout
        )
    except Exception as exc:
        log.error("%s", exc)
        return 4

    blocks, meta = parse_spec(raw)
    prov.spec_revision_label = meta.get("spec_revision_label", prov.spec_revision_label)
    prov.spec_copyright = meta.get("spec_copyright", prov.spec_copyright)

    if not looks_like_spec(blocks) and not args.allow_unverified:
        log.error(
            "retrieved content is missing expected spec markers %s. "
            "Refusing to write a possibly-wrong document. "
            "Re-run with --allow-unverified to override.",
            EXPECTED_MARKERS,
        )
        return 3

    out_path.write_text(render_markdown(blocks, prov), encoding="utf-8")

    if args.save_html:
        (base / "source.html").write_bytes(raw)
        log.info("wrote %s", base / "source.html")

    if args.json:
        (base / "provenance.json").write_text(
            json.dumps(asdict(prov), indent=2, ensure_ascii=False), encoding="utf-8"
        )
        log.info("wrote %s", base / "provenance.json")

    n_tables = sum(1 for b in blocks if b.kind == "table")
    n_head = sum(1 for b in blocks if b.kind == "heading")
    log.info(
        "wrote %s (%d headings, %d tables, %d source bytes, sha256 %s…%s)",
        out_path, n_head, n_tables, prov.content_bytes, prov.content_sha256[:16],
        ", archive fallback" if prov.used_fallback else "",
    )

    print(out_path)  # data on stdout: the path we produced
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
