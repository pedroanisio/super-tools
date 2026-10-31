#!/usr/bin/env python3
"""confluence-export — copy everything a Confluence Cloud account can read into private local JSON files."""
# MANPAGE >>>
# NAME
#     confluence-export — export every space, page, blog post, comment, label and attachment a Confluence Cloud account can read
# NEEDS
#     binary: python3; credential: Atlassian email and API token; service: Confluence Cloud.
# SYNOPSIS
#     confluence-export --site URL [--out DIR] [--space KEY ...] [--status LIST] [--body-format FORMAT]
#                       [--no-attachments] [--no-download] [--no-comments] [--no-labels] [--max-items N] [--env-file FILE]
# DESCRIPTION
#     Walks the Confluence Cloud REST API v2 with an Atlassian account's API token and writes what it reads under DIR:
#
#         manifest.json                      site, options, counts, start and end times, every error
#         spaces.json                        the spaces exported
#         <SPACE>/space.json                 one space
#         <SPACE>/pages/<id>.json            a page: content (with its body), labels, attachments,
#         <SPACE>/blogposts/<id>.json        footer and inline comments (each with its replies), export state
#         <SPACE>/attachments/<id>-<name>    the attachment files
#
#     The export sees exactly what the account sees in the browser. Running it again with the same DIR resumes:
#     a page or blog post whose version and status are unchanged, and whose last export was complete with the
#     same options, is not fetched again, and an attachment already on disk with the right size is not downloaded
#     again. Errors on one item (a 404, a 403, a server that keeps failing) are recorded in manifest.json and in
#     that item's export.errors; the item is marked incomplete and the next run retries it. Directories are mode
#     700 and files 600, because the export holds the organisation's documents. The token is never printed or
#     written.
#
#     Requests that get 429 or 5xx, or fail on the network, are retried up to 6 attempts, waiting Retry-After
#     (at most 60 s) or 2, 4, 8, 16, 32 s. A listing that repeats its cursor or passes 10000 requests stops with
#     an error. Redirects (attachment downloads go to Atlassian's media host) are followed without the
#     credentials when the host changes.
#
#     Not exported: page version history, whiteboards, databases, folders, and space permissions.
# OPTIONS
#     --site URL          the Confluence site, e.g. https://gingapay.atlassian.net (any path after it, such as
#                         /wiki/spaces, is ignored). A scoped API token needs the gateway form
#                         https://api.atlassian.com/ex/confluence/<cloudId>. Default: CONFLUENCE_SITE.
#     --out DIR           where to write (default var/out/confluence-export/<run-id>); reuse a DIR to resume
#     --space KEY         export only this space; repeat for more (default: every space the account can read)
#     --status LIST       comma-separated page statuses: current, archived, deleted, trashed (default
#                         current,archived); blog posts take the ones they support (current, deleted, trashed)
#     --body-format FORMAT
#                         storage (XHTML, the default) or atlas_doc_format (ADF JSON)
#     --no-attachments    skip attachments entirely
#     --no-download       list attachments (metadata) without downloading the files
#     --no-comments       skip footer and inline comments
#     --no-labels         skip labels
#     --max-items N       at most N pages and N blog posts per space (for a trial run)
#     --env-file FILE     read KEY=VALUE lines from FILE for variables not already set
# ENVIRONMENT
#     ATLASSIAN_EMAIL       the Atlassian account's email (Basic auth user)
#     ATLASSIAN_API_TOKEN   an API token from https://id.atlassian.com/manage-profile/security/api-tokens
#     CONFLUENCE_SITE       the site when --site is not given
#     ST_VAR, ST_RUN_ID, ST_LOG_LEVEL — set by the launcher.
# EXIT STATUS
#     0 everything exported
#     1 exported with errors (see manifest.json)
#     2 usage error (bad option, missing argument, invalid value)
#     3 configuration, credentials, or the space listing failed, so nothing useful was exported
#     Confluence Cloud answers credentials it does not accept with 404 rather than 401, so a 404 on the space
#     listing is reported as a credentials problem.
# EXAMPLES
#     export ATLASSIAN_EMAIL=me@example.com ATLASSIAN_API_TOKEN=...
#     confluence-export --site https://gingapay.atlassian.net --out ~/exports/gingapay-confluence
#     confluence-export --site https://gingapay.atlassian.net --space ENG --max-items 5 --no-download
# KEYWORDS
#     confluence atlassian wiki export backup dump pages spaces attachments comments api
# SEE ALSO
#     st-man - https://developer.atlassian.com/cloud/confluence/rest/v2/
# MANPAGE <<<
from __future__ import annotations

