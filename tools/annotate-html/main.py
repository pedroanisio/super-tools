#!/usr/bin/env python3
"""
annotate-html — render a pos-annotate JSON document as a standalone, self-contained
HTML page: a stats dashboard (tokens, entities, noun phrases), POS / entity-type /
noun-phrase charts, and the source text with POS-coloured, entity-highlighted
tokens. Click any token to open a side panel with its full annotation — lemma,
part of speech, fine-grained tag, named-entity type, lexical flags and offsets,
each with the model's own human-readable gloss.

Consumes the JSON that `pos-annotate` emits (which embeds a doc-envelope envelope),
so they pipe together:

    pos-annotate out.json | annotate-html > view.html

The output is one HTML file with inline CSS + JS — no network, no build step.
Stdlib only — no third-party dependencies. Shares its visual language with
lexicon-html (cards, bar charts, click-to-sort/filter tables).
"""

from __future__ import annotations

# MANPAGE >>>
# NAME
#     annotate-html — render a pos-annotate document as a standalone HTML dashboard
# NEEDS
#     binary: python3; credential: none; service: none.
# SYNOPSIS
#     annotate-html [FILE] [--title TITLE] [--top N] [-o OUT] [--self-test]
# DESCRIPTION
#     Reads a pos-annotate JSON document (FILE, or stdin) and writes a single
#     self-contained HTML page (stdout, or --output FILE) containing:
#       * a stats dashboard — tokens, entities (and unique), noun phrases, plus the
#         POS / tag / entity-label inventory sizes and the NLP model used;
#       * bar charts for the part-of-speech mix, the named-entity-type mix and the
#         most frequent noun-phrase heads;
#       * the source paragraphs with every token colour-coded by part of speech
#         (toggle) and every named entity underlined in its type colour (toggle);
#       * a CLICK-TO-INSPECT side panel: click any token to see its lemma, POS,
#         fine tag, entity type, lexical flags and character offsets, each with the
#         model's own gloss;
#       * a filterable, click-to-sort table of unique entities by type and count.
#
#     POS and entity colours come from fixed palettes; clicking a legend chip
#     spotlights that category in the text. CSS and JS are inlined — no network.
# OPTIONS
#     --title TITLE       page <title>/heading (default: derived from source path)
#     --top N             rows in the noun-phrase chart (default: 25)
#     -o, --output FILE   write HTML here instead of stdout
#     --self-test         run correctness checks and exit
#     -h, --help          show this manpage
# EXAMPLES
#     pos-annotate out.json | annotate-html > view.html
#     annotate-html annotated.json -o view.html --title "AF447 — POS/NER"
#     annotate-html --self-test
# EXIT STATUS
#     0  ok / self-test passed     1  input error (missing/invalid JSON or no annotation)
#     2  usage error (bad option, missing argument, invalid value)
# ENVIRONMENT
#     Reads stdin when no FILE is given; writes HTML to stdout, logs to stderr.
# KEYWORDS
#     annotate pos ner entity html view render token lemma tag noun-phrase
#     spacy dashboard panel inspect highlight legend doc-envelope visualize
# SEE ALSO
#     doc-envelope - lexicon-html - st-man
# MANPAGE <<<

import argparse
import html
import json
import sys
from pathlib import Path
from typing import Optional

# Fixed POS palette (Universal POS tags). Anything unmapped falls back to grey.
_POS_COLORS = {
    "NOUN": "#2563eb", "PROPN": "#7c3aed", "VERB": "#dc2626", "ADJ": "#059669",
    "ADV": "#0891b2", "NUM": "#d97706", "PRON": "#db2777", "AUX": "#b91c1c",
    "ADP": "#64748b", "DET": "#64748b", "CCONJ": "#6b7280", "SCONJ": "#6b7280",
    "PART": "#6b7280", "PUNCT": "#cbd5e1", "SYM": "#cbd5e1", "X": "#94a3b8",
    "INTJ": "#ea580c", "SPACE": "#e5e7eb",
}
# Entity-type palette — distinct hues, cycled if the document has more labels.
_ENT_CYCLE = [
    "#e11d48", "#7c3aed", "#0891b2", "#059669", "#d97706", "#2563eb", "#db2777",
    "#0d9488", "#ca8a04", "#9333ea", "#dc2626", "#0284c7", "#16a34a", "#f59e0b",
    "#6366f1", "#ec4899", "#14b8a6",
]

