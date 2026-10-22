"""Confluence commands: the `confluence` group over Confluence REST v2, and v1 where v2 has no equivalent."""
from __future__ import annotations

import argparse
from collections.abc import Callable
import html
import json
import re
import time
from typing import Any

from .bodies import body_of, body_options, checked_adf, flatten, value_of
from .client import Client, JiraError, atomic_write, query, segment
from .common import mutate, nonnegative, positive, upload, writing
from .config import Settings

Leaf = Callable[..., argparse.ArgumentParser]

POLL_INTERVAL = 2.0
MAX_WAIT = 3600
MAX_ARCHIVE = 300
USER_PAGE = 100
USERS_BULK = 100  # account ids per POST /users-bulk
EXCERPTS = ('highlight', 'indexed', 'none', 'highlight_unescaped', 'indexed_unescaped')
QUOTED = re.compile(r'"(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\'')
USER_FIELD = re.compile(r'(?<![\w.])user(?:\.(?:fullname|accountid|userkey))?\s*(?:!?[=~]|not\s+in\b|in\b)', re.I)
NOUNS = {'pages': 'page', 'blogposts': 'blog post', 'footer-comments': 'footer comment',
         'inline-comments': 'inline comment', 'attachments': 'attachment', 'comments': 'comment', 'spaces': 'space',
         'whiteboards': 'whiteboard', 'databases': 'database', 'folders': 'folder', 'custom-content': 'custom content'}
RESTRICTABLE = {'page': 'pages', 'blogpost': 'blogposts', 'database': 'databases', 'whiteboard': 'whiteboards',
                'folder': 'folders'}
RESTRICTION_STATES = ('OPEN', 'EDIT_RESTRICTED', 'VIEW_RESTRICTED')
# The operation/target pairs v1 POST /space/{key}/permission documents.
SPACE_OPERATIONS = {'create': ('page', 'blogpost', 'comment', 'attachment'), 'read': ('space',),
                    'delete': ('page', 'blogpost', 'comment', 'attachment', 'space'), 'export': ('space',),
                    'administer': ('space',), 'archive': ('page',), 'restrict_content': ('space',)}
PROPERTY_OWNERS = {'page': 'pages', 'blogpost': 'blogposts', 'attachment': 'attachments', 'comment': 'comments',
                   'space': 'spaces', 'whiteboard': 'whiteboards', 'database': 'databases', 'folder': 'folders',
                   'custom-content': 'custom-content'}
COMMENT_PARENTS = ('pageId', 'blogPostId', 'parentCommentId', 'attachmentId', 'customContentId')
TAG = re.compile(r'<[^>]*>')
HEX_COLOR = re.compile(r'#[0-9a-fA-F]{6}')
# Command group -> (v2 path segment, CQL content type).
CONTAINERS = {'folders': ('folders', 'folder'), 'whiteboards': ('whiteboards', 'whiteboard'),
              'databases': ('databases', 'database'), 'smart-links': ('embeds', 'embed')}
ARCHIVE_NOTE = ('v1 POST /content/archive is marked Experimental; it needs a paid plan (Premium for more than '
                'one page) and the Archive permission on each page.')
COPY_PARTS = {'attachments': 'copyAttachments', 'labels': 'copyLabels', 'permissions': 'copyPermissions',
              'properties': 'copyProperties', 'custom-contents': 'copyCustomContents'}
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


def with_task(client: Client, args: argparse.Namespace, result: dict[str, Any]) -> dict[str, Any]:
    """`result` of a write that started a long task, plus the finished task when --apply and --wait were given."""
    if args.apply and args.wait:
        task_id = (result.get('result') or {}).get('id')
        if not task_id:
            raise JiraError('The response names no long task to wait for.')
        result['task'] = await_task(client, str(task_id), args.wait)
    return result


def space(client: Client, ref: str) -> dict[str, Any]:
    """The v2 space that `ref` names: a numeric id, else a space key; raise JiraError when there is none."""
    if ref.isdigit():
        return dict(client.request('GET', '/spaces/' + segment(ref), api='confluence'))
    found = client.request('GET', query('/spaces', {'keys': ref}), api='confluence').get('results') or []
    matched = [s for s in found if s.get('key') == ref] or [s for s in found if str(s.get('key')).casefold() == ref.casefold()]
    if len(matched) != 1:
        raise JiraError(f'Space {ref!r} not found.')
    return dict(matched[0])


def space_id(client: Client, ref: str) -> str:
    """The numeric v2 id of the space that `ref` names; an id is returned without a request."""
    return ref if ref.isdigit() else str(space(client, ref)['id'])


def space_key(client: Client, ref: str) -> str:
    """The key of the space that `ref` names, for the v1 endpoints that address spaces by key."""
    return str(space(client, ref)['key']) if ref.isdigit() else ref


def plain(text: str) -> dict[str, Any]:
    """A v1 plain-text description."""
    return {'plain': {'value': text, 'representation': 'plain'}}


def row_of(row: dict[str, Any]) -> dict[str, Any] | None:
    """The table columns of a Confluence result, or None when `row` is not one."""
    if 'entityType' in row:
        return search_row(row)
    if isinstance(row.get('principal'), dict) and 'operation' in row:
        principal, operation = row['principal'], row['operation']
        if isinstance(operation, dict):  # a v2 space permission assignment
            return {'id': row.get('id', ''), 'principal_type': principal.get('type', ''),
                    'principal_id': principal.get('id', ''), 'operation': operation.get('key', ''),
                    'target': operation.get('targetType', '')}
        return {'operation': operation, 'principal_type': principal.get('principalType', ''),
                'principal_id': principal.get('principalId', ''), 'created': row.get('createdAt', '')}
    if {'key', 'value', 'version'} <= row.keys():
        return {'id': row.get('id', ''), 'key': row['key'], 'version': (row['version'] or {}).get('number', ''),
                'value': json.dumps(row['value'])}
    if {'prefix', 'name', 'id'} <= row.keys():
        return {'id': row['id'], 'prefix': row['prefix'], 'name': row['name']}
    if 'mediaType' in row and 'fileSize' in row:
        return {'id': row.get('id', ''), 'title': row.get('title', ''), 'media_type': row['mediaType'],
                'bytes': row['fileSize'], 'version': (row.get('version') or {}).get('number', ''),
                'comment': row.get('comment') or ''}
    if 'percentageComplete' in row:
        name = row.get('name') or {}
        return {'id': row.get('id', ''), 'name': name.get('translation') or name.get('key', '') if isinstance(name, dict) else name,
                'status': row.get('status', ''), 'percent': row['percentageComplete'], 'elapsed': row.get('elapsedTime', '')}
    if 'accountId' in row and 'publicName' in row:
        return {'account_id': row['accountId'], 'name': row.get('displayName') or row['publicName'],
                'type': row.get('accountType', ''), 'email': row.get('email') or '', 'status': row.get('accountStatus', '')}
    if row.keys() == {'id', 'type'}:  # an ancestor
        return {'id': row['id'], 'type': row['type']}
    if 'templateId' in row:
        return {'id': row['templateId'], 'name': row.get('name', ''), 'type': row.get('templateType', ''),
                'space': (row.get('space') or {}).get('key', ''), 'description': row.get('description') or ''}
    if 'localId' in row and 'status' in row and ('pageId' in row or 'blogPostId' in row):
        on = f"page {row['pageId']}" if row.get('pageId') else f"blogpost {row.get('blogPostId') or ''}"
        return {'id': row.get('id', ''), 'status': row['status'], 'on': on, 'assignee': row.get('assignedTo') or '',
                'due': row.get('dueAt') or '', 'text': body_text(row.get('body'))}
    if 'version' in row and any(key in row for key in COMMENT_PARENTS):
        version = row.get('version') or {}
        # Footer rows carry resolutionStatus too; only inline comments carry an inline marker.
        inline = 'inlineMarkerRef' in (row.get('properties') or {})
        kind = 'inline' if inline else 'reply' if 'parentCommentId' in row else 'footer'
        return {'id': row.get('id', ''), 'kind': kind,
                'resolution': row.get('resolutionStatus', '') if inline else '', 'author': version.get('authorId', ''),
                'created': version.get('createdAt', ''), 'text': body_text(row.get('body'))}
    if {'key', 'name', 'type', 'status'} <= row.keys() and 'fields' not in row:
        return {k: row[k] for k in ('id', 'key', 'name', 'type', 'status') if k in row}
    if 'title' in row and 'spaceId' in row and 'type' not in row:
        return {'id': row.get('id', ''), 'title': row['title'], 'status': row.get('status', ''), 'space': row['spaceId'],
                'version': (row.get('version') or {}).get('number', ''),
                **({'parent': row['parentId'] or ''} if 'parentId' in row else {})}
    if 'title' in row and 'id' in row:
        return {k: row.get(k, '') for k in ('id', 'title', 'status', 'type')}
    if 'number' in row and 'createdAt' in row:
        return {'number': row['number'], 'created': row['createdAt'], 'author': row.get('authorId', ''),
                'minor': row.get('minorEdit', ''), 'message': row.get('message', '')}
    return None


