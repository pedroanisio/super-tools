#!/usr/bin/env python3
"""Offline exit-status regressions, discovered by make test-selftests."""
import argparse
import asyncio
import contextlib
import importlib.util
import io
from pathlib import Path
import sys
import types
import unittest
from unittest import mock

spec = importlib.util.spec_from_file_location("notebook_entry", Path(__file__).with_name("main.py"))
M = importlib.util.module_from_spec(spec)
spec.loader.exec_module(M)


class AuthError(Exception):
    pass


class ExitStatus(unittest.TestCase):
    def setUp(self):
        self.nb = types.ModuleType("notebooklm")
        self.exceptions = types.ModuleType("notebooklm.exceptions")
        self.exceptions.AuthError = AuthError
        self.modules = mock.patch.dict(sys.modules, {
            "notebooklm": self.nb, "notebooklm.exceptions": self.exceptions,
        })
        self.modules.start()
        self.addCleanup(self.modules.stop)
        self.run = mock.patch.object(M.subprocess, "run").start()
        self.addCleanup(mock.patch.stopall)

    def test_usage_exits_2_before_auth_or_output(self):
        for argv in (["--unknown"], ["--output-dir"], ["--format", "bad"]):
            with self.subTest(argv=argv), mock.patch.object(sys, "argv", ["notebook-dl", *argv]), \
                    mock.patch.object(M, "authenticated") as auth, \
                    mock.patch.object(M, "do_login") as login, \
                    mock.patch.object(M, "write_json") as write, \
                    contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as exc:
                    M.main()
                self.assertEqual(exc.exception.code, 2)
                auth.assert_not_called()
                login.assert_not_called()
                write.assert_not_called()
                self.run.assert_not_called()

    def test_missing_session_exits_3(self):
        with mock.patch.object(sys, "argv", ["notebook-dl"]), \
                mock.patch.object(M, "authenticated", return_value=False), \
                mock.patch.object(M, "run") as run:
            self.assertEqual(M.main(), 3)
            run.assert_not_called()
            self.run.assert_not_called()

    def test_no_signed_in_browser_exits_3(self):
        with mock.patch.object(M, "headless", return_value=True), \
                mock.patch.object(M, "installed_browsers", return_value=["firefox"]), \
                mock.patch.object(M, "signed_in_accounts", return_value=[]):
            self.assertEqual(M.do_login(None, None, None), 3)
            self.run.assert_not_called()

    def test_login_child_status_2_maps_to_3(self):
        for child_code in (0, 1, 2, 3, 130):
            for browser in (None, "firefox"):
                with self.subTest(child_code=child_code, browser=browser), \
                        mock.patch.object(M, "headless", return_value=False):
                    self.run.return_value.returncode = child_code
                    self.assertEqual(M.do_login(None, browser, None),
                                     3 if child_code == 2 else child_code)

    def test_rejected_session_exits_3_without_output(self):
        args = argparse.Namespace(profile=None, concurrency=1)
        for stage in ("storage", "list"):
            with self.subTest(stage=stage), mock.patch.object(M, "write_json") as write:
                ctx = mock.MagicMock()
                client = mock.MagicMock()
                client.notebooks.list = mock.AsyncMock(side_effect=AuthError())
                ctx.__aenter__ = mock.AsyncMock(return_value=client)
                factory = mock.Mock(return_value=ctx)
                if stage == "storage":
                    factory.side_effect = AuthError()
                self.nb.NotebookLMClient = types.SimpleNamespace(from_storage=factory)
                self.assertEqual(asyncio.run(M.run(args)), 3)
                write.assert_not_called()
                self.run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