# Lexical-flag bitmask packed into the compact per-token tuple.
_F_STOP, _F_ALPHA, _F_PUNCT, _F_NUM = 1, 2, 4, 8


def _log(msg: str) -> None:
    print(f"annotate-html: {msg}", file=sys.stderr)


def _esc(value: object) -> str:
    return html.escape(str(value), quote=True)


def _safe_json(obj) -> str:
    """JSON for embedding inside a <script> tag (neutralise </script> and friends)."""
    return (json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
            .replace("</", "<\\/").replace(" ", "\\u2028").replace(" ", "\\u2029"))


def _slug(value: str) -> str:
    """CSS-class-safe slug for POS/entity labels (they are already simple, but be safe)."""
    return "".join(c if (c.isalnum() or c == "-") else "_" for c in value)


def _bar_rows(items, label_of, count_of, max_count, color_of=None) -> str:
    rows = []
    for it in items:
        c = count_of(it)
        w = (100.0 * c / max_count) if max_count else 0.0
        chip = (f'<span class="dot" style="background:{_esc(color_of(it))}"></span>'
                if color_of else "")
        rows.append(
            f'<div class="barrow">'
            f'<span class="bl">{chip}{_esc(label_of(it))}</span>'
            f'<span class="btrack"><span class="bfill" style="width:{w:.2f}%"></span></span>'
            f'<span class="bc">{c:,}</span>'
            f'</div>'
        )
    return "".join(rows)


def _stat_cards(ann: dict) -> str:
    c = ann.get("annotation_counts", {})
    cards = [
        ("Tokens", f'{c.get("tokens", 0):,}'),
        ("Entities", f'{c.get("entities", 0):,} <small>({c.get("unique_entities", 0):,} unique)</small>'),
        ("Noun phrases", f'{c.get("noun_phrases", 0):,}'),
        ("POS tags", f'{c.get("pos_tags", len(ann.get("pos_counts", {}))):,}'),
        ("Entity types", f'{c.get("entity_labels", len(ann.get("entity_counts", {}))):,}'),
    ]
    return "".join(
        f'<div class="card"><div class="k">{k}</div><div class="v">{v}</div></div>'
        for k, v in cards
    )


def _ent_color_map(entity_counts: dict) -> dict:
    """Stable label->colour, ordered by frequency so the brightest hues hit the
    most common entity types."""
    labels = sorted(entity_counts, key=lambda k: -entity_counts[k])
    return {lab: _ENT_CYCLE[i % len(_ENT_CYCLE)] for i, lab in enumerate(labels)}


def _palette_css(ent_colors: dict) -> str:
    pos = "".join(f".p-{_slug(p)}{{--pc:{col}}}" for p, col in _POS_COLORS.items())
    ent = "".join(f".e-{_slug(l)}{{--ec:{col}}}" for l, col in ent_colors.items())
    return pos + ent


def _legend_chips(pairs, kind: str, glosses: dict) -> str:
    """Clickable legend chips (kind = 'pos' or 'ent'); each spotlights its category."""
    out = []
    for label, color, count in pairs:
        gloss = glosses.get(label, "")
        out.append(
            f'<button class="chip" data-kind="{kind}" data-label="{_esc(_slug(label))}"'
            f' title="{_esc(gloss)}">'
            f'<span class="dot" style="background:{color}"></span>{_esc(label)}'
            f'<span class="cn">{count:,}</span></button>'
        )
    return "".join(out)


