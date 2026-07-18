"""Render a normalized View as HTML, Markdown or a JSON summary.

HTML has two modes, chosen from what the schema shape carries: a full,
readable "book" (cover + per-page reconstruction + images + provenance) when
the bundle has pages (docray-ingest), and a compact metadata "record card"
when it does not (extract-report / bare datacite-resource). Markdown and JSON
mirror the same content in text-only and machine-readable form.
"""

from __future__ import annotations

import hashlib
import html
import json
from collections import defaultdict
from typing import Any

import geometry_layout
from normalize import View
from structure import detect_section_word, find_sections, render_structured_text, repair_extracted_text

GENERATOR = "docray-html"

CSS = """
:root {
  color-scheme: light;
  --bg:#e8e7e2; --paper:#fffdf8; --ink:#1e2228; --muted:#68707a; --line:#d8d4ca;
  --accent:#2457d6; --accent-soft:#e9efff; --code:#131820; --code-ink:#e9edf3;
  --ok:#1f7a4d; --warn:#b06a00; --err:#b3261e;
  --shadow:0 18px 55px rgba(32,36,43,.13); --sidebar:320px;
}
html[data-theme="dark"] {
  color-scheme: dark;
  --bg:#111418; --paper:#1a1e24; --ink:#edf0f4; --muted:#a1a8b3; --line:#303640;
  --accent:#8fb0ff; --accent-soft:#202c47; --code:#0d1117; --code-ink:#e6edf3;
  --ok:#5fd39b; --warn:#e0a94a; --err:#f2a49d;
  --shadow:0 18px 55px rgba(0,0,0,.34);
}
* { box-sizing:border-box; }
html { scroll-behavior:smooth; }
body { margin:0; background:var(--bg); color:var(--ink); font-family:Inter,ui-sans-serif,system-ui,-apple-system,"Segoe UI",sans-serif; }
a { color:inherit; }
button, input, select { font:inherit; }
.sidebar { position:fixed; inset:0 auto 0 0; width:var(--sidebar); overflow:auto; padding:24px 20px 40px; background:color-mix(in srgb,var(--paper) 96%,transparent); border-right:1px solid var(--line); z-index:10; }
.brand { display:grid; gap:7px; margin-bottom:22px; }
.brand strong { font-family:Georgia,"Times New Roman",serif; font-size:1.22rem; line-height:1.18; }
.brand span { color:var(--muted); font-size:.86rem; }
.controls { display:grid; grid-template-columns:1fr auto; gap:8px; margin-bottom:18px; }
.controls input { grid-column:1/-1; width:100%; border:1px solid var(--line); background:var(--paper); color:var(--ink); border-radius:9px; padding:10px 11px; }
.controls button, .controls select { border:1px solid var(--line); background:var(--paper); color:var(--ink); border-radius:9px; padding:8px 10px; cursor:pointer; }
.status { min-height:1.2em; color:var(--muted); font-size:.78rem; margin-bottom:14px; }
.toc { display:grid; gap:2px; }
.toc h2 { margin:0 0 8px; font-size:.75rem; color:var(--muted); letter-spacing:.12em; text-transform:uppercase; }
.toc a { display:grid; grid-template-columns:30px 1fr; gap:8px; align-items:start; text-decoration:none; padding:7px 8px; border-radius:8px; font-size:.85rem; line-height:1.3; }
.toc a:hover { background:var(--accent-soft); color:var(--accent); }
.toc a span { color:var(--muted); font-variant-numeric:tabular-nums; }
main { margin-left:var(--sidebar); padding:42px clamp(20px,4vw,72px) 100px; }
.banner { width:min(100%,860px); margin:0 auto 26px; padding:14px 18px; border-radius:10px; border:1px solid var(--line); font-size:.85rem; display:grid; gap:6px; }
.banner.ok { border-color:color-mix(in srgb,var(--ok) 45%,var(--line)); }
.banner.err { border-color:color-mix(in srgb,var(--err) 55%,var(--line)); }
.banner b { font-size:.8rem; letter-spacing:.04em; text-transform:uppercase; }
.banner .ok-txt { color:var(--ok); } .banner .err-txt { color:var(--err); }
.banner ul { margin:4px 0 0; padding-left:18px; color:var(--muted); }
.cover { width:min(100%,860px); min-height:60vh; margin:0 auto 42px; padding:clamp(38px,7vw,90px); display:flex; flex-direction:column; justify-content:space-between; background:var(--paper); border:1px solid var(--line); box-shadow:var(--shadow); }
.cover .eyebrow { color:var(--accent); font-size:.78rem; font-weight:700; letter-spacing:.16em; text-transform:uppercase; }
.cover h1 { max-width:720px; margin:22px 0; font-family:Georgia,"Times New Roman",serif; font-size:clamp(2.4rem,7vw,6rem); font-weight:500; line-height:.98; letter-spacing:-.05em; }
.cover .author { font-size:clamp(1.05rem,2vw,1.5rem); }
.cover .sub { color:var(--muted); margin-top:10px; }
.cover .pub { margin-top:auto; padding-top:50px; color:var(--muted); }
.metadata { width:min(100%,860px); margin:0 auto 42px; display:grid; grid-template-columns:1.2fr .8fr; gap:18px; }
.panel { background:var(--paper); border:1px solid var(--line); padding:22px; }
.panel h2 { margin:0 0 16px; font-family:Georgia,"Times New Roman",serif; font-size:1.35rem; }
dl { display:grid; grid-template-columns:150px 1fr; gap:8px 16px; margin:0; font-size:.87rem; }
dt { color:var(--muted); }
dd { margin:0; overflow-wrap:anywhere; }
.diagnostics pre { margin:0 0 10px; padding:12px; overflow:auto; background:var(--code); color:var(--code-ink); font-size:.72rem; }
.pages { display:grid; gap:28px; }
.page { width:min(100%,860px); min-height:1112px; margin:0 auto; background:var(--paper); border:1px solid var(--line); box-shadow:var(--shadow); display:grid; grid-template-rows:auto 1fr auto; scroll-margin-top:20px; }
.page.filtered { display:none; }
.page-header, .page-footer { display:flex; justify-content:space-between; gap:16px; padding:13px 28px; color:var(--muted); font-size:.72rem; letter-spacing:.03em; }
.page-header { border-bottom:1px solid var(--line); }
.page-header a { text-decoration:none; }
.page-footer { border-top:1px solid var(--line); }
.page-content { padding:clamp(38px,6vw,74px) clamp(30px,7vw,88px); font-family:Georgia,"Times New Roman",serif; font-size:1.02rem; line-height:1.66; }
.page-content h2 { margin:0 0 24px; font-size:clamp(1.8rem,4vw,3rem); line-height:1.06; letter-spacing:-.03em; }
.page-content h3 { margin:30px 0 8px; font-size:1.28rem; line-height:1.25; }
.page-content p { margin:0 0 1.05em; text-wrap:pretty; }
.page-content pre, pre.page-content { font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace; font-size:.82rem; line-height:1.55; white-space:pre-wrap; overflow-wrap:anywhere; }
.page-content pre { margin:18px 0 22px; padding:18px 20px; background:var(--code); color:var(--code-ink); border-radius:8px; overflow:auto; }
.raw-view { margin:0; white-space:pre-wrap; }
.page-content pre.tbl { background:transparent; color:var(--ink); border:1px solid var(--line); border-radius:6px; padding:14px 16px; margin:18px 0; font-size:.8rem; line-height:1.5; overflow-x:auto; }
.page-content .lead { display:flex; align-items:baseline; gap:2px; margin:.28em 0; font-size:.98rem; }
.page-content .lead .lt { flex:0 1 auto; }
.page-content .lead .dots { flex:1 1 auto; align-self:stretch; border-bottom:1px dotted var(--line); transform:translateY(-.28em); margin:0 6px; min-width:18px; }
.page-content .lead .lp { flex:0 0 auto; color:var(--muted); font-variant-numeric:tabular-nums; }
.empty-page { color:var(--muted); font-style:italic; }
.image-placeholder { margin:24px 0; padding:22px; border:1px dashed var(--line); background:color-mix(in srgb,var(--accent-soft) 55%,var(--paper)); display:grid; grid-template-columns:64px 1fr; gap:18px; align-items:center; }
.image-icon { font-size:3rem; color:var(--accent); }
.image-placeholder figcaption { display:grid; gap:3px; font-family:ui-sans-serif,system-ui,sans-serif; font-size:.82rem; }
.image-placeholder span, .image-placeholder small { color:var(--muted); }
.image-placeholder code { font-size:.74rem; }
.provenance { width:min(100%,860px); margin:42px auto 0; }
table { width:100%; border-collapse:collapse; font-size:.78rem; }
th, td { padding:8px; border-bottom:1px solid var(--line); text-align:left; vertical-align:top; overflow-wrap:anywhere; }
th { color:var(--muted); }
@media (max-width:900px) {
  :root { --sidebar:0px; }
  .sidebar { position:static; width:auto; max-height:none; border-right:0; border-bottom:1px solid var(--line); }
  main { margin-left:0; padding:20px 10px 70px; }
  .toc { grid-template-columns:repeat(auto-fill,minmax(230px,1fr)); }
  .metadata { grid-template-columns:1fr; }
  .page { min-height:0; }
}
@media print {
  :root { --bg:white; --paper:white; --ink:black; --line:#bbb; --shadow:none; }
  .sidebar, .metadata, .provenance, .page-header, .banner { display:none !important; }
  main { margin:0; padding:0; }
  .cover, .page { width:100%; min-height:0; margin:0; border:0; box-shadow:none; page-break-after:always; }
  .cover { min-height:95vh; }
  .page-content { padding:18mm 16mm; }
  .page-footer { border:0; justify-content:center; }
  pre { break-inside:avoid; }
}
"""

