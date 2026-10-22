#!/usr/bin/env python3
"""Confluence tests for jira-cli against fake clients and a patched opener; no network, no credentials."""
import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import urllib.error

from jira_cli.cli import build_parser, dispatch, display, main, row_of
from jira_cli.client import API_BASES, Client, JiraError, confluence_url_for, multipart, query, validate_confluence_url
from jira_cli.common import upload
from jira_cli.config import Settings, resolve, save_profile
from jira_cli.bodies import body_of, body_options, storage
from jira_cli.confluence import await_task, poll, space_id

SETTINGS = Settings(url='https://example.atlassian.net', email='me@example.com', project='TEST', token='t')


def response(body, headers=None):
    """A context-manager HTTP response whose read() returns `body`."""
    r = Mock()
    r.__enter__ = Mock(return_value=r)
    r.__exit__ = Mock(return_value=False)
    r.read.return_value = body
    r.headers = headers or {}
    return r


def http_error(code, body=b'', headers=None):
    """An HTTPError with `code`, `body` and `headers`."""
    return urllib.error.HTTPError('url', code, 'msg', headers if headers is not None else {}, io.BytesIO(body))


class Recorder:
    """A client stand-in that records (method, api, path, data) and answers from `replies`, keyed by (method, path prefix)."""

    def __init__(self, replies=None):
        self.calls = []
        self.replies = replies or {}

    def reply(self, method, path, data, default):
        """The reply registered under the longest prefix of `path` for `method`, else `default`."""
        matches = [(prefix, value) for (m, prefix), value in self.replies.items() if m == method and path.startswith(prefix)]
        if not matches:
            return default
        value = max(matches, key=lambda match: len(match[0]))[1]
        return value(path, data) if callable(value) else value

    def request(self, method, path, data=None, read_only=False, api='jira', **kwargs):
        self.calls.append((method, api, path, data))
        return self.reply(method, path, data, {'ok': True})

    def cursor(self, path, api='confluence', limit=0, page_size=250, field='results'):
        self.calls.append(('LIST', api, path, limit))
        return self.reply('LIST', path, None, [])

    def upload(self, path, fields, files, api='confluence-v1', method='POST'):
        self.calls.append(('UPLOAD', api, path, (method, fields, files)))
        return self.reply('UPLOAD', path, None, {'results': []})

    def download(self, path, dest, api='confluence-v1', overwrite=False):
        self.calls.append(('DOWNLOAD', api, path, (dest, overwrite)))
        return {'path': dest, 'bytes': 5, 'content_type': 'text/plain'}


class Base(unittest.TestCase):
    def setUp(self):
        self.client = Recorder()
        self.settings = SETTINGS

    def run_command(self, argv):
        return dispatch(build_parser().parse_args(argv), self.client, self.settings)

    def writes(self):
        return [c for c in self.client.calls if c[0] != 'GET']


class ApiFamilies(unittest.TestCase):
    def setUp(self):
        self.client = Client('https://example.atlassian.net', 'me@example.com', 'test-secret')

    def sent(self, api, path, method='GET', data=None):
        with patch.object(self.client.opener, 'open', return_value=response(b'{"id":"1"}')) as req:
            self.client.request(method, path, data, api=api)
        return req.call_args.args[0]

    def test_each_family_has_its_base_path(self):
        self.assertEqual(API_BASES, {'jira': '/rest/api/3', 'confluence': '/wiki/api/v2', 'confluence-v1': '/wiki/rest/api'})
        self.assertEqual(self.sent('jira', '/myself').full_url, 'https://example.atlassian.net/rest/api/3/myself')
        self.assertEqual(self.sent('confluence', '/pages?limit=5').full_url, 'https://example.atlassian.net/wiki/api/v2/pages?limit=5')
        self.assertEqual(self.sent('confluence-v1', '/space').full_url, 'https://example.atlassian.net/wiki/rest/api/space')

    def test_jira_is_the_default_family(self):
        with patch.object(self.client.opener, 'open', return_value=response(b'{}')) as req:
            self.client.request('GET', '/myself')
        self.assertEqual(req.call_args.args[0].full_url, 'https://example.atlassian.net/rest/api/3/myself')

    def test_unknown_family_is_refused_before_sending(self):
        with patch.object(self.client.opener, 'open') as req:
            with self.assertRaisesRegex(JiraError, 'Unknown API family'):
                self.client.request('GET', '/x', api='bitbucket')
        req.assert_not_called()

    def test_path_checks_apply_to_every_family(self):
        bad = ['https://evil.test/x', '//evil.test/x', '/../x', '/%2e%2e/x', '/x#fragment', '/a\\b', 'x', '/a\nb']
        with patch.object(self.client.opener, 'open') as req:
            for api in API_BASES:
                for path in bad:
                    with self.assertRaises(JiraError, msg=(api, path)):
                        self.client.request('GET', path, api=api)
        req.assert_not_called()

    def test_confluence_write_is_not_retried_and_is_uncertain(self):
        with patch.object(self.client.opener, 'open', side_effect=http_error(503, b'test-secret')) as req:
            with self.assertRaises(JiraError) as ctx:
                self.client.request('POST', '/pages', {}, api='confluence')
        self.assertEqual(req.call_count, 1)
        self.assertTrue(ctx.exception.uncertain)
        self.assertNotIn('test-secret', str(ctx.exception))

    def test_confluence_read_is_retried(self):
        with patch.object(self.client.opener, 'open', side_effect=[http_error(429, headers={'Retry-After': '0'}), response(b'{}')]) as req, \
                patch('jira_cli.client.time.sleep'):
            self.client.request('GET', '/pages', api='confluence')
        self.assertEqual(req.call_count, 2)


class RawApi(Base):
    def test_api_family_option_defaults_to_jira(self):
        self.assertEqual(build_parser().parse_args(['api', 'GET', '/myself']).api, 'jira')
        self.run_command(['api', 'GET', '/myself'])
        self.assertEqual(self.client.calls, [('GET', 'jira', '/myself', None)])

    def test_api_family_routes_reads_and_previews(self):
        self.run_command(['api', 'GET', '/spaces', '--api', 'confluence'])
        self.assertEqual(self.client.calls[-1], ('GET', 'confluence', '/spaces', None))
        preview = self.run_command(['api', 'DELETE', '/space/KEY', '--api', 'confluence-v1'])
        self.assertEqual((preview['dry_run'], preview['path']), (True, '/wiki/rest/api/space/KEY'))
        self.assertEqual(self.writes(), [])
        result = self.run_command(['api', 'DELETE', '/pages/5', '--api', 'confluence', '--apply', '--yes'])
        self.assertEqual(result['path'], '/wiki/api/v2/pages/5')
        self.assertEqual(self.writes(), [('DELETE', 'confluence', '/pages/5', None)])

    def test_api_family_rejects_unknown_names(self):
        with patch('sys.stderr', io.StringIO()), self.assertRaises(SystemExit) as ctx:
            build_parser().parse_args(['api', 'GET', '/x', '--api', 'bitbucket'])
        self.assertEqual(ctx.exception.code, 2)

    def test_jira_previews_keep_their_path(self):
        preview = self.run_command(['api', 'POST', '/issue'])
        self.assertEqual(preview['path'], '/rest/api/3/issue')
        self.assertEqual(json.loads(json.dumps(preview))['method'], 'POST')


class ConfluenceUrl(unittest.TestCase):
    def test_site_url_serves_both_products(self):
        self.assertEqual(confluence_url_for('https://example.atlassian.net'), 'https://example.atlassian.net')
        client = Client('https://example.atlassian.net', 'e', 't')
        self.assertEqual(client.base('confluence'), 'https://example.atlassian.net/wiki/api/v2')

    def test_jira_gateway_maps_to_confluence_gateway(self):
        self.assertEqual(confluence_url_for('https://api.atlassian.com/ex/jira/abc-123'),
                         'https://api.atlassian.com/ex/confluence/abc-123')
        client = Client('https://api.atlassian.com/ex/jira/abc-123/', 'e', 't')
        self.assertEqual(client.base('jira'), 'https://api.atlassian.com/ex/jira/abc-123/rest/api/3')
        self.assertEqual(client.base('confluence-v1'), 'https://api.atlassian.com/ex/confluence/abc-123/wiki/rest/api')

    def test_unknown_gateway_path_needs_an_explicit_url(self):
        for url in ('https://api.atlassian.com', 'https://api.atlassian.com/ex/jira', 'https://api.atlassian.com/ex/bitbucket/abc'):
            self.assertIsNone(confluence_url_for(url), url)
        client = Client('https://api.atlassian.com/ex/other/abc', 'e', 't')
        self.assertEqual(client.base('jira'), 'https://api.atlassian.com/ex/other/abc/rest/api/3')
        with patch.object(client.opener, 'open') as req:
            with self.assertRaisesRegex(JiraError, '--confluence-url'):
                client.request('GET', '/spaces', api='confluence')
        req.assert_not_called()

    def test_explicit_confluence_url_wins_and_is_validated(self):
        client = Client('https://api.atlassian.com/ex/jira/abc', 'e', 't', confluence_url='https://wiki.example.com/')
        self.assertEqual(client.base('confluence'), 'https://wiki.example.com/wiki/api/v2')
        for bad in ('http://example.atlassian.net', 'https://example.atlassian.net/wiki', 'https://example.atlassian.net/wiki/',
                    'https://u:p@example.atlassian.net', 'https://example.atlassian.net?x=1'):
            with self.assertRaises(JiraError, msg=bad):
                validate_confluence_url(bad)
        with self.assertRaises(JiraError):
            Client('https://example.atlassian.net', 'e', 't', confluence_url='https://example.atlassian.net/wiki')