def _render_paragraph(p: dict, ent_colors: dict):
    """Return (html, token_tuples). Reconstructs the paragraph text exactly from
    token offsets, wrapping each token in a span; emits a compact per-token tuple
    [lemma|0, pos, tag, ent|0, start, end, flags] for the click panel (text itself
    is read back from the span, so it is never duplicated into the data array)."""
    text = p.get("text", "")
    spans: list[str] = []
    tuples: list[list] = []
    pos_cur = 0
    for ti, t in enumerate(p.get("tokens", [])):
        s, e = t.get("start", pos_cur), t.get("end", pos_cur)
        if s > pos_cur:
            spans.append(_esc(text[pos_cur:s]))
        s = max(s, pos_cur)
        surface = text[s:e] if e > s else t.get("text", "")
        pos_tag = t.get("pos") or "X"
        ent = t.get("ent_type")
        cls = f"w p-{_slug(pos_tag)}"
        if ent:
            cls += f" e e-{_slug(ent)}"
        spans.append(f'<span class="{cls}" data-t="{ti}">{_esc(surface)}</span>')

        flags = ((_F_STOP if t.get("is_stop") else 0) | (_F_ALPHA if t.get("is_alpha") else 0)
                 | (_F_PUNCT if t.get("is_punct") else 0) | (_F_NUM if t.get("like_num") else 0))
        lemma = t.get("lemma")
        tuples.append([0 if (lemma is None or lemma == surface) else lemma,
                       pos_tag, t.get("tag") or "", ent or 0,
                       t.get("start", s), t.get("end", e), flags])
        pos_cur = max(pos_cur, e)
    if pos_cur < len(text):
        spans.append(_esc(text[pos_cur:]))
    return "".join(spans), tuples


def source_descriptor(data: dict) -> dict:
    """Provenance summary for the title + header. Handles a single doc-envelope
    passthrough (``envelope`` + ``source``, from pos-annotate) and a multi-source
    manifest (``sources``, from bundled-pos-annotate)."""
    sources = data.get("sources")
    if isinstance(sources, list) and sources:
        ulids = [s.get("envelope_ulid") for s in sources
                 if isinstance(s, dict) and s.get("envelope_ulid")]
        n = len(sources)
        return {"is_bundle": True, "count": n,
                "title": f"{n} sources", "ulids": ulids}
    env = data.get("envelope") or {}
    ulid = env.get("ulid")
    return {"is_bundle": False, "count": 1,
            "title": data.get("source", {}).get("path", "document"),
            "ulids": [ulid] if ulid else []}