def body_text(body: Any) -> str:
    """The text of a v2 body: storage or view markup, or ADF (shown raw when it does not parse)."""
    body = body if isinstance(body, dict) else {}
    for fmt in ('storage', 'view', 'export_view', 'styled_view'):
        if isinstance(body.get(fmt), dict):
            return text_of(body[fmt].get('value') or '')
    adf = (body.get('atlas_doc_format') or {}).get('value') or ''
    try:
        return flatten(json.loads(adf))
    except ValueError:
        return adf


def text_of(markup: str) -> str:
    """The text of storage or view `markup`: tags dropped, entities decoded."""
    return html.unescape(TAG.sub('', markup))


def search_row(row: dict[str, Any]) -> dict[str, Any]:
    """The table columns of one v1 search result: content, space or user."""
    kind = row['entityType']
    content, user, found = row.get('content') or {}, row.get('user') or {}, row.get('space') or {}
    if kind == 'user':
        ident, title, where = user.get('accountId', ''), user.get('displayName') or row.get('title', ''), ''
    elif kind == 'space':
        ident = where = found.get('key', '')
        title = found.get('name') or row.get('title', '')
    else:
        ident, kind, title = content.get('id', ''), content.get('type', kind), content.get('title') or row.get('title', '')
        where = (row.get('resultGlobalContainer') or {}).get('title', '')
    return {'id': ident, 'type': kind, 'title': title, 'space': where, 'modified': row.get('lastModified', '')}


def search(args: argparse.Namespace, client: Client) -> Any:
    """Run confluence search: CQL over v1 /search, which no longer takes user fields."""
    if USER_FIELD.search(QUOTED.sub('""', args.cql)):
        raise JiraError('CQL on /search no longer supports the user fields (user, user.fullname, user.accountid, '
                        'user.userkey); use confluence users search for those.')
    params = {'cql': args.cql, 'excerpt': args.excerpt, 'includeArchivedSpaces': 'true' if args.include_archived_spaces else None}
    return client.cursor(query('/search', params), api='confluence-v1', limit=args.limit, page_size=100)


def user_search(client: Client, cql: str, limit: int) -> list[Any]:
    """Every user matching `cql` over v1 /search/user, paged by start and limit; `limit` 0 means all."""
    out: list[Any] = []
    while True:
        size = min(USER_PAGE, limit - len(out)) if limit else USER_PAGE
        response = client.request('GET', query('/search/user', {'cql': cql, 'start': len(out), 'limit': size}),
                                  api='confluence-v1')
        values = response.get('results') if isinstance(response, dict) else None
        if not isinstance(values, list):
            raise JiraError('Unexpected pagination response.')
        out.extend(values[:size])
        total = response.get('totalSize')
        if not values or (limit and len(out) >= limit) or (isinstance(total, int) and len(out) >= total):
            return out


def users_bulk(client: Client, value: str) -> list[Any]:
    """The v2 users for the comma-separated account ids in `value`, deduplicated, USERS_BULK ids per request."""
    ids = list(dict.fromkeys(a.strip() for a in value.split(',') if a.strip()))
    if not ids:
        raise JiraError('Give at least one account id.')
    out: list[Any] = []
    for start in range(0, len(ids), USERS_BULK):
        response = client.request('POST', '/users-bulk', {'accountIds': ids[start:start + USERS_BULK]},
                                  read_only=True, api='confluence')
        found = response.get('results') if isinstance(response, dict) else None
        if not isinstance(found, list):
            raise JiraError('Unexpected users-bulk response.')
        out.extend(found)
    return out


def users(args: argparse.Namespace, client: Client) -> Any:
    """Run one confluence users command; account ids are given, never looked up from names."""
    if args.op == 'search':
        return user_search(client, args.cql, args.limit)
    if args.op == 'get':
        return client.request('GET', query('/user', {'accountId': args.account_id}), api='confluence-v1')
    return users_bulk(client, args.account_ids)


def groups(args: argparse.Namespace, client: Client) -> Any:
    """Run one confluence groups command over v1, addressing groups by id."""
    if args.op == 'list':
        return client.cursor('/group', api='confluence-v1', limit=args.limit, page_size=100)
    if args.op == 'members':
        path = f'/group/{segment(args.group_id)}/membersByGroupId'
        return client.cursor(path, api='confluence-v1', limit=args.limit, page_size=100)
    if args.op == 'add-member':
        path = query('/group/userByGroupId', {'groupId': args.group_id})
        return mutate(client, args, 'POST', path, {'accountId': args.account_id}, 'confluence-v1')
    path = query('/group/userByGroupId', {'groupId': args.group_id, 'accountId': args.account_id})
    return mutate(client, args, 'DELETE', path, api='confluence-v1')


def tasks(args: argparse.Namespace, client: Client) -> Any:
    """Run one confluence tasks command over the v2 inline task group."""
    if args.op == 'list':
        params = {'body-format': 'storage', 'space-id': space_id(client, args.space) if args.space else None,
                  'page-id': args.page, 'blogpost-id': args.blogpost, 'assigned-to': args.assignee,
                  'status': args.status}
        return client.cursor(query('/tasks', params), api='confluence', limit=args.limit)
    base = '/tasks/' + segment(args.task_id)
    if args.op == 'get':
        return client.request('GET', query(base, {'body-format': 'storage'}), api='confluence')
    status = 'complete' if args.op == 'complete' else 'incomplete'
    return mutate(client, args, 'PUT', base, {'status': status}, 'confluence')


def comment_of(client: Client, comment_id: str, fmt: str | None = None) -> tuple[str, dict[str, Any]]:
    """('footer-comments' or 'inline-comments', the comment): v2 answers 404 for an id of the other kind."""
    for collection in ('footer-comments', 'inline-comments'):
        try:
            return collection, client.request('GET', query(f'/{collection}/{segment(comment_id)}', {'body-format': fmt}),
                                              api='confluence')
        except JiraError as exc:
            if exc.status != 404:
                raise
    raise JiraError(f'Comment {comment_id} not found as a footer or inline comment.', 404)


def container(args: argparse.Namespace) -> tuple[str, str, str]:
    """('pages' or 'blogposts', its id, the create-body key) for the page id or --blogpost given."""
    if (args.page_id is None) == (args.blogpost is None):
        raise JiraError('Give a page id or --blogpost ID (one of them).')
    if args.blogpost is not None:
        return 'blogposts', args.blogpost, 'blogPostId'
    return 'pages', args.page_id, 'pageId'


def selection(client: Client, args: argparse.Namespace, root: str, ident: str) -> dict[str, Any]:
    """inlineCommentProperties for --selection; the match count is counted in the rendered page unless given."""
    count = args.match_count
    if count is None:
        page = client.request('GET', query(f'/{root}/{segment(ident)}', {'body-format': 'view'}), api='confluence')
        count = text_of(((page.get('body') or {}).get('view') or {}).get('value') or '').count(args.selection)
        if not count:
            raise JiraError(f'{args.selection!r} does not occur in {NOUNS[root]} {ident}; inline comments anchor to '
                            'text on the rendered page.')
    if not 0 <= args.match_index < count:
        raise JiraError(f'The match index {args.match_index} is out of range: {count} '
                        f'match{"es" if count != 1 else ""} (the index is zero-based).')
    return {'textSelection': args.selection, 'textSelectionMatchCount': count, 'textSelectionMatchIndex': args.match_index}


