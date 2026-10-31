#!/usr/bin/env python3
"""
page-archive — Save the fully-rendered DOM of a URL plus every asset it loaded.

Sibling to `snapshot` (which captures a picture); this captures the *page*: the
post-JavaScript DOM and all the files the browser actually fetched (CSS, JS,
images, fonts, …), rewritten so the result opens offline.

Engine: Playwright (Chromium). Assets are collected by recording every network
response during render — so JS-injected, lazy-loaded, and XHR assets are caught,
not just what's in the original HTML source.

Two output modes:
  1. directory (default) — index.html + assets/ + manifest.json. References are
     rewritten to the local copies. Open index.html to browse offline.
  2. single-file (--single-file) — one .html with every asset inlined as a
     data: URI. Most portable; large pages get big.

NOTE: No claim here should be taken for granted. A generic tool cannot capture
everything: cross-origin/opaque/redirect bodies may be unreadable, runtime fetches
(service workers, code that calls the network when reopened) won't work offline,
and CSS url()/srcset rewriting is best-effort. Verify anything that matters by
opening the archive.
"""

from __future__ import annotations

# MANPAGE >>>
# NAME
#     page-archive — save a URL's rendered DOM and every asset it loaded, offline
# NEEDS
#     binary: python3; Playwright and Chromium; credential: none; service: target website.
# SYNOPSIS
#     page-archive URL [-o PATH] [--single-file] [--wait-until STATE]
#                  [--idle-timeout MS] [--timeout MS] [--extra-wait MS]
#                  [--no-scroll] [--hide CSS] [--max-asset-mb N] [--dark]
#                  [--width PX] [--user-agent UA] [--headed]
# DESCRIPTION
#     Renders URL in headless Chromium (Playwright) and records every network
#     response to capture each asset the browser actually fetched — CSS, JS,
#     images, fonts, including JS-injected and lazy ones — then rewrites
#     references so the result opens offline. Directory mode (default) writes
#     index.html + assets/ + manifest.json; --single-file inlines everything
#     into one self-contained .html (page.html unless -o names a .html/.htm
#     file) and writes manifest.json beside it. Without -o, output lands
#     run-stamped under $ST_VAR/out/page-archive/<run-id>/. The path of the
#     produced .html (index.html in directory mode) is printed on stdout.
# OPTIONS
#     -o, --output PATH   output dir (directory mode) or .html file (--single-file)
#     --single-file       one self-contained .html, assets inlined as data: URIs
#     --width PX          viewport width in CSS px (default 1280)
#     --wait-until STATE  load|domcontentloaded|networkidle|commit (default networkidle)
#     --idle-timeout MS   cap on the load/idle wait before proceeding (default 12000)
#     --timeout MS        navigation timeout (default 60000)
#     --extra-wait MS     extra settle time after load (default 600)
#     --no-scroll         disable auto-scroll (skip lazy-load triggering)
#     --hide CSS          hide elements before capture (repeatable)
#     --max-asset-mb N    skip any single asset larger than N MB (0 = no limit)
#     --dark              request the site's dark color scheme (default light)
#     --user-agent UA     override the User-Agent
#     --headed            run with a visible browser window (debugging)
# ENVIRONMENT
#     ST_ROOT, ST_VAR, ST_RUN_ID — exported by the launcher. ST_VAR defaults to
#     the repo's var/ and ST_RUN_ID to a fresh UTC stamp when unset.
#     ST_LOG_LEVEL   debug|info|warn|error (default info); not set by the launcher.
# EXIT STATUS
#     0  saved      1  archive failed, or Playwright missing
#     2  bad usage  130  interrupted
# KEYWORDS
#     archive offline save download dom assets html webpage mirror single-file
#     playwright chromium scrape capture web wget snapshot freeze
# SEE ALSO
#     snapshot - st-man
# MANPAGE <<<

import argparse
import asyncio
import base64
import hashlib
import json
import logging
import mimetypes
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Callable, Literal, Optional
from urllib.parse import urljoin, urlsplit, unquote

try:
    from playwright.async_api import (
        async_playwright,
        Page,
        TimeoutError as PlaywrightTimeoutError,
    )
except ImportError:  # pragma: no cover
    sys.exit(
        "Playwright is not installed.\n"
        "  pip install -r requirements.txt\n"
        "  playwright install chromium"
    )

WaitUntil = Literal["load", "domcontentloaded", "networkidle", "commit"]
ColorScheme = Literal["light", "dark", "no-preference"]

