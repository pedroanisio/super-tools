"""Geometry-driven page reconstruction from layout_runs.

When pdf-extract is run with --geometry the bundle carries `layout_runs`:
word-level runs each with a bbox in PDF user space (points, origin bottom-left).
That is far better structural signal than the flat text layer — bbox height is
the font size, x positions reveal columns/tables, and the top/bottom margin
bands hold running headers and footers. This module rebuilds each page from
those runs:

  * cluster runs into lines by baseline,
  * derive a document body font size (median run height),
  * drop running headers / footers (margin band + small font or "… | N"),
  * classify each line as heading (big font), table row (multi-column), or
    body, and group consecutive body lines into paragraphs and consecutive
    table rows into an aligned block.

This replaces the capitalization-guessing heuristic for geometry bundles, which
mis-rendered tables and running headers as giant headings.
"""

from __future__ import annotations

import html
import re
import statistics
from typing import Any

_RUNNING_HEADER = re.compile(r"(?:^\s*\d{1,4}\s*$|\|\s*\d{1,4}\s*$|^\s*\d{1,4}\s*\|)")
# A table-of-contents entry: "<title> | <page>" where the dot leader extracts
# as a pipe and the page is arabic or roman. e.g. "1.1 Database Properties|3".
_LEADER = re.compile(r"^(.*?)\s*\|\s*(\d{1,4}|[IVXLCM]{1,8})\s*$")
_NUMONLY = re.compile(r"^(?:\d{1,4}|[IVXLCM]{2,8})$")
_TOC_DEPTH = re.compile(r"^(\d+(?:\.\d+)+)")


def _leader_parts(line: dict) -> tuple[str, str] | None:
    """If this line is a ToC entry, return (title, page); else None."""
    m = _LEADER.match(line["text"])
    if m and re.search(r"[A-Za-z]", m.group(1)):
        return m.group(1).strip(), m.group(2)
    # Fallback for books without the pipe leader: a bare page number sitting
    # far to the right (a wide gap before the last run).
    runs = line["runs"]
    if len(runs) >= 2:
        last = (runs[-1]["text"] or "").strip()
        if _NUMONLY.match(last) and runs[-1]["bbox_x0"] - runs[-2]["bbox_x1"] > 1.8 * line["size"]:
            title = " ".join((r["text"] or "").strip() for r in runs[:-1]).strip()
            if re.search(r"[A-Za-z]", title):
                return title, last
    return None


def _leader_html(title: str, page: str) -> str:
    m = _TOC_DEPTH.match(title)
    depth = m.group(1).count(".") if m else 0
    style = f' style="padding-left:{depth * 18}px"' if depth else ""
    return (f'<div class="lead"{style}><span class="lt">{html.escape(title)}</span>'
            f'<span class="dots"></span><span class="lp">{html.escape(page)}</span></div>')


def _median(xs: list[float], default: float) -> float:
    return statistics.median(xs) if xs else default


def document_body_size(runs: list[dict]) -> float:
    heights = [r["bbox_y1"] - r["bbox_y0"] for r in runs
               if (r.get("text") or "").strip() and r["bbox_y1"] > r["bbox_y0"]]
    return _median(heights, 10.0) or 10.0


def _inline(runs: list[dict]) -> str:
    """Render a line's runs as inline HTML, honoring per-run bold/italic."""
    parts: list[str] = []
    for r in runs:
        t = html.escape((r.get("text") or "").strip())
        if not t:
            continue
        if r.get("bold"):
            t = f"<strong>{t}</strong>"
        if r.get("italic"):
            t = f"<em>{t}</em>"
        parts.append(t)
    # Merge adjacent same-style spans: "…</strong> <strong>…" -> one run.
    joined = " ".join(parts)
    joined = re.sub(r"</strong>\s+<strong>", " ", joined)
    joined = re.sub(r"</em>\s+<em>", " ", joined)
    return joined


def _inline_md(runs: list[dict]) -> str:
    parts: list[str] = []
    for r in runs:
        t = (r.get("text") or "").strip()
        if not t:
            continue
        if r.get("bold"):
            t = f"**{t}**"
        elif r.get("italic"):
            t = f"_{t}_"
        parts.append(t)
    return " ".join(parts)


