"""Command parser and Jira operations."""
from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence
import json
import os
from pathlib import Path
import sys
from typing import Any

from . import __version__
from .client import API_BASES, Client, JiraError, query, segment, validate_path
from .config import Settings, config_path, load, resolve, save_profile

EPIC_LINK = 'com.pyxis.greenhopper.jira:gh-epic-link'
EPIC_LABEL = 'com.pyxis.greenhopper.jira:gh-epic-label'


def adf(text: str) -> dict[str, Any]:
    """`text` as an Atlassian Document Format document: one paragraph per line, no Markdown."""
    return {'type': 'doc', 'version': 1, 'content': [
        {'type': 'paragraph', 'content': [{'type': 'text', 'text': line}] if line else []}
        for line in text.split('\n')]}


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


def options(parser: argparse.ArgumentParser, suppressed: bool = False) -> None:
    """Add the global options; `suppressed` levels only override what an outer level set."""
    default = argparse.SUPPRESS if suppressed else None
    parser.add_argument('--profile', default=argparse.SUPPRESS if suppressed else os.getenv('JIRA_PROFILE', 'default'))
    parser.add_argument('--config', default=default, help='Profile JSON path.')
    parser.add_argument('--url', default=default)
    parser.add_argument('--email', default=default)
    parser.add_argument('--project', default=default)
    parser.add_argument('--format', choices=['json', 'table'], default=argparse.SUPPRESS if suppressed else 'json')
    parser.add_argument('--timeout', type=positive, default=argparse.SUPPRESS if suppressed else 45)


def writing(parser: argparse.ArgumentParser, destructive: bool = False) -> None:
    """Add --apply/--dry-run, and --yes for a deletion."""
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--apply', action='store_true', help='Execute this write; default is preview only.')
    group.add_argument('--dry-run', action='store_true', help='Preview the write; may read metadata, never writes Jira.')
    if destructive:
        parser.add_argument('--yes', action='store_true', help='Required with --apply for deletion.')


def body_options(parser: argparse.ArgumentParser) -> None:
    """Add the required --body / --body-file pair."""
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--body', help='Plain text, converted to Jira ADF (not Markdown).')
    group.add_argument('--body-file', help='UTF-8 plain text file, or - for stdin.')


def field_options(parser: argparse.ArgumentParser) -> None:
    """Add the issue field options shared by issue create and issue edit."""
    parser.add_argument('--summary')
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--description')
    group.add_argument('--description-file', help='Plain text file, or - for stdin.')
    parser.add_argument('--fields-file', help='JSON object of raw Jira fields; explicit options override these values.')
    parser.add_argument('--parent', help='Parent issue key (epic or parent of a subtask).')
    parser.add_argument('--parent-field', default='auto', help='auto, parent, or legacy Epic Link field ID.')
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--labels', help='Comma-separated labels; replaces the complete label list.')
    group.add_argument('--clear-labels', action='store_true')
    parser.add_argument('--priority', help='Priority name, e.g. High.')


