#!/usr/bin/env python3
"""
lexicon-html — render a doc-envelope `--lexicon` JSON document as a standalone,
self-contained HTML page: a stats dashboard (token/type counts, type-token ratio,
hapax share), a top-words bar chart, a frequency-distribution histogram, bi/tri/
quadgram (phrase) charts, the source paragraphs with an on-demand frequency
heatmap, and a sortable/filterable lexicon table.

Consumes the JSON that `doc-envelope --lexicon` emits, so the two pipe together:

    doc-envelope --lexicon notes.md | lexicon-html > view.html

The output is one HTML file with inline CSS + JS — no network, no build step.
Stdlib only — no third-party dependencies.
"""

from __future__ import annotations

# MANPAGE >>>
# NAME
#     lexicon-html — render a doc-envelope lexicon as a standalone HTML dashboard
# NEEDS
#     binary: python3; credential: none; service: none.
# SYNOPSIS
#     lexicon-html [FILE] [--tokenizer MODE] [--title TITLE] [--top N]
#                  [--phrases N] [-o OUT] [--self-test]
# DESCRIPTION
#     Reads a doc-envelope `--lexicon` JSON document (FILE, or stdin) and writes a
#     single self-contained HTML page (stdout, or --output FILE) containing:
#       * a stats dashboard — total tokens, unique types, type-token ratio, hapax
#         (words seen once) share, and the most frequent word;
#       * a top-N word bar chart and a frequency-distribution histogram (how many
#         words occur 1x, 2x, 3-5x, ...) showing the document's Zipfian shape;
#       * bigram / trigram / quadgram charts — the most frequent multi-word phrases,
#         counted within paragraphs so they never bridge a paragraph boundary;
#       * the source paragraphs, every lexicon word clickable to trace all of its
#         occurrences, with an optional frequency HEATMAP toggle;
#       * a filterable, click-to-sort lexicon table.
#
#     The text reads plainly by default — the heatmap is opt-in — because the
#     lexicon covers the whole vocabulary and highlighting every word at once is
#     noise. Highlights use doc-envelope's own tokenizers, so spans line up with
#     the lexicon: pass the SAME --tokenizer you gave doc-envelope (default: word).
#     CSS and JS are inlined; the page needs no network.
# OPTIONS
#     --tokenizer MODE    word (default) | wordpunct | whitespace — must match the
#                         tokenizer doc-envelope used to build the lexicon
#     --title TITLE       page <title>/heading (default: "Lexicon view")
#     --top N             words to show in the top-words chart (default: 25)
#     --phrases N         n-grams per bi/tri/quadgram chart (default: 15)
#     -o, --output FILE   write HTML here instead of stdout
#     --self-test         run correctness checks and exit
#     -h, --help          show this manpage
# EXAMPLES
#     doc-envelope --lexicon notes.md | lexicon-html > view.html
#     lexicon-html out.json -o view.html --title "AF447 report" --top 40
#     doc-envelope --lexicon --tokenizer wordpunct d.txt | lexicon-html --tokenizer wordpunct
#     lexicon-html --self-test
# EXIT STATUS
#     0  ok / self-test passed     1  input error (missing/invalid JSON or no lexicon)
#     2  usage error (bad option, missing argument, invalid value)
# ENVIRONMENT
#     Reads stdin when no FILE is given; writes HTML to stdout, logs to stderr.
# KEYWORDS
#     lexicon html view render highlight token vocabulary concordance frequency
#     histogram stats dashboard zipf heatmap ngram bigram trigram quadgram phrase
#     collocation doc-envelope ulid table visualize
# SEE ALSO
#     doc-envelope - extract-url - st-man
# MANPAGE <<<

import argparse
import html
import json
import math
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Optional

# Same strategies as doc-envelope, so the highlight spans align with the lexicon
# tokens 1:1. finditer lets us walk tokens AND the gaps between them, so the
# original paragraph text is reconstructed exactly (whitespace/punct preserved).
_TOKENIZERS = {
    "word": re.compile(r"\w+"),
    "wordpunct": re.compile(r"\w+|[^\w\s]"),
    "whitespace": re.compile(r"\S+"),
}

# Frequency-distribution buckets: (label, inclusive-low, inclusive-high or None).
_BUCKETS = [
    ("1", 1, 1), ("2", 2, 2), ("3–5", 3, 5), ("6–10", 6, 10),
    ("11–25", 11, 25), ("26–100", 26, 100), ("100+", 101, None),
]


