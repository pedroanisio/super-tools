#!/usr/bin/env python3
"""End-to-end tests: the real CLI entry point against a local HTTPS fake of the Jira and Confluence routes it uses.

The fake listens on 127.0.0.1 only, so nothing reaches the network. testdata/localhost.pem is a self-signed test
certificate for localhost and 127.0.0.1, valid from 2000 to 9999 so no test depends on the date; the CLI trusts it
through SSL_CERT_FILE, and its key (testdata/localhost.key) protects nothing else. It was made with:

    openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -keyout testdata/localhost.key \\
      -out testdata/localhost.pem -subj /CN=localhost -addext subjectAltName=DNS:localhost,IP:127.0.0.1 \\
      -not_before 20000101000000Z -not_after 99991231235959Z

time.sleep is replaced by a mock in every test, so retries and polling never wait on the clock.
"""
from __future__ import annotations

import base64
import contextlib
from dataclasses import dataclass
import email.parser
import email.policy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import re
import ssl
import tempfile
import threading
from typing import Any, Callable
import unittest
from unittest.mock import Mock, patch
import urllib.parse

from jira_cli.cli import main

HERE = Path(__file__).resolve().parent
CERT, KEY = HERE / 'testdata' / 'localhost.pem', HERE / 'testdata' / 'localhost.key'
EMAIL, TOKEN = 'me@example.com', 'e2e-secret'
AUTH = 'Basic ' + base64.b64encode(f'{EMAIL}:{TOKEN}'.encode()).decode()
SPACE = {'id': '98306', 'key': 'DOC', 'name': 'Docs', 'type': 'global', 'status': 'current'}
MEDIA = b'attachment bytes \x00\xff'
Reply = tuple[int, dict[str, str], bytes]


@dataclass
class Seen:
    """One request the fake received."""

    method: str
    host: str
    path: str
    headers: dict[str, str]
    body: bytes


def reply(status: int, value: Any = None, headers: dict[str, str] | None = None) -> Reply:
    """A JSON reply; an empty body when `value` is None."""
    body = b'' if value is None else json.dumps(value).encode()
    return status, {'Content-Type': 'application/json', **(headers or {})}, body


def v2_error(status: int, code: str, title: str) -> Reply:
    """A Confluence v2 error reply."""
    return reply(status, {'errors': [{'status': status, 'code': code, 'title': title, 'detail': None}]})


def v1_error(status: int, message: str) -> Reply:
    """A Confluence v1 error reply, with the server's exception class in front of the message as Confluence sends it."""
    return reply(status, {'statusCode': status, 'data': {'authorized': True, 'valid': False, 'errors': [],
                                                           'successful': False},
                          'message': f'com.atlassian.confluence.api.service.exceptions.api.NotFoundException: {message}'})