JS = """
(() => {
  const root = document.documentElement;
  const pages = [...document.querySelectorAll('.page')];
  const search = document.getElementById('search');
  const status = document.getElementById('status');
  const theme = document.getElementById('theme');
  const view = document.getElementById('view');
  const jump = document.getElementById('pageJump');
  const baseStatus = status ? status.textContent : '';
  let raw = false;
  const saved = localStorage.getItem('docray-theme');
  if (saved) root.dataset.theme = saved;
  theme && theme.addEventListener('click', () => {
    const next = root.dataset.theme === 'dark' ? 'light' : 'dark';
    root.dataset.theme = next; localStorage.setItem('docray-theme', next);
  });
  view && view.addEventListener('click', () => {
    raw = !raw;
    document.querySelectorAll('.structured-view').forEach(x => x.hidden = raw);
    document.querySelectorAll('.raw-view').forEach(x => x.hidden = !raw);
    view.textContent = raw ? 'Book' : 'Raw';
  });
  jump && jump.addEventListener('change', () => {
    if (jump.value) document.getElementById(`page-${jump.value}`)?.scrollIntoView();
  });
  search && search.addEventListener('input', () => {
    const q = search.value.trim().toLowerCase();
    let shown = 0;
    pages.forEach(p => {
      const match = !q || p.dataset.search.includes(q);
      p.classList.toggle('filtered', !match);
      if (match) shown++;
    });
    status.textContent = q ? `${shown} of ${pages.length} pages match` : baseStatus;
  });
})();
"""