def _log(msg: str) -> None:
    """Diagnostics go to stderr, keeping stdout pure data (repo convention)."""
    print(f"lexicon-html: {msg}", file=sys.stderr)


def build_lexicon_map(data: dict) -> dict:
    """Map casefolded token -> lexicon entry (casefold matches doc-envelope's dedup)."""
    return {item["token"].casefold(): item for item in data.get("lexicon", [])}


def _esc(value: object) -> str:
    """HTML-escape for both text nodes and attribute values (quotes included)."""
    return html.escape(str(value), quote=True)


def _pct(part: float, whole: float) -> str:
    return f"{(100.0 * part / whole):.1f}%" if whole else "0.0%"


def render_paragraph(text: str, lexicon: dict, mode: str, log_max: float) -> str:
    """Reconstruct `text` exactly, wrapping known lexicon words in spans that carry
    a log-scaled heat (Zipfian counts make a linear scale collapse to nothing)."""
    regex = _TOKENIZERS[mode]
    out: list[str] = []
    pos = 0
    for m in regex.finditer(text):
        if m.start() > pos:                       # interstitial text (spaces, punct)
            out.append(_esc(text[pos:m.start()]))
        token = m.group()
        item = lexicon.get(token.casefold())
        if item is None:
            out.append(_esc(token))
        else:
            heat = math.log(item["count"] + 1) / log_max if log_max else 0.0
            out.append(
                f'<span class="tok" data-ulid="{_esc(item["ulid"])}"'
                f' style="--heat:{heat:.3f}"'
                f' title="{_esc(item["canonical"])} · {_esc(item["count"])}×'
                f' · {_esc(item["ulid"])}">{_esc(token)}</span>'
            )
        pos = m.end()
    if pos < len(text):
        out.append(_esc(text[pos:]))
    return "".join(out)


def _stat_cards(total: int, unique: int, hapax: int, top: Optional[dict]) -> str:
    top_label = f'{_esc(top["canonical"])} <small>({_esc(top["count"])}×)</small>' if top else "—"
    cards = [
        ("Tokens", f"{total:,}"),
        ("Unique words", f"{unique:,}"),
        ("Type/token ratio", _pct(unique, total)),
        ("Hapax (seen once)", f"{hapax:,} <small>({_pct(hapax, unique)})</small>"),
        ("Most frequent", top_label),
    ]
    return "".join(
        f'<div class="card"><div class="k">{k}</div><div class="v">{v}</div></div>'
        for k, v in cards
    )


def _bar_rows(items, label_of, count_of, max_count, ulid_of=None) -> str:
    rows = []
    for it in items:
        c = count_of(it)
        w = (100.0 * c / max_count) if max_count else 0.0
        ulid = f' data-ulid="{_esc(ulid_of(it))}"' if ulid_of else ""
        rows.append(
            f'<div class="barrow"{ulid}>'
            f'<span class="bl">{_esc(label_of(it))}</span>'
            f'<span class="btrack"><span class="bfill" style="width:{w:.2f}%"></span></span>'
            f'<span class="bc">{c:,}</span>'
            f'</div>'
        )
    return "".join(rows)


def count_ngrams(token_lists: list[list[str]], n: int) -> Counter:
    """Count n-grams WITHIN each token list (paragraph), so phrases never bridge a
    paragraph boundary. Tokens are expected pre-casefolded by the caller."""
    counts: Counter = Counter()
    for toks in token_lists:
        for i in range(len(toks) - n + 1):
            counts[tuple(toks[i:i + n])] += 1
    return counts


def _phrase_rows(items, max_count: int) -> str:
    """Render top n-grams: phrase on its own line (it can be long), bar + count below."""
    rows = []
    for gram, c in items:
        label = " ".join(gram)
        w = (100.0 * c / max_count) if max_count else 0.0
        rows.append(
            f'<div class="prow" title="{_esc(label)} · {c:,}×">'
            f'<div class="pl">{_esc(label)}</div>'
            f'<div class="pb"><span class="btrack">'
            f'<span class="bfill" style="width:{w:.2f}%"></span></span>'
            f'<span class="bc">{c:,}</span></div></div>'
        )
    return "".join(rows)


def _ngram_panel(token_lists, n: int, name: str, top_n: int) -> str:
    counts = count_ngrams(token_lists, n)
    top = counts.most_common(max(1, top_n))
    max_count = top[0][1] if top else 0
    repeated = sum(1 for _, c in counts.items() if c > 1)
    return (
        f'<div class="panel"><h3>{name} '
        f'<small>{len(counts):,} distinct · {repeated:,} repeated</small></h3>'
        f'<div class="chart phrases">{_phrase_rows(top, max_count)}</div></div>'
    )