import argparse
import base64
import http.client
import json
import logging
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from itertools import islice
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

VERSION = "0.1.0"
MAX_ATTEMPTS = 6
MAX_WAIT = 60.0
MAX_REDIRECTS = 5
MAX_LISTING_REQUESTS = 10_000
PAGE_SIZE = 250
PAGE_STATUSES = ("current", "archived", "deleted", "trashed")
BLOGPOST_STATUSES = ("current", "deleted", "trashed")
BODY_FORMATS = ("storage", "atlas_doc_format")
API = "/wiki/api/v2"

VAR = Path(os.environ.get("ST_VAR") or Path(__file__).resolve().parents[2] / "var")
RUN_ID = os.environ.get("ST_RUN_ID") or (
    datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + os.urandom(3).hex())


class _StderrHandler(logging.StreamHandler):
    """A stream handler that writes to whatever sys.stderr is when a record is emitted."""

    @property
    def stream(self):  # type: ignore[override]
        """The current sys.stderr."""
        return sys.stderr

    @stream.setter
    def stream(self, _value) -> None:
        """Ignore the stream StreamHandler.__init__ assigns."""


log = logging.getLogger("confluence-export")
_LEVELS = {"debug": logging.DEBUG, "info": logging.INFO, "warn": logging.WARNING, "warning": logging.WARNING,
           "error": logging.ERROR}
log.setLevel(_LEVELS.get(os.environ.get("ST_LOG_LEVEL", "info").lower(), logging.INFO))
_handler = _StderrHandler()
_handler.setFormatter(logging.Formatter("%(levelname)s confluence-export: %(message)s"))
log.addHandler(_handler)
log.propagate = False


# ---------------------------------------------------------------- errors

class ExportError(Exception):
    """Base of every error this tool raises."""


class ConfigError(ExportError):
    """The command line or environment cannot work."""


class AuthError(ExportError):
    """The site rejected the credentials (HTTP 401); nothing else will work."""


class ProtocolError(ExportError):
    """The API answered with something this tool cannot read as the documented shape."""


class HttpError(ExportError):
    """A request failed for good: a 4xx other than 401, or retries ran out. status is None for network errors."""

    def __init__(self, status: Optional[int], url: str, message: str):
        """Keep the status and URL for the error record."""
        super().__init__(f"HTTP {status if status is not None else 'error'} for {url}: {message}")
        self.status = status
        self.url = url


class _Retryable(Exception):
    """A failure worth another attempt (429, 5xx, network)."""

    def __init__(self, status: Optional[int], retry_after: Optional[float], message: str):
        """Keep what the retry loop needs."""
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


# ---------------------------------------------------------------- helpers

def normalise_site(raw: str) -> str:
    """The base URL requests are built on: scheme://host plus any path before /wiki, without a trailing slash."""
    parts = urllib.parse.urlsplit((raw or "").strip())
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ConfigError(f"--site must be an http(s) URL such as https://example.atlassian.net, got {raw!r}")
    path = parts.path.split("/wiki", 1)[0].rstrip("/")
    return f"{parts.scheme}://{parts.netloc}{path}"


def safe_name(name: str, limit: int = 120) -> str:
    """A file name made only of [A-Za-z0-9._-], without leading dots, at most limit characters."""
    s = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._-") or "file"
    if len(s) > limit:
        stem, ext = os.path.splitext(s)
        s = stem[: limit - len(ext)] + ext if 0 < len(ext) <= 20 else s[:limit]
    return s