class Fake:
    """A local HTTPS site: Jira and Confluence routes, their state, a request log and one-shot faults."""

    def __init__(self) -> None:
        self.log: list[Seen] = []
        self.faults: list[tuple[str, str, Reply]] = []
        self.uploads: list[dict[str, Any]] = []
        self.pages = {'5': {'id': '5', 'status': 'current', 'title': 'Home', 'spaceId': '98306', 'parentId': None,
                            'version': {'number': 3, 'message': ''},
                            'body': {'storage': {'representation': 'storage', 'value': '<p>old</p>'}}}}
        self.task_polls = 0
        self.conflict_on_put = False
        self.routes: list[tuple[str, re.Pattern[str], Callable[..., Reply]]] = [
            ('GET', re.compile(r'/rest/api/3/myself'), lambda q: reply(200, {'accountId': 'u1', 'displayName': 'Me'})),
            ('GET', re.compile(r'/wiki/rest/api/user/current'), lambda q: reply(200, {'accountId': 'u1', 'publicName': 'Me'})),
            ('GET', re.compile(r'/wiki/api/v2/spaces'), self.spaces),
            ('GET', re.compile(r'/wiki/api/v2/spaces/98306/pages'), self.page_list),
            ('GET', re.compile(r'/wiki/api/v2/pages/(\w+)'), self.page_get),
            ('PUT', re.compile(r'/wiki/api/v2/pages/(\w+)'), self.page_put),
            ('POST', re.compile(r'/wiki/api/v2/pages'), self.page_post),
            ('GET', re.compile(r'/wiki/rest/api/search'), self.search),
            ('GET', re.compile(r'/wiki/rest/api/template/(\w+)'), lambda q, ident: v1_error(
                404, f'Cannot get template with id: {ident}')),
            ('GET', re.compile(r'/wiki/rest/api/longtask/(\w+)'), self.long_task),
            ('POST', re.compile(r'/wiki/rest/api/content/(\w+)/child/attachment'), self.attachment_post),
            ('GET', re.compile(r'/wiki/api/v2/attachments/(\w+)'), lambda q, ident: reply(
                200, {'id': ident, 'pageId': '5', 'title': 'notes.txt', 'mediaType': 'text/plain', 'fileSize': 19})),
            ('GET', re.compile(r'/wiki/rest/api/content/5/child/attachment/(\w+)/download'), lambda q, ident: (
                302, {'Location': f'https://localhost:{self.port}/media/{ident}'}, b'')),
        ]
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.fake = self  # type: ignore[attr-defined]
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(CERT, KEY)
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.port = self.server.server_address[1]
        self.url = f'https://127.0.0.1:{self.port}'
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True)
        self.thread.start()

    def close(self) -> None:
        """Stop serving and release the port."""
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def answer(self, method: str, headers: dict[str, str], target: str, body: bytes) -> Reply:
        """The reply to one request: a queued fault, the media host, or the matching route."""
        host = headers.get('Host', '')
        parts = urllib.parse.urlsplit(target)
        self.log.append(Seen(method, host, target, headers, body))
        for fault in self.faults:
            if fault[:2] == (method, parts.path):
                self.faults.remove(fault)
                return fault[2]
        if parts.path.startswith('/media/'):  # storage on another host: it must never see the credentials
            if host != f'localhost:{self.port}' or 'Authorization' in headers:
                return 400, {}, b'credentials or wrong host on media storage'
            return 200, {'Content-Type': 'application/octet-stream'}, MEDIA
        if host != f'127.0.0.1:{self.port}' or headers.get('Authorization') != AUTH:
            return reply(401, {'message': 'Client must be authenticated to access this resource.'})
        params = {k: v[0] for k, v in urllib.parse.parse_qs(parts.query).items()}
        for verb, pattern, route in self.routes:
            match = pattern.fullmatch(parts.path)
            if verb == method and match:
                return route(params, *match.groups()) if method == 'GET' else route(params, body, headers, *match.groups())
        return v2_error(404, 'NOT_FOUND', f'No route for {method} {parts.path}')

    def spaces(self, q: dict[str, str]) -> Reply:
        """GET /spaces?keys=K."""
        return reply(200, {'results': [SPACE] if q.get('keys') == 'DOC' else []})

    def page_list(self, q: dict[str, str]) -> Reply:
        """The pages of space 98306, two per response, linked by _links.next as Confluence does."""
        listing = [{'id': str(n), 'title': f'P{n}', 'spaceId': '98306', 'status': 'current'} for n in range(1, 4)]
        start = int(q.get('cursor', '0'))
        links = {'next': f'/wiki/api/v2/spaces/98306/pages?cursor={start + 2}&limit={q["limit"]}'} if start + 2 < 3 else {}
        return reply(200, {'results': listing[start:start + 2], '_links': links})

    def page_get(self, q: dict[str, str], ident: str) -> Reply:
        """One page, with its storage body only when body-format=storage."""
        page = self.pages.get(ident)
        if page is None:
            return v2_error(404, 'NOT_FOUND', f'Cannot find a page with id [{ident}]')
        return reply(200, page if q.get('body-format') == 'storage' else {k: v for k, v in page.items() if k != 'body'})

    def page_put(self, q: dict[str, str], body: bytes, headers: dict[str, str], ident: str) -> Reply:
        """Update a page: 409 unless the version is the current one plus one, or when someone else saves first."""
        page, update = self.pages[ident], json.loads(body)
        if self.conflict_on_put:  # another editor saves version 4 while this edit is in flight
            page['version'] = {'number': page['version']['number'] + 1, 'message': 'theirs'}
        if update['version']['number'] != page['version']['number'] + 1:
            return v2_error(409, 'CONFLICT', 'Version must be incremented when updating a page. '
                            f'Current Version: [{page["version"]["number"]}]. '
                            f'Provided version: [{update["version"]["number"]}]')
        page.update(title=update['title'], version=update['version'], body={'storage': update['body']})
        return reply(200, page)

    def page_post(self, q: dict[str, str], body: bytes, headers: dict[str, str]) -> Reply:
        """Create a page."""
        sent = json.loads(body)
        page = {'id': '6', 'status': sent['status'], 'title': sent['title'], 'spaceId': sent['spaceId'],
                'version': {'number': 1}, 'body': {'storage': sent['body']}}
        self.pages['6'] = page
        return reply(200, page)

    def search(self, q: dict[str, str]) -> Reply:
        """v1 CQL search, one result per response, the next link relative to /wiki as v1 gives it."""
        results = [{'entityType': 'content', 'content': {'id': n, 'type': 'page', 'title': f'Hit {n}'}} for n in ('1', '2')]
        if q.get('cursor') == 'c2':
            return reply(200, {'results': results[1:], '_links': {}})
        query = urllib.parse.urlencode({'cql': q['cql'], 'cursor': 'c2', 'limit': q['limit']})
        return reply(200, {'results': results[:1], '_links': {'next': '/rest/api/search?' + query}})

    def long_task(self, q: dict[str, str], ident: str) -> Reply:
        """A long task that finishes on its third read."""
        self.task_polls += 1
        done = self.task_polls >= 3
        return reply(200, {'id': ident, 'name': {'key': 'copy'}, 'percentageComplete': 100 if done else 40,
                           'finished': done, 'successful': done, 'status': 'FINISH_SUCCESS' if done else 'RUNNING'})

    def attachment_post(self, q: dict[str, str], body: bytes, headers: dict[str, str], ident: str) -> Reply:
        """A v1 attachment upload: refused without the XSRF opt-out, parsed as multipart/form-data otherwise."""
        if headers.get('X-Atlassian-Token') != 'nocheck':
            return reply(403, {'message': 'XSRF check failed'})
        message = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
            f'Content-Type: {headers["Content-Type"]}\r\n\r\n'.encode() + body)
        fields, files = {}, []
        for part in message.iter_parts():
            name = part.get_param('name', header='content-disposition')
            if part.get_filename() is None:
                fields[name] = part.get_payload(decode=True).decode()
            else:
                files.append((name, part.get_filename(), part.get_content_type(), part.get_payload(decode=True)))
        self.uploads.append({'page': ident, 'fields': fields, 'files': files})
        title = files[0][1]
        return reply(200, {'results': [{'id': 'att9', 'type': 'attachment', 'title': title}], 'size': 1})