class ConfluenceProfiles(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = str(Path(self.tmp.name) / 'config.json')

    def parse(self, argv):
        return build_parser().parse_args([*argv, '--config', self.path])

    def test_configure_saves_confluence_url_and_never_a_token(self):
        with patch.dict(os.environ, {'JIRA_API_TOKEN': 'secret-1', 'ATLASSIAN_API_TOKEN': 'secret-2'}, clear=True):
            result = save_profile(self.parse(['configure', '--url', 'https://api.atlassian.com/ex/jira/abc', '--email', 'a@b.com',
                                              '--confluence-url', 'https://api.atlassian.com/ex/confluence/abc/']))
        self.assertEqual(result['settings']['confluence_url'], 'https://api.atlassian.com/ex/confluence/abc')
        text = Path(self.path).read_text()
        self.assertNotIn('secret', text)
        self.assertNotIn('token', text)
        with self.assertRaises(JiraError):
            save_profile(self.parse(['configure', '--confluence-url', 'https://example.atlassian.net/wiki']))

    def test_confluence_url_precedence_option_env_profile(self):
        save_profile(self.parse(['configure', '--url', 'https://example.atlassian.net', '--email', 'a@b.com',
                                 '--confluence-url', 'https://profile.example.com']))
        with patch.dict(os.environ, {'JIRA_API_TOKEN': 't', 'CONFLUENCE_URL': 'https://env.example.com'}, clear=True):
            self.assertEqual(resolve(self.parse(['whoami', '--confluence-url', 'https://option.example.com'])).confluence_url,
                             'https://option.example.com')
            self.assertEqual(resolve(self.parse(['whoami'])).confluence_url, 'https://env.example.com')
        with patch.dict(os.environ, {'JIRA_API_TOKEN': 't'}, clear=True):
            self.assertEqual(resolve(self.parse(['whoami'])).confluence_url, 'https://profile.example.com')
        with patch.dict(os.environ, {'JIRA_API_TOKEN': 't', 'CONFLUENCE_URL': 'https://example.atlassian.net/wiki'}, clear=True):
            with self.assertRaises(JiraError):
                resolve(self.parse(['whoami']))

    def test_atlassian_credential_names_and_jira_precedence(self):
        save_profile(self.parse(['configure', '--url', 'https://example.atlassian.net', '--email', 'profile@b.com']))
        with patch.dict(os.environ, {'ATLASSIAN_API_TOKEN': ' at\n', 'ATLASSIAN_EMAIL': 'atl@b.com'}, clear=True):
            settings = resolve(self.parse(['whoami']))
        self.assertEqual((settings.token, settings.email), ('at', 'atl@b.com'))
        env = {'ATLASSIAN_API_TOKEN': 'at', 'ATLASSIAN_EMAIL': 'atl@b.com', 'JIRA_API_TOKEN': 'jt', 'JIRA_EMAIL': 'jira@b.com'}
        with patch.dict(os.environ, env, clear=True):
            settings = resolve(self.parse(['whoami']))
        self.assertEqual((settings.token, settings.email), ('jt', 'jira@b.com'))
        with patch.dict(os.environ, {'ATLASSIAN_API_TOKEN': 'at'}, clear=True):
            self.assertEqual(resolve(self.parse(['whoami', '--email', 'opt@b.com'])).email, 'opt@b.com')


class ConfluenceWhoami(Base):
    def test_whoami_reads_the_current_user_over_v1(self):
        self.client.replies[('GET', '/user/current')] = {'accountId': 'acc', 'type': 'known'}
        self.assertEqual(self.run_command(['confluence', 'whoami']), {'accountId': 'acc', 'type': 'known'})
        self.assertEqual(self.client.calls, [('GET', 'confluence-v1', '/user/current', None)])

    def test_main_passes_the_confluence_url_to_the_client(self):
        out, err = io.StringIO(), io.StringIO()
        env = {'JIRA_URL': 'https://api.atlassian.com/ex/jira/abc', 'JIRA_EMAIL': 'a@b.com', 'JIRA_API_TOKEN': 't',
               'XDG_CONFIG_HOME': self.id()}
        with patch.dict(os.environ, env, clear=True), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                patch('jira_cli.client.Client.request', autospec=True, return_value={'accountId': 'acc'}) as request:
            code = main(['confluence', 'whoami'])
        self.assertEqual((code, json.loads(out.getvalue())), (0, {'accountId': 'acc'}))
        client = request.call_args.args[0]
        self.assertEqual(client.base('confluence-v1'), 'https://api.atlassian.com/ex/confluence/abc/wiki/rest/api')


class CursorPagination(unittest.TestCase):
    def setUp(self):
        self.client = Client('https://example.atlassian.net', 'e', 't')

    def pages(self, *bodies):
        return patch.object(self.client, 'request', side_effect=list(bodies))

    def test_follows_next_links_until_the_last_page(self):
        with self.pages({'results': [1, 2], '_links': {'next': '/wiki/api/v2/pages?cursor=abc&limit=250'}},
                        {'results': [3], '_links': {}}) as request:
            self.assertEqual(self.client.cursor('/pages?space-id=1'), [1, 2, 3])
        self.assertEqual([c.args[:2] for c in request.call_args_list],
                         [('GET', '/pages?space-id=1&limit=250'), ('GET', '/pages?cursor=abc&limit=250')])
        self.assertEqual({c.kwargs['api'] for c in request.call_args_list}, {'confluence'})

    def test_v1_links_are_relative_to_the_wiki_context(self):
        with self.pages({'results': [1], '_links': {'next': '/rest/api/search?cursor=x&limit=25&cql=type%3Dpage'}},
                        {'results': [2], '_links': {'next': '/wiki/rest/api/search?cursor=y'}},
                        {'results': [3]}) as request:
            self.assertEqual(self.client.cursor('/search?cql=type%3Dpage', api='confluence-v1', page_size=25), [1, 2, 3])
        self.assertEqual([c.args[1] for c in request.call_args_list],
                         ['/search?cql=type%3Dpage&limit=25', '/search?cursor=x&limit=25&cql=type%3Dpage', '/search?cursor=y'])

    def test_limit_caps_page_size_and_stops_early(self):
        with self.pages({'results': [1, 2, 3], '_links': {'next': '/wiki/api/v2/pages?cursor=a'}}) as request:
            self.assertEqual(self.client.cursor('/pages', limit=2), [1, 2])
        self.assertEqual(request.call_count, 1)
        self.assertIn('limit=2', request.call_args.args[1])
        with self.pages({'results': [1], '_links': {'next': '/wiki/api/v2/pages?cursor=a'}}, {'results': [2, 3]}) as request:
            self.assertEqual(self.client.cursor('/pages', limit=2), [1, 2])

    def test_repeated_next_link_stops(self):
        page = {'results': [1], '_links': {'next': '/wiki/api/v2/pages?cursor=a'}}
        with self.pages(page, page, page):
            with self.assertRaisesRegex(JiraError, 'Repeated'):
                self.client.cursor('/pages')

    def test_next_link_to_another_host_or_api_is_refused(self):
        for link in ('https://evil.test/wiki/api/v2/pages?cursor=a', '//evil.test/wiki/api/v2/pages', '/rest/api/3/myself',
                     '/wiki/rest/api/space?cursor=a', 'http://example.atlassian.net/wiki/api/v2/pages', '/wiki/api/v2/../x'):
            with self.pages({'results': [1], '_links': {'next': link}}, {'results': [2]}):
                with self.assertRaises(JiraError, msg=link):
                    self.client.cursor('/pages')

    def test_absolute_link_on_the_site_and_gateway_prefix_are_followed(self):
        with self.pages({'results': [1], '_links': {'next': 'https://example.atlassian.net/wiki/api/v2/pages?cursor=a'}},
                        {'results': [2]}) as request:
            self.assertEqual(self.client.cursor('/pages'), [1, 2])
        self.assertEqual(request.call_args.args[1], '/pages?cursor=a')
        gateway = Client('https://api.atlassian.com/ex/jira/abc', 'e', 't')
        with patch.object(gateway, 'request', side_effect=[{'results': [1], '_links': {'next': '/ex/confluence/abc/wiki/api/v2/pages?cursor=a'}},
                                                         {'results': [2], '_links': {'next': '/wiki/api/v2/pages?cursor=b'}},
                                                         {'results': [3]}]) as request:
            self.assertEqual(gateway.cursor('/pages'), [1, 2, 3])
        self.assertEqual([c.args[1] for c in request.call_args_list][1:], ['/pages?cursor=a', '/pages?cursor=b'])
        with patch.object(gateway, 'request', side_effect=[{'results': [1], '_links': {'next': '/ex/confluence/other/wiki/api/v2/pages'}}]):
            with self.assertRaises(JiraError):
                gateway.cursor('/pages')

    def test_bad_shape_is_an_error(self):
        with self.pages({'results': 'x'}):
            with self.assertRaisesRegex(JiraError, 'pagination'):
                self.client.cursor('/pages')
        with self.pages([1, 2]):
            with self.assertRaisesRegex(JiraError, 'pagination'):
                self.client.cursor('/pages')


def tasks(*states):
    """A request side effect returning one long-task state per call, then repeating the last."""
    states = list(states)

    def reply(path, data):
        return states.pop(0) if len(states) > 1 else states[0]
    return reply


RUNNING = {'id': 't1', 'finished': False, 'successful': False, 'percentageComplete': 40, 'messages': []}
DONE = {'id': 't1', 'finished': True, 'successful': True, 'percentageComplete': 100, 'messages': []}
FAILED = {'id': 't1', 'finished': True, 'successful': False, 'percentageComplete': 100,
          'messages': [{'translation': 'Permission denied'}]}


class LongTasks(Base):
    def test_poll_is_bounded_by_attempts_not_the_clock(self):
        sleep = Mock()
        fetch = Mock(return_value={'finished': False})
        result, done = poll(fetch, lambda r: r['finished'], wait=10, interval=2, sleep=sleep)
        self.assertEqual((result, done), ({'finished': False}, False))
        self.assertEqual(fetch.call_count, 6)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [2] * 5)
        fetch = Mock(side_effect=[{'finished': False}, {'finished': True}])
        self.assertEqual(poll(fetch, lambda r: r['finished'], wait=0, sleep=sleep), ({'finished': False}, False))
        sleep.reset_mock()
        fetch = Mock(side_effect=[{'finished': False}, {'finished': True}])
        self.assertEqual(poll(fetch, lambda r: r['finished'], wait=60, sleep=sleep), ({'finished': True}, True))
        self.assertEqual(sleep.call_count, 1)

    def test_await_task_success_failure_and_timeout(self):
        self.client.replies[('GET', '/longtask/t1')] = tasks(RUNNING, DONE)
        with patch('jira_cli.confluence.time.sleep') as sleep:
            self.assertEqual(await_task(self.client, 't1', 10), DONE)
        self.assertEqual(sleep.call_count, 1)
        self.assertEqual(self.client.calls[0], ('GET', 'confluence-v1', '/longtask/t1', None))
        self.client.replies[('GET', '/longtask/t1')] = tasks(FAILED)
        with self.assertRaisesRegex(JiraError, 'failed: Permission denied'):
            await_task(self.client, 't1', 10)
        self.client.replies[('GET', '/longtask/t1')] = tasks(RUNNING)
        with patch('jira_cli.confluence.time.sleep') as sleep, self.assertRaisesRegex(JiraError, r'still running after 4 s \(40%\)'):
            await_task(self.client, 't1', 4)
        self.assertEqual(sleep.call_count, 2)

    def test_longtask_get_returns_the_state_without_waiting(self):
        self.client.replies[('GET', '/longtask/t1')] = RUNNING
        with patch('jira_cli.confluence.time.sleep') as sleep:
            self.assertEqual(self.run_command(['confluence', 'longtask', 'get', 't1']), RUNNING)
        sleep.assert_not_called()

    def test_longtask_get_wait_polls(self):
        self.client.replies[('GET', '/longtask/t%2F1')] = tasks(RUNNING, DONE)
        with patch('jira_cli.confluence.time.sleep'):
            self.assertEqual(self.run_command(['confluence', 'longtask', 'get', 't/1', '--wait', '30']), DONE)

    def test_longtask_list_pages_v1(self):
        self.client.replies[('LIST', '/longtask')] = [RUNNING]
        self.assertEqual(self.run_command(['confluence', 'longtask', 'list', '--limit', '5']), [RUNNING])
        self.assertEqual(self.client.calls, [('LIST', 'confluence-v1', '/longtask', 5)])

    def test_wait_bounds(self):
        for value in ('-1', '3601', 'x'):
            with patch('sys.stderr', io.StringIO()), self.assertRaises(SystemExit):
                build_parser().parse_args(['confluence', 'longtask', 'get', 't1', '--wait', value])


CONVERTING = {'status': 'WORKING'}
CONVERTED = {'status': 'COMPLETED', 'value': '<p>a</p>', 'representation': 'view'}


class Bodies(unittest.TestCase):
    def body(self, argv, required=True):
        parser = argparse.ArgumentParser()
        body_options(parser, required)
        return body_of(parser.parse_args(argv))

    def file(self, text):
        handle = tempfile.NamedTemporaryFile('w', suffix='.txt', delete=False, encoding='utf-8')
        handle.write(text)
        handle.close()
        self.addCleanup(os.unlink, handle.name)
        return handle.name

    def test_plain_text_becomes_escaped_storage_paragraphs(self):
        self.assertEqual(storage('a < b & c > d\n\n"q" \'s\''),
                         '<p>a &lt; b &amp; c &gt; d</p><p></p><p>"q" \'s\'</p>')
        self.assertEqual(storage('one\r\ntwo\n'), '<p>one</p><p>two</p>')
        self.assertEqual(storage('<ac:structured-macro ac:name="x"/>'), '<p>&lt;ac:structured-macro ac:name="x"/&gt;</p>')

    def test_text_outside_xml_is_refused(self):
        for text in ('bell\x07', 'nul\x00', 'fffe\ufffe'):
            with self.assertRaisesRegex(JiraError, 'not allowed in XML'):
                storage(text)
        self.assertEqual(storage('tab\tend'), '<p>tab\tend</p>')

    def test_body_option_is_plain_text_in_storage(self):
        self.assertEqual(self.body(['--body', 'x & y']), {'representation': 'storage', 'value': '<p>x &amp; y</p>'})
        self.assertEqual(self.body(['--body-file', self.file('line\n')]), {'representation': 'storage', 'value': '<p>line</p>'})

    def test_body_file_formats_pass_through_unchanged(self):
        raw = '<p>Already <strong>storage</strong></p>\n'
        self.assertEqual(self.body(['--body-file', self.file(raw), '--body-format', 'storage']),
                         {'representation': 'storage', 'value': raw})
        self.assertEqual(self.body(['--body-file', self.file('h1. Title'), '--body-format', 'wiki']),
                         {'representation': 'wiki', 'value': 'h1. Title'})
        doc = '{"type": "doc", "version": 1, "content": [{"type": "paragraph", "content": []}]}'
        self.assertEqual(self.body(['--body-file', self.file(doc), '--body-format', 'atlas_doc_format']),
                         {'representation': 'atlas_doc_format', 'value': doc})

    def test_adf_must_be_a_doc_node(self):
        bad = ['not json', '[]', '{"type": "paragraph", "version": 1, "content": []}',
               '{"type": "doc", "version": 1}', '{"type": "doc", "version": 1, "content": {}}',
               '{"type": "doc", "version": "1", "content": []}']
        for text in bad:
            with self.assertRaisesRegex(JiraError, 'ADF', msg=text):
                self.body(['--body-file', self.file(text), '--body-format', 'atlas_doc_format'])

    def test_format_needs_a_file_and_bodies_must_not_be_empty(self):
        with self.assertRaisesRegex(JiraError, '--body-format needs --body-file'):
            self.body(['--body', 'x', '--body-format', 'wiki'])
        for argv in (['--body', ''], ['--body-file', self.file('\n'), '--body-format', 'storage']):
            with self.assertRaisesRegex(JiraError, 'must not be empty'):
                self.body(argv)
        self.assertIsNone(self.body([], required=False))
        with patch('sys.stderr', io.StringIO()), self.assertRaises(SystemExit):
            self.body([])


class Convert(Base):
    def setUp(self):
        super().setUp()
        self.client.replies[('POST', '/contentbody/convert/async/')] = {'asyncId': 'a:1'}

    def test_convert_posts_then_polls_the_result(self):
        self.client.replies[('GET', '/contentbody/convert/async/a%3A1')] = tasks(CONVERTING, CONVERTED)
        with patch('jira_cli.confluence.time.sleep') as sleep:
            result = self.run_command(['confluence', 'convert', '--from', 'storage', '--to', 'view', '--value', '<p>a</p>'])
        self.assertEqual(result, CONVERTED)
        self.assertEqual(sleep.call_count, 1)
        self.assertEqual(self.client.calls[0], ('POST', 'confluence-v1', '/contentbody/convert/async/view',
                                                {'representation': 'storage', 'value': '<p>a</p>'}))

    def test_convert_reads_a_file(self):
        self.client.replies[('GET', '/contentbody/convert/async/')] = CONVERTED
        name = Bodies.file(self, '{"type": "doc", "version": 1, "content": []}')
        self.run_command(['confluence', 'convert', '--from', 'atlas_doc_format', '--to', 'storage', '--value-file', name])
        self.assertEqual(self.client.calls[0][3]['value'], '{"type": "doc", "version": 1, "content": []}')

    def test_unsupported_conversion_is_refused_before_sending(self):
        for source, target in (('editor', 'view'), ('atlas_doc_format', 'atlas_doc_format'), ('storage', 'storage')):
            with self.assertRaisesRegex(JiraError, 'Unsupported conversion'):
                self.run_command(['confluence', 'convert', '--from', source, '--to', target, '--value', 'x'])
        self.assertEqual(self.client.calls, [])

    def test_conversion_timeout_and_failure_are_clean_errors(self):
        self.client.replies[('GET', '/contentbody/convert/async/')] = tasks(CONVERTING)
        with patch('jira_cli.confluence.time.sleep') as sleep, \
                self.assertRaisesRegex(JiraError, r'Conversion a:1 still WORKING after 4 s'):
            self.run_command(['confluence', 'convert', '--from', 'storage', '--to', 'view', '--value', 'x', '--wait', '4'])
        self.assertEqual(sleep.call_count, 2)
        self.client.replies[('GET', '/contentbody/convert/async/')] = {'status': 'FAILED', 'error': 'bad macro'}
        with self.assertRaisesRegex(JiraError, 'Conversion a:1 failed: bad macro'):
            self.run_command(['confluence', 'convert', '--from', 'storage', '--to', 'view', '--value', 'x'])

    def test_missing_async_id_is_an_error(self):
        self.client.replies[('POST', '/contentbody/convert/async/')] = {'unexpected': True}
        with self.assertRaisesRegex(JiraError, 'asyncId'):
            self.run_command(['confluence', 'convert', '--from', 'storage', '--to', 'view', '--value', 'x'])


def stream(body, headers=None):
    """A response whose read(n) yields `body` once, then end of file."""
    r = response(body, headers)
    r.read.side_effect = [body, b'']
    return r


def redirect(location, code=302):
    """A redirect HTTPError pointing at `location`."""
    return http_error(code, headers={'Location': location})


class Multipart(unittest.TestCase):
    def test_framing_is_crlf_with_a_closing_boundary(self):
        body, ctype = multipart({'comment': 'v2', 'minorEdit': 'true'}, [('file', 'a.txt', 'text/plain', b'hi\n')], boundary='XyZ')
        self.assertEqual(ctype, 'multipart/form-data; boundary=XyZ')
        self.assertEqual(body, b'--XyZ\r\nContent-Disposition: form-data; name="comment"\r\n'
                               b'Content-Type: text/plain; charset=utf-8\r\n\r\nv2\r\n'
                               b'--XyZ\r\nContent-Disposition: form-data; name="minorEdit"\r\n'
                               b'Content-Type: text/plain; charset=utf-8\r\n\r\ntrue\r\n'
                               b'--XyZ\r\nContent-Disposition: form-data; name="file"; filename="a.txt"\r\n'
                               b'Content-Type: text/plain\r\n\r\nhi\n\r\n--XyZ--\r\n')

    def test_boundary_is_random_and_never_inside_a_part(self):
        _, first = multipart({}, [('file', 'a', 'text/plain', b'x')])
        _, second = multipart({}, [('file', 'a', 'text/plain', b'x')])
        self.assertNotEqual(first, second)
        with patch('jira_cli.client.secrets.token_hex', side_effect=['aaaa', 'bbbb']):
            body, ctype = multipart({}, [('file', 'a', 'text/plain', b'--jira-cli-aaaa inside')])
        self.assertTrue(ctype.endswith('boundary=jira-cli-bbbb'))
        self.assertIn(b'--jira-cli-aaaa inside', body)

    def test_names_and_filenames_are_escaped(self):
        body, _ = multipart({'we"ird': 'v'}, [('file', 'a"b\r\nc\u00e9.txt', 'text/plain', b'')], boundary='B')
        self.assertIn(b'name="we%22ird"', body)
        self.assertIn('filename="a%22b%0D%0Ac\u00e9.txt"'.encode(), body)
        self.assertNotIn(b'a"b', body)