def comment_add(args: argparse.Namespace, client: Client) -> Any:
    """Run comments add: a footer or inline comment on a page or blog post, or a reply of its parent's kind."""
    if sum(v is not None for v in (args.page_id, args.blogpost, args.reply_to)) != 1:
        raise JiraError('Give exactly one of a page id, --blogpost or --reply-to.')
    if args.reply_to is not None:
        if args.inline:
            raise JiraError('A reply takes the kind of its parent comment; drop --inline and --selection.')
        collection, _ = comment_of(client, args.reply_to)
        return mutate(client, args, 'POST', '/' + collection, {'parentCommentId': args.reply_to, 'body': body_of(args)},
                      'confluence')
    if (args.selection is not None or args.match_count is not None or args.match_index) and not args.inline:
        raise JiraError('--selection, --match-index and --match-count need --inline.')
    root, ident, key = container(args)
    body: dict[str, Any] = {key: ident, 'body': body_of(args)}
    if not args.inline:
        return mutate(client, args, 'POST', '/footer-comments', body, 'confluence')
    if not args.selection:
        raise JiraError('--inline needs --selection TEXT, the text the comment anchors to.')
    body['inlineCommentProperties'] = selection(client, args, root, ident)
    return mutate(client, args, 'POST', '/inline-comments', body, 'confluence')


def comments(args: argparse.Namespace, client: Client) -> Any:
    """Run one confluence comments command."""
    op = args.op
    if op == 'list':
        root, ident, _ = container(args)
        if args.resolution and args.kind != 'inline':
            raise JiraError('--resolution applies to inline comments; add --kind inline.')
        kinds = ('footer', 'inline') if args.kind == 'all' else (args.kind,)
        out: list[Any] = []
        for kind in kinds:
            params = {'body-format': 'storage', 'resolution-status': statuses(args.resolution)}
            path = query(f'/{root}/{segment(ident)}/{kind}-comments', params)
            out.extend(client.cursor(path, api='confluence', limit=args.limit))
        return out
    if op == 'add':
        return comment_add(args, client)
    if op == 'get':
        return comment_of(client, args.comment_id, args.body_format or 'storage')[1]
    collection, comment = comment_of(client, args.comment_id)
    path = f'/{collection}/{segment(args.comment_id)}'
    version = int((comment.get('version') or {}).get('number') or 0)
    if op == 'replies':
        return client.cursor(query(path + '/children', {'body-format': 'storage'}), api='confluence', limit=args.limit)
    if op == 'delete':
        return mutate(client, args, 'DELETE', path, api='confluence')
    if op == 'edit':
        update = {'version': {'number': version + 1, 'message': args.message or ''}, 'body': body_of(args)}
        return checked_put(client, args, path, update, path, version)
    if collection != 'inline-comments':
        raise JiraError(f'Comment {args.comment_id} is a footer comment; only inline comments can be resolved or reopened.')
    return checked_put(client, args, path, {'version': {'number': version + 1}, 'resolved': op == 'resolve'}, path, version)


def attachment_parent(client: Client, attachment_id: str) -> str:
    """The v1 content id that reaches an attachment: its page, blog post or custom content."""
    found = client.request('GET', '/attachments/' + segment(attachment_id), api='confluence')
    for key in ('pageId', 'blogPostId', 'customContentId'):
        if found.get(key):
            return str(found[key])
    raise JiraError(f'Attachment {attachment_id} names no page, blog post or custom content to reach it through.')


def attachment_fields(args: argparse.Namespace) -> dict[str, str]:
    """The text parts of an attachment upload: minorEdit always, comment when given."""
    fields = {'minorEdit': 'true' if args.minor else 'false'}
    if args.comment is not None:
        fields['comment'] = args.comment
    return fields


def attachments(args: argparse.Namespace, client: Client) -> Any:
    """Run one confluence attachments command: reads over v2, uploads and downloads over v1."""
    op = args.op
    if op == 'list':
        root, ident, _ = container(args)
        params = {'mediaType': args.media_type, 'filename': args.filename}
        return client.cursor(query(f'/{root}/{segment(ident)}/attachments', params), api='confluence', limit=args.limit)
    if op == 'upload':
        _, ident, _ = container(args)
        return upload(client, args, f'/content/{segment(ident)}/child/attachment', attachment_fields(args), [args.file],
                      method='PUT' if args.replace else 'POST')
    path = '/attachments/' + segment(args.attachment_id)
    if op == 'get':
        return client.request('GET', path, api='confluence')
    if op == 'delete':
        return mutate(client, args, 'DELETE', query(path, {'purge': 'true' if args.purge else None}), api='confluence')
    base = (f'/content/{segment(attachment_parent(client, args.attachment_id))}'
            f'/child/attachment/{segment(args.attachment_id)}')
    if op == 'download':
        return client.download(query(base + '/download', {'version': args.version}), args.out, 'confluence-v1',
                               args.overwrite)
    return upload(client, args, base + '/data', attachment_fields(args), [args.file])


def labelled(args: argparse.Namespace) -> tuple[str, str]:
    """('pages', 'blogposts' or 'attachments', its id) for the page id, --blogpost or --attachment given."""
    given = [(root, ident) for root, ident in (('pages', args.page_id), ('blogposts', args.blogpost),
                                                ('attachments', args.attachment)) if ident is not None]
    if len(given) != 1:
        raise JiraError('Give exactly one of a page id, --blogpost or --attachment.')
    return given[0]


def label_names(value: str) -> list[str]:
    """The distinct labels in comma-separated `value`, in order; whitespace is refused, as Confluence does."""
    names = list(dict.fromkeys(name.strip() for name in value.split(',') if name.strip()))
    if not names:
        raise JiraError('Give at least one label.')
    for name in names:
        if re.search(r'\s', name):
            raise JiraError(f'Label {name!r} contains whitespace; Confluence labels are single words.')
    return names


def labels(args: argparse.Namespace, client: Client) -> Any:
    """Run one confluence labels command: reads over v2, add and remove over v1 (v2 has no label writes)."""
    op = args.op
    if op in ('pages', 'blogposts', 'attachments'):
        try:
            found = client.request('GET', query('/label', {'name': args.label}), api='confluence-v1')
        except JiraError as exc:
            if exc.status != 404:
                raise
            raise JiraError(f'No label named {args.label!r}.', 404) from None
        params = {'space-id': space_id(client, args.space) if getattr(args, 'space', None) else None}
        path = query(f'/labels/{segment(found["label"]["id"])}/{op}', params)
        return client.cursor(path, api='confluence', limit=args.limit)
    root, ident = labelled(args)
    if op == 'list':
        return client.cursor(query(f'/{root}/{segment(ident)}/labels', {'prefix': args.prefix}), api='confluence',
                             limit=args.limit)
    path = f'/content/{segment(ident)}/label'
    if op == 'add':
        body = [{'prefix': 'global', 'name': name} for name in label_names(args.labels)]
        return mutate(client, args, 'POST', path, body, 'confluence-v1')
    status = client.request('GET', f'/{root}/{segment(ident)}', api='confluence').get('status')
    if status == 'archived':
        raise JiraError(f'{NOUNS[root].capitalize()} {ident} is archived; Confluence does not remove labels from archived '
                        'content. Restore it first.')
    # The query form, not /label/{name}: it is the one that keeps a '/' in the label.
    return mutate(client, args, 'DELETE', query(path, {'name': args.label}), api='confluence-v1')


def property_of(client: Client, owner: str, args: argparse.Namespace) -> dict[str, Any] | None:
    """The property `args.key` of the content at `owner` ('/pages/5'), or None when it has none."""
    found = client.cursor(query(owner + '/properties', {'key': args.key}), api='confluence', limit=1)
    return found[0] if found else None


def properties(args: argparse.Namespace, client: Client) -> Any:
    """Run one confluence properties command over the v2 content-properties endpoints."""
    root = PROPERTY_OWNERS[args.on]
    ident = space_id(client, args.target) if root == 'spaces' else args.target
    owner = f'/{root}/{segment(ident)}'
    if args.op == 'list':
        return client.cursor(query(owner + '/properties', {'key': args.key}), api='confluence', limit=args.limit)
    value: Any = None
    if args.op == 'set':
        try:
            value = json.loads(value_of(args))
        except ValueError as exc:
            raise JiraError(f'The property value is not JSON: {exc}.') from None
    found = property_of(client, owner, args)
    if found is None:
        if args.op == 'set':
            return mutate(client, args, 'POST', owner + '/properties', {'key': args.key, 'value': value}, 'confluence')
        raise JiraError(f'No property {args.key!r} on {NOUNS[root]} {args.target}.', 404)
    path = f'{owner}/properties/{segment(found["id"])}'
    if args.op == 'get':
        return found
    if args.op == 'delete':
        return mutate(client, args, 'DELETE', path, api='confluence')
    base = int((found.get('version') or {}).get('number') or 0)
    version: dict[str, Any] = {'number': base + 1}
    if args.message is not None:
        version['message'] = args.message
    try:
        return mutate(client, args, 'PUT', path, {'key': args.key, 'value': value, 'version': version}, 'confluence')
    except JiraError as exc:
        if exc.status != 409:
            raise
        current = (client.request('GET', path, api='confluence').get('version') or {}).get('number')
        raise JiraError(f'Version conflict: property {args.key} on {NOUNS[root]} {args.target} is now at version '
                        f'{current}; this change was based on version {base}. Re-read it and set it again. '
                        f'Server said: {exc}', 409) from None