def build_parser() -> argparse.ArgumentParser:
    """The full command tree; global options are accepted at every level."""
    p = argparse.ArgumentParser(prog='jira-cli', description='General Jira Cloud CLI. JSON output by default. Writes preview unless --apply is supplied.')
    p.add_argument('--version', action='version', version=__version__)
    options(p)
    root = p.add_subparsers(dest='command', required=True)

    def leaf(sub: Any, name: str, **kwargs: Any) -> argparse.ArgumentParser:
        node: argparse.ArgumentParser = sub.add_parser(name, **kwargs)
        options(node, suppressed=True)
        return node

    def group(name: str) -> Any:
        node = leaf(root, name)
        return node.add_subparsers(dest='action', required=True)

    leaf(root, 'configure', help='Save non-secret connection settings for a named profile.')
    leaf(root, 'profiles', help='List configured profiles (no token storage).')
    leaf(root, 'whoami', help='Test authentication and show your Jira identity.')
    projects = group('projects')
    q = leaf(projects, 'list'); q.add_argument('--limit', type=nonnegative, default=0)
    q = leaf(projects, 'get'); q.add_argument('key')
    q = leaf(projects, 'types')
    q = leaf(projects, 'fields'); q.add_argument('--type', required=True)
    q = leaf(root, 'search', help='Search with JQL; use --limit 0 for all results.')
    q.add_argument('jql'); q.add_argument('--limit', type=nonnegative, default=100)
    q.add_argument('--fields', default='summary,status,issuetype,assignee,parent,labels')
    q = leaf(root, 'fields'); q.add_argument('--contains', default='')
    q = leaf(root, 'users'); q.add_argument('query'); q.add_argument('--limit', type=positive, default=50)
    issues = group('issue')
    q = leaf(issues, 'get'); q.add_argument('key'); q.add_argument('--fields', default='*all')
    q = leaf(issues, 'create'); q.add_argument('--type', default='Task'); field_options(q); writing(q)
    q = leaf(issues, 'edit'); q.add_argument('key'); field_options(q); writing(q)
    q = leaf(issues, 'delete'); q.add_argument('key'); q.add_argument('--subtasks', action='store_true'); writing(q, True)
    q = leaf(issues, 'transitions'); q.add_argument('key')
    q = leaf(issues, 'move'); q.add_argument('key'); q.add_argument('transition', help='Available transition name or ID; use issue transitions to inspect.')
    q.add_argument('--fields-file'); writing(q)
    q = leaf(issues, 'assign'); q.add_argument('key')
    g = q.add_mutually_exclusive_group(required=True)
    g.add_argument('--account-id', help='Exact Jira account ID; user names are never guessed.')
    g.add_argument('--unassign', action='store_true'); writing(q)
    comments = group('comments')
    q = leaf(comments, 'list'); q.add_argument('key'); q.add_argument('--limit', type=nonnegative, default=0)
    q = leaf(comments, 'add'); q.add_argument('key'); body_options(q); writing(q)
    q = leaf(comments, 'edit'); q.add_argument('key'); q.add_argument('comment_id'); body_options(q); writing(q)
    q = leaf(comments, 'delete'); q.add_argument('key'); q.add_argument('comment_id'); writing(q, True)
    links = group('links')
    leaf(links, 'types')
    q = leaf(links, 'list'); q.add_argument('key')
    q = leaf(links, 'create'); q.add_argument('source'); q.add_argument('target'); q.add_argument('--type', default='Blocks'); writing(q)
    q = leaf(links, 'delete'); q.add_argument('link_id'); writing(q, True)
    q = leaf(root, 'api', help='Raw JSON request to a path relative to an API family base. No file/binary uploads.')
    q.add_argument('method', choices=['GET', 'POST', 'PUT', 'DELETE'])
    q.add_argument('path', help='e.g. /project/search, relative to the --api base')
    q.add_argument('--api', choices=list(API_BASES), default='jira',
                   help='jira (/rest/api/3, default), confluence (/wiki/api/v2) or confluence-v1 (/wiki/rest/api).')
    q.add_argument('--data-file', help='JSON object body, or - for stdin.'); writing(q, True)
    return p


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


def require_project(settings: Settings) -> str:
    """The default project; raise JiraError when none is configured."""
    if not settings.project:
        raise JiraError('Set a default project with configure --project, JIRA_PROJECT, or --project.')
    return settings.project


def metadata(client: Client, project: str, issue_type: str | None = None) -> Any:
    """The project's creatable issue types, or (the chosen type, its create fields by id)."""
    base = '/issue/createmeta/' + segment(project) + '/issuetypes'
    types = client.pages(base, 'issueTypes')
    if issue_type is None:
        return types
    chosen = select(types, issue_type, 'Issue type')
    fields = client.pages(base + '/' + segment(chosen['id']), 'fields')
    return chosen, {f['fieldId']: f for f in fields}


def fields_for(args: argparse.Namespace) -> dict[str, Any]:
    """The fields object built from --fields-file, overridden by the explicit field options."""
    fields = read_object(args.fields_file)
    if args.summary is not None:
        fields['summary'] = args.summary
    text = read_text(args.description_file) if args.description_file else args.description
    if text is not None:
        fields['description'] = adf(text) if text else None
    if args.labels is not None:
        labels = [s.strip() for s in args.labels.split(',') if s.strip()]
        if any(any(c.isspace() for c in s) for s in labels):
            raise JiraError('Labels must not contain whitespace.')
        fields['labels'] = list(dict.fromkeys(labels))
    if args.clear_labels:
        fields['labels'] = []
    if args.priority:
        fields['priority'] = {'name': args.priority}
    return fields


def parent_field(args: argparse.Namespace, available: dict[str, Any]) -> str:
    """The field that carries --parent: the explicit one, else parent, else the single legacy Epic Link."""
    if args.parent_field != 'auto':
        key: str = args.parent_field
    elif 'parent' in available:
        key = 'parent'
    else:
        keys = [k for k, f in available.items() if f.get('schema', {}).get('custom') == EPIC_LINK]
        if len(keys) != 1:
            raise JiraError('Cannot determine parent field; inspect project fields and use --parent-field.')
        key = keys[0]
    if key not in available:
        raise JiraError(f'Parent field {key} is not on the relevant screen.')
    return key