class Transfers(unittest.TestCase):
    def setUp(self):
        self.client = Client('https://example.atlassian.net', 'me@example.com', 'test-secret')
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.dest = Path(self.dir.name) / 'out.bin'

    def test_upload_sends_multipart_with_the_xsrf_header(self):
        with patch.object(self.client.opener, 'open', return_value=response(b'{"results":[]}')) as req:
            result = self.client.upload('/content/1/child/attachment', {'minorEdit': 'true'},
                                        [('file', 'a.txt', 'text/plain', b'hi')])
        sent = req.call_args.args[0]
        self.assertEqual(result, {'results': []})
        self.assertEqual(sent.full_url, 'https://example.atlassian.net/wiki/rest/api/content/1/child/attachment')
        self.assertEqual(sent.get_method(), 'POST')
        self.assertEqual(sent.get_header('X-atlassian-token'), 'nocheck')
        self.assertTrue(sent.get_header('Content-type').startswith('multipart/form-data; boundary='))
        self.assertIn(b'filename="a.txt"', sent.data)

    def test_upload_is_never_retried(self):
        with patch.object(self.client.opener, 'open', side_effect=http_error(503, b'test-secret')) as req:
            with self.assertRaises(JiraError) as ctx:
                self.client.upload('/content/1/child/attachment', {}, [('file', 'a', 'text/plain', b'')])
        self.assertEqual(req.call_count, 1)
        self.assertTrue(ctx.exception.uncertain)
        self.assertNotIn('test-secret', str(ctx.exception))

    def opened(self, *replies):
        patcher = patch.object(self.client.opener, 'open', side_effect=list(replies))
        self.addCleanup(patcher.stop)
        return patcher.start()

    def test_download_follows_redirects_without_credentials_off_site(self):
        req = self.opened(redirect('/wiki/download/attachments/1/a.bin'),
                          redirect('https://api.media.atlassian.com/file/x/binary?token=t'),
                          stream(b'payload', {'Content-Type': 'application/octet-stream'}))
        result = self.client.download('/content/1/child/attachment/att2/download', str(self.dest))
        urls = [c.args[0].full_url for c in req.call_args_list]
        auths = [c.args[0].get_header('Authorization') for c in req.call_args_list]
        self.assertEqual(urls, ['https://example.atlassian.net/wiki/rest/api/content/1/child/attachment/att2/download',
                                'https://example.atlassian.net/wiki/download/attachments/1/a.bin',
                                'https://api.media.atlassian.com/file/x/binary?token=t'])
        self.assertEqual(auths[:2], [self.client.auth] * 2)
        self.assertIsNone(auths[2])
        self.assertEqual(self.dest.read_bytes(), b'payload')
        self.assertEqual(self.dest.stat().st_mode & 0o777, 0o600)
        self.assertEqual(result, {'path': str(self.dest), 'bytes': 7, 'content_type': 'application/octet-stream'})

    def test_download_redirect_limits(self):
        self.opened(*[redirect('/wiki/next')] * 6)
        with self.assertRaisesRegex(JiraError, 'more than 5 redirects'):
            self.client.download('/content/1/child/attachment/a/download', str(self.dest))
        self.opened(redirect('http://example.atlassian.net/plain'))
        with self.assertRaisesRegex(JiraError, 'non-HTTPS'):
            self.client.download('/content/1/child/attachment/a/download', str(self.dest))
        self.opened(http_error(302))
        with self.assertRaisesRegex(JiraError, 'without a Location'):
            self.client.download('/content/1/child/attachment/a/download', str(self.dest))
        self.assertFalse(self.dest.exists())

    def test_download_refuses_to_overwrite_unless_asked(self):
        self.dest.write_bytes(b'old')
        req = self.opened(stream(b'new'))
        with self.assertRaisesRegex(JiraError, 'exists'):
            self.client.download('/content/1/child/attachment/a/download', str(self.dest))
        req.assert_not_called()
        self.assertEqual(self.dest.read_bytes(), b'old')
        self.client.download('/content/1/child/attachment/a/download', str(self.dest), overwrite=True)
        self.assertEqual(self.dest.read_bytes(), b'new')

    def test_failed_download_leaves_no_partial_file(self):
        broken = response(b'')
        broken.read.side_effect = OSError('reset')
        self.opened(broken)
        with self.assertRaisesRegex(JiraError, 'Network'):
            self.client.download('/content/1/child/attachment/a/download', str(self.dest))
        self.assertEqual(os.listdir(self.dir.name), [])
        self.opened(http_error(404, b'{"message":"gone"}'))
        with self.assertRaisesRegex(JiraError, 'HTTP 404'):
            self.client.download('/content/1/child/attachment/a/download', str(self.dest))
        self.assertEqual(os.listdir(self.dir.name), [])

    def test_download_retries_rate_limits(self):
        self.opened(http_error(429, headers={'Retry-After': '0'}), stream(b'ok'))
        with patch('jira_cli.client.time.sleep'):
            self.client.download('/content/1/child/attachment/a/download', str(self.dest))
        self.assertEqual(self.dest.read_bytes(), b'ok')

    def test_upload_preview_reports_size_and_media_type(self):
        source = Path(self.dir.name) / 'notes.txt'
        source.write_text('hello')
        recorder = Recorder()
        args = argparse.Namespace(apply=False)
        preview = upload(recorder, args, '/content/1/child/attachment', {'minorEdit': 'true'}, [str(source)])
        self.assertEqual(preview, {'dry_run': True, 'method': 'POST', 'path': '/wiki/rest/api/content/1/child/attachment',
                                   'fields': {'minorEdit': 'true'},
                                   'files': [{'name': 'notes.txt', 'bytes': 5, 'media_type': 'text/plain'}]})
        self.assertEqual(recorder.calls, [])
        recorder.upload = Mock(return_value={'results': [{'id': 'att1'}]})
        applied = upload(recorder, argparse.Namespace(apply=True), '/content/1/child/attachment', {}, [str(source)])
        self.assertEqual(applied['result'], {'results': [{'id': 'att1'}]})
        self.assertEqual(recorder.upload.call_args.args[2], [('file', 'notes.txt', 'text/plain', b'hello')])


SPACE = {'id': '98306', 'key': 'DOC', 'name': 'Docs', 'type': 'global', 'status': 'current', 'authorId': 'u1',
         'homepageId': '99000'}


class Spaces(Base):
    def setUp(self):
        super().setUp()
        self.client.replies[('GET', '/spaces?keys=DOC')] = {'results': [SPACE]}
        self.client.replies[('GET', '/spaces?keys=')] = {'results': []}
        self.client.replies[('GET', '/spaces/98306')] = SPACE

    def test_query_without_parameters_keeps_the_path(self):
        self.assertEqual(query('/spaces', {'type': None}), '/spaces')
        self.assertEqual(query('/spaces', {'keys': ['A', 'B']}), '/spaces?keys=A&keys=B')

    def test_list_passes_filters_to_v2(self):
        self.client.replies[('LIST', '/spaces')] = [SPACE]
        self.assertEqual(self.run_command(['confluence', 'spaces', 'list']), [SPACE])
        self.run_command(['confluence', 'spaces', 'list', '--keys', 'A,B', '--type', 'global', '--status', 'current',
                          '--limit', '5'])
        self.assertEqual(self.client.calls, [('LIST', 'confluence', '/spaces', 0),
                                             ('LIST', 'confluence', '/spaces?keys=A&keys=B&type=global&status=current', 5)])

    def test_resolver_maps_keys_to_ids(self):
        self.assertEqual(space_id(self.client, '98306'), '98306')
        self.assertEqual(self.client.calls, [])
        self.assertEqual(space_id(self.client, 'DOC'), '98306')
        self.assertEqual(self.client.calls, [('GET', 'confluence', '/spaces?keys=DOC', None)])
        with self.assertRaisesRegex(JiraError, "Space 'NOPE' not found"):
            self.client.replies[('GET', '/spaces?keys=NOPE')] = {'results': []}
            space_id(self.client, 'NOPE')

    def test_get_by_key_or_id(self):
        self.assertEqual(self.run_command(['confluence', 'spaces', 'get', 'DOC']), SPACE)
        self.assertEqual(self.run_command(['confluence', 'spaces', 'get', '98306']), SPACE)
        self.assertEqual([c[2] for c in self.client.calls], ['/spaces?keys=DOC', '/spaces/98306'])

    def test_create_previews_then_applies_over_v1(self):
        argv = ['confluence', 'spaces', 'create', '--key', 'DOC', '--name', 'Docs', '--description', 'About']
        body = {'key': 'DOC', 'name': 'Docs', 'description': {'plain': {'value': 'About', 'representation': 'plain'}}}
        self.assertEqual(self.run_command(argv), {'dry_run': True, 'method': 'POST', 'path': '/wiki/rest/api/space', 'body': body})
        self.assertEqual(self.client.calls, [])
        self.run_command(argv + ['--private', '--apply'])
        self.assertEqual(self.client.calls, [('POST', 'confluence-v1', '/space/_private', body)])

    def test_update_sends_only_given_fields(self):
        self.run_command(['confluence', 'spaces', 'update', 'DOC', '--name', 'New', '--homepage', '123', '--apply'])
        self.assertEqual(self.writes(), [('PUT', 'confluence-v1', '/space/DOC', {'name': 'New', 'homepage': {'id': '123'}})])
        preview = self.run_command(['confluence', 'spaces', 'update', '98306', '--description', 'x'])
        self.assertEqual(preview['path'], '/wiki/rest/api/space/DOC')
        with self.assertRaisesRegex(JiraError, 'Nothing to update'):
            self.run_command(['confluence', 'spaces', 'update', 'DOC'])

    def test_delete_needs_yes_and_can_wait_for_the_task(self):
        with self.assertRaisesRegex(JiraError, '--apply and --yes'):
            self.run_command(['confluence', 'spaces', 'delete', 'DOC', '--apply'])
        self.assertEqual(self.writes(), [])
        self.assertTrue(self.run_command(['confluence', 'spaces', 'delete', 'DOC'])['dry_run'])
        self.client.replies[('DELETE', '/space/DOC')] = {'id': 't1', 'links': {'status': '/rest/api/longtask/t1'}}
        self.client.replies[('GET', '/longtask/t1')] = tasks(RUNNING, DONE)
        with patch('jira_cli.confluence.time.sleep'):
            result = self.run_command(['confluence', 'spaces', 'delete', 'DOC', '--apply', '--yes', '--wait', '10'])
        self.assertEqual(result['task'], DONE)
        self.assertEqual(self.writes(), [('DELETE', 'confluence-v1', '/space/DOC', None)])

    def test_table_rows_show_space_columns(self):
        self.assertEqual(row_of(SPACE), {'id': '98306', 'key': 'DOC', 'name': 'Docs', 'type': 'global', 'status': 'current'})


PAGE = {'id': '5', 'status': 'current', 'title': 'Home', 'spaceId': '98306', 'parentId': '4', 'authorId': 'u1',
        'version': {'number': 3, 'message': ''}, 'body': {'storage': {'representation': 'storage', 'value': '<p>x</p>'}}}
VERSION = {'number': 3, 'message': 'fix', 'createdAt': '2026-10-01T00:00:00Z', 'authorId': 'u1', 'minorEdit': False}


class PagesRead(Base):
    def setUp(self):
        super().setUp()
        self.client.replies[('GET', '/spaces?keys=DOC')] = {'results': [SPACE]}
        self.client.replies[('GET', '/pages/5')] = PAGE
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)

    def test_get_with_body_format_and_version(self):
        self.assertEqual(self.run_command(['confluence', 'pages', 'get', '5']), PAGE)
        self.run_command(['confluence', 'pages', 'get', '5', '--body-format', 'view', '--version', '2'])
        self.assertEqual([c[2] for c in self.client.calls], ['/pages/5', '/pages/5?body-format=view&version=2'])

    def test_body_out_writes_only_the_body(self):
        out = Path(self.dir.name) / 'page.xml'
        result = self.run_command(['confluence', 'pages', 'get', '5', '--body-out', str(out)])
        self.assertEqual(self.client.calls[-1][2], '/pages/5?body-format=storage')
        self.assertEqual(out.read_text(encoding='utf-8'), '<p>x</p>')
        self.assertEqual(out.stat().st_mode & 0o777, 0o600)
        self.assertEqual(result['body'], {'representation': 'storage', 'written_to': str(out), 'bytes': 8})
        self.assertEqual(result['version'], {'number': 3, 'message': ''})
        with self.assertRaisesRegex(JiraError, 'exists'):
            self.run_command(['confluence', 'pages', 'get', '5', '--body-out', str(out)])
        self.run_command(['confluence', 'pages', 'get', '5', '--body-out', str(out), '--overwrite'])
        self.client.replies[('GET', '/pages/5')] = dict(PAGE, body={})
        with self.assertRaisesRegex(JiraError, 'no storage body'):
            self.run_command(['confluence', 'pages', 'get', '5', '--body-out', str(out), '--overwrite'])

    def test_list_in_a_space_or_across_spaces(self):
        self.run_command(['confluence', 'pages', 'list', '--space', 'DOC', '--title', 'Home', '--status', 'current,archived'])
        self.run_command(['confluence', 'pages', 'list', '--limit', '3'])
        lists = [c for c in self.client.calls if c[0] == 'LIST']
        self.assertEqual(lists, [('LIST', 'confluence', '/spaces/98306/pages?title=Home&status=current&status=archived', 0),
                                 ('LIST', 'confluence', '/pages', 3)])

    def test_tree_commands(self):
        self.run_command(['confluence', 'pages', 'children', '5'])
        self.run_command(['confluence', 'pages', 'descendants', '5', '--depth', '3'])
        self.run_command(['confluence', 'pages', 'ancestors', '5'])
        self.assertEqual([c[2] for c in self.client.calls],
                         ['/pages/5/direct-children', '/pages/5/descendants?depth=3', '/pages/5/ancestors'])
        for depth in ('0', '11'):
            with patch('sys.stderr', io.StringIO()), self.assertRaises(SystemExit):
                build_parser().parse_args(['confluence', 'pages', 'descendants', '5', '--depth', depth])

    def test_versions(self):
        self.client.replies[('GET', '/pages/5/versions/3')] = VERSION
        self.run_command(['confluence', 'pages', 'versions', '5', '--limit', '2'])
        self.assertEqual(self.run_command(['confluence', 'pages', 'version', '5', '3']), VERSION)
        self.assertEqual(self.client.calls, [('LIST', 'confluence', '/pages/5/versions', 2),
                                             ('GET', 'confluence', '/pages/5/versions/3', None)])

    def test_ids_are_path_segments(self):
        with self.assertRaises(JiraError):
            self.run_command(['confluence', 'pages', 'get', '..'])
        self.run_command(['confluence', 'pages', 'get', '5/../x'])
        self.assertEqual(self.client.calls[-1][2], '/pages/5%2F..%2Fx')

    def test_table_rows_for_pages_and_versions(self):
        self.assertEqual(row_of(PAGE), {'id': '5', 'title': 'Home', 'status': 'current', 'space': '98306',
                                        'version': 3, 'parent': '4'})
        self.assertEqual(row_of(dict(PAGE, parentId=None))['parent'], '')
        self.assertEqual(row_of(VERSION), {'number': 3, 'created': '2026-10-01T00:00:00Z', 'author': 'u1',
                                           'minor': False, 'message': 'fix'})
        self.assertEqual(row_of({'id': '7', 'type': 'folder', 'title': 'F', 'status': 'current'}),
                         {'id': '7', 'title': 'F', 'status': 'current', 'type': 'folder'})


