"""HTTP fetching for spec-vendor: fallback URLs + a two-User-Agent strategy.

Spec hosts are fussy in opposite directions: some (e.g. w3.org) reject spoofed
browser User-Agents, while some CDNs (e.g. Adobe's) reject non-browser agents.
So each URL is tried with an honest tool UA first, then a browser UA on a
403/406/503. Each catalog file may also list `fallback_urls` (e.g. an Internet
Archive snapshot) tried in order after the primary.

Network access goes through an injected low-level `download` callable so callers
and tests can substitute their own — the default is `http_download`.
"""

from __future__ import annotations

import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Callable

from catalog import SpecFile

TOOL = "spec-vendor"
VERSION = "2.0.0"

# Honest tool UA first; browser-like UA only as a fallback on access denials.
UA_TOOL = f"{TOOL}/{VERSION} (spec vendoring; provenance-stamped)"
UA_BROWSER = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
DEFAULT_USER_AGENTS = (UA_TOOL, UA_BROWSER)
DEFAULT_TIMEOUT_SECONDS = 30.0

# A downloader: (url, timeout, user_agent) -> (body, content_type, final_url, status)
Downloader = Callable[[str, float, str], "tuple[bytes, str, str, int]"]

# Access-denial statuses that warrant retrying the same URL with a browser UA.
_UA_RETRY_STATUS = (403, 406, 503)


@dataclass
class FetchResult:
    body: bytes
    content_type: str
    requested_url: str
    final_url: str
    http_status: int
    used_fallback: bool
    user_agent: str


def http_download(url: str, timeout: float, ua: str) -> tuple[bytes, str, str, int]:
    """Fetch URL with a given User-Agent. Returns (body, ctype, final_url, status)."""
    request = urllib.request.Request(url, headers={"User-Agent": ua})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        body = response.read()
        content_type = response.headers.get("Content-Type", "application/octet-stream")
        return body, content_type, response.geturl(), getattr(response, "status", 200)


class FetchError(RuntimeError):
    """Every candidate URL (and UA) failed."""


def fetch_with_fallback(
    sf: SpecFile,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    *,
    download: Downloader = http_download,
    user_agents: tuple[str, ...] = DEFAULT_USER_AGENTS,
    log=None,
) -> FetchResult:
    """Try the primary URL then each fallback; per URL, honest UA then browser UA.

    Raises FetchError if every (url, ua) combination fails.
    """
    candidates = [(sf.url, False)] + [(u, True) for u in sf.fallback_urls]
    last_error: Exception | None = None

    for url, is_fallback in candidates:
        for i, ua in enumerate(user_agents):
            if log is not None:
                log.info(
                    "fetching %s%s%s", url,
                    " (fallback)" if is_fallback else "",
                    " (browser UA)" if i > 0 else "",
                )
            try:
                body, ctype, final_url, status = download(url, timeout, ua)
            except urllib.error.HTTPError as exc:
                last_error = exc
                if log is not None:
                    log.warning("fetch failed for %s: %s", url, exc)
                # Retry the SAME url with the next UA only on an access denial.
                if exc.code in _UA_RETRY_STATUS and i + 1 < len(user_agents):
                    continue
                break  # other HTTP errors: move to the next candidate URL
            except (urllib.error.URLError, OSError) as exc:
                last_error = exc
                if log is not None:
                    log.warning("fetch failed for %s: %s", url, exc)
                break  # network error: next candidate URL
            return FetchResult(
                body=body,
                content_type=ctype,
                requested_url=url,
                final_url=final_url,
                http_status=status,
                used_fallback=is_fallback,
                user_agent=ua,
            )

    raise FetchError(f"all sources failed; last error: {last_error}")
