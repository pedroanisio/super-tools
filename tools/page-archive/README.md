---
disclaimer: >
  No information in this document should be taken for granted. Any statement or
  premise not backed by a real logical definition or a verifiable reference may
  be invalid, erroneous, or a hallucination. The behaviour was verified against
  example.com and a Wikipedia article in a Linux container on 2026-06-26;
  behaviour against any other specific URL is not guaranteed and must be
  confirmed by opening the archive.
title: page-archive — save a rendered page's DOM and all its assets, offline
engine: Playwright (Chromium)
verified: ["https://example.com", "https://en.wikipedia.org/wiki/Cat"]
---

# page-archive

Save the **fully-rendered DOM** of a URL plus **every asset the browser fetched**
(CSS, JS, images, fonts), rewritten so the result opens **offline**.

Sibling to [`snapshot`](../snapshot/) — `snapshot` takes a *picture* of a page,
`page-archive` saves the *page itself*. Zero coupling between them.

## Install

```bash
pip install -r requirements.txt   # playwright
playwright install chromium
```

`playwright install chromium` downloads the browser binary (~150 MB). On a bare
Linux host you may also need: `playwright install-deps chromium`.

## Usage

```bash
page-archive https://example.com                 # -> dir: index.html + assets/ + manifest.json
page-archive https://example.com --single-file   # -> one self-contained .html
page-archive https://example.com -o ./mycopy     # explicit output dir
page-archive https://example.com --single-file -o page.html
dir=$(page-archive https://example.com); open "$dir"   # produced path is printed on stdout
```

Two modes:

- **directory (default)** — a run-stamped folder with `index.html` (the rendered,
  post-JS DOM), an `assets/` folder holding every fetched file, and a
  `manifest.json` (url, title, asset list). References are rewritten to the local
  copies; open `index.html` to browse offline.
- **`--single-file`** — one `.html` with every asset inlined as `data:` URIs. Most
  portable (one file to move around); large pages get big.

With no `-o`, output lands under the repo's git-ignored, run-stamped
`var/out/page-archive/<run-id>/` (relocatable via `ST_VAR`). The produced path is
printed to **stdout** (pipe-friendly); progress/diagnostics go to **stderr**,
gated by `ST_LOG_LEVEL` (`debug|info|warn|error`, default `info`).

## How assets are captured

Assets are collected by recording **every network response** during render — so
JS-injected, lazy-loaded (`--no-scroll` to disable auto-scroll triggering), and
XHR-fetched files are caught, not just what's in the original HTML source. Each
response body is saved and its URL rewritten to the local copy (or a `data:` URI).

| Step | Mechanism |
|---|---|
| Rendered DOM | `page.content()` after JS, auto-scroll, and settle |
| Asset capture | record `response` events, read each body |
| Fast navigation | DOM-ready first, then `networkidle`/`load` on a short `--idle-timeout` |
| Reference rewriting | absolutise DOM URLs, then map to local paths / data: URIs; `url()`, `@import`, `srcset` handled best-effort |
| Offline safety | strip `<base>`, `integrity`, `crossorigin` |

## Key options

- `--single-file` — inline everything into one `.html`.
- `--wait-until` — `networkidle` (default) / `load` / `domcontentloaded`.
- `--idle-timeout` — cap (ms) on the idle wait before proceeding (default 12 000).
- `--no-scroll` — don't auto-scroll (skip lazy-load triggering).
- `--hide "CSS"` — hide elements before capture (cookie banners); repeatable.
- `--max-asset-mb` — skip any single asset larger than N MB (0 = no limit).
- `--dark` — request the site's dark color scheme.

`page-archive --help` lists everything.

## Honest limitations

A generic tool cannot capture everything. Known failure modes:

- **Unreadable bodies** — cross-origin/opaque responses, redirects, and bodies the
  browser evicted can't be read; those assets are skipped (they stay as their
  original URL and will try the network when reopened).
- **Runtime fetches** — code that calls the network *when you reopen the archive*
  (service workers, lazy XHR, analytics) won't work offline.
- **Anti-bot / auth walls / infinite scroll** — same constraints as any headless
  capture: a WAF may block, a login wall returns the login page, an endless feed
  has no "full page".
- **Rewriting is best-effort** — exotic CSS (`image-set()`, nested `@import`),
  inline event-handler URLs, and `<canvas>`/WebGL content may not be localised.

If an archive matters, open it (offline) and confirm it renders.