class Handler(BaseHTTPRequestHandler):
    """Hands every request to the server's Fake and writes its reply."""

    protocol_version = 'HTTP/1.1'

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - the base class names it so
        """Keep the test output clean."""

    def handle_request(self) -> None:
        """Read the body, ask the fake, send its reply."""
        body = self.rfile.read(int(self.headers.get('Content-Length') or 0))
        status, headers, payload = self.server.fake.answer(  # type: ignore[attr-defined]
            self.command, dict(self.headers.items()), self.path, body)
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header('Content-Length', str(len(payload)))
        self.send_header('Connection', 'close')
        self.end_headers()
        self.wfile.write(payload)

    do_GET = do_POST = do_PUT = do_DELETE = handle_request


class EndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = Fake()
        self.addCleanup(self.fake.close)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.sleep = Mock()

    def run_cli(self, *argv: str) -> tuple[int, Any, Any]:
        """(exit status, decoded stdout, decoded stderr) of the CLI run against the fake, the environment cleared."""
        out, err = io.StringIO(), io.StringIO()
        env = {'JIRA_URL': self.fake.url, 'JIRA_EMAIL': EMAIL, 'JIRA_API_TOKEN': TOKEN, 'SSL_CERT_FILE': str(CERT)}
        with patch.dict(os.environ, env, clear=True), patch('jira_cli.client.time.sleep', self.sleep), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(['--config', str(self.dir / 'none.json'), *argv])
        return code, json.loads(out.getvalue() or 'null'), json.loads(err.getvalue() or 'null')

    def requests(self, method: str | None = None) -> list[str]:
        """The paths the fake received, optionally for one method."""
        return [seen.path for seen in self.fake.log if method in (None, seen.method)]

    def test_both_api_families_over_tls_with_basic_auth(self) -> None:
        self.assertEqual(self.run_cli('whoami'), (0, {'accountId': 'u1', 'displayName': 'Me'}, None))
        self.assertEqual(self.run_cli('confluence', 'whoami'), (0, {'accountId': 'u1', 'publicName': 'Me'}, None))
        self.assertEqual(self.requests(), ['/rest/api/3/myself', '/wiki/rest/api/user/current'])
        self.assertTrue(all(seen.headers['Authorization'] == AUTH for seen in self.fake.log))
        self.assertTrue(self.fake.log[0].headers['User-Agent'].startswith('super-tools-jira-cli/'))

    def test_an_untrusted_certificate_is_refused(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        env = {'JIRA_URL': self.fake.url, 'JIRA_EMAIL': EMAIL, 'JIRA_API_TOKEN': TOKEN,
               'SSL_CERT_FILE': str(self.dir / 'no-ca.pem')}
        with patch.dict(os.environ, env, clear=True), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(['--config', str(self.dir / 'none.json'), 'whoami'])
        self.assertEqual((code, json.loads(err.getvalue())['error']), (1, 'Network/TLS error or invalid JSON response.'))
        self.assertEqual(self.fake.log, [])

    def test_v2_cursor_pagination_follows_next_links(self) -> None:
        code, pages, _ = self.run_cli('confluence', 'pages', 'list', '--space', 'DOC')
        self.assertEqual((code, [p['id'] for p in pages]), (0, ['1', '2', '3']))
        self.assertEqual(self.requests(), ['/wiki/api/v2/spaces?keys=DOC', '/wiki/api/v2/spaces/98306/pages?limit=250',
                                           '/wiki/api/v2/spaces/98306/pages?cursor=2&limit=250'])
        self.fake.log.clear()
        code, pages, _ = self.run_cli('confluence', 'pages', 'list', '--space', '98306', '--limit', '1')
        self.assertEqual((code, len(pages), self.requests()), (0, 1, ['/wiki/api/v2/spaces/98306/pages?limit=1']))

    def test_v1_cursor_pagination_follows_context_relative_links(self) -> None:
        code, hits, _ = self.run_cli('confluence', 'search', 'type = page')
        self.assertEqual((code, [h['content']['id'] for h in hits]), (0, ['1', '2']))
        self.assertEqual(self.requests(), ['/wiki/rest/api/search?cql=type+%3D+page&limit=100',
                                           '/wiki/rest/api/search?cql=type+%3D+page&cursor=c2&limit=100'])

    def test_update_increments_the_version(self) -> None:
        code, result, _ = self.run_cli('confluence', 'pages', 'update', '5', '--body', 'new', '--apply')
        self.assertEqual((code, result['result']['version']['number']), (0, 4))
        self.assertEqual(self.fake.pages['5']['body']['storage'], {'representation': 'storage', 'value': '<p>new</p>'})

    def test_version_conflict_is_reported_and_not_retried(self) -> None:
        self.fake.conflict_on_put = True
        code, _, err = self.run_cli('confluence', 'pages', 'update', '5', '--body', 'new', '--apply')
        self.assertEqual(code, 1)
        self.assertTrue(err['error'].startswith('Version conflict: page 5 is now at version 4; '
                                                'this edit was based on version 3.'), err['error'])
        self.assertEqual((err['http_status'], err['write_outcome_uncertain']), (409, False))
        self.assertEqual(len(self.requests('PUT')), 1)
        self.assertEqual(self.fake.pages['5']['body']['storage']['value'], '<p>old</p>')

    def test_rate_limited_read_waits_retry_after_then_succeeds(self) -> None:
        self.fake.faults.append(('GET', '/wiki/api/v2/pages/5', reply(429, {'message': 'Rate limited'},
                                                                      {'Retry-After': '2'})))
        code, page, _ = self.run_cli('confluence', 'pages', 'get', '5')
        self.assertEqual((code, page['id']), (0, '5'))
        self.assertEqual(self.requests(), ['/wiki/api/v2/pages/5'] * 2)
        self.sleep.assert_called_once_with(2.0)

    def test_long_retry_after_is_reported_with_the_reason(self) -> None:
        self.fake.faults.append(('GET', '/wiki/api/v2/pages/5', reply(
            429, {'message': 'Rate limited'}, {'Retry-After': '120', 'RateLimit-Reason': 'confluence-quota-based'})))
        code, _, err = self.run_cli('confluence', 'pages', 'get', '5')
        self.assertEqual((code, err), (1, {
            'error': 'HTTP 429: Rate limited Rate limited; Retry-After=120; RateLimit-Reason=confluence-quota-based.',
            'http_status': 429, 'write_outcome_uncertain': False}))
        self.assertEqual(len(self.requests()), 1)
        self.sleep.assert_not_called()

    def test_rate_limited_write_is_not_retried(self) -> None:
        self.fake.faults.append(('POST', '/wiki/api/v2/pages', reply(429, None, {'Retry-After': '1'})))
        code, _, err = self.run_cli('confluence', 'pages', 'create', '--space', 'DOC', '--title', 'T', '--body', 'b',
                                    '--apply')
        self.assertEqual((code, err['http_status']), (1, 429))
        self.assertEqual(len(self.requests('POST')), 1)
        self.sleep.assert_not_called()

    def test_preview_sends_no_write(self) -> None:
        code, preview, _ = self.run_cli('confluence', 'pages', 'create', '--space', 'DOC', '--title', 'T', '--body', 'b')
        self.assertEqual((code, preview['dry_run']), (0, True))
        self.assertEqual(self.requests(), ['/wiki/api/v2/spaces?keys=DOC'])
        code, created, _ = self.run_cli('confluence', 'pages', 'create', '--space', 'DOC', '--title', 'T', '--body', 'b',
                                        '--apply')
        self.assertEqual((code, created['result']['id'], self.fake.pages['6']['title']), (0, '6', 'T'))

    def test_an_api_redirect_to_another_host_is_refused(self) -> None:
        self.fake.faults.append(('GET', '/wiki/api/v2/pages/5', (302, {'Location': f'https://localhost:{self.fake.port}/x'},
                                                                 b'')))
        code, _, err = self.run_cli('confluence', 'pages', 'get', '5')
        self.assertEqual((code, err['http_status']), (1, 302))
        self.assertEqual([seen.host for seen in self.fake.log], [f'127.0.0.1:{self.fake.port}'])

    def test_download_follows_the_redirect_to_storage_without_credentials(self) -> None:
        out = self.dir / 'notes.txt'
        code, result, _ = self.run_cli('confluence', 'attachments', 'download', 'att9', '--out', str(out))
        self.assertEqual((code, result['bytes'], out.read_bytes()), (0, len(MEDIA), MEDIA))
        self.assertEqual(out.stat().st_mode & 0o777, 0o600)
        media = self.fake.log[-1]
        self.assertEqual((media.path, media.host), ('/media/att9', f'localhost:{self.fake.port}'))
        self.assertNotIn('Authorization', media.headers)
        self.assertEqual(self.fake.log[-2].headers['Authorization'], AUTH)

    def test_upload_sends_parseable_multipart_with_the_xsrf_opt_out(self) -> None:
        source = self.dir / 'notes v1.txt'
        source.write_bytes(b'line one\r\n--not a boundary\r\n')
        code, result, _ = self.run_cli('confluence', 'attachments', 'upload', '5', str(source), '--comment', 'say "hi"',
                                       '--apply')
        self.assertEqual((code, result['result']['results'][0]['title']), (0, 'notes v1.txt'))
        self.assertEqual(self.fake.uploads, [{'page': '5', 'fields': {'minorEdit': 'false', 'comment': 'say "hi"'},
                                              'files': [('file', 'notes v1.txt', 'text/plain', source.read_bytes())]}])

    def test_long_task_wait_polls_with_the_injected_sleep(self) -> None:
        code, task, _ = self.run_cli('confluence', 'longtask', 'get', '77', '--wait', '10')
        self.assertEqual((code, task['finished'], self.fake.task_polls), (0, True, 3))
        self.assertEqual([c.args for c in self.sleep.call_args_list], [(2.0,), (2.0,)])

    def test_errors_are_normalised_from_both_confluence_apis(self) -> None:
        self.assertEqual(self.run_cli('confluence', 'pages', 'get', '9')[2], {
            'error': 'HTTP 404: NOT_FOUND: Cannot find a page with id [9]', 'http_status': 404,
            'write_outcome_uncertain': False})
        self.assertEqual(self.run_cli('confluence', 'templates', 'get', '9')[2]['error'],
                         'HTTP 404: Cannot get template with id: 9')

    def test_the_token_never_reaches_the_output(self) -> None:
        self.fake.faults.append(('GET', '/rest/api/3/myself', reply(400, {'errorMessages': [f'bad token {TOKEN}']})))
        code, _, err = self.run_cli('whoami')
        self.assertEqual((code, err['error']), (1, 'HTTP 400: bad token [REDACTED]'))


if __name__ == '__main__':
    unittest.main(verbosity=2)