def build_html(data: dict, *, title: Optional[str] = None, top_n: int = 25) -> str:
    if not isinstance(data, dict) or "annotation" not in data:
        raise ValueError("input is not a pos-annotate document (missing 'annotation')")
    ann = data["annotation"]
    paras = ann.get("paragraphs")
    if not isinstance(paras, list):
        raise ValueError("pos-annotate document has no annotation.paragraphs")

    legend = ann.get("legend", {})
    pos_gloss = legend.get("pos", {})
    tag_gloss = legend.get("tag", {})
    ent_gloss = legend.get("entity", {})

    pos_counts = ann.get("pos_counts", {})
    entity_counts = ann.get("entity_counts", {})
    ent_colors = _ent_color_map(entity_counts)

    desc = source_descriptor(data)
    if title is None:
        title = f'Annotation · {desc["title"]}'

    # Charts.
    pos_items = sorted(pos_counts.items(), key=lambda kv: -kv[1])
    pos_chart = _bar_rows(pos_items, lambda kv: kv[0], lambda kv: kv[1],
                          max((v for _, v in pos_items), default=0),
                          color_of=lambda kv: _POS_COLORS.get(kv[0], "#94a3b8"))
    ent_items = sorted(entity_counts.items(), key=lambda kv: -kv[1])
    ent_chart = _bar_rows(ent_items, lambda kv: kv[0], lambda kv: kv[1],
                          max((v for _, v in ent_items), default=0),
                          color_of=lambda kv: ent_colors.get(kv[0], "#94a3b8"))
    nps = ann.get("top_noun_phrases", [])[:max(1, top_n)]
    np_chart = _bar_rows(nps, lambda n: n.get("lemma", ""), lambda n: n.get("count", 0),
                         max((n.get("count", 0) for n in nps), default=0))

    pos_legend = _legend_chips(
        [(p, _POS_COLORS.get(p, "#94a3b8"), c) for p, c in pos_items], "pos", pos_gloss)
    ent_legend = _legend_chips(
        [(l, ent_colors.get(l, "#94a3b8"), c) for l, c in ent_items], "ent", ent_gloss)

    # Paragraphs + compact per-token data for the panel.
    para_html_parts: list[str] = []
    tok_data: list[list] = []
    for pi, p in enumerate(paras):
        body, tuples = _render_paragraph(p, ent_colors)
        tok_data.append(tuples)
        para_html_parts.append(
            f'<section class="para" data-p="{pi}">'
            f'<div class="meta">¶ {_esc(p.get("index", pi + 1))} · '
            f'<code>{_esc(p.get("address", ""))}</code></div>'
            f'<p>{body}</p></section>'
        )
    paragraphs_html = "\n".join(para_html_parts)

    # Unique-entity table (type · text · count), flattened and sorted by count.
    uniq = ann.get("unique_entities", {})
    flat = sorted(
        ((lab, e.get("text", ""), e.get("count", 0))
         for lab, items in uniq.items() for e in items),
        key=lambda r: -r[2])
    ent_rows = "\n".join(
        f'<tr data-label="{_esc(_slug(lab))}">'
        f'<td><span class="dot" style="background:{ent_colors.get(lab, "#94a3b8")}"></span>'
        f'{_esc(lab)}</td>'
        f'<td>{_esc(txt)}</td><td class="num">{_esc(cnt)}</td></tr>'
        for lab, txt, cnt in flat
    )

    model = data.get("model", {})
    if desc["is_bundle"]:
        # multi-source: show the source count; list ULIDs in a hover title.
        tip = ", ".join(desc["ulids"][:50])
        provenance = (f'<span title="{_esc(tip)}">{_esc(desc["count"])} sources</span>'
                      if tip else f'{_esc(desc["count"])} sources')
    else:
        ulid = desc["ulids"][0] if desc["ulids"] else ""
        provenance = f'envelope <code>{_esc(ulid)}</code>'
    header = (
        f'<strong>{_esc(model.get("name", "?"))}</strong> '
        f'<small>v{_esc(model.get("version", "?"))} · {_esc(model.get("lang", ""))}</small> · '
        f'{provenance} · {_esc(len(paras))} paragraphs'
    )

    embedded = (
        f'<script>var TOK={_safe_json(tok_data)};'
        f'var LEG={_safe_json({"pos": pos_gloss, "tag": tag_gloss, "entity": ent_gloss})};'
        f'</script>'
    )

    return (_TEMPLATE
            .replace("@TITLE@", _esc(title))
            .replace("@HEADER@", header)
            .replace("@PALETTE@", _palette_css(ent_colors))
            .replace("@STATS@", _stat_cards(ann))
            .replace("@POSCHART@", pos_chart)
            .replace("@ENTCHART@", ent_chart)
            .replace("@NPTOP@", _esc(len(nps)))
            .replace("@NPCHART@", np_chart)
            .replace("@POSLEGEND@", pos_legend)
            .replace("@ENTLEGEND@", ent_legend)
            .replace("@PARAGRAPHS@", paragraphs_html)
            .replace("@ENTROWS@", ent_rows)
            .replace("@EMBED@", embedded))