# Ephemeral output lives under var/ (git-ignored); ST_VAR/ST_RUN_ID are set by the
# launcher (with fallbacks here for direct `python3 main.py` runs). Each archive is
# run-stamped — var/out/page-archive/<run-id>/ — so runs never collide and a bare
# run never litters the working directory. See the repo README.
VAR = Path(os.environ.get("ST_VAR") or Path(__file__).resolve().parents[2] / "var")
RUN_ID = os.environ.get("ST_RUN_ID") or (
    datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + os.urandom(3).hex()
)
os.environ["ST_RUN_ID"] = RUN_ID  # share the id with any child processes
_DEFAULT_OUTDIR = VAR / "out" / "page-archive" / RUN_ID

# Diagnostics -> stderr, level from ST_LOG_LEVEL (debug|info|warn|error); the
# produced path is the tool's data and goes to stdout. See README "Logging".
logging.basicConfig(
    level=os.environ.get("ST_LOG_LEVEL", "info").upper(),
    format="%(levelname)s page-archive: %(message)s",
    stream=sys.stderr,
)
log = logging.getLogger("page-archive")


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #
@dataclass(slots=True)
class ArchiveConfig:
    url: str
    out_path: Path            # a directory (dir mode) or a .html file (single mode)
    single_file: bool = False
    width: int = 1280
    wait_until: WaitUntil = "networkidle"
    idle_timeout_ms: int = 12_000
    timeout_ms: int = 60_000
    extra_wait_ms: int = 600
    auto_scroll: bool = True
    hide_selectors: tuple[str, ...] = field(default_factory=tuple)
    color_scheme: ColorScheme = "light"
    user_agent: Optional[str] = None
    headed: bool = False
    # Skip any single asset larger than this (0 = no limit). Guards against a
    # multi-hundred-MB video bloating the archive.
    max_asset_bytes: int = 0


# --------------------------------------------------------------------------- #
# Page preparation (drive lazy loading, clear cosmetic obstructions)
# --------------------------------------------------------------------------- #
_AUTO_SCROLL_JS = """
async () => {
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  let last = -1;
  for (let guard = 0; guard < 100; guard++) {
    window.scrollTo(0, document.body.scrollHeight);
    await sleep(150);
    const h = document.body.scrollHeight;
    if (h === last) break;
    last = h;
  }
  window.scrollTo(0, 0);
  await sleep(100);
}
"""

# Resolve every resource reference to an absolute URL *in the live DOM* (element
# .src/.href properties are already absolute), so the serialized HTML carries
# absolute URLs we can map to local copies. Then strip things that break offline:
# <base> (would misdirect now-local refs), and integrity/crossorigin (SRI fails
# on rewritten/local files).
_ABSOLUTIZE_JS = r"""
() => {
  const setAbs = (el, attr, prop) => {
    try { if (el.getAttribute(attr) != null && el[prop]) el.setAttribute(attr, el[prop]); }
    catch (e) {}
  };
  document.querySelectorAll('img').forEach(e => setAbs(e, 'src', 'src'));
  document.querySelectorAll('script[src]').forEach(e => setAbs(e, 'src', 'src'));
  document.querySelectorAll('link[href]').forEach(e => setAbs(e, 'href', 'href'));
  document.querySelectorAll('source[src]').forEach(e => setAbs(e, 'src', 'src'));
  document.querySelectorAll('audio[src]').forEach(e => setAbs(e, 'src', 'src'));
  document.querySelectorAll('video').forEach(e => { try { if (e.poster) e.setAttribute('poster', e.poster); } catch (x) {} });

  const absSrcset = (el) => {
    try {
      const v = el.getAttribute('srcset'); if (!v) return;
      const out = v.split(',').map(part => {
        const seg = part.trim().split(/\s+/);
        if (seg[0]) seg[0] = new URL(seg[0], document.baseURI).href;
        return seg.join(' ');
      }).join(', ');
      el.setAttribute('srcset', out);
    } catch (x) {}
  };
  document.querySelectorAll('img[srcset], source[srcset]').forEach(absSrcset);

  document.querySelectorAll('base').forEach(b => b.remove());
  document.querySelectorAll('[integrity]').forEach(e => e.removeAttribute('integrity'));
  document.querySelectorAll('script[crossorigin], link[crossorigin]')
          .forEach(e => e.removeAttribute('crossorigin'));
}
"""