def _mkline(runs: list[dict]) -> dict:
    runs = sorted(runs, key=lambda r: r["bbox_x0"])
    heights = [r["bbox_y1"] - r["bbox_y0"] for r in runs]
    # Prefer the captured font size; fall back to bbox height for older bundles.
    font_sizes = [r["font_size"] for r in runs if r.get("font_size")]
    size = _median(font_sizes, 0.0) or _median(heights, 10.0)
    words = [(r["text"] or "").strip() for r in runs]
    text = " ".join(w for w in words if w)
    # count "big" horizontal gaps between consecutive runs (column separators)
    big_gaps = 0
    for a, b in zip(runs, runs[1:]):
        if b["bbox_x0"] - a["bbox_x1"] > max(2.0 * size, 12.0):
            big_gaps += 1
    return {
        "runs": runs,
        "text": text,
        "size": size,
        "y_top": max(r["bbox_y1"] for r in runs),
        "y_bot": min(r["bbox_y0"] for r in runs),
        "x_left": min(r["bbox_x0"] for r in runs),
        "big_gaps": big_gaps,
        "n_words": len([w for w in words if w]),
    }


def group_lines(runs: list[dict]) -> list[dict]:
    """Cluster word-runs into lines by baseline (y0), top-of-page first."""
    rs = [r for r in runs if (r.get("text") or "").strip() and r["bbox_y1"] > r["bbox_y0"]]
    rs.sort(key=lambda r: (-r["bbox_y0"], r["bbox_x0"]))
    lines: list[list[dict]] = []
    cur: list[dict] = []
    cur_y = None
    for r in rs:
        h = r["bbox_y1"] - r["bbox_y0"]
        y0 = r["bbox_y0"]
        if cur and cur_y is not None and abs(y0 - cur_y) <= 0.55 * h:
            cur.append(r)
            cur_y = (cur_y * (len(cur) - 1) + y0) / len(cur)
        else:
            if cur:
                lines.append(_mkline(cur))
            cur = [r]
            cur_y = y0
    if cur:
        lines.append(_mkline(cur))
    return lines


def _is_running_head(line: dict, ph: float, body: float) -> bool:
    band = max(0.055 * ph, 1.9 * body)
    in_top = line["y_top"] >= ph - band
    in_bot = line["y_bot"] <= band
    if not (in_top or in_bot):
        return False
    if line["size"] <= body * 1.12:
        return True
    return bool(_RUNNING_HEADER.search(line["text"]))


def _mark_tables(lines: list[dict], body: float) -> None:
    """Flag maximal runs of >=2 short, column-aligned lines as table rows.

    Column gaps in tightly-set tables fall below any single-line gap threshold,
    so we detect tables by structure instead: consecutive short lines whose run
    x-positions line up in >=2 shared columns. Prose fails this — wrapped lines
    share only the left margin — so body text is not swept in.
    """
    def candidate(ln: dict) -> bool:
        return (ln["n_words"] >= 2 and ln["n_words"] <= 8
                and not ln.get("heading") and not ln.get("lead") and not ln.get("drop"))

    def aligned(a: dict, b: dict) -> bool:
        if not (candidate(a) and candidate(b)):
            return False
        xa = [r["bbox_x0"] for r in a["runs"]]
        xb = [r["bbox_x0"] for r in b["runs"]]
        shared = sum(1 for x in xa if any(abs(x - y) <= 4.0 for y in xb))
        return shared >= 2

    n = len(lines)
    i = 0
    while i < n:
        j = i
        while j + 1 < n and aligned(lines[j], lines[j + 1]):
            j += 1
        if j > i:
            for k in range(i, j + 1):
                lines[k]["is_table"] = True
            i = j + 1
        else:
            i += 1


def _table_html(block: list[dict], body: float) -> str:
    """Render a run of columnar lines as a monospace, column-aligned block."""
    cw = max(body * 0.5, 3.0)
    x_left = min(l["x_left"] for l in block)
    rows: list[str] = []
    for line in block:
        cells = sorted(line["runs"], key=lambda r: r["bbox_x0"])
        buf = ""
        for r in cells:
            col = max(len(buf) + (1 if buf else 0), round((r["bbox_x0"] - x_left) / cw))
            buf += " " * (col - len(buf)) + (r["text"] or "").strip()
        rows.append(html.escape(buf.rstrip()))
    return '<pre class="tbl">' + "\n".join(rows) + "</pre>"


def _dehyphenate(a: str, b: str) -> str | None:
    if a.endswith("-") and b[:1].islower():
        return a[:-1] + b
    return None