_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>@TITLE@</title>
<style>
  :root { --accent:#2563eb; --ink:#111; --line:#e2e2e2; --bg:#fafafa; --card:#fff; }
  * { box-sizing:border-box; }
  body { font-family:system-ui,-apple-system,sans-serif; max-width:1140px; margin:36px auto;
         padding:0 18px; line-height:1.7; background:var(--bg); color:var(--ink); }
  h1 { margin:0 0 4px; } h2 { margin:34px 0 12px; font-size:18px; }
  .summary { padding:12px 16px; background:var(--card); border:1px solid var(--line);
             border-radius:12px; margin:14px 0 8px; font-size:13px; color:#444; }
  .cards { display:grid; grid-template-columns:repeat(auto-fit,minmax(150px,1fr)); gap:12px; margin:18px 0; }
  .card { background:var(--card); border:1px solid var(--line); border-radius:12px; padding:14px 16px; }
  .card .k { font-size:12px; color:#777; text-transform:uppercase; letter-spacing:.04em; }
  .card .v { font-size:22px; font-weight:600; margin-top:4px; }
  .card .v small { font-size:13px; font-weight:400; color:#888; }
  .panels { display:grid; grid-template-columns:repeat(auto-fit,minmax(260px,1fr)); gap:18px; }
  .panel { background:var(--card); border:1px solid var(--line); border-radius:12px; padding:14px 16px; }
  .panel h3 { margin:0 0 10px; font-size:13px; color:#555; text-transform:uppercase; letter-spacing:.04em; }
  .chart { display:flex; flex-direction:column; gap:5px; }
  .barrow { display:grid; grid-template-columns:130px 1fr 56px; align-items:center; gap:8px; font-size:13px; }
  .bl { white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
  .btrack { background:#eef0f4; border-radius:5px; height:14px; overflow:hidden; }
  .bfill { display:block; height:100%; background:linear-gradient(90deg,#93c5fd,var(--accent)); }
  .bc { text-align:right; font-variant-numeric:tabular-nums; color:#555; }
  .dot { display:inline-block; width:10px; height:10px; border-radius:50%; margin-right:6px; vertical-align:baseline; }

  .toolbar { display:flex; gap:10px; align-items:center; margin:8px 0 6px; flex-wrap:wrap; }
  button.toggle, .chip { font:inherit; font-size:13px; border:1px solid #ccc; border-radius:999px;
                         background:#fff; cursor:pointer; }
  button.toggle { padding:6px 12px; }
  button.toggle[aria-pressed="true"] { background:var(--accent); border-color:var(--accent); color:#fff; }
  .legend { display:flex; flex-wrap:wrap; gap:6px; margin:6px 0 4px; }
  .chip { padding:3px 9px 3px 7px; display:inline-flex; align-items:center; }
  .chip.on { outline:2px solid #111; }
  .chip .cn { color:#999; margin-left:6px; font-variant-numeric:tabular-nums; }
  .hint { color:#999; font-size:12px; }

  .para { background:var(--card); border:1px solid var(--line); border-radius:12px; padding:16px 18px; margin-bottom:14px; }
  .meta { font-size:12px; color:#999; margin-bottom:8px; }
  .w { cursor:pointer; border-radius:3px; padding:0 1px; }
  body.pos .w { color:var(--pc,inherit); }
  body.ents .e { border-bottom:2px solid var(--ec,#888); }
  .w:hover { background:#fff3a3; }
  .w.sel { background:#bfdbfe; outline:1px solid var(--accent); }

  .controls { display:flex; gap:10px; align-items:center; margin:8px 0; flex-wrap:wrap; }
  #filter { padding:6px 10px; border:1px solid #ccc; border-radius:8px; font-size:14px; flex:1; min-width:180px; }
  table { width:100%; border-collapse:collapse; background:var(--card); }
  th, td { border:1px solid var(--line); padding:7px 8px; text-align:left; font-size:13px; }
  th { background:#f0f0f0; position:sticky; top:0; cursor:pointer; user-select:none; }
  td.num { text-align:right; font-variant-numeric:tabular-nums; }
  tr.dim { display:none; }
  code { font-size:12px; }

  /* Click-to-inspect side panel */
  #panel { position:fixed; top:0; right:0; width:340px; max-width:86vw; height:100vh; background:#fff;
           border-left:1px solid var(--line); box-shadow:-8px 0 24px rgba(0,0,0,.08); padding:20px;
           transform:translateX(105%); transition:transform .18s ease; overflow:auto; z-index:50; }
  #panel.open { transform:translateX(0); }
  #panel .x { position:absolute; top:12px; right:14px; border:none; background:none; font-size:22px; cursor:pointer; color:#888; }
  #panel .word { font-size:26px; font-weight:700; margin:4px 0 2px; word-break:break-word; }
  #panel .sub { color:#777; font-size:13px; margin-bottom:14px; }
  #panel dl { display:grid; grid-template-columns:auto 1fr; gap:6px 12px; margin:0; font-size:13px; }
  #panel dt { color:#888; }
  #panel dd { margin:0; }
  #panel .gloss { color:#666; }
  #panel .tags span { display:inline-block; font-size:11px; padding:1px 7px; border-radius:999px;
                      background:#eef2ff; color:#3730a3; margin:2px 4px 0 0; }
  #spot { } /* dynamic spotlight rules injected here */
</style>
<style id="palette">@PALETTE@</style>
<style id="spot"></style>
</head>
<body class="ents">
  <h1>@TITLE@</h1>
  <div class="summary">@HEADER@</div>

  <div class="cards">@STATS@</div>

  <div class="panels">
    <div class="panel"><h3>Parts of speech</h3><div class="chart">@POSCHART@</div></div>
    <div class="panel"><h3>Entity types</h3><div class="chart">@ENTCHART@</div></div>
    <div class="panel"><h3>Top @NPTOP@ noun phrases</h3><div class="chart">@NPCHART@</div></div>
  </div>

  <h2>Text</h2>
  <div class="toolbar">
    <button class="toggle" id="t-pos" aria-pressed="false">Colour by POS</button>
    <button class="toggle" id="t-ent" aria-pressed="true">Highlight entities</button>
    <span class="hint">click any token to inspect it</span>
  </div>
  <div class="legend" id="leg-pos" hidden>@POSLEGEND@</div>
  <div class="legend" id="leg-ent">@ENTLEGEND@</div>
  <div id="doc">@PARAGRAPHS@</div>

  <h2>Entities</h2>
  <div class="controls">
    <input id="filter" type="search" placeholder="filter entities…" autocomplete="off" />
    <span class="hint">click a header to sort · click a legend chip to spotlight</span>
  </div>
  <table id="ents">
    <thead><tr><th data-sort="text">Type</th><th data-sort="text">Text</th><th data-sort="num">Count</th></tr></thead>
    <tbody>@ENTROWS@</tbody>
  </table>

  <aside id="panel" aria-live="polite">
    <button class="x" id="panel-x" title="close">×</button>
    <div class="word" id="p-word"></div>
    <div class="sub" id="p-sub"></div>
    <dl id="p-dl"></dl>
    <div class="tags" id="p-flags"></div>
  </aside>

@EMBED@
<script>
(function () {
  var doc = document.getElementById('doc');
  var panel = document.getElementById('panel');
  var sel = null;
  var FLAGS = [['stop',1],['alpha',2],['punct',4],['like_num',8]];

  function esc(s){ var d=document.createElement('div'); d.textContent=s==null?'':String(s); return d.innerHTML; }
  function row(dt, dd){ return '<dt>'+esc(dt)+'</dt><dd>'+dd+'</dd>'; }

  function openPanel(span, p, t) {
    var d = (TOK[p]||[])[t]; if (!d) return;
    var word = span.textContent;
    var lemma = d[0] || word, pos = d[1], tag = d[2], ent = d[3], st = d[4], en = d[5], fl = d[6];
    if (sel) sel.classList.remove('sel');
    sel = span; span.classList.add('sel');
    document.getElementById('p-word').textContent = word;
    document.getElementById('p-sub').textContent = '¶ ' + (p+1) + ' · token #' + (t+1) + ' · chars ' + st + '–' + en;
    var html = '';
    if (lemma !== word) html += row('Lemma', esc(lemma));
    html += row('POS', esc(pos) + (LEG.pos[pos] ? ' <span class="gloss">— '+esc(LEG.pos[pos])+'</span>' : ''));
    html += row('Tag', esc(tag) + (LEG.tag[tag] ? ' <span class="gloss">— '+esc(LEG.tag[tag])+'</span>' : ''));
    if (ent) html += row('Entity', esc(ent) + (LEG.entity[ent] ? ' <span class="gloss">— '+esc(LEG.entity[ent])+'</span>' : ''));
    document.getElementById('p-dl').innerHTML = html;
    var flags = FLAGS.filter(function (f){ return fl & f[1]; }).map(function (f){ return '<span>'+f[0]+'</span>'; });
    document.getElementById('p-flags').innerHTML = flags.join('');
    panel.classList.add('open');
  }
  function closePanel(){ panel.classList.remove('open'); if (sel){ sel.classList.remove('sel'); sel=null; } }

  doc.addEventListener('click', function (e) {
    var w = e.target.closest('.w'); if (!w) return;
    var sec = e.target.closest('[data-p]'); if (!sec) return;
    openPanel(w, +sec.getAttribute('data-p'), +w.getAttribute('data-t'));
  });
  document.getElementById('panel-x').addEventListener('click', closePanel);
  document.addEventListener('keydown', function (e){ if (e.key === 'Escape') closePanel(); });

  function toggle(btn, cls, legend) {
    btn.addEventListener('click', function () {
      var on = document.body.classList.toggle(cls);
      btn.setAttribute('aria-pressed', on ? 'true' : 'false');
      if (legend) document.getElementById(legend).hidden = !on;
    });
  }
  toggle(document.getElementById('t-pos'), 'pos', 'leg-pos');
  toggle(document.getElementById('t-ent'), 'ents', 'leg-ent');

  // Legend chips spotlight one POS/entity category via a single injected style rule.
  var spot = document.getElementById('spot');
  var active = null;
  document.querySelectorAll('.chip').forEach(function (chip) {
    chip.addEventListener('click', function () {
      var key = chip.getAttribute('data-kind') + ':' + chip.getAttribute('data-label');
      document.querySelectorAll('.chip.on').forEach(function (c){ c.classList.remove('on'); });
      if (active === key) { spot.textContent = ''; active = null; return; }
      active = key; chip.classList.add('on');
      var lab = chip.getAttribute('data-label');
      if (chip.getAttribute('data-kind') === 'pos') {
        spot.textContent = '.w{opacity:.25} .p-' + lab + '{opacity:1;background:#fde68a}';
      } else {
        spot.textContent = '.e{opacity:.3} .e-' + lab + '{opacity:1;background:#fde68a}';
      }
    });
  });

  // Entity table: filter + click-to-sort (shared idiom with lexicon-html).
  var filter = document.getElementById('filter');
  filter.addEventListener('input', function () {
    var q = filter.value.trim().toLowerCase();
    document.querySelectorAll('#ents tbody tr').forEach(function (r) {
      r.classList.toggle('dim', q !== '' && r.textContent.toLowerCase().indexOf(q) === -1);
    });
  });
  var dirs = {};
  document.querySelectorAll('#ents thead th').forEach(function (th, col) {
    th.addEventListener('click', function () {
      var numeric = th.getAttribute('data-sort') === 'num';
      var asc = dirs[col] = !dirs[col];
      var body = document.querySelector('#ents tbody');
      Array.prototype.slice.call(body.querySelectorAll('tr')).sort(function (a, b) {
        var x = a.children[col].textContent.trim(), y = b.children[col].textContent.trim();
        if (numeric) { x = parseFloat(x)||0; y = parseFloat(y)||0; return asc ? x-y : y-x; }
        return asc ? x.localeCompare(y) : y.localeCompare(x);
      }).forEach(function (r){ body.appendChild(r); });
    });
  });
})();
</script>
</body>
</html>
"""


def _self_test() -> int:
    data = {
        "source": {"path": "demo.txt"},
        "model": {"name": "en_core_web_trf", "version": "3.8.0", "lang": "en"},
        "envelope": {"ulid": "0" * 26},
        "annotation": {
            "annotation_counts": {"tokens": 3, "entities": 1, "unique_entities": 1,
                                  "noun_phrases": 1, "pos_tags": 2, "entity_labels": 1},
            "pos_counts": {"PROPN": 1, "VERB": 1, "PUNCT": 1},
            "entity_counts": {"ORG": 1},
            "unique_entities": {"ORG": [{"text": "Airbus", "count": 1}]},
            "top_noun_phrases": [{"lemma": "airbus", "count": 1}],
            "legend": {"pos": {"PROPN": "proper noun", "VERB": "verb"},
                       "tag": {"NNP": "noun, proper singular"},
                       "entity": {"ORG": "Companies, agencies, institutions, etc."}},
            "paragraphs": [{
                "address": "0" * 26 + "/0001", "index": 1, "text": "Airbus flew <x>.",
                "tokens": [
                    {"text": "Airbus", "lemma": "Airbus", "pos": "PROPN", "tag": "NNP",
                     "start": 0, "end": 6, "is_alpha": True, "ent_type": "ORG"},
                    {"text": "flew", "lemma": "fly", "pos": "VERB", "tag": "VBD",
                     "start": 7, "end": 11, "is_alpha": True, "ent_type": None},
                    {"text": ".", "lemma": ".", "pos": "PUNCT", "tag": ".",
                     "start": 15, "end": 16, "is_punct": True, "ent_type": None},
                ],
                "entities": [{"text": "Airbus", "label": "ORG", "start": 0, "end": 6}],
                "noun_phrases": [],
            }],
        },
    }
    out = build_html(data, title="T & <s>")
    # Tokens are wrapped, POS-classed, and the entity token carries its label class.
    assert out.count('class="w ') == 3, out.count('class="w ')
    assert 'p-PROPN' in out and 'p-VERB' in out and 'p-PUNCT' in out
    assert 'e e-ORG' in out, "entity token must get its label class"
    # Source angle brackets are escaped, never injected raw.
    assert "&lt;x&gt;" in out and "<x>." not in out
    # Title escaping reaches <title>/<h1>.
    assert "T &amp; &lt;s&gt;" in out and "T & <s>" not in out
    # Embedded per-token data: 'fly' lemma kept (differs from 'flew'); 'Airbus'
    # lemma collapsed to 0 (equals surface). Flag bit for is_alpha (=2) present.
    assert '"fly"' in out or "'fly'" in out, "lemma that differs is embedded"
    assert "var TOK=" in out and "var LEG=" in out
    # Charts + legends + entity row render.
    assert out.count("barrow") >= 3 + 1 + 1, "pos(3)+ent(1)+np(1) bars"
    assert 'data-kind="pos"' in out and 'data-kind="ent"' in out
    assert ">Airbus</td>" in out, "entity table row"
    # Non-annotation input is rejected.
    for bad in ({"foo": 1}, [], "x"):
        try:
            build_html(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"expected ValueError for {bad!r}")
    _log("self-test: OK")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="annotate-html",
        description="Render a pos-annotate JSON document as standalone HTML.")
    parser.add_argument("path", nargs="?", help="pos-annotate JSON; reads stdin if omitted")
    parser.add_argument("--title", default=None, help="page title/heading")
    parser.add_argument("--top", type=int, default=25, help="rows in the noun-phrase chart (default: 25)")
    parser.add_argument("-o", "--output", help="write HTML here instead of stdout")
    parser.add_argument("--self-test", action="store_true", help="run correctness checks and exit")
    args = parser.parse_args(argv)

    if args.self_test:
        return _self_test()

    if not args.path and sys.stdin.isatty():
        _log("no input: give a FILE or pipe JSON in, e.g. "
             "`pos-annotate out.json | annotate-html` (see --help)")
        return 1

    try:
        raw = Path(args.path).read_text(encoding="utf-8") if args.path else sys.stdin.read()
    except OSError as exc:
        _log(f"cannot read input: {exc}")
        return 1

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        _log(f"input is not valid JSON: {exc}")
        return 1

    try:
        page = build_html(data, title=args.title, top_n=args.top)
    except ValueError as exc:
        _log(str(exc))
        return 1

    if args.output:
        try:
            Path(args.output).write_text(page, encoding="utf-8")
        except OSError as exc:
            _log(f"cannot write output: {exc}")
            return 1
        _log(f"wrote {args.output}")
    else:
        sys.stdout.write(page)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        sys.exit(130)