def validate_create(fields: dict[str, Any], available: dict[str, Any]) -> None:
    """Raise JiraError when a required field without default is empty or a field is off the create screen."""
    unknown = set(fields) - set(available) - {'project', 'issuetype'}
    missing = [key for key, f in available.items() if f.get('required') and not f.get('hasDefaultValue')
               and (key not in fields or fields[key] is None or fields[key] == '' or fields[key] == [])]
    if missing or unknown:
        raise JiraError(f'Required fields missing: {missing}; fields absent from create screen: {sorted(unknown)}. Use projects fields and --fields-file.')


def dispatch(args: argparse.Namespace, client: Client, settings: Settings) -> Any:
    """Run one Jira command and return what it prints."""
    command, action = args.command, getattr(args, 'action', None)
    if command == 'whoami':
        return client.request('GET', '/myself')
    if command == 'projects':
        if action == 'list':
            return client.pages('/project/search', limit=args.limit)
        if action == 'get':
            return client.request('GET', '/project/' + segment(args.key))
        project = require_project(settings)
        if action == 'types':
            return metadata(client, project)
        typ, fields = metadata(client, project, args.type)
        return {'issue_type': typ, 'fields': fields}
    if command == 'search':
        return client.search(args.jql, args.fields.split(','), args.limit)
    if command == 'fields':
        fields = client.request('GET', '/field')
        return [f for f in fields if args.contains.casefold() in f.get('name', '').casefold()]
    if command == 'users':
        return client.pages(query('/user/search', {'query': args.query}), limit=args.limit)
    if command == 'issue':
        path = '/issue/' + segment(args.key) if hasattr(args, 'key') else '/issue'
        if action == 'get':
            return client.request('GET', query(path, {'fields': args.fields}))
        if action == 'delete':
            return mutate(client, args, 'DELETE', query(path, {'deleteSubtasks': str(args.subtasks).lower()}))
        if action in ('transitions', 'move'):
            transitions = client.request('GET', query(path + '/transitions', {'expand': 'transitions.fields'}))['transitions']
            if action == 'transitions':
                return transitions
            chosen = select(transitions, args.transition, 'Transition')
            payload: dict[str, Any] = {'transition': {'id': chosen['id']}}
            fields = read_object(args.fields_file)
            if fields:
                payload['fields'] = fields
            missing = [k for k, f in chosen.get('fields', {}).items()
                       if f.get('required') and not f.get('hasDefaultValue') and not fields.get(k)]
            if missing:
                raise JiraError('Transition requires fields via --fields-file: ' + ', '.join(missing))
            return mutate(client, args, 'POST', path + '/transitions', payload)
        if action == 'assign':
            return mutate(client, args, 'PUT', path + '/assignee', {'accountId': None if args.unassign else args.account_id})
        fields = fields_for(args)
        if action == 'create':
            project = require_project(settings)
            typ, available = metadata(client, project, args.type)
            fields['project'] = {'key': project}
            fields['issuetype'] = {'id': typ['id']}
            for key, meta in available.items():
                if meta.get('schema', {}).get('custom') == EPIC_LABEL:
                    fields.setdefault(key, fields.get('summary'))
        else:
            available = client.request('GET', path + '/editmeta')['fields']
            if 'status' in fields:
                raise JiraError('Use issue move to change status through an available transition.')
        if args.parent:
            key = parent_field(args, available)
            fields[key] = {'key': args.parent} if key == 'parent' else args.parent
        if action == 'create':
            validate_create(fields, available)
        else:
            unknown = set(fields) - set(available)
            if unknown:
                raise JiraError(f'Fields are not editable: {sorted(unknown)}')
        if not fields:
            raise JiraError('No fields supplied.')
        return mutate(client, args, 'POST' if action == 'create' else 'PUT', path, {'fields': fields})
    if command == 'comments':
        path = '/issue/' + segment(args.key) + '/comment'
        if action == 'list':
            return client.pages(path, 'comments', args.limit)
        if action in ('edit', 'delete'):
            path += '/' + segment(args.comment_id)
        if action == 'delete':
            return mutate(client, args, 'DELETE', path)
        text = read_text(args.body_file) if args.body_file else args.body
        if not text or not text.strip():
            raise JiraError('Comment body must not be empty.')
        return mutate(client, args, 'POST' if action == 'add' else 'PUT', path, {'body': adf(text)})
    if command == 'links':
        if action == 'types':
            return client.request('GET', '/issueLinkType')['issueLinkTypes']
        if action == 'list':
            return client.request('GET', query('/issue/' + segment(args.key), {'fields': 'issuelinks'}))['fields'].get('issuelinks', [])
        if action == 'delete':
            return mutate(client, args, 'DELETE', '/issueLink/' + segment(args.link_id))
        if args.source == args.target:
            raise JiraError('Source and target must differ.')
        typ = select(client.request('GET', '/issueLinkType')['issueLinkTypes'], args.type, 'Link type')
        data = {'type': {'id': typ['id']}, 'inwardIssue': {'key': args.source}, 'outwardIssue': {'key': args.target}}
        result = mutate(client, args, 'POST', '/issueLink', data)
        result['relationship'] = f"{args.source} {typ['outward']} {args.target}"
        return result
    if command == 'api':
        path = validate_path(args.path)
        body = read_object(args.data_file) if args.data_file else None
        if args.method == 'GET':
            if body is not None:
                raise JiraError('GET bodies are unsupported; put query parameters in the path.')
            return client.request('GET', path, api=args.api)
        return mutate(client, args, args.method, path, body, args.api)
    raise JiraError('Unknown command.')


