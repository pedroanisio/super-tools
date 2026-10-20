#!/usr/bin/env python3
"""Self-test for yt-channel-stats — run: python3 test_yt_channel_stats.py

Fully offline: exercises channel-reference parsing, the statistics, the report
renderers and a --from-dir pass through main() on synthetic listings. No network.
"""
from __future__ import annotations

import contextlib
import csv
import io
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))

import main as M  # noqa: E402

OK: list[tuple[str, bool]] = []


def check(name: str, cond: object) -> None:
    OK.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name)


def raises(fn) -> bool:
    try:
        fn()
        return False
    except M.UsageError:
        return True


# Exit statuses must remain testable without yt-dlp or network access.
for argv in (["@x", "--unknown"], ["--top"], ["@x", "--top", "bad"], []):
    with contextlib.redirect_stderr(io.StringIO()), \
            patch.object(M, "_yt_dlp") as ydl, \
            patch.object(M, "fetch_tab") as fetch, \
            patch.object(M, "write_outputs") as write:
        try:
            code = M.main(argv)
        except SystemExit as exc:
            code = exc.code
        check(f"usage {argv!r}: exits 2 without fetching/writing",
              code == 2 and not ydl.called and not fetch.called and not write.called)
with patch.dict(sys.modules, {"yt_dlp": None}), \
        patch.object(M, "fetch_tab") as fetch, \
        patch.object(M, "write_outputs") as write, \
        contextlib.redirect_stderr(io.StringIO()):
    check("missing yt-dlp exits 3 without fetching/writing",
          M.main(["@x"]) == 3 and not fetch.called and not write.called)

# ── normalize_channel ────────────────────────────────────────────────
UC = "UC" + "a" * 22
for ref, want in (
    ("@Some.Handle", ("https://www.youtube.com/@Some.Handle", "Some.Handle")),
    (UC, (f"https://www.youtube.com/channel/{UC}", UC)),
    ("https://www.youtube.com/@x/", ("https://www.youtube.com/@x", "x")),
    ("https://www.youtube.com/@x/videos?view=0", ("https://www.youtube.com/@x", "x")),
    ("youtube.com/channel/" + UC + "/shorts", (f"https://www.youtube.com/channel/{UC}", UC)),
    ("https://m.youtube.com/c/Name/streams", ("https://www.youtube.com/c/Name", "Name")),
):
    check(f"normalize_channel: {ref}", M.normalize_channel(ref) == want)

for bad in ("https://www.youtube.com/watch?v=abc", "https://vimeo.com/@x", "plain words", "@"):
    check(f"normalize_channel rejects: {bad}", raises(lambda b=bad: M.normalize_channel(b)))

# ── percentile ───────────────────────────────────────────────────────
check("percentile single value", M.percentile([7], 90) == 7)
check("percentile median", M.percentile([1, 2, 3, 4], 50) == 2.5)
check("percentile interpolates", abs(M.percentile([0, 10], 90) - 9) < 1e-9)

# ── tab_stats ────────────────────────────────────────────────────────
NOW = 1_800_000_000.0
DAY = 86400


def entry(i: int, views, age_days=None, title="plain upload", **extra) -> dict:
    e = {"id": f"v{i}", "title": title, "view_count": views, "duration": 600,
         "url": f"https://www.youtube.com/watch?v=v{i}"}
    if age_days is not None:
        e["timestamp"] = NOW - age_days * DAY
    e.update(extra)
    return e


entries = [entry(i, 100, age_days=10 + i) for i in range(18)]          # days 10..27
entries.append(entry(18, 100, age_days=200))
entries.append(entry(19, None, age_days=1))                            # no view count
entries.append(entry(20, 5000, age_days=400, title="FULL COURSE deep dive"))
entries.append(None)                                                   # yt-dlp can emit holes

s = M.tab_stats(entries, NOW, top_n=3)
check("tab_stats counts entries, skipping holes", s["count"] == 21 and s["with_views"] == 20)
check("tab_stats total/median/max", (s["total_views"], s["median_views"], s["max_views"]) == (6900, 100, 5000))
check("tab_stats cadence 30d counts uploads without a view count", s["cadence"]["30"]["uploads"] == 19 and s["cadence"]["30"]["median_views"] == 100)
check("tab_stats cadence 365d excludes older", s["cadence"]["365"]["uploads"] == 20)
check("tab_stats top is ranked with outlier score",
      s["top"][0]["id"] == "v20" and s["top"][0]["x_median"] == 50.0 and len(s["top"]) == 3)
check("tab_stats date range", s["first_upload"] < s["last_upload"])
check("tab_stats no engagement without deep data", "engagement" not in s)

check("tab_stats empty tab", M.tab_stats([], NOW) == {"count": 0, "with_views": 0})
undated = M.tab_stats([entry(i, 10 * (i + 1)) for i in range(4)], NOW)
check("tab_stats undated entries (shorts) have no cadence",
      "cadence" not in undated and undated["median_views"] == 25)

