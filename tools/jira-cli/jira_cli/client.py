"""Atlassian Cloud transport for Jira REST v3 and Confluence REST v2/v1. Credentials never leave the configured origin."""
from __future__ import annotations

import base64
from collections.abc import Callable
import email.utils
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import tempfile
import time
from typing import IO, Any, TypeVar
import urllib.error
import urllib.parse
import urllib.request

from . import __version__

# Base path of each API family, appended to the site URL.
API_BASES = {'jira': '/rest/api/3', 'confluence': '/wiki/api/v2', 'confluence-v1': '/wiki/rest/api'}
MAX_REDIRECTS = 5
T = TypeVar('T')
REDIRECTS = (301, 302, 303, 307, 308)
JAVA_EXCEPTION = re.compile(r'^(?:[\w$]+\.)+[\w$]*Exception: ')


class JiraError(Exception):
    """A Jira request or a local validation failed; `uncertain` marks a write that may have happened."""

    def __init__(self, message: str, status: int | None = None, uncertain: bool = False) -> None:
        super().__init__(message)
        self.status = status
        self.uncertain = uncertain


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect, so the Authorization header never reaches another URL."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        """Return None: urllib then raises the 3xx as an HTTPError."""
        return None


def validate_url(url: str) -> str:
    """The HTTPS base URL without its trailing slash; raise JiraError on credentials, query, fragment or /rest/."""
    p = urllib.parse.urlsplit(url)
    if (p.scheme != 'https' or not p.hostname or p.username or p.password
            or p.query or p.fragment or '/rest/' in p.path):
        raise JiraError('Use an HTTPS Jira base URL without credentials, query, fragment, or /rest/ path.')
    return url.rstrip('/')


def validate_confluence_url(url: str) -> str:
    """The HTTPS Confluence base URL without its trailing slash; raise JiraError on a /wiki path or what validate_url refuses."""
    url = validate_url(url)
    if 'wiki' in urllib.parse.urlsplit(url).path.split('/'):
        raise JiraError('Use the Confluence base URL without /wiki: the site URL, or https://api.atlassian.com/ex/confluence/<cloudId>.')
    return url


def confluence_url_for(url: str) -> str | None:
    """The Confluence base URL of the site that Jira base `url` names, or None when it cannot be derived.

    A site URL serves both products. A scoped-token gateway URL https://api.atlassian.com/ex/jira/<cloudId>
    maps to https://api.atlassian.com/ex/confluence/<cloudId>, since the cloud ID names the site.
    """
    parts = urllib.parse.urlsplit(url)
    if parts.hostname != 'api.atlassian.com':
        return url.rstrip('/')
    segments = parts.path.strip('/').split('/')
    if len(segments) == 3 and segments[:2] == ['ex', 'jira'] and segments[2]:
        return urllib.parse.urlunsplit((parts.scheme, parts.netloc, '/ex/confluence/' + segments[2], '', ''))
    return None


def validate_path(path: str) -> str:
    """`path` unchanged when it is relative to an API base with no host, traversal, fragment or control character."""
    parsed = urllib.parse.urlsplit(path)
    decoded = urllib.parse.unquote(parsed.path)
    if (not path.startswith('/') or path.startswith('//') or parsed.scheme or parsed.netloc
            or parsed.fragment or '\\' in decoded or any(p in ('.', '..') for p in decoded.split('/'))
            or any(ord(c) < 32 for c in path)):
        raise JiraError('API path must be relative to the API base (/rest/api/3, /wiki/api/v2 or /wiki/rest/api), without traversal, fragment, or hostname.')
    return path


def segment(value: object) -> str:
    """`value` percent-encoded as one path segment; raise JiraError on an empty, '.' or '..' value."""
    if value in ('.', '..') or not str(value).strip():
        raise JiraError('Invalid empty/path identifier.')
    return urllib.parse.quote(str(value), safe='')


def query(path: str, params: dict[str, Any]) -> str:
    """`path` with the non-None `params` appended as a query string; `path` itself when there are none."""
    values = {k: v for k, v in params.items() if v is not None}
    if not values:
        return path
    return path + ('&' if '?' in path else '?') + urllib.parse.urlencode(values, doseq=True)


def form_quote(value: str) -> str:
    """`value` safe inside a quoted multipart parameter: CR, LF and double quote percent-encoded, as browsers do."""
    return value.replace('\r', '%0D').replace('\n', '%0A').replace('"', '%22')


def multipart(fields: dict[str, str], files: list[tuple[str, str, str, bytes]],
              boundary: str | None = None) -> tuple[bytes, str]:
    """A multipart/form-data body and its Content-Type for text `fields` and (field, filename, media type, bytes) `files`.

    Lines end in CRLF. A random boundary is drawn again until no part contains it.
    """
    while True:
        mark = boundary or 'jira-cli-' + secrets.token_hex(16)
        parts = [value.encode('utf-8') for value in fields.values()] + [content for *_, content in files]
        if boundary or not any(mark.encode() in part for part in parts):
            break
    out = bytearray()
    for name, value in fields.items():
        out += (f'--{mark}\r\nContent-Disposition: form-data; name="{form_quote(name)}"\r\n'
                f'Content-Type: text/plain; charset=utf-8\r\n\r\n{value}\r\n').encode('utf-8')
    for name, filename, media_type, content in files:
        out += (f'--{mark}\r\nContent-Disposition: form-data; name="{form_quote(name)}"; '
                f'filename="{form_quote(filename)}"\r\nContent-Type: {media_type}\r\n\r\n').encode('utf-8')
        out += content + b'\r\n'
    out += f'--{mark}--\r\n'.encode()
    return bytes(out), f'multipart/form-data; boundary={mark}'


def error_text(body: str) -> str:
    """The messages of an Atlassian error body (Jira, Confluence v1 or v2), or `body` when it carries none."""
    try:
        doc = json.loads(body)
    except ValueError:
        return body
    if not isinstance(doc, dict):
        return body
    messages: list[str] = []
    errors, data = doc.get('errors'), doc.get('data')
    if isinstance(errors, list):  # Confluence v2: [{status, code, title, detail}]
        for error in errors:
            if isinstance(error, dict) and error.get('title'):
                text = f"{error['code']}: {error['title']}" if error.get('code') else str(error['title'])
                messages.append(text + (f" ({error['detail']})" if error.get('detail') else ''))
    if isinstance(doc.get('errorMessages'), list):  # Jira
        messages += [str(text) for text in doc['errorMessages']]
    if isinstance(errors, dict):  # Jira field errors
        messages += [f'{field}: {text}' for field, text in errors.items()]
    if isinstance(doc.get('message'), str):  # Confluence v1 prefixes the server's exception class
        messages.append(JAVA_EXCEPTION.sub('', doc['message']))
    if isinstance(data, dict) and isinstance(data.get('errors'), list):  # Confluence v1 validation errors
        for error in data['errors']:
            message = error.get('message') if isinstance(error, dict) else None
            if isinstance(message, dict):
                messages.append(str(message.get('translation') or message.get('key') or ''))
    return '; '.join(dict.fromkeys(text for text in messages if text)) or body


def retry_delay(header: str, attempt: int) -> float:
    """Seconds to wait before retry `attempt`: Retry-After as seconds or an HTTP date, else 1, 2, 4 s."""
    try:
        return max(0.0, float(header))
    except ValueError:
        if header:
            try:
                return max(0.0, email.utils.parsedate_to_datetime(header).timestamp() - time.time())
            except (ValueError, TypeError, OverflowError):
                pass
    return float(2 ** attempt)


def atomic_write(dest: str, write: Callable[[IO[bytes]], T], overwrite: bool = False) -> tuple[T, int]:
    """(write(file), size) for a new mode-600 file at `dest`, which appears only once `write` returns.

    An existing `dest` is replaced only when `overwrite`; a failed write leaves nothing behind.
    """
    target = Path(dest)
    if target.exists() and not overwrite:
        raise JiraError(f'{dest} exists; pass --overwrite to replace it.')
    fd, temp = tempfile.mkstemp(dir=target.parent, prefix=f'.{target.name}.', suffix='.part')
    try:
        with os.fdopen(fd, 'wb') as out:
            result = write(out)
            size = out.tell()
        if overwrite:
            os.replace(temp, target)
        else:
            os.link(temp, target)
            os.unlink(temp)
    except FileExistsError:
        os.unlink(temp)
        raise JiraError(f'{dest} exists; pass --overwrite to replace it.') from None
    except BaseException:
        os.unlink(temp)
        raise
    return result, size


class Client:
    """Basic-auth JSON client for one Atlassian Cloud site."""

    def __init__(self, url: str, email: str, token: str, timeout: float = 45, confluence_url: str | None = None) -> None:
        self.url = validate_url(url)
        self.confluence_url = validate_confluence_url(confluence_url) if confluence_url else confluence_url_for(self.url)
        self.token = token
        self.auth = 'Basic ' + base64.b64encode(f'{email}:{token}'.encode()).decode()
        self.timeout = timeout
        self.opener = urllib.request.build_opener(NoRedirect())

    def base(self, api: str) -> str:
        """The absolute URL prefix of API family `api`; raise JiraError on an unknown family."""
        if api not in API_BASES:
            raise JiraError(f'Unknown API family {api!r}; use one of {", ".join(API_BASES)}.')
        root = self.url if api == 'jira' else self.confluence_url
        if root is None:
            raise JiraError(f'Cannot derive the Confluence URL from {self.url}; set --confluence-url, CONFLUENCE_URL '
                            'or the profile confluence_url.')
        return root + API_BASES[api]

    def request(self, method: str, path: str, data: Any = None, read_only: bool = False, api: str = 'jira') -> Any:
        """Send one JSON request to API family `api` and return its decoded JSON ({'ok': True} for an empty body).

        Reads (GET, and the JQL search POST when `read_only`) are retried on 429/502/503/504 up to
        four attempts, waiting Retry-After (at most 60 s) or 1, 2, 4 s. Writes are never retried.
        """
        method = method.upper()
        safe = method == 'GET' or (read_only and method == 'POST' and api == 'jira' and path == '/search/jql')
        body = None if data is None else json.dumps(data).encode('utf-8')
        return self.send(method, path, body, {'Content-Type': 'application/json'}, safe, api)

    def upload(self, path: str, fields: dict[str, str], files: list[tuple[str, str, str, bytes]],
               api: str = 'confluence-v1', method: str = 'POST') -> Any:
        """Send `fields` and `files` as multipart/form-data with X-Atlassian-Token: nocheck; never retried."""
        body, content_type = multipart(fields, files)
        return self.send(method, path, body, {'Content-Type': content_type, 'X-Atlassian-Token': 'nocheck'}, False, api)

    def send(self, method: str, path: str, body: bytes | None, headers: dict[str, str], safe: bool, api: str) -> Any:
        """Send one request and decode its JSON reply; `safe` requests are retried on 429/502/503/504."""
        validate_path(path)
        req = urllib.request.Request(self.base(api) + path, data=body, method=method, headers={
            'Accept': 'application/json', 'Authorization': self.auth,
            'User-Agent': f'super-tools-jira-cli/{__version__}', **headers})
        return self.attempts(lambda: self.opener.open(req, timeout=self.timeout),
                             lambda r: (lambda c: json.loads(c) if c else {'ok': True})(r.read()), safe)

    def attempts(self, opening: Any, consume: Any, safe: bool) -> Any:
        """consume(response) of opening(), retrying a `safe` request on 429/502/503/504; raise JiraError on failure."""
        for attempt in range(4):
            try:
                with opening() as response:
                    return consume(response)
            except urllib.error.HTTPError as exc:
                with exc:  # closes the error's response; left open it leaks the socket (a ResourceWarning on 3.14)
                    retry = exc.headers.get('Retry-After', '') if exc.headers else ''
                    delay = retry_delay(retry, attempt)
                    if safe and exc.code in (429, 502, 503, 504) and attempt < 3 and delay <= 60:
                        time.sleep(delay)
                        continue
                    detail = error_text(exc.read(8192).decode('utf-8', errors='replace'))
                    detail = detail.replace(self.auth, '[REDACTED]').replace(self.token, '[REDACTED]')
                    uncertain = not safe and (exc.code >= 500 or exc.code in (408, 409))
                    suffix = ' Write outcome may be uncertain; inspect Jira before retrying.' if uncertain else ''
                    if exc.code == 429:
                        reason = exc.headers.get('RateLimit-Reason') if exc.headers else None
                        suffix += f' Rate limited; Retry-After={retry or "not provided"}' + (f'; RateLimit-Reason={reason}' if reason else '') + '.'
                    raise JiraError(f'HTTP {exc.code}: {detail}{suffix}', exc.code, uncertain) from None
            except (urllib.error.URLError, TimeoutError, OSError, ValueError):
                suffix = ' Inspect Jira before retrying: the write may have succeeded.' if not safe else ''
                raise JiraError('Network/TLS error or invalid JSON response.' + suffix, uncertain=not safe) from None
        raise JiraError('Read retries exhausted.')

    def open_following(self, url: str, origin: tuple[str, str]) -> IO[bytes]:
        """The response to GET `url`, following at most MAX_REDIRECTS HTTPS redirects.

        Authorization goes only to `origin` (scheme, host), so redirects to media storage get no credentials.
        """
        for _ in range(MAX_REDIRECTS + 1):
            parts = urllib.parse.urlsplit(url)
            headers = {'Accept': '*/*', 'User-Agent': f'super-tools-jira-cli/{__version__}'}
            if (parts.scheme, parts.netloc) == origin:
                headers['Authorization'] = self.auth
            try:
                return self.opener.open(urllib.request.Request(url, headers=headers), timeout=self.timeout)
            except urllib.error.HTTPError as exc:
                if exc.code not in REDIRECTS:
                    raise
                location = exc.headers.get('Location') if exc.headers else None
                exc.close()
                if not location:
                    raise JiraError(f'HTTP {exc.code} redirect without a Location header.', exc.code) from None
                url = urllib.parse.urljoin(url, location)
                if urllib.parse.urlsplit(url).scheme != 'https':
                    raise JiraError('Refusing a redirect to a non-HTTPS URL.', exc.code) from None
        raise JiraError(f'Download followed more than {MAX_REDIRECTS} redirects.')

    def download(self, path: str, dest: str, api: str = 'confluence-v1', overwrite: bool = False) -> dict[str, Any]:
        """Save GET `path` to `dest` atomically with mode 600; return its path, size and media type.

        An existing `dest` is replaced only when `overwrite`; nothing is left behind on failure.
        """
        validate_path(path)
        url = self.base(api) + path
        origin = urllib.parse.urlsplit(url)[:2]

        def fetch(out: IO[bytes]) -> str:
            def save(response: Any) -> str:
                out.seek(0)
                out.truncate()
                shutil.copyfileobj(response, out)
                return str(response.headers.get('Content-Type', ''))
            return str(self.attempts(lambda: self.open_following(url, origin), save, True))
        content_type, size = atomic_write(dest, fetch, overwrite)
        return {'path': dest, 'bytes': size, 'content_type': content_type}

    def pages(self, path: str, field: str = 'values', limit: int = 0) -> list[Any]:
        """Every item of an offset-paginated listing under `field`; `limit` 0 means all."""
        out: list[Any] = []
        start = 0
        while True:
            size = min(100, limit - len(out)) if limit else 100
            response = self.request('GET', query(path, {'startAt': start, 'maxResults': size}))
            values = response if isinstance(response, list) else response.get(field, response.get('values', []))
            if not isinstance(values, list):
                raise JiraError('Unexpected pagination response.')
            out.extend(values[:limit-len(out)] if limit else values)
            start += len(values)
            if (not values or (limit and len(out) >= limit)
                    or (isinstance(response, dict) and (response.get('isLast') is True or start >= response.get('total', float('inf'))))
                    or (isinstance(response, list) and len(values) < size)):
                return out

    def follow(self, link: str, api: str) -> str:
        """The `api`-relative path of pagination link `link`; raise JiraError when it leaves the site or the family.

        Confluence gives next links relative to the site (/wiki/api/v2/...), to the /wiki context for v1
        (/rest/api/...), or absolute; a scoped gateway may keep its /ex/confluence/<cloudId> prefix.
        """
        self.base(api)
        root = urllib.parse.urlsplit(self.url if api == 'jira' else str(self.confluence_url))
        parts = urllib.parse.urlsplit(link)
        path = parts.path
        if (parts.scheme or parts.netloc) and (parts.scheme, parts.netloc) != (root.scheme, root.netloc):
            raise JiraError(f'Refusing a pagination link outside the configured site: {link}')
        if root.path and path.startswith(root.path + '/'):
            path = path[len(root.path):]
        prefixes = [API_BASES[api]] + (['/rest/api'] if api == 'confluence-v1' else [])
        for prefix in prefixes:
            if path.startswith(prefix + '/'):
                return validate_path(path[len(prefix):] + ('?' + parts.query if parts.query else ''))
        raise JiraError(f'Refusing a pagination link outside {API_BASES[api]}: {link}')

    def cursor(self, path: str, api: str = 'confluence', limit: int = 0, page_size: int = 250,
               field: str = 'results') -> list[Any]:
        """Every item under `field` of a Confluence listing that links its next page in _links.next; `limit` 0 means all.

        Each next link must stay on the configured site and API family; a repeated link stops with an error.
        """
        out: list[Any] = []
        seen: set[str] = set()
        current = query(path, {'limit': min(page_size, limit) if limit else page_size})
        while True:
            response = self.request('GET', current, api=api)
            values = response.get(field) if isinstance(response, dict) else None
            if not isinstance(values, list):
                raise JiraError('Unexpected pagination response.')
            out.extend(values[:limit-len(out)] if limit else values)
            link = (response.get('_links') or {}).get('next')
            if not link or (limit and len(out) >= limit):
                return out
            if link in seen:
                raise JiraError('Repeated pagination link; stopping.')
            seen.add(link)
            current = self.follow(link, api)

    def search(self, jql: str, fields: list[str], limit: int = 100) -> list[Any]:
        """Issues matching `jql` via token-paginated POST /search/jql; `limit` 0 means all."""
        out: list[Any] = []
        seen: set[str] = set()
        token = None
        while True:
            body: dict[str, Any] = {'jql': jql, 'fields': fields, 'maxResults': min(100, limit-len(out)) if limit else 100}
            if token:
                body['nextPageToken'] = token
            response = self.request('POST', '/search/jql', body, read_only=True)
            values = response.get('issues', [])
            out.extend(values[:limit-len(out)] if limit else values)
            token = response.get('nextPageToken')
            if not token or (limit and len(out) >= limit):
                return out
            if token in seen:
                raise JiraError('Repeated search pagination token; stopping.')
            seen.add(token)