async def _prepare_page(page: Page, cfg: ArchiveConfig) -> None:
    if cfg.auto_scroll:
        try:
            await page.evaluate(_AUTO_SCROLL_JS)
        except PlaywrightTimeoutError:
            pass  # Slow page; archive what rendered.

    for selector in cfg.hide_selectors:
        try:
            await page.eval_on_selector_all(
                selector,
                "els => els.forEach(e => e.style.setProperty("
                "'display','none','important'))",
            )
        except Exception as exc:  # Playwright raises its own error types here
            log.warning("--hide %r not applied: %s", selector, exc)

    if cfg.extra_wait_ms > 0:
        await page.wait_for_timeout(cfg.extra_wait_ms)


# --------------------------------------------------------------------------- #
# Asset rewriting
# --------------------------------------------------------------------------- #
_CSS_URL_RE = re.compile(r"""url\(\s*(['"]?)(.*?)\1\s*\)""", re.IGNORECASE | re.DOTALL)
_CSS_IMPORT_RE = re.compile(r"""@import\s+(['"])(.*?)\1""", re.IGNORECASE)

Ref = Callable[[str], Optional[str]]  # absolute URL -> replacement, or None to leave


def _is_css(url: str, ctype: str) -> bool:
    return "text/css" in ctype.lower() or urlsplit(url).path.lower().endswith(".css")


def _local_name(url: str, ctype: str) -> str:
    """A flat, collision-free filename for an asset: <stem>.<urlhash><ext>."""
    base = PurePosixPath(unquote(urlsplit(url).path)).name
    stem = re.sub(r"[^A-Za-z0-9._-]", "_", PurePosixPath(base).stem)[:60] or "asset"
    ext = PurePosixPath(base).suffix
    if not ext:
        ext = mimetypes.guess_extension((ctype.split(";")[0].strip())) or ""
    h = hashlib.sha1(url.encode("utf-8")).hexdigest()[:10]
    return f"{stem}.{h}{ext}"


def _data_uri(ctype: str, body: bytes) -> str:
    ct = (ctype.split(";")[0].strip() or "application/octet-stream")
    return f"data:{ct};base64," + base64.b64encode(body).decode("ascii")


def _absolute_url(base: str, raw: str) -> str | None:
    """Absolute URL for `raw`, or None when it cannot be parsed (left as written)."""
    try:
        return urljoin(base, raw)
    except ValueError:
        return None


def _rewrite_css(text: str, css_url: str, ref: Ref) -> str:
    """Rewrite url(...) and @import targets in a stylesheet via `ref`."""
    def repl_url(m: re.Match) -> str:
        raw = m.group(2).strip()
        if not raw or raw.startswith("data:"):
            return m.group(0)
        target = _absolute_url(css_url, raw)
        rep = ref(target) if target else None
        return f"url({rep})" if rep else m.group(0)

    def repl_import(m: re.Match) -> str:
        raw = m.group(2).strip()
        if raw.startswith("data:"):
            return m.group(0)
        target = _absolute_url(css_url, raw)
        rep = ref(target) if target else None
        return f'@import "{rep}"' if rep else m.group(0)

    return _CSS_IMPORT_RE.sub(repl_import, _CSS_URL_RE.sub(repl_url, text))


def _rewrite_html(html: str, page_url: str, known: list[str], ref: Ref) -> str:
    """Map absolute asset URLs in the serialized DOM to local refs via `ref`."""
    # Replace longest URLs first so one URL can't clobber a longer superstring.
    for u in sorted(known, key=len, reverse=True):
        rep = ref(u)
        if rep:
            html = html.replace(u, rep)

    # Catch url() in inline <style>/style="" that wasn't already absolutised.
    def repl(m: re.Match) -> str:
        raw = m.group(2).strip()
        if not raw or raw.startswith("data:") or raw.startswith("assets/"):
            return m.group(0)
        target = _absolute_url(page_url, raw)
        rep = ref(target) if target else None
        return f"url({rep})" if rep else m.group(0)

    return _CSS_URL_RE.sub(repl, html)


# --------------------------------------------------------------------------- #
# Writers
# --------------------------------------------------------------------------- #
def _manifest(cfg: ArchiveConfig, final_url: str, title: str, assets: list[dict]) -> str:
    return json.dumps(
        {
            "url": cfg.url,
            "final_url": final_url,
            "title": title,
            "run_id": RUN_ID,
            "captured_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "mode": "single-file" if cfg.single_file else "directory",
            "asset_count": len(assets),
            "asset_bytes": sum(a["bytes"] for a in assets),
            "assets": assets,
        },
        indent=2,
        ensure_ascii=False,
    )


