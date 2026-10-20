# notebook-dl

Part of [super-tools](../../README.md).

Back up your **Google NotebookLM** notebooks to local files — source full text,
notes, chat history, and (opt-in) generated artifacts.

<!-- readme-example: skip: needs a Google login and talks to the network -->
```sh
notebook-dl --login                       # one-time Google auth (opens a browser)
notebook-dl --list                        # what do I have?
notebook-dl --all -o ~/vault/notebooklm   # REAL backup: everything, into a vault
notebook-dl                               # text only -> var/out/notebook-dl/<run-id>/
notebook-dl "Thesis" --all                # one notebook, everything
notebook-dl --list --json | jq -r '.[].title'
```

Read-only by design: it lists and downloads, and never creates, edits or deletes
anything in your account.

> **Use `--all` for a backup.** By default a run fetches only *text* — the audio
> and video overviews are opt-in because they're big, and in a typical account
> they are the overwhelming majority of the bytes. A default run on a 125-notebook
> account pulled 102 MB of text and left 709 artifacts (~2 GB) behind. It tells
> you when it does this, but `--all` is what you actually want.

## What can and cannot be recovered

Sources are saved as their **extracted text**. NotebookLM has no API to download a
source's stored file, so an original is recoverable only if the source came from a
URL — `--originals` re-fetches those from the web. **A PDF you uploaded from disk
has no URL and cannot be pulled back out**; its text is all you get. Keep your own
copies of anything you upload.

## Why this exists (and the catch)

