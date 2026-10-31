#!/usr/bin/env python3
"""
snapshot — Capture a complete, high-resolution, full-page snapshot of any URL.

Engine: Playwright (Chromium). Chosen over Selenium for native full-page capture
(captureBeyondViewport), true high-DPI rendering via device_scale_factor, and
deterministic network-idle waiting.

Two capture strategies:
  1. native  — Chromium's built-in full-page screenshot. Fast. Default.
  2. stitch  — Scroll + tile + stitch with Pillow. Slower, but survives pages
               taller than Chromium's single-shot canvas limit (~16384 px) and
               gives finer control over sticky/fixed elements. Auto-engages as a
               fallback, or force it with --stitch.

NOTE: No claim here should be taken for granted. Behaviour against a *specific*
site depends on that site's anti-bot measures, auth walls, infinite scroll, and
JS-driven rendering — none of which a generic tool can guarantee. Verify output
visually for any URL that matters.
"""

from __future__ import annotations

# MANPAGE >>>
# NAME
#     snapshot — capture a complete, high-resolution, full-page image of a URL
# NEEDS
#     binary: python3; Playwright and Chromium; credential: none; service: target website.
# SYNOPSIS
#     snapshot URL [-o FILE] [--scale N] [--width PX] [--format png|jpeg]
#                  [--jpeg-quality N] [--wait-until STATE] [--extra-wait MS]
#                  [--timeout MS] [--idle-timeout MS] [--no-scroll] [--stitch]
#                  [--neutralize-fixed] [--hide CSS] [--dark] [--user-agent UA]
#                  [--viewport-only] [--headed]
# DESCRIPTION
#     Renders URL in headless Chromium (Playwright) and saves a full-page,
#     high-DPI screenshot. Auto-scrolls to trigger lazy content; for pages
#     taller than 15000 CSS px (under Chromium's ~16384 px single-shot canvas
#     limit) it falls back to a scroll-and-stitch capture. By default the image
#     lands run-stamped under var/out/snapshot/<run-id>/; the path is printed
#     on stdout.
# OPTIONS
#     -o, --output FILE   output image path (default under var/out/snapshot/<run-id>/)
#     --scale N           device scale factor (2 = retina; default 2)
#     --width PX          viewport width in CSS px (default 1280)
#     --format png|jpeg   image format (png is lossless; default png)
#     --jpeg-quality N    JPEG quality 1-100 (default 90)
#     --wait-until STATE  load|domcontentloaded|networkidle|commit (default networkidle)
#     --extra-wait MS     settle time after load, for fonts and late JS (default 600)
#     --timeout MS        navigation timeout (default 60000)
#     --idle-timeout MS   cap on the load/idle wait before proceeding (default 12000)
#     --no-scroll         disable auto-scroll (no lazy-load triggering)
#     --stitch            force scroll-and-stitch (auto above 15000 CSS px)
#     --neutralize-fixed  convert fixed/sticky elements to absolute (stops repeats)
#     --hide CSS          hide elements before capture (repeatable)
#     --dark              request the site's dark color scheme
#     --user-agent UA     override the User-Agent
#     --viewport-only     capture only the visible viewport
#     --headed            run with a visible browser window (debugging)
# ENVIRONMENT
#     ST_VAR, ST_RUN_ID, ST_LOG_LEVEL — set by the launcher.
# EXIT STATUS
#     0  saved      1  capture failed      130  interrupted
#     2  usage error (bad option, missing argument, invalid value)
# KEYWORDS
#     screenshot webpage capture image png jpeg full-page playwright chromium
#     headless render stitch retina url web thumbnail
# SEE ALSO
#     page-archive - st-man
# MANPAGE <<<

import argparse
import asyncio
import logging
import math
import os
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, Optional

try:
    from playwright.async_api import (
        async_playwright,
        Page,
        TimeoutError as PlaywrightTimeoutError,
    )
except ImportError:  # usage errors must work without browser dependencies
    async_playwright = None


def _require_playwright() -> None:
    """Report missing browser support after argument validation."""
    if async_playwright is None:
        sys.exit(
            "Playwright is not installed.\n"
            "  pip install playwright pillow\n"
            "  playwright install chromium"
        )