partly = [entry(i, 10, age_days=i) for i in range(3)] + [entry(9 + i, 10) for i in range(7)]
check("tab_stats skips cadence when only a few entries are dated",
      "cadence" not in M.tab_stats(partly, NOW))

deep = [entry(i, 1000, age_days=i, deep=True, like_count=50, comment_count=10) for i in range(3)]
g = M.tab_stats(deep, NOW)["engagement"]
check("tab_stats engagement from deep entries",
      (g["sample"], g["median_like_rate_pct"], g["median_comment_rate_pct"],
       g["median_engagement_rate_pct"]) == (3, 5.0, 1.0, 6.0))

sched = [entry(1, 500, age_days=1), entry(2, 0, age_days=0, live_status="is_upcoming")]
check("tab_stats ignores scheduled streams", M.tab_stats(sched, NOW)["count"] == 1 and M.tab_stats(sched, NOW)["median_views"] == 500)

accented = [entry(i, 10, title="notícias do dia") for i in range(45)] + \
    [entry(100 + i, 9000, title="Eleição: falência e traição") for i in range(5)]
at = {r["term"] for r in M.title_terms(accented, accented[45:])}
check("title_terms keeps accented words whole", {"eleição", "falência", "traição"} <= at)

# ── title_terms ──────────────────────────────────────────────────────
pool = [entry(i, 10, title="the daily update") for i in range(45)]
hits = [entry(100 + i, 9000, title="How to build a FULL course") for i in range(5)]
terms = {r["term"]: r for r in M.title_terms(pool + hits, hits)}
check("title_terms finds over-represented terms", terms["course"]["lift"] == 10.0)
check("title_terms drops stopwords and common terms", "to" not in terms and "daily" not in terms)
check("title_terms needs a minimum sample", M.title_terms(pool, pool[:2]) == [])

# ── channel_stats + renderers ────────────────────────────────────────
listings = {
    "videos": {"channel": "Test Channel", "channel_id": UC, "uploader_id": "@test",
               "channel_follower_count": 12345, "description": "about | pipes",
               "entries": entries},
    "shorts": {"entries": [entry(i, 10 * (i + 1), title="a|b") for i in range(4)]},
}
cs = M.channel_stats(listings, NOW, top_n=3)
check("channel_stats merges channel metadata",
      (cs["channel"], cs["handle"], cs["subscribers"]) == ("Test Channel", "@test", 12345))
check("channel_stats totals across tabs", cs["uploads"] == 25 and cs["total_views"] == 7000)

report = M.render_report(cs)
check("render_report has sections",
      all(h in report for h in ("# Test Channel (@test)", "## Summary", "## Cadence",
                                "## Top videos", "## Top shorts")))
check("render_report escapes pipes in titles", "a/b" in report and "a|b" not in report)
check("render_comparison lists each channel",
      M.render_comparison([cs, cs]).count("Test Channel") == 2)

# ── main(): usage errors + --from-dir round trip (no network) ────────
with tempfile.TemporaryDirectory() as _td, contextlib.redirect_stderr(io.StringIO()):
    tmp = Path(_td)
    check("main without channel or --from-dir exits 2", M.main([]) == 2)
    check("main rejects unknown tab", M.main(["@x", "--tabs", "community"]) == 2)
    check("main rejects bad channel", M.main(["not a channel"]) == 2)
    check("main --from-dir empty dir exits 2", M.main(["--from-dir", str(tmp)]) == 2)

    src = tmp / "chan"
    src.mkdir()
    for tab, listing in listings.items():
        (src / f"{tab}.json").write_text(json.dumps(listing), encoding="utf-8")
        os.utime(src / f"{tab}.json", (NOW, NOW))

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = M.main(["--from-dir", str(src), "--json", "--no-save"])
    got = json.loads(buf.getvalue())
    check("main --from-dir --json exits 0 with stats", rc == 0 and got["uploads"] == 25)
    check("main --from-dir anchors cadence to the listing's mtime",
          got["tabs"]["videos"]["cadence"]["30"]["uploads"] == 19)
    check("main --no-save writes nothing", not (src / "stats.json").exists())

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = M.main(["--from-dir", str(src), "-o", str(tmp / "out")])
    check("main --from-dir prints the report", rc == 0 and "## Summary" in buf.getvalue())
    out = tmp / "out"
    try:
        import weasyprint  # noqa: F401
        check("main writes report.pdf", (out / "report.pdf").read_bytes()[:5] == b"%PDF-")
    except (ImportError, OSError):
        check("main skips the PDF cleanly when weasyprint is missing", not (out / "report.pdf").exists())
    check("main writes stats.json, report.md, videos.csv",
          all((out / f).is_file() for f in ("stats.json", "report.md", "videos.csv")))
    rows = list(csv.DictReader((out / "videos.csv").open(encoding="utf-8")))
    check("videos.csv has one row per entry with outlier score",
          len(rows) == 25 and rows[20]["x_median"] == "50.0")


n_fail = sum(1 for _, c in OK if not c)
print(f"\n{len(OK) - n_fail}/{len(OK)} passed")
sys.exit(1 if n_fail else 0)
