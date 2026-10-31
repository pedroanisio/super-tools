#!/usr/bin/env python3
# MANPAGE >>>
# NAME
#     docray-html — schema-aware renderer for pdf-extract output bundles
# NEEDS
#     binary: python3; schema packages for validation; credential: none; service: none.
# SYNOPSIS
#     docray-html <bundle.json|-> [-o OUT|-] [--format html|md|json]
#                 [--validate] [--strict] [--no-validate] [--schemas DIR]
# DESCRIPTION
#     Turns any pdf-extract JSON output into a readable document. It reads the
#     pdf-extract JSON Schemas as its source of truth: it auto-detects which
#     output shape the input is (extract-report, docray-ingest, or a bare
#     datacite-resource), validates it against that schema and reports any
#     off-contract violations, then renders the shape it found.
#
#     A docray-ingest bundle (has pages) renders as a full, self-contained HTML
#     "book": cover, per-page reconstruction (headings / paragraphs / code
#     blocks, auto-detected section TOC), embedded-image cards, extraction
#     diagnostics and a provenance table. A metadata-only report (extract-report
#     or bare resource) renders as a compact metadata "record card". --format
#     md and json emit the same content as Markdown or a machine-readable
#     summary (shape, validity, metadata, counts).
#
#     Schemas are located from the repo first ($ST_ROOT/docs/shared/schemas or
#     tools/pdf-extract/schemas) and fall back to the copies vendored beside the
#     tool, so it works outside the repo too. If the `jsonschema` package is
#     importable it is used for full draft-07 validation; otherwise a built-in
#     validator covers the constructs these schemas use.
#
#     Data goes to stdout when piped; when run interactively without -o the
#     rendered file is written under var/out/docray-html/<run-id>/ and its path
#     is logged to stderr. Diagnostics always go to stderr.
# OPTIONS
#     -o, --output PATH  write here ('-' = stdout). Default: stdout when piped,
#                        else var/out/docray-html/<run-id>/<name>.<ext>
#     --format FMT       html (default), md, or json
#     --validate         validate only; print a report and exit (0 valid, 1 not)
#     --strict           in render mode, exit non-zero if the bundle is invalid
#     --no-validate      skip validation (still detects shape and renders)
#     --schemas DIR      override the schema directory
# EXIT STATUS
#     0  ok            1  invalid bundle (--validate/--strict) or render error
#     2  usage error (bad option, missing argument, invalid value)
#     3  unreadable, malformed or unrecognized input; validation schemas unavailable
# ENVIRONMENT
#     ST_ROOT           repo root; used to find the live schema copies
#     ST_VAR            output tree root (default $ST_ROOT/var)
#     ST_RUN_ID         stamps the default output dir
#     ST_LOG_LEVEL      debug | info | warn | error   (default info)
# EXAMPLES
#     pdf-extract paper.pdf --ingest | docray-html - -o book.html
#     docray-html report.json --format md -o -           # Markdown to stdout
#     docray-html bundle.json --validate                 # contract check only
#     docray-html bundle.json --format json --no-validate
# KEYWORDS
#     pdf-extract docray datacite ingest bundle schema validate jsonschema
#     html render book metadata provenance report markdown json contract
#     draft-07 pages images layout-runs word-spans scan-score reconstruct viewer
# SEE ALSO
#     pdf-extract - st-man - README.md
# MANPAGE <<<
"""docray-html — render pdf-extract output bundles, guided by their schemas."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import NoReturn

import contract as contract_mod
import render as render_mod
from normalize import build_view

_LEVELS = {"debug": 10, "info": 20, "warn": 30, "error": 40}
_LEVEL = _LEVELS.get(os.environ.get("ST_LOG_LEVEL", "info").lower(), 20)


def log(level: str, msg: str) -> None:
    if _LEVELS.get(level, 20) >= _LEVEL:
        sys.stderr.write(f"docray-html: {level}: {msg}\n")


def die(msg: str, code: int = 3) -> NoReturn:
    log("error", msg)
    raise SystemExit(code)


EXT = {"html": "html", "md": "md", "json": "json"}


def parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="docray-html", add_help=True,
                                description="Schema-aware renderer for pdf-extract bundles.")
    p.add_argument("input", help="pdf-extract JSON bundle, or '-' for stdin")
    p.add_argument("-o", "--output", help="output path, or '-' for stdout")
    p.add_argument("--format", choices=("html", "md", "json"), default="html")
    p.add_argument("--validate", action="store_true", help="validate only, then exit")
    p.add_argument("--strict", action="store_true", help="fail render if invalid")
    p.add_argument("--no-validate", dest="validate_step", action="store_false",
                   help="skip validation entirely")
    p.add_argument("--schemas", help="override schema directory")
    return p.parse_args(argv)


def read_input(spec: str) -> dict:
    try:
        text = sys.stdin.read() if spec == "-" else Path(spec).read_text(encoding="utf-8")
    except FileNotFoundError:
        die(f"input not found: {spec}")
    except OSError as exc:
        die(f"cannot read input: {exc}")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        die(f"input is not valid JSON: {exc}")
    if not isinstance(data, dict):
        die("input JSON must be an object (a pdf-extract bundle)")
    return data


def default_output(fmt: str, source_name: str) -> Path:
    var = os.environ.get("ST_VAR") or str(Path(os.environ.get("ST_ROOT", ".")) / "var")
    run_id = os.environ.get("ST_RUN_ID", "run")
    out_dir = Path(var) / "out" / "docray-html" / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = Path(source_name).stem or "bundle"
    return out_dir / f"{stem}.{EXT[fmt]}"


def validation_report(data: dict, shape: str, contract: contract_mod.Contract,
                      do_validate: bool) -> dict:
    if not do_validate:
        return {"shape": shape, "valid": None, "violations": [],
                "schema_source": str(contract.source_dir)}
    viols = contract.validate(data, shape)
    return {
        "shape": shape,
        "valid": len(viols) == 0,
        "violations": [str(x) for x in viols],
        "schema_source": str(contract.source_dir),
    }


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    data = read_input(args.input)
    source_name = "stdin" if args.input == "-" else Path(args.input).name

    try:
        contract = contract_mod.load_contract(args.schemas)
    except FileNotFoundError as exc:
        if args.validate:
            die(str(exc), 3)
        log("warn", f"{exc}; rendering without schema validation")
        contract = contract_mod.Contract(store={}, source_dir=None)

    shape = contract.detect(data) if contract.store else _fallback_shape(data)
    if shape is None:
        die("could not recognize this as a pdf-extract bundle (no matching shape)")
    log("info", f"detected shape: {shape}"
        + (f" (schemas: {contract.source_dir})" if contract.source_dir else " (no schemas)"))

    do_validate = args.validate_step and bool(contract.store)
    report = validation_report(data, shape, contract, do_validate)

    if do_validate and not report["valid"]:
        for line in report["violations"][:20]:
            log("warn", f"violation: {line}")

    # Validate-only mode: emit the report, exit on validity.
    if args.validate:
        sys.stdout.write(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
        return 0 if report["valid"] else 1

    view = build_view(data, shape, source_name)
    if args.format == "html":
        out = render_mod.render_html(view, report, data)
    elif args.format == "md":
        out = render_mod.render_md(view, report, data)
    else:
        out = render_mod.render_json(view, report)

    # Resolve output sink.
    if args.output == "-":
        sys.stdout.write(out)
    elif args.output:
        dest = Path(args.output)
        if dest.parent and not dest.parent.exists():
            dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(out, encoding="utf-8")
        log("info", f"wrote {dest} ({len(out):,} bytes)")
    elif sys.stdout.isatty():
        dest = default_output(args.format, source_name)
        dest.write_text(out, encoding="utf-8")
        log("info", f"wrote {dest} ({len(out):,} bytes)")
    else:
        sys.stdout.write(out)

    if args.strict and report["valid"] is False:
        log("error", f"bundle failed schema validation ({len(report['violations'])} violation(s))")
        return 1
    return 0


def _fallback_shape(data: dict) -> str | None:
    """Shape detection without loaded schemas (schemas unavailable)."""
    keys = set(data)
    if "document" in keys and ("pages" in keys or "extraction" in keys):
        return "docray-ingest"
    if "resource" in keys and "provenance" in keys:
        return "extract-report"
    if {"identifier", "creators", "titles", "publisher"} & keys:
        return "datacite-resource"
    return None


if __name__ == "__main__":
    raise SystemExit(main())
