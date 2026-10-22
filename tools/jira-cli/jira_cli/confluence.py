"""Confluence commands: the `confluence` group over Confluence REST v2, and v1 where v2 has no equivalent."""
from __future__ import annotations

import argparse
from collections.abc import Callable
from typing import Any

from .client import Client, JiraError
from .config import Settings

Leaf = Callable[..., argparse.ArgumentParser]


def add_commands(leaf: Leaf, sub: Any) -> None:
    """Add the confluence subcommands to `sub`; `leaf` adds one parser carrying the global options."""
    leaf(sub, 'whoami', help='Test authentication and show your Confluence identity.')


def dispatch(args: argparse.Namespace, client: Client, settings: Settings) -> Any:
    """Run one confluence command and return what it prints."""
    action = args.action
    if action == 'whoami':
        return client.request('GET', '/user/current', api='confluence-v1')
    raise JiraError('Unknown confluence command.')