def principals(args: argparse.Namespace) -> list[dict[str, str]]:
    """The v2 principals named by --user and --group, users first."""
    return ([{'principalType': 'user', 'principalId': p} for p in args.user or []]
            + [{'principalType': 'group', 'principalId': p} for p in args.group or []])


def lockout(args: argparse.Namespace) -> dict[str, Any]:
    """The allow-self-lockout query for a permission write; opting in needs --yes with --apply."""
    if not args.allow_self_lockout:
        return {}
    if args.apply and not args.yes:
        raise JiraError('--allow-self-lockout can remove your own access; add --yes to confirm.')
    return {'allow-self-lockout': 'true'}


def permissions(args: argparse.Namespace, client: Client) -> Any:
    """Run one confluence permissions command over the v2 restriction-state and permissions endpoints."""
    op = args.op
    base = f'/{RESTRICTABLE[args.on]}/{segment(args.content_id)}'
    if op == 'get':
        return {'state': client.request('GET', base + '/restriction-state', api='confluence').get('state'),
                'permissions': client.cursor(base + '/permissions', api='confluence')}
    if op == 'state':
        if args.state is None:
            return client.request('GET', base + '/restriction-state', api='confluence')
        return mutate(client, args, 'PUT', query(base + '/restriction-state', lockout(args)), {'state': args.state},
                      'confluence')
    who = principals(args)
    if op == 'list':
        if len(who) > 1:
            raise JiraError('Give at most one --user or --group.')
        params = {'operation': args.operation, 'principal-type': who[0]['principalType'] if who else None,
                  'principal-id': who[0]['principalId'] if who else None}
        return client.cursor(query(base + '/permissions', params), api='confluence', limit=args.limit)
    if op == 'remove':
        if not (len(who) == 1 and not args.all) and not (args.all and not who and not args.operation):
            raise JiraError('Give one --user or --group, or --all alone (every direct permission).')
        params = {} if args.all else {'operation': args.operation, 'principal-type': who[0]['principalType'],
                                      'principal-id': who[0]['principalId']}
        return mutate(client, args, 'DELETE', query(base + '/permissions', {**params, **lockout(args)}), api='confluence')
    if not who:
        raise JiraError('Give at least one --user or --group.')
    body = {'permissions': [{'operation': args.operation, 'principals': who}]}
    return mutate(client, args, 'POST' if op == 'add' else 'PUT', query(base + '/permissions', lockout(args)), body,
                  'confluence')


def space_permissions(args: argparse.Namespace, client: Client) -> Any:
    """Run one confluence space-permissions command: reads over v2, add and remove over v1 (v2 has no writes)."""
    if args.op == 'available':
        return client.cursor('/space-permissions', api='confluence', limit=args.limit)
    if args.op == 'list':
        return client.cursor(f'/spaces/{segment(space_id(client, args.space))}/permissions', api='confluence',
                             limit=args.limit)
    path = '/space/' + segment(space_key(client, args.space)) + '/permission'
    if args.op == 'remove':
        return mutate(client, args, 'DELETE', f'{path}/{segment(args.permission_id)}', api='confluence-v1')
    subjects = [('user', u) for u in args.user or []] + [('group', g) for g in args.group or []]
    if len(subjects) != 1:
        raise JiraError('Give exactly one --user or --group.')
    targets = SPACE_OPERATIONS[args.operation]
    if args.target not in targets:
        raise JiraError(f'Operation {args.operation!r} does not apply to target {args.target!r}; '
                        f'it takes: {", ".join(targets)}.')
    body = {'subject': {'type': subjects[0][0], 'identifier': subjects[0][1]},
            'operation': {'key': args.operation, 'target': args.target}}
    return mutate(client, args, 'POST', path, body, 'confluence-v1')


def containers(args: argparse.Namespace, client: Client) -> Any:
    """Run one confluence folders, whiteboards, databases or smart-links command."""
    root, kind = CONTAINERS[args.action]
    if args.op == 'list':
        # v2 has no list of these by space (CONFCLOUD-84275); CQL search indexes them by type.
        key = space_key(client, args.space).replace('\\', '\\\\').replace('"', '\\"')
        cql = f'type={kind} and space="{key}"'
        return client.cursor(query('/search', {'cql': cql}), api='confluence-v1', limit=args.limit, page_size=100)
    if args.op == 'create':
        body = {'spaceId': space_id(client, args.space), 'title': args.title}
        if args.parent:
            body['parentId'] = args.parent
        if args.action == 'smart-links':
            if not re.match(r'https?://[^/\s]+', args.embed_url, re.I):
                raise JiraError(f'{args.embed_url!r} is not an http or https URL.')
            body['embedUrl'] = args.embed_url
        return mutate(client, args, 'POST', '/' + root, body, 'confluence')
    base = f'/{root}/' + segment(args.content_id)
    if args.op == 'delete':
        if args.purge:  # v2 DELETE only trashes these; v1 purges trashed content
            path = query('/content/' + segment(args.content_id), {'status': 'trashed'})
            return mutate(client, args, 'DELETE', path, api='confluence-v1')
        return mutate(client, args, 'DELETE', base, api='confluence')
    if args.op == 'get':
        return client.request('GET', base, api='confluence')
    paths = {'children': base + '/direct-children', 'ancestors': base + '/ancestors',
             'descendants': query(base + '/descendants', {'depth': args.depth if args.op == 'descendants' else None})}
    return client.cursor(paths[args.op], api='confluence', limit=args.limit)


def template_storage(client: Client, template_id: str) -> str:
    """The storage body of template `template_id`; raise JiraError when it has none."""
    template = client.request('GET', '/template/' + segment(template_id), api='confluence-v1')
    value = ((template.get('body') or {}).get('storage') or {}).get('value')
    if not isinstance(value, str):
        raise JiraError(f'Template {template_id} has no storage body.')
    return value


def storage_body(args: argparse.Namespace) -> dict[str, str] | None:
    """The {storage: ...} template body the body options describe, or None; templates take storage only."""
    body = body_of(args)
    if body is not None and body['representation'] != 'storage':
        raise JiraError('Templates take a storage body; give --body, or --body-file with --body-format plain or storage.')
    return None if body is None else {'storage': body}


def templates(args: argparse.Namespace, client: Client) -> Any:
    """Run one confluence templates command over v1 /template."""
    if args.op == 'list':
        path = query('/template/' + ('blueprint' if args.blueprint else 'page'),
                     {'spaceKey': space_key(client, args.space) if args.space else None})
        return client.cursor(path, api='confluence-v1', limit=args.limit, page_size=100)
    if args.op == 'create':
        body: dict[str, Any] = {'name': args.name, 'templateType': 'page'}
        if args.description is not None:
            body['description'] = args.description
        body['body'] = storage_body(args)
        if args.space:
            body['space'] = {'key': space_key(client, args.space)}
        return mutate(client, args, 'POST', '/template', body, 'confluence-v1')
    path = '/template/' + segment(args.template_id)
    if args.op == 'get':
        return client.request('GET', path, api='confluence-v1')
    if args.op == 'delete':
        return mutate(client, args, 'DELETE', path, api='confluence-v1')
    new_body = storage_body(args)
    if new_body is None and args.name is None and args.description is None:
        raise JiraError('Nothing to update; give --name, --description, --body or --body-file.')
    current = client.request('GET', path, api='confluence-v1')
    if current.get('templateType') == 'blueprint':
        raise JiraError(f'Template {args.template_id} is a blueprint; Confluence does not update blueprints over REST.')
    # A partial PUT fails with HTTP 500, so the whole template goes back with the changes.
    stored = (current.get('body') or {}).get('storage') or {}
    update: dict[str, Any] = {
        'templateId': str(current.get('templateId', args.template_id)), 'name': args.name or current.get('name'),
        'templateType': current.get('templateType') or 'page',
        'description': current.get('description', '') if args.description is None else args.description,
        'body': new_body or {'storage': {'representation': 'storage', 'value': stored.get('value', '')}}}
    if (current.get('space') or {}).get('key'):
        update['space'] = {'key': current['space']['key']}
    update['labels'] = [{'prefix': label.get('prefix', 'global'), 'name': label['name']}
                        for label in current.get('labels') or [] if label.get('name')]
    return mutate(client, args, 'PUT', '/template', update, 'confluence-v1')


