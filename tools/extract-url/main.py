#!/usr/bin/env python3
"""
extract-url — Extract a URL's readable article text as provenance-stamped plain text.

Sibling to `snapshot` (a picture of a page) and `page-archive` (the full offline
DOM + assets); this captures the *readable content* — the article body as text,
with the boilerplate (nav, ads, chrome) stripped.

Strategy (first source that yields text wins), so it gets through where a plain
fetch fails:
  1. MSN articles -> the assets.msn.com content API (the page itself is a
     consent-walled JS SPA, but the API returns clean article JSON).
  2. Generic fetch: requests + a rotating real-browser User-Agent, then
     trafilatura main-content extraction.
  3. Headless-Chrome render (Playwright: system Chrome, else bundled Chromium)
     for JS-heavy / bot-walled pages, then trafilatura.
Within 2 and 3, a trafilatura result under MIN_CHARS falls back to all visible
text (BeautifulSoup).

Promotional/affiliate blocks in an MSN article body are wrapped in [AD]...[/AD],
and every output leads with a PROVENANCE header recording where and how the text
was obtained (source URL, method, HTTP status, fallbacks tried, SHA-256, ...).
"""

from __future__ import annotations

# MANPAGE >>>
# NAME
#     extract-url — extract a URL's readable article text as provenance-stamped plain text
# NEEDS
#     binary: python3; requirements.txt; Chromium for rendered pages; credential: none; service: target website.
# SYNOPSIS
#     extract-url URL [-o PATH] [--no-render] [--no-header] [--stdout]
# DESCRIPTION
#     Fetches URL and extracts its main readable content (article body) as plain
#     text, stripping nav/ads/boilerplate via trafilatura. Tries several sources
#     in order so it succeeds where a plain GET is blocked: the MSN content API
#     for msn.com article URLs (/ar-<id>); a requests fetch with a rotating
#     real-browser User-Agent (up to 3 attempts); and a headless-Chrome render
#     (Playwright: system Chrome, else its bundled Chromium) for JS-heavy or
#     bot-walled pages. When trafilatura yields under 200 characters, all
#     visible text is used; a source still under 200 characters fails over to
#     the next. Affiliate/sponsored blocks of an MSN article body are wrapped in
#     [AD]...[/AD]. Output leads with a PROVENANCE header (source URL, method
#     that succeeded, HTTP status, fallback chain, char count, SHA-256). The result is written
#     run-stamped under var/out/extract-url/<run-id>/ and the path is printed on
#     stdout; --stdout prints the text itself instead.
# OPTIONS
#     -o, --output PATH   write the .txt here instead of the run-stamped default
#     --no-render         skip the headless-Chrome fallback (HTTP sources only)
#     --no-header         omit the PROVENANCE header (body text only)
#     --stdout            write the extracted text to stdout (not a file)
#     -h, --help          show this manpage
# ENVIRONMENT
#     ST_ROOT, ST_VAR, ST_RUN_ID — exported by the launcher; ST_VAR and ST_RUN_ID
#     set the default output directory. ST_LOG_LEVEL (debug|info|warn|error,
#     default info) sets the stderr log level; the launcher does not set it.
# EXIT STATUS
#     0    extracted
#     1    a dependency from requirements.txt is missing, or an unexpected
#          error (e.g. the output file cannot be written)
#     2    usage error (bad option, missing argument, invalid value)
#     3    nothing could be extracted
#     130  interrupted
# KEYWORDS
#     extract article text readable content scrape url web fetch trafilatura
#     readability boilerplate news msn paywall bot-wall provenance plaintext
# SEE ALSO
#     page-archive - snapshot - st-man
# MANPAGE <<<

import argparse
import hashlib
import logging
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

# Third-party dependencies (requirements.txt). A missing one is reported by
# main() after argument parsing, so a usage error still exits 2 without them.
try:
    import requests
    import trafilatura
    from bs4 import BeautifulSoup
    import lxml  # noqa: F401  (the parser BeautifulSoup is given below)
except ImportError as _exc:
    _MISSING_DEPENDENCY: ImportError | None = _exc
else:
    _MISSING_DEPENDENCY = None

# Ephemeral output lives under var/ (git-ignored); ST_VAR/ST_RUN_ID are set by the
# launcher (with fallbacks here for direct `python3 main.py` runs). Each run is
# stamped — var/out/extract-url/<run-id>/ — so runs never collide and a bare run
# never litters the working directory. See the repo README.
VAR = Path(os.environ.get("ST_VAR") or Path(__file__).resolve().parents[2] / "var")
RUN_ID = os.environ.get("ST_RUN_ID") or (
    datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + os.urandom(3).hex()
)
os.environ["ST_RUN_ID"] = RUN_ID  # share the id with any child processes
_DEFAULT_OUTDIR = VAR / "out" / "extract-url" / RUN_ID