def _write_directory(
    cfg: ArchiveConfig, html: str, final_url: str, title: str,
    assets: dict[str, tuple[bytes, str]],
) -> Path:
    out_dir = cfg.out_path
    assets_dir = out_dir / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)

    names = {u: _local_name(u, ct) for u, (_, ct) in assets.items()}
    manifest: list[dict] = []

    for u, (body, ct) in assets.items():
        name = names[u]
        data = body
        if _is_css(u, ct):
            # In dir mode every asset is flat in assets/, so a CSS file refers
            # to a sibling by bare filename.
            rewritten = _rewrite_css(
                body.decode("utf-8", "replace"), u,
                lambda x: names.get(x),
            )
            data = rewritten.encode("utf-8")
        (assets_dir / name).write_bytes(data)
        manifest.append({"url": u, "local": f"assets/{name}", "type": ct, "bytes": len(data)})

    index_html = _rewrite_html(
        html, final_url, list(assets.keys()),
        lambda x: f"assets/{names[x]}" if x in names else None,
    )
    (out_dir / "index.html").write_bytes(index_html.encode("utf-8"))
    (out_dir / "manifest.json").write_text(_manifest(cfg, final_url, title, manifest))
    return out_dir / "index.html"


def _write_single_file(
    cfg: ArchiveConfig, html: str, final_url: str, title: str,
    assets: dict[str, tuple[bytes, str]],
) -> Path:
    out_file = cfg.out_path
    out_file.parent.mkdir(parents=True, exist_ok=True)

    data_uris: dict[str, str] = {}
    manifest: list[dict] = []
    # Non-CSS first so CSS rewriting can point url() at their data: URIs.
    for u, (body, ct) in assets.items():
        if not _is_css(u, ct):
            data_uris[u] = _data_uri(ct, body)
            manifest.append({"url": u, "type": ct, "bytes": len(body), "inlined": True})
    for u, (body, ct) in assets.items():
        if _is_css(u, ct):
            rewritten = _rewrite_css(
                body.decode("utf-8", "replace"), u, lambda x: data_uris.get(x)
            ).encode("utf-8")
            data_uris[u] = _data_uri("text/css", rewritten)
            manifest.append({"url": u, "type": ct, "bytes": len(rewritten), "inlined": True})

    page_html = _rewrite_html(
        html, final_url, list(assets.keys()), lambda x: data_uris.get(x)
    )
    out_file.write_bytes(page_html.encode("utf-8"))
    (out_file.parent / "manifest.json").write_text(_manifest(cfg, final_url, title, manifest))
    return out_file


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #
async def archive(cfg: ArchiveConfig) -> Path:
    responses: list = []

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=not cfg.headed, args=["--hide-scrollbars"]
        )
        try:
            context = await browser.new_context(
                viewport={"width": cfg.width, "height": 900},
                color_scheme=cfg.color_scheme,
                user_agent=cfg.user_agent,
            )
            page = await context.new_page()
            page.set_default_timeout(cfg.timeout_ms)
            page.on("response", lambda r: responses.append(r))

            # Get the DOM up fast, then wait for the stronger state on a separate
            # short budget — a single goto(networkidle) would burn the whole
            # navigation timeout on sites that never go idle.
            nav_state = (
                "domcontentloaded"
                if cfg.wait_until in ("load", "networkidle")
                else cfg.wait_until
            )
            await page.goto(cfg.url, wait_until=nav_state, timeout=cfg.timeout_ms)
            if cfg.wait_until in ("load", "networkidle"):
                try:
                    await page.wait_for_load_state(
                        cfg.wait_until, timeout=cfg.idle_timeout_ms
                    )
                except PlaywrightTimeoutError:
                    log.warning(
                        "'%s' not reached after %dms; proceeding",
                        cfg.wait_until, cfg.idle_timeout_ms,
                    )

            await _prepare_page(page, cfg)
            await page.evaluate(_ABSOLUTIZE_JS)

            final_url = page.url
            title = await page.title()
            html = await page.content()

            assets = await _collect_assets(responses, final_url, cfg)
            log.info(
                "%d assets (%.1f MB) + rendered DOM",
                len(assets), sum(len(b) for b, _ in assets.values()) / 1e6,
            )

            if cfg.single_file:
                return _write_single_file(cfg, html, final_url, title, assets)
            return _write_directory(cfg, html, final_url, title, assets)
        finally:
            await browser.close()