def row_of(row: Any) -> dict[str, Any]:
    """The table columns for one result: issue, comment, link, or the identifying keys of anything else."""
    if not isinstance(row, dict):
        return {'value': str(row)}
    if 'fields' in row and 'key' in row:
        f = row['fields']
        return {'key': row['key'], 'type': (f.get('issuetype') or {}).get('name', ''),
                'status': (f.get('status') or {}).get('name', ''),
                'assignee': (f.get('assignee') or {}).get('displayName', ''), 'summary': f.get('summary', '')}
    if 'body' in row:
        return {'id': row.get('id', ''), 'author': row.get('author', {}).get('displayName', ''), 'body': flatten(row['body'])}
    if 'inwardIssue' in row or 'outwardIssue' in row:
        direction = 'inward' if 'inwardIssue' in row else 'outward'
        return {'id': row.get('id', ''), 'relation': row['type'].get(direction, ''), 'issue': row[direction + 'Issue']['key']}
    return ({k: row[k] for k in ('id', 'key', 'name', 'displayName', 'accountId', 'active', 'inward', 'outward') if k in row}
            or {'value': json.dumps(row, ensure_ascii=False)})


def display(value: Any, fmt: str, out: Callable[[str], None] = print) -> None:
    """Print `value` as indented JSON, or a non-empty list as a table with cells cut at 100 characters."""
    if fmt == 'json' or not isinstance(value, list) or not value:
        out(json.dumps(value, ensure_ascii=False, indent=2))
        return
    rows = [row_of(row) for row in value]
    headers = list(dict.fromkeys(k for row in rows for k in row))

    def clean(v: Any) -> str:
        return ''.join(c if c.isprintable() else ' ' for c in str(v)).strip()[:100]

    widths = {h: max(len(h), *(len(clean(row.get(h, ''))) for row in rows)) for h in headers}
    out('  '.join(h.upper().ljust(widths[h]) for h in headers))
    for row in rows:
        out('  '.join(clean(row.get(h, '')).ljust(widths[h]) for h in headers))


def main(argv: Sequence[str] | None = None) -> int:
    """Parse `argv`, run the command, print its result; return the exit status."""
    args = build_parser().parse_args(argv)
    try:
        if args.command == 'configure':
            result = save_profile(args)
        elif args.command == 'profiles':
            result = load(config_path(args))
        else:
            settings = resolve(args)
            client = Client(settings.url, settings.email, settings.token, args.timeout)
            result = dispatch(args, client, settings)
        display(result, args.format)
        return 0
    except BrokenPipeError:
        return 0
    except KeyboardInterrupt:
        print('Interrupted. If a write was in flight, inspect Jira before retrying.', file=sys.stderr)
        return 130
    except (JiraError, OSError, ValueError, KeyError, TypeError) as exc:
        error: dict[str, Any] = {'error': str(exc)}
        if isinstance(exc, JiraError):
            error.update(http_status=exc.status, write_outcome_uncertain=exc.uncertain)
        print(json.dumps(error, ensure_ascii=False), file=sys.stderr)
        return 1
