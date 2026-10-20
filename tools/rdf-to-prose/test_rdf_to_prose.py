#!/usr/bin/env python3
"""Offline CLI exit-status tests; no optional packages are needed."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SOURCE = Path(__file__).resolve().with_name("main.py")


class ExitStatusTests(unittest.TestCase):
    def test_usage_errors_before_io(self):
        with tempfile.TemporaryDirectory() as scratch:
            output = Path(scratch) / "result.html"
            env = {**os.environ, "ST_VAR": scratch, "ST_RUN_ID": "usage-test"}
            for args in ([], ['offline-input', '--unknown-option'], ['offline-input', '--output']):
                with self.subTest(args=args):
                    result = subprocess.run([sys.executable, "-S", str(SOURCE), "-o", str(output), *args],
                                            input="", capture_output=True, text=True, env=env)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertEqual(result.stdout, "")
                    self.assertIn("error:", result.stderr)
                    self.assertFalse(output.exists())
                    self.assertEqual(list(Path(scratch).iterdir()), [])

    def test_exit_status_documents_usage_error(self):
        source = SOURCE.read_text().split("# EXIT STATUS\n", 1)[1].split("# MANPAGE <<<", 1)[0]
        self.assertTrue("2  usage error (bad option, missing argument, invalid value)" in source,
                        "EXIT STATUS must document usage errors as 2")

    def test_input_failure_remains_one(self):
        result = subprocess.run([sys.executable, "-S", str(SOURCE), "/nonexistent/group-d-input"],
                                text=True, capture_output=True)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
