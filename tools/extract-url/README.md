# extract-url

Extract a URL's **readable article text** as provenance-stamped plain text.

The text counterpart to the other web tools:

| Tool | Captures |
|---|---|
| `snapshot` | a picture of a page |
| `page-archive` | the full rendered DOM + every asset, offline |
| **`extract-url`** | the readable content — the article body as text |

## Usage

```sh
extract-url https://example.com/some-article          # -> var/out/extract-url/<run-id>/some-article.txt
extract-url URL -o article.txt                         # write to a chosen path
extract-url URL --stdout | less                        # text straight to stdout
extract-url URL --no-render                            # HTTP sources only (no Chrome)
extract-url URL --no-header                            # body text without the PROVENANCE header
```

The produced **path** is printed on stdout (so `extract-url URL` is pipe-friendly);
`--stdout` prints the **text** instead. Diagnostics go to stderr (`ST_LOG_LEVEL`).

## How it gets through

It tries several sources in order and stops at the first that yields text, so it
succeeds where a plain GET is blocked:

1. **MSN content API** — msn.com articles are consent-walled JS SPAs; the
   `assets.msn.com` API returns clean article JSON (title, author, body).
2. **requests + trafilatura** — fetch with a rotating real-browser User-Agent
   (`fake-useragent`) and full browser headers, then trafilatura main-content
   extraction. Retries with a fresh UA on a bot wall.
3. **headless Chrome render** — Playwright drives the system Google Chrome
   (`channel="chrome"`, no Chromium download) for JS-heavy or bot-walled pages
   (e.g. Akamai 403, paywall 402), then trafilatura. Waits are bounded, so a
   page that never goes idle (a looping bot-challenge) can't hang the render.
4. **BeautifulSoup fallback** — all visible text if extraction comes up short.

Affiliate / sponsored blocks in the body are wrapped in `[AD]...[/AD]`. Every
output leads with a `PROVENANCE` header: source/final URL, the method that
succeeded, HTTP status, the full fallback chain, char count, and a SHA-256 of the
text.

## Requirements

```sh
pip install -r requirements.txt          # into the tool-local .venv
```

The Chrome fallback uses Playwright over the **system Google Chrome** (no browser
download). Without Playwright or a Chrome, the render is skipped and the tool
still runs the HTTP sources (`--no-render` makes that explicit).

## Notes

A generic extractor can't be perfect: hard paywalls may yield only a teaser,
aggressive bot protection can still win, and trafilatura may trim trailing
reference/footnote sections. The `PROVENANCE` header records exactly which path
produced the text so a thin or surprising result is explainable. Verify anything
that matters.
