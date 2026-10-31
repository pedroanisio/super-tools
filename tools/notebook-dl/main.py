#!/usr/bin/env python3
"""Back up your Google NotebookLM notebooks to local files.

Google ships no public API for consumer NotebookLM, so this drives the same
private RPC endpoints the web UI uses, via the unofficial `notebooklm-py`
library, authenticated with your own browser session (see `notebook-dl --login`).

It is a *reader*: it lists your notebooks and mirrors each one to disk — source
full text, notes, chat history, and (opt-in) generated artifacts. It never
creates, mutates or deletes anything in your account.

Re-running is cheap: an export skips files it already wrote (--force redoes them),
so this works as an incremental backup you can cron.
"""

# MANPAGE >>>
# NAME
#     notebook-dl — back up Google NotebookLM notebooks (sources, notes, artifacts) to disk
# NEEDS
#     binary: python3; notebooklm-py; browser for login; credential: Google browser session; service: NotebookLM.
# SYNOPSIS
#     notebook-dl [NOTEBOOK...] [-o DIR] [--list] [--json]
#                 [--login] [--login-from BROWSER] [--account EMAIL]
#                 [--no-sources] [--no-notes] [--artifacts] [--originals]
#                 [--chat] [--all]
#                 [-f text|markdown] [-j N] [--force] [-p PROFILE]
# DESCRIPTION
#     Mirrors your NotebookLM content to local files. With no NOTEBOOK argument
#     it exports every notebook you own; otherwise each NOTEBOOK is matched
#     against notebook ids (prefix) and titles (case-insensitive substring).
#
#     NotebookLM has no public API for personal accounts. This tool talks to the
#     web app's internal RPC endpoints through the unofficial notebooklm-py
#     library, reusing your Google login. Because the endpoints are private,
#     Google can change them without notice — if a run starts failing, upgrade
#     notebooklm-py (deps.py --upgrade).
#
#     Read-only by design: it never creates, edits or deletes anything remotely.
# LIMITS — what a backup does and does not capture
#     Sources are saved as their EXTRACTED TEXT. NotebookLM exposes no API to
#     download a source's stored file, so the original is recoverable only when
#     the source came from a URL (--originals re-fetches it from the web). A PDF
#     you uploaded from disk has no URL and CANNOT be pulled back out — its text
#     is all you get. Keep your own copies of anything you upload.
#
#     Artifacts (audio and video overviews, slide decks, infographics) are off by
#     default because they are big — and they are typically the large majority of
#     the bytes in an account. A run that skips them says so, loudly. --all turns
#     everything on and is the right flag for a backup.
# AUTHENTICATION
#     Auth is a Google *session*, not an API token — so there is no code to paste
#     back from a browser. Authenticate once with --login; the session is cached
#     under ~/.notebooklm/ and refreshed automatically thereafter.
#
#     On a desktop, --login opens a browser and you sign in normally.
#
#     Headless (over SSH, no $DISPLAY) a browser cannot be shown, so --login
#     instead IMPORTS the session from a browser on this host that is already
#     signed in to Google — no display, no browser launch. Choose the source
#     explicitly with --login-from firefox|chrome|brave|edge, and the account
#     with --account EMAIL when several are signed in.
#
#     If no local browser is signed in, --login says so and offers the ways out:
#     log into Google in a browser here; forward a display (ssh -X, or DISPLAY=:1
#     at the machine's own desktop); or copy ~/.notebooklm/.../storage_state.json
#     over from a machine where you did log in.
#
#     Each notebook becomes a directory:
#
#         <out>/<title-slug>-<id8>/
#             notebook.json          id, title, created_at, counts
#             sources/_index.json    every source's metadata
#             sources/NNN-<slug>.md  each source's FULL TEXT (front-mattered)
#             sources/originals/NNN-<slug>.pdf|html|url|bin    (--originals)
#             notes/_index.json      every note's metadata
#             notes/NNN-<slug>.md    each note's content
#             chat.md, chat.json     conversation history      (--chat)
#             artifacts/<kind>-<slug>.<ext>  audio/video/report… (--artifacts)
#         <out>/manifest.json        one record per notebook + run stats
#
#     Runs are incremental: a file that already exists and is non-empty is left
#     alone, so a re-run only fetches what is new. --force re-downloads all.
# OPTIONS
#     NOTEBOOK             notebook id prefix or title substring (repeatable);
#                          default: every notebook
#     -o, --output-dir DIR output root (default: var/out/notebook-dl/<run-id>)
#     --list               list notebooks and exit (no download)
#     --json               machine-readable output on stdout (with --list: the
#                          notebook array; otherwise: the run manifest)
#     --login              authenticate with Google, then exit (see AUTHENTICATION)
#     --login-from BROWSER import the session from firefox|chrome|brave|edge|…
#                          instead of launching a browser (needs no display)
#     --account EMAIL      with --login, which signed-in Google account to import
#     --all                EVERYTHING: sources + notes + artifacts + originals +
#                          chat. This is what you want for a real backup.
#     --no-sources         skip source full text (metadata is still written)
#     --no-notes           skip notes
#     --artifacts          also download generated artifacts (audio/video/slides —
#                          usually MOST of the bytes; off by default as they are big)
#     --originals          also re-fetch each source's original file from its URL
#                          (PDFs, web pages); see LIMITS below
#     --chat               also save the notebook's chat history
#     -f, --format FMT     source text format: markdown (default) or text
#     -j, --concurrency N  parallel fetches per notebook (default 8)
#     --force              re-download files that already exist
#     -p, --profile NAME   notebooklm-py auth profile (for multiple accounts)
#     -h, --help           show this manpage
# EXAMPLES
#     notebook-dl --login                  # one-time Google auth (browser, or
#                                          # over SSH: import a local session)
#     notebook-dl --login-from firefox     # headless: take Firefox's session
#     notebook-dl --list                   # what do I have?
#     notebook-dl                          # all notebooks, text only -> var/out/…
#     notebook-dl --all -o ~/vault/notebooklm  # full backup into a vault
#     notebook-dl "Thesis" --artifacts     # one notebook, with its audio/video
#     notebook-dl --list --json | jq -r '.[].title'
# EXIT STATUS
#     0  ok, including runs where some items failed but at least one notebook
#        was exported (failures are counted in the manifest's stats.failed)
#     1  notebooklm-py missing, no notebook selected, every notebook failed,
#        or interrupted
#     2  usage error (bad option, missing argument, invalid value)
#     3  not authenticated or session rejected (run: notebook-dl --login),
#        no signed-in browser found by --login, or login child status 2
#     With --login/--login-from: other `notebooklm login` statuses pass through.
# ENVIRONMENT
#     ST_ROOT, ST_VAR, ST_RUN_ID — exported by the launcher; ST_VAR and ST_RUN_ID
#     set the default output directory. ST_LOG_LEVEL (debug|info|warn|error,
#     default info) sets the stderr log level; the launcher does not set it.
#     DISPLAY / WAYLAND_DISPLAY — when neither is set, --login imports a session
#     from a local browser instead of launching one.
#     Auth/session state lives in ~/.notebooklm/ (managed by notebooklm-py).
# KEYWORDS
#     notebooklm notebook google backup export download sources notes archive
#     mirror vault rag research gemini scrape
# SEE ALSO
#     deps.py - media-dl - page-archive - st-man
# MANPAGE <<<

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import subprocess
import sys
from dataclasses import fields, is_dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path

