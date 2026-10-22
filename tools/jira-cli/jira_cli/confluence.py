"""Confluence commands: the `confluence` group over Confluence REST v2, and v1 where v2 has no equivalent."""
from __future__ import annotations

import argparse
from collections.abc import Callable
import time
from typing import Any

from .client import Client, JiraError, segment
from .common import nonnegative
from .config import Settings

Leaf = Callable[..., argparse.ArgumentParser]

POLL_INTERVAL = 2.0
MAX_WAIT = 3600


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


def add_commands(leaf: Leaf, sub: Any) -> None:
    """Add the confluence subcommands to `sub`; `leaf` adds one parser carrying the global options."""

    def group(name: str, **kwargs: Any) -> Any:
        return leaf(sub, name, **kwargs).add_subparsers(dest='op', required=True)

    leaf(sub, 'whoami', help='Test authentication and show your Confluence identity.')
    tasks = group('longtask', help='Long-running Confluence tasks (copy, archive, space delete).')
    q = leaf(tasks, 'list'); q.add_argument('--limit', type=nonnegative, default=0)
    q = leaf(tasks, 'get'); q.add_argument('task_id')
    q.add_argument('--wait', type=wait_seconds, default=0, help='Seconds to wait for the task to finish (default 0).')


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
    raise JiraError('Unknown confluence command.')
