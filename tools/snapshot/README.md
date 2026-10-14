---
disclaimer: >
  No information in this document should be taken for granted. Any statement or
  premise not backed by a real logical definition or a verifiable reference may
  be invalid, erroneous, or a hallucination. The behaviour described below was
  verified against example.com and a Wikipedia article in a Linux container on
  2026-06-26; behaviour against any other specific URL is not guaranteed and
  must be confirmed by inspecting the output.
title: snapshot — full-page high-resolution webpage capture
engine: Playwright (Chromium)
verified: ["https://example.com", "https://en.wikipedia.org/wiki/Screenshot"]
---

# snapshot

Part of [super-tools](../../README.md).

Capture a **complete, high-resolution, full-page** snapshot of any URL.

## Install

<!-- readme-example: skip: installs packages and a browser -->
```bash
pip install -r requirements.txt   # playwright + pillow
playwright install chromium
```

`playwright install chromium` downloads the browser binary (~150 MB). On a bare
Linux host you may also need system libraries: `playwright install-deps chromium`.

## Usage

<!-- readme-example: skip: talks to the network -->
```bash
snapshot https://example.com                              # -> var/out/snapshot/<run-id>/snapshot.png
snapshot https://example.com -o shot.png                  # explicit path is honored
snapshot https://example.com -o shot.png --scale 3        # sharper
snapshot https://example.com -o shot.jpg --format jpeg    # smaller file
snapshot https://example.com --hide ".cookie-banner" --neutralize-fixed
shot=$(snapshot https://example.com); open "$shot"        # path is printed on stdout
```

With no `-o`, the image lands under the repo's git-ignored, run-stamped
`var/out/snapshot/<run-id>/` (relocatable via `ST_VAR`); pass `-o` to write
anywhere you like. The produced path is printed to **stdout** (so it pipes
cleanly); all progress/diagnostics go to **stderr**, gated by `ST_LOG_LEVEL`
(`debug|info|warn|error`, default `info`).

## How "complete" and "high-res" are achieved

| Requirement | Mechanism | Verified result |
|---|---|---|
| High resolution | `device_scale_factor` (true retina render, not upscaling) | 1280 width × `--scale 2` = **2560 px** wide |
| Full page | Chromium `captureBeyondViewport` (`full_page=True`) | Wikipedia article captured at 2560 × **8468 px** |
| Lazy content | Auto-scroll until `scrollHeight` stops growing | — |
| Very tall pages | Stitch fallback (scroll + tile + Pillow) when the page is taller than 15 000 CSS px, below Chromium's ~16 384 px single-shot canvas limit | Stitch path produces 2560 × 8600 px |

## Options

| Flag | Default | Meaning |
|---|---|---|
| `URL` | (required) | Target URL, including the scheme (`https://`). |
| `-o`, `--output FILE` | `var/out/snapshot/<run-id>/snapshot.png` | Output image path. |
| `--width PX` | `1280` | Viewport width in CSS pixels. |
| `--scale N` | `2.0` | Device scale factor. `2` = retina, `3` = sharper and larger files. |
| `--format png\|jpeg` | `png` | PNG is lossless (best for text); JPEG is smaller. |
| `--jpeg-quality N` | `90` | JPEG quality, 1-100. Used only with `--format jpeg`. |
| `--viewport-only` | off | Capture only the visible viewport instead of the full page. |
| `--wait-until STATE` | `networkidle` | `load`, `domcontentloaded`, `networkidle` or `commit`. For `load` and `networkidle` the page is first loaded to `domcontentloaded`, then the stronger state is awaited for at most `--idle-timeout`. |
| `--extra-wait MS` | `600` | Extra settle time after load (fonts, late JS). |
| `--timeout MS` | `60000` | Navigation timeout. |
| `--idle-timeout MS` | `12000` | Maximum wait for `load`/`networkidle` after the DOM is ready; on expiry the capture proceeds with a warning. |
| `--no-scroll` | off | Disable auto-scroll (no lazy-load triggering). |
| `--neutralize-fixed` | off | Convert `fixed`/`sticky` elements to `absolute` so headers don't repeat down the page. Stitch mode always applies it. |
| `--hide CSS` | none | Hide matching elements (cookie banners, modals). Repeatable. |
| `--dark` | off | Request the site's dark color scheme. |
| `--user-agent UA` | Chromium default | Override the User-Agent. |
| `--stitch` | off | Force scroll-and-stitch. Without it, a full-page capture switches to stitch automatically when the page is taller than 15 000 CSS px. |
| `--headed` | off | Run with a visible browser window (debugging). |

`snapshot --help` prints the same list from the argument parser.

## Honest limitations

A generic tool cannot defeat site-specific conditions. Known failure modes:

- **Anti-bot / WAF** (Cloudflare challenge, CAPTCHA) — may block headless
  Chromium. A real `--user-agent` sometimes helps; often it won't.
- **Auth walls** — this tool does not log in. Pages behind a session return the
  login screen. (Cookie/session injection would be a deliberate extension.)
- **Infinite scroll** — auto-scroll stops when height stabilizes; a truly
  endless feed has no "full page" to capture.
- **`networkidle` hangs** — sites with persistent sockets/analytics never go
  idle; the tool loads the DOM first, then waits for idle only up to
  `--idle-timeout` (12 s) before proceeding, so it never stalls for the full
  navigation timeout.
- **Canvas/WebGL/video** — captured as rendered at the moment of the shot.

If a target URL matters, open the output and confirm it visually.