# ---------------------------------------------------------------------------
# super-tools runtime: var/ output, per-run id, stderr logging.
# ST_VAR / ST_RUN_ID are set by the launcher; fall back for direct invocation.
# ---------------------------------------------------------------------------
TOOL = "notebook-dl"
HERE = Path(__file__).resolve().parent
VAR = Path(os.environ.get("ST_VAR") or Path(__file__).resolve().parents[2] / "var")
RUN_ID = os.environ.get("ST_RUN_ID") or (
    datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + os.urandom(3).hex()
)
os.environ["ST_RUN_ID"] = RUN_ID  # share the id with any child processes

logging.basicConfig(
    level=os.environ.get("ST_LOG_LEVEL", "info").upper(),
    format="%(levelname)s " + TOOL + ": %(message)s",
    stream=sys.stderr,
)
log = logging.getLogger(TOOL)

# notebooklm-py is noisy at INFO; let our own logs carry the story.
logging.getLogger("notebooklm").setLevel(logging.WARNING)

LOGIN_HINT = (
    "not authenticated. Run:  notebook-dl --login\n"
    "  On a desktop that opens a browser for Google sign-in. Over SSH / with no\n"
    "  $DISPLAY it instead imports the session from a browser you are already\n"
    "  logged into (pick one explicitly with --login-from firefox|chrome|...)."
)

