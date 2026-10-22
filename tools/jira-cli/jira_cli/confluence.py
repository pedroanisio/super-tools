"""Confluence commands: the `confluence` group over Confluence REST v2, and v1 where v2 has no equivalent."""
from __future__ import annotations

import argparse
from collections.abc import Callable
import time
from typing import Any

from .bodies import checked_adf, value_of
from .client import Client, JiraError, segment
from .common import nonnegative
from .config import Settings

Leaf = Callable[..., argparse.ArgumentParser]

POLL_INTERVAL = 2.0
MAX_WAIT = 3600
CONVERSIONS = {
    'atlas_doc_format': ('editor', 'export_view', 'storage', 'styled_view', 'view'),
    'storage': ('atlas_doc_format', 'editor', 'export_view', 'styled_view', 'view'),
    'editor': ('storage',),
}
TARGETS = sorted({t for targets in CONVERSIONS.values() for t in targets})


def wait_seconds(value: str) -> int:
    """argparse type: seconds to wait for a long task, 0 (do not wait) to MAX_WAIT."""
    number = int(value)
    if not 0 <= number <= MAX_WAIT:
        raise argparse.ArgumentTypeError(f'must be between 0 and {MAX_WAIT}')
    return number


def poll(fetch: Callable[[], Any], finished: Callable[[Any], bool], wait: float,
         interval: float = POLL_INTERVAL, sleep: Callable[[float], None] | None = None) -> tuple[Any, bool]:
    """Call `fetch` until `finished` accepts its result; return (last result, finished).

    The number of attempts is fixed up front, wait // interval + 1, so the loop ends even when the
    remote side never reports completion.
    """
    pause = sleep or time.sleep
    attempts = int(wait // interval) + 1
    for attempt in range(attempts):
        result = fetch()
        if finished(result):
            return result, True
        if attempt < attempts - 1:
            pause(interval)
    return result, False


def await_task(client: Client, task_id: str, wait: float) -> dict[str, Any]:
    """The long task `task_id` once finished, polling up to `wait` seconds; raise JiraError on failure or timeout."""
    task, done = poll(lambda: client.request('GET', '/longtask/' + segment(task_id), api='confluence-v1'),
                      lambda t: bool(t.get('finished')), wait)
    if not done:
        raise JiraError(f'Long task {task_id} still running after {wait:g} s ({task.get("percentageComplete")}%); '
                        f'check it with confluence longtask get {task_id}.')
    if not task.get('successful'):
        messages = '; '.join(str(m.get('translation') or m.get('key') or m) if isinstance(m, dict) else str(m)
                             for m in task.get('messages') or [])
        raise JiraError(f'Long task {task_id} failed: {messages or "no message"}')
    return dict(task)


def convert(client: Client, value: str, source: str, target: str, wait: float) -> dict[str, Any]:
    """`value` converted from `source` to `target` by the v1 async converter, polling up to `wait` seconds."""
    if target not in CONVERSIONS.get(source, ()):
        supported = '; '.join(f"{s} to {', '.join(t)}" for s, t in CONVERSIONS.items())
        raise JiraError(f'Unsupported conversion {source} to {target}. Supported: {supported}.')
    if source == 'atlas_doc_format':
        checked_adf(value)
    started = client.request('POST', '/contentbody/convert/async/' + segment(target),
                             {'representation': source, 'value': value}, api='confluence-v1')
    async_id = started.get('asyncId') if isinstance(started, dict) else None
    if not isinstance(async_id, str) or not async_id:
        raise JiraError('Conversion response has no asyncId.')
    result, done = poll(lambda: client.request('GET', '/contentbody/convert/async/' + segment(async_id),
                                               api='confluence-v1'),
                        lambda r: r.get('status') in ('COMPLETED', 'FAILED'), wait)
    if not done:
        raise JiraError(f'Conversion {async_id} still {result.get("status")} after {wait:g} s; its result is kept '
                        f'for 5 minutes at /contentbody/convert/async/{async_id} (api --api confluence-v1).')
    if result.get('status') == 'FAILED':
        raise JiraError(f'Conversion {async_id} failed: {result.get("error") or "no message"}')
    return dict(result)


def add_commands(leaf: Leaf, sub: Any) -> None:
    """Add the confluence subcommands to `sub`; `leaf` adds one parser carrying the global options."""

    def group(name: str, **kwargs: Any) -> Any:
        return leaf(sub, name, **kwargs).add_subparsers(dest='op', required=True)

    leaf(sub, 'whoami', help='Test authentication and show your Confluence identity.')
    tasks = group('longtask', help='Long-running Confluence tasks (copy, archive, space delete).')
    q = leaf(tasks, 'list'); q.add_argument('--limit', type=nonnegative, default=0)
    q = leaf(tasks, 'get'); q.add_argument('task_id')
    q.add_argument('--wait', type=wait_seconds, default=0, help='Seconds to wait for the task to finish (default 0).')
    q = leaf(sub, 'convert', help='Convert a body between storage, atlas_doc_format, editor and view formats.')
    q.add_argument('--from', dest='source', required=True, choices=list(CONVERSIONS))
    q.add_argument('--to', dest='target', required=True, choices=TARGETS)
    value = q.add_mutually_exclusive_group(required=True)
    value.add_argument('--value', help='The body, in the --from format.')
    value.add_argument('--value-file', help='UTF-8 file, or - for stdin, in the --from format.')
    q.add_argument('--wait', type=wait_seconds, default=30, help='Seconds to wait for the result (default 30).')


def dispatch(args: argparse.Namespace, client: Client, settings: Settings) -> Any:
    """Run one confluence command and return what it prints."""
    action, op = args.action, getattr(args, 'op', None)
    if action == 'whoami':
        return client.request('GET', '/user/current', api='confluence-v1')
    if action == 'longtask':
        if op == 'list':
            return client.cursor('/longtask', api='confluence-v1', limit=args.limit, page_size=100)
        if args.wait:
            return await_task(client, args.task_id, args.wait)
        return client.request('GET', '/longtask/' + segment(args.task_id), api='confluence-v1')
    if action == 'convert':
        return convert(client, value_of(args), args.source, args.target, args.wait)
    raise JiraError('Unknown confluence command.')