def watches(args: argparse.Namespace, client: Client) -> Any:
    """Run confluence watching, watch or unwatch on content, a space or a label over v1 /user/watch."""
    target = space_key(client, args.target) if args.kind == 'space' else args.target
    path = query(f'/user/watch/{args.kind}/' + segment(target), {'accountId': args.account_id})
    if args.action == 'watching':
        return client.request('GET', path, api='confluence-v1')
    return mutate(client, args, 'POST' if args.action == 'watch' else 'DELETE', path, api='confluence-v1')


def content_states(args: argparse.Namespace, client: Client) -> Any:
    """Run one confluence states command over v1 /content/ID/state; each set or clear adds a page version."""
    base = '/content/' + segment(args.page_id) + '/state'
    if args.op == 'available':
        return client.request('GET', base + '/available', api='confluence-v1')
    path = query(base, {'status': 'draft' if args.draft else 'current'})
    if args.op == 'get':
        return client.request('GET', path, api='confluence-v1')
    if args.op == 'clear':
        return mutate(client, args, 'DELETE', path, api='confluence-v1')
    named = args.name is not None or args.color is not None
    if (args.id is not None) == named or (named and not (args.name and args.color)):
        raise JiraError('Give --id, or --name with --color.')
    if args.id is not None:
        return mutate(client, args, 'PUT', path, {'id': args.id}, 'confluence-v1')
    if not HEX_COLOR.fullmatch(args.color):
        raise JiraError(f'Color {args.color!r} is not a #rrggbb hex color.')
    return mutate(client, args, 'PUT', path, {'name': args.name, 'color': args.color}, 'confluence-v1')


def spaces(args: argparse.Namespace, client: Client) -> Any:
    """Run one confluence spaces command."""
    if args.op == 'list':
        keys = [k for k in (args.keys or '').split(',') if k] or None
        return client.cursor(query('/spaces', {'keys': keys, 'type': args.type, 'status': args.status}),
                             api='confluence', limit=args.limit)
    if args.op == 'get':
        return space(client, args.space)
    if args.op == 'create':
        body: dict[str, Any] = {'key': args.key, 'name': args.name}
        if args.description is not None:
            body['description'] = plain(args.description)
        return mutate(client, args, 'POST', '/space/_private' if args.private else '/space', body, 'confluence-v1')
    path = '/space/' + segment(space_key(client, args.space))
    if args.op == 'update':
        body = {}
        if args.name is not None:
            body['name'] = args.name
        if args.description is not None:
            body['description'] = plain(args.description)
        if args.homepage is not None:
            body['homepage'] = {'id': args.homepage}
        if not body:
            raise JiraError('Nothing to update; give --name, --description or --homepage.')
        return mutate(client, args, 'PUT', path, body, 'confluence-v1')
    return with_task(client, args, mutate(client, args, 'DELETE', path, api='confluence-v1'))


def statuses(value: str | None) -> list[str] | None:
    """The comma-separated statuses in `value`, or None."""
    return [v for v in (value or '').split(',') if v] or None


def depth(value: str) -> int:
    """argparse type: a descendant depth from 1 to 10."""
    number = int(value)
    if not 1 <= number <= 10:
        raise argparse.ArgumentTypeError('must be between 1 and 10')
    return number


def save_body(content: dict[str, Any], fmt: str, dest: str, overwrite: bool) -> dict[str, Any]:
    """`content` with its `fmt` body value written to `dest` (mode 600) and replaced by where it went."""
    value = ((content.get('body') or {}).get(fmt) or {}).get('value')
    if not isinstance(value, str):
        raise JiraError(f'The response has no {fmt} body to write.')
    data = value.encode('utf-8')
    atomic_write(dest, lambda out: out.write(data), overwrite)
    return dict(content, body={'representation': fmt, 'written_to': dest, 'bytes': len(data)})


def checked_put(client: Client, args: argparse.Namespace, path: str, body: dict[str, Any], content: str,
                base_version: int) -> dict[str, Any]:
    """mutate() a PUT to `content`, telling a version conflict from an approval-required space on HTTP 409.

    A 409 changes nothing, so it is never retried. The content is re-read: a newer version means someone
    else saved first; an unchanged version means the space requires approval for published content.
    """
    try:
        return mutate(client, args, 'PUT', path, body, 'confluence')
    except JiraError as exc:
        if exc.status != 409:
            raise
        current = (client.request('GET', content, api='confluence').get('version') or {}).get('number')
        collection, _, ident = content.strip('/').partition('/')
        noun = f'{NOUNS.get(collection, collection)} {ident}'  # '/blogposts/7' -> 'blog post 7'
        if current != base_version or 'version must be incremented' in str(exc).lower():
            raise JiraError(f'Version conflict: {noun} is now at version {current}; '
                            f'this edit was based on version {base_version}. Re-read it and apply the edit again. '
                            f'Server said: {exc}', 409) from None
        raise JiraError(f'{noun.capitalize()} was not changed: its space requires '
                        'approval before published content changes. Save the change as a draft and complete the '
                        f'approval workflow in Confluence. Server said: {exc}', 409) from None


def copy_parts(value: str | None) -> dict[str, bool]:
    """The copy* flags for the comma-separated --include parts; {} when --include was not given (server defaults)."""
    if value is None:
        return {}
    parts = [v for v in value.split(',') if v]
    unknown = [v for v in parts if v not in COPY_PARTS]
    if unknown:
        raise JiraError(f'Unknown --include part {unknown[0]!r}; use {", ".join(COPY_PARTS)}.')
    return {flag: name in parts for name, flag in COPY_PARTS.items()}


def page_move(args: argparse.Namespace, client: Client) -> Any:
    """Run pages move, warning (and requiring --yes) when before/after a root page lifts it to the space's top level."""
    path = f'/content/{segment(args.page_id)}/move/{args.position}/{segment(args.target)}'
    warning = None
    if args.position in ('before', 'after'):
        target = client.request('GET', '/pages/' + segment(args.target), api='confluence')
        if not target.get('parentId'):
            warning = (f'Target {args.target} is a root page (no parent, like the space homepage): moving '
                       f'{args.position} it puts page {args.page_id} at the top level of the space, outside the page tree.')
            if args.apply and not args.yes:
                raise JiraError(warning + ' Pass --yes with --apply to move it to the top level anyway.')
    result = mutate(client, args, 'PUT', path, api='confluence-v1')
    return dict(result, warning=warning) if warning else result


def page_copy(args: argparse.Namespace, client: Client) -> Any:
    """Run pages copy (one page) or pages copy-tree (a hierarchy, as a long task)."""
    base = '/content/' + segment(args.page_id)
    if args.op == 'copy-tree':
        body: dict[str, Any] = {'destinationPageId': args.destination_parent, 'copyDescendants': True}
        if (args.title_search is None) != (args.title_replace is None):
            raise JiraError('--title-search and --title-replace go together.')
        titles = {'prefix': args.title_prefix, 'search': args.title_search, 'replace': args.title_replace}
        if any(v is not None for v in titles.values()):
            body['titleOptions'] = {k: v for k, v in titles.items() if v is not None}
        body.update(copy_parts(args.include or ''))
        return with_task(client, args, mutate(client, args, 'POST', base + '/pagehierarchy/copy', body, 'confluence-v1'))
    if args.destination_space:
        destination = {'type': 'space', 'value': space_key(client, args.destination_space)}
    elif args.destination_parent:
        destination = {'type': 'parent_page', 'value': args.destination_parent}
    else:
        destination = {'type': 'existing_page', 'value': args.replace}
    body = {'destination': destination}
    if args.title:
        body['pageTitle'] = args.title
    body.update(copy_parts(args.include))
    return mutate(client, args, 'POST', base + '/copy', body, 'confluence-v1')


