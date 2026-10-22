#!/usr/bin/env python3
"""Confluence tests for jira-cli against fake clients and a patched opener; no network, no credentials."""
import io
import json
import unittest
from unittest.mock import Mock, patch
import urllib.error

from jira_cli.cli import build_parser, dispatch
from jira_cli.client import API_BASES, Client, JiraError
from jira_cli.config import Settings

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


if __name__ == '__main__':
    unittest.main(verbosity=2)
