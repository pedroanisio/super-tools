#!/usr/bin/env python3
"""spec-vendor — mirror a catalog of specs into a directory tree with provenance."""
# MANPAGE >>>
# NAME
#     spec-vendor — vendor a catalog of specifications with SHA-256 provenance
# NEEDS
#     binary: python3; adapter dependencies; credential: none; service: catalog source websites.
# SYNOPSIS
#     spec-vendor --catalog FILE [--dest DIR] [--adapter KEY]...
#                 [--force | --check] [--allow-unverified] [--no-derive]
#                 [--list] [--timeout S]
# DESCRIPTION
#     Downloads the specs described by a JSON catalog into
#     <dest>/<adapter-key>/, writing each file's source URL, fetch time,
#     content-type, byte size, and SHA-256 into a per-adapter _meta.json. The
#     point is traceability: every vendored artifact is auditable against the
#     recorded hash.
#
#     Robustness, per catalog file: `fallback_urls` are tried if the primary
#     fails; a two-User-Agent strategy retries access-denied hosts with a
#     browser UA; and `markers` (strings that must appear in the page) gate out
#     a wrong page that returned HTTP 200 — refused unless --allow-unverified.
#
#     Optionally, files marked `"derive": "markdown"` also get a mechanical
#     HTML->Markdown transcription under <key>/derived/ with its own SHA-256 and
#     a measured coverage ratio. The pristine bytes are always authoritative.
#
#     Re-runs skip files already present whose hash still matches; adapters
#     flagged as having no formal spec get a _NO_SPEC.md stub instead. The tool
#     ships no project-specific knowledge — point --catalog at your own file.
#     See catalog.example.json and README.md for the schema.
#
#     With --dest omitted, output lands run-stamped under
#     var/out/spec-vendor/<run-id>/ (a preview). Vendor into a tracked location
#     by passing --dest explicitly, e.g. --dest vendor/specs.
# OPTIONS
#     --catalog FILE     catalog JSON to vendor (required)
#     --dest DIR         destination root (default: var/out/spec-vendor/<run-id>)
#     --adapter KEY      restrict to one or more adapter keys (repeatable)
#     --force            re-download (and re-derive) everything
#     --check            verify on-disk SHAs against _meta.json; do not download
#     --allow-unverified vendor content even if expected markers are absent
#     --no-derive        skip the derived-Markdown layer even if a catalog asks for it
#     --list             list the catalog's adapters and exit
#     --timeout S        HTTP timeout in seconds (default 30)
# EXIT STATUS
#     0  ok / all present / --check passed
#     1  a download, marker gate, or derivation failed
#     2  usage error (bad option, missing argument, invalid value)
#     3  invalid catalog
#     4  --check found a hash mismatch or on-disk drift
# ENVIRONMENT
#     ST_VAR, ST_RUN_ID, ST_LOG_LEVEL — set by the launcher (see README).
# EXAMPLES
#     spec-vendor --catalog specs.json --dest vendor/specs
#     spec-vendor --catalog specs.json --dest vendor/specs --check
#     spec-vendor --catalog specs.json --adapter epub --force
#     spec-vendor --catalog specs.json --list
# KEYWORDS
#     spec specification vendor mirror download fetch provenance sha256 hash
#     catalog audit traceability meta json checksum markdown derive fallback
#     markers html transcription
# SEE ALSO
#     st-man - psd-spec-fetch - README.md
# MANPAGE <<<

from __future__ import annotations

import argparse
import datetime as _dt
import logging
import os
import sys
from pathlib import Path

from catalog import AdapterSpec, CatalogError, load_catalog
from fetch import DEFAULT_TIMEOUT_SECONDS
from vendor import check_adapter, fetch_adapter

TOOL = "spec-vendor"

# ── super-tools runtime: var/ output, per-run id, stderr logging ──────
# ST_VAR / ST_RUN_ID are set by the launcher; fall back for direct invocation.
VAR = Path(os.environ.get("ST_VAR") or Path(__file__).resolve().parents[2] / "var")
RUN_ID = os.environ.get("ST_RUN_ID") or (
    _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + os.urandom(3).hex()
)
os.environ["ST_RUN_ID"] = RUN_ID

