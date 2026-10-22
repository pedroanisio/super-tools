"""Atlassian Cloud transport for Jira REST v3 and Confluence REST v2/v1. Credentials never follow redirects."""
from __future__ import annotations

import base64
import email.utils
import json
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

from . import __version__

# Base path of each API family, appended to the site URL.
API_BASES = {'jira': '/rest/api/3', 'confluence': '/wiki/api/v2', 'confluence-v1': '/wiki/rest/api'}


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
    """`path` with the non-None `params` appended as a query string."""
    values = {k: v for k, v in params.items() if v is not None}
    return path + ('&' if '?' in path else '?') + urllib.parse.urlencode(values, doseq=True)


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
        """Send one request to API family `api` and return its decoded JSON ({'ok': True} for an empty body).

        Reads (GET, and the JQL search POST when `read_only`) are retried on 429/502/503/504 up to
        four attempts, waiting Retry-After (at most 60 s) or 1, 2, 4 s. Writes are never retried.
        """
        validate_path(path)
        prefix = self.base(api)
        method = method.upper()
        safe = method == 'GET' or (read_only and method == 'POST' and api == 'jira' and path == '/search/jql')
        headers = {'Accept': 'application/json', 'Content-Type': 'application/json',
                   'Authorization': self.auth, 'User-Agent': f'super-tools-jira-cli/{__version__}'}
        body = None if data is None else json.dumps(data).encode('utf-8')
        req = urllib.request.Request(prefix + path, data=body, headers=headers, method=method)
        for attempt in range(4):
            try:
                with self.opener.open(req, timeout=self.timeout) as response:
                    content = response.read()
                    return json.loads(content) if content else {'ok': True}
            except urllib.error.HTTPError as exc:
                retry = exc.headers.get('Retry-After', '') if exc.headers else ''
                delay = float(2 ** attempt)
                try:
                    delay = max(0.0, float(retry))
                except ValueError:
                    if retry:
                        try:
                            delay = max(0.0, email.utils.parsedate_to_datetime(retry).timestamp() - time.time())
                        except (ValueError, TypeError, OverflowError):
                            pass
                if safe and exc.code in (429, 502, 503, 504) and attempt < 3 and delay <= 60:
                    time.sleep(delay)
                    continue
                detail = exc.read(8192).decode('utf-8', errors='replace')
                detail = detail.replace(self.auth, '[REDACTED]').replace(self.token, '[REDACTED]')
                uncertain = not safe and (exc.code >= 500 or exc.code in (408, 409))
                suffix = ' Write outcome may be uncertain; inspect Jira before retrying.' if uncertain else ''
                if exc.code == 429:
                    suffix += f' Rate limited; Retry-After={retry or "not provided"}.'
                raise JiraError(f'HTTP {exc.code}: {detail}{suffix}', exc.code, uncertain) from None
            except (urllib.error.URLError, TimeoutError, OSError, ValueError):
                suffix = ' Inspect Jira before retrying: the write may have succeeded.' if not safe else ''
                raise JiraError('Network/TLS error or invalid JSON response.' + suffix, uncertain=not safe) from None
        raise JiraError('Read retries exhausted.')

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
