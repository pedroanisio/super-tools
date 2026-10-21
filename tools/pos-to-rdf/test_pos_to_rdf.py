#!/usr/bin/env python3
"""Offline exit-status regressions, discovered by make test-selftests."""
import contextlib
import importlib.util
import io
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
from types import ModuleType
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.dont_write_bytecode = True


class ExitStatusTests(unittest.TestCase):
    def setUp(self):
        scratch = ROOT / '_tmp' / 'group-a'
        scratch.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.enterContext(patch.dict(os.environ, ST_VAR=str(self.base / 'var'),
                                     ST_RUN_ID='exit-status-test'))
        self.enterContext(patch.object(socket.socket, 'connect',
            side_effect=AssertionError('network forbidden')))
        self.enterContext(patch.object(subprocess, 'Popen',
            side_effect=AssertionError('subprocess forbidden')))
        spec = importlib.util.spec_from_file_location('exit_status_main', HERE / 'main.py')
        self.m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.m)

    def test_usage_errors_exit_two_before_input_or_output(self):
        for args in [['--unknown-option'], ['--format'], ['--format', 'bad']]:
            with self.subTest(args=args), patch.object(self.m, 'load_annotation') as acquire:
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    with self.assertRaises(SystemExit) as cm:
                        self.m.main(args)
                self.assertEqual(cm.exception.code, 2)
                self.assertIn('error:', err.getvalue())
                self.assertEqual(out.getvalue(), '')
                acquire.assert_not_called()
                self.assertEqual(list(self.base.iterdir()), [])

    def test_no_usable_input_has_distinct_status(self):
        source = self.base / 'empty.json'
        source.write_text('{}')
        target = self.base / 'output'
        for args, stdin in [(['-'], '{}'), (['-'], 'bad json'), ([str(self.base / 'absent.json')], '')]:
            with self.subTest(args=args, stdin=stdin):
                out = io.StringIO()
                with patch.object(sys, 'stdin', io.StringIO(stdin)), \
                        patch.dict(sys.modules, rdflib=ModuleType('rdflib')), \
                        contextlib.redirect_stdout(out), self.assertLogs(self.m.log, level='ERROR'):
                    code = self.m.main([*args, '-o', str(target)])
                self.assertEqual(code, 1)
                self.assertEqual(out.getvalue(), '')
                self.assertFalse(target.exists())
                self.assertFalse((self.base / 'var').exists())


if __name__ == '__main__':
    unittest.main()