def _e(s: Any, quote: bool = False) -> str:
    return html.escape("" if s is None else str(s), quote=quote)


def _digest(data: dict) -> str:
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


# --------------------------------------------------------------------------- HTML

def _meta_rows(v: View) -> str:
    rows: list[tuple[str, str]] = [
        ("Title", v.title),
        ("Creator", ", ".join(v.creators) or "Unknown"),
        ("Publisher", v.publisher or "Unknown"),
        ("Publication year", v.year or "Unknown"),
        ("Language", v.language or "Unknown"),
        ("Resource type", v.resource_type or "Unknown"),
    ]
    if v.identifier:
        rows.append(("DOI", v.identifier))
    for kind, val in v.alt_ids:
        rows.append((kind or "Alt identifier", val))
    if v.has_document:
        rows += [
            ("Pages", f"{v.page_count:,}"),
            ("Characters", f"{v.char_count:,}"),
            ("MIME type", v.mime_type or "Unknown"),
            ("Text source", v.text_source or "—"),
        ]
        if v.scan_score is not None:
            label = "scanned" if v.scan_score >= 0.9 else ("mixed" if v.scan_score >= 0.1 else "born-digital")
            rows.append(("Scan score", f"{v.scan_score:.2f} ({label})"))
        if v.word_span_count:
            rows.append(("Word spans", f"{v.word_span_count:,}"))
        if v.layout_run_count:
            rows.append(("Layout runs", f"{v.layout_run_count:,}"))
        if v.content_sha256:
            rows.append(("Content SHA-256", v.content_sha256))
    for kind, val in v.dates:
        rows.append((f"Date ({kind})" if kind else "Date", val))
    return "\n".join(f"<dt>{_e(k)}</dt><dd>{_e(val)}</dd>" for k, val in rows)