ImageFormat = Literal["png", "jpeg"]
WaitUntil = Literal["load", "domcontentloaded", "networkidle", "commit"]
ColorScheme = Literal["light", "dark", "no-preference"]

# Ephemeral output lives under var/ (git-ignored); ST_VAR/ST_RUN_ID are set by the
# launcher (with fallbacks here for direct `python3 main.py` runs). The default
# output is run-stamped — var/out/snapshot/<run-id>/ — so a bare run never litters
# the working directory and successive runs never collide. See the repo README.
VAR = Path(os.environ.get("ST_VAR") or Path(__file__).resolve().parents[2] / "var")
RUN_ID = os.environ.get("ST_RUN_ID") or (
    datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + os.urandom(3).hex()
)
os.environ["ST_RUN_ID"] = RUN_ID  # share the id with any child processes
_DEFAULT_OUTPUT = VAR / "out" / "snapshot" / RUN_ID / "snapshot.png"

# Diagnostics -> stderr, level from ST_LOG_LEVEL (debug|info|warn|error); the
# produced file path is the tool's data and goes to stdout. See README "Logging".
logging.basicConfig(
    level=os.environ.get("ST_LOG_LEVEL", "info").upper(),
    format="%(levelname)s snapshot: %(message)s",
    stream=sys.stderr,
)
log = logging.getLogger("snapshot")


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #
@dataclass(slots=True)
class SnapshotConfig:
    url: str
    output: Path
    width: int = 1280
    scale: float = 2.0
    image_format: ImageFormat = "png"
    full_page: bool = True
    wait_until: WaitUntil = "networkidle"
    extra_wait_ms: int = 600
    timeout_ms: int = 60_000
    # Separate, short budget for reaching `load`/`networkidle` after the DOM is
    # ready — so ad/analytics-heavy sites that never idle don't burn timeout_ms.
    idle_timeout_ms: int = 12_000
    auto_scroll: bool = True
    neutralize_fixed: bool = False
    hide_selectors: tuple[str, ...] = field(default_factory=tuple)
    color_scheme: ColorScheme = "light"
    user_agent: Optional[str] = None
    jpeg_quality: int = 90
    stitch: bool = False
    headed: bool = False
    # Chromium refuses single-shot captures beyond this height; we fall back.
    max_native_height: int = 15_000