logging.basicConfig(
    level=os.environ.get("ST_LOG_LEVEL", "info").upper(),
    format="%(levelname)s " + TOOL + ": %(message)s",
    stream=sys.stderr,
)
log = logging.getLogger(TOOL)


def run_out_dir() -> Path:
    """Created, run-stamped output dir: var/out/spec-vendor/<run-id>/."""
    d = VAR / "out" / TOOL / RUN_ID
    d.mkdir(parents=True, exist_ok=True)
    return d


def _select(adapters: list[AdapterSpec], keys: list[str] | None) -> list[AdapterSpec]:
    if not keys:
        return adapters
    known = {a.key for a in adapters}
    unknown = [k for k in keys if k not in known]
    if unknown:
        raise CatalogError(
            f"unknown adapter key(s): {', '.join(unknown)}. "
            f"Known: {', '.join(sorted(known))}."
        )
    wanted = set(keys)
    return [a for a in adapters if a.key in wanted]


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog=TOOL, description=__doc__)
    p.add_argument("--catalog", required=True, help="catalog JSON to vendor")
    p.add_argument("--dest", default=None,
                   help="destination root (default: var/out/%s/<run-id>)" % TOOL)
    p.add_argument("--adapter", action="append", metavar="KEY",
                   help="restrict to one or more adapter keys (repeatable)")
    p.add_argument("--force", action="store_true",
                   help="re-download (and re-derive) everything")
    p.add_argument("--check", action="store_true",
                   help="verify on-disk SHAs against _meta.json without downloading")
    p.add_argument("--allow-unverified", action="store_true",
                   help="vendor content even if expected markers are absent")
    p.add_argument("--no-derive", action="store_true",
                   help="skip the derived-Markdown layer even if a catalog asks for it")
    p.add_argument("--list", action="store_true",
                   help="list the catalog's adapters and exit")
    p.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SECONDS,
                   help="HTTP timeout in seconds (default 30)")
    args = p.parse_args(argv)

    if args.force and args.check:
        p.error("--force and --check are mutually exclusive")

    try:
        adapters = load_catalog(Path(args.catalog))
    except CatalogError as exc:
        log.error("%s", exc)
        return 3

    try:
        adapters = _select(adapters, args.adapter)
    except CatalogError as exc:
        p.error(str(exc))

    if args.list:
        for a in adapters:
            kind = "NO SPEC" if a.is_no_spec else f"{len(a.files)} file(s)"
            print(f"{a.key:16} {a.name} {a.spec_version} — {kind}")  # data -> stdout
        return 0

    dest = Path(args.dest) if args.dest else run_out_dir()
    dest.mkdir(parents=True, exist_ok=True)

    if args.check:
        log.info("checking %d adapter(s) in %s", len(adapters), dest)
        all_errors: list[str] = []
        for spec in adapters:
            errors = check_adapter(spec, dest)
            all_errors.extend(errors)
            log.info("[%s] %s", spec.key, "ok" if not errors else "DRIFT")
        print(dest)  # data -> stdout
        if all_errors:
            for line in all_errors:
                log.error("%s", line)
            return 4
        log.info("all checked specs match recorded SHAs")
        return 0

    log.info("vendoring %d adapter(s) into %s", len(adapters), dest)
    all_errors = []
    for spec in adapters:
        meta, errors = fetch_adapter(
            spec, dest,
            force=args.force,
            allow_unverified=args.allow_unverified,
            derive_enabled=not args.no_derive,
            timeout=args.timeout,
        )
        all_errors.extend(errors)
        if spec.is_no_spec:
            log.info("[%s] no formal spec — stub written", spec.key)
        else:
            log.info("[%s] %d file(s) present", spec.key, len(meta.get("files", [])))

    print(dest)  # data on stdout: the destination we wrote into
    if all_errors:
        for line in all_errors:
            log.error("%s", line)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