def load_env_file(path: Path) -> dict:
    """The KEY=VALUE lines of path (comments, blank and malformed lines skipped, quotes removed)."""
    values: dict = {}
    for line in Path(path).read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        values[key] = value
    return values


def now_iso() -> str:
    """The current UTC time, ISO 8601."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse_retry_after(value: Optional[str]) -> Optional[float]:
    """Retry-After in seconds, or None when absent or an HTTP date."""
    try:
        return max(0.0, float(value)) if value is not None else None
    except ValueError:
        return None


# ---------------------------------------------------------------- HTTP client

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Hand redirects back to the caller, which decides whether the credentials go along."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        """Do not follow; urllib then raises HTTPError with the 3xx code."""
        return None


class Client:
    """A Confluence Cloud REST client: Basic auth, bounded retries, cursor pagination, private downloads."""

    def __init__(self, site: str, email: str, token: str, *, sleep: Callable[[float], Any] = time.sleep,
                 timeout: float = 60):
        """site is the normalised base URL; sleep is injectable so tests do not wait."""
        self.site = site
        self._origin = urllib.parse.urlsplit(site)[:2]
        self._auth = "Basic " + base64.b64encode(f"{email}:{token}".encode()).decode()
        self.sleep = sleep
        self.timeout = timeout
        self._opener = urllib.request.build_opener(_NoRedirect)

    def url(self, path_or_url: str, params: Optional[dict] = None) -> str:
        """An absolute URL for an API path (or an absolute URL), with params appended."""
        url = path_or_url if path_or_url.startswith(("http://", "https://")) else self.site + path_or_url
        if params:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params, doseq=True)
        return url

    def _open_following(self, url: str, accept: str):
        """Open url, following redirects; credentials go only to the site's own origin."""
        for _ in range(MAX_REDIRECTS + 1):
            headers = {"Accept": accept, "User-Agent": f"super-tools confluence-export/{VERSION}"}
            if urllib.parse.urlsplit(url)[:2] == self._origin:
                headers["Authorization"] = self._auth
            try:
                return self._opener.open(urllib.request.Request(url, headers=headers), timeout=self.timeout)
            except urllib.error.HTTPError as e:
                code, hdrs = e.code, e.headers
                try:
                    detail = e.read(300).decode("utf-8", "replace").strip()
                except (OSError, http.client.HTTPException):
                    detail = ""
                e.close()
                if code in (301, 302, 303, 307, 308):
                    location = hdrs.get("Location")
                    if not location:
                        raise ProtocolError(f"HTTP {code} without a Location header from {url}")
                    url = urllib.parse.urljoin(url, location)
                    continue
                if code == 401:
                    raise AuthError(f"HTTP 401 from {url}: the site rejected ATLASSIAN_EMAIL/ATLASSIAN_API_TOKEN "
                                    "(a scoped token needs --site https://api.atlassian.com/ex/confluence/<cloudId>)")
                if code == 429 or code >= 500:
                    raise _Retryable(code, _parse_retry_after(hdrs.get("Retry-After")), f"HTTP {code}")
                raise HttpError(code, url, detail or e.reason)
            except (urllib.error.URLError, http.client.HTTPException, ConnectionError, TimeoutError) as e:
                raise _Retryable(None, None, str(e))
        raise ProtocolError(f"more than {MAX_REDIRECTS} redirects from {url}")

    def _retrying(self, url: str, consume: Callable[[Any], Any], accept: str = "application/json"):
        """Open url and return consume(response), retrying 429, 5xx and network failures a bounded number of times."""
        last: Optional[_Retryable] = None
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                with self._open_following(url, accept) as resp:
                    try:
                        return consume(resp)
                    except (http.client.HTTPException, ConnectionError, TimeoutError) as e:
                        raise _Retryable(None, None, f"read failed: {e}")
            except _Retryable as e:
                last = e
                if attempt < MAX_ATTEMPTS:
                    delay = e.retry_after if e.retry_after is not None else float(2 ** attempt)
                    log.debug("%s on %s; waiting %.0f s (attempt %d)", e, url, min(delay, MAX_WAIT), attempt)
                    self.sleep(min(delay, MAX_WAIT))
        assert last is not None
        raise HttpError(last.status, url, f"gave up after {MAX_ATTEMPTS} attempts ({last})")

    def get_json(self, path_or_url: str, params: Optional[dict] = None) -> Any:
        """GET and parse JSON; a body that is not JSON is a ProtocolError."""
        url = self.url(path_or_url, params)
        body = self._retrying(url, lambda r: r.read())
        try:
            return json.loads(body)
        except ValueError:
            raise ProtocolError(f"{url} did not return JSON") from None

    def paginate(self, path: str, params: dict) -> Iterator[dict]:
        """Every item of a v2 listing, following _links.next; each item must be an object with an id."""
        url = self.url(path, params)
        seen: set = set()
        for _ in range(MAX_LISTING_REQUESTS):
            data = self.get_json(url)
            if not isinstance(data, dict) or not isinstance(data.get("results"), list):
                raise ProtocolError(f"{url}: expected an object with a results list")
            for item in data["results"]:
                if not isinstance(item, dict) or not isinstance(item.get("id"), (str, int)):
                    raise ProtocolError(f"{url}: a result without an id")
                yield item
            links = data.get("_links")
            nxt = links.get("next") if isinstance(links, dict) else None
            if not nxt:
                return
            if not isinstance(nxt, str) or nxt in seen:
                raise ProtocolError(f"{url}: the listing repeated its cursor ({nxt!r})")
            seen.add(nxt)
            url = self.url(nxt)
        raise ProtocolError(f"{path}: more than {MAX_LISTING_REQUESTS} listing requests")

    def download(self, link: str, dest: Path) -> int:
        """Download an attachment link (relative to /wiki) to dest, mode 600, atomically; return the byte count."""
        if link.startswith(("http://", "https://", "/wiki/")):
            url = self.url(link)
        else:
            url = self.url("/wiki" + ("" if link.startswith("/") else "/") + link)
        tmp = dest.with_name(f".{dest.name}.part")

        def consume(resp) -> int:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as f:
                shutil.copyfileobj(resp, f, 1 << 20)
                return f.tell()

        try:
            n = self._retrying(url, consume, accept="*/*")
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        os.replace(tmp, dest)
        return n


