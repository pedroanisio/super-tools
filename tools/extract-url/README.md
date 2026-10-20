# extract-url

Part of [super-tools](../../README.md).

Extract a URL's **readable article text** as provenance-stamped plain text.

The text counterpart to the other web tools:

| Tool | Captures |
|---|---|
| `snapshot` | a picture of a page |
| `page-archive` | the full rendered DOM + every asset, offline |
| **`extract-url`** | the readable content — the article body as text |

## Usage

<!-- readme-example: skip: talks to the network -->
```sh
extract-url https://example.com/some-article          # -> var/out/extract-url/<run-id>/some-article.txt
extract-url URL -o article.txt                         # write to a chosen path
extract-url URL --stdout | less                        # text straight to stdout
extract-url URL --no-render                            # HTTP sources only (no Chrome)
extract-url URL --no-header                            # body text without the PROVENANCE header
```

The produced **path** is printed on stdout (so `extract-url URL` is pipe-friendly);
`--stdout` prints the **text** instead. The default file name is the last segment
of the URL path with its extension replaced by `.txt` (or the host name with dots
turned into underscores when the path is empty). `-o` creates missing parent
directories. Diagnostics go to stderr.

## Options

| Flag | Default | Meaning |
|---|---|---|
| `URL` | (required) | Target URL, including the scheme. |
| `-o`, `--output PATH` | `var/out/extract-url/<run-id>/<name>.txt` | Write the text here. |
| `--no-render` | off | Skip the headless-Chrome source; use the HTTP sources only. |
| `--no-header` | off | Omit the `PROVENANCE` header (body text only). |
| `--stdout` | off | Write the text to stdout instead of a file. |

`extract-url -h` or `--help` shows the manpage (`st-man extract-url`).

## How it gets through

It tries several sources in order and stops at the first that yields text, so it
succeeds where a plain GET is blocked:

1. **MSN content API** — only for msn.com article URLs (`.../ar-<id>`). msn.com
   articles are consent-walled JS SPAs; the `assets.msn.com` API returns clean
   article JSON (title, author, body).
2. **requests + trafilatura** — fetch with a rotating real-browser User-Agent
   (`fake-useragent`, with a fixed Chrome/Linux UA when its data is unavailable)
   and full browser headers, then trafilatura main-content extraction. Up to three
   attempts, each with a fresh UA, on a request error or an "Access Denied" bot
   wall.
3. **headless Chrome render** (skipped with `--no-render`) — Playwright launches
   the system Google Chrome (`channel="chrome"`) and, if that channel is not
   available, Playwright's bundled Chromium, for JS-heavy or bot-walled pages
   (e.g. Akamai 403, paywall 402), then trafilatura. Navigation is capped at 30 s
   and the network-idle wait at 8 s, so a page that never goes idle (a looping
   bot-challenge) cannot hang the render.

Within sources 2 and 3, when trafilatura returns fewer than 200 characters, the
tool falls back to all visible text of the page (BeautifulSoup, without
`script`, `style` and `noscript`). A source whose text is still under 200
characters counts as a failure, and the next source is tried.

In MSN API output, affiliate and sponsored blocks of the article body are wrapped
in `[AD]...[/AD]`. Every output leads with a `PROVENANCE` header: source and
final URL, domain, title, author(s), provider, original source, published date
(the last five from the MSN API), retrieval time, run id, the method that
succeeded, HTTP status, the fallback chain, User-Agent, the extractor
(`extract-url (trafilatura)`), character count, the number of `[AD]` blocks, and
a SHA-256 of the text. Empty fields are left out.

## Requirements

<!-- readme-example: skip: installs packages -->
```sh
pip install -r requirements.txt          # into the tool-local .venv
```

The launcher runs `tools/extract-url/.venv/bin/python` when it exists, else
`python3`. The render source needs Playwright and either the system Google
Chrome or Playwright's Chromium (`playwright install chromium`). When Playwright
is not installed the render is skipped; when no browser can be launched, the
render fails and is recorded in the log. Either way the HTTP sources still run
(`--no-render` makes that explicit).

## Environment

The launcher exports `ST_ROOT`, `ST_VAR` (default `var/`) and `ST_RUN_ID`. The
tool reads `ST_VAR` and `ST_RUN_ID` for the default output path and
`ST_LOG_LEVEL` (`debug`, `info`, `warn`, `error`; default `info`) for the
stderr log level. The launcher does not set `ST_LOG_LEVEL`.

## Exit status

`0` when text was extracted; `1` when a dependency from `requirements.txt`
cannot be imported (reported after argument parsing, so bad usage is still `2`)
or on an unexpected error such as an unwritable output path; `2` for a usage
error (bad option, missing argument, invalid value); `3` when no source yielded
text; `130` when interrupted.

## Notes

A generic extractor can't be perfect: hard paywalls may yield only a teaser,
aggressive bot protection can still win, and trafilatura may trim trailing
reference/footnote sections. The `PROVENANCE` header records exactly which path
produced the text so a thin or surprising result is explainable. Verify anything
that matters.
