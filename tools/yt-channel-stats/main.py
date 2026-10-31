#!/usr/bin/env python3
"""yt-channel-stats — public stats for any YouTube channel, no API key (yt-dlp)."""
# MANPAGE >>>
# NAME
#     yt-channel-stats — public stats for any YouTube channel: views, cadence, outliers
# NEEDS
#     binary: python3; yt-dlp; markdown and weasyprint for PDF; credential: none; service: YouTube.
# SYNOPSIS
#     yt-channel-stats CHANNEL... [--tabs LIST] [-n N] [--top N] [--deep N]
#                      [-o DIR] [--json] [--no-save] [--no-pdf]
#     yt-channel-stats --from-dir DIR [--top N] [--json] [--no-save]
# DESCRIPTION
#     Lists every upload on a channel's Videos, Shorts and Live tabs through
#     yt-dlp (no download, no API key) and reports, per tab: upload count, total
#     / median / mean / p90 / max views, median length, upload cadence over the
#     last 30/90/365 days, the top videos scored against the tab's median views
#     (the outlier score), and the title terms over-represented in the top 10%.
#     Several channels in one run add a side-by-side comparison.
#
#     CHANNEL is a channel URL, an @handle, or a UC… channel id.
#
#     The listing is one cheap request per ~30 uploads but carries only what the
#     channel page shows: view counts are YouTube's rounded figures, dates older
#     than a few weeks are approximate ("1 year ago"), and Shorts carry neither
#     date nor duration. --deep N additionally fetches the full metadata of the
#     N newest uploads per tab (one request each) for exact dates, likes and
#     comment counts, and reports like / comment / engagement rates for them.
#
#     The report goes to stdout (--json for the machine-readable stats). Unless
#     --no-save, each channel also gets a run-stamped directory holding the raw
#     listings (<tab>.json), videos.csv, stats.json, report.md and report.pdf
#     (a multi-channel run also writes comparison.pdf with every report); --from-dir
#     recomputes from such a directory (or from `yt-dlp --flat-playlist -J`
#     dumps named <tab>.json) without touching the network.
# OPTIONS
#     --tabs LIST        comma-separated tabs (default: videos,shorts,streams)
#     -n, --max-videos N only the newest N uploads per tab (default: all)
#     --top N            rows in each top-videos table (default 10)
#     --deep N           full metadata for the N newest uploads per tab (default 0)
#     -o, --output DIR   output root (default: var/out/yt-channel-stats/<run-id>)
#     --from-dir DIR     analyse saved <tab>.json listings instead of fetching
#     --json             print stats as JSON instead of the text report
#     --no-save          write no files
#     --no-pdf           do not render report.pdf
#     -h, --help         show this manpage
# EXIT STATUS
#     0  every channel reported
#     1  one or more channels could not be fetched
#     2  usage error (bad option, missing argument, invalid value)
#     3  yt-dlp unavailable
# ENVIRONMENT
#     ST_VAR, ST_RUN_ID, ST_LOG_LEVEL — set by the launcher (see README).
#     Needs the yt-dlp Python package (repo .venv, or tools/yt-channel-stats/.venv);
#     the PDF also needs markdown and weasyprint (skipped with a warning if absent).
# EXAMPLES
#     yt-channel-stats @JulianGoldieSEO
#     yt-channel-stats @a @b @c --tabs videos -n 200      # quick comparison
#     yt-channel-stats https://www.youtube.com/@x --deep 30 --json | jq .
#     yt-channel-stats --from-dir var/out/yt-channel-stats/<run-id>/x
# KEYWORDS
#     youtube channel stats statistics analytics views subscribers cadence
#     outlier competitor research shorts engagement yt-dlp socialblade vidiq
# SEE ALSO
#     media-dl - transcribe - st-man
# MANPAGE <<<

from __future__ import annotations

import argparse
import csv
import datetime as _dt
import json
import logging
import math
import os
import re
import statistics
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

TOOL = "yt-channel-stats"
TABS = ("videos", "shorts", "streams")
WINDOWS = (30, 90, 365)

# ── super-tools runtime: var/ output, per-run id, stderr logging ──────
# ST_VAR / ST_RUN_ID are set by the launcher; fall back for direct invocation.
VAR = Path(os.environ.get("ST_VAR") or Path(__file__).resolve().parents[2] / "var")
RUN_ID = os.environ.get("ST_RUN_ID") or (
    _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + os.urandom(3).hex()
)
os.environ["ST_RUN_ID"] = RUN_ID