def build_html(data: dict, *, title: str = "Lexicon view", mode: str = "word",
               top_n: int = 25, phrases_n: int = 15) -> str:
    if mode not in _TOKENIZERS:
        raise ValueError(f"unknown tokenizer: {mode}")
    if not isinstance(data, dict) or "lexicon" not in data or "paragraphs" not in data:
        raise ValueError("input is not a doc-envelope --lexicon document "
                         "(missing 'lexicon'/'paragraphs')")

    lex = data["lexicon"]
    lexicon = build_lexicon_map(data)
    counts = [e["count"] for e in lex]
    max_count = max(counts, default=0)
    log_max = math.log(max_count + 1) if max_count else 0.0

    total = data.get("token_count", sum(counts))
    unique = data.get("unique_tokens", len(lex))
    hapax = sum(1 for c in counts if c == 1)
    by_count = sorted(lex, key=lambda e: (-e["count"], e["first_index"]))
    top = by_count[0] if by_count else None

    # Top-N word chart.
    top_items = by_count[:max(1, top_n)]
    top_chart = _bar_rows(
        top_items, lambda e: e["canonical"], lambda e: e["count"], max_count,
        ulid_of=lambda e: e["ulid"])

    # Frequency-distribution histogram (Zipf shape).
    dist = []
    for label, lo, hi in _BUCKETS:
        n = sum(1 for c in counts if c >= lo and (hi is None or c <= hi))
        dist.append((label, n))
    dist_max = max((n for _, n in dist), default=0)
    dist_chart = _bar_rows(dist, lambda d: d[0], lambda d: d[1], dist_max)

    # n-gram (phrase) analysis — casefolded token stream, per-paragraph so phrases
    # don't bridge paragraph boundaries. Same tokenizer as the highlight spans.
    regex = _TOKENIZERS[mode]
    para_tokens = [[m.group().casefold() for m in regex.finditer(p["text"])]
                   for p in data["paragraphs"]]
    ngram_panels = "".join(
        _ngram_panel(para_tokens, n, name, phrases_n)
        for n, name in ((2, "Bigrams"), (3, "Trigrams"), (4, "Quadgrams"))
    )

    stats = _stat_cards(total, unique, hapax, top)

    paragraphs = "\n".join(
        f'<section class="para" id="{_esc(p["address"])}">'
        f'<div class="meta">¶ {_esc(p["index"])} · <code>{_esc(p["address"])}</code></div>'
        f'<p>{render_paragraph(p["text"], lexicon, mode, log_max)}</p>'
        f'</section>'
        for p in data["paragraphs"]
    )

    rows = "\n".join(
        f'<tr id="lex-{_esc(e["ulid"])}" data-ulid="{_esc(e["ulid"])}"'
        f' data-token="{_esc(e["token"].casefold())}">'
        f'<td><code>{_esc(e["ulid"])}</code></td>'
        f'<td>{_esc(e["canonical"])}</td>'
        f'<td><code>{_esc(e["token"])}</code></td>'
        f'<td class="num">{_esc(e["count"])}</td>'
        f'<td class="num">{_esc(e["first_index"])}</td>'
        f'<td class="pos">{_esc(", ".join(map(str, e.get("positions", []))))}</td>'
        f'</tr>'
        for e in lex
    )

    header = (
        f'<strong>Document ULID:</strong> <code>{_esc(data.get("ulid", ""))}</code> · '
        f'{_esc(data.get("paragraph_count", len(data["paragraphs"])))} paragraphs'
    )

    return (_TEMPLATE
            .replace("@TITLE@", _esc(title))
            .replace("@HEADER@", header)
            .replace("@STATS@", stats)
            .replace("@TOPN@", _esc(len(top_items)))
            .replace("@TOPWORDS@", top_chart)
            .replace("@DISTRIB@", dist_chart)
            .replace("@NGRAMS@", ngram_panels)
            .replace("@PARAGRAPHS@", paragraphs)
            .replace("@ROWS@", rows))


