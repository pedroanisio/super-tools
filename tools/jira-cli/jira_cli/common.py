"""Helpers shared by the Jira and Confluence commands: inputs, argument types and guarded writes."""
from __future__ import annotations

import argparse
import json
import mimetypes
import os
from pathlib import Path
import sys
from typing import Any

from .client import API_BASES, Client, JiraError


def read_text(path: str) -> str:
    """The UTF-8 text of `path`, or of stdin when `path` is '-'."""
    return sys.stdin.read() if path == '-' else Path(path).read_text(encoding='utf-8')


def read_object(path: str | None) -> dict[str, Any]:
    """The JSON object in `path` ({} when no path); raise JiraError when it is not an object."""
    if not path:
        return {}
    obj = json.loads(read_text(path))
    if not isinstance(obj, dict):
        raise JiraError('JSON file must contain an object.')
    return obj


def select(values: list[dict[str, Any]], target: str, kind: str) -> dict[str, Any]:
    """The one entry whose id equals `target` or whose name matches it case-insensitively."""
    matched = [v for v in values if str(v.get('id')) == target or v.get('name', '').casefold() == target.casefold()]
    if len(matched) != 1:
        choices = ', '.join(f"{v.get('name')} ({v.get('id')})" for v in values)
        raise JiraError(f'{kind} {target!r} is missing or ambiguous. Available: {choices}')
    return matched[0]


def positive(value: str) -> int:
    """argparse type: an integer above 0."""
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError('must be positive')
    return number


def nonnegative(value: str) -> int:
    """argparse type: an integer of 0 or more (0 means all)."""
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError('must be >= 0; 0 means all')
    return number


def writing(parser: argparse.ArgumentParser, destructive: bool = False) -> None:
    """Add --apply/--dry-run, and --yes for a deletion."""
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--apply', action='store_true', help='Execute this write; default is preview only.')
    group.add_argument('--dry-run', action='store_true', help='Preview the write; may read metadata, never writes Jira.')
    if destructive:
        parser.add_argument('--yes', action='store_true', help='Required with --apply for deletion.')


def mutate(client: Client, args: argparse.Namespace, method: str, path: str, data: Any = None,
           api: str = 'jira') -> dict[str, Any]:
    """The write as a preview, or its result when --apply (and --yes for DELETE) was given."""
    preview = {'dry_run': True, 'method': method, 'path': API_BASES[api] + path, 'body': data}
    if not args.apply:
        return preview
    if method == 'DELETE' and not getattr(args, 'yes', False):
        raise JiraError('Deletion requires both --apply and --yes.')
    result = client.request(method, path, data, api=api)
    return {'applied': True, 'method': method, 'path': API_BASES[api] + path, 'result': result}


def upload(client: Client, args: argparse.Namespace, path: str, fields: dict[str, str], files: list[str],
           api: str = 'confluence-v1', method: str = 'POST') -> dict[str, Any]:
    """The multipart upload of `files` as a preview naming each file's size and media type, or its result with --apply."""
    for f in files:
        if not (Path(f).is_file() and os.access(f, os.R_OK)):
            raise JiraError(f'{f} is not a readable file.')
    described = [{'name': Path(f).name, 'bytes': Path(f).stat().st_size,
                  'media_type': mimetypes.guess_type(f)[0] or 'application/octet-stream'} for f in files]
    target = API_BASES[api] + path
    if not args.apply:
        return {'dry_run': True, 'method': method, 'path': target, 'fields': fields, 'files': described}
    parts = [('file', d['name'], d['media_type'], Path(f).read_bytes()) for d, f in zip(described, files)]
    result = client.upload(path, fields, parts, api=api, method=method)
    return {'applied': True, 'method': method, 'path': target, 'result': result}