def page_archive(args: argparse.Namespace, client: Client) -> Any:
    """Run pages archive: one v1 archive long task for up to 300 distinct numeric page ids."""
    if len(args.page_ids) > MAX_ARCHIVE:
        raise JiraError(f'Archive takes at most {MAX_ARCHIVE} pages per request; got {len(args.page_ids)}.')
    seen: set[str] = set()
    for page_id in args.page_ids:
        if not page_id.isdigit():
            raise JiraError(f'Page id {page_id!r} is not numeric.')
        if page_id in seen:
            raise JiraError(f'Page {page_id} is listed twice.')
        seen.add(page_id)
    body = {'pages': [{'id': int(page_id)} for page_id in args.page_ids]}
    result = with_task(client, args, mutate(client, args, 'POST', '/content/archive', body, 'confluence-v1'))
    return dict(result, note=ARCHIVE_NOTE) if not args.apply else result


def page_restore(args: argparse.Namespace, client: Client) -> Any:
    """Run pages or blogposts restore: put trashed or deleted content back to current, leaving it as it is."""
    noun = NOUNS[args.action].capitalize()
    path = f'/{args.action}/' + segment(args.page_id)
    page = client.request('GET', path, api='confluence')
    status = page.get('status')
    if status == 'archived':
        raise JiraError(f'{noun} {args.page_id} is archived; the Confluence REST API documents no restore for archived '
                        'pages. Restore it from the space\'s archived pages in Confluence.')
    if status not in ('trashed', 'deleted'):
        raise JiraError(f'{noun} {args.page_id} is {status}; only trashed or deleted {args.action} can be restored.')
    base = page['version']['number']
    body = {'id': args.page_id, 'status': 'current', 'title': page['title'], 'version': {'number': base + 1}}
    return checked_put(client, args, path, body, path, base)


def page_write(args: argparse.Namespace, client: Client) -> Any:
    """Run one confluence pages or blogposts create, update, rename or delete."""
    root = '/' + args.action
    if args.op == 'create':
        body: dict[str, Any] = {'spaceId': space_id(client, args.space), 'status': 'draft' if args.draft else 'current',
                                'title': args.title}
        if getattr(args, 'parent', None):
            body['parentId'] = args.parent
        if getattr(args, 'template', None):
            body['body'] = {'representation': 'storage', 'value': template_storage(client, args.template)}
        else:
            body['body'] = body_of(args)
        return mutate(client, args, 'POST', root, body, 'confluence')
    base = f'{root}/' + segment(args.page_id)
    if args.op == 'delete':
        return mutate(client, args, 'DELETE', query(base, {'purge': 'true' if args.purge else None}), api='confluence')
    if args.op == 'rename':
        page = client.request('GET', base, api='confluence')
        status = page.get('status') if page.get('status') in ('current', 'draft') else 'current'
        version = (page.get('version') or {}).get('number')
        return checked_put(client, args, base + '/title', {'status': status, 'title': args.title}, base, version)
    new_body = body_of(args)
    if new_body is None and args.title is None and args.message is None:
        raise JiraError('Nothing to update; give --title, --body, --body-file or --message.')
    page = client.request('GET', query(base, {'body-format': 'storage'}), api='confluence')
    version = int((page.get('version') or {}).get('number') or 0)
    current_body = ((page.get('body') or {}).get('storage') or {}).get('value')
    if new_body is None and not isinstance(current_body, str):
        raise JiraError(f'{NOUNS[args.action].capitalize()} {args.page_id} returned no storage body to keep; '
                        'give --body or --body-file.')
    status = page.get('status') if page.get('status') in ('current', 'draft') else 'current'
    update = {'id': str(page.get('id', args.page_id)), 'status': status, 'title': args.title or page.get('title'),
              'body': new_body or {'representation': 'storage', 'value': current_body},
              'version': {'number': version + 1, 'message': args.message or ''}}
    return checked_put(client, args, base, update, base, version)


def pages(args: argparse.Namespace, client: Client) -> Any:
    """Run one confluence pages or blogposts command; blog posts share the page contract where v2 does."""
    op = args.op
    if op in ('create', 'update', 'rename', 'delete'):
        return page_write(args, client)
    if op == 'move':
        return page_move(args, client)
    if op in ('copy', 'copy-tree'):
        return page_copy(args, client)
    if op == 'archive':
        return page_archive(args, client)
    if op == 'restore':
        return page_restore(args, client)
    if op == 'list':
        params = {'title': args.title, 'status': statuses(args.status)}
        path = f'/spaces/{segment(space_id(client, args.space))}/{args.action}' if args.space else '/' + args.action
        return client.cursor(query(path, params), api='confluence', limit=args.limit)
    base = f'/{args.action}/' + segment(args.page_id)
    if op == 'get':
        fmt = args.body_format or ('storage' if args.body_out else None)
        page = client.request('GET', query(base, {'body-format': fmt, 'version': args.version}), api='confluence')
        return save_body(page, fmt, args.body_out, args.overwrite) if args.body_out else page
    if op == 'version':
        return client.request('GET', f'{base}/versions/{segment(args.number)}', api='confluence')
    paths = {'children': base + '/direct-children', 'ancestors': base + '/ancestors', 'versions': base + '/versions',
             'descendants': query(base + '/descendants', {'depth': getattr(args, 'depth', None)})}
    return client.cursor(paths[op], api='confluence', limit=args.limit)