_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>@TITLE@</title>
<style>
  :root { --accent:#d6a800; --ink:#111; --line:#e2e2e2; --bg:#fafafa; --card:#fff; }
  * { box-sizing: border-box; }
  body { font-family: system-ui, -apple-system, sans-serif; max-width: 1140px;
         margin: 36px auto; padding: 0 18px; line-height: 1.7; background:var(--bg); color:var(--ink); }
  h1 { margin: 0 0 4px; }
  h2 { margin: 36px 0 12px; font-size: 18px; }
  .summary { padding:12px 16px; background:var(--card); border:1px solid var(--line);
             border-radius:12px; margin:14px 0 8px; font-size:13px; color:#444; }

  .cards { display:grid; grid-template-columns:repeat(auto-fit,minmax(150px,1fr)); gap:12px; margin:18px 0; }
  .card { background:var(--card); border:1px solid var(--line); border-radius:12px; padding:14px 16px; }
  .card .k { font-size:12px; color:#777; text-transform:uppercase; letter-spacing:.04em; }
  .card .v { font-size:22px; font-weight:600; margin-top:4px; }
  .card .v small { font-size:13px; font-weight:400; color:#888; }

  .panels { display:grid; grid-template-columns:1fr 1fr; gap:18px; }
  .panels3 { grid-template-columns:repeat(auto-fit,minmax(240px,1fr)); }
  @media (max-width:760px){ .panels { grid-template-columns:1fr; } }
  .panel { background:var(--card); border:1px solid var(--line); border-radius:12px; padding:14px 16px; }
  .panel h3 { margin:0 0 10px; font-size:13px; color:#555; text-transform:uppercase; letter-spacing:.04em; }
  .panel h3 small { font-weight:400; text-transform:none; letter-spacing:0; color:#aaa; font-size:11px; }
  .prow { margin-bottom:7px; }
  .prow .pl { font-size:13px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
  .prow .pb { display:grid; grid-template-columns:1fr 44px; gap:8px; align-items:center; }
  .chart { display:flex; flex-direction:column; gap:5px; }
  .barrow { display:grid; grid-template-columns:120px 1fr 56px; align-items:center; gap:8px; font-size:13px; cursor:default; }
  .panel .barrow[data-ulid] { cursor:pointer; }
  .panel .barrow[data-ulid]:hover .bl { color:var(--accent); }
  .bl { white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
  .btrack { background:#f0eecf; border-radius:5px; height:14px; overflow:hidden; }
  .bfill { display:block; height:100%; background:linear-gradient(90deg,#ffd34d,var(--accent)); }
  .bc { text-align:right; font-variant-numeric:tabular-nums; color:#555; }

  .toolbar { display:flex; gap:10px; align-items:center; margin:6px 0 10px; flex-wrap:wrap; }
  button.toggle { font:inherit; font-size:13px; padding:6px 12px; border:1px solid #ccc; border-radius:999px;
                  background:#fff; cursor:pointer; }
  button.toggle[aria-pressed="true"] { background:var(--accent); border-color:var(--accent); color:#1a1500; }
  .hint { color:#999; font-size:12px; }

  .para { background:var(--card); border:1px solid var(--line); border-radius:12px; padding:16px 18px; margin-bottom:14px; }
  .meta { font-size:12px; color:#999; margin-bottom:8px; }
  .tok { cursor:pointer; border-radius:3px; padding:0 1px; transition:background .08s; }
  body.heat .tok { background: hsl(48 95% 50% / calc(0.07 + 0.62 * var(--heat,0))); }
  .tok:hover { background:#fff3a3; }
  .tok.peer { background:#ffe9a3; }
  .tok.selected { background:#ffb3a3; outline:1px solid #c0392b; }

  .controls { display:flex; gap:10px; align-items:center; margin:8px 0; flex-wrap:wrap; }
  #filter { padding:6px 10px; border:1px solid #ccc; border-radius:8px; font-size:14px; flex:1; min-width:180px; }
  table { width:100%; border-collapse:collapse; background:var(--card); }
  th, td { border:1px solid var(--line); padding:7px 8px; text-align:left; font-size:13px; vertical-align:top; }
  th { background:#f0f0f0; position:sticky; top:0; cursor:pointer; user-select:none; }
  td.num { text-align:right; font-variant-numeric:tabular-nums; }
  td.pos { color:#777; font-size:12px; max-width:280px; word-break:break-word; }
  tr.hit > td { background:#fff7cc; }
  tr.dim { display:none; }
  code { font-size:12px; }
</style>
</head>
<body>
  <h1>@TITLE@</h1>
  <div class="summary">@HEADER@</div>

  <div class="cards">@STATS@</div>

  <div class="panels">
    <div class="panel">
      <h3>Top @TOPN@ words</h3>
      <div class="chart">@TOPWORDS@</div>
    </div>
    <div class="panel">
      <h3>Words by frequency</h3>
      <div class="chart">@DISTRIB@</div>
    </div>
  </div>

  <h2>Phrases <span class="hint">— most frequent n-grams (within paragraphs)</span></h2>
  <div class="panels panels3">@NGRAMS@</div>

  <h2>Text</h2>
  <div class="toolbar">
    <button class="toggle" id="heat" aria-pressed="false">Frequency heatmap</button>
    <span class="hint">click any word to trace every occurrence · hover to peek</span>
  </div>
  <div id="doc">@PARAGRAPHS@</div>

  <h2>Lexicon</h2>
  <div class="controls">
    <input id="filter" type="search" placeholder="filter words…" autocomplete="off" />
    <span class="hint">click a header to sort · click a row to select its word</span>
  </div>
  <table id="lex">
    <thead><tr>
      <th data-sort="text">ULID</th>
      <th data-sort="text">Canonical</th>
      <th data-sort="text">Token</th>
      <th data-sort="num">Count</th>
      <th data-sort="num">First</th>
      <th data-sort="text">Positions</th>
    </tr></thead>
    <tbody>@ROWS@</tbody>
  </table>

<script>
(function () {
  var selected = null, peers = [];

  function clearClass(sel, cls) {
    document.querySelectorAll(sel).forEach(function (n) { n.classList.remove(cls); });
  }
  function select(ulid) {
    clearClass('.tok.selected', 'selected');
    clearClass('tr.hit', 'hit');
    if (!ulid || ulid === selected) { selected = null; return; }
    selected = ulid;
    document.querySelectorAll('.tok[data-ulid="' + ulid + '"]').forEach(function (n) {
      n.classList.add('selected');
    });
    var row = document.getElementById('lex-' + ulid);
    if (row) { row.classList.add('hit'); row.scrollIntoView({block:'center', behavior:'smooth'}); }
  }

  // One delegated listener for the whole document — scales to 80k+ spans.
  document.addEventListener('click', function (e) {
    var host = e.target.closest('[data-ulid]');
    if (host) select(host.getAttribute('data-ulid'));
  });
  var doc = document.getElementById('doc');
  doc.addEventListener('mouseover', function (e) {
    var t = e.target.closest('.tok'); if (!t) return;
    var u = t.getAttribute('data-ulid');
    peers = doc.querySelectorAll('.tok[data-ulid="' + u + '"]');
    peers.forEach(function (n) { n.classList.add('peer'); });
  });
  doc.addEventListener('mouseout', function () {
    peers.forEach(function (n) { n.classList.remove('peer'); }); peers = [];
  });

  document.getElementById('heat').addEventListener('click', function () {
    var on = document.body.classList.toggle('heat');
    this.setAttribute('aria-pressed', on ? 'true' : 'false');
  });

  var filter = document.getElementById('filter');
  filter.addEventListener('input', function () {
    var q = filter.value.trim().toLowerCase();
    document.querySelectorAll('#lex tbody tr').forEach(function (r) {
      var hay = (r.getAttribute('data-token') || '') + ' ' + r.textContent.toLowerCase();
      r.classList.toggle('dim', q !== '' && hay.indexOf(q) === -1);
    });
  });

  var dirs = {};
  document.querySelectorAll('#lex thead th').forEach(function (th, col) {
    th.addEventListener('click', function () {
      var numeric = th.getAttribute('data-sort') === 'num';
      var asc = dirs[col] = !dirs[col];
      var body = document.querySelector('#lex tbody');
      var rows = Array.prototype.slice.call(body.querySelectorAll('tr'));
      rows.sort(function (a, b) {
        var x = a.children[col].textContent.trim(), y = b.children[col].textContent.trim();
        if (numeric) { x = parseFloat(x) || 0; y = parseFloat(y) || 0; return asc ? x - y : y - x; }
        return asc ? x.localeCompare(y) : y.localeCompare(x);
      });
      rows.forEach(function (r) { body.appendChild(r); });
    });
  });
})();
</script>
</body>
</html>
"""


def _self_test() -> int:
    data = {
        "ulid": "0" * 26,
        "paragraph_count": 1,
        "token_count": 6,
        "unique_tokens": 3,
        "paragraphs": [{"address": "0" * 26 + "/0001",
                        "index": 1, "text": "Cat <cat> cat sat sat ran."}],
        "lexicon": [
            {"ulid": "U1", "token": "cat", "canonical": "Cat", "count": 3,
             "first_index": 1, "positions": [1, 2, 3]},
            {"ulid": "U2", "token": "sat", "canonical": "sat", "count": 2,
             "first_index": 4, "positions": [4, 5]},
            {"ulid": "U3", "token": "ran", "canonical": "ran", "count": 1,
             "first_index": 6, "positions": [6]},
        ],
    }
    out = build_html(data, title="T & <s>", mode="word", top_n=25)
    # Every "cat" (both cases) highlights, sharing one ULID; +1 chart bar +1 table row.
    assert out.count('data-ulid="U1"') == 5, out.count('data-ulid="U1"')  # 3 spans+bar+row
    assert out.count('class="tok"') == 6, out.count('class="tok"')        # 6 word tokens
    # Angle brackets from source are escaped, never injected raw.
    assert "&lt;" in out and "&gt;" in out and "<cat>" not in out
    # Title escaping reaches both <title> and <h1>.
    assert "T &amp; &lt;s&gt;" in out and "T & <s>" not in out
    # Stats: hapax = 1 of 3 types; type/token ratio shown.
    assert ">1 <small>(33.3%)</small><" in out, "hapax card"
    assert ">50.0%<" in out, "type/token ratio (3/6)"
    # Heat is log-scaled, so the 3x word is hotter than the 1x word but not 3x as hot.
    assert "--heat:1.000" in out, "max-count word should be full heat"
    # Frequency-distribution buckets render (the '1' bucket holds 1 word: 'ran').
    assert out.count("barrow") >= 3 + 7, "top-words + 7 distribution rows"
    # n-grams: tokens casefold to [cat,cat,cat,sat,sat,ran]; "cat cat" occurs 2×
    # and is the top bigram; trigram "cat cat cat" and a quadgram both appear.
    assert '>cat cat</div>' in out, "top bigram"
    assert '>cat cat cat</div>' in out, "top trigram"
    assert '>cat cat cat sat</div>' in out, "top quadgram"
    assert "Bigrams" in out and "Trigrams" in out and "Quadgrams" in out
    # Phrases must not bridge paragraphs: a 2-paragraph doc yields no cross-gram.
    two = {"ulid": "0" * 26, "paragraphs": [
        {"address": "a", "index": 1, "text": "alpha beta"},
        {"address": "b", "index": 2, "text": "gamma delta"}],
        "lexicon": [{"ulid": f"U{i}", "token": w, "canonical": w, "count": 1,
                     "first_index": i + 1, "positions": [i + 1]}
                    for i, w in enumerate(["alpha", "beta", "gamma", "delta"])]}
    toks = [["alpha", "beta"], ["gamma", "delta"]]
    bg = count_ngrams(toks, 2)
    assert ("beta", "gamma") not in bg, "bigram must not bridge paragraphs"
    assert bg[("alpha", "beta")] == 1 and len(bg) == 2
    # Lexicon-less / non-dict input is rejected, not silently rendered.
    for bad in ({"paragraphs": []}, [], "x"):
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
        prog="lexicon-html",
        description="Render a doc-envelope --lexicon JSON document as standalone HTML.")
    parser.add_argument("path", nargs="?", help="doc-envelope --lexicon JSON; reads stdin if omitted")
    parser.add_argument("--tokenizer", choices=list(_TOKENIZERS), default="word",
                        help="tokenizer doc-envelope used to build the lexicon (default: word)")
    parser.add_argument("--title", default="Lexicon view", help="page title/heading")
    parser.add_argument("--top", type=int, default=25, help="words in the top-words chart (default: 25)")
    parser.add_argument("--phrases", type=int, default=15,
                        help="n-grams per bi/tri/quadgram chart (default: 15)")
    parser.add_argument("-o", "--output", help="write HTML here instead of stdout")
    parser.add_argument("--self-test", action="store_true", help="run correctness checks and exit")
    args = parser.parse_args(argv)

    if args.self_test:
        return _self_test()

    if not args.path and sys.stdin.isatty():
        _log("no input: give a FILE or pipe JSON in, e.g. "
             "`doc-envelope --lexicon notes.md | lexicon-html` (see --help)")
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
        page = build_html(data, title=args.title, mode=args.tokenizer,
                          top_n=args.top, phrases_n=args.phrases)
    except ValueError as exc:
        _log(str(exc))
        if isinstance(data, dict) and "lexicon" not in data:
            _log("hint: re-run doc-envelope with --lexicon to include the vocabulary")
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
