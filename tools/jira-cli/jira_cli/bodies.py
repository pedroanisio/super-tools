"""Body formats: plain text to storage XHTML, checked pass-through of storage, ADF and wiki markup, and ADF to text."""
from __future__ import annotations

import argparse
import json
import re
from typing import Any
from xml.sax.saxutils import escape

from .client import JiraError
from .common import read_text

FORMATS = ('plain', 'storage', 'atlas_doc_format', 'wiki')
NOT_XML = re.compile('[\x00-\x08\x0b\x0c\x0e-\x1f￾￿]')


def storage(text: str) -> str:
    """`text` as storage XHTML: one escaped <p> per line, Markdown and markup not interpreted."""
    if NOT_XML.search(text):
        raise JiraError('Body contains a control character not allowed in XML.')
    lines = text.replace('\r\n', '\n').rstrip('\n').split('\n')
    return ''.join(f'<p>{escape(line)}</p>' for line in lines)


def checked_adf(text: str) -> str:
    """`text` unchanged once it parses as an ADF doc node; raise JiraError otherwise."""
    try:
        doc = json.loads(text)
    except json.JSONDecodeError as exc:
        raise JiraError(f'ADF body is not JSON: {exc}') from None
    if not (isinstance(doc, dict) and doc.get('type') == 'doc' and type(doc.get('version')) is int
            and isinstance(doc.get('content'), list)):
        raise JiraError('ADF body must be a doc node: {"type": "doc", "version": 1, "content": [...]}.')
    return text


def flatten(node: Any) -> str:
    """The plain text of an ADF node; block children of doc and lists are joined by newlines."""
    if isinstance(node, str):
        return node
    if not isinstance(node, dict):
        return ''
    if node.get('type') == 'text':
        return str(node.get('text', ''))
    parts = [flatten(n) for n in node.get('content', [])]
    return ('\n' if node.get('type') in ('doc', 'bulletList', 'orderedList') else '').join(parts)


def body_options(parser: argparse.ArgumentParser, required: bool = True) -> Any:
    """Add --body / --body-file and --body-format; return the group so callers can add other body sources."""
    group = parser.add_mutually_exclusive_group(required=required)
    group.add_argument('--body', help='Plain text, one paragraph per line, sent as storage (not Markdown).')
    group.add_argument('--body-file', help='UTF-8 file, or - for stdin, in --body-format.')
    parser.add_argument('--body-format', choices=FORMATS, help='Format of --body-file (default plain).')
    return group


def body_of(args: argparse.Namespace) -> dict[str, str] | None:
    """The {representation, value} body the options describe, or None when none was given."""
    fmt = args.body_format or 'plain'
    if args.body is not None:
        if args.body_format:
            raise JiraError('--body-format needs --body-file; --body is always plain text.')
        text = args.body
    elif args.body_file:
        text = read_text(args.body_file)
    else:
        return None
    if not text.strip():
        raise JiraError('Body must not be empty.')
    if fmt == 'plain':
        return {'representation': 'storage', 'value': storage(text)}
    if fmt == 'atlas_doc_format':
        checked_adf(text)
    return {'representation': fmt, 'value': text}


def value_of(args: argparse.Namespace) -> str:
    """The raw text of --value or --value-file; raise JiraError when it is empty."""
    text = args.value if args.value is not None else read_text(args.value_file)
    if not text.strip():
        raise JiraError('Value must not be empty.')
    return text