LOG = logging.getLogger(TOOL)

STOPWORDS = frozenset(
    "a an and are as at be but by for from how i in is it my of on or that the this to "
    "vs was we what when why with you your".split()
)


class UsageError(Exception):
    pass


class DependencyUnavailable(Exception):
    """A required program (yt-dlp) is missing; main() exits 3."""


class _YdlLogger:
    """Route yt-dlp's chatter to our stderr logger so stdout stays data-only."""

    def debug(self, msg: str) -> None:
        LOG.debug(msg)

    info = debug

    def warning(self, msg: str) -> None:
        LOG.debug(msg)

    def error(self, msg: str) -> None:
        LOG.debug(msg)


# ── channel reference ────────────────────────────────────────────────
_CHANNEL_PATH = re.compile(r"^/(@[^/]+|(?:channel|c|user)/[^/]+)")


def normalize_channel(ref: str) -> tuple[str, str]:
    """Return (base channel URL, filesystem slug) for a URL, @handle or UC… id."""
    ref = ref.strip()
    if ref.startswith("@") and len(ref) > 1 and "/" not in ref:
        return f"https://www.youtube.com/{ref}", ref[1:]
    if re.fullmatch(r"UC[\w-]{22}", ref):
        return f"https://www.youtube.com/channel/{ref}", ref
    m = re.match(r"^(?:https?://)?(?:www\.|m\.)?youtube\.com(/[^?#]*)", ref)
    cm = _CHANNEL_PATH.match(m.group(1)) if m else None
    if not cm:
        raise UsageError(f"not a YouTube channel URL, @handle or UC… id: {ref!r}")
    path = cm.group(1)
    return f"https://www.youtube.com/{path}", path.rsplit("/", 1)[-1].lstrip("@")


# ── fetching (network) ───────────────────────────────────────────────
def _yt_dlp():
    try:
        import yt_dlp
    except ImportError as e:
        raise DependencyUnavailable(
            "yt-dlp is not importable — install it into the repo .venv "
            "(uv pip install -r tools/yt-channel-stats/requirements.txt)"
        ) from e
    return yt_dlp


def fetch_tab(base_url: str, tab: str, limit: int | None) -> dict | None:
    """Flat listing of one channel tab; None when the channel has no such tab."""
    yt_dlp = _yt_dlp()
    opts = {
        "extract_flat": "in_playlist",
        "quiet": True,
        "logger": _YdlLogger(),
        "extractor_args": {"youtubetab": {"approximate_date": [""]}},
    }
    if limit:
        opts["playlistend"] = limit
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.sanitize_info(ydl.extract_info(f"{base_url}/{tab}", download=False))
    except yt_dlp.utils.DownloadError as e:
        if "does not have a" in str(e):
            LOG.info("no %s tab", tab)
            return None
        raise


def fetch_video(video_id: str) -> dict | None:
    """Full metadata for one video (exact date, likes, comments); None on failure."""
    yt_dlp = _yt_dlp()
    opts = {"quiet": True, "logger": _YdlLogger(), "skip_download": True,
            "ignore_no_formats_error": True}
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=False)
    except yt_dlp.utils.DownloadError as e:
        LOG.warning("deep fetch failed for %s: %s", video_id, e)
        return None
    return {k: info.get(k) for k in
            ("like_count", "comment_count", "view_count", "timestamp", "upload_date", "duration")}


def deepen(listing: dict, n: int) -> None:
    """Enrich the n newest entries of a listing in place with exact metadata."""
    entries = [e for e in listing.get("entries") or [] if e and e.get("id")][:n]
    with ThreadPoolExecutor(max_workers=4) as pool:
        for entry, full in zip(entries, pool.map(lambda e: fetch_video(e["id"]), entries)):
            if full:
                entry.update({k: v for k, v in full.items() if v is not None})
                entry["deep"] = True


# ── statistics (pure) ────────────────────────────────────────────────
def percentile(values: list[float], p: float) -> float:
    """Linear-interpolated percentile (p in 0..100) of a non-empty list."""
    s = sorted(values)
    k = (len(s) - 1) * p / 100
    lo, hi = math.floor(k), math.ceil(k)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


