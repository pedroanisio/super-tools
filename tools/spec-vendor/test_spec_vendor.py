#!/usr/bin/env python3
"""Self-test for spec-vendor — run: python3 test_spec_vendor.py

Fully offline: the fetch path is exercised with an injected fake downloader
(no network). Covers catalog parsing/validation, the fetch engine (fallback +
dual-UA retry), the marker sanity gate, the vendor round-trip (fetch → meta →
check, drift, skip-if-present, force), the derived-Markdown layer, and no-spec
handling.
"""
from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import urllib.error
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))

import catalog as C  # noqa: E402
import derive as D  # noqa: E402
import fetch as F  # noqa: E402
import vendor as V  # noqa: E402
import main as M  # noqa: E402

OK: list[tuple[str, bool]] = []


def check(name: str, cond: object) -> None:
    OK.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name)


def write_catalog(tmp: Path, doc: dict, name: str = "catalog.json") -> Path:
    path = tmp / name
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


def make_dl(payloads: dict, *, deny_tool_ua: tuple = (), record: list | None = None):
    """A downloader over a dict of url -> (body, content_type).

    URLs in `deny_tool_ua` raise 403 for the honest tool UA (forcing a browser-UA
    retry); URLs absent from `payloads` raise URLError (forcing a fallback).
    """
    def dl(url: str, timeout: float, ua: str):
        if record is not None:
            record.append((url, ua))
        if url in deny_tool_ua and ua == F.UA_TOOL:
            raise urllib.error.HTTPError(url, 403, "Forbidden", {}, None)
        if url not in payloads:
            raise urllib.error.URLError(f"no route to {url}")
        body, ctype = payloads[url]
        return body, ctype, url, 200
    return dl


HTML = (
    b"<html><head><title>T</title><style>x{}</style></head><body>"
    b"<h1>Hello Spec 3.3</h1><p>Intro about the Package Document.</p>"
    b"<h2>Types</h2><ul><li>string</li><li>integer</li></ul>"
    b"<table><tr><th>Field</th><th>Size</th></tr><tr><td>magic</td><td>4</td></tr></table>"
    b"</body></html>"
)