class PagesWrite(Base):
    def setUp(self):
        super().setUp()
        self.client.replies[('GET', '/spaces?keys=DOC')] = {'results': [SPACE]}
        self.client.replies[('GET', '/pages/5')] = PAGE

    def test_create_previews_the_body_and_applies(self):
        argv = ['confluence', 'pages', 'create', '--space', 'DOC', '--title', 'New', '--parent', '4', '--body', 'a & b']
        body = {'spaceId': '98306', 'status': 'current', 'title': 'New', 'parentId': '4',
                'body': {'representation': 'storage', 'value': '<p>a &amp; b</p>'}}
        self.assertEqual(self.run_command(argv), {'dry_run': True, 'method': 'POST', 'path': '/wiki/api/v2/pages', 'body': body})
        self.assertEqual(self.writes(), [])
        self.run_command(argv + ['--draft', '--apply'])
        self.assertEqual(self.writes(), [('POST', 'confluence', '/pages', dict(body, status='draft'))])
        with patch('sys.stderr', io.StringIO()), self.assertRaises(SystemExit):
            build_parser().parse_args(['confluence', 'pages', 'create', '--space', 'DOC', '--title', 'x'])

    def test_update_increments_the_version_and_keeps_what_is_not_given(self):
        preview = self.run_command(['confluence', 'pages', 'update', '5', '--message', 'tidy'])
        self.assertEqual(self.client.calls[0], ('GET', 'confluence', '/pages/5?body-format=storage', None))
        self.assertEqual(preview['body'], {'id': '5', 'status': 'current', 'title': 'Home',
                                           'body': {'representation': 'storage', 'value': '<p>x</p>'},
                                           'version': {'number': 4, 'message': 'tidy'}})
        self.run_command(['confluence', 'pages', 'update', '5', '--title', 'Start', '--body', 'new', '--apply'])
        self.assertEqual(self.writes(), [('PUT', 'confluence', '/pages/5', {
            'id': '5', 'status': 'current', 'title': 'Start', 'body': {'representation': 'storage', 'value': '<p>new</p>'},
            'version': {'number': 4, 'message': ''}})])

    def test_update_needs_a_change(self):
        with self.assertRaisesRegex(JiraError, 'Nothing to update'):
            self.run_command(['confluence', 'pages', 'update', '5'])

    def conflict(self, current_after, message='Conflict'):
        """A PUT that fails with 409, then a page re-read at version `current_after`."""
        self.client.replies[('PUT', '/pages/5')] = Mock(side_effect=JiraError(f'HTTP 409: {message}', 409, True))
        states = [PAGE, dict(PAGE, version={'number': current_after})]
        self.client.replies[('GET', '/pages/5')] = lambda path, data: states.pop(0) if len(states) > 1 else states[0]

    def test_version_conflict_reports_the_current_version_and_is_not_retried(self):
        self.conflict(5)
        with self.assertRaises(JiraError) as ctx:
            self.run_command(['confluence', 'pages', 'update', '5', '--body', 'x', '--apply'])
        self.assertRegex(str(ctx.exception), r'Version conflict: page 5 is now at version 5; this edit was based on version 3')
        self.assertEqual((ctx.exception.status, ctx.exception.uncertain), (409, False))
        self.assertEqual(len([c for c in self.client.calls if c[0] == 'PUT']), 1)
        self.conflict(3, 'Version must be incremented when updating a page. Current Version: [3]. Provided version: [2]')
        with self.assertRaisesRegex(JiraError, 'Version conflict'):
            self.run_command(['confluence', 'pages', 'update', '5', '--body', 'x', '--apply'])

    def test_approval_required_is_distinguished_from_a_conflict(self):
        self.conflict(3)
        with self.assertRaisesRegex(JiraError, 'requires approval'):
            self.run_command(['confluence', 'pages', 'update', '5', '--body', 'x', '--apply'])
        self.conflict(3)
        with self.assertRaisesRegex(JiraError, 'requires approval'):
            self.run_command(['confluence', 'pages', 'rename', '5', 'Other', '--apply'])

    def test_other_errors_pass_through(self):
        self.client.replies[('PUT', '/pages/5')] = Mock(side_effect=JiraError('HTTP 400: bad', 400))
        with self.assertRaisesRegex(JiraError, 'HTTP 400: bad'):
            self.run_command(['confluence', 'pages', 'update', '5', '--body', 'x', '--apply'])

    def test_rename_keeps_the_status(self):
        self.client.replies[('GET', '/pages/5')] = dict(PAGE, status='draft')
        self.run_command(['confluence', 'pages', 'rename', '5', 'Other', '--apply'])
        self.assertEqual(self.writes(), [('PUT', 'confluence', '/pages/5/title', {'status': 'draft', 'title': 'Other'})])

    def test_delete_trash_and_purge_need_yes(self):
        for extra in ([], ['--purge']):
            with self.assertRaisesRegex(JiraError, '--apply and --yes'):
                self.run_command(['confluence', 'pages', 'delete', '5', '--apply'] + extra)
        self.assertEqual(self.writes(), [])
        self.run_command(['confluence', 'pages', 'delete', '5', '--apply', '--yes'])
        self.run_command(['confluence', 'pages', 'delete', '5', '--purge', '--apply', '--yes'])
        self.assertEqual(self.writes(), [('DELETE', 'confluence', '/pages/5', None),
                                         ('DELETE', 'confluence', '/pages/5?purge=true', None)])


class MoveCopy(Base):
    def setUp(self):
        super().setUp()
        self.client.replies[('GET', '/pages/9')] = dict(PAGE, id='9', parentId='4')
        self.client.replies[('GET', '/pages/1')] = dict(PAGE, id='1', parentId=None)
        self.client.replies[('GET', '/spaces/98306')] = SPACE

    def test_append_moves_under_the_target(self):
        preview = self.run_command(['confluence', 'pages', 'move', '5', '--position', 'append', '--target', '9'])
        self.assertEqual(preview, {'dry_run': True, 'method': 'PUT', 'path': '/wiki/rest/api/content/5/move/append/9', 'body': None})
        self.run_command(['confluence', 'pages', 'move', '5', '--position', 'before', '--target', '9', '--apply'])
        self.assertEqual(self.writes(), [('PUT', 'confluence-v1', '/content/5/move/before/9', None)])

    def test_before_or_after_a_top_level_page_warns_and_needs_yes(self):
        preview = self.run_command(['confluence', 'pages', 'move', '5', '--position', 'after', '--target', '1'])
        self.assertIn('top level of the space', preview['warning'])
        with self.assertRaisesRegex(JiraError, 'top level.*--yes'):
            self.run_command(['confluence', 'pages', 'move', '5', '--position', 'after', '--target', '1', '--apply'])
        self.assertEqual(self.writes(), [])
        result = self.run_command(['confluence', 'pages', 'move', '5', '--position', 'after', '--target', '1', '--apply', '--yes'])
        self.assertIn('warning', result)
        self.assertEqual(self.writes(), [('PUT', 'confluence-v1', '/content/5/move/after/1', None)])

    def test_copy_destinations_and_included_parts(self):
        self.run_command(['confluence', 'pages', 'copy', '5', '--destination-space', '98306', '--title', 'Copy',
                          '--include', 'attachments,labels', '--apply'])
        self.run_command(['confluence', 'pages', 'copy', '5', '--destination-parent', '9', '--apply'])
        self.run_command(['confluence', 'pages', 'copy', '5', '--replace', '7', '--apply'])
        self.assertEqual(self.writes(), [
            ('POST', 'confluence-v1', '/content/5/copy', {
                'destination': {'type': 'space', 'value': 'DOC'}, 'pageTitle': 'Copy', 'copyAttachments': True,
                'copyLabels': True, 'copyPermissions': False, 'copyProperties': False, 'copyCustomContents': False}),
            ('POST', 'confluence-v1', '/content/5/copy', {'destination': {'type': 'parent_page', 'value': '9'}}),
            ('POST', 'confluence-v1', '/content/5/copy', {'destination': {'type': 'existing_page', 'value': '7'}})])

    def test_copy_needs_one_destination_and_known_parts(self):
        with patch('sys.stderr', io.StringIO()), self.assertRaises(SystemExit):
            build_parser().parse_args(['confluence', 'pages', 'copy', '5'])
        with self.assertRaisesRegex(JiraError, "Unknown --include part 'comments'"):
            self.run_command(['confluence', 'pages', 'copy', '5', '--destination-parent', '9', '--include', 'comments'])

    def test_copy_tree_is_a_long_task(self):
        argv = ['confluence', 'pages', 'copy-tree', '5', '--destination-parent', '9', '--title-prefix', 'Copy - ',
                '--include', 'attachments']
        body = {'destinationPageId': '9', 'copyDescendants': True, 'titleOptions': {'prefix': 'Copy - '},
                'copyAttachments': True, 'copyLabels': False, 'copyPermissions': False, 'copyProperties': False,
                'copyCustomContents': False}
        self.assertEqual(self.run_command(argv)['body'], body)
        self.client.replies[('POST', '/content/5/pagehierarchy/copy')] = {'id': 't1', 'links': {'status': '/rest/api/longtask/t1'}}
        self.client.replies[('GET', '/longtask/t1')] = tasks(RUNNING, DONE)
        with patch('jira_cli.confluence.time.sleep'):
            result = self.run_command(argv + ['--apply', '--wait', '60'])
        self.assertEqual(result['task'], DONE)
        self.assertEqual(self.writes(), [('POST', 'confluence-v1', '/content/5/pagehierarchy/copy', body)])
        self.client.replies[('GET', '/longtask/t1')] = tasks(FAILED)
        with self.assertRaisesRegex(JiraError, 'failed: Permission denied'):
            self.run_command(argv + ['--apply', '--wait', '60'])

    def test_copy_tree_renames_and_copies_only_listed_parts(self):
        argv = ['confluence', 'pages', 'copy-tree', '5', '--destination-parent', '9',
                '--title-search', 'Draft', '--title-replace', 'Final']
        body = self.run_command(argv)['body']
        self.assertEqual(body['titleOptions'], {'search': 'Draft', 'replace': 'Final'})
        self.assertFalse(any(v for k, v in body.items() if k.startswith('copy') and k != 'copyDescendants'))
        self.assertEqual(len([k for k in body if k.startswith('copy')]), 6)
        self.assertNotIn('titleOptions', self.run_command(argv[:6])['body'])
        with self.assertRaisesRegex(JiraError, '--title-search and --title-replace go together'):
            self.run_command(argv[:8])

    def test_a_task_response_without_an_id_is_an_error(self):
        self.client.replies[('POST', '/content/5/pagehierarchy/copy')] = {}
        with self.assertRaisesRegex(JiraError, 'no long task'):
            self.run_command(['confluence', 'pages', 'copy-tree', '5', '--destination-parent', '9', '--apply',
                              '--wait', '5'])


class ArchiveRestore(Base):
    def test_archive_sends_numeric_ids_and_waits_for_the_task(self):
        argv = ['confluence', 'pages', 'archive', '5', '6']
        preview = self.run_command(argv)
        self.assertEqual(preview['path'], '/wiki/rest/api/content/archive')
        self.assertEqual(preview['body'], {'pages': [{'id': 5}, {'id': 6}]})
        self.assertIn('Experimental', preview['note'])
        self.client.replies[('POST', '/content/archive')] = {'id': 't1'}
        self.client.replies[('GET', '/longtask/t1')] = tasks(RUNNING, DONE)
        with patch('jira_cli.confluence.time.sleep'):
            result = self.run_command(argv + ['--apply', '--wait', '30'])
        self.assertEqual(result['task'], DONE)
        self.assertEqual(self.writes(), [('POST', 'confluence-v1', '/content/archive', {'pages': [{'id': 5}, {'id': 6}]})])

    def test_archive_checks_ids_before_sending(self):
        for ids, message in ((['5', 'x'], "Page id 'x' is not numeric"), (['5', '5'], 'Page 5 is listed twice'),
                             ([str(n) for n in range(1, 302)], 'at most 300 pages')):
            with self.subTest(ids=ids[:2]), self.assertRaisesRegex(JiraError, message):
                self.run_command(['confluence', 'pages', 'archive', *ids])
        self.assertEqual(self.client.calls, [])

    def test_restore_puts_a_trashed_page_back_to_current(self):
        self.client.replies[('GET', '/pages/5')] = dict(PAGE, status='trashed')
        preview = self.run_command(['confluence', 'pages', 'restore', '5'])
        body = {'id': '5', 'status': 'current', 'title': 'Home', 'version': {'number': 4}}
        self.assertEqual((preview['method'], preview['path'], preview['body']), ('PUT', '/wiki/api/v2/pages/5', body))
        self.run_command(['confluence', 'pages', 'restore', '5', '--apply'])
        self.assertEqual(self.writes(), [('PUT', 'confluence', '/pages/5', body)])

    def test_restore_refuses_current_and_archived_pages(self):
        self.client.replies[('GET', '/pages/5')] = PAGE
        with self.assertRaisesRegex(JiraError, 'Page 5 is current; only trashed or deleted pages can be restored'):
            self.run_command(['confluence', 'pages', 'restore', '5'])
        self.client.replies[('GET', '/pages/5')] = dict(PAGE, status='archived')
        with self.assertRaisesRegex(JiraError, 'documents no restore for archived pages'):
            self.run_command(['confluence', 'pages', 'restore', '5', '--apply'])
        self.assertEqual(self.writes(), [])


POST = {'id': '7', 'status': 'current', 'title': 'News', 'spaceId': '98306', 'authorId': 'u1',
        'version': {'number': 2, 'message': ''}, 'body': {'storage': {'representation': 'storage', 'value': '<p>n</p>'}}}


class BlogPosts(Base):
    def setUp(self):
        super().setUp()
        self.client.replies[('GET', '/spaces?keys=DOC')] = {'results': [SPACE]}
        self.client.replies[('GET', '/blogposts/7')] = POST

    def test_reads_share_the_pages_contract(self):
        self.assertEqual(self.run_command(['confluence', 'blogposts', 'get', '7', '--body-format', 'view']), POST)
        self.run_command(['confluence', 'blogposts', 'list', '--space', 'DOC', '--title', 'News', '--status', 'current,trashed'])
        self.run_command(['confluence', 'blogposts', 'list', '--limit', '2'])
        self.run_command(['confluence', 'blogposts', 'versions', '7'])
        self.run_command(['confluence', 'blogposts', 'version', '7', '1'])
        self.assertEqual(self.client.calls, [
            ('GET', 'confluence', '/blogposts/7?body-format=view', None),
            ('GET', 'confluence', '/spaces?keys=DOC', None),
            ('LIST', 'confluence', '/spaces/98306/blogposts?title=News&status=current&status=trashed', 0),
            ('LIST', 'confluence', '/blogposts', 2),
            ('LIST', 'confluence', '/blogposts/7/versions', 0),
            ('GET', 'confluence', '/blogposts/7/versions/1', None)])
        self.assertEqual(row_of(POST), {'id': '7', 'title': 'News', 'status': 'current', 'space': '98306', 'version': 2})

    def test_body_out_names_the_blog_post(self):
        self.client.replies[('GET', '/blogposts/7')] = dict(POST, body={})
        with tempfile.TemporaryDirectory() as tmp, self.assertRaisesRegex(JiraError, 'no storage body'):
            self.run_command(['confluence', 'blogposts', 'get', '7', '--body-out', str(Path(tmp) / 'p.xml')])

    def test_create_update_and_delete(self):
        self.run_command(['confluence', 'blogposts', 'create', '--space', 'DOC', '--title', 'Hi', '--body', 'x', '--draft',
                          '--apply'])
        self.run_command(['confluence', 'blogposts', 'update', '7', '--title', 'Hello', '--message', 'm', '--apply'])
        self.run_command(['confluence', 'blogposts', 'delete', '7', '--purge', '--apply', '--yes'])
        self.assertEqual(self.writes(), [
            ('POST', 'confluence', '/blogposts', {'spaceId': '98306', 'status': 'draft', 'title': 'Hi',
                                                  'body': {'representation': 'storage', 'value': '<p>x</p>'}}),
            ('PUT', 'confluence', '/blogposts/7', {'id': '7', 'status': 'current', 'title': 'Hello',
                                                   'body': {'representation': 'storage', 'value': '<p>n</p>'},
                                                   'version': {'number': 3, 'message': 'm'}}),
            ('DELETE', 'confluence', '/blogposts/7?purge=true', None)])
        with patch('sys.stderr', io.StringIO()), self.assertRaises(SystemExit):
            build_parser().parse_args(['confluence', 'blogposts', 'create', '--space', 'DOC', '--title', 'x', '--parent', '4',
                                       '--body', 'x'])
        with self.assertRaisesRegex(JiraError, '--yes'):
            self.run_command(['confluence', 'blogposts', 'delete', '7', '--apply'])

    def test_conflict_and_restore_name_the_blog_post(self):
        self.client.replies[('PUT', '/blogposts/7')] = Mock(side_effect=JiraError('HTTP 409: Conflict', 409, True))
        states = [POST, dict(POST, version={'number': 4})]
        self.client.replies[('GET', '/blogposts/7')] = lambda path, data: states.pop(0) if len(states) > 1 else states[0]
        with self.assertRaisesRegex(JiraError, 'Version conflict: blog post 7 is now at version 4'):
            self.run_command(['confluence', 'blogposts', 'update', '7', '--body', 'y', '--apply'])
        self.client.replies[('GET', '/blogposts/7')] = POST
        with self.assertRaisesRegex(JiraError, 'Blog post 7 is current; only trashed or deleted'):
            self.run_command(['confluence', 'blogposts', 'restore', '7'])
        self.client.replies[('GET', '/blogposts/7')] = dict(POST, status='trashed')
        del self.client.replies[('PUT', '/blogposts/7')]
        self.run_command(['confluence', 'blogposts', 'restore', '7', '--apply'])
        self.assertEqual(self.writes()[-1], ('PUT', 'confluence', '/blogposts/7',
                                             {'id': '7', 'status': 'current', 'title': 'News', 'version': {'number': 3}}))


