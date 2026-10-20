#!/usr/bin/env python3
"""
pdf-to-text — extract the text of a PDF to plain text (or structured JSON).

A thin, robust wrapper over PyMuPDF: opens one or more PDFs, pulls the text in
natural reading order (or layout-preserving order with --layout), optionally
restricts to a page range, and either streams the text to stdout (--stdout) or
writes a run-stamped .txt per input under var/out/ with a provenance manifest.
Image-only/scanned pages yield no text from a normal extract; --ocr runs them
through Tesseract instead.
"""

from __future__ import annotations

# MANPAGE >>>
# NAME
#     pdf-to-text — extract a PDF's text to plain text or JSON
# SYNOPSIS
#     pdf-to-text FILE... [-p RANGE] [--layout] [--json] [--ocr [--ocr-lang L]]
#                 [--stdout] [-o PATH] [--page-markers] [--password PW]
# DESCRIPTION
#     Extracts the text content of each PDF FILE using PyMuPDF. By default the
#     text is written run-stamped to var/out/pdf-to-text/<run-id>/<name>.txt and
#     the path(s) are printed on stdout, alongside a manifest.json recording
#     provenance (source path, SHA-256, pages, char count, mode). Use --stdout to
#     stream the extracted text itself to stdout instead (pipe-friendly).
#
#     Pages are separated by a form feed (U+000C), like pdftotext; --page-markers
#     adds a human "----- page N -----" banner. --layout preserves the on-page
#     reading order more faithfully (sorted by position). --json emits a per-page
#     [{page,text,chars}] array. Image-only pages produce no text unless --ocr is
#     given (needs the Tesseract engine installed).
# OPTIONS
#     -p, --pages RANGE   1-based page selection, e.g. '1-5,8,12-' (default: all)
#     --layout            preserve layout/reading order (position-sorted)
#     --json              emit structured JSON per page instead of plain text
#     --ocr               OCR image-only pages via Tesseract
#     --ocr-lang LANGS    Tesseract language(s), e.g. 'eng', 'por+eng' (default eng)
#     --stdout            stream extracted text to stdout (don't write files)
#     -o, --output PATH   output file (single input) or directory (multiple)
#     --page-markers      insert a '----- page N -----' banner before each page
#     --password PW       password for an encrypted PDF
#     -h, --help          show this manpage
# ENVIRONMENT
#     ST_VAR, ST_RUN_ID, ST_LOG_LEVEL — set by the launcher.
# EXIT STATUS
#     0  text extracted   2  a PDF yielded no text (scanned? try --ocr)
#     1  bad input/usage   130  interrupted
# KEYWORDS
#     pdf text extract convert plaintext ocr scanned pages document mupdf
#     pymupdf fitz layout json content parse pdftotext
# SEE ALSO
#     extract-url - transcribe - st-man
# MANPAGE <<<

import argparse
import hashlib
import json
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

try:
    import pymupdf as fitz  # PyMuPDF >= 1.24 exposes the `pymupdf` name
except ImportError:
    try:
        import fitz  # older PyMuPDF
    except ImportError:
        print("PyMuPDF not installed. Run: uv pip install pymupdf "
              "(or: cd tools/pdf-to-text && uv venv .venv && uv pip install -r requirements.txt)",
              file=sys.stderr)
        sys.exit(1)

# Ephemeral output lives under var/ (git-ignored); ST_VAR/ST_RUN_ID come from the
# launcher, with fallbacks for a bare `python3 main.py` run. Each run is stamped.
VAR = Path(os.environ.get("ST_VAR") or Path(__file__).resolve().parents[2] / "var")
RUN_ID = os.environ.get("ST_RUN_ID") or (
    datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + os.urandom(3).hex()
)
os.environ["ST_RUN_ID"] = RUN_ID
_DEFAULT_OUTDIR = VAR / "out" / "pdf-to-text" / RUN_ID

# Diagnostics -> stderr (level from ST_LOG_LEVEL); the produced paths/text are the
# tool's data and go to stdout. See README "Logging".
logging.basicConfig(
    level=os.environ.get("ST_LOG_LEVEL", "info").upper(),
    format="%(levelname)s pdf-to-text: %(message)s",
    stream=sys.stderr,
)
log = logging.getLogger("pdf-to-text")

PAGE_SEP = "\f"  # form feed, the pdftotext convention


def parse_pages(spec: str, n: int) -> list[int]:
    """'1-5,8,12-' (1-based, inclusive) -> sorted 0-based page indices within [0,n)."""
    out: set[int] = set()
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            if "-" in part:
                a, _, b = part.partition("-")
                start = int(a) if a.strip() else 1
                end = int(b) if b.strip() else n
            else:
                start = end = int(part)
        except ValueError:
            raise ValueError(f"bad page range: {part!r}") from None
        if start < 1 or end < start:
            raise ValueError(f"bad page range: {part!r}")
        out.update(range(start - 1, min(end, n)))  # clamp to last page
    return sorted(out)


def extract_doc(doc, pages: list[int], layout: bool, ocr: bool, ocr_lang: str) -> list[dict]:
    """Return [{page (1-based), text, chars}] for the selected pages."""
    flags = "text"
    out = []
    for i in pages:
        page = doc[i]
        if ocr:
            try:
                tp = page.get_textpage_ocr(flags=0, language=ocr_lang, full=True)
                text = page.get_text(flags, textpage=tp)
            except Exception as exc:  # OCR unavailable or page un-OCRable
                log.warning("OCR failed on page %d (%s); falling back to plain extract", i + 1, exc)
                text = page.get_text(flags, sort=layout)
        else:
            text = page.get_text(flags, sort=layout)
        out.append({"page": i + 1, "text": text.rstrip("\n"), "chars": len(text.strip())})
    return out


