"""Offline extraction exit-status regressions, discovered by make test."""
import contextlib
import importlib.util
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

PATH = Path(__file__).with_name("main.py")
spec = importlib.util.spec_from_file_location("extract_url_status_test", PATH)
M = importlib.util.module_from_spec(spec)
# Block optional imports, including fake-useragent initialization.
with mock.patch.dict(sys.modules, {name: None for name in
                                 ("requests", "trafilatura", "bs4", "lxml", "fake_useragent")}):
    spec.loader.exec_module(M)


class ExitStatusTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.tmp = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.out = self.tmp / "nested" / "article.txt"
        self.stdout = self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
        self.stack.enter_context(mock.patch.object(M, "_MISSING_DEPENDENCY", None))
        self.extract = self.stack.enter_context(mock.patch.object(M, "extract_url", return_value=("", {})))

    def test_usage_errors_before_extraction_or_output(self):
        for args in (["https://example.com", "--unknown"], [], ["https://example.com", "-o"]):
            with self.subTest(args=args):
                with self.assertRaises(SystemExit) as exc:
                    M.main(args)
                self.assertEqual(exc.exception.code, 2)
                self.extract.assert_not_called()
                self.assertFalse(self.out.parent.exists())
                self.assertEqual(self.stdout.getvalue(), "")

    def test_no_content_exits_3_without_output(self):
        self.assertEqual(M.main(["https://example.com", "-o", str(self.out)]), 3)
        self.assertFalse(self.out.parent.exists())
        self.assertEqual(self.stdout.getvalue(), "")

    def test_dependency_failure_stays_1(self):
        with mock.patch.object(M, "_MISSING_DEPENDENCY", ImportError("missing")):
            self.assertEqual(M.main(["https://example.com"]), 1)
        self.extract.assert_not_called()

    def test_success_stays_0(self):
        self.extract.return_value = ("article text", {})
        self.assertEqual(M.main(["https://example.com", "--no-header", "-o", str(self.out)]), 0)
        self.assertEqual(self.out.read_text(), "article text\n")

    def test_interrupt_stays_130(self):
        self.extract.side_effect = KeyboardInterrupt
        self.assertEqual(M.main(["https://example.com"]), 130)


if __name__ == "__main__":
    unittest.main()