# Diagnostics -> stderr, level from ST_LOG_LEVEL (debug|info|warn|error); the
# produced path/text is the tool's data and goes to stdout. See README "Logging".
logging.basicConfig(
    level=os.environ.get("ST_LOG_LEVEL", "info").upper(),
    format="%(levelname)s extract-url: %(message)s",
    stream=sys.stderr,
)
log = logging.getLogger("extract-url")


# --------------------------------------------------------------------------- #
# User agents
# --------------------------------------------------------------------------- #
try:
    from fake_useragent import UserAgent
    _UA_POOL = UserAgent(os="Linux", browsers="Chrome", platforms="desktop")
except Exception:  # offline / data unavailable -> fixed fallback
    _UA_POOL = None

_UA_FALLBACK = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


def random_ua() -> str:
    """A realistic, rotating Chrome/Linux UA from fake-useragent (or fallback)."""
    if _UA_POOL is not None:
        try:
            return _UA_POOL.random
        except Exception:
            pass
    return _UA_FALLBACK


def browser_headers(referer: str | None = None) -> dict:
    """Full set of headers a real Chrome sends, with a rotating UA."""
    h = {
        "User-Agent": random_ua(),
        "Accept": ("text/html,application/xhtml+xml,application/xml;q=0.9,"
                   "image/avif,image/webp,*/*;q=0.8"),
        "Accept-Language": "pt-BR,pt;q=0.9,en;q=0.8",
        "Upgrade-Insecure-Requests": "1",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Sec-Fetch-User": "?1",
        "Sec-Ch-Ua": '"Chromium";v="126", "Not.A/Brand";v="24"',
        "Sec-Ch-Ua-Mobile": "?0",
        "Sec-Ch-Ua-Platform": '"Linux"',
    }
    if referer:
        h["Referer"] = referer
        h["Sec-Fetch-Site"] = "same-site"
    return h


HEADERS = browser_headers()  # API calls (MSN) — a plain header set is enough
MIN_CHARS = 200  # below this, treat extraction as a failure and escalate

# Blocks containing these are affiliate/sponsored placements -> wrapped in [AD].
AFFILIATE_RE = re.compile(
    r"ow5a\.net|prf\.hn|\.sjv\.io|\.pxf\.io|skimresources|redirectingat|viglink|"
    r"awin1\.com|anrdoezrs|dpbolvw|kqzyfj|jdoqocy|tkqlhce|shareasale|partnerize|"
    r"ojrq\.net|go2cloud|amzn\.to|"
    r"[?&](?:sharedid|subid\d?|irclickid|ranmid|raneaid|clickref|affid)=|"
    r"param\d=aff",
    re.I,
)
AD_TAG, AD_END = "[AD]", "[/AD]"


# --------------------------------------------------------------------------- #
# HTML -> text helpers
# --------------------------------------------------------------------------- #
def _is_ad_block(el) -> bool:
    """True if a body block is a product/affiliate placement rather than prose."""
    cls = " ".join(el.get("class", []) or []).lower()
    if any(k in cls for k in ("product", "advert", "sponsor", "promo")):
        return True
    for a in el.find_all("a", href=True):
        if AFFILIATE_RE.search(a["href"]):
            return True
    return False


def body_to_text(body_html: str) -> str:
    """Render MSN body HTML to text, wrapping ad/affiliate blocks in [AD]...[/AD]."""
    soup = BeautifulSoup(body_html, "lxml")
    root = soup.body or soup
    out: list[str] = []
    for child in root.children:
        if getattr(child, "name", None) is None:  # bare text node
            txt = str(child).strip()
            if txt:
                out.append(txt)
            continue
        text = child.get_text(separator="\n\n", strip=True)
        if not text:
            continue
        if _is_ad_block(child):
            out.append(f"{AD_TAG}\n{text}\n{AD_END}")
        else:
            out.append(text)
    return "\n\n".join(out)


def html_to_text(html: str, url: str | None = None) -> str:
    """Main-content text via trafilatura, falling back to all visible text."""
    text = trafilatura.extract(
        html,
        url=url,
        include_comments=False,
        include_tables=True,
        favor_recall=True,
    )
    if text and len(text.strip()) >= MIN_CHARS:
        return text.strip()

    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    return soup.get_text(separator="\n", strip=True)