HIT = {'entityType': 'content', 'title': '@@@hl@@@Home@@@endhl@@@', 'lastModified': '2026-10-20T19:59:52.000Z',
       'content': {'id': '5', 'type': 'page', 'title': 'Home', 'status': 'current'},
       'resultGlobalContainer': {'title': 'Docs', 'displayUrl': '/spaces/DOC'}, 'excerpt': 'x', 'url': '/x'}
USER_HIT = {'entityType': 'user', 'title': 'Ada', 'lastModified': '', 'excerpt': '',
            'user': {'accountId': 'u1', 'accountType': 'atlassian', 'displayName': 'Ada', 'type': 'known'}}


class Search(Base):
    def test_cql_search_is_cursor_paginated_over_v1(self):
        self.run_command(['confluence', 'search', 'type = page AND space = DOC'])
        self.run_command(['confluence', 'search', 'type = page', '--limit', '0', '--excerpt', 'none',
                          '--include-archived-spaces'])
        self.assertEqual(self.client.calls, [
            ('LIST', 'confluence-v1', '/search?cql=type+%3D+page+AND+space+%3D+DOC', 100),
            ('LIST', 'confluence-v1', '/search?cql=type+%3D+page&excerpt=none&includeArchivedSpaces=true', 0)])

    def test_user_fields_are_pointed_to_users_search(self):
        for cql in ('user = "u1"', 'type = page AND user.accountid = u1', 'user.fullname ~ Ada', 'USER.userkey in (a)'):
            with self.subTest(cql=cql), self.assertRaisesRegex(JiraError, 'confluence users search'):
                self.run_command(['confluence', 'search', cql])
        for cql in ('title ~ "user = guide"', "creator = currentUser()", 'label = user'):
            with self.subTest(cql=cql):
                self.run_command(['confluence', 'search', cql])
        self.assertEqual(len(self.client.calls), 3)

    def test_users_search_pages_by_start_and_limit(self):
        pages = {0: {'results': [USER_HIT, USER_HIT], 'start': 0, 'limit': 2, 'size': 2, 'totalSize': 3},
                 2: {'results': [USER_HIT], 'start': 2, 'limit': 2, 'size': 1, 'totalSize': 3}}
        self.client.replies[('GET', '/search/user')] = lambda path, data: pages[int(path.split('start=')[1].split('&')[0])]
        with patch('jira_cli.confluence.USER_PAGE', 2):
            result = self.run_command(['confluence', 'users', 'search', 'user.fullname ~ Ada', '--limit', '0'])
        self.assertEqual(len(result), 3)
        self.assertEqual([c[2] for c in self.client.calls],
                         ['/search/user?cql=user.fullname+~+Ada&start=0&limit=2',
                          '/search/user?cql=user.fullname+~+Ada&start=2&limit=2'])
        self.client.calls.clear()
        self.assertEqual(len(self.run_command(['confluence', 'users', 'search', 'type = user', '--limit', '1'])), 1)
        self.assertEqual([c[2] for c in self.client.calls], ['/search/user?cql=type+%3D+user&start=0&limit=1'])

    def test_users_search_stops_on_an_empty_or_stuck_page(self):
        self.client.replies[('GET', '/search/user')] = {'results': [], 'start': 0, 'size': 0, 'totalSize': 9}
        self.assertEqual(self.run_command(['confluence', 'users', 'search', 'type = user', '--limit', '0']), [])
        self.client.replies[('GET', '/search/user')] = {'results': 'x'}
        with self.assertRaisesRegex(JiraError, 'Unexpected pagination response'):
            self.run_command(['confluence', 'users', 'search', 'type = user'])

    def test_search_rows(self):
        self.assertEqual(row_of(HIT), {'id': '5', 'type': 'page', 'title': 'Home', 'space': 'Docs',
                                       'modified': '2026-10-20T19:59:52.000Z'})
        self.assertEqual(row_of(USER_HIT), {'id': 'u1', 'type': 'user', 'title': 'Ada', 'space': '', 'modified': ''})
        space_hit = {'entityType': 'space', 'title': 'Docs', 'lastModified': 't', 'space': {'id': 98306, 'key': 'DOC'}}
        self.assertEqual(row_of(space_hit), {'id': 'DOC', 'type': 'space', 'title': 'Docs', 'space': 'DOC', 'modified': 't'})


FOOTER = {'id': '11', 'status': 'current', 'title': 'Re: Home', 'pageId': '5',
          'version': {'number': 1, 'authorId': 'u1', 'createdAt': '2026-10-22T09:00:00Z'},
          'body': {'storage': {'representation': 'storage', 'value': '<p>Looks <b>good</b></p>'}},
          'resolutionStatus': 'open'}
INLINE = dict(FOOTER, id='12', properties={'inlineMarkerRef': 'm-1', 'inlineOriginalSelection': 'alpha'})


def missing(kind):
    """A request side effect: the 404 Confluence returns for a comment id of the other kind."""
    return Mock(side_effect=JiraError(f'HTTP 404: {kind} comment not found', 404))


class Comments(Base):
    def setUp(self):
        super().setUp()
        self.client.replies[('GET', '/footer-comments/11')] = FOOTER
        self.client.replies[('GET', '/inline-comments/11')] = missing('inline')
        self.client.replies[('GET', '/footer-comments/12')] = missing('footer')
        self.client.replies[('GET', '/inline-comments/12')] = INLINE
        self.client.replies[('GET', '/pages/5?body-format=view')] = dict(PAGE, body={'view': {
            'value': '<p>alpha beta <span class="x">alpha</span> &amp; gamma</p>'}})

    def test_list_both_kinds_or_one_with_resolution(self):
        self.run_command(['confluence', 'comments', 'list', '5'])
        self.run_command(['confluence', 'comments', 'list', '--blogpost', '7', '--kind', 'inline', '--resolution',
                          'open,reopened', '--limit', '3'])
        self.assertEqual(self.client.calls, [
            ('LIST', 'confluence', '/pages/5/footer-comments?body-format=storage', 0),
            ('LIST', 'confluence', '/pages/5/inline-comments?body-format=storage', 0),
            ('LIST', 'confluence', '/blogposts/7/inline-comments?body-format=storage&resolution-status=open'
                                   '&resolution-status=reopened', 3)])
        for argv, message in ((['5', '--resolution', 'open'], '--resolution applies to inline comments'),
                              (['5', '--blogpost', '7'], 'a page id or --blogpost'), ([], 'a page id or --blogpost')):
            with self.subTest(argv=argv), self.assertRaisesRegex(JiraError, message):
                self.run_command(['confluence', 'comments', 'list', *argv])

    def test_get_and_replies_find_the_comment_kind(self):
        self.assertEqual(self.run_command(['confluence', 'comments', 'get', '12']), INLINE)
        self.run_command(['confluence', 'comments', 'replies', '11'])
        self.assertEqual([c[2] for c in self.client.calls], [
            '/footer-comments/12?body-format=storage', '/inline-comments/12?body-format=storage',
            '/footer-comments/11', '/footer-comments/11/children?body-format=storage'])
        self.client.replies[('GET', '/footer-comments/13')] = missing('footer')
        self.client.replies[('GET', '/inline-comments/13')] = missing('inline')
        with self.assertRaisesRegex(JiraError, 'Comment 13 not found as a footer or inline comment'):
            self.run_command(['confluence', 'comments', 'get', '13'])
        self.client.replies[('GET', '/footer-comments/14')] = Mock(side_effect=JiraError('HTTP 403: no', 403))
        with self.assertRaisesRegex(JiraError, '403'):
            self.run_command(['confluence', 'comments', 'get', '14'])

    def test_add_footer_reply_and_blog_post_comments(self):
        self.run_command(['confluence', 'comments', 'add', '5', '--body', 'ok', '--apply'])
        self.run_command(['confluence', 'comments', 'add', '--blogpost', '7', '--body', 'ok', '--apply'])
        self.run_command(['confluence', 'comments', 'add', '--reply-to', '12', '--body', 'agreed', '--apply'])
        body = {'representation': 'storage', 'value': '<p>ok</p>'}
        self.assertEqual(self.writes(), [
            ('POST', 'confluence', '/footer-comments', {'pageId': '5', 'body': body}),
            ('POST', 'confluence', '/footer-comments', {'blogPostId': '7', 'body': body}),
            ('POST', 'confluence', '/inline-comments', {'parentCommentId': '12',
                                                        'body': {'representation': 'storage', 'value': '<p>agreed</p>'}})])
        with self.assertRaisesRegex(JiraError, 'one of a page id, --blogpost or --reply-to'):
            self.run_command(['confluence', 'comments', 'add', '5', '--reply-to', '12', '--body', 'x'])
        with self.assertRaisesRegex(JiraError, 'need --inline'):
            self.run_command(['confluence', 'comments', 'add', '5', '--selection', 'alpha', '--body', 'x'])
        with self.assertRaisesRegex(JiraError, '--inline needs --selection'):
            self.run_command(['confluence', 'comments', 'add', '5', '--inline', '--body', 'x'])
        with self.assertRaisesRegex(JiraError, 'A reply takes the kind of its parent'):
            self.run_command(['confluence', 'comments', 'add', '--reply-to', '12', '--inline', '--selection', 'a',
                              '--body', 'x'])

    def test_inline_add_counts_the_selection_in_the_rendered_page(self):
        preview = self.run_command(['confluence', 'comments', 'add', '5', '--inline', '--selection', 'alpha',
                                    '--match-index', '1', '--body', 'why?'])
        self.assertEqual(preview['body'], {'pageId': '5', 'body': {'representation': 'storage', 'value': '<p>why?</p>'},
                                           'inlineCommentProperties': {'textSelection': 'alpha',
                                                                       'textSelectionMatchCount': 2,
                                                                       'textSelectionMatchIndex': 1}})
        self.assertEqual(preview['path'], '/wiki/api/v2/inline-comments')
        counted = self.run_command(['confluence', 'comments', 'add', '5', '--inline', '--selection', 'alpha & gamma',
                                    '--body', 'x'])  # tags dropped, entities decoded
        self.assertEqual(counted['body']['inlineCommentProperties']['textSelectionMatchCount'], 1)
        for argv, message in ((['--selection', 'delta'], "'delta' does not occur in page 5"),
                              (['--selection', 'alpha', '--match-index', '2'], 'match index 2 is out of range: 2 matches'),
                              (['--selection', 'alpha', '--match-count', '1', '--match-index', '1'], 'out of range: 1 match')):
            with self.subTest(argv=argv), self.assertRaisesRegex(JiraError, message):
                self.run_command(['confluence', 'comments', 'add', '5', '--inline', '--body', 'x', *argv])
        self.run_command(['confluence', 'comments', 'add', '5', '--inline', '--selection', 'zeta', '--match-count', '3',
                          '--match-index', '2', '--body', 'x', '--apply'])
        self.assertEqual(self.writes()[-1][3]['inlineCommentProperties'],
                         {'textSelection': 'zeta', 'textSelectionMatchCount': 3, 'textSelectionMatchIndex': 2})

    def test_edit_resolve_reopen_and_delete(self):
        self.run_command(['confluence', 'comments', 'edit', '11', '--body', 'better', '--message', 'm', '--apply'])
        self.run_command(['confluence', 'comments', 'resolve', '12', '--apply'])
        self.run_command(['confluence', 'comments', 'reopen', '12', '--apply'])
        self.run_command(['confluence', 'comments', 'delete', '12', '--apply', '--yes'])
        self.assertEqual(self.writes(), [
            ('PUT', 'confluence', '/footer-comments/11', {'version': {'number': 2, 'message': 'm'},
                                                          'body': {'representation': 'storage', 'value': '<p>better</p>'}}),
            ('PUT', 'confluence', '/inline-comments/12', {'version': {'number': 2}, 'resolved': True}),
            ('PUT', 'confluence', '/inline-comments/12', {'version': {'number': 2}, 'resolved': False}),
            ('DELETE', 'confluence', '/inline-comments/12', None)])
        with self.assertRaisesRegex(JiraError, 'Comment 11 is a footer comment; only inline comments can be resolved'):
            self.run_command(['confluence', 'comments', 'resolve', '11'])

    def test_edit_conflict_names_the_comment(self):
        self.client.replies[('PUT', '/footer-comments/11')] = Mock(side_effect=JiraError('HTTP 409: Conflict', 409, True))
        states = [FOOTER, dict(FOOTER, version={'number': 3})]
        self.client.replies[('GET', '/footer-comments/11')] = lambda path, data: states.pop(0) if len(states) > 1 else states[0]
        with self.assertRaisesRegex(JiraError, 'Version conflict: footer comment 11 is now at version 3'):
            self.run_command(['confluence', 'comments', 'edit', '11', '--body', 'x', '--apply'])

    def test_comment_rows(self):
        self.assertEqual(row_of(INLINE), {'id': '12', 'kind': 'inline', 'resolution': 'open', 'author': 'u1',
                                          'created': '2026-10-22T09:00:00Z', 'text': 'Looks good'})
        self.assertEqual(row_of(dict(FOOTER, body={}))['text'], '')
        self.assertEqual(row_of(FOOTER)['kind'], 'footer')
        self.assertEqual(row_of(FOOTER)['resolution'], '')
        reply = {k: v for k, v in FOOTER.items() if k not in ('pageId', 'resolutionStatus')}
        self.assertEqual(row_of(dict(reply, id='13', parentCommentId='12'))['kind'], 'reply')


ATTACH = {'id': 'att21', 'status': 'current', 'title': 'notes.txt', 'pageId': '5', 'mediaType': 'text/plain',
          'fileSize': 5, 'comment': 'first', 'version': {'number': 2, 'createdAt': '2026-10-22T09:00:00Z'},
          'downloadLink': '/download/attachments/5/notes.txt?version=2&api=v2'}