# Where each browser keeps the cookie store rookiepy reads. Presence of the
# directory is only a hint that the browser exists — `auth inspect` decides
# whether a Google account is actually signed in there.
COOKIE_BROWSERS: dict[str, tuple[str, ...]] = {
    "firefox": (".mozilla/firefox", "snap/firefox/common/.mozilla/firefox"),
    "chrome": (".config/google-chrome",),
    "chromium": (".config/chromium",),
    "brave": (".config/BraveSoftware/Brave-Browser",),
    "edge": (".config/microsoft-edge",),
    "vivaldi": (".config/vivaldi",),
    "opera": (".config/opera",),
}

# artifact kind -> (file extension, ArtifactsAPI download method name)
ARTIFACT_DOWNLOADS: dict[str, tuple[str, str]] = {
    "audio": ("mp3", "download_audio"),
    "video": ("mp4", "download_video"),
    "report": ("md", "download_report"),
    "quiz": ("json", "download_quiz"),
    "flashcards": ("json", "download_flashcards"),
    "mind_map": ("json", "download_mind_map"),
    "infographic": ("png", "download_infographic"),
    "slide_deck": ("pdf", "download_slide_deck"),
    "data_table": ("csv", "download_data_table"),
}


def run_out_dir() -> Path:
    """Created, run-stamped output dir: var/out/notebook-dl/<run-id>/."""
    d = VAR / "out" / TOOL / RUN_ID
    d.mkdir(parents=True, exist_ok=True)
    return d


def slug(text: str, limit: int = 60) -> str:
    """Filesystem-safe, readable stem from a title."""
    s = re.sub(r"[^\w\s-]", "", (text or "").strip().lower())
    s = re.sub(r"[\s_-]+", "-", s).strip("-")
    return s[:limit] or "untitled"