# --------------------------------------------------------------------------- #
# Page preparation
# --------------------------------------------------------------------------- #
_AUTO_SCROLL_JS = """
async () => {
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  let last = -1;
  // Scroll in viewport-sized steps until height stops growing (lazy load done).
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

_NEUTRALIZE_FIXED_JS = """
() => {
  for (const el of document.querySelectorAll('*')) {
    const pos = getComputedStyle(el).position;
    if (pos === 'fixed' || pos === 'sticky') {
      el.style.setProperty('position', 'absolute', 'important');
    }
  }
}
"""


async def _prepare_page(page: Page, cfg: SnapshotConfig) -> None:
    """Drive lazy loading and remove cosmetic obstructions before capture."""
    if cfg.auto_scroll:
        try:
            await page.evaluate(_AUTO_SCROLL_JS)
        except PlaywrightTimeoutError:
            pass  # Slow page; capture what rendered.

    for selector in cfg.hide_selectors:
        # Best-effort: a bad selector should not abort the whole snapshot.
        try:
            await page.eval_on_selector_all(
                selector,
                "els => els.forEach(e => e.style.setProperty("
                "'display','none','important'))",
            )
        except Exception as exc:
            log.warning("--hide %r not applied: %s", selector, exc)

    if cfg.neutralize_fixed:
        try:
            await page.evaluate(_NEUTRALIZE_FIXED_JS)
        except Exception as exc:
            log.warning("fixed-element neutralising not applied: %s", exc)

    if cfg.extra_wait_ms > 0:
        await page.wait_for_timeout(cfg.extra_wait_ms)


async def _page_dimensions(page: Page) -> tuple[int, int]:
    """Return (width, full scroll height) in CSS pixels."""
    return await page.evaluate(
        """() => {
            const b = document.body, e = document.documentElement;
            const height = Math.max(
                b.scrollHeight, e.scrollHeight,
                b.offsetHeight, e.offsetHeight,
                b.clientHeight, e.clientHeight
            );
            const width = Math.max(e.clientWidth, b.scrollWidth);
            return [width, height];
        }"""
    )


# --------------------------------------------------------------------------- #
# Capture strategies
# --------------------------------------------------------------------------- #
async def _capture_native(page: Page, cfg: SnapshotConfig) -> None:
    kwargs: dict = {
        "path": str(cfg.output),
        "full_page": cfg.full_page,
        "type": cfg.image_format,
        "animations": "disabled",
    }
    if cfg.image_format == "jpeg":
        kwargs["quality"] = cfg.jpeg_quality
    await page.screenshot(**kwargs)


async def _capture_stitch(page: Page, cfg: SnapshotConfig) -> None:
    """
    Scroll the page in viewport-height tiles, screenshot each, and stitch.

    Sticky/fixed elements are neutralized first so they don't repeat in every
    tile. Pixel coordinates are scaled by device_scale_factor.
    """
    try:
        from PIL import Image
    except ImportError:  # pragma: no cover
        sys.exit("Stitch mode needs Pillow:  pip install pillow")

    # Neutralizing fixed elements is effectively mandatory for clean stitching.
    await page.evaluate(_NEUTRALIZE_FIXED_JS)

    width_css, height_css = await _page_dimensions(page)
    viewport = page.viewport_size or {"width": cfg.width, "height": 900}
    vh_css = viewport["height"]
    scale = cfg.scale

    canvas = Image.new(
        "RGB",
        (round(width_css * scale), round(height_css * scale)),
        (255, 255, 255),
    )

    tiles = math.ceil(height_css / vh_css)
    for i in range(tiles):
        target_y = i * vh_css
        # Read the *actual* scroll position — the last tile is clamped at the
        # bottom, so scrollY < target_y and tiles overlap. Paste by real Y.
        actual_y = await page.evaluate(
            "(y) => { window.scrollTo(0, y); return window.scrollY; }",
            target_y,
        )
        await page.wait_for_timeout(120)
        raw = await page.screenshot(type="png", animations="disabled")
        tile_img = Image.open(__import__("io").BytesIO(raw))
        canvas.paste(tile_img, (0, round(actual_y * scale)))

    if cfg.image_format == "jpeg":
        canvas.save(cfg.output, "JPEG", quality=cfg.jpeg_quality)
    else:
        canvas.save(cfg.output, "PNG")


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #
async def snapshot(cfg: SnapshotConfig) -> Path:
    _require_playwright()
    cfg.output.parent.mkdir(parents=True, exist_ok=True)

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=not cfg.headed,
            args=["--hide-scrollbars", "--disable-gpu"],
        )
        try:
            context = await browser.new_context(
                viewport={"width": cfg.width, "height": 900},
                device_scale_factor=cfg.scale,
                color_scheme=cfg.color_scheme,
                user_agent=cfg.user_agent,
            )
            page = await context.new_page()
            page.set_default_timeout(cfg.timeout_ms)

            # Get the DOM up fast, then wait for the stronger state on a *separate*
            # short budget. A single goto(networkidle) would burn the whole
            # navigation timeout on sites with persistent connections (analytics,
            # websockets) that never go idle; here we just proceed instead.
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
                        cfg.wait_until,
                        cfg.idle_timeout_ms,
                    )

            await _prepare_page(page, cfg)

            _, height_css = await _page_dimensions(page)
            use_stitch = cfg.stitch or (
                cfg.full_page and height_css > cfg.max_native_height
            )

            if use_stitch:
                reason = "forced" if cfg.stitch else f"{height_css}px > limit"
                log.info("stitch mode (%s)", reason)
                await _capture_stitch(page, cfg)
            else:
                await _capture_native(page, cfg)

            return cfg.output
        finally:
            await browser.close()


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _bounded_integer(minimum: int, maximum: Optional[int] = None):
    if maximum is not None:
        requirement = f"an integer from {minimum} to {maximum}"
    elif minimum == 0:
        requirement = "a non-negative integer"
    else:
        requirement = "a positive integer"

    def parse(value: str) -> int:
        message = f"must be {requirement} (got: {value})"
        try:
            number = int(value)
        except ValueError:
            raise argparse.ArgumentTypeError(message) from None
        if number < minimum or (maximum is not None and number > maximum):
            raise argparse.ArgumentTypeError(message)
        return number

    return parse


def _positive_number(value: str) -> float:
    message = f"must be a positive number (got: {value})"
    try:
        number = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(message) from None
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError(message)
    return number


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="snapshot",
        description="Capture a complete, high-resolution full-page snapshot of a URL.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("url", help="Target URL (include the scheme, e.g. https://).")
    p.add_argument(
        "-o", "--output", type=Path, default=_DEFAULT_OUTPUT,
        help="Output image path. Defaults under var/out/snapshot/.",
    )
    p.add_argument(
        "--width", type=_bounded_integer(1), default=1280,
        help="Viewport width in CSS pixels.",
    )
    p.add_argument(
        "--scale", type=_positive_number, default=2.0,
        help="Device scale factor. 2 = retina/high-DPI, 3 = even sharper.",
    )
    p.add_argument(
        "--format", dest="image_format", choices=("png", "jpeg"), default="png",
        help="PNG is lossless (best for text); JPEG is smaller.",
    )
    p.add_argument(
        "--jpeg-quality", type=_bounded_integer(1, 100), default=90, help="JPEG quality (1-100).",
    )
    p.add_argument(
        "--viewport-only", action="store_true",
        help="Capture only the visible viewport instead of the full page.",
    )
    p.add_argument(
        "--wait-until",
        choices=("load", "domcontentloaded", "networkidle", "commit"),
        default="networkidle",
        help="Navigation completion condition.",
    )
    p.add_argument(
        "--extra-wait", type=_bounded_integer(0), default=600,
        help="Extra settle time in ms after load (fonts, late JS).",
    )
    p.add_argument(
        "--timeout", type=_bounded_integer(1), default=60_000, help="Navigation timeout in ms.",
    )
    p.add_argument(
        "--idle-timeout", type=_bounded_integer(0), default=12_000,
        help="Max ms to wait for 'load'/'networkidle' after the DOM is ready "
             "before proceeding anyway (avoids hanging on never-idle sites).",
    )
    p.add_argument(
        "--no-scroll", action="store_true",
        help="Disable auto-scroll (skip lazy-load triggering).",
    )
    p.add_argument(
        "--neutralize-fixed", action="store_true",
        help="Convert fixed/sticky elements to absolute (stops repeated headers).",
    )
    p.add_argument(
        "--hide", action="append", default=[], metavar="CSS",
        help="CSS selector to hide (e.g. cookie banner). Repeatable.",
    )
    p.add_argument(
        "--dark", action="store_true",
        help="Request the site's dark color scheme.",
    )
    p.add_argument("--user-agent", default=None, help="Override the User-Agent.")
    p.add_argument(
        "--stitch", action="store_true",
        help="Force scroll-and-stitch capture (for very tall pages).",
    )
    p.add_argument(
        "--headed", action="store_true",
        help="Run with a visible browser window (debugging).",
    )
    return p


def _config_from_args(args: argparse.Namespace) -> SnapshotConfig:
    return SnapshotConfig(
        url=args.url,
        output=args.output,
        width=args.width,
        scale=args.scale,
        image_format=args.image_format,
        full_page=not args.viewport_only,
        wait_until=args.wait_until,
        extra_wait_ms=args.extra_wait,
        timeout_ms=args.timeout,
        idle_timeout_ms=args.idle_timeout,
        auto_scroll=not args.no_scroll,
        neutralize_fixed=args.neutralize_fixed,
        hide_selectors=tuple(args.hide),
        color_scheme="dark" if args.dark else "light",
        user_agent=args.user_agent,
        jpeg_quality=args.jpeg_quality,
        stitch=args.stitch,
        headed=args.headed,
    )


def main(argv: Optional[list[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    _require_playwright()
    cfg = _config_from_args(args)
    log.info("capturing %s", cfg.url)
    try:
        out = asyncio.run(snapshot(cfg))
    except KeyboardInterrupt:
        log.warning("aborted")
        return 130
    except Exception as exc:  # surface the real cause, don't swallow it
        log.error("failed: %s: %s", type(exc).__name__, exc)
        return 1
    size_kb = out.stat().st_size / 1024
    log.info("saved %s (%.0f KB)", out, size_kb)
    print(out)  # data on stdout: the path we produced (pipe-friendly)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