def render_page_html(runs: list[dict], page_height: float, body: float,
                     page_number: int = 0, toc: list | None = None) -> str:
    lines = _classified_lines(runs, page_height, body)
    if not lines:
        return '<p class="empty-page">No positioned text on this page.</p>'

    chunks: list[str] = []
    para: list[str] = []
    table: list[dict] = []
    prev_bot: float | None = None
    head_n = 0

    def flush_para() -> None:
        nonlocal para
        if para:
            raw, out = para[0]
            for nraw, nhtml in para[1:]:
                if raw.endswith("-") and nraw[:1].islower():
                    out = re.sub(r"-((?:</(?:strong|em)>)*)$", r"\1", out) + nhtml
                    raw = raw[:-1] + nraw
                else:
                    out, raw = f"{out} {nhtml}", f"{raw} {nraw}"
            if out.strip():
                chunks.append(f"<p>{out}</p>")
            para = []

    def flush_table() -> None:
        nonlocal table
        if table:
            chunks.append(_table_html(table, body))
            table = []

    for line in lines:
        if line.get("drop"):
            flush_para(); flush_table(); prev_bot = line["y_bot"]; continue
        if line.get("lead"):
            flush_para(); flush_table()
            chunks.append(_leader_html(*line["lead"]))
        elif line.get("is_table"):
            flush_para(); table.append(line)
        elif line.get("heading"):
            flush_para(); flush_table()
            tag = "h2" if line["ratio"] >= 1.35 else "h3"
            if tag == "h2" and toc is not None:
                head_n += 1
                anchor = f"h-{page_number}-{head_n}"
                toc.append({"anchor": anchor, "text": line["text"], "page": page_number})
                chunks.append(f'<{tag} id="{html.escape(anchor, quote=True)}">{html.escape(line["text"])}</{tag}>')
            else:
                chunks.append(f"<{tag}>{html.escape(line['text'])}</{tag}>")
        else:
            flush_table()
            # A line beginning with a bold run is a run-in heading term
            # ("Persistence." …) — start a new paragraph there. Also break on a
            # blank-line-sized vertical gap.
            first_bold = bool(line["runs"]) and line["runs"][0].get("bold")
            big_gap = prev_bot is not None and (prev_bot - line["y_top"]) > 0.9 * body
            if para and (first_bold or big_gap):
                flush_para()
            para.append((line["text"], _inline(line["runs"])))
        prev_bot = line["y_bot"]

    flush_para(); flush_table()
    return "\n".join(chunks)


def _classified_lines(runs: list[dict], page_height: float, body: float) -> list[dict]:
    """Group runs into lines and annotate drop/heading/is_table flags."""
    lines = group_lines(runs)
    for ln in lines:
        ln["ratio"] = ln["size"] / body if body else 1.0
        ln["drop"] = _is_running_head(ln, page_height, body)
        ln["lead"] = None if ln["drop"] else _leader_parts(ln)
        ln["heading"] = (not ln["drop"] and not ln["lead"] and ln["ratio"] >= 1.18
                         and ln["big_gaps"] == 0 and ln["n_words"] <= 16)
    _mark_tables(lines, body)
    return lines


def render_page_md(runs: list[dict], page_height: float, body: float) -> str:
    """Markdown mirror: headings, paragraphs, fenced tables."""
    lines = _classified_lines(runs, page_height, body)
    out: list[str] = []
    para: list[str] = []
    table: list[dict] = []

    def flush_para() -> None:
        nonlocal para
        if para:
            out.append(" ".join(para).strip()); out.append(""); para.clear()

    def flush_table() -> None:
        nonlocal table
        if table:
            rows = _table_html(table, body).replace('<pre class="tbl">', "").replace("</pre>", "")
            out.append("```"); out.append(rows); out.append("```"); out.append("")
            table.clear()

    for line in lines:
        if line.get("drop"):
            continue
        if line.get("lead"):
            flush_para(); flush_table()
            title, page = line["lead"]
            out.append(f"{title} — {page}")
        elif line.get("is_table"):
            flush_para(); table.append(line)
        elif line.get("heading"):
            flush_para(); flush_table()
            out.append(("## " if line["ratio"] >= 1.35 else "### ") + line["text"]); out.append("")
        else:
            flush_table()
            if para and bool(line["runs"]) and line["runs"][0].get("bold"):
                flush_para()
            para.append(_inline_md(line["runs"]))
    flush_para(); flush_table()
    return "\n".join(out).strip()