# ---------------------------------------------------------------- export

@dataclass(frozen=True)
class Options:
    """What to export."""
    spaces: tuple = ()
    statuses: tuple = ("current", "archived")
    body_format: str = "storage"
    attachments: bool = True
    download: bool = True
    comments: bool = True
    labels: bool = True
    max_items: Optional[int] = None

    def item_options(self) -> dict:
        """The options that decide what an item record holds (compared when resuming)."""
        return {"bodyFormat": self.body_format, "attachments": self.attachments, "download": self.download,
                "comments": self.comments, "labels": self.labels}


@dataclass
class Counts:
    """Totals for manifest.json: items listed, and children fetched in this run."""
    spaces: int = 0
    pages: int = 0
    blogposts: int = 0
    comments: int = 0
    labels: int = 0
    attachments: int = 0
    attachmentBytes: int = 0
    unchanged: int = 0


@dataclass
class Exporter:
    """Writes one export directory from a Client."""
    client: Client
    opts: Options
    root: Path
    counts: Counts = field(default_factory=Counts)
    errors: list = field(default_factory=list)

    # files ------------------------------------------------------

    def ensure_dir(self, d: Path) -> None:
        """Create d and make it and every directory up to root mode 700."""
        d.mkdir(parents=True, exist_ok=True)
        q = d
        while True:
            os.chmod(q, 0o700)
            if q == self.root or q == q.parent:
                break
            q = q.parent

    def write_json(self, path: Path, obj: Any) -> None:
        """Write obj as JSON to path, mode 600, atomically."""
        self.ensure_dir(path.parent)
        tmp = path.with_name(f".{path.name}.part")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, path)

    def record(self, where: str, err: ExportError, item_errors: Optional[list] = None) -> None:
        """Keep a non-fatal error for the manifest (and the item's own record)."""
        rec = {"where": where, "status": getattr(err, "status", None), "url": getattr(err, "url", None),
               "message": str(err)}
        self.errors.append(rec)
        if item_errors is not None:
            item_errors.append(rec)
        log.warning("%s: %s", where, err)

    # walk -------------------------------------------------------

    def run(self, started: str) -> int:
        """Export everything; return the exit status. The manifest is written even when the run fails."""
        self.ensure_dir(self.root)
        fatal: Optional[str] = None
        try:
            self._run()
        except ExportError as e:
            fatal = str(e)
            raise
        finally:
            self.write_json(self.root / "manifest.json", {
                "tool": "confluence-export", "version": VERSION, "site": self.client.site,
                "startedAt": started, "finishedAt": now_iso(),
                "options": {**self.opts.item_options(), "spaces": list(self.opts.spaces),
                            "statuses": list(self.opts.statuses), "maxItems": self.opts.max_items},
                "counts": asdict(self.counts), "errors": self.errors, "fatal": fatal})
        return 1 if self.errors else 0

    def _run(self) -> None:
        """List the spaces (fatal on failure), then export each one."""
        params: dict = {"limit": PAGE_SIZE, "description-format": "plain"}
        if self.opts.spaces:
            params["keys"] = ",".join(self.opts.spaces)
        try:
            spaces = list(self.client.paginate(f"{API}/spaces", params))
        except HttpError as e:
            if e.status != 404:
                raise
            # The space listing always exists; Confluence Cloud answers credentials it does not accept with 404.
            raise AuthError(f"HTTP 404 for the space listing at {e.url}: the site did not accept "
                            "ATLASSIAN_EMAIL/ATLASSIAN_API_TOKEN (check both, and that --site is the right site; "
                            "a scoped token needs --site https://api.atlassian.com/ex/confluence/<cloudId>)") from None
        if self.opts.spaces:
            found = {s.get("key") for s in spaces}
            for key in self.opts.spaces:
                if key not in found:
                    self.record("spaces", ProtocolError(f"space {key} not found or not readable by this account"))
        self.write_json(self.root / "spaces.json", spaces)
        for space in spaces:
            self.counts.spaces += 1
            self.export_space(space)

    def export_space(self, space: dict) -> None:
        """space.json, then every page and blog post of the space."""
        key = str(space.get("key") or space["id"])
        sdir = self.root / safe_name(key)
        self.write_json(sdir / "space.json", space)
        log.info("space %s (%s)", key, space.get("name", ""))
        for kind, allowed in (("pages", PAGE_STATUSES), ("blogposts", BLOGPOST_STATUSES)):
            statuses = [s for s in self.opts.statuses if s in allowed]
            if not statuses:
                continue
            params = {"limit": PAGE_SIZE, "body-format": self.opts.body_format, "status": statuses}
            try:
                for item in islice(self.client.paginate(f"{API}/spaces/{space['id']}/{kind}", params),
                                   self.opts.max_items):
                    setattr(self.counts, kind, getattr(self.counts, kind) + 1)
                    self.export_item(kind, item, sdir, key)
            except AuthError:
                raise
            except ExportError as e:
                self.record(f"{key} {kind}", e)

    def _unchanged(self, prev: Any, item: dict) -> bool:
        """True when the record on disk is a complete export of this version with the same options."""
        if not isinstance(prev, dict) or not isinstance(prev.get("export"), dict):
            return False
        old = prev.get("content") if isinstance(prev.get("content"), dict) else {}
        return (prev["export"].get("complete") is True
                and prev["export"].get("options") == self.opts.item_options()
                and (old.get("version") or {}).get("number") == (item.get("version") or {}).get("number")
                and old.get("status") == item.get("status"))

    def _collect(self, where: str, path: str, params: dict, item_errors: list) -> list:
        """A whole child listing; on a non-fatal error, what was read so far plus a recorded error."""
        out: list = []
        try:
            for x in self.client.paginate(path, params):
                out.append(x)
        except AuthError:
            raise
        except ExportError as e:
            self.record(where, e, item_errors)
        return out

    def export_item(self, kind: str, item: dict, sdir: Path, key: str) -> None:
        """One page or blog post with its labels, attachments and comments."""
        iid = str(item["id"])
        path = sdir / kind / f"{safe_name(iid)}.json"
        try:
            prev = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
        except ValueError:
            prev = None
        if self._unchanged(prev, item):
            self.counts.unchanged += 1
            return
        where = f"{key} {kind}/{iid}"
        base = f"{API}/{kind}/{iid}"
        errs: list = []
        rec: dict = {"content": item}
        if self.opts.labels:
            rec["labels"] = self._collect(f"{where} labels", f"{base}/labels", {"limit": PAGE_SIZE}, errs)
            self.counts.labels += len(rec["labels"])
        if self.opts.attachments:
            atts = self._collect(f"{where} attachments", f"{base}/attachments", {"limit": PAGE_SIZE}, errs)
            self.counts.attachments += len(atts)
            if self.opts.download:
                for att in atts:
                    self._download(att, sdir, where, errs)
            rec["attachments"] = atts
        if self.opts.comments:
            cparams = {"limit": PAGE_SIZE, "body-format": self.opts.body_format}
            for ckind, fieldname in (("footer-comments", "footerComments"), ("inline-comments", "inlineComments")):
                comments = self._collect(f"{where} {ckind}", f"{base}/{ckind}", cparams, errs)
                for c in comments:
                    c["replies"] = self._collect(f"{where} {ckind}/{c['id']} replies",
                                                 f"{API}/{ckind}/{c['id']}/children", cparams, errs)
                    self.counts.comments += 1 + len(c["replies"])
                rec[fieldname] = comments
        rec["export"] = {"complete": not errs, "exportedAt": now_iso(), "options": self.opts.item_options(),
                         "errors": errs}
        self.write_json(path, rec)

    def _download(self, att: dict, sdir: Path, where: str, errs: list) -> None:
        """Download one attachment unless a file of the right size is already there; set att['localFile']."""
        links = att.get("_links") if isinstance(att.get("_links"), dict) else {}
        link = att.get("downloadLink") or links.get("download")
        aw = f"{where} attachment {att['id']}"
        if not isinstance(link, str) or not link:
            self.record(aw, ProtocolError("attachment has no downloadLink"), errs)
            return
        dest = sdir / "attachments" / f"{safe_name(str(att['id']))}-{safe_name(str(att.get('title') or ''))}"
        size = att.get("fileSize")
        rel = dest.relative_to(sdir).as_posix()
        if dest.exists() and isinstance(size, int) and dest.stat().st_size == size:
            att["localFile"] = rel
            return
        self.ensure_dir(dest.parent)
        try:
            n = self.client.download(link, dest)
        except AuthError:
            raise
        except ExportError as e:
            self.record(aw, e, errs)
            return
        if isinstance(size, int) and n != size:
            dest.unlink(missing_ok=True)
            self.record(aw, ProtocolError(f"downloaded {n} bytes, the API said {size}"), errs)
            return
        att["localFile"] = rel
        self.counts.attachmentBytes += n