Google ships **no public API for consumer NotebookLM**. The official API is
[NotebookLM Enterprise](https://docs.cloud.google.com/gemini/enterprise/notebooklm-enterprise/docs/api-notebooks)
only — gated behind Gemini Enterprise, unusable with a personal account.

So this tool drives the same **private RPC endpoints the web UI itself calls**,
via the unofficial [`notebooklm-py`](https://github.com/teng-lin/notebooklm-py)
library, authenticated with your own Google session. That means:

- **It can break without warning.** The endpoints are private and unversioned.
  When a run suddenly starts failing, the fix is almost always a newer client:
  `python3 tools/notebook-dl/deps.py --upgrade`.
- **It's your session, not a token.** Auth is a browser login (or an import of
  the cookies your browser already has), cached under `~/.notebooklm/`.
- **It's outside Google's blessed path.** Fine for pulling your own content out;
  don't point it at anything you don't own.

## Auth

NotebookLM auth is a Google **session**, not an API token — so there is no
copy/paste URL and no code to paste back from a browser. You authenticate once
and the session is cached under `~/.notebooklm/`, then refreshed automatically.

<!-- readme-example: skip: needs a Google login and a browser -->
```sh
notebook-dl --login              # does the right thing for the machine you're on
```

**On a desktop** that opens a browser and you sign in normally.

**Over SSH / with no `$DISPLAY`** a browser cannot be shown — and a *headless*
Chromium is no help either, since Google's sign-in page is exactly what it blocks.
So `--login` instead **imports the session from a browser on that host** which is
already signed in to Google. No display, no browser launch:

<!-- readme-example: skip: needs a Google login and a browser -->
```sh
notebook-dl --login                          # auto-detects a signed-in browser
notebook-dl --login-from firefox             # or name it explicitly
notebook-dl --login-from chrome --account me@gmail.com   # pick the account
```

Check what's importable before committing to it (read-only):

<!-- readme-example: skip: needs the tool-local venv and a signed-in browser profile -->
```sh
tools/notebook-dl/.venv/bin/notebooklm auth inspect --browser firefox
```

If **no** local browser is signed in, `--login` says so and gives you three ways
out: log into Google in a browser on that host and re-run; forward a display
(`ssh -X`, or `DISPLAY=:1 notebook-dl --login` at the machine's own desktop); or
log in on your laptop and copy the session file across:

<!-- readme-example: skip: copies credentials to a remote server -->
```sh
scp ~/.notebooklm/profiles/default/storage_state.json \
    server:~/.notebooklm/profiles/default/storage_state.json
```

Several Google accounts are handled with profiles: `notebook-dl -p work --list`.

## Dependencies — the `deps.py` sidecar

Everything lives in a tool-local, git-ignored `.venv`. [`deps.py`](deps.py)
checks the host and installs what's missing. It is **idempotent** — every step
checks before acting, so re-running is a no-op.

<!-- readme-example: skip: creates a venv and installs packages and a browser -->
```sh
python3 tools/notebook-dl/deps.py              # venv + notebooklm-py + chromium
python3 tools/notebook-dl/deps.py --no-browser # skip chromium (cookie-import auth)
python3 tools/notebook-dl/deps.py --check      # report only (exit 0 = ready)
python3 tools/notebook-dl/deps.py --login      # ensure deps, then sign in
python3 tools/notebook-dl/deps.py --upgrade    # newest client (when endpoints move)
```

## What you get

One directory per notebook, plus a manifest for the run:

```text
<out>/
  manifest.json                  one record per notebook + run stats
  <title-slug>-<id8>/
    notebook.json                id, title, created_at, counts
    sources/_index.json          every source's metadata
    sources/01-<slug>.md         each source's FULL TEXT, with a YAML header
    sources/originals/01-<slug>.pdf  original file from the source URL (--originals)
    notes/_index.json            every note's metadata            (not with --no-notes)
    notes/01-<slug>.md           each note's content
    chat.md, chat.json           conversation history, when there is one (--chat)
    artifacts/_index.json        every artifact's metadata
    artifacts/audio-<slug>.mp3   audio, video, reports, quizzes… (--artifacts)
```

Numbered files are zero-padded to at least two digits. `--no-sources` still
writes `sources/_index.json`. `--originals` saves only sources whose URL starts
with `http`: a PDF as `.pdf`, a web page as `.html`, any other kind as `.bin`,
and a YouTube source as a `.url` file holding the link (fetch the media with
`media-dl`). Artifacts are named `<kind>-<slug>.<ext>`, where the kind is
`audio`, `video`, `report`, `quiz`, `flashcards`, `mind_map`, `infographic`,
`slide_deck` or `data_table`; artifacts of any other kind, or not yet
completed, are skipped.

Exported markdown carries a small YAML front-matter block (title, source id, url,
kind), so the files drop straight into a vault or a RAG pipeline.

Artifacts are **off by default** — audio and video overviews are big. `--artifacts`
pulls them, mapping each kind to its natural format (audio→mp3, video→mp4,
report→md, quiz/flashcards/mind-map→json, slide-deck→pdf, infographic→png,
data-table→csv).

## Incremental by default

A file that already exists and is non-empty is left alone, so a second run only
fetches what's new — cheap enough to cron against a fixed directory:

<!-- readme-example: skip: needs a Google login and talks to the network -->
```sh
notebook-dl -o ~/vault/notebooklm     # today: full pull
notebook-dl -o ~/vault/notebooklm     # tomorrow: only the new stuff
notebook-dl -o ~/vault/notebooklm --force   # redo everything
```

## Options

| Flag | Default | Meaning |
|---|---|---|
| `NOTEBOOK...` | every notebook | Notebook id prefix or title substring (case-insensitive); repeatable. Also filters `--list`. |
| `-o`, `--output-dir DIR` | `var/out/notebook-dl/<run-id>` | Output root. |
| `--list` | off | List notebooks (`<id8>  <created>  <N> src  <title>`) and exit. |
| `--json` | off | With `--list`, the notebook array as JSON; otherwise the run manifest instead of the path. |
| `--login` | off | Authenticate with Google, then exit (see Auth). |
| `--login-from BROWSER` | none | Import the session from this browser instead of launching one; implies `--login`. |
| `--account EMAIL` | none | With `--login`, which signed-in Google account to import. |
| `--all` | off | Turns on `--artifacts`, `--originals` and `--chat`. |
| `--no-sources` | off | Skip source full text (`sources/_index.json` is still written). |
| `--no-notes` | off | Skip notes entirely. |
| `--artifacts` | off | Also download generated artifacts. |
| `--originals` | off | Also re-fetch each URL-backed source's original file. |
| `--chat` | off | Also save the chat history. |
| `-f`, `--format FMT` | `markdown` | Source text format: `markdown` or `text`. |
| `-j`, `--concurrency N` | `8` | Parallel fetches per notebook. |
| `--force` | off | Re-download files that already exist. |
| `-p`, `--profile NAME` | notebooklm-py default | Auth profile, for several Google accounts. |

`notebook-dl -h` or `--help` shows the manpage (`st-man notebook-dl`).

With neither `$DISPLAY` nor `$WAYLAND_DISPLAY` set, `--login` looks for a
signed-in Google account in these browsers, in order: firefox, chrome,
chromium, brave, edge, vivaldi, opera.

## Conventions

Follows the repo's rules: diagnostics → stderr, data → stdout (the run manifest
with `--json`, else the output path), output run-stamped under
`var/out/notebook-dl/<run-id>/` unless `-o` says otherwise. The launcher
exports `ST_ROOT`, `ST_VAR` and `ST_RUN_ID` and runs
`tools/notebook-dl/.venv/bin/python` when it exists, else `python3`.
`ST_LOG_LEVEL` (`debug`, `info`, `warn`, `error`; default `info`) sets the log
level; the launcher does not set it.

<!-- readme-example: skip: needs a Google login and talks to the network -->
```sh
ST_LOG_LEVEL=debug notebook-dl        # verbose
cd "$(notebook-dl)"                   # stdout is the path it wrote
notebook-dl --json | jq '.stats'      # machine-readable run summary
```

## Exit status

- `0`: the run finished. Individual sources, notes, originals or artifacts that
  failed are counted in `stats.failed` of the manifest and logged, but do not
  change the exit status as long as at least one notebook was exported.
- `1`: `notebooklm-py` is not installed; no notebook is selected; every selected
  notebook failed; or the run was interrupted.
- `2`: usage error (bad option, missing argument, invalid value).
- `3`: not authenticated, or the stored session was rejected (run
  `notebook-dl --login`); `--login` with no display found no signed-in browser;
  or the login command returned status 2.
- With `--login` or `--login-from`: the exit status of the `notebooklm login`
  command it runs, with status `2` mapped to `3`.

## See also

`media-dl` (download media from the web) · `page-archive` (archive a web page) ·
`st-man notebook-dl` (full manpage)