def title_terms(entries: list[dict], top: list[dict], limit: int = 12) -> list[dict]:
    """Terms whose share of top-performer titles most exceeds their overall share."""
    def tokens(e: dict) -> set[str]:
        return {w for w in re.findall(r"[^\W_][\w.+'-]*", (e.get("title") or "").lower())
                if w not in STOPWORDS and len(w) > 1}

    if len(top) < 5:
        return []
    all_df, top_df = Counter(), Counter()
    for e in entries:
        all_df.update(tokens(e))
    for e in top:
        top_df.update(tokens(e))
    rows = []
    for term, n_top in top_df.items():
        if n_top < 3:
            continue
        lift = (n_top / len(top)) / (all_df[term] / len(entries))
        if lift > 1.2:
            rows.append({"term": term, "in_top": n_top, "in_all": all_df[term],
                         "lift": round(lift, 2)})
    rows.sort(key=lambda r: (-r["lift"], -r["in_top"], r["term"]))
    return rows[:limit]


def tab_stats(entries: list[dict], now: float, top_n: int = 10) -> dict:
    """Summary of one tab's flat entries. `now` is the epoch the cadence is anchored to."""
    # Scheduled streams are listed before they air, with zero views; they are not uploads yet.
    entries = [e for e in entries if e and e.get("live_status") != "is_upcoming"]
    viewed = [e for e in entries if e.get("view_count") is not None]
    views = [e["view_count"] for e in viewed]
    durations = [e["duration"] for e in entries if e.get("duration")]
    out: dict = {"count": len(entries), "with_views": len(views)}
    if not views:
        return out
    median = statistics.median(views)
    out.update(
        total_views=sum(views),
        median_views=median,
        mean_views=round(statistics.mean(views)),
        p90_views=round(percentile(views, 90)),
        max_views=max(views),
        median_duration_s=statistics.median(durations) if durations else None,
    )

    # Cadence needs dates on (nearly) every upload: Shorts have none unless --deep
    # dated a few, and counting only those would understate the windows.
    # Uploads are counted whether or not a view count is listed (recent live
    # streams often have none yet); the median uses those that have one.
    dated = [e for e in entries if e.get("timestamp")]
    if len(dated) >= 0.9 * len(entries):
        stamps = [e["timestamp"] for e in dated]
        out["first_upload"] = _date(min(stamps))
        out["last_upload"] = _date(max(stamps))
        out["cadence"] = {}
        for days in WINDOWS:
            win = [e for e in dated if 0 <= now - e["timestamp"] <= days * 86400]
            seen = [e["view_count"] for e in win if e.get("view_count") is not None]
            out["cadence"][str(days)] = {
                "uploads": len(win),
                "per_week": round(len(win) / days * 7, 1),
                "median_views": statistics.median(seen) if seen else None,
            }

    ranked = sorted(viewed, key=lambda e: -e["view_count"])
    out["top"] = [
        {"id": e.get("id"), "title": e.get("title"), "views": e["view_count"],
         "x_median": round(e["view_count"] / median, 1) if median else None,
         "date": _date(e["timestamp"]) if e.get("timestamp") else None}
        for e in ranked[:top_n]
    ]
    out["top_title_terms"] = title_terms(viewed, ranked[:max(len(ranked) // 10, 1)])

    deep = [e for e in viewed if e.get("deep") and e["view_count"] and e.get("like_count") is not None]
    if deep:
        like = [e["like_count"] / e["view_count"] * 100 for e in deep]
        comment = [(e.get("comment_count") or 0) / e["view_count"] * 100 for e in deep]
        out["engagement"] = {
            "sample": len(deep),
            "median_like_rate_pct": round(statistics.median(like), 2),
            "median_comment_rate_pct": round(statistics.median(comment), 2),
            "median_engagement_rate_pct": round(
                statistics.median([a + b for a, b in zip(like, comment)]), 2),
        }
    return out


def channel_stats(listings: dict[str, dict], now: float, top_n: int = 10) -> dict:
    """Stats for one channel from its {tab: flat listing} mapping."""
    meta: dict = {}
    for listing in listings.values():
        for key in ("channel", "channel_id", "channel_url", "uploader_id",
                    "channel_follower_count", "description"):
            if meta.get(key) is None and listing.get(key) is not None:
                meta[key] = listing[key]
    tabs = {tab: tab_stats(listing.get("entries") or [], now, top_n)
            for tab, listing in listings.items()}
    return {
        "channel": meta.get("channel"),
        "handle": meta.get("uploader_id"),
        "channel_id": meta.get("channel_id"),
        "url": meta.get("channel_url"),
        "subscribers": meta.get("channel_follower_count"),
        "description": meta.get("description"),
        "as_of": _date(now),
        "uploads": sum(t["count"] for t in tabs.values()),
        "total_views": sum(t.get("total_views", 0) for t in tabs.values()),
        "tabs": tabs,
    }


def _date(ts: float) -> str:
    return _dt.datetime.fromtimestamp(ts, _dt.timezone.utc).strftime("%Y-%m-%d")


# ── rendering ────────────────────────────────────────────────────────
def _n(v) -> str:
    return "—" if v is None else f"{v:,.0f}"


def _table(header: list[str], rows: list[list[str]]) -> list[str]:
    lines = ["| " + " | ".join(header) + " |", "|" + "|".join(" --- " for _ in header) + "|"]
    lines += ["| " + " | ".join(r) + " |" for r in rows]
    return lines


def render_report(stats: dict) -> str:
    name = stats["channel"] or "(unknown channel)"
    handle = f" ({stats['handle']})" if stats.get("handle") else ""
    lines = [f"# {name}{handle}", ""]
    lines.append(f"{_n(stats['subscribers'])} subscribers · {_n(stats['uploads'])} uploads · "
                 f"{_n(stats['total_views'])} views across listed uploads · as of {stats['as_of']}")
    if stats.get("description"):
        desc = " ".join(stats["description"].split())
        lines += ["", desc[:300] + ("…" if len(desc) > 300 else "")]

    tabs = {t: s for t, s in stats["tabs"].items() if s.get("with_views")}
    lines += ["", "## Summary", ""]
    lines += _table(
        ["tab", "uploads", "total views", "median", "mean", "p90", "max", "median length"],
        [[t, _n(s["count"]), _n(s["total_views"]), _n(s["median_views"]), _n(s["mean_views"]),
          _n(s["p90_views"]), _n(s["max_views"]),
          f"{s['median_duration_s'] / 60:.1f} min" if s.get("median_duration_s") else "—"]
         for t, s in tabs.items()])

    partial = [f"{t} ({s['with_views']:,} of {s['count']:,})" for t, s in tabs.items()
               if s["with_views"] < 0.9 * s["count"]]
    if partial:
        lines += ["", "View statistics cover only the uploads whose view count YouTube lists: "
                      + ", ".join(partial) + "."]

    cadenced = {t: s for t, s in tabs.items() if s.get("cadence")}
    if cadenced:
        lines += ["", "## Cadence", "", "Uploads (per week) · median views, by upload age.", ""]
        lines += _table(
            ["tab"] + [f"last {d}d" for d in WINDOWS],
            [[t] + [f"{c['uploads']:,} ({c['per_week']}/wk) · {_n(c['median_views'])}"
                    for c in (s["cadence"][str(d)] for d in WINDOWS)]
             for t, s in cadenced.items()])

    for t, s in tabs.items():
        lines += ["", f"## Top {t}", ""]
        lines += _table(
            ["views", "× median", "date", "title"],
            [[_n(r["views"]), f"{r['x_median']}×" if r["x_median"] is not None else "—",
              r["date"] or "—", (r["title"] or "").replace("|", "/")] for r in s["top"]])
        if s.get("top_title_terms"):
            terms = ", ".join(f"{r['term']} ({r['lift']}×)" for r in s["top_title_terms"])
            lines += ["", f"Title terms over-represented in the top 10%: {terms}"]
        if s.get("engagement"):
            g = s["engagement"]
            lines += ["", f"Engagement, {g['sample']} newest (exact counts): "
                          f"like rate {g['median_like_rate_pct']}% · "
                          f"comment rate {g['median_comment_rate_pct']}% · "
                          f"combined {g['median_engagement_rate_pct']}% (medians)"]

    lines += ["", "Views are YouTube's rounded listing figures; dates older than a few weeks "
                  "are approximate, and Shorts carry no date or duration."]
    return "\n".join(lines) + "\n"


def render_comparison(all_stats: list[dict]) -> str:
    def cell(s: dict, tab: str, key: str) -> str:
        return _n(s["tabs"].get(tab, {}).get(key))

    rows = [[s["channel"] or "?", _n(s["subscribers"]), _n(s["uploads"]), _n(s["total_views"]),
             cell(s, "videos", "median_views"),
             str((s["tabs"].get("videos", {}).get("cadence") or {}).get("30", {}).get("uploads", "—")),
             cell(s, "shorts", "median_views")] for s in all_stats]
    return "\n".join(["# Comparison", ""] + _table(
        ["channel", "subscribers", "uploads", "total views", "median video views",
         "videos last 30d", "median short views"], rows)) + "\n"


# ── persistence ──────────────────────────────────────────────────────
CSV_FIELDS = ("tab", "id", "url", "title", "view_count", "x_median", "duration",
              "date", "like_count", "comment_count")


PDF_CSS = """
@page { size: A4 landscape; margin: 14mm;
        @bottom-right { content: counter(page) " / " counter(pages); font-size: 8pt; color: #777; } }
body { font-family: "DejaVu Sans", "Liberation Sans", Arial, sans-serif; font-size: 9.5pt;
       line-height: 1.45; color: #1c1c1c; }
h1 { font-size: 19pt; margin: 0 0 4pt; }
h2 { font-size: 13pt; margin: 16pt 0 6pt; padding-bottom: 3pt; border-bottom: 1px solid #bbb;
     break-after: avoid; }
table { border-collapse: collapse; width: 100%; margin: 6pt 0 10pt; font-size: 8.5pt; }
th, td { border: 0.6px solid #c4c4c4; padding: 3pt 6pt; text-align: left; vertical-align: top; }
th { background: #eeeeea; white-space: nowrap; }
tr { break-inside: avoid; }
"""


def write_pdf(report: str, dest: Path) -> bool:
    """Render a Markdown report to PDF. Returns False (with a warning) if the PDF libraries are missing."""
    try:
        import markdown
        from weasyprint import CSS, HTML
    except (ImportError, OSError) as e:  # OSError: WeasyPrint's native libraries (pango) are absent
        LOG.warning("PDF skipped: %s (install markdown and weasyprint, see requirements.txt)", e)
        return False
    for noisy in ("weasyprint", "weasyprint.progress", "fontTools"):
        logging.getLogger(noisy).setLevel(logging.ERROR)
    body = markdown.markdown(report, extensions=["tables", "sane_lists"])
    HTML(string=f"<!doctype html><meta charset='utf-8'><body>{body}</body>").write_pdf(
        dest, stylesheets=[CSS(string=PDF_CSS)])
    return True


def write_outputs(dest: Path, listings: dict[str, dict], stats: dict, report: str,
                  save_raw: bool, make_pdf: bool = True) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    if save_raw:
        for tab, listing in listings.items():
            (dest / f"{tab}.json").write_text(json.dumps(listing), encoding="utf-8")
    (dest / "stats.json").write_text(json.dumps(stats, indent=2, ensure_ascii=False) + "\n",
                                     encoding="utf-8")
    (dest / "report.md").write_text(report, encoding="utf-8")
    if make_pdf:
        write_pdf(report, dest / "report.pdf")
    with (dest / "videos.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=CSV_FIELDS)
        w.writeheader()
        for tab, listing in listings.items():
            median = stats["tabs"][tab].get("median_views")
            for e in listing.get("entries") or []:
                if not e:
                    continue
                views = e.get("view_count")
                w.writerow({
                    "tab": tab, "id": e.get("id"), "url": e.get("url"), "title": e.get("title"),
                    "view_count": views,
                    "x_median": round(views / median, 2) if views is not None and median else None,
                    "duration": e.get("duration"),
                    "date": _date(e["timestamp"]) if e.get("timestamp") else None,
                    "like_count": e.get("like_count"), "comment_count": e.get("comment_count"),
                })


def load_dir(src: Path) -> tuple[dict[str, dict], float]:
    """Saved {tab: listing} from a directory, plus the newest listing's mtime."""
    listings, mtime = {}, 0.0
    for tab in TABS:
        f = src / f"{tab}.json"
        if f.is_file():
            listings[tab] = json.loads(f.read_text(encoding="utf-8"))
            mtime = max(mtime, f.stat().st_mtime)
    if not listings:
        raise UsageError(f"no {'/'.join(t + '.json' for t in TABS)} in {src}")
    return listings, mtime


# ── cli ──────────────────────────────────────────────────────────────
def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog=TOOL, description="Public stats for YouTube channels.")
    p.add_argument("channels", nargs="*", metavar="CHANNEL",
                   help="channel URL, @handle or UC… id")
    p.add_argument("--tabs", default=",".join(TABS),
                   help="comma-separated tabs (default: %(default)s)")
    p.add_argument("-n", "--max-videos", type=int, default=None,
                   help="only the newest N uploads per tab")
    p.add_argument("--top", type=int, default=10, help="rows per top-videos table (default 10)")
    p.add_argument("--deep", type=int, default=0,
                   help="full metadata for the N newest uploads per tab")
    p.add_argument("-o", "--output", type=Path, default=None,
                   help="output root (default: var/out/%s/<run-id>)" % TOOL)
    p.add_argument("--from-dir", type=Path, default=None,
                   help="analyse saved <tab>.json listings instead of fetching")
    p.add_argument("--json", action="store_true", help="print stats as JSON")
    p.add_argument("--no-save", action="store_true", help="write no files")
    p.add_argument("--no-pdf", action="store_true", help="do not render report.pdf")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    ns = parse_args(argv)
    level = os.environ.get("ST_LOG_LEVEL", "info").upper()
    # Libraries stay at WARNING so their progress chatter never reaches the terminal.
    logging.basicConfig(level=logging.WARNING, format=f"%(levelname)s {TOOL}: %(message)s",
                        stream=sys.stderr)
    LOG.setLevel({"WARN": "WARNING"}.get(level, level))
    try:
        tabs = [t.strip() for t in ns.tabs.split(",") if t.strip()]
        bad = [t for t in tabs if t not in TABS]
        if bad or not tabs:
            raise UsageError(f"--tabs takes any of {', '.join(TABS)} (got: {ns.tabs})")
        if bool(ns.channels) == bool(ns.from_dir):
            raise UsageError("give one or more CHANNELs, or --from-dir DIR")
        targets = [normalize_channel(c) for c in ns.channels]
        if ns.from_dir:
            loaded, mtime = load_dir(ns.from_dir)
        else:
            _yt_dlp()
    except UsageError as e:
        LOG.error("%s", e)
        return 2
    except DependencyUnavailable as e:
        LOG.error("%s", e)
        return 3

    out_root = ns.output or VAR / "out" / TOOL / RUN_ID
    all_stats: list[dict] = []
    reports: list[str] = []
    failed = 0

    if ns.from_dir:
        stats = channel_stats(loaded, mtime, ns.top)
        report = render_report(stats)
        if not ns.no_save:
            dest = ns.output or ns.from_dir
            write_outputs(dest, loaded, stats, report, save_raw=False, make_pdf=not ns.no_pdf)
            LOG.info("wrote %s", dest)
        all_stats.append(stats)
        reports.append(report)

    for base_url, slug in targets:
        listings: dict[str, dict] = {}
        try:
            for tab in tabs:
                LOG.info("%s: listing %s…", slug, tab)
                listing = fetch_tab(base_url, tab, ns.max_videos)
                if listing is None:
                    continue
                if ns.deep:
                    LOG.info("%s: full metadata for %d newest %s…", slug, ns.deep, tab)
                    deepen(listing, ns.deep)
                listings[tab] = listing
                LOG.info("%s: %d %s", slug, len(listing.get("entries") or []), tab)
        except Exception as e:  # yt-dlp raises many types; one bad channel must not sink the run
            LOG.error("%s: %s", slug, str(e).removeprefix("ERROR: "))
            failed += 1
            continue
        if not listings:
            LOG.error("%s: no uploads found on %s", slug, ", ".join(tabs))
            failed += 1
            continue
        now = _dt.datetime.now(_dt.timezone.utc).timestamp()
        stats = channel_stats(listings, now, ns.top)
        report = render_report(stats)
        if not ns.no_save:
            write_outputs(out_root / slug, listings, stats, report, save_raw=True, make_pdf=not ns.no_pdf)
            LOG.info("wrote %s", out_root / slug)
        all_stats.append(stats)
        reports.append(report)

    if ns.json:
        print(json.dumps(all_stats[0] if len(all_stats) == 1 and len(targets) <= 1 else all_stats,
                         indent=2, ensure_ascii=False))
    else:
        if len(all_stats) > 1:
            reports.append(render_comparison(all_stats))
            if not ns.no_save and not ns.no_pdf and not ns.from_dir:
                write_pdf("\n\n".join(reports), out_root / "comparison.pdf")
        print("\n".join(reports), end="")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