# ---------------------------------------------------------------- CLI

def parse_args(argv: Optional[list]) -> argparse.Namespace:
    """The command line."""
    p = argparse.ArgumentParser(prog="confluence-export",
                                description="Export a Confluence Cloud site to local JSON files.")
    p.add_argument("--site", default=None, help="https://<name>.atlassian.net (default: CONFLUENCE_SITE)")
    p.add_argument("--out", type=Path, default=None, help="output directory; reuse it to resume")
    p.add_argument("--space", action="append", default=[], metavar="KEY", help="only this space (repeatable)")
    p.add_argument("--status", default="current,archived", help="page statuses, comma-separated")
    p.add_argument("--body-format", choices=BODY_FORMATS, default="storage")
    p.add_argument("--no-attachments", action="store_true")
    p.add_argument("--no-download", action="store_true", help="attachment metadata only")
    p.add_argument("--no-comments", action="store_true")
    p.add_argument("--no-labels", action="store_true")
    p.add_argument("--max-items", type=int, default=None, metavar="N", help="per listing, for trial runs")
    p.add_argument("--env-file", type=Path, default=None, help="KEY=VALUE file for unset variables")
    args = p.parse_args(argv)
    if args.site is not None:
        try:
            normalise_site(args.site)
        except ConfigError as exc:
            p.error(str(exc))
    statuses = tuple(s.strip() for s in args.status.split(",") if s.strip())
    if not statuses or any(s not in PAGE_STATUSES for s in statuses):
        p.error(f"--status takes {', '.join(PAGE_STATUSES)}; got {args.status!r}")
    if args.max_items is not None and args.max_items < 1:
        p.error("--max-items must be at least 1")
    return args


