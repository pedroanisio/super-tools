#!/usr/bin/env python3
"""jira-cli tests against a fake client and a patched opener; no network, no credentials."""
import contextlib
import io
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import Mock, patch
import urllib.error

from jira_cli.cli import adf, build_parser, display, dispatch, flatten, main
from jira_cli.client import Client, JiraError, NoRedirect, query, segment, validate_path, validate_url
from jira_cli.config import Settings, config_path, load, resolve, save_profile

SETTINGS = Settings(url='https://example.atlassian.net', email='me@example.com', project='TEST', token='t')


class Fake:
    """A Jira stand-in that records every request; `editable` and `create_fields` shape its screens."""

    def __init__(self, create_fields=None, editable=None, transition_fields=None):
        self.calls = []
        self.create_fields = create_fields or [
            {'fieldId': k, 'required': k == 'summary'}
            for k in ['project', 'issuetype', 'summary', 'description', 'labels', 'parent', 'priority', 'customfield_1']]
        self.editable = editable or ['summary', 'description', 'labels', 'parent']
        self.transition_fields = transition_fields or {}

    def pages(self, path, field='values', limit=0):
        self.calls.append(('GET', path, None))
        if path.endswith('/issuetypes'):
            return [{'id': '1', 'name': 'Task'}, {'id': '2', 'name': 'Epic'}]
        return self.create_fields

    def request(self, method, path, data=None, **kwargs):
        self.calls.append((method, path, data))
        if path == '/issueLinkType':
            return {'issueLinkTypes': [{'id': '1', 'name': 'Blocks', 'outward': 'blocks', 'inward': 'is blocked by'}]}
        if '/transitions' in path and method == 'GET':
            return {'transitions': [{'id': '31', 'name': 'Start work', 'fields': self.transition_fields}]}
        if path.endswith('/editmeta'):
            return {'fields': {k: {} for k in self.editable}}
        if path == '/field':
            return [{'id': 'customfield_1', 'name': 'Epic Link'}, {'id': 'summary', 'name': 'Summary'}]
        if path.startswith('/issue/TEST-1?fields=issuelinks'):
            return {'fields': {'issuelinks': [{'id': '9', 'type': {'outward': 'blocks'}, 'outwardIssue': {'key': 'TEST-2'}}]}}
        return {'key': 'TEST-1'}


def response(body):
    """A context-manager HTTP response whose read() returns `body`."""
    r = Mock()
    r.__enter__ = Mock(return_value=r)
    r.__exit__ = Mock(return_value=False)
    r.read.return_value = body
    return r


def http_error(code, body=b'', headers=None):
    """An HTTPError with `code`, `body` and `headers`."""
    return urllib.error.HTTPError('url', code, 'msg', headers if headers is not None else {}, io.BytesIO(body))