def _image_cards(images: list[dict]) -> str:
    cards = []
    for im in images:
        dims = f"{im.get('width_px','?')} × {im.get('height_px','?')} px"
        enc = im.get("filter") or im.get("source") or "unknown encoding"
        digest = _e(im.get("sha256"))[:16]
        cards.append(
            '<figure class="image-placeholder"><div class="image-icon" aria-hidden="true">▧</div>'
            f'<figcaption><strong>{_e(im.get("name") or "Embedded image")}</strong>'
            f'<span>{_e(dims)} · {_e(enc)}</span><code>{digest}…</code>'
            '<small>The bundle carries image metadata, not the image bytes.</small>'
            '</figcaption></figure>'
        )
    return "\n".join(cards)


def _banner(v: View, validation: dict) -> str:
    shape = _e(validation.get("shape") or "unknown")
    viols = validation.get("violations") or []
    if validation.get("valid"):
        return (f'<div class="banner ok"><b class="ok-txt">✓ valid {shape}</b>'
                f'<span>Validated against the pdf-extract schema contract.</span></div>')
    items = "".join(f"<li>{_e(x)}</li>" for x in viols[:12])
    more = f"<li>… and {len(viols) - 12} more</li>" if len(viols) > 12 else ""
    return (f'<div class="banner err"><b class="err-txt">⚠ {len(viols)} schema violation(s) · {shape}</b>'
            f'<ul>{items}{more}</ul></div>')


def _provenance_table(v: View) -> str:
    if not v.provenance:
        return ""
    rows = "\n".join(
        "<tr>"
        f"<td>{_e(x.get('field'))}</td><td>{_e(x.get('value'))}</td>"
        f"<td>{_e(x.get('source'))}</td><td>{_e(x.get('confidence',''))}</td></tr>"
        for x in v.provenance
    )
    return ('<section class="panel provenance"><h2>Metadata provenance</h2>'
            '<table><thead><tr><th>Field</th><th>Value</th><th>Source</th><th>Confidence</th></tr></thead>'
            f'<tbody>{rows}</tbody></table></section>')