class Attachments(Base):
    def setUp(self):
        super().setUp()
        self.client.replies[('GET', '/attachments/att21')] = ATTACH
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.file = Path(self.dir.name) / 'notes.txt'
        self.file.write_text('hello')

    def test_list_reads_the_page_or_blog_post_attachments(self):
        self.run_command(['confluence', 'attachments', 'list', '5', '--media-type', 'text/plain',
                          '--filename', 'notes.txt', '--limit', '3'])
        self.run_command(['confluence', 'attachments', 'list', '--blogpost', '7'])
        self.assertEqual(self.client.calls, [
            ('LIST', 'confluence', '/pages/5/attachments?mediaType=text%2Fplain&filename=notes.txt', 3),
            ('LIST', 'confluence', '/blogposts/7/attachments', 0)])
        with self.assertRaisesRegex(JiraError, 'Give a page id or --blogpost ID'):
            self.run_command(['confluence', 'attachments', 'list'])

    def test_get_reads_v2(self):
        self.assertEqual(self.run_command(['confluence', 'attachments', 'get', 'att21']), ATTACH)
        self.assertEqual(self.client.calls, [('GET', 'confluence', '/attachments/att21', None)])

    def test_download_resolves_the_container_and_streams_over_v1(self):
        out = str(Path(self.dir.name) / 'copy.txt')
        result = self.run_command(['confluence', 'attachments', 'download', 'att21', '--out', out, '--version', '1'])
        self.assertEqual(result, {'path': out, 'bytes': 5, 'content_type': 'text/plain'})
        self.assertEqual(self.client.calls[-1], ('DOWNLOAD', 'confluence-v1',
                                                 '/content/5/child/attachment/att21/download?version=1', (out, False)))
        self.client.replies[('GET', '/attachments/att22')] = dict(ATTACH, id='att22', pageId=None, blogPostId='7')
        self.run_command(['confluence', 'attachments', 'download', 'att22', '--out', out, '--overwrite'])
        self.assertEqual(self.client.calls[-1][2:], ('/content/7/child/attachment/att22/download', (out, True)))
        self.client.replies[('GET', '/attachments/att23')] = {'id': 'att23', 'title': 'x'}
        with self.assertRaisesRegex(JiraError, 'Attachment att23 names no page, blog post or custom content'):
            self.run_command(['confluence', 'attachments', 'download', 'att23', '--out', out])

    def test_download_needs_out(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            build_parser().parse_args(['confluence', 'attachments', 'download', 'att21'])

    def test_upload_previews_name_size_and_type_but_not_bytes(self):
        preview = self.run_command(['confluence', 'attachments', 'upload', '5', str(self.file), '--comment', 'v\u00e9'])
        self.assertEqual(preview, {'dry_run': True, 'method': 'POST',
                                   'path': '/wiki/rest/api/content/5/child/attachment',
                                   'fields': {'minorEdit': 'false', 'comment': 'v\u00e9'},
                                   'files': [{'name': 'notes.txt', 'bytes': 5, 'media_type': 'text/plain'}]})
        self.assertEqual(self.client.calls, [])
        self.assertNotIn('hello', json.dumps(preview))

    def test_upload_apply_sends_the_file_and_replace_uses_put(self):
        self.run_command(['confluence', 'attachments', 'upload', '--blogpost', '7', str(self.file), '--minor',
                          '--replace', '--apply'])
        self.assertEqual(self.client.calls, [('UPLOAD', 'confluence-v1', '/content/7/child/attachment',
                                              ('PUT', {'minorEdit': 'true'}, [('file', 'notes.txt', 'text/plain', b'hello')]))])

    def test_upload_refuses_a_missing_file_before_any_request(self):
        with self.assertRaisesRegex(JiraError, 'is not a readable file'):
            self.run_command(['confluence', 'attachments', 'upload', '5', str(self.file) + '.missing', '--apply'])
        self.assertEqual(self.client.calls, [])

    def test_update_data_posts_new_bytes_to_the_attachment(self):
        preview = self.run_command(['confluence', 'attachments', 'update-data', 'att21', str(self.file),
                                    '--comment', 'v3'])
        self.assertEqual(preview['path'], '/wiki/rest/api/content/5/child/attachment/att21/data')
        self.assertEqual((preview['method'], preview['fields']), ('POST', {'minorEdit': 'false', 'comment': 'v3'}))
        self.run_command(['confluence', 'attachments', 'update-data', 'att21', str(self.file), '--apply'])
        self.assertEqual(self.client.calls[-1][:3], ('UPLOAD', 'confluence-v1', '/content/5/child/attachment/att21/data'))

    def test_delete_needs_yes_and_purge_is_a_query(self):
        with self.assertRaisesRegex(JiraError, 'Deletion requires both --apply and --yes'):
            self.run_command(['confluence', 'attachments', 'delete', 'att21', '--apply'])
        self.run_command(['confluence', 'attachments', 'delete', 'att21', '--purge', '--apply', '--yes'])
        self.assertEqual(self.client.calls, [('DELETE', 'confluence', '/attachments/att21?purge=true', None)])

    def test_attachment_rows(self):
        self.assertEqual(row_of(ATTACH), {'id': 'att21', 'title': 'notes.txt', 'media_type': 'text/plain', 'bytes': 5,
                                          'version': 2, 'comment': 'first'})


LABEL = {'prefix': 'global', 'name': 'jcli-a', 'id': '41'}


class Labels(Base):
    def setUp(self):
        super().setUp()
        self.client.replies[('GET', '/pages/5')] = {'id': '5', 'status': 'current'}

    def test_list_reads_page_blog_post_or_attachment_labels(self):
        self.run_command(['confluence', 'labels', 'list', '5'])
        self.run_command(['confluence', 'labels', 'list', '--blogpost', '7', '--prefix', 'global', '--limit', '2'])
        self.run_command(['confluence', 'labels', 'list', '--attachment', 'att9'])
        self.assertEqual(self.client.calls, [('LIST', 'confluence', '/pages/5/labels', 0),
                                             ('LIST', 'confluence', '/blogposts/7/labels?prefix=global', 2),
                                             ('LIST', 'confluence', '/attachments/att9/labels', 0)])
        for argv in ([], ['5', '--blogpost', '7']):
            with self.assertRaisesRegex(JiraError, 'Give exactly one of a page id, --blogpost or --attachment'):
                self.run_command(['confluence', 'labels', 'list', *argv])

    def test_content_by_label_resolves_the_name_over_v1(self):
        self.client.replies[('GET', '/label?name=')] = {'label': LABEL, 'associatedContents': {}}
        self.client.replies[('GET', '/spaces?keys=DOC')] = {'results': [SPACE]}
        self.run_command(['confluence', 'labels', 'pages', 'jcli-a', '--space', 'DOC', '--limit', '5'])
        self.run_command(['confluence', 'labels', 'attachments', 'a b/c'])
        self.assertEqual(self.client.calls, [
            ('GET', 'confluence-v1', '/label?name=jcli-a', None), ('GET', 'confluence', '/spaces?keys=DOC', None),
            ('LIST', 'confluence', '/labels/41/pages?space-id=98306', 5),
            ('GET', 'confluence-v1', '/label?name=a+b%2Fc', None), ('LIST', 'confluence', '/labels/41/attachments', 0)])

    def test_content_by_unknown_label_says_so(self):
        self.client.request = Mock(side_effect=JiraError('HTTP 404: {"message": "...NotFoundException: Label not found"}', 404))
        with self.assertRaisesRegex(JiraError, "^No label named 'nope'"):
            self.run_command(['confluence', 'labels', 'pages', 'nope'])

    def test_add_sends_global_labels_without_touching_others(self):
        self.run_command(['confluence', 'labels', 'add', '5', 'a,b,a', '--apply'])
        self.assertEqual(self.client.calls, [('POST', 'confluence-v1', '/content/5/label',
                                              [{'prefix': 'global', 'name': 'a'}, {'prefix': 'global', 'name': 'b'}])])
        preview = self.run_command(['confluence', 'labels', 'add', '--attachment', 'att9', 'c'])
        self.assertEqual(preview['path'], '/wiki/rest/api/content/att9/label')

    def test_add_refuses_bad_labels_before_sending(self):
        with self.assertRaisesRegex(JiraError, "Label 'a b' contains whitespace"):
            self.run_command(['confluence', 'labels', 'add', '5', 'a b', '--apply'])
        with self.assertRaisesRegex(JiraError, 'Give at least one label'):
            self.run_command(['confluence', 'labels', 'add', '5', ',', '--apply'])
        self.assertEqual(self.client.calls, [])

    def test_remove_uses_the_query_form_so_a_slash_survives(self):
        with self.assertRaisesRegex(JiraError, 'Deletion requires both --apply and --yes'):
            self.run_command(['confluence', 'labels', 'remove', '5', 'x/y', '--apply'])
        self.client.calls.clear()
        self.run_command(['confluence', 'labels', 'remove', '5', 'x/y', '--apply', '--yes'])
        self.assertEqual(self.client.calls, [('GET', 'confluence', '/pages/5', None),
                                             ('DELETE', 'confluence-v1', '/content/5/label?name=x%2Fy', None)])

    def test_remove_refuses_archived_content_clearly(self):
        self.client.replies[('GET', '/blogposts/7')] = {'id': '7', 'status': 'archived'}
        with self.assertRaisesRegex(JiraError, 'Blog post 7 is archived; Confluence does not remove labels from archived'):
            self.run_command(['confluence', 'labels', 'remove', '--blogpost', '7', 'old', '--apply', '--yes'])
        self.assertEqual(self.writes(), [])

    def test_label_rows(self):
        self.assertEqual(row_of(LABEL), {'id': '41', 'prefix': 'global', 'name': 'jcli-a'})


PROPERTY = {'id': 'p1', 'key': 'color', 'value': {'a': 1}, 'version': {'number': 2, 'createdAt': '2026-10-22T09:00:00Z'}}


class Properties(Base):
    def setUp(self):
        super().setUp()
        self.client.replies[('LIST', '/pages/5/properties?key=color')] = [PROPERTY]
        self.client.replies[('LIST', '/pages/5/properties?key=new')] = []

    def test_list_on_pages_by_default_and_spaces_by_key(self):
        self.client.replies[('GET', '/spaces?keys=DOC')] = {'results': [SPACE]}
        self.run_command(['confluence', 'properties', 'list', '5'])
        self.run_command(['confluence', 'properties', 'list', 'DOC', '--on', 'space', '--key', 'color', '--limit', '4'])
        self.run_command(['confluence', 'properties', 'list', '9', '--on', 'custom-content'])
        self.assertEqual(self.client.calls, [('LIST', 'confluence', '/pages/5/properties', 0),
                                             ('GET', 'confluence', '/spaces?keys=DOC', None),
                                             ('LIST', 'confluence', '/spaces/98306/properties?key=color', 4),
                                             ('LIST', 'confluence', '/custom-content/9/properties', 0)])

    def test_get_finds_the_property_by_key(self):
        self.assertEqual(self.run_command(['confluence', 'properties', 'get', '5', 'color']), PROPERTY)
        with self.assertRaisesRegex(JiraError, "No property 'new' on page 5"):
            self.run_command(['confluence', 'properties', 'get', '5', 'new'])

    def test_set_creates_a_missing_key(self):
        preview = self.run_command(['confluence', 'properties', 'set', '5', 'new', '--value', '"blue"'])
        self.assertEqual(preview, {'dry_run': True, 'method': 'POST', 'path': '/wiki/api/v2/pages/5/properties',
                                   'body': {'key': 'new', 'value': 'blue'}})
        self.run_command(['confluence', 'properties', 'set', '7', 'new', '--on', 'blogpost', '--value', '1', '--apply'])
        self.assertEqual(self.client.calls[-1], ('POST', 'confluence', '/blogposts/7/properties', {'key': 'new', 'value': 1}))

    def test_set_updates_an_existing_key_with_the_next_version(self):
        source = Path(tempfile.mkdtemp()) / 'v.json'
        self.addCleanup(source.unlink)
        source.write_text('[1, 2]')
        self.run_command(['confluence', 'properties', 'set', '5', 'color', '--value-file', str(source),
                          '--message', 'why', '--apply'])
        self.assertEqual(self.client.calls[-1], ('PUT', 'confluence', '/pages/5/properties/p1',
                                                 {'key': 'color', 'value': [1, 2], 'version': {'number': 3, 'message': 'why'}}))

    def test_set_refuses_a_value_that_is_not_json(self):
        with self.assertRaisesRegex(JiraError, 'The property value is not JSON'):
            self.run_command(['confluence', 'properties', 'set', '5', 'color', '--value', 'blue', '--apply'])
        self.assertEqual(self.client.calls, [])
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            build_parser().parse_args(['confluence', 'properties', 'set', '5', 'color'])

    def test_set_reports_a_version_conflict(self):
        self.client.replies[('PUT', '/pages/5/properties/p1')] = Mock(side_effect=JiraError('HTTP 409: conflict', 409))
        self.client.replies[('GET', '/pages/5/properties/p1')] = dict(PROPERTY, version={'number': 3})
        with self.assertRaisesRegex(JiraError, 'Version conflict: property color on page 5 is now at version 3'):
            self.run_command(['confluence', 'properties', 'set', '5', 'color', '--value', '{}', '--apply'])

    def test_delete_needs_yes(self):
        with self.assertRaisesRegex(JiraError, 'Deletion requires both --apply and --yes'):
            self.run_command(['confluence', 'properties', 'delete', '5', 'color', '--apply'])
        self.run_command(['confluence', 'properties', 'delete', '5', 'color', '--apply', '--yes'])
        self.assertEqual(self.client.calls[-1], ('DELETE', 'confluence', '/pages/5/properties/p1', None))

    def test_property_rows(self):
        self.assertEqual(row_of(PROPERTY), {'id': 'p1', 'key': 'color', 'version': 2, 'value': '{"a": 1}'})


GRANT = {'operation': 'read', 'principal': {'principalType': 'user', 'principalId': 'acc1'},
         'createdAt': '2026-10-22T09:00:00Z', 'createdBy': 'acc0'}
ASSIGNMENT = {'id': '327705', 'principal': {'type': 'group', 'id': 'g1'}, 'operation': {'key': 'create', 'targetType': 'page'}}


class Permissions(Base):
    def setUp(self):
        super().setUp()
        self.client.replies[('GET', '/pages/5/restriction-state')] = {'state': 'VIEW_RESTRICTED'}
        self.client.replies[('LIST', '/pages/5/permissions')] = [GRANT]

    def test_get_combines_state_and_direct_permissions(self):
        self.assertEqual(self.run_command(['confluence', 'permissions', 'get', '5']),
                         {'state': 'VIEW_RESTRICTED', 'permissions': [GRANT]})

    def test_list_filters_by_operation_and_principal(self):
        self.run_command(['confluence', 'permissions', 'list', '9', '--on', 'folder', '--operation', 'update',
                          '--group', 'g1', '--limit', '3'])
        self.assertEqual(self.client.calls, [('LIST', 'confluence',
                                              '/folders/9/permissions?operation=update&principal-type=group&principal-id=g1', 3)])
        with self.assertRaisesRegex(JiraError, 'Give at most one --user or --group'):
            self.run_command(['confluence', 'permissions', 'list', '5', '--user', 'a', '--user', 'b'])

    def test_state_reads_or_sets_the_restriction_state(self):
        self.assertEqual(self.run_command(['confluence', 'permissions', 'state', '5']), {'state': 'VIEW_RESTRICTED'})
        preview = self.run_command(['confluence', 'permissions', 'state', '7', 'EDIT_RESTRICTED', '--on', 'blogpost'])
        self.assertEqual(preview, {'dry_run': True, 'method': 'PUT', 'path': '/wiki/api/v2/blogposts/7/restriction-state',
                                   'body': {'state': 'EDIT_RESTRICTED'}})

    def test_add_and_set_send_principals_per_operation(self):
        self.run_command(['confluence', 'permissions', 'add', '5', '--operation', 'update', '--user', 'acc1',
                          '--group', 'g1', '--apply'])
        body = {'permissions': [{'operation': 'update', 'principals': [
            {'principalType': 'user', 'principalId': 'acc1'}, {'principalType': 'group', 'principalId': 'g1'}]}]}
        self.assertEqual(self.client.calls[-1], ('POST', 'confluence', '/pages/5/permissions', body))
        self.run_command(['confluence', 'permissions', 'set', '5', '--operation', 'read', '--user', 'acc1', '--apply'])
        self.assertEqual(self.client.calls[-1][:3], ('PUT', 'confluence', '/pages/5/permissions'))
        with self.assertRaisesRegex(JiraError, 'Give at least one --user or --group'):
            self.run_command(['confluence', 'permissions', 'add', '5', '--operation', 'read'])

    def test_remove_one_principal_or_all(self):
        self.run_command(['confluence', 'permissions', 'remove', '5', '--user', 'acc1', '--operation', 'read',
                          '--apply', '--yes'])
        self.run_command(['confluence', 'permissions', 'remove', '5', '--all', '--apply', '--yes'])
        self.assertEqual([c[2] for c in self.client.calls], [
            '/pages/5/permissions?operation=read&principal-type=user&principal-id=acc1', '/pages/5/permissions'])
        with self.assertRaisesRegex(JiraError, 'Deletion requires both --apply and --yes'):
            self.run_command(['confluence', 'permissions', 'remove', '5', '--user', 'acc1', '--apply'])
        for argv in (['--all', '--user', 'a'], [], ['--operation', 'read', '--all']):
            with self.assertRaisesRegex(JiraError, 'Give one --user or --group, or --all'):
                self.run_command(['confluence', 'permissions', 'remove', '5', *argv])

    def test_self_lockout_is_opt_in_and_needs_yes(self):
        with self.assertRaisesRegex(JiraError, '--allow-self-lockout can remove your own access; add --yes'):
            self.run_command(['confluence', 'permissions', 'state', '5', 'VIEW_RESTRICTED', '--allow-self-lockout',
                              '--apply'])
        self.assertEqual(self.writes(), [])
        self.run_command(['confluence', 'permissions', 'set', '5', '--operation', 'read', '--group', 'g1',
                          '--allow-self-lockout', '--apply', '--yes'])
        self.assertEqual(self.client.calls[-1][2], '/pages/5/permissions?allow-self-lockout=true')

    def test_permission_rows(self):
        self.assertEqual(row_of(GRANT), {'operation': 'read', 'principal_type': 'user', 'principal_id': 'acc1',
                                         'created': '2026-10-22T09:00:00Z'})
        self.assertEqual(row_of(ASSIGNMENT), {'id': '327705', 'principal_type': 'group', 'principal_id': 'g1',
                                              'operation': 'create', 'target': 'page'})


class SpacePermissions(Base):
    def setUp(self):
        super().setUp()
        self.client.replies[('GET', '/spaces?keys=DOC')] = {'results': [SPACE]}

    def test_list_and_available_read_v2(self):
        self.run_command(['confluence', 'space-permissions', 'list', 'DOC'])
        self.run_command(['confluence', 'space-permissions', 'available'])
        self.assertEqual(self.client.calls, [('GET', 'confluence', '/spaces?keys=DOC', None),
                                             ('LIST', 'confluence', '/spaces/98306/permissions', 0),
                                             ('LIST', 'confluence', '/space-permissions', 0)])

    def test_add_posts_a_v1_subject_and_operation(self):
        self.run_command(['confluence', 'space-permissions', 'add', 'DOC', '--group', 'g1', '--operation', 'create',
                          '--target', 'blogpost', '--apply'])
        self.assertEqual(self.client.calls[-1], ('POST', 'confluence-v1', '/space/DOC/permission',
                                                 {'subject': {'type': 'group', 'identifier': 'g1'},
                                                  'operation': {'key': 'create', 'target': 'blogpost'}}))

    def test_add_refuses_an_undocumented_pair(self):
        with self.assertRaisesRegex(JiraError, "Operation 'export' does not apply to target 'page'; it takes: space"):
            self.run_command(['confluence', 'space-permissions', 'add', 'DOC', '--user', 'a', '--operation', 'export',
                              '--target', 'page'])
        with self.assertRaisesRegex(JiraError, 'Give exactly one --user or --group'):
            self.run_command(['confluence', 'space-permissions', 'add', 'DOC', '--operation', 'read', '--target', 'space'])

    def test_remove_deletes_by_id_over_v1_by_key(self):
        self.client.replies[('GET', '/spaces/98306')] = SPACE
        self.run_command(['confluence', 'space-permissions', 'remove', '98306', '2154', '--apply', '--yes'])
        self.assertEqual(self.client.calls[-1], ('DELETE', 'confluence-v1', '/space/DOC/permission/2154', None))


class Containers(Base):
    """Folders, whiteboards, databases and smart links share one v2 contract."""

    TYPES = (('folders', 'folders', 'folder'), ('whiteboards', 'whiteboards', 'whiteboard'),
             ('databases', 'databases', 'database'), ('smart-links', 'embeds', 'embed'))

    def setUp(self):
        super().setUp()
        self.client.replies[('GET', '/spaces?keys=DOC')] = {'results': [SPACE]}
        self.client.replies[('GET', '/spaces/98306')] = SPACE

    def test_get_and_tree_reads_use_the_v2_group(self):
        for group, root, _ in self.TYPES:
            self.client.calls.clear()
            self.run_command(['confluence', group, 'get', '7'])
            self.run_command(['confluence', group, 'children', '7', '--limit', '3'])
            self.run_command(['confluence', group, 'ancestors', '7'])
            self.run_command(['confluence', group, 'descendants', '7', '--depth', '4'])
            self.assertEqual(self.client.calls, [('GET', 'confluence', f'/{root}/7', None),
                                                 ('LIST', 'confluence', f'/{root}/7/direct-children', 3),
                                                 ('LIST', 'confluence', f'/{root}/7/ancestors', 0),
                                                 ('LIST', 'confluence', f'/{root}/7/descendants?depth=4', 0)])

    def test_list_searches_the_space_by_type_over_cql(self):
        for group, _, kind in self.TYPES:
            self.client.calls.clear()
            self.run_command(['confluence', group, 'list', '--space', '98306', '--limit', '5'])
            self.assertEqual(self.client.calls[-1], (
                'LIST', 'confluence-v1', query('/search', {'cql': f'type={kind} and space="DOC"'}), 5))

    def test_list_needs_a_space(self):
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            self.run_command(['confluence', 'folders', 'list'])

    def test_create_posts_space_title_and_parent(self):
        self.run_command(['confluence', 'folders', 'create', '--space', 'DOC', '--title', 'Plans', '--parent', '9',
                          '--apply'])
        self.run_command(['confluence', 'whiteboards', 'create', '--space', '98306', '--title', 'Board', '--apply'])
        self.assertEqual(self.writes(), [
            ('POST', 'confluence', '/folders', {'spaceId': '98306', 'title': 'Plans', 'parentId': '9'}),
            ('POST', 'confluence', '/whiteboards', {'spaceId': '98306', 'title': 'Board'})])

    def test_smart_link_create_needs_a_web_url(self):
        out = self.run_command(['confluence', 'smart-links', 'create', '--space', '98306', '--title', 'Site',
                                '--embed-url', 'https://example.com/a'])
        self.assertEqual(out['body'], {'spaceId': '98306', 'title': 'Site', 'embedUrl': 'https://example.com/a'})
        self.assertEqual(out['path'], '/wiki/api/v2/embeds')
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            self.run_command(['confluence', 'smart-links', 'create', '--space', '98306', '--title', 'Site'])
        for url in ('example.com', 'javascript:alert(1)', 'ftp://example.com/x'):
            with self.assertRaisesRegex(JiraError, 'is not an http or https URL'):
                self.run_command(['confluence', 'smart-links', 'create', '--space', '98306', '--title', 'S', '--embed-url', url])
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            self.run_command(['confluence', 'folders', 'create', '--space', '98306', '--title', 'F', '--embed-url', 'https://x'])

    def test_delete_trashes_over_v2_and_purges_over_v1(self):
        self.run_command(['confluence', 'databases', 'delete', '7', '--apply', '--yes'])
        self.run_command(['confluence', 'databases', 'delete', '7', '--purge', '--apply', '--yes'])
        self.assertEqual(self.writes(), [('DELETE', 'confluence', '/databases/7', None),
                                         ('DELETE', 'confluence-v1', '/content/7?status=trashed', None)])
        with self.assertRaisesRegex(JiraError, 'Deletion requires both --apply and --yes'):
            self.run_command(['confluence', 'folders', 'delete', '7', '--apply'])

    def test_container_rows(self):
        folder = {'id': '7', 'type': 'folder', 'status': 'current', 'title': 'Plans', 'parentId': '9',
                  'parentType': 'page', 'spaceId': '98306', 'version': {'number': 1}}
        self.assertEqual(row_of(folder), {'id': '7', 'title': 'Plans', 'status': 'current', 'type': 'folder'})


TASK = {'id': '1', 'localId': '16', 'spaceId': '98306', 'pageId': '5', 'blogPostId': None, 'status': 'incomplete',
        'body': {'storage': {'value': '<span>Ship &amp; tell</span>'}}, 'createdBy': 'u1', 'assignedTo': 'u2',
        'completedBy': None, 'createdAt': '2026-10-20T19:59:49.426Z', 'dueAt': '2026-11-01T00:00:00.000Z',
        'completedAt': None, 'updatedAt': None}


class Tasks(Base):
    def setUp(self):
        super().setUp()
        self.client.replies[('GET', '/spaces?keys=DOC')] = {'results': [SPACE]}

    def test_list_filters_map_to_v2_parameters(self):
        self.run_command(['confluence', 'tasks', 'list', '--space', 'DOC', '--page', '5', '--assignee', 'u2',
                          '--status', 'complete', '--limit', '9'])
        self.run_command(['confluence', 'tasks', 'list', '--blogpost', '8'])
        self.assertEqual(self.client.calls[1:], [
            ('LIST', 'confluence', query('/tasks', {'body-format': 'storage', 'space-id': '98306', 'page-id': '5',
                                                    'assigned-to': 'u2', 'status': 'complete'}), 9),
            ('LIST', 'confluence', '/tasks?body-format=storage&blogpost-id=8', 0)])

    def test_get_reads_one_task(self):
        self.run_command(['confluence', 'tasks', 'get', '1'])
        self.assertEqual(self.client.calls, [('GET', 'confluence', '/tasks/1?body-format=storage', None)])

    def test_complete_and_reopen_put_the_status(self):
        preview = self.run_command(['confluence', 'tasks', 'complete', '1'])
        self.assertEqual((preview['method'], preview['body']), ('PUT', {'status': 'complete'}))
        self.run_command(['confluence', 'tasks', 'complete', '1', '--apply'])
        self.run_command(['confluence', 'tasks', 'reopen', '1', '--apply'])
        self.assertEqual(self.writes(), [('PUT', 'confluence', '/tasks/1', {'status': 'complete'}),
                                         ('PUT', 'confluence', '/tasks/1', {'status': 'incomplete'})])

    def test_status_choices_are_enforced(self):
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            self.run_command(['confluence', 'tasks', 'list', '--status', 'done'])

    def test_task_row(self):
        self.assertEqual(row_of(TASK), {'id': '1', 'status': 'incomplete', 'on': 'page 5', 'assignee': 'u2',
                                        'due': '2026-11-01T00:00:00.000Z', 'text': 'Ship & tell'})
        post = {**TASK, 'pageId': None, 'blogPostId': '8', 'body': None, 'assignedTo': None, 'dueAt': None}
        self.assertEqual(row_of(post), {'id': '1', 'status': 'incomplete', 'on': 'blogpost 8', 'assignee': '',
                                        'due': '', 'text': ''})


class Users(Base):
    def test_get_reads_v1_user_by_account_id(self):
        self.run_command(['confluence', 'users', 'get', '712020:abc'])
        self.assertEqual(self.client.calls, [('GET', 'confluence-v1', '/user?accountId=712020%3Aabc', None)])

    def test_bulk_posts_account_ids_as_a_read_in_batches(self):
        ids = [f'a{n}' for n in range(205)]
        self.client.replies[('POST', '/users-bulk')] = lambda path, data: {'results': [
            {'accountId': a} for a in data['accountIds']]}
        out = self.run_command(['confluence', 'users', 'bulk', ','.join(ids + ['a0'])])
        self.assertEqual([len(c[3]['accountIds']) for c in self.client.calls], [100, 100, 5])
        self.assertEqual({c[:3] for c in self.client.calls}, {('POST', 'confluence', '/users-bulk')})
        self.assertEqual([u['accountId'] for u in out], ids)

    def test_bulk_needs_an_account_id(self):
        with self.assertRaisesRegex(JiraError, 'Give at least one account id'):
            self.run_command(['confluence', 'users', 'bulk', ' , '])

    def test_bulk_refuses_an_unexpected_reply(self):
        self.client.replies[('POST', '/users-bulk')] = {'oops': 1}
        with self.assertRaisesRegex(JiraError, 'Unexpected users-bulk response'):
            self.run_command(['confluence', 'users', 'bulk', 'a1'])

    def test_search_still_routes_to_user_search(self):
        self.client.replies[('GET', '/search/user')] = {'results': [], 'totalSize': 0}
        self.run_command(['confluence', 'users', 'search', 'user.fullname~"Ana"'])
        self.assertTrue(self.client.calls[0][2].startswith('/search/user?cql='))


class Groups(Base):
    def test_list_and_members_page_v1(self):
        self.run_command(['confluence', 'groups', 'list', '--limit', '3'])
        self.run_command(['confluence', 'groups', 'members', 'g/1'])
        self.assertEqual(self.client.calls, [('LIST', 'confluence-v1', '/group', 3),
                                             ('LIST', 'confluence-v1', '/group/g%2F1/membersByGroupId', 0)])

    def test_add_and_remove_member_by_group_id(self):
        self.run_command(['confluence', 'groups', 'add-member', 'g1', '--account-id', 'acc1', '--apply'])
        self.run_command(['confluence', 'groups', 'remove-member', 'g1', '--account-id', 'acc1', '--apply', '--yes'])
        self.assertEqual(self.writes(), [
            ('POST', 'confluence-v1', '/group/userByGroupId?groupId=g1', {'accountId': 'acc1'}),
            ('DELETE', 'confluence-v1', '/group/userByGroupId?groupId=g1&accountId=acc1', None)])
        with self.assertRaisesRegex(JiraError, 'Deletion requires both --apply and --yes'):
            self.run_command(['confluence', 'groups', 'remove-member', 'g1', '--account-id', 'acc1', '--apply'])
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            self.run_command(['confluence', 'groups', 'add-member', 'g1'])


TEMPLATE = {'templateId': '77', 'name': 'Plan', 'templateType': 'page', 'description': 'Weekly',
            'body': {'storage': {'value': '<p>Hi <at:var at:name="who" /></p>', 'representation': 'storage'}},
            'space': {'id': 98306, 'key': 'DOC'}, 'labels': [{'prefix': 'global', 'name': 'plan', 'id': '9'}]}


class Templates(Base):
    def setUp(self):
        super().setUp()
        self.client.replies[('GET', '/spaces?keys=DOC')] = {'results': [SPACE]}
        self.client.replies[('GET', '/spaces/98306')] = SPACE
        self.client.replies[('GET', '/template/77')] = TEMPLATE

    def test_list_reads_page_or_blueprint_templates(self):
        self.run_command(['confluence', 'templates', 'list'])
        self.run_command(['confluence', 'templates', 'list', '--space', '98306', '--blueprint', '--limit', '4'])
        self.assertEqual([c for c in self.client.calls if c[0] == 'LIST'], [
            ('LIST', 'confluence-v1', '/template/page', 0),
            ('LIST', 'confluence-v1', '/template/blueprint?spaceKey=DOC', 4)])

    def test_get_reads_one_template(self):
        self.assertEqual(self.run_command(['confluence', 'templates', 'get', '77']), TEMPLATE)

    def test_create_posts_a_storage_template(self):
        self.run_command(['confluence', 'templates', 'create', '--name', 'Plan', '--space', 'DOC', '--description',
                          'Weekly', '--body', 'Hello', '--apply'])
        self.run_command(['confluence', 'templates', 'create', '--name', 'Global', '--body', 'x', '--apply'])
        self.assertEqual(self.writes(), [
            ('POST', 'confluence-v1', '/template', {'name': 'Plan', 'templateType': 'page', 'description': 'Weekly',
                                                    'body': {'storage': {'representation': 'storage', 'value': '<p>Hello</p>'}},
                                                    'space': {'key': 'DOC'}}),
            ('POST', 'confluence-v1', '/template', {'name': 'Global', 'templateType': 'page',
                                                    'body': {'storage': {'representation': 'storage', 'value': '<p>x</p>'}}})])

    def test_template_bodies_must_be_storage(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, 'b.wiki'); path.write_text('h1. Title', encoding='utf-8')
            with self.assertRaisesRegex(JiraError, 'Templates take a storage body'):
                self.run_command(['confluence', 'templates', 'create', '--name', 'W', '--body-file', str(path),
                                  '--body-format', 'wiki'])

    def test_update_sends_the_whole_template_with_changes(self):
        self.run_command(['confluence', 'templates', 'update', '77', '--name', 'Plan 2', '--apply'])
        self.assertEqual(self.writes(), [('PUT', 'confluence-v1', '/template', {
            'templateId': '77', 'name': 'Plan 2', 'templateType': 'page', 'description': 'Weekly',
            'body': {'storage': {'representation': 'storage', 'value': '<p>Hi <at:var at:name="who" /></p>'}},
            'space': {'key': 'DOC'}, 'labels': [{'prefix': 'global', 'name': 'plan'}]})])

    def test_update_needs_a_change_and_refuses_blueprints(self):
        with self.assertRaisesRegex(JiraError, 'Nothing to update; give --name, --description, --body or --body-file'):
            self.run_command(['confluence', 'templates', 'update', '77'])
        self.client.replies[('GET', '/template/78')] = {**TEMPLATE, 'templateId': '78', 'templateType': 'blueprint'}
        with self.assertRaisesRegex(JiraError, 'Template 78 is a blueprint; Confluence does not update blueprints'):
            self.run_command(['confluence', 'templates', 'update', '78', '--name', 'x'])

    def test_template_row(self):
        self.assertEqual(row_of(TEMPLATE), {'id': '77', 'name': 'Plan', 'type': 'page', 'space': 'DOC',
                                            'description': 'Weekly'})
        self.assertEqual(row_of({'templateId': 'b1', 'name': 'HR', 'templateType': 'blueprint'}),
                         {'id': 'b1', 'name': 'HR', 'type': 'blueprint', 'space': '', 'description': ''})

    def test_delete_needs_yes(self):
        self.run_command(['confluence', 'templates', 'delete', '77', '--apply', '--yes'])
        self.assertEqual(self.writes(), [('DELETE', 'confluence-v1', '/template/77', None)])

    def test_page_create_from_a_template(self):
        out = self.run_command(['confluence', 'pages', 'create', '--space', 'DOC', '--title', 'Week 1', '--template', '77'])
        self.assertEqual(out['body']['body'], {'representation': 'storage',
                                               'value': '<p>Hi <at:var at:name="who" /></p>'})
        for extra in ([], ['--template', '77', '--body', 'x']):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                self.run_command(['confluence', 'pages', 'create', '--space', 'DOC', '--title', 'T', *extra])
        self.client.replies[('GET', '/template/79')] = {**TEMPLATE, 'body': {}}
        with self.assertRaisesRegex(JiraError, 'Template 79 has no storage body'):
            self.run_command(['confluence', 'pages', 'create', '--space', 'DOC', '--title', 'T', '--template', '79'])


class Watches(Base):
    def setUp(self):
        super().setUp()
        self.client.replies[('GET', '/spaces/98306')] = SPACE

    def test_watch_status_reads_each_kind(self):
        self.run_command(['confluence', 'watching', 'content', '5'])
        self.run_command(['confluence', 'watching', 'space', '98306'])
        self.run_command(['confluence', 'watching', 'label', 'a/b', '--account-id', 'acc1'])
        self.assertEqual([c[2] for c in self.client.calls if c[2] != '/spaces/98306'], [
            '/user/watch/content/5', '/user/watch/space/DOC', '/user/watch/label/a%2Fb?accountId=acc1'])

    def test_watch_posts_and_unwatch_deletes(self):
        self.run_command(['confluence', 'watch', 'content', '5', '--apply'])
        self.run_command(['confluence', 'unwatch', 'space', 'DOC', '--apply', '--yes'])
        self.assertEqual(self.writes(), [('POST', 'confluence-v1', '/user/watch/content/5', None),
                                         ('DELETE', 'confluence-v1', '/user/watch/space/DOC', None)])
        with self.assertRaisesRegex(JiraError, 'Deletion requires both --apply and --yes'):
            self.run_command(['confluence', 'unwatch', 'label', 'x', '--apply'])


class ContentStates(Base):
    def test_get_and_available(self):
        self.run_command(['confluence', 'states', 'get', '5'])
        self.run_command(['confluence', 'states', 'get', '5', '--draft'])
        self.run_command(['confluence', 'states', 'available', '5'])
        self.assertEqual([c[2] for c in self.client.calls], ['/content/5/state?status=current',
                                                            '/content/5/state?status=draft', '/content/5/state/available'])

    def test_set_by_id_or_by_name_and_color(self):
        self.run_command(['confluence', 'states', 'set', '5', '--id', '1', '--apply'])
        self.run_command(['confluence', 'states', 'set', '5', '--name', 'Ready', '--color', '#57D9A3', '--apply'])
        self.assertEqual(self.writes(), [
            ('PUT', 'confluence-v1', '/content/5/state?status=current', {'id': 1}),
            ('PUT', 'confluence-v1', '/content/5/state?status=current', {'name': 'Ready', 'color': '#57D9A3'})])

    def test_set_validates_the_state(self):
        for argv, message in ((['--name', 'Ready'], 'Give --id, or --name with --color'),
                              (['--id', '1', '--name', 'x', '--color', '#000000'], 'Give --id, or --name with --color'),
                              (['--name', 'R', '--color', 'red'], "Color 'red' is not a #rrggbb hex color")):
            with self.assertRaisesRegex(JiraError, message):
                self.run_command(['confluence', 'states', 'set', '5', *argv])

    def test_clear_deletes_with_yes(self):
        self.run_command(['confluence', 'states', 'clear', '5', '--apply', '--yes'])
        self.assertEqual(self.writes(), [('DELETE', 'confluence-v1', '/content/5/state?status=current', None)])



V2_ERROR = b'{"errors":[{"status":404,"code":"NOT_FOUND","title":"Cannot find a page with id [9]","detail":null}]}'
V1_ERROR = (b'{"statusCode":404,"data":{"authorized":true,"valid":false,"errors":[{"message":{"key":"Can\'t find Content '
            b'Template","args":[]}}],"successful":false},"message":"com.atlassian.confluence.api.service.exceptions.api.'
            b'NotFoundException: Cannot get template with id: 9"}')


class ErrorMessages(unittest.TestCase):
    def setUp(self):
        self.client = Client('https://example.atlassian.net', 'me@example.com', 'test-secret')

    def failure(self, error, method='GET', api='confluence'):
        """The JiraError raised when the request answers `error`."""
        with patch.object(self.client.opener, 'open', side_effect=error), patch('jira_cli.client.time.sleep'):
            with self.assertRaises(JiraError) as ctx:
                self.client.request(method, '/x', {} if method != 'GET' else None, api=api)
        return ctx.exception

    def test_v2_errors_are_normalised(self):
        exc = self.failure(http_error(404, V2_ERROR))
        self.assertEqual((str(exc), exc.status, exc.uncertain), ('HTTP 404: NOT_FOUND: Cannot find a page with id [9]', 404, False))
        body = b'{"errors":[{"status":400,"code":"INVALID_REQUEST_PARAMETER","title":"Bad title","detail":"too long"},' \
               b'{"status":400,"code":"INVALID_REQUEST_PARAMETER","title":"Bad parent","detail":null}]}'
        self.assertEqual(str(self.failure(http_error(400, body))),
                         'HTTP 400: INVALID_REQUEST_PARAMETER: Bad title (too long); INVALID_REQUEST_PARAMETER: Bad parent')

    def test_v1_errors_are_normalised_without_the_exception_class(self):
        exc = self.failure(http_error(404, V1_ERROR), api='confluence-v1')
        self.assertEqual(str(exc), "HTTP 404: Cannot get template with id: 9; Can't find Content Template")
        body = (b'{"statusCode":400,"data":{"authorized":true,"valid":true,"errors":[],"successful":true},"message":'
                b'"com.atlassian.confluence.api.service.exceptions.api.BadRequestException: Expecting a value for operator"}')
        self.assertEqual(str(self.failure(http_error(400, body), api='confluence-v1')), 'HTTP 400: Expecting a value for operator')
        body = b'{"statusCode":400,"message":"Bad","data":{"errors":[{"message":{"translation":"Title is taken","key":"k"}}]}}'
        self.assertEqual(str(self.failure(http_error(400, body), api='confluence-v1')), 'HTTP 400: Bad; Title is taken')

    def test_jira_errors_are_normalised(self):
        body = b'{"errorMessages":["Issue does not exist."],"errors":{"summary":"Summary is required."}}'
        self.assertEqual(str(self.failure(http_error(400, body), api='jira')),
                         'HTTP 400: Issue does not exist.; summary: Summary is required.')

    def test_unknown_bodies_pass_through(self):
        for body, text in [(b'<html>Bad gateway</html>', '<html>Bad gateway</html>'), (b'[1]', '[1]'),
                           (b'{"other":1}', '{"other":1}'), (b'{"errors":["x", 3]}', '{"errors":["x", 3]}'), (b'', '')]:
            self.assertEqual(str(self.failure(http_error(400, body))), f'HTTP 400: {text}')

    def test_secrets_are_redacted_after_decoding(self):
        body = b'{"errors":[{"status":400,"code":"BAD","title":"token test\\u002dsecret","detail":null}]}'
        self.assertNotIn('test-secret', str(self.failure(http_error(400, body))))

    def test_write_errors_keep_the_uncertainty_note(self):
        exc = self.failure(http_error(500, V2_ERROR), method='POST')
        self.assertTrue(str(exc).startswith('HTTP 500: NOT_FOUND: Cannot find a page with id [9] Write outcome may be uncertain'))
        self.assertTrue(exc.uncertain)

    def test_rate_limit_reports_retry_after_and_reason(self):
        headers = {'Retry-After': '120', 'RateLimit-Reason': 'confluence-quota-based', 'X-RateLimit-Remaining': '0'}
        exc = self.failure(http_error(429, b'{"message":"Rate limited"}', headers))
        self.assertEqual(str(exc), 'HTTP 429: Rate limited Rate limited; Retry-After=120; RateLimit-Reason=confluence-quota-based.')
        exc = self.failure(http_error(429, b'', {}), method='POST')
        self.assertEqual(str(exc), 'HTTP 429:  Rate limited; Retry-After=not provided.')

    def test_errors_reach_stderr_as_json(self):
        with patch('jira_cli.cli.Client.request', side_effect=JiraError('HTTP 404: NOT_FOUND: Cannot find a page', 404)):
            err = io.StringIO()
            with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()), \
                    contextlib.redirect_stderr(err), patch.dict(os.environ, {
                        'JIRA_URL': 'https://example.atlassian.net', 'JIRA_EMAIL': 'a@b.com', 'JIRA_API_TOKEN': 't'}):
                code = main(['--config', str(Path(tmp) / 'none.json'), 'confluence', 'pages', 'get', '9'])
        self.assertEqual((code, json.loads(err.getvalue())), (1, {
            'error': 'HTTP 404: NOT_FOUND: Cannot find a page', 'http_status': 404, 'write_outcome_uncertain': False}))