def content_commands(leaf: Leaf, ops: Any, noun: str, listed: str) -> None:
    """Add to `ops` the commands pages and blog posts share; `listed` names the statuses list accepts."""
    ident = noun + '_id'
    q = leaf(ops, 'list'); q.add_argument('--space', help='Space key or id (default: every space).')
    q.add_argument('--title', help=f'Exact {noun} title.'); q.add_argument('--status', help='Comma-separated: ' + listed + '.')
    q.add_argument('--limit', type=nonnegative, default=0)
    q = leaf(ops, 'get'); q.add_argument('page_id', metavar=ident)
    q.add_argument('--body-format', choices=['storage', 'atlas_doc_format', 'view', 'export_view', 'styled_view', 'editor'])
    q.add_argument('--version', type=positive, help='Read this version number instead of the current one.')
    q.add_argument('--body-out', help='Write only the body (default storage) to this file, mode 600.')
    q.add_argument('--overwrite', action='store_true', help='Replace an existing --body-out file.')
    q = leaf(ops, 'versions'); q.add_argument('page_id', metavar=ident); q.add_argument('--limit', type=nonnegative, default=0)
    q = leaf(ops, 'version'); q.add_argument('page_id', metavar=ident); q.add_argument('number', type=positive)
    q = leaf(ops, 'create'); q.add_argument('--space', required=True); q.add_argument('--title', required=True)
    q.add_argument('--draft', action='store_true')
    if noun == 'page':
        q.add_argument('--parent', help='Parent page id.')
        body_options(q).add_argument('--template', help='Template id whose storage body the page takes.')
    else:
        body_options(q)
    writing(q)
    q = leaf(ops, 'update'); q.add_argument('page_id', metavar=ident); q.add_argument('--title')
    q.add_argument('--message', help='Version message.'); body_options(q, required=False); writing(q)
    q = leaf(ops, 'delete'); q.add_argument('page_id', metavar=ident)
    q.add_argument('--purge', action='store_true', help=f'Permanently delete a {noun} already in the trash.')
    writing(q, True)
    q = leaf(ops, 'restore'); q.add_argument('page_id', metavar=ident); writing(q)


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

    space_ops = group('spaces', help='Confluence spaces: list and get over v2; create, update and delete over v1.')
    q = leaf(space_ops, 'list'); q.add_argument('--keys', help='Comma-separated space keys.')
    q.add_argument('--type', choices=['global', 'collaboration', 'knowledge_base', 'personal'])
    q.add_argument('--status', choices=['current', 'archived']); q.add_argument('--limit', type=nonnegative, default=0)
    q = leaf(space_ops, 'get'); q.add_argument('space', help='Space key, or numeric space id.')
    q = leaf(space_ops, 'create'); q.add_argument('--key', required=True); q.add_argument('--name', required=True)
    q.add_argument('--description'); q.add_argument('--private', action='store_true', help='Visible only to you.')
    writing(q)
    q = leaf(space_ops, 'update'); q.add_argument('space'); q.add_argument('--name'); q.add_argument('--description')
    q.add_argument('--homepage', help='Page id of the new space homepage.'); writing(q)
    q = leaf(space_ops, 'delete'); q.add_argument('space'); writing(q, True)
    q.add_argument('--wait', type=wait_seconds, default=0, help='Seconds to wait for the deletion task (default 0).')

    q = leaf(sub, 'search', help='CQL search for content over v1; user fields go to users search.')
    q.add_argument('cql'); q.add_argument('--limit', type=nonnegative, default=100, help='Results (default 100; 0 = all).')
    q.add_argument('--excerpt', choices=EXCERPTS, help='Excerpt strategy (Confluence default highlight).')
    q.add_argument('--include-archived-spaces', action='store_true')
    user_ops = group('users', help='Confluence users.')
    q = leaf(user_ops, 'search', help='CQL user search (user, user.fullname, user.accountid, user.userkey).')
    q.add_argument('cql'); q.add_argument('--limit', type=nonnegative, default=100, help='Users (default 100; 0 = all).')
    q = leaf(user_ops, 'get', help='One user by account id over v1.'); q.add_argument('account_id')
    q = leaf(user_ops, 'bulk', help='Users by account id over v2 POST /users-bulk.')
    q.add_argument('account_ids', help='Comma-separated account ids.')
    group_ops = group('groups', help='Confluence groups over v1, by group id; member changes need site admin.')
    q = leaf(group_ops, 'list'); q.add_argument('--limit', type=nonnegative, default=0)
    q = leaf(group_ops, 'members'); q.add_argument('group_id'); q.add_argument('--limit', type=nonnegative, default=0)
    for name in ('add-member', 'remove-member'):
        q = leaf(group_ops, name); q.add_argument('group_id'); q.add_argument('--account-id', required=True)
        writing(q, name == 'remove-member')
    task_ops = group('tasks', help='Inline tasks on pages and blog posts over v2.')
    q = leaf(task_ops, 'list'); q.add_argument('--space', help='Space key or id.')
    q.add_argument('--page', help='Page id.'); q.add_argument('--blogpost', help='Blog post id.')
    q.add_argument('--assignee', help='Assignee account id.'); q.add_argument('--status', choices=['incomplete', 'complete'])
    q.add_argument('--limit', type=nonnegative, default=0)
    q = leaf(task_ops, 'get'); q.add_argument('task_id')
    for name in ('complete', 'reopen'):
        q = leaf(task_ops, name); q.add_argument('task_id'); writing(q)

    comment_ops = group('comments', help='Footer and inline comments on pages and blog posts, with replies.')
    q = leaf(comment_ops, 'list'); q.add_argument('page_id', nargs='?'); q.add_argument('--blogpost', help='Blog post id.')
    q.add_argument('--kind', choices=['footer', 'inline', 'all'], default='all')
    q.add_argument('--resolution', help='Inline only, comma-separated: open,reopened,resolved,dangling.')
    q.add_argument('--limit', type=nonnegative, default=0)
    q = leaf(comment_ops, 'get'); q.add_argument('comment_id')
    q.add_argument('--body-format', choices=['storage', 'atlas_doc_format', 'view', 'export_view', 'styled_view', 'editor'])
    q = leaf(comment_ops, 'replies'); q.add_argument('comment_id'); q.add_argument('--limit', type=nonnegative, default=0)
    q = leaf(comment_ops, 'add'); q.add_argument('page_id', nargs='?'); q.add_argument('--blogpost', help='Blog post id.')
    q.add_argument('--reply-to', help='Comment id to reply to (the reply takes its kind).')
    q.add_argument('--inline', action='store_true', help='Anchor the comment to --selection on the page.')
    q.add_argument('--selection', help='Page text the inline comment highlights.')
    q.add_argument('--match-index', type=nonnegative, default=0, help='Zero-based occurrence of --selection (default 0).')
    q.add_argument('--match-count', type=positive, help='Occurrences of --selection (default: counted in the rendered page).')
    body_options(q); writing(q)
    q = leaf(comment_ops, 'edit'); q.add_argument('comment_id'); q.add_argument('--message', help='Version message.')
    body_options(q); writing(q)
    for name in ('resolve', 'reopen'):
        q = leaf(comment_ops, name); q.add_argument('comment_id'); writing(q)
    q = leaf(comment_ops, 'delete'); q.add_argument('comment_id'); writing(q, True)

    attachment_ops = group('attachments', help='Attachments on pages and blog posts: read over v2, files over v1.')
    q = leaf(attachment_ops, 'list'); q.add_argument('page_id', nargs='?'); q.add_argument('--blogpost', help='Blog post id.')
    q.add_argument('--media-type', help='Only this media type, e.g. image/png.')
    q.add_argument('--filename', help='Only this file name.'); q.add_argument('--limit', type=nonnegative, default=0)
    q = leaf(attachment_ops, 'get'); q.add_argument('attachment_id')
    q = leaf(attachment_ops, 'download'); q.add_argument('attachment_id')
    q.add_argument('--out', required=True, help='File to write atomically, mode 600.')
    q.add_argument('--version', type=positive, help='Download this version instead of the current one.')
    q.add_argument('--overwrite', action='store_true', help='Replace an existing --out file.')
    for name in ('upload', 'update-data'):
        q = leaf(attachment_ops, name)
        if name == 'upload':
            q.add_argument('page_id', nargs='?'); q.add_argument('--blogpost', help='Blog post id.')
            q.add_argument('--replace', action='store_true', help='Add a new version when the file name exists (PUT).')
        else:
            q.add_argument('attachment_id')
        q.add_argument('file'); q.add_argument('--comment', help='Version comment.')
        q.add_argument('--minor', action='store_true', help='Mark the upload a minor edit (no watcher notification).')
        writing(q)
    q = leaf(attachment_ops, 'delete'); q.add_argument('attachment_id')
    q.add_argument('--purge', action='store_true', help='Permanently delete an attachment already in the trash.')
    writing(q, True)

    label_ops = group('labels', help='Labels on pages, blog posts and attachments, and the content under a label.')
    for name in ('list', 'add', 'remove'):
        q = leaf(label_ops, name); q.add_argument('page_id', nargs='?')
        q.add_argument('--blogpost', help='Blog post id.'); q.add_argument('--attachment', help='Attachment id.')
        if name == 'list':
            q.add_argument('--prefix', choices=['global', 'my', 'team', 'system'])
            q.add_argument('--limit', type=nonnegative, default=0)
        elif name == 'add':
            q.add_argument('labels', help='Comma-separated labels; labels already there stay.'); writing(q)
        else:
            q.add_argument('label'); writing(q, True)
    for name in ('pages', 'blogposts', 'attachments'):
        q = leaf(label_ops, name, help=f'The {name} carrying a label.'); q.add_argument('label')
        if name != 'attachments':
            q.add_argument('--space', help='Space key or id.')
        q.add_argument('--limit', type=nonnegative, default=0)

    property_ops = group('properties', help='Content properties (JSON values by key) on pages, spaces and other content.')
    for name in ('list', 'get', 'set', 'delete'):
        q = leaf(property_ops, name)
        q.add_argument('target', help='Content id (a space key or id with --on space).')
        if name == 'list':
            q.add_argument('--key', help='Only this key.'); q.add_argument('--limit', type=nonnegative, default=0)
        else:
            q.add_argument('key')
        q.add_argument('--on', choices=list(PROPERTY_OWNERS), default='page', help='What the id names (default page).')
        if name == 'set':
            value = q.add_mutually_exclusive_group(required=True)
            value.add_argument('--value', help='The JSON value.')
            value.add_argument('--value-file', help='UTF-8 JSON file, or - for stdin.')
            q.add_argument('--message', help='Version message (updates only).')
        if name in ('set', 'delete'):
            writing(q, name == 'delete')

    permission_ops = group('permissions', help='Content restrictions on pages, blog posts, databases, whiteboards '
                           'and folders over v2.')
    for name in ('get', 'list', 'state', 'add', 'set', 'remove'):
        q = leaf(permission_ops, name); q.add_argument('content_id')
        q.add_argument('--on', choices=list(RESTRICTABLE), default='page', help='What the id names (default page).')
        if name == 'state':
            q.add_argument('state', nargs='?', choices=RESTRICTION_STATES, help='Set this state (omit to read it).')
        if name in ('list', 'add', 'set', 'remove'):
            q.add_argument('--user', action='append', help='Account id (repeatable for add and set).')
            q.add_argument('--group', action='append', help='Group id (repeatable for add and set).')
            q.add_argument('--operation', choices=['read', 'update'], required=name in ('add', 'set'))
        if name == 'list':
            q.add_argument('--limit', type=nonnegative, default=0)
        if name == 'remove':
            q.add_argument('--all', action='store_true', help='Remove every direct permission.')
        if name in ('state', 'add', 'set', 'remove'):
            q.add_argument('--allow-self-lockout', action='store_true',
                           help='Let the write remove your own access (needs --yes).')
            if name == 'remove':
                writing(q, True)
            else:
                q.add_argument('--yes', action='store_true', help='Confirm --allow-self-lockout.'); writing(q)
    space_permission_ops = group('space-permissions', help='Space permissions: read over v2, add and remove over v1.')
    q = leaf(space_permission_ops, 'available', help='The space permissions this site defines.')
    q.add_argument('--limit', type=nonnegative, default=0)
    q = leaf(space_permission_ops, 'list'); q.add_argument('space'); q.add_argument('--limit', type=nonnegative, default=0)
    q = leaf(space_permission_ops, 'add'); q.add_argument('space')
    q.add_argument('--user', action='append', help='Account id.'); q.add_argument('--group', action='append', help='Group name or id.')
    q.add_argument('--operation', required=True, choices=list(SPACE_OPERATIONS))
    q.add_argument('--target', required=True, choices=sorted({t for ts in SPACE_OPERATIONS.values() for t in ts}))
    writing(q)
    q = leaf(space_permission_ops, 'remove'); q.add_argument('space'); q.add_argument('permission_id'); writing(q, True)

    helps = {'folders': 'Folders', 'whiteboards': 'Whiteboards', 'databases': 'Databases',
             'smart-links': 'Smart links (embeds)'}
    for name, (_, kind) in CONTAINERS.items():
        ops = group(name, help=helps[name] + ' over v2; list searches the space over v1 CQL.')
        q = leaf(ops, 'list'); q.add_argument('--space', required=True, help='Space key or id.')
        q.add_argument('--limit', type=nonnegative, default=0)
        q = leaf(ops, 'get'); q.add_argument('content_id')
        q = leaf(ops, 'create'); q.add_argument('--space', required=True); q.add_argument('--title', required=True)
        q.add_argument('--parent', help='Parent content id (default: the space homepage).')
        if name == 'smart-links':
            q.add_argument('--embed-url', required=True, help='The http or https address the smart link embeds.')
        writing(q)
        q = leaf(ops, 'delete'); q.add_argument('content_id')
        q.add_argument('--purge', action='store_true', help=f'Permanently delete a {kind} already in the trash.')
        writing(q, True)
        for tree in ('children', 'ancestors', 'descendants'):
            q = leaf(ops, tree); q.add_argument('content_id'); q.add_argument('--limit', type=nonnegative, default=0)
        q.add_argument('--depth', type=depth, help='Levels below, 1 to 10 (Confluence default 2).')

    template_ops = group('templates', help='Page templates and blueprints over v1.')
    q = leaf(template_ops, 'list'); q.add_argument('--space', help='Space key or id (default: global templates).')
    q.add_argument('--blueprint', action='store_true', help='List blueprint templates instead of page templates.')
    q.add_argument('--limit', type=nonnegative, default=0)
    q = leaf(template_ops, 'get'); q.add_argument('template_id')
    q = leaf(template_ops, 'create'); q.add_argument('--name', required=True)
    q.add_argument('--space', help='Space key or id (default: a global template, which needs admin).')
    q.add_argument('--description'); body_options(q); writing(q)
    q = leaf(template_ops, 'update'); q.add_argument('template_id'); q.add_argument('--name'); q.add_argument('--description')
    body_options(q, required=False); writing(q)
    q = leaf(template_ops, 'delete'); q.add_argument('template_id'); writing(q, True)
    for name in ('watching', 'watch', 'unwatch'):
        q = leaf(sub, name, help={'watching': 'Whether a user watches', 'watch': 'Watch',
                                  'unwatch': 'Stop watching'}[name] + ' content, a space or a label (v1).')
        q.add_argument('kind', choices=['content', 'space', 'label'])
        q.add_argument('target', help='Content id, space key or id, or label name.')
        q.add_argument('--account-id', help='Another user (needs admin; default: you).')
        if name != 'watching':
            writing(q, name == 'unwatch')
    state_ops = group('states', help='Content states on pages and blog posts over v1.')
    for name in ('get', 'available', 'set', 'clear'):
        q = leaf(state_ops, name); q.add_argument('page_id')
        if name != 'available':
            q.add_argument('--draft', action='store_true', help='The draft state instead of the published one.')
        if name == 'set':
            q.add_argument('--id', type=nonnegative, help='Id of an available state.')
            q.add_argument('--name', help='State name (with --color).'); q.add_argument('--color', help='#rrggbb (with --name).')
        if name in ('set', 'clear'):
            writing(q, name == 'clear')

    page_ops = group('pages', help='Confluence pages over v2.')
    post_ops = group('blogposts', help='Confluence blog posts over v2, with the pages contract where it applies.')
    for ops, noun, listed in ((page_ops, 'page', 'current,archived,trashed,deleted'),
                              (post_ops, 'blogpost', 'current,trashed,deleted')):
        content_commands(leaf, ops, noun, listed)
    for name in ('children', 'ancestors', 'descendants'):
        q = leaf(page_ops, name); q.add_argument('page_id'); q.add_argument('--limit', type=nonnegative, default=0)
    q.add_argument('--depth', type=depth, help='Levels below the page, 1 to 10 (Confluence default 2).')
    q = leaf(page_ops, 'rename'); q.add_argument('page_id'); q.add_argument('title'); writing(q)
    q = leaf(page_ops, 'move'); q.add_argument('page_id')
    q.add_argument('--position', required=True, choices=['before', 'after', 'append'])
    q.add_argument('--target', required=True, help='Page id the position is relative to.'); writing(q, True)
    parts = 'Comma-separated: ' + ','.join(COPY_PARTS) + ' (default: server defaults).'
    q = leaf(page_ops, 'copy'); q.add_argument('page_id')
    where = q.add_mutually_exclusive_group(required=True)
    where.add_argument('--destination-space', help='Copy as a top-level page of this space.')
    where.add_argument('--destination-parent', help='Copy as a child of this page id.')
    where.add_argument('--replace', help='Copy over this existing page id.')
    q.add_argument('--title', help='Title of the copy.'); q.add_argument('--include', help=parts); writing(q)
    q = leaf(page_ops, 'copy-tree'); q.add_argument('page_id')
    q.add_argument('--destination-parent', required=True, help='Page id the copied tree goes under.')
    q.add_argument('--title-prefix'); q.add_argument('--title-search'); q.add_argument('--title-replace')
    q.add_argument('--include', help=parts); writing(q)
    q.add_argument('--wait', type=wait_seconds, default=0, help='Seconds to wait for the copy task (default 0).')
    q = leaf(page_ops, 'archive'); q.add_argument('page_ids', nargs='+', metavar='page_id'); writing(q)
    q.add_argument('--wait', type=wait_seconds, default=0, help='Seconds to wait for the archive task (default 0).')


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
    if action == 'spaces':
        return spaces(args, client)
    if action == 'search':
        return search(args, client)
    if action == 'comments':
        return comments(args, client)
    if action == 'permissions':
        return permissions(args, client)
    if action == 'space-permissions':
        return space_permissions(args, client)
    if action == 'properties':
        return properties(args, client)
    if action == 'labels':
        return labels(args, client)
    if action == 'attachments':
        return attachments(args, client)
    if action == 'templates':
        return templates(args, client)
    if action in ('watching', 'watch', 'unwatch'):
        return watches(args, client)
    if action == 'states':
        return content_states(args, client)
    if action in CONTAINERS:
        return containers(args, client)
    if action == 'users':
        return users(args, client)
    if action == 'groups':
        return groups(args, client)
    if action == 'tasks':
        return tasks(args, client)
    if action in ('pages', 'blogposts'):
        return pages(args, client)
    raise JiraError('Unknown confluence command.')