def render_html(v: View, validation: dict, raw_bundle: dict) -> str:
    # Geometry path: layout_runs (from --geometry) give real font sizes and
    # column positions, so headings/tables/running-headers are reconstructed
    # from layout rather than guessed from the flat text.
    geo: dict[int, list[dict]] = defaultdict(list)
    for r in raw_bundle.get("layout_runs") or []:
        geo[int(r.get("page_number") or 0)].append(r)
    body_size = geometry_layout.document_body_size(raw_bundle["layout_runs"]) if geo else 0.0

    word = detect_section_word(v.pages) if (v.has_pages and not geo) else None
    sections = find_sections(v.pages, word)
    section_by_page = {s["page"]: s for s in sections}
    images_by_page: dict[int, list[dict]] = defaultdict(list)
    for im in v.images:
        images_by_page[int(im.get("page_number") or 0)].append(im)

    geo_toc: list[dict] = []
    page_html: list[str] = []
    for page in v.pages:
        no = int(page.get("page_number") or 0)
        raw_text = repair_extracted_text(str(page.get("text") or ""))
        if geo.get(no):
            ph = float(page.get("page_height") or geo[no][0].get("page_height") or 792.0)
            structured = geometry_layout.render_page_html(geo[no], ph, body_size, no, toc=geo_toc)
        else:
            sec = section_by_page.get(no)
            structured = render_structured_text(raw_text, word, sec["anchor"] if sec else None)
        imgs = _image_cards(images_by_page.get(no, []))
        search = " ".join(raw_text.split()).lower()
        page_html.append(
            f'<article class="page" id="page-{no}" data-page="{no}" data-search="{_e(search, True)}">'
            f'<header class="page-header"><span>{_e(v.title)}</span><a href="#top">Page {no}</a></header>'
            f'<div class="page-content structured-view">{structured}{imgs}</div>'
            f'<pre class="page-content raw-view" hidden>{_e(raw_text)}</pre>'
            f'<footer class="page-footer"><span>{no}</span><span>{int(page.get("text_run_count") or 0)} text runs</span></footer>'
            '</article>'
        )

    if geo_toc:
        toc = "\n".join(
            f'<a href="#{h["anchor"]}"><span>{h["page"]}</span>{_e(h["text"])}</a>'
            for h in geo_toc
        )
        toc_title, toc_count = "Contents", len(geo_toc)
    else:
        toc = "\n".join(
            f'<a href="#{s["anchor"]}"><span>{s["number"]:02d}</span>{_e(s["title"])}</a>'
            for s in sections
        )
        toc_title, toc_count = f"{(word or 'section').title()}s", len(sections)

    quality_json = _e(json.dumps(v.text_quality, indent=2, ensure_ascii=False)) if v.text_quality else ""
    extraction_json = _e(json.dumps(v.extraction, indent=2, ensure_ascii=False)) if v.extraction else ""
    diag = ""
    if quality_json or extraction_json:
        diag = ('<div class="panel diagnostics"><h2>Extraction diagnostics</h2>'
                + (f"<pre>{quality_json}</pre>" if quality_json else "")
                + (f"<pre>{extraction_json}</pre>" if extraction_json else "")
                + f"<small>Generated by <code>{GENERATOR}</code> from <code>{_e(v.source_name)}</code>.</small></div>")

    ld = {
        "@context": "https://schema.org",
        "@type": "Book" if v.has_pages else "CreativeWork",
        "name": v.title,
        "author": [{"@type": "Person", "name": n} for n in v.creators],
        "publisher": {"@type": "Organization", "name": v.publisher} if v.publisher else None,
        "datePublished": v.year or None,
        "inLanguage": v.language or None,
        "numberOfPages": v.page_count or None,
        "identifier": v.identifier or None,
    }
    ld = {k: val for k, val in ld.items() if val not in (None, [], "")}
    ld_script = json.dumps(ld, ensure_ascii=False).replace("</", "<\\/")

    controls = ['<button id="theme" type="button" title="Toggle theme">◐</button>']
    if v.has_pages:
        controls = [
            '<input id="search" type="search" placeholder="Search all pages…" aria-label="Search pages">',
            '<select id="pageJump" aria-label="Jump to page"><option value="">Page…</option>'
            + "".join(f'<option value="{i}">{i}</option>' for i in range(1, len(v.pages) + 1))
            + "</select>",
            '<button id="theme" type="button" title="Toggle theme">◐</button>',
            '<button id="view" type="button" title="Toggle reconstructed/raw text">Raw</button>',
        ]
    status = (f"{len(v.pages)} pages · {toc_count} headings"
              if v.has_pages else f"{v.shape} · metadata record")
    toc_block = f'<nav class="toc" aria-label="Table of contents"><h2>{_e(toc_title)}</h2>{toc}</nav>' if toc else ""
    pages_block = f'<section class="pages" id="pages">{"".join(page_html)}</section>' if page_html else ""

    return f'''<!doctype html>
<html lang="{_e(v.language or 'en')}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="generator" content="{GENERATOR}">
<meta name="source-bundle-sha256" content="{_digest(raw_bundle)}">
<meta name="schema-shape" content="{_e(v.shape)}">
<title>{_e(v.title)}</title>
<script type="application/ld+json">{ld_script}</script>
<style>{CSS}</style>
</head>
<body id="top">
<aside class="sidebar">
  <div class="brand"><strong>{_e(v.title)}</strong><span>{_e(v.author_line)}</span></div>
  <div class="controls">{''.join(controls)}</div>
  <div class="status" id="status">{_e(status)}</div>
  {toc_block}
</aside>
<main>
  {_banner(v, validation)}
  <section class="cover">
    <div>
      <div class="eyebrow">Reconstructed from extracted PDF data</div>
      <h1>{_e(v.title)}</h1>
      <div class="author">{_e(v.author_line)}</div>
      {f'<div class="sub">{_e(" — ".join(v.subtitles))}</div>' if v.subtitles else ''}
    </div>
    <div class="pub">{_e(v.publisher or '')}{f' · {_e(v.year)}' if v.year else ''}</div>
  </section>
  <section class="metadata">
    <div class="panel"><h2>Document metadata</h2><dl>{_meta_rows(v)}</dl></div>
    {diag}
  </section>
  {pages_block}
  {_provenance_table(v)}
</main>
<script>{JS}</script>
</body>
</html>
'''


# --------------------------------------------------------------------------- Markdown