LONG_TASK = {'id': '786687', 'name': {'key': 'com.atlassian.confluence.pages.CopyPageTask', 'args': []},
             'elapsedTime': 5, 'percentageComplete': 100, 'successful': True, 'finished': True,
             'messages': [{'translation': '', 'args': []}], 'status': 'FINISH_SUCCESS', 'errors': []}
USER = {'type': 'known', 'accountId': 'u1', 'accountType': 'atlassian', 'email': 'ada@example.com', 'publicName': 'Ada',
        'displayName': 'Ada L', 'accountStatus': 'active'}


class TableRows(unittest.TestCase):
    def test_long_task_rows(self):
        self.assertEqual(row_of(LONG_TASK), {'id': '786687', 'name': 'com.atlassian.confluence.pages.CopyPageTask',
                                             'status': 'FINISH_SUCCESS', 'percent': 100, 'elapsed': 5})
        named = dict(LONG_TASK, name={'key': 'k', 'translation': 'Copy page'})
        self.assertEqual(row_of(named)['name'], 'Copy page')

    def test_user_rows(self):
        self.assertEqual(row_of(USER), {'account_id': 'u1', 'name': 'Ada L', 'type': 'atlassian',
                                        'email': 'ada@example.com', 'status': 'active'})
        self.assertEqual(row_of({'accountId': 'u2', 'publicName': 'Bo'}),
                         {'account_id': 'u2', 'name': 'Bo', 'type': '', 'email': '', 'status': ''})

    def test_ancestor_rows_show_the_type(self):
        self.assertEqual(row_of({'id': '4', 'type': 'folder'}), {'id': '4', 'type': 'folder'})

    def test_comment_bodies_flatten_from_adf_and_view(self):
        adf = json.dumps({'type': 'doc', 'version': 1, 'content': [
            {'type': 'paragraph', 'content': [{'type': 'text', 'text': 'one'}]},
            {'type': 'paragraph', 'content': [{'type': 'text', 'text': 'two'}]}]})
        comment = {'id': '11', 'pageId': '5', 'version': {'authorId': 'u1', 'createdAt': 'c'},
                   'body': {'atlas_doc_format': {'representation': 'atlas_doc_format', 'value': adf}}}
        self.assertEqual(row_of(comment)['text'], 'one\ntwo')
        comment['body'] = {'view': {'representation': 'view', 'value': '<p>a &amp; b</p>'}}
        self.assertEqual(row_of(comment)['text'], 'a & b')
        comment['body'] = {'atlas_doc_format': {'value': 'not json'}}
        self.assertEqual(row_of(comment)['text'], 'not json')

    def test_table_snapshot(self):
        lines = []
        display([LONG_TASK], 'table', lines.append)
        self.assertEqual(lines, ['ID      NAME                                         STATUS          PERCENT  ELAPSED',
                                 '786687  com.atlassian.confluence.pages.CopyPageTask  FINISH_SUCCESS  100      5      '])
        lines = []
        display([USER], 'table', lines.append)
        self.assertEqual(lines, ['ACCOUNT_ID  NAME   TYPE       EMAIL            STATUS',
                                 'u1          Ada L  atlassian  ada@example.com  active'])

if __name__ == '__main__':
    unittest.main(verbosity=2)
