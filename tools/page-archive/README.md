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

Part of [super-tools](../../README.md).

Save the **fully-rendered DOM** of a URL plus **every asset the browser fetched**
(CSS, JS, images, fonts), rewritten so the result opens **offline**.

Sibling to [`snapshot`](../snapshot/) — `snapshot` takes a *picture* of a page,
`page-archive` saves the *page itself*. Zero coupling between them.

## Install

<!-- readme-example: skip: installs packages and a browser -->
```bash
pip install -r requirements.txt   # playwright
playwright install chromium
```

`playwright install chromium` downloads the browser binary (~150 MB). On a bare
Linux host you may also need: `playwright install-deps chromium`.

## Usage

<!-- readme-example: skip: talks to the network -->
```bash
page-archive https://example.com                 # -> index.html + assets/ + manifest.json
page-archive https://example.com --single-file   # -> page.html (self-contained) + manifest.json
page-archive https://example.com -o ./mycopy     # explicit output dir
page-archive https://example.com --single-file -o page.html
html=$(page-archive https://example.com); xdg-open "$html"   # the produced .html path is printed on stdout
```

Two modes:

- **directory (default)** — a run-stamped folder with `index.html` (the rendered,
  post-JS DOM), an `assets/` folder holding every fetched file, and a
  `manifest.json` (url, title, asset list). References are rewritten to the local
  copies; open `index.html` to browse offline.
- **`--single-file`** — one `.html` with every asset inlined as `data:` URIs. Most
  portable (one file to move around); large pages get big. A `manifest.json` is
  still written next to it. `-o` ending in `.html`/`.htm` names the file; any
  other `-o` is a directory that receives `page.html`.

The manifest records `url`, `final_url`, `title`, `run_id`, `captured_utc`,
`mode`, `asset_count`, `asset_bytes` and one entry per asset.

With no `-o`, output lands under the repo's git-ignored, run-stamped
`var/out/page-archive/<run-id>/` (relocatable via `ST_VAR`). The path of the
produced `.html` (`index.html` in directory mode) is printed to **stdout**
(pipe-friendly); progress/diagnostics go to **stderr**, gated by `ST_LOG_LEVEL`
(`debug|info|warn|error`, default `info`). The launcher exports `ST_ROOT`,
`ST_VAR` and `ST_RUN_ID`; it does not set `ST_LOG_LEVEL`.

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

## Options

| Flag | Default | Meaning |
|---|---|---|
| `URL` | (required) | Target URL, including the scheme. |
| `-o`, `--output PATH` | `var/out/page-archive/<run-id>/` | Output directory, or the `.html` file with `--single-file`. |
| `--single-file` | off | Inline every asset into one `.html`. |
| `--width PX` | `1280` | Viewport width in CSS px (height 900). |
| `--wait-until STATE` | `networkidle` | `load`, `domcontentloaded`, `networkidle` or `commit`. |
| `--idle-timeout MS` | `12000` | Cap on the `load`/`networkidle` wait after the DOM is ready, before proceeding anyway. |
| `--timeout MS` | `60000` | Navigation timeout. |
| `--extra-wait MS` | `600` | Extra settle time after load (fonts, late JS). |
| `--no-scroll` | off | Don't auto-scroll (skip lazy-load triggering). |
| `--hide CSS` | none | Hide elements before capture (cookie banners); repeatable. |
| `--dark` | off (light) | Request the site's dark color scheme. |
| `--user-agent UA` | Chromium's | Override the User-Agent. |
| `--max-asset-mb N` | `0` | Skip any single asset larger than N MB (0 = no limit). |
| `--headed` | off | Run with a visible browser window (debugging). |

`page-archive --help` shows the manpage (`st-man page-archive`).

## Exit status

`0` saved; `1` the archive failed, or Playwright is not installed; `2` bad
usage (argparse); `130` interrupted.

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
