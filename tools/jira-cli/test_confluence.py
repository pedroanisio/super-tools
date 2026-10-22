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

from jira_cli.cli import build_parser, dispatch, main
from jira_cli.client import API_BASES, Client, JiraError, confluence_url_for, validate_confluence_url
from jira_cli.config import Settings, resolve, save_profile
from jira_cli.bodies import body_of, body_options, storage
from jira_cli.confluence import await_task, poll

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
    """A client stand-in that records (method, api, path, data) and answers from `replies`."""

    def __init__(self, replies=None):
        self.calls = []
        self.replies = replies or {}

    def request(self, method, path, data=None, read_only=False, api='jira', **kwargs):
        self.calls.append((method, api, path, data))
        for (m, prefix), value in self.replies.items():
            if m == method and path.startswith(prefix):
                return value(path, data) if callable(value) else value
        return {'ok': True}

    def cursor(self, path, api='confluence', limit=0, page_size=250, field='results'):
        self.calls.append(('LIST', api, path, limit))
        for (m, prefix), value in self.replies.items():
            if m == 'LIST' and path.startswith(prefix):
                return value
        return []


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


if __name__ == '__main__':
    unittest.main(verbosity=2)