def render_text(per_page: list[dict], page_markers: bool) -> str:
    parts = []
    for p in per_page:
        body = p["text"]
        if page_markers:
            body = f"----- page {p['page']} -----\n{body}"
        parts.append(body)
    return PAGE_SEP.join(parts)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def process(path: Path, args) -> tuple[str, dict]:
    """Open one PDF, extract, return (output_string, manifest_entry)."""
    doc = fitz.open(path)
    try:
        if doc.needs_pass:
            if not doc.authenticate(args.password or ""):
                raise PermissionError(f"{path.name} is password-protected; pass --password")
        n = doc.page_count
        pages = parse_pages(args.pages, n) if args.pages else list(range(n))
        if not pages:
            raise ValueError(f"page selection {args.pages!r} matched no pages (1-{n})")

        per_page = extract_doc(doc, pages, args.layout, args.ocr, args.ocr_lang)
        total_chars = sum(p["chars"] for p in per_page)

        if args.json:
            output = json.dumps(per_page, ensure_ascii=False, indent=2)
        else:
            output = render_text(per_page, args.page_markers)

        meta = doc.metadata or {}
        manifest = {
            "source": str(path),
            "source_abspath": str(path.resolve()),
            "sha256": sha256_file(path),
            "page_count": n,
            "pages_extracted": [p["page"] for p in per_page],
            "char_count": total_chars,
            "mode": "json" if args.json else ("layout" if args.layout else "text"),
            "ocr": bool(args.ocr),
            "ocr_lang": args.ocr_lang if args.ocr else None,
            "title": meta.get("title") or None,
            "author": meta.get("author") or None,
            "pymupdf_version": getattr(fitz, "__version__", getattr(fitz, "version", ["?"])[0]),
            "run_id": RUN_ID,
            "extracted_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
    finally:
        doc.close()
    if total_chars == 0 and not args.ocr:
        log.warning("%s yielded no text — it may be scanned/image-only; try --ocr "
                    "(needs the Tesseract engine).", path.name)
    return output, manifest


class _ArgumentParser(argparse.ArgumentParser):
    """argparse with exit 1 on usage errors: status 2 is reserved for "no text"."""

    def error(self, message: str):
        self.print_usage(sys.stderr)
        self.exit(1, f"{self.prog}: error: {message}\n")


def main() -> int:
    p = _ArgumentParser(description=__doc__.strip().splitlines()[0])
    p.add_argument("files", nargs="+", type=Path, help="PDF file(s) to extract.")
    p.add_argument("-p", "--pages", help="1-based page selection, e.g. '1-5,8,12-'.")
    p.add_argument("--layout", action="store_true",
                   help="Preserve layout/reading order (position-sorted).")
    p.add_argument("--json", action="store_true",
                   help="Emit structured per-page JSON instead of plain text.")
    p.add_argument("--ocr", action="store_true",
                   help="OCR image-only pages via Tesseract.")
    p.add_argument("--ocr-lang", default="eng",
                   help="Tesseract language(s), e.g. 'eng' or 'por+eng' (default: eng).")
    p.add_argument("--stdout", action="store_true",
                   help="Stream extracted text to stdout instead of writing files.")
    p.add_argument("-o", "--output", type=Path,
                   help="Output file (single input) or directory (multiple inputs).")
    p.add_argument("--page-markers", action="store_true",
                   help="Insert a '----- page N -----' banner before each page.")
    p.add_argument("--password", help="Password for an encrypted PDF.")
    args = p.parse_args()

    missing = [f for f in args.files if not f.is_file()]
    if missing:
        for f in missing:
            log.error("no such file: %s", f)
        return 1

    ext = ".json" if args.json else ".txt"

    # Resolve where files go (when not streaming to stdout).
    out_dir = None
    out_file = None
    if not args.stdout:
        if args.output and len(args.files) == 1 and not args.output.is_dir():
            out_file = args.output
            out_dir = args.output.parent
        else:
            out_dir = args.output if args.output else _DEFAULT_OUTDIR
        out_dir.mkdir(parents=True, exist_ok=True)

    manifests = []
    any_empty = False
    rc = 0
    for f in args.files:
        try:
            output, manifest = process(f, args)
        except (PermissionError, ValueError) as exc:
            log.error("%s", exc)
            rc = 1
            continue
        except Exception as exc:
            log.error("failed to read %s: %s", f, exc)
            rc = 1
            continue
        manifests.append(manifest)
        any_empty = any_empty or manifest["char_count"] == 0

        if args.stdout:
            if len(args.files) > 1:
                log.info("---- %s ----", f.name)
            sys.stdout.write(output)
            sys.stdout.write("\n" if not output.endswith("\n") else "")
        else:
            dest = out_file if out_file else (out_dir / (f.stem + ext))
            dest.write_text(output, encoding="utf-8")
            log.info("%s: %d page(s), %d chars%s", f.name,
                     len(manifest["pages_extracted"]), manifest["char_count"],
                     " [ocr]" if args.ocr else "")
            print(dest)  # data on stdout = the produced path

    if not args.stdout and manifests:
        (out_dir / "manifest.json").write_text(
            json.dumps(manifests if len(manifests) > 1 else manifests[0],
                       ensure_ascii=False, indent=2), encoding="utf-8")

    if rc:
        return rc
    return 2 if any_empty else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