def build(args: argparse.Namespace, sleep: Callable[[float], Any]) -> tuple:
    """Validate the configuration; return (client, options, out dir). Raises ConfigError."""
    filed: dict = {}
    if args.env_file:
        try:
            filed = load_env_file(args.env_file)
        except OSError as e:
            raise ConfigError(f"cannot read --env-file: {e}") from None
    raw_site = args.site or os.environ.get("CONFLUENCE_SITE") or filed.get("CONFLUENCE_SITE")
    if not raw_site:
        raise ConfigError("--site or CONFLUENCE_SITE is required (e.g. https://example.atlassian.net)")
    site = normalise_site(raw_site)
    email = os.environ.get("ATLASSIAN_EMAIL") or filed.get("ATLASSIAN_EMAIL")
    token = os.environ.get("ATLASSIAN_API_TOKEN") or filed.get("ATLASSIAN_API_TOKEN")
    if not email or not token:
        raise ConfigError("set ATLASSIAN_EMAIL and ATLASSIAN_API_TOKEN (or name a file with --env-file)")
    statuses = tuple(s.strip() for s in args.status.split(",") if s.strip())
    opts = Options(spaces=tuple(args.space), statuses=statuses, body_format=args.body_format,
                   attachments=not args.no_attachments, download=not args.no_download,
                   comments=not args.no_comments, labels=not args.no_labels, max_items=args.max_items)
    out = (args.out or VAR / "out" / "confluence-export" / RUN_ID).expanduser().resolve()
    return Client(site, email, token, sleep=sleep), opts, out


def main(argv: Optional[list] = None, sleep: Callable[[float], Any] = time.sleep) -> int:
    """Run the export; print the output directory on stdout; return the exit status."""
    args = parse_args(argv)
    try:
        client, opts, out = build(args, sleep)
    except ConfigError as e:
        print(f"confluence-export: {e}", file=sys.stderr)
        return 3
    exporter = Exporter(client, opts, out)
    log.info("exporting %s into %s", client.site, out)
    try:
        code = exporter.run(now_iso())
    except ExportError as e:
        print(f"confluence-export: stopped: {e} (manifest: {out / 'manifest.json'})", file=sys.stderr)
        return 3
    c = exporter.counts
    n = len(exporter.errors)
    print(f"confluence-export: {c.spaces} spaces, {c.pages} pages, {c.blogposts} blog posts, {c.comments} comments, "
          f"{c.attachments} attachments ({c.attachmentBytes} bytes downloaded), {c.unchanged} unchanged; "
          f"{n} error{'s' if n != 1 else ''}" + (f" (see {out / 'manifest.json'})" if n else ""), file=sys.stderr)
    print(out)
    return code


if __name__ == "__main__":
    sys.exit(main())
