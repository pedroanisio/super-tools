#!/usr/bin/env python3
"""Usage errors in the shell tools (web-search, st-clean, st-new) exit 2 before any external work.

Each tool runs from an isolated repository copy with recording transports, so no real network, cleanup, or
scaffolding can occur.
"""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class ShellExitStatusTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = self.base / 'repo'
        (self.repo / 'bin').mkdir(parents=True)
        (self.repo / 'lib').mkdir()
        shutil.copyfile(ROOT / 'lib/common.sh', self.repo / 'lib/common.sh')
        for name in ('web-search', 'st-clean', 'st-new'):
            shutil.copy2(ROOT / 'bin' / name, self.repo / 'bin' / name)
        self.transports = self.base / 'transports'
        self.transports.mkdir()
        self.calls = self.base / 'calls'
        for name in ('curl', 'jq', 'cargo', 'rm'):
            executable = self.transports / name
            executable.write_text('#!/bin/sh\nprintf "%s\\n" "$0 $*" >> "$CALLS"\nexit 91\n')
            executable.chmod(0o755)
        self.var = self.base / 'var'
        (self.var / 'tmp').mkdir(parents=True)
        self.marker = self.var / 'tmp' / 'keep'
        self.marker.write_text('preserve')
        self.env = {'PATH': str(self.transports) + ':/usr/bin:/bin',
                    'ST_ROOT': str(self.repo), 'ST_VAR': str(self.var),
                    'ST_RUN_ID': 'usage-test', 'NO_COLOR': '1',
                    'BRAVE_API_KEY': 'offline-test', 'CALLS': str(self.calls)}

    def invoke(self, name, args):
        return subprocess.run([str(self.repo / 'bin' / name), *args],
                              env=self.env, text=True, capture_output=True)

    def assert_usage(self, name, cases):
        for args in cases:
            with self.subTest(tool=name, args=args):
                result = self.invoke(name, args)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(result.stdout, '')
                self.assertFalse(self.calls.exists(), 'usage must precede external work')
                self.assertEqual(self.marker.read_text(), 'preserve')
                self.assertFalse((self.repo / 'tools').exists())
                self.assertEqual(sorted(p.name for p in (self.repo / 'bin').iterdir()),
                                 ['st-clean', 'st-new', 'web-search'])

    def test_web_search_usage(self):
        cases = [['--unknown-option'], [], ['--count', '0', 'query'],
                 ['--type', 'bad', 'query'], ['--safe', 'bad', 'query'],
                 ['--type', 'images', '--safe', 'bad', 'query']]
        for option in ('-t', '--type', '-n', '--count', '-o', '--out', '--country', '--safe'):
            cases.extend(([option], [option, '--json', 'query']))
        self.assert_usage('web-search', cases)

    def test_negative_count_retains_validation_diagnostic(self):
        result = self.invoke('web-search', ['--count', '-1', 'query'])
        self.assertEqual(result.returncode, 2)
        self.assertIn('--count must be an integer 1-20', result.stderr)
        self.assertFalse(self.calls.exists())

    def test_st_clean_usage(self):
        self.assert_usage('st-clean', [['--unknown-option'], ['bad-target']])

    def test_st_new_usage(self):
        self.assert_usage('st-new', [['--unknown-option'], [], ['BadName'],
                                   ['valid-name', 'extra'], ['valid-name', '--type', 'bad'],
                                   ['--type'], ['--type', '--unknown-option', 'valid-name']])

    def test_runtime_failures_remain_one(self):
        self.assertEqual(self.invoke('web-search', ['query']).returncode, 1)
        self.assertIn('curl', self.calls.read_text())
        self.assertEqual(self.invoke('st-clean', ['out']).returncode, 1)
        self.assertEqual(self.marker.read_text(), 'preserve')
        self.assertEqual(self.invoke('st-new', ['st-clean']).returncode, 1)

    def test_exit_status_documents_usage_error(self):
        for name in ('web-search', 'st-clean', 'st-new'):
            with self.subTest(tool=name):
                source = (ROOT / 'bin' / name).read_text().split('# EXIT STATUS\n', 1)[1].split('# MANPAGE <<<', 1)[0]
                self.assertTrue('2  usage error (bad option, missing argument, invalid value)' in source,
                                'EXIT STATUS must document usage errors as 2')


if __name__ == '__main__':
    unittest.main(verbosity=2)