def jsonable(obj):
    """Serialize notebooklm's dataclasses (datetimes, enums, private fields)."""
    if is_dataclass(obj):
        out = {}
        for f in fields(obj):
            if f.name.startswith("_"):
                continue  # private type codes; the public .kind property covers them
            out[f.name] = jsonable(getattr(obj, f.name))
        for prop in ("kind", "status_str"):  # public views over the private codes
            if hasattr(type(obj), prop):
                try:
                    out[prop] = jsonable(getattr(obj, prop))
                except Exception:  # noqa: BLE001 - a property we don't need must not kill the run
                    pass
        return out
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, (list, tuple)):
        return [jsonable(x) for x in obj]
    if isinstance(obj, dict):
        return {str(k): jsonable(v) for k, v in obj.items()}
    if isinstance(obj, Enum):
        # str(SourceType.PASTED_TEXT) is "SourceType.PASTED_TEXT"; we want the value.
        return jsonable(obj.value)
    if isinstance(obj, (str, int, float, bool)) or obj is None:
        return obj
    return str(obj)


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(jsonable(data), indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8")


def have(path: Path, force: bool) -> bool:
    """True when path is already a non-empty file we should not redo."""
    return not force and path.is_file() and path.stat().st_size > 0


def front_matter(**kv) -> str:
    """A small YAML header so exported markdown is self-describing in a vault."""
    lines = ["---"]
    for k, v in kv.items():
        if v is None or v == "":
            continue
        s = str(v).replace('"', '\\"')
        lines.append(f'{k}: "{s}"')
    lines.append("---\n")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# auth
# ---------------------------------------------------------------------------

def venv_notebooklm() -> Path | None:
    """The notebooklm CLI inside this tool's venv (used for the login flow)."""
    exe = HERE / ".venv" / "bin" / "notebooklm"
    return exe if exe.is_file() and os.access(exe, os.X_OK) else None


def headless() -> bool:
    """No display => Playwright cannot open a headed browser (e.g. over SSH).

    A *headless* Chromium is no use either: Google's sign-in page is exactly
    what it blocks. So when there's no display we import an existing session
    instead of launching anything."""
    return not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def nb_cmd(profile: str | None) -> list[str]:
    exe = venv_notebooklm()
    cmd = [str(exe)] if exe else [sys.executable, "-m", "notebooklm"]
    if profile:
        cmd += ["--profile", profile]
    return cmd


def signed_in_accounts(browser: str, profile: str | None) -> list[str]:
    """Google accounts visible in `browser`'s cookie store. Read-only."""
    p = subprocess.run(
        nb_cmd(profile) + ["auth", "inspect", "--browser", browser, "--json"],
        capture_output=True, text=True,
    )
    if p.returncode != 0:
        return []
    try:
        data = json.loads(p.stdout)
    except json.JSONDecodeError:
        return []
    accounts = data.get("accounts", data) if isinstance(data, dict) else data
    emails = []
    for a in accounts if isinstance(accounts, list) else []:
        email = a.get("email") if isinstance(a, dict) else a
        if email:
            emails.append(email)
    return emails


def installed_browsers() -> list[str]:
    """Browsers whose cookie store exists on this host (order = preference)."""
    home = Path.home()
    return [name for name, dirs in COOKIE_BROWSERS.items()
            if any((home / d).is_dir() for d in dirs)]


def login_from_browser(browser: str, account: str | None, profile: str | None) -> int:
    """Import an existing Google session from a local browser. No display needed."""
    cmd = nb_cmd(profile) + ["login", "--browser-cookies", browser]
    if account:
        cmd += ["--account", account]
    log.info("importing Google session from %s%s", browser,
             f" ({account})" if account else "")
    code = subprocess.run(cmd).returncode
    return 3 if code == 2 else code


def no_session_anywhere() -> str:
    return (
        "no display, and no browser on this host has a signed-in Google account.\n"
        "  Three ways forward:\n"
        "    1. Log into Google in a browser HERE (e.g. firefox), then re-run "
        "notebook-dl --login.\n"
        "    2. Forward a display, then run the browser flow:\n"
        "         ssh -X ...        (or, at this machine's own desktop: DISPLAY=:1 notebook-dl --login)\n"
        "    3. Log in on your laptop, then copy the session file over:\n"
        "         scp ~/.notebooklm/profiles/default/storage_state.json \\\n"
        "             THIS_HOST:~/.notebooklm/profiles/default/storage_state.json"
    )


def do_login(profile: str | None, from_browser: str | None, account: str | None) -> int:
    """Log in the way this host actually allows.

    --login-from wins. Otherwise: a display means the normal browser flow; no
    display means we import the session from whichever local browser is signed
    into Google (which is the common case over SSH)."""
    if from_browser:
        return login_from_browser(from_browser, account, profile)

    if not headless():
        cmd = nb_cmd(profile) + ["login"]
        log.info("launching browser login (%s)", " ".join(cmd))
        code = subprocess.run(cmd).returncode
        return 3 if code == 2 else code

    log.info("no $DISPLAY — looking for a browser with a signed-in Google account")
    for browser in installed_browsers():
        emails = signed_in_accounts(browser, profile)
        if not emails:
            log.debug("%s: no signed-in Google account", browser)
            continue
        if len(emails) > 1 and not account:
            log.info("%s has several accounts: %s", browser, ", ".join(emails))
            log.info("pick one with:  notebook-dl --login --account EMAIL")
        return login_from_browser(browser, account or (emails[0] if emails else None), profile)

    log.error(no_session_anywhere())
    return 3


def authenticated(profile: str | None) -> bool:
    """True when a stored session exists. Cheap: a file check, no network."""
    try:
        from notebooklm.paths import get_storage_path

        path = Path(get_storage_path(profile=profile) if profile else get_storage_path())
        return path.is_file() and path.stat().st_size > 0
    except Exception:  # noqa: BLE001 - any failure here means "can't prove auth"
        return False


# ---------------------------------------------------------------------------
# export
# ---------------------------------------------------------------------------

async def save_sources(client, nb_id: str, dest: Path, args, stats: dict) -> list:
    sources = await client.sources.list(nb_id)
    write_json(dest / "sources" / "_index.json", sources)
    if args.no_sources or not sources:
        return sources

    sem = asyncio.Semaphore(args.concurrency)
    width = max(2, len(str(len(sources))))

    async def one(i: int, src) -> None:
        path = dest / "sources" / f"{str(i).zfill(width)}-{slug(src.title or src.id)}.md"
        if have(path, args.force):
            stats["skipped"] += 1
            return
        async with sem:
            try:
                ft = await client.sources.get_fulltext(
                    nb_id, src.id, output_format=args.format
                )
            except Exception as e:  # noqa: BLE001 - one bad source must not sink the notebook
                log.warning("source %.8s (%s): %s", src.id, src.title or "?", e)
                stats["failed"] += 1
                return
        header = front_matter(
            title=ft.title or src.title, source_id=src.id, url=ft.url or src.url,
            kind=jsonable(getattr(src, "kind", None)), notebook_id=nb_id,
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(header + "\n" + (ft.content or ""), encoding="utf-8")
        stats["sources"] += 1
        stats["chars"] += ft.char_count or len(ft.content or "")

    await asyncio.gather(*(one(i, s) for i, s in enumerate(sources, 1)))
    return sources


async def save_notes(client, nb_id: str, dest: Path, args, stats: dict) -> list:
    notes = await client.notes.list(nb_id)
    write_json(dest / "notes" / "_index.json", notes)
    width = max(2, len(str(len(notes) or 1)))
    for i, note in enumerate(notes, 1):
        path = dest / "notes" / f"{str(i).zfill(width)}-{slug(note.title or note.id)}.md"
        if have(path, args.force):
            stats["skipped"] += 1
            continue
        content = note.content
        if not content:  # list() can return stubs; fetch the body
            try:
                full = await client.notes.get(nb_id, note.id)
                content = full.content if full else ""
            except Exception as e:  # noqa: BLE001
                log.warning("note %.8s: %s", note.id, e)
                stats["failed"] += 1
                continue
        header = front_matter(title=note.title, note_id=note.id, notebook_id=nb_id)
        path.write_text(header + "\n" + (content or ""), encoding="utf-8")
        stats["notes"] += 1
    return notes


async def save_chat(client, nb_id: str, dest: Path, args, stats: dict) -> int:
    path = dest / "chat.md"
    if have(path, args.force):
        stats["skipped"] += 1
        return 0
    try:
        turns = await client.chat.get_history(nb_id)
    except Exception as e:  # noqa: BLE001
        log.warning("chat history: %s", e)
        return 0
    if not turns:
        return 0
    write_json(dest / "chat.json", [{"query": q, "answer": a} for q, a in turns])
    body = "\n\n".join(f"## {q}\n\n{a}" for q, a in turns)
    path.write_text(front_matter(title="Chat history", notebook_id=nb_id) + "\n" + body,
                    encoding="utf-8")
    stats["chat"] += len(turns)
    return len(turns)


async def save_originals(client, nb_id: str, sources: list, dest: Path, args,
                         stats: dict) -> None:
    """Re-fetch each source's ORIGINAL file from its URL.

    NotebookLM exposes no way to download a source's stored blob, so the only
    originals we can recover are the ones that came from a public URL (pdf,
    web_page, ...). Sources uploaded from disk have no URL and are simply not
    retrievable through the API — their extracted text is all there is."""
    import httpx

    targets = [s for s in sources if (s.url or "").startswith("http")]
    if not targets:
        return
    sem = asyncio.Semaphore(args.concurrency)
    width = max(2, len(str(len(sources))))
    index = {s.id: i for i, s in enumerate(sources, 1)}

    async def one(client_http, src) -> None:
        kind = jsonable(getattr(src, "kind", "")) or ""
        ext = {"pdf": "pdf", "web_page": "html", "youtube": "url"}.get(kind, "bin")
        stem = f"{str(index[src.id]).zfill(width)}-{slug(src.title or src.id)}"
        path = dest / "sources" / "originals" / f"{stem}.{ext}"
        if have(path, args.force):
            stats["skipped"] += 1
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        if kind == "youtube":  # the page is worthless; keep the link for media-dl
            path.write_text(src.url + "\n", encoding="utf-8")
            stats["originals"] += 1
            return
        async with sem:
            try:
                r = await client_http.get(src.url, follow_redirects=True, timeout=60)
                r.raise_for_status()
            except Exception as e:  # noqa: BLE001 - a dead link must not sink the run
                log.warning("original %.40s: %s", src.url, e)
                stats["failed"] += 1
                return
        path.write_bytes(r.content)
        stats["originals"] += 1

    async with httpx.AsyncClient(headers={"User-Agent": "notebook-dl/1.0"}) as http:
        await asyncio.gather(*(one(http, s) for s in targets))


async def save_artifacts(client, nb_id: str, dest: Path, args, stats: dict) -> list:
    artifacts = await client.artifacts.list(nb_id)
    write_json(dest / "artifacts" / "_index.json", artifacts)
    if not artifacts:
        return artifacts
    if not args.artifacts:
        # Never skip silently: these are the *big* files (audio/video), so a
        # backup that omits them must say so rather than report a clean run.
        stats["artifacts_available"] += len(artifacts)
        return artifacts

    for art in artifacts:
        kind = getattr(art, "kind", "unknown")
        spec = ARTIFACT_DOWNLOADS.get(kind)
        if spec is None:
            log.debug("artifact %.8s: no downloader for kind %r", art.id, kind)
            continue
        if not getattr(art, "is_completed", True):
            log.debug("artifact %.8s (%s): not completed, skipping", art.id, kind)
            continue
        ext, method = spec
        path = dest / "artifacts" / f"{kind}-{slug(art.title or art.id, 40)}.{ext}"
        if have(path, args.force):
            stats["skipped"] += 1
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            await getattr(client.artifacts, method)(nb_id, str(path), art.id)
        except Exception as e:  # noqa: BLE001 - artifacts expire / fail server-side
            log.warning("artifact %.8s (%s): %s", art.id, kind, e)
            stats["failed"] += 1
            continue
        stats["artifacts"] += 1
        log.info("  artifact: %s", path.name)
    return artifacts


async def export_notebook(client, nb, root: Path, args, stats: dict) -> dict:
    dest = root / f"{slug(nb.title)}-{nb.id[:8]}"
    dest.mkdir(parents=True, exist_ok=True)
    log.info("notebook %r (%d sources) -> %s", nb.title, nb.sources_count, dest.name)

    write_json(dest / "notebook.json", nb)
    sources = await save_sources(client, nb.id, dest, args, stats)
    if args.originals:
        await save_originals(client, nb.id, sources, dest, args, stats)
    else:
        stats["originals_available"] += sum(
            1 for s in sources if (s.url or "").startswith("http")
        )
    notes = await save_notes(client, nb.id, dest, args, stats) if not args.no_notes else []
    artifacts = await save_artifacts(client, nb.id, dest, args, stats)
    turns = await save_chat(client, nb.id, dest, args, stats) if args.chat else 0

    return {
        "id": nb.id,
        "title": nb.title,
        "dir": str(dest),
        "sources": len(sources),
        "notes": len(notes),
        "artifacts": len(artifacts),
        "chat_turns": turns,
    }


def select(notebooks: list, patterns: list[str]) -> list:
    """Match each pattern against id prefix, then title substring."""
    if not patterns:
        return notebooks
    chosen, seen = [], set()
    for pat in patterns:
        p = pat.lower()
        hits = [nb for nb in notebooks
                if nb.id.lower().startswith(p) or p in (nb.title or "").lower()]
        if not hits:
            log.warning("no notebook matches %r", pat)
        for nb in hits:
            if nb.id not in seen:
                seen.add(nb.id)
                chosen.append(nb)
    return chosen


async def run(args) -> int:
    from notebooklm import NotebookLMClient
    from notebooklm.exceptions import AuthError

    try:
        ctx = NotebookLMClient.from_storage(
            profile=args.profile, max_concurrent_rpcs=max(4, args.concurrency * 2)
        )
    except AuthError:
        log.error(LOGIN_HINT)
        return 3

    async with ctx as client:
        try:
            notebooks = await client.notebooks.list()
        except AuthError:
            log.error("session rejected — %s", LOGIN_HINT)
            return 3

        if args.list:
            targets = select(notebooks, args.notebooks)
            if args.json:
                print(json.dumps(jsonable(targets), indent=2, ensure_ascii=False))
            else:
                for nb in targets:
                    created = nb.created_at.date().isoformat() if nb.created_at else "-"
                    print(f"{nb.id[:8]}  {created}  {nb.sources_count:>3} src  {nb.title}")
            log.info("%d notebook(s)", len(targets))
            return 0

        targets = select(notebooks, args.notebooks)
        if not targets:
            log.error("nothing to export")
            return 1

        root = args.output_dir or run_out_dir()
        root.mkdir(parents=True, exist_ok=True)

        stats = dict.fromkeys(
            ("sources", "notes", "artifacts", "chat", "chars", "originals",
             "skipped", "failed", "artifacts_available", "originals_available"), 0
        )
        records = []
        for nb in targets:
            try:
                records.append(await export_notebook(client, nb, root, args, stats))
            except Exception as e:  # noqa: BLE001 - keep going through the other notebooks
                log.error("notebook %r failed: %s", nb.title, e)
                stats["failed"] += 1

        manifest = {
            "run_id": RUN_ID,
            "exported_at": datetime.now(timezone.utc).isoformat(),
            "root": str(root),
            "notebooks": records,
            "stats": stats,
        }
        write_json(root / "manifest.json", manifest)

        log.info(
            "done: %d notebook(s), %d sources (%s chars), %d notes, %d artifacts"
            "%s%s%s",
            len(records), stats["sources"], f"{stats['chars']:,}", stats["notes"],
            stats["artifacts"],
            f", {stats['originals']} originals" if stats["originals"] else "",
            f", {stats['skipped']} already present" if stats["skipped"] else "",
            f", {stats['failed']} FAILED" if stats["failed"] else "",
        )

        # A backup must never quietly omit the bulk of the content. Artifacts
        # (audio/video) are usually most of the bytes, and originals are the only
        # copies of URL-backed PDFs — say plainly what was left behind.
        if stats["artifacts_available"]:
            log.warning(
                "%d artifacts NOT downloaded (audio/video/slides — usually most of "
                "the bytes). Re-run with --artifacts (or --all) to fetch them.",
                stats["artifacts_available"],
            )
        if stats["originals_available"]:
            log.warning(
                "%d sources have an original file (PDF/web page) that was NOT "
                "downloaded — only their extracted text was. Re-run with "
                "--originals (or --all).",
                stats["originals_available"],
            )

        # data -> stdout: the manifest, or the path we produced.
        if args.json:
            print(json.dumps(manifest, indent=2, ensure_ascii=False))
        else:
            print(root)
        return 1 if stats["failed"] and not records else 0


def main() -> int:
    p = argparse.ArgumentParser(
        prog=TOOL, description=__doc__.splitlines()[0],
    )
    p.add_argument("notebooks", nargs="*", metavar="NOTEBOOK",
                   help="Notebook id prefix or title substring (default: all).")
    p.add_argument("-o", "--output-dir", type=Path,
                   help="Output root (default: var/out/notebook-dl/<run-id>).")
    p.add_argument("--list", action="store_true",
                   help="List notebooks and exit.")
    p.add_argument("--json", action="store_true",
                   help="Machine-readable output on stdout.")
    p.add_argument("--login", action="store_true",
                   help="Authenticate with Google, then exit. Opens a browser on a "
                        "desktop; over SSH it imports an existing browser session.")
    p.add_argument("--login-from", metavar="BROWSER",
                   help="Import the Google session from this browser instead of "
                        "launching one: firefox, chrome, brave, edge, ... "
                        "(needs no display). Implies --login.")
    p.add_argument("--account", metavar="EMAIL",
                   help="With --login, pick which signed-in Google account to import.")
    p.add_argument("--no-sources", action="store_true",
                   help="Skip source full text (metadata is still written).")
    p.add_argument("--no-notes", action="store_true", help="Skip notes.")
    p.add_argument("--artifacts", action="store_true",
                   help="Also download generated artifacts (audio/video/PDFs — large).")
    p.add_argument("--originals", action="store_true",
                   help="Also re-fetch each source's original file from its URL "
                        "(PDFs, web pages). Uploaded-from-disk sources have no URL "
                        "and cannot be recovered — NotebookLM exposes no such API.")
    p.add_argument("--chat", action="store_true",
                   help="Also save the notebook's chat history.")
    p.add_argument("--all", action="store_true",
                   help="Everything: sources + notes + artifacts + originals + chat. "
                        "Use this for a real backup.")
    p.add_argument("-f", "--format", choices=("markdown", "text"), default="markdown",
                   help="Source text format (default: markdown).")
    p.add_argument("-j", "--concurrency", type=int, default=8, metavar="N",
                   help="Parallel fetches per notebook (default: 8).")
    p.add_argument("--force", action="store_true",
                   help="Re-download files that already exist.")
    p.add_argument("-p", "--profile", metavar="NAME",
                   help="notebooklm-py auth profile (for multiple accounts).")
    args = p.parse_args()
    if args.all:
        args.artifacts = args.originals = args.chat = True

    try:
        import notebooklm  # noqa: F401
    except ImportError:
        log.error("notebooklm-py is not installed. Run:  python3 %s",
                  HERE / "deps.py")
        return 1

    if args.login or args.login_from:
        return do_login(args.profile, args.login_from, args.account)

    if not authenticated(args.profile):
        log.error(LOGIN_HINT)
        return 3

    try:
        return asyncio.run(run(args))
    except KeyboardInterrupt:
        log.warning("interrupted")
        return 1


if __name__ == "__main__":
    sys.exit(main())