class Commands(unittest.TestCase):
    def setUp(self):
        self.client = Fake()
        self.settings = SETTINGS

    def run_command(self, argv):
        return dispatch(build_parser().parse_args(argv), self.client, self.settings)

    def writes(self):
        return [c for c in self.client.calls if c[0] != 'GET']

    def test_global_options_before_and_after_subcommands(self):
        for args in [['--project', 'P', 'issue', 'get', 'P-1'], ['issue', '--project', 'P', 'get', 'P-1'], ['issue', 'get', 'P-1', '--project', 'P']]:
            self.assertEqual(build_parser().parse_args(args).project, 'P')

    def test_create_preview_no_mutation_and_adf(self):
        result = self.run_command(['issue', 'create', '--summary', 'A', '--description', 'first\nsecond', '--parent', 'TEST-2'])
        self.assertTrue(result['dry_run'])
        self.assertEqual(result['body']['fields']['parent'], {'key': 'TEST-2'})
        self.assertEqual(result['body']['fields']['project'], {'key': 'TEST'})
        self.assertEqual(result['body']['fields']['issuetype'], {'id': '1'})
        self.assertEqual(flatten(result['body']['fields']['description']), 'first\nsecond')
        self.assertEqual(self.writes(), [])

    def test_create_apply_one_write(self):
        self.run_command(['issue', 'create', '--summary', 'A', '--apply'])
        self.assertEqual(len(self.writes()), 1)
        self.assertEqual(self.writes()[0][0:2], ('POST', '/issue'))

    def test_missing_required_field_stops(self):
        with self.assertRaises(JiraError):
            self.run_command(['issue', 'create', '--apply'])
        self.assertEqual(self.writes(), [])

    def test_create_field_off_screen_stops(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / 'f.json'
            p.write_text(json.dumps({'customfield_999': 'x'}))
            with self.assertRaisesRegex(JiraError, 'customfield_999'):
                self.run_command(['issue', 'create', '--summary', 'A', '--fields-file', str(p), '--apply'])
        self.assertEqual(self.writes(), [])

    def test_create_without_project_stops(self):
        self.settings = Settings(url=SETTINGS.url, email=SETTINGS.email, project=None, token='t')
        with self.assertRaisesRegex(JiraError, 'default project'):
            self.run_command(['issue', 'create', '--summary', 'A'])

    def test_create_unknown_issue_type_lists_choices(self):
        with self.assertRaisesRegex(JiraError, r'Task \(1\), Epic \(2\)'):
            self.run_command(['issue', 'create', '--type', 'Story', '--summary', 'A'])

    def test_legacy_epic_fields(self):
        self.client = Fake(create_fields=[
            {'fieldId': 'summary', 'required': True},
            {'fieldId': 'customfield_10', 'schema': {'custom': 'com.pyxis.greenhopper.jira:gh-epic-label'}},
            {'fieldId': 'customfield_20', 'schema': {'custom': 'com.pyxis.greenhopper.jira:gh-epic-link'}}])
        fields = self.run_command(['issue', 'create', '--summary', 'Epic A', '--parent', 'TEST-9'])['body']['fields']
        self.assertEqual(fields['customfield_10'], 'Epic A')
        self.assertEqual(fields['customfield_20'], 'TEST-9')

    def test_parent_field_undeterminable_or_absent(self):
        self.client = Fake(create_fields=[{'fieldId': 'summary', 'required': True}])
        with self.assertRaisesRegex(JiraError, 'Cannot determine parent field'):
            self.run_command(['issue', 'create', '--summary', 'A', '--parent', 'TEST-9'])
        with self.assertRaisesRegex(JiraError, 'customfield_5 is not on'):
            self.run_command(['issue', 'create', '--summary', 'A', '--parent', 'TEST-9', '--parent-field', 'customfield_5'])

    def test_edit_only_requested_fields(self):
        result = self.run_command(['issue', 'edit', 'TEST-1', '--summary', 'New'])
        self.assertEqual(result['body'], {'fields': {'summary': 'New'}})
        self.assertEqual(result['method'], 'PUT')

    def test_edit_rejects_status_noneditable_and_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / 'f.json'
            p.write_text(json.dumps({'status': {'name': 'Done'}}))
            with self.assertRaisesRegex(JiraError, 'issue move'):
                self.run_command(['issue', 'edit', 'TEST-1', '--fields-file', str(p)])
        with self.assertRaisesRegex(JiraError, 'not editable'):
            self.run_command(['issue', 'edit', 'TEST-1', '--priority', 'High'])
        with self.assertRaisesRegex(JiraError, 'No fields'):
            self.run_command(['issue', 'edit', 'TEST-1'])
        self.assertEqual(self.writes(), [])

    def test_labels_replace_dedupe_clear_and_reject_whitespace(self):
        result = self.run_command(['issue', 'edit', 'TEST-1', '--labels', 'a, b,a,'])
        self.assertEqual(result['body']['fields']['labels'], ['a', 'b'])
        result = self.run_command(['issue', 'edit', 'TEST-1', '--clear-labels'])
        self.assertEqual(result['body']['fields']['labels'], [])
        with self.assertRaisesRegex(JiraError, 'whitespace'):
            self.run_command(['issue', 'edit', 'TEST-1', '--labels', 'a b'])

    def test_description_from_file_and_cleared(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / 'd.txt'
            p.write_text('one\n\ntwo', encoding='utf-8')
            result = self.run_command(['issue', 'edit', 'TEST-1', '--description-file', str(p)])
        self.assertEqual(result['body']['fields']['description'], adf('one\n\ntwo'))
        result = self.run_command(['issue', 'edit', 'TEST-1', '--description', ''])
        self.assertIsNone(result['body']['fields']['description'])

    def test_delete_guard(self):
        with self.assertRaises(JiraError):
            self.run_command(['issue', 'delete', 'TEST-1', '--apply'])
        self.assertEqual(self.writes(), [])
        self.run_command(['issue', 'delete', 'TEST-1', '--subtasks', '--apply', '--yes'])
        self.assertEqual(self.writes()[0][0:2], ('DELETE', '/issue/TEST-1?deleteSubtasks=true'))

    def test_transitions_resolve_names(self):
        self.assertEqual(self.run_command(['issue', 'transitions', 'TEST-1'])[0]['id'], '31')
        result = self.run_command(['issue', 'move', 'TEST-1', 'start WORK'])
        self.assertEqual(result['body'], {'transition': {'id': '31'}})
        with self.assertRaises(JiraError):
            self.run_command(['issue', 'move', 'TEST-1', 'Unknown', '--apply'])
        self.assertEqual(self.writes(), [])

    def test_transition_required_fields(self):
        self.client = Fake(transition_fields={'resolution': {'required': True}})
        with self.assertRaisesRegex(JiraError, 'resolution'):
            self.run_command(['issue', 'move', 'TEST-1', '31', '--apply'])
        self.assertEqual(self.writes(), [])
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / 't.json'
            p.write_text(json.dumps({'resolution': {'name': 'Done'}}))
            self.run_command(['issue', 'move', 'TEST-1', '31', '--fields-file', str(p), '--apply'])
        self.assertEqual(self.writes(), [('POST', '/issue/TEST-1/transitions',
                                          {'transition': {'id': '31'}, 'fields': {'resolution': {'name': 'Done'}}})])

    def test_assignment_explicit_and_unassign(self):
        result = self.run_command(['issue', 'assign', 'TEST-1', '--account-id', 'abc'])
        self.assertEqual(result['body'], {'accountId': 'abc'})
        result = self.run_command(['issue', 'assign', 'TEST-1', '--unassign'])
        self.assertIsNone(result['body']['accountId'])

    def test_link_direction(self):
        result = self.run_command(['links', 'create', 'TEST-1', 'TEST-2'])
        self.assertEqual(result['relationship'], 'TEST-1 blocks TEST-2')
        self.assertEqual(result['body']['inwardIssue']['key'], 'TEST-1')
        self.assertEqual(result['body']['outwardIssue']['key'], 'TEST-2')
        self.assertEqual(self.writes(), [])

    def test_link_self_and_listing_and_delete_guard(self):
        with self.assertRaisesRegex(JiraError, 'must differ'):
            self.run_command(['links', 'create', 'TEST-1', 'TEST-1'])
        self.assertEqual(self.run_command(['links', 'types'])[0]['name'], 'Blocks')
        self.assertEqual(self.run_command(['links', 'list', 'TEST-1'])[0]['id'], '9')
        with self.assertRaises(JiraError):
            self.run_command(['links', 'delete', '9', '--apply'])
        self.assertEqual(self.writes(), [])

    def test_comment_preview_and_apply(self):
        result = self.run_command(['comments', 'add', 'TEST-1', '--body', 'Review'])
        self.assertEqual(result['body']['body'], adf('Review'))
        self.assertEqual(self.writes(), [])
        self.run_command(['comments', 'add', 'TEST-1', '--body', 'Review', '--apply'])
        self.assertEqual(len(self.writes()), 1)

    def test_comment_edit_delete_empty_and_stdin(self):
        result = self.run_command(['comments', 'edit', 'TEST-1', '77', '--body', 'x'])
        self.assertEqual((result['method'], result['path']), ('PUT', '/rest/api/3/issue/TEST-1/comment/77'))
        with self.assertRaises(JiraError):
            self.run_command(['comments', 'delete', 'TEST-1', '77', '--apply'])
        with self.assertRaisesRegex(JiraError, 'empty'):
            self.run_command(['comments', 'add', 'TEST-1', '--body', '  '])
        with patch('sys.stdin', io.StringIO('from stdin')):
            result = self.run_command(['comments', 'add', 'TEST-1', '--body-file', '-'])
        self.assertEqual(flatten(result['body']['body']), 'from stdin')
        self.assertEqual(self.writes(), [])

    def test_raw_api_mutation_guard(self):
        result = self.run_command(['api', 'DELETE', '/issue/TEST-1'])
        self.assertTrue(result['dry_run'])
        with self.assertRaises(JiraError):
            self.run_command(['api', 'DELETE', '/issue/TEST-1', '--apply'])
        self.assertEqual(self.writes(), [])

    def test_raw_api_get_body_and_traversal(self):
        self.assertEqual(self.run_command(['api', 'GET', '/myself']), {'key': 'TEST-1'})
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / 'b.json'
            p.write_text('{}')
            with self.assertRaisesRegex(JiraError, 'GET bodies'):
                self.run_command(['api', 'GET', '/myself', '--data-file', str(p)])
            p.write_text('[1]')
            with self.assertRaisesRegex(JiraError, 'object'):
                self.run_command(['api', 'POST', '/issue', '--data-file', str(p)])
        with self.assertRaises(JiraError):
            self.run_command(['api', 'GET', '/../admin'])

    def test_custom_json_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / 'fields.json'
            p.write_text(json.dumps({'customfield_1': {'id': '123'}, 'summary': 'Original'}))
            result = self.run_command(['issue', 'create', '--fields-file', str(p), '--summary', 'Override'])
        self.assertEqual(result['body']['fields']['customfield_1'], {'id': '123'})
        self.assertEqual(result['body']['fields']['summary'], 'Override')

    def test_read_commands(self):
        self.assertEqual(self.run_command(['whoami']), {'key': 'TEST-1'})
        self.run_command(['projects', 'get', 'A B'])
        self.assertIn(('GET', '/project/A%20B', None), self.client.calls)
        self.assertEqual(len(self.run_command(['projects', 'types'])), 2)
        self.assertIn('summary', self.run_command(['projects', 'fields', '--type', 'task'])['fields'])
        self.assertEqual([f['id'] for f in self.run_command(['fields', '--contains', 'epic'])], ['customfield_1'])
        self.run_command(['issue', 'get', 'TEST-1', '--fields', 'summary'])
        self.assertIn(('GET', '/issue/TEST-1?fields=summary', None), self.client.calls)

    def test_search_and_paged_reads_pass_limits(self):
        client = Mock()
        self.client = client
        self.run_command(['search', 'project = TEST', '--limit', '0', '--fields', 'summary,status'])
        client.search.assert_called_once_with('project = TEST', ['summary', 'status'], 0)
        self.run_command(['projects', 'list', '--limit', '3'])
        client.pages.assert_called_with('/project/search', limit=3)
        self.run_command(['users', 'a@b.com'])
        client.pages.assert_called_with('/user/search?query=a%40b.com', limit=50)
        self.run_command(['comments', 'list', 'TEST-1'])
        client.pages.assert_called_with('/issue/TEST-1/comment', 'comments', 0)

    def test_argument_types(self):
        for argv in (['search', 'x', '--limit', '-1'], ['users', 'x', '--limit', '0'], ['--timeout', '0', 'whoami']):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as ctx:
                build_parser().parse_args(argv)
            self.assertEqual(ctx.exception.code, 2)


class Transport(unittest.TestCase):
    def setUp(self):
        self.client = Client('https://example.atlassian.net/', 'me@example.com', 'test-secret')

    def test_paths_and_urls_reject_credential_exfiltration(self):
        for p in ['https://evil.test/x', '//evil.test/x', '/../x', '/%2e%2e/x', '/x#fragment', '/a\\b', 'x', '/a\nb']:
            with self.assertRaises(JiraError):
                validate_path(p)
        for u in ['http://example.com', 'https://a:b@example.com', 'https://example.com?q=1', 'https://example.com/rest/api/3']:
            with self.assertRaises(JiraError):
                validate_url(u)
        self.assertEqual(self.client.url, 'https://example.atlassian.net')
        self.assertEqual(validate_path('/project/search?query=a'), '/project/search?query=a')

    def test_segment_and_query(self):
        self.assertEqual(segment('A/B'), 'A%2FB')
        for bad in ('.', '..', ' '):
            with self.assertRaises(JiraError):
                segment(bad)
        self.assertEqual(query('/x?a=1', {'b': 2, 'c': None}), '/x?a=1&b=2')

    def test_search_pagination_and_limit(self):
        with patch.object(self.client, 'request', side_effect=[{'issues': [{'key': 'P-1'}], 'nextPageToken': 't'}, {'issues': [{'key': 'P-2'}]}]) as request:
            self.assertEqual(len(self.client.search('project=P', ['summary'], 0)), 2)
            self.assertEqual(request.call_args.args[2]['nextPageToken'], 't')
        with patch.object(self.client, 'request', return_value={'issues': [{'key': 'P-1'}], 'nextPageToken': 't'}) as request:
            self.assertEqual(len(self.client.search('project=P', ['summary'], 1)), 1)
            self.assertEqual(request.call_count, 1)

    def test_repeated_search_token(self):
        with patch.object(self.client, 'request', return_value={'issues': [], 'nextPageToken': 't'}):
            with self.assertRaises(JiraError):
                self.client.search('project=P', [], 0)

    def test_offset_pagination_server_caps(self):
        with patch.object(self.client, 'request', side_effect=[{'values': [{'id': 1}], 'total': 2}, {'values': [{'id': 2}], 'total': 2}]) as request:
            self.assertEqual(len(self.client.pages('/project/search')), 2)
            self.assertIn('startAt=1', request.call_args.args[1])

    def test_pagination_list_islast_limit_and_bad_shape(self):
        with patch.object(self.client, 'request', return_value=[{'id': 1}]):
            self.assertEqual(self.client.pages('/user/search'), [{'id': 1}])
        with patch.object(self.client, 'request', side_effect=[{'values': [1], 'isLast': False}, {'values': [2], 'isLast': True}]):
            self.assertEqual(self.client.pages('/x'), [1, 2])
        with patch.object(self.client, 'request', return_value={'values': [1, 2, 3]}) as request:
            self.assertEqual(self.client.pages('/x', limit=2), [1, 2])
            self.assertIn('maxResults=2', request.call_args.args[1])
        with patch.object(self.client, 'request', return_value={'values': 'oops'}):
            with self.assertRaises(JiraError):
                self.client.pages('/x')

    def test_success_bodies_and_headers(self):
        with patch.object(self.client.opener, 'open', side_effect=[response(b'{"id":"1"}'), response(b'')]) as req:
            self.assertEqual(self.client.request('get', '/myself'), {'id': '1'})
            self.assertEqual(self.client.request('PUT', '/issue/A-1', {'fields': {}}), {'ok': True})
        sent = req.call_args.args[0]
        self.assertEqual(sent.full_url, 'https://example.atlassian.net/rest/api/3/issue/A-1')
        self.assertEqual(sent.get_method(), 'PUT')
        self.assertEqual(json.loads(sent.data), {'fields': {}})
        self.assertTrue(sent.get_header('Authorization').startswith('Basic '))

    def test_write_not_retried_and_secret_redacted(self):
        error = http_error(503, b'test-secret')
        with patch.object(self.client.opener, 'open', side_effect=error) as request:
            with self.assertRaises(JiraError) as ctx:
                self.client.request('POST', '/issue', {})
            self.assertTrue(ctx.exception.uncertain)
            self.assertEqual(ctx.exception.status, 503)
            self.assertNotIn('test-secret', str(ctx.exception))
            self.assertEqual(request.call_count, 1)

    def test_read_error_is_certain_and_not_retried(self):
        with patch.object(self.client.opener, 'open', side_effect=http_error(404, b'{"errorMessages":["no"]}')) as request:
            with self.assertRaises(JiraError) as ctx:
                self.client.request('GET', '/issue/A-1')
        self.assertFalse(ctx.exception.uncertain)
        self.assertIn('HTTP 404', str(ctx.exception))
        self.assertEqual(request.call_count, 1)

    def test_http_error_responses_are_closed(self):
        retried, raised = http_error(503), http_error(404, b'{"errorMessages":["no"]}')
        with patch.object(self.client.opener, 'open', side_effect=[retried, raised]), patch('jira_cli.client.time.sleep'):
            with self.assertRaisesRegex(JiraError, 'HTTP 404'):
                self.client.request('GET', '/issue/A-1')
        self.assertTrue(retried.fp.closed, 'a retried error response leaks its socket')
        self.assertTrue(raised.fp.closed, 'a reported error response leaks its socket')

    def test_read_retry_rate_limit(self):
        error = http_error(429, headers={'Retry-After': '0'})
        with patch.object(self.client.opener, 'open', side_effect=[error, response(b'{"id":"1"}')]) as req, patch('jira_cli.client.time.sleep'):
            self.assertEqual(self.client.request('GET', '/myself'), {'id': '1'})
            self.assertEqual(req.call_count, 2)

    def test_read_retry_backoff_http_date_and_exhaustion(self):
        errors = [http_error(502), http_error(503, headers={'Retry-After': 'Thu, 01 Jan 1970 00:00:00 GMT'}),
                  http_error(504, headers={'Retry-After': 'garbage'}), http_error(504)]
        with patch.object(self.client.opener, 'open', side_effect=errors) as req, patch('jira_cli.client.time.sleep') as sleep:
            with self.assertRaisesRegex(JiraError, 'HTTP 504'):
                self.client.request('GET', '/myself')
        self.assertEqual(req.call_count, 4)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [1.0, 0.0, 4.0])

    def test_long_retry_after_is_reported_not_waited(self):
        with patch.object(self.client.opener, 'open', side_effect=http_error(429, headers={'Retry-After': '120'})) as req, \
                patch('jira_cli.client.time.sleep') as sleep:
            with self.assertRaisesRegex(JiraError, 'Retry-After=120'):
                self.client.request('GET', '/myself')
        self.assertEqual(req.call_count, 1)
        sleep.assert_not_called()

    def test_search_post_is_retried_as_read(self):
        with patch.object(self.client.opener, 'open', side_effect=[http_error(503), response(b'{"issues":[]}')]) as req, \
                patch('jira_cli.client.time.sleep'):
            self.assertEqual(self.client.request('POST', '/search/jql', {}, read_only=True), {'issues': []})
        self.assertEqual(req.call_count, 2)

    def test_network_and_json_errors(self):
        with patch.object(self.client.opener, 'open', side_effect=urllib.error.URLError('down')):
            with self.assertRaises(JiraError) as ctx:
                self.client.request('POST', '/issue', {})
        self.assertTrue(ctx.exception.uncertain)
        with patch.object(self.client.opener, 'open', return_value=response(b'<html>')):
            with self.assertRaises(JiraError) as ctx:
                self.client.request('GET', '/myself')
        self.assertFalse(ctx.exception.uncertain)

    def test_redirect_not_followed(self):
        self.assertIsNone(NoRedirect().redirect_request(None, None, None, None, None, None))


class Profiles(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = str(Path(self.tmp.name) / 'sub' / 'config.json')

    def parse(self, argv):
        return build_parser().parse_args([*argv, '--config', self.path])

    def test_configure_and_precedence_no_token_saved(self):
        save_profile(self.parse(['configure', '--profile', 'work', '--url', 'https://example.atlassian.net/', '--email', 'a@b.com', '--project', 'P']))
        text = Path(self.path).read_text()
        self.assertNotIn('token', text.replace('token_saved', ''))
        self.assertEqual(json.loads(text)['profiles']['work']['url'], 'https://example.atlassian.net')
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        args = self.parse(['whoami', '--profile', 'work', '--project', 'OVERRIDE'])
        with patch.dict(os.environ, {'JIRA_API_TOKEN': ' fake-token\n', 'JIRA_PROJECT': 'ENV'}, clear=True):
            self.assertEqual(resolve(args).project, 'OVERRIDE')
            self.assertEqual(resolve(args).token, 'fake-token')
            self.assertEqual(resolve(self.parse(['whoami', '--profile', 'work'])).project, 'ENV')
        with patch.dict(os.environ, {'JIRA_API_TOKEN': 't'}, clear=True):
            self.assertEqual(resolve(self.parse(['whoami', '--profile', 'work'])).project, 'P')

    def test_configure_merges_and_requires_url_and_email(self):
        with self.assertRaisesRegex(JiraError, '--url and --email'):
            save_profile(self.parse(['configure', '--url', 'https://example.atlassian.net']))
        save_profile(self.parse(['configure', '--url', 'https://example.atlassian.net', '--email', 'a@b.com']))
        result = save_profile(self.parse(['configure', '--project', 'Q']))
        self.assertEqual(result['settings'], {'url': 'https://example.atlassian.net', 'email': 'a@b.com', 'project': 'Q'})
        self.assertFalse(result['token_saved'])
        with self.assertRaises(JiraError):
            save_profile(self.parse(['configure', '--url', 'http://insecure.example']))
        self.assertEqual(os.listdir(Path(self.path).parent), ['config.json'])

    def test_resolve_failures(self):
        with patch.dict(os.environ, {'JIRA_API_TOKEN': 't'}, clear=True):
            with self.assertRaisesRegex(JiraError, 'JIRA_URL'):
                resolve(self.parse(['whoami']))
            with self.assertRaises(JiraError):
                resolve(self.parse(['whoami', '--url', 'https://x.test/rest/api', '--email', 'e']))
        with patch.dict(os.environ, {'JIRA_URL': 'https://x.test', 'JIRA_EMAIL': 'e'}, clear=True), \
                patch('sys.stdin', io.StringIO()):
            with self.assertRaisesRegex(JiraError, 'non-interactive'):
                resolve(self.parse(['whoami']))
        tty = Mock()
        tty.isatty.return_value = True
        with patch.dict(os.environ, {'JIRA_URL': 'https://x.test', 'JIRA_EMAIL': 'e'}, clear=True), \
                patch('sys.stdin', tty), patch('jira_cli.config.getpass.getpass', return_value='  '):
            with self.assertRaisesRegex(JiraError, 'required'):
                resolve(self.parse(['whoami']))

    def test_load_rejects_bad_shape_and_config_path_defaults(self):
        Path(self.path).parent.mkdir()
        Path(self.path).write_text('{"profiles": []}')
        with self.assertRaisesRegex(JiraError, 'profiles object'):
            load(Path(self.path))
        args = build_parser().parse_args(['profiles'])
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': '/xdg'}, clear=True):
            self.assertEqual(config_path(args), Path('/xdg/jira-cli/config.json'))
        with patch.dict(os.environ, {'JIRA_CONFIG': '/c.json', 'XDG_CONFIG_HOME': '/xdg'}, clear=True):
            self.assertEqual(config_path(args), Path('/c.json'))
        with patch.dict(os.environ, {'HOME': '/home/u'}, clear=True):
            self.assertEqual(config_path(args), Path('/home/u/.config/jira-cli/config.json'))

    def test_profile_from_environment(self):
        with patch.dict(os.environ, {'JIRA_PROFILE': 'work'}, clear=True):
            self.assertEqual(build_parser().parse_args(['whoami']).profile, 'work')
        self.assertEqual(build_parser().parse_args(['whoami', '--profile', 'x']).profile, 'x')


class Main(unittest.TestCase):
    def run_main(self, argv, env=None):
        out, err = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, env or {}, clear=True), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_help_without_authentication(self):
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as ctx:
            main(['--help'])
        self.assertEqual(ctx.exception.code, 0)

    def test_configure_then_profiles_then_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / 'config.json')
            code, out, _ = self.run_main(['configure', '--config', path, '--url', 'https://example.atlassian.net', '--email', 'a@b.com'])
            self.assertEqual((code, json.loads(out)['token_saved']), (0, False))
            code, out, _ = self.run_main(['profiles', '--config', path])
            self.assertEqual(json.loads(out)['profiles']['default']['email'], 'a@b.com')
            with patch('jira_cli.cli.Client.request', return_value={'accountId': 'x'}) as request:
                code, out, _ = self.run_main(['whoami', '--config', path], {'JIRA_API_TOKEN': 't'})
            self.assertEqual((code, json.loads(out)), (0, {'accountId': 'x'}))
            request.assert_called_once_with('GET', '/myself')

    def test_errors_are_json_on_stderr(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, out, err = self.run_main(['whoami', '--config', str(Path(tmp) / 'none.json')])
        self.assertEqual((code, out), (1, ''))
        self.assertEqual(json.loads(err), {'error': 'Configure a profile, or set JIRA_URL and JIRA_EMAIL.',
                                           'http_status': None, 'write_outcome_uncertain': False})
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / 'c.json'
            bad.write_text('not json')
            code, _, err = self.run_main(['profiles', '--config', str(bad)])
        self.assertEqual(code, 1)
        self.assertIn('error', json.loads(err))

    def test_interrupt_and_broken_pipe(self):
        with patch('jira_cli.cli.load', side_effect=KeyboardInterrupt):
            code, _, err = self.run_main(['profiles'])
        self.assertEqual(code, 130)
        self.assertIn('inspect Jira', err)
        with patch('jira_cli.cli.load', return_value={}), patch('jira_cli.cli.display', side_effect=BrokenPipeError):
            self.assertEqual(self.run_main(['profiles'])[0], 0)


class Display(unittest.TestCase):
    def lines(self, value, fmt='table'):
        out = []
        display(value, fmt, out.append)
        return out

    def test_json_for_dicts_empty_lists_and_json_format(self):
        self.assertEqual(json.loads(self.lines({'a': 'é'})[0]), {'a': 'é'})
        self.assertEqual(self.lines([]), ['[]'])
        self.assertEqual(json.loads(self.lines([{'id': 1}], 'json')[0]), [{'id': 1}])

    def test_table_rows_per_kind(self):
        issue = {'key': 'A-1', 'fields': {'summary': 'Do\tit', 'status': {'name': 'Open'}, 'issuetype': None}}
        lines = self.lines([issue])
        self.assertEqual(lines[0].split(), ['KEY', 'TYPE', 'STATUS', 'ASSIGNEE', 'SUMMARY'])
        self.assertIn('Do it', lines[1])
        comment = {'id': '5', 'author': {'displayName': 'Ann'}, 'body': adf('hi')}
        self.assertEqual(self.lines([comment])[1].split(), ['5', 'Ann', 'hi'])
        link = {'id': '9', 'type': {'inward': 'is blocked by'}, 'inwardIssue': {'key': 'A-2'}}
        self.assertEqual(self.lines([link])[1].split(), ['9', 'is', 'blocked', 'by', 'A-2'])
        self.assertEqual(self.lines(['x', {'id': '1', 'name': 'N'}, {'other': 1}])[0].split(), ['VALUE', 'ID', 'NAME'])

    def test_cells_are_cut_at_100(self):
        self.assertEqual(len(self.lines([{'name': 'x' * 300}])[1]), 100)

    def test_flatten_non_nodes(self):
        self.assertEqual(flatten('s'), 's')
        self.assertEqual(flatten(None), '')
        self.assertEqual(flatten({'type': 'bulletList', 'content': [{'type': 'text', 'text': 'a'}, {'type': 'text', 'text': 'b'}]}), 'a\nb')


if __name__ == '__main__':
    unittest.main(verbosity=2)