with tempfile.TemporaryDirectory() as _td:
    tmp = Path(_td)

    # ── catalog parsing (incl. new fields) ───────────────────────────
    cat = write_catalog(tmp, {"adapters": [
        {"key": "avro", "name": "Apache Avro", "spec_version": "1.11",
         "files": [{"url": "https://ex/spec.html", "description": "d",
                    "fallback_urls": ["https://arch/spec.html"],
                    "markers": ["Hello Spec"], "derive": "markdown"}]},
        {"key": "graphql", "name": "GraphQL", "spec_version": "Oct2021",
         "base_url": "https://ex/spec/",
         "files": [{"path": "Section%201%20--%20Overview.md"}]},
        {"key": "ts", "name": "TypeScript", "spec_version": "5.7",
         "no_spec_reason": "no formal spec", "no_spec_closest_reference": "the handbook"},
    ]})
    adapters = C.load_catalog(cat)
    a_avro, a_graphql, a_ts = adapters
    check("catalog: 3 adapters parsed", len(adapters) == 3)
    check("catalog: filename derived from url", a_avro.files[0].filename == "spec.html")
    check("catalog: fallback_urls parsed", a_avro.files[0].fallback_urls == ("https://arch/spec.html",))
    check("catalog: markers parsed", a_avro.files[0].markers == ("Hello Spec",))
    check("catalog: derive parsed", a_avro.files[0].derive == "markdown")
    check("catalog: base_url joined onto path",
          a_graphql.files[0].url == "https://ex/spec/Section%201%20--%20Overview.md")
    check("catalog: filename percent-decoded", a_graphql.files[0].filename == "Section 1 -- Overview.md")
    check("catalog: no-spec adapter flagged", a_ts.is_no_spec)

    # ── catalog validation errors ────────────────────────────────────
    def expect_error(name: str, doc: dict) -> None:
        try:
            C.load_catalog(write_catalog(tmp, doc, "bad.json"))
            check(name, False)
        except C.CatalogError:
            check(name, True)

    expect_error("reject: missing key",
                 {"adapters": [{"name": "x", "spec_version": "1", "files": [{"url": "u"}]}]})
    expect_error("reject: both url and path",
                 {"adapters": [{"key": "k", "name": "x", "spec_version": "1",
                                "files": [{"url": "u", "path": "p"}]}]})
    expect_error("reject: path without base_url",
                 {"adapters": [{"key": "k", "name": "x", "spec_version": "1", "files": [{"path": "p"}]}]})
    expect_error("reject: filename with separator",
                 {"adapters": [{"key": "k", "name": "x", "spec_version": "1",
                                "files": [{"url": "u", "filename": "a/b"}]}]})
    expect_error("reject: leading-underscore filename (reserved)",
                 {"adapters": [{"key": "k", "name": "x", "spec_version": "1",
                                "files": [{"url": "u", "filename": "_meta.json"}]}]})
    expect_error("reject: bad derive value",
                 {"adapters": [{"key": "k", "name": "x", "spec_version": "1",
                                "files": [{"url": "u", "derive": "pdf"}]}]})
    expect_error("reject: duplicate adapter key",
                 {"adapters": [
                     {"key": "k", "name": "x", "spec_version": "1", "files": [{"url": "u"}]},
                     {"key": "k", "name": "y", "spec_version": "2", "files": [{"url": "v"}]}]})
    expect_error("reject: no files and no no_spec_reason",
                 {"adapters": [{"key": "k", "name": "x", "spec_version": "1"}]})

    # ── fetch engine: fallback + dual-UA retry ───────────────────────
    ctype = "text/html; charset=utf-8"
    # primary URL is unreachable → falls back to the archive URL
    rec: list = []
    dl_fb = make_dl({"https://arch/spec.html": (HTML, ctype)}, record=rec)
    res = F.fetch_with_fallback(a_avro.files[0], download=dl_fb)
    check("fetch: falls back to archive url", res.used_fallback and res.body == HTML)

    # primary URL 403s the tool UA → retried with browser UA on the same URL
    rec2: list = []
    dl_ua = make_dl({"https://ex/spec.html": (HTML, ctype)},
                    deny_tool_ua=("https://ex/spec.html",), record=rec2)
    res2 = F.fetch_with_fallback(a_avro.files[0], download=dl_ua)
    check("fetch: retries denied host with browser UA",
          res2.user_agent == F.UA_BROWSER and not res2.used_fallback)
    check("fetch: tried tool UA before browser UA",
          [ua for (_, ua) in rec2][:2] == [F.UA_TOOL, F.UA_BROWSER])

    # all sources fail → FetchError
    try:
        F.fetch_with_fallback(a_avro.files[0], download=make_dl({}))
        check("fetch: raises when all sources fail", False)
    except F.FetchError:
        check("fetch: raises when all sources fail", True)

    # ── vendor round-trip: fetch → meta → check (with derivation) ────
    dest = tmp / "vendor"
    dl_ok = make_dl({"https://ex/spec.html": (HTML, ctype)})
    meta, errors = V.fetch_adapter(a_avro, dest, download=dl_ok)
    check("vendor: no errors", errors == [])
    check("vendor: pristine bytes written", (dest / "avro" / "spec.html").read_bytes() == HTML)
    fe = meta["files"][0]
    check("vendor: rich provenance recorded",
          fe["sha256"] == V.sha256(HTML) and fe["markers_verified"] is True
          and fe["user_agent"] == F.UA_TOOL and fe["http_status"] == 200)
    check("vendor: derived markdown produced", (dest / "avro" / "derived" / "spec.md").exists())
    check("vendor: derived meta recorded",
          fe["derived"]["filename"] == "derived/spec.md" and fe["derived"]["coverage"] > 0.9)
    dmd = (dest / "avro" / "derived" / "spec.md").read_text()
    check("vendor: derived md has table + heading",
          "| Field | Size |" in dmd and "## Hello Spec 3.3" in dmd)
    check("check: passes on fresh vendor (pristine + derived)", V.check_adapter(a_avro, dest) == [])

    # skip-if-present: a second fetch must not re-download
    dl_dead = make_dl({})  # any download attempt raises
    _, errors2 = V.fetch_adapter(a_avro, dest, download=dl_dead)
    check("vendor: skips present unchanged file (no network)", errors2 == [])

    # derived drift → regenerated from pristine WITHOUT refetching
    (dest / "avro" / "derived" / "spec.md").write_text("TAMPERED")
    check("check: detects derived drift", len(V.check_adapter(a_avro, dest)) == 1)
    _, errors3 = V.fetch_adapter(a_avro, dest, download=dl_dead)
    check("vendor: regenerates drifted derived from pristine",
          errors3 == [] and V.check_adapter(a_avro, dest) == [])

    # pristine drift → reported, not silently refetched
    (dest / "avro" / "spec.html").write_bytes(b"TAMPERED")
    check("check: detects pristine drift", len(V.check_adapter(a_avro, dest)) == 1)
    _, errors4 = V.fetch_adapter(a_avro, dest, download=dl_dead)
    check("vendor: reports pristine drift instead of silent refetch", len(errors4) == 1)
    # CLI usage must stop before catalog reads, downloads or output creation.
    for label, args in (
        ("unknown option", ["--catalog", str(cat), "--unknown"]),
        ("missing catalog", []),
        ("missing catalog value", ["--catalog"]),
        ("invalid timeout", ["--catalog", str(cat), "--timeout", "bad"]),
        ("conflicting modes", ["--catalog", str(cat), "--force", "--check"]),
    ):
        usage_dest = tmp / "unused"
        with patch.object(M, "load_catalog") as load, \
                patch.object(M, "fetch_adapter") as fetch, \
                patch.object(M, "check_adapter") as verify, \
                contextlib.redirect_stderr(io.StringIO()):
            try:
                rc = M.main(["--dest", str(usage_dest), *args])
            except SystemExit as exc:
                rc = exc.code
        check(f"cli: {label} exits 2 without IO",
              rc == 2 and not load.called and not fetch.called
              and not verify.called and not usage_dest.exists())

    with patch.object(M, "fetch_adapter") as fetch, \
            contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        rc = M.main(["--catalog", str(cat), "--dest", str(dest), "--adapter", "avro", "--check"])
    check("cli: check never downloads", not fetch.called)
    check("cli: pristine drift exits 4", rc == 4)
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        try:
            rc = M.main(["--catalog", str(cat), "--dest", str(tmp / "unused"),
                         "--adapter", "unknown"])
        except SystemExit as exc:
            rc = exc.code
    check("cli: unknown adapter exits 2 without output", rc == 2 and not (tmp / "unused").exists())
    with patch.object(M, "fetch_adapter") as fetch, contextlib.redirect_stderr(io.StringIO()):
        rc = M.main(["--catalog", str(tmp / "bad.json"), "--dest", str(tmp / "unused")])
    check("cli: invalid catalog stays 3 without download", rc == 3 and not fetch.called
          and not (tmp / "unused").exists())

    # force overrides drift
    _, errors5 = V.fetch_adapter(a_avro, dest, force=True,
                                 download=make_dl({"https://ex/spec.html": (HTML, ctype)}))
    check("vendor: --force refetches drifted file",
          errors5 == [] and (dest / "avro" / "spec.html").read_bytes() == HTML)

    # ── marker gate ──────────────────────────────────────────────────
    marker_cat = C.load_catalog(write_catalog(tmp, {"adapters": [
        {"key": "mk", "name": "MK", "spec_version": "1",
         "files": [{"url": "https://ex/p.html", "markers": ["ABSENT MARKER"]}]}]}, "mk.json"))[0]
    _, mkerr = V.fetch_adapter(marker_cat, dest, download=make_dl({"https://ex/p.html": (HTML, ctype)}))
    check("marker: refuses page missing a marker", len(mkerr) == 1
          and not (dest / "mk" / "p.html").exists())
    _, mkerr2 = V.fetch_adapter(marker_cat, dest, allow_unverified=True,
                                download=make_dl({"https://ex/p.html": (HTML, ctype)}))
    check("marker: --allow-unverified vendors anyway",
          mkerr2 == [] and (dest / "mk" / "p.html").exists())

    # ── no-derive flag ───────────────────────────────────────────────
    nd_dest = tmp / "nd"
    V.fetch_adapter(a_avro, nd_dest, derive_enabled=False,
                    download=make_dl({"https://ex/spec.html": (HTML, ctype)}))
    check("no-derive: derived layer skipped", not (nd_dest / "avro" / "derived").exists())

    # ── no-spec stub ─────────────────────────────────────────────────
    V.fetch_adapter(a_ts, dest, download=dl_dead)
    stub = dest / "ts" / "_NO_SPEC.md"
    check("no-spec: stub written", stub.exists() and "no formal spec" in stub.read_text())
    check("no-spec: check passes on stub", V.check_adapter(a_ts, dest) == [])

    # ── direct derive unit: coverage + markdown shape ────────────────
    blocks, _, cov = D.extract(HTML.decode())
    check("derive: coverage computed", 0.0 < cov <= 1.0)
    check("derive: captured a table block", any(b.kind == "table" for b in blocks))


n_fail = sum(1 for _, c in OK if not c)
print(f"\n{len(OK) - n_fail}/{len(OK)} passed")
sys.exit(1 if n_fail else 0)
