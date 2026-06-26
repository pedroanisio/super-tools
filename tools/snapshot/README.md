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

Capture a **complete, high-resolution, full-page** snapshot of any URL.

## Install

```bash
pip install -r requirements.txt   # playwright + pillow
playwright install chromium
```

`playwright install chromium` downloads the browser binary (~150 MB). On a bare
Linux host you may also need system libraries: `playwright install-deps chromium`.

## Usage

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
| Very tall pages | Stitch fallback (scroll + tile + Pillow) past ~16 384 px | Stitch path produces 2560 × 8600 px |

## Key options

- `--scale` — device scale factor. `2` = retina, `3` = sharper/larger files.
- `--width` — viewport width in CSS pixels (default 1280).
- `--stitch` — force scroll-and-stitch (auto-engages above ~15 000 px).
- `--neutralize-fixed` — convert `fixed`/`sticky` elements to `absolute` so
  headers don't repeat down the page (mandatory inside stitch mode).
- `--hide "CSS"` — hide elements (cookie banners, modals); repeatable.
- `--wait-until` — `networkidle` (default) / `load` / `domcontentloaded`.
- `--idle-timeout` — max ms to wait for `networkidle`/`load` after the DOM is
  ready before giving up and proceeding (default 12 000). Caps the cost of
  never-idle sites instead of burning the full `--timeout`.
- `--dark` — request the site's dark color scheme.
- `--viewport-only` — capture just the visible viewport.

`snapshot --help` lists everything.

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
