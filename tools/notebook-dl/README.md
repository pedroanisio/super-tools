# notebook-dl

Back up your **Google NotebookLM** notebooks to local files — source full text,
notes, chat history, and (opt-in) generated artifacts.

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

```sh
notebook-dl --login              # does the right thing for the machine you're on
```

**On a desktop** that opens a browser and you sign in normally.

**Over SSH / with no `$DISPLAY`** a browser cannot be shown — and a *headless*
Chromium is no help either, since Google's sign-in page is exactly what it blocks.
So `--login` instead **imports the session from a browser on that host** which is
already signed in to Google. No display, no browser launch:

```sh
notebook-dl --login                          # auto-detects a signed-in browser
notebook-dl --login-from firefox             # or name it explicitly
notebook-dl --login-from chrome --account me@gmail.com   # pick the account
```

Check what's importable before committing to it (read-only):

```sh
tools/notebook-dl/.venv/bin/notebooklm auth inspect --browser firefox
```

If **no** local browser is signed in, `--login` says so and gives you three ways
out: log into Google in a browser on that host and re-run; forward a display
(`ssh -X`, or `DISPLAY=:1 notebook-dl --login` at the machine's own desktop); or
log in on your laptop and copy the session file across:

```sh
scp ~/.notebooklm/profiles/default/storage_state.json \
    server:~/.notebooklm/profiles/default/storage_state.json
```

Several Google accounts are handled with profiles: `notebook-dl -p work --list`.

## Dependencies — the `deps.py` sidecar

Everything lives in a tool-local, git-ignored `.venv`. [`deps.py`](deps.py)
checks the host and installs what's missing. It is **idempotent** — every step
checks before acting, so re-running is a no-op.

```sh
python3 tools/notebook-dl/deps.py              # venv + notebooklm-py + chromium
python3 tools/notebook-dl/deps.py --no-browser # skip chromium (cookie-import auth)
python3 tools/notebook-dl/deps.py --check      # report only (exit 0 = ready)
python3 tools/notebook-dl/deps.py --login      # ensure deps, then sign in
python3 tools/notebook-dl/deps.py --upgrade    # newest client (when endpoints move)
```

## What you get

One directory per notebook, plus a manifest for the run:

```
<out>/
  manifest.json                  one record per notebook + run stats
  <title-slug>-<id8>/
    notebook.json                id, title, created_at, counts
    sources/_index.json          every source's metadata
    sources/01-<slug>.md         each source's FULL TEXT, with a YAML header
    notes/_index.json            every note's metadata
    notes/01-<slug>.md           each note's content
    chat.md, chat.json           conversation history            (--chat)
    artifacts/_index.json        every artifact's metadata
    artifacts/audio-<slug>.mp3   audio, video, reports, quizzes… (--artifacts)
```

Exported markdown carries a small YAML front-matter block (title, source id, url,
kind), so the files drop straight into a vault or a RAG pipeline.

Artifacts are **off by default** — audio and video overviews are big. `--artifacts`
pulls them, mapping each kind to its natural format (audio→mp3, video→mp4,
report→md, quiz/flashcards/mind-map→json, slide-deck→pdf, infographic→png,
data-table→csv).

## Incremental by default

A file that already exists and is non-empty is left alone, so a second run only
fetches what's new — cheap enough to cron against a fixed directory:

```sh
notebook-dl -o ~/vault/notebooklm     # today: full pull
notebook-dl -o ~/vault/notebooklm     # tomorrow: only the new stuff
notebook-dl -o ~/vault/notebooklm --force   # redo everything
```

## Conventions

Follows the repo's rules: diagnostics → stderr (`ST_LOG_LEVEL`), data → stdout
(the run manifest with `--json`, else the output path), output run-stamped under
`var/out/notebook-dl/<run-id>/` unless `-o` says otherwise.

```sh
ST_LOG_LEVEL=debug notebook-dl        # verbose
cd "$(notebook-dl)"                   # stdout is the path it wrote
notebook-dl --json | jq '.stats'      # machine-readable run summary
```

Exit status: `0` ok · `1` error · `2` not authenticated (run `notebook-dl --login`).

## See also

`media-dl` (download media from the web) · `page-archive` (archive a web page) ·
`st-man notebook-dl` (full manpage)