# --------------------------------------------------------------------------- #
# Sources — each returns (text, meta); meta carries provenance fields.
# --------------------------------------------------------------------------- #
def from_msn(url: str) -> tuple[str | None, dict]:
    """MSN gates article bodies behind a consent SPA; use its content API."""
    meta = {"method": "msn-content-api"}
    m = re.search(r"/ar-([A-Za-z0-9]+)", url)
    if not m:
        return None, meta
    article_id = m.group(1)
    locale = "en-us"
    lm = re.search(r"/([a-z]{2}-[a-z]{2})/", url)
    if lm:
        locale = lm.group(1)
    api = f"https://assets.msn.com/content/view/v2/Detail/{locale}/{article_id}"
    meta["api"] = api
    try:
        resp = requests.get(api, headers=HEADERS, timeout=30)
        meta["http_status"] = resp.status_code
        data = resp.json()
    except (requests.RequestException, ValueError):
        return None, meta

    meta["title"] = data.get("title")
    meta["authors"] = ", ".join(
        a.get("name", "") for a in data.get("authors", []) if a.get("name")
    ) or None
    meta["original_source"] = data.get("sourceHref")
    meta["provider"] = (data.get("provider") or {}).get("name")
    meta["published"] = data.get("publishedDateTime")

    parts: list[str] = []
    if meta["title"]:
        parts.append(meta["title"])
    if meta["authors"]:
        parts.append(f"By {meta['authors']}")
    if meta["original_source"]:
        parts.append(f"Source: {meta['original_source']}")
    body = data.get("body")
    if body:
        parts.append(body_to_text(body))
    text = "\n\n".join(p for p in parts if p).strip()
    return (text or None), meta


def from_requests(url: str, attempts: int = 3) -> tuple[str | None, dict]:
    """Fetch with a rotating UA + browser headers; retry with fresh UAs on block."""
    meta = {"method": "requests+trafilatura"}
    parsed = urlparse(url)
    referer = f"{parsed.scheme}://{parsed.netloc}/"
    sess = requests.Session()
    last = None
    for _ in range(attempts):
        try:
            resp = sess.get(url, headers=browser_headers(referer), timeout=30)
            meta["http_status"] = resp.status_code
            meta["final_url"] = resp.url
            resp.raise_for_status()
        except requests.RequestException as exc:
            last = exc
            continue  # rotate UA and try again
        resp.encoding = resp.apparent_encoding or resp.encoding
        if "Access Denied" in resp.text[:600] or "errors.edgesuite.net" in resp.text[:600]:
            last = "bot wall (Access Denied)"
            continue
        text = html_to_text(resp.text, url)
        if text and len(text) >= MIN_CHARS:
            return text, meta
        return None, meta
    meta["error"] = str(last)
    log.info("requests failed after %d tries: %s", attempts, last)
    return None, meta


def from_chrome(url: str) -> tuple[str | None, dict]:
    """Render JS-heavy / bot-walled pages with headless Chrome (Playwright).

    Playwright over a raw `chrome --dump-dom`: its waits are bounded, so a page
    that never goes idle (e.g. a looping bot-challenge) can't hang the render —
    we cap navigation + networkidle, then read whatever DOM exists and move on.
    """
    meta = {"method": "headless-chrome-render"}
    try:
        from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout
    except ImportError:
        log.info("playwright not installed; skipping render "
                 "(pip install -r requirements.txt)")
        meta["error"] = "playwright not installed"
        return None, meta

    ua = random_ua()
    meta["user_agent"] = ua
    html = None
    try:
        with sync_playwright() as p:
            # channel="chrome" reuses the system Google Chrome (no Chromium
            # download); fall back to bundled Chromium if that channel is absent.
            try:
                browser = p.chromium.launch(
                    channel="chrome", headless=True,
                    args=["--no-sandbox", "--disable-blink-features=AutomationControlled"],
                )
            except Exception:
                browser = p.chromium.launch(
                    headless=True,
                    args=["--no-sandbox", "--disable-blink-features=AutomationControlled"],
                )
            try:
                ctx = browser.new_context(
                    user_agent=ua, locale="pt-BR",
                    viewport={"width": 1366, "height": 2200},
                )
                page = ctx.new_page()
                page.goto(url, wait_until="domcontentloaded", timeout=30_000)
                try:  # bonus settle time, bounded — fine if it never goes idle
                    page.wait_for_load_state("networkidle", timeout=8_000)
                except PWTimeout:
                    pass
                html = page.content()
            finally:
                browser.close()
    except Exception as exc:  # navigation error, launch failure, etc.
        meta["error"] = f"{type(exc).__name__}: {exc}"
        log.info("chrome render failed: %s", exc)
        return None, meta

    if not html or "Access Denied" in html[:600]:
        return None, meta
    text = html_to_text(html, url)
    if text and len(text) >= MIN_CHARS:
        return text, meta
    return None, meta