def render_md(v: View, validation: dict, raw_bundle: dict | None = None) -> str:
    out: list[str] = [f"# {v.title}", ""]
    if v.subtitles:
        out += ["*" + " — ".join(v.subtitles) + "*", ""]
    status = "✓ valid" if validation.get("valid") else f"⚠ {len(validation.get('violations') or [])} schema violation(s)"
    out += [f"> **{status}** · shape: `{validation.get('shape')}` · generated by `{GENERATOR}`", ""]

    out += ["## Metadata", ""]
    meta = [
        ("Creator", ", ".join(v.creators) or "Unknown"),
        ("Publisher", v.publisher or "Unknown"),
        ("Publication year", v.year or "Unknown"),
        ("Language", v.language or "Unknown"),
        ("Resource type", v.resource_type or "Unknown"),
    ]
    if v.identifier:
        meta.append(("DOI", v.identifier))
    for kind, val in v.alt_ids:
        meta.append((kind or "Alt id", val))
    if v.has_document:
        meta += [("Pages", f"{v.page_count:,}"), ("Characters", f"{v.char_count:,}"),
                 ("Text source", v.text_source or "—")]
        if v.scan_score is not None:
            meta.append(("Scan score", f"{v.scan_score:.2f}"))
        if v.content_sha256:
            meta.append(("Content SHA-256", f"`{v.content_sha256}`"))
    out += ["| Field | Value |", "| --- | --- |"]
    out += [f"| {k} | {_md_cell(val)} |" for k, val in meta]
    out.append("")

    if v.provenance:
        out += ["## Provenance", "", "| Field | Value | Source | Confidence |", "| --- | --- | --- | --- |"]
        for x in v.provenance:
            out.append(f"| {_md_cell(x.get('field'))} | {_md_cell(x.get('value'))} | "
                       f"{_md_cell(x.get('source'))} | {_md_cell(x.get('confidence'))} |")
        out.append("")

    if v.has_pages:
        geo: dict[int, list[dict]] = defaultdict(list)
        for r in (raw_bundle or {}).get("layout_runs") or []:
            geo[int(r.get("page_number") or 0)].append(r)
        body_size = geometry_layout.document_body_size((raw_bundle or {})["layout_runs"]) if geo else 0.0

        if not geo:
            word = detect_section_word(v.pages)
            sections = find_sections(v.pages, word)
            if sections:
                out += ["## Contents", ""]
                out += [f"{s['number']:>3}. {s['title']}  (p. {s['page']})" for s in sections]
                out.append("")
        out += ["## Pages", ""]
        for page in v.pages:
            no = int(page.get("page_number") or 0)
            if geo.get(no):
                ph = float(page.get("page_height") or geo[no][0].get("page_height") or 792.0)
                text = geometry_layout.render_page_md(geo[no], ph, body_size)
            else:
                text = repair_extracted_text(str(page.get("text") or ""))
            out += [f"### Page {no}", "", text or "_No extractable text on this page._", ""]
    return "\n".join(out) + "\n"


def _md_cell(v: Any) -> str:
    return ("" if v is None else str(v)).replace("|", "\\|").replace("\n", " ")


# --------------------------------------------------------------------------- JSON summary

def render_json(v: View, validation: dict) -> str:
    summary = {
        "shape": validation.get("shape"),
        "valid": validation.get("valid"),
        "violation_count": len(validation.get("violations") or []),
        "violations": validation.get("violations") or [],
        "schema_source": validation.get("schema_source"),
        "metadata": {
            "title": v.title,
            "subtitles": v.subtitles,
            "creators": v.creators,
            "publisher": v.publisher or None,
            "publication_year": v.year or None,
            "language": v.language or None,
            "identifier": v.identifier or None,
            "resource_type": v.resource_type or None,
            "alternate_identifiers": [{"type": k, "value": val} for k, val in v.alt_ids],
            "dates": [{"type": k, "value": val} for k, val in v.dates],
        },
        "document": None,
        "counts": {
            "pages": len(v.pages),
            "images": len(v.images),
            "provenance_rows": len(v.provenance),
            "word_spans": v.word_span_count,
            "layout_runs": v.layout_run_count,
        },
    }
    if v.has_document:
        summary["document"] = {
            "page_count": v.page_count,
            "char_count": v.char_count,
            "byte_size": v.byte_size,
            "mime_type": v.mime_type,
            "content_sha256": v.content_sha256,
            "text_sha256": v.text_sha256,
            "scan_score": v.scan_score,
            "text_source": v.text_source,
            "text_quality": v.text_quality,
            "extraction": v.extraction,
        }
    return json.dumps(summary, indent=2, ensure_ascii=False) + "\n"