async def _collect_assets(
    responses: list, final_url: str, cfg: ArchiveConfig
) -> dict[str, tuple[bytes, str]]:
    """Read the body of every usable response captured during render."""
    assets: dict[str, tuple[bytes, str]] = {}
    seen = set()
    for r in responses:
        url = r.url
        if url in seen:
            continue
        seen.add(url)
        if url in (final_url, cfg.url) or not url.startswith(("http://", "https://")):
            continue
        try:
            if r.status >= 400 or r.status in (204, 205, 304):
                continue
        except Exception:
            pass
        try:
            body = await r.body()
        except Exception:
            continue  # redirect / opaque / evicted — unreadable, skip honestly
        if not body:
            continue
        if cfg.max_asset_bytes and len(body) > cfg.max_asset_bytes:
            log.debug("skip %s (%d bytes > limit)", url, len(body))
            continue
        ctype = ""
        try:
            ctype = r.headers.get("content-type", "")
        except Exception:
            pass
        assets[url] = (body, ctype)
    return assets


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="page-archive",
        description="Save a URL's rendered DOM and every asset it loaded, for offline use.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("url", help="Target URL (include the scheme, e.g. https://).")
    p.add_argument(
        "-o", "--output", type=Path, default=None,
        help="Output dir (directory mode) or .html file (--single-file). "
             "Defaults under var/out/page-archive/<run-id>/.",
    )
    p.add_argument(
        "--single-file", action="store_true",
        help="Emit one self-contained .html with assets inlined as data: URIs.",
    )
    p.add_argument("--width", type=int, default=1280, help="Viewport width in CSS px.")
    p.add_argument(
        "--wait-until",
        choices=("load", "domcontentloaded", "networkidle", "commit"),
        default="networkidle", help="Navigation completion condition.",
    )
    p.add_argument(
        "--idle-timeout", type=int, default=12_000,
        help="Max ms to wait for 'load'/'networkidle' after the DOM is ready "
             "before proceeding anyway (avoids hanging on never-idle sites).",
    )
    p.add_argument("--timeout", type=int, default=60_000, help="Navigation timeout in ms.")
    p.add_argument(
        "--extra-wait", type=int, default=600,
        help="Extra settle time in ms after load (fonts, late JS).",
    )
    p.add_argument(
        "--no-scroll", action="store_true",
        help="Disable auto-scroll (skip lazy-load triggering).",
    )
    p.add_argument(
        "--hide", action="append", default=[], metavar="CSS",
        help="CSS selector to hide before capture (e.g. cookie banner). Repeatable.",
    )
    p.add_argument("--dark", action="store_true", help="Request the site's dark scheme.")
    p.add_argument("--user-agent", default=None, help="Override the User-Agent.")
    p.add_argument(
        "--max-asset-mb", type=float, default=0,
        help="Skip any single asset larger than this many MB (0 = no limit).",
    )
    p.add_argument(
        "--headed", action="store_true",
        help="Run with a visible browser window (debugging).",
    )
    return p


def _resolve_out_path(args: argparse.Namespace) -> Path:
    if args.single_file:
        if args.output is None:
            return _DEFAULT_OUTDIR / "page.html"
        if args.output.suffix.lower() in (".html", ".htm"):
            return args.output
        return args.output / "page.html"
    return args.output or _DEFAULT_OUTDIR


def _config_from_args(args: argparse.Namespace) -> ArchiveConfig:
    return ArchiveConfig(
        url=args.url,
        out_path=_resolve_out_path(args),
        single_file=args.single_file,
        width=args.width,
        wait_until=args.wait_until,
        idle_timeout_ms=args.idle_timeout,
        timeout_ms=args.timeout,
        extra_wait_ms=args.extra_wait,
        auto_scroll=not args.no_scroll,
        hide_selectors=tuple(args.hide),
        color_scheme="dark" if args.dark else "light",
        user_agent=args.user_agent,
        max_asset_bytes=int(args.max_asset_mb * 1024 * 1024) if args.max_asset_mb else 0,
        headed=args.headed,
    )


def main(argv: Optional[list[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    cfg = _config_from_args(args)
    log.info("archiving %s (%s)", cfg.url, "single-file" if cfg.single_file else "directory")
    try:
        out = asyncio.run(archive(cfg))
    except KeyboardInterrupt:
        log.warning("aborted")
        return 130
    except Exception as exc:  # surface the real cause, don't swallow it
        log.error("failed: %s: %s", type(exc).__name__, exc)
        return 1
    log.info("saved %s", out)
    print(out)  # data on stdout: the path we produced (pipe-friendly)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