# --------------------------------------------------------------------------- #
# Driver
# --------------------------------------------------------------------------- #
def extract_url(url: str, render: bool = True) -> tuple[str | None, dict]:
    """Try each source in order; return (text, provenance-meta)."""
    host = urlparse(url).netloc.lower()
    tried: list[str] = []
    sources = []
    if "msn.com" in host:
        sources.append(("MSN content API", from_msn))
    sources.append(("requests + trafilatura", from_requests))
    if render:
        sources.append(("headless Chrome render", from_chrome))

    last_meta: dict = {}
    for label, fn in sources:
        log.info("trying %s ...", label)
        text, meta = fn(url)
        tried.append(meta.get("method", label))
        last_meta = meta
        if text:
            meta["fallbacks_tried"] = tried
            return text, meta
    last_meta["fallbacks_tried"] = tried
    return None, last_meta


# --------------------------------------------------------------------------- #
# Provenance + output
# --------------------------------------------------------------------------- #
HEADER_RULE = "=" * 78


def build_provenance(url: str, text: str, meta: dict) -> str:
    """A self-describing header recording where/how the text was obtained."""
    parsed = urlparse(url)
    now = datetime.now(timezone.utc).astimezone()
    sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    ad_blocks = text.count(AD_TAG)

    rows: list[tuple[str, object]] = [
        ("Source URL", url),
        ("Final URL", meta.get("final_url")),
        ("Domain", parsed.netloc),
        ("Title", meta.get("title")),
        ("Author(s)", meta.get("authors")),
        ("Provider", meta.get("provider")),
        ("Original source", meta.get("original_source")),
        ("Published", meta.get("published")),
        ("Retrieved (UTC offset)", now.isoformat(timespec="seconds")),
        ("Run id", RUN_ID),
        ("Method", meta.get("method")),
        ("HTTP status", meta.get("http_status")),
        ("Fallbacks tried", " -> ".join(meta.get("fallbacks_tried", []) or [])),
        ("User-Agent", meta.get("user_agent")),
        ("Extractor", "extract-url (trafilatura)"),
        ("Characters", f"{len(text):,}"),
        ("Ad blocks tagged", ad_blocks),
        ("SHA-256", sha),
    ]
    width = max(len(k) for k, v in rows if v not in (None, ""))
    lines = [HEADER_RULE, "PROVENANCE", "-" * 78]
    for key, val in rows:
        if val in (None, ""):
            continue
        lines.append(f"{key:<{width}} : {val}")
    lines.append(HEADER_RULE)
    return "\n".join(lines)


def default_name(url: str) -> str:
    parsed = urlparse(url)
    stem = Path(parsed.path).stem or parsed.netloc.replace(".", "_")
    stem = re.sub(r"[^A-Za-z0-9._-]", "_", stem) or "page"
    return f"{stem}.txt"


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="extract-url",
        description="Extract a URL's readable article text as provenance-stamped plain text.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("url", help="Target URL (include the scheme, e.g. https://).")
    p.add_argument(
        "-o", "--output", type=Path, default=None,
        help="Write the .txt here. Defaults under var/out/extract-url/<run-id>/.",
    )
    p.add_argument("--no-render", action="store_true",
                   help="Skip the headless-Chrome fallback (HTTP sources only).")
    p.add_argument("--no-header", action="store_true",
                   help="Omit the PROVENANCE header (body text only).")
    p.add_argument("--stdout", action="store_true",
                   help="Write the extracted text to stdout instead of a file.")
    return p


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if _MISSING_DEPENDENCY is not None:
        log.error("missing dependency: %s (pip install -r %s)",
                  _MISSING_DEPENDENCY, Path(__file__).with_name("requirements.txt"))
        return 1
    log.info("extracting %s", args.url)

    try:
        text, meta = extract_url(args.url, render=not args.no_render)
    except KeyboardInterrupt:
        log.warning("aborted")
        return 130

    if not text:
        log.error("no content could be extracted (tried: %s)",
                  " -> ".join(meta.get("fallbacks_tried", []) or ["nothing"]))
        return 3

    if not args.no_header:
        text = build_provenance(args.url, text, meta) + "\n\n" + text

    if args.stdout:
        sys.stdout.write(text + "\n")
        return 0

    if args.output:
        out = args.output
        out.parent.mkdir(parents=True, exist_ok=True)
    else:
        out = _DEFAULT_OUTDIR / default_name(args.url)
        out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text + "\n", encoding="utf-8")
    log.info("wrote %s chars via %s", f"{len(text):,}", meta.get("method"))
    print(out)  # data on stdout: the path we produced (pipe-friendly)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
