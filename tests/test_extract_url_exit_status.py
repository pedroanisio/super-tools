"""extract-url's exit status matches its manpage when a dependency is missing.

The manpage promises exit 2 for bad usage and exit 1 for a missing dependency.
The tool once imported requests/trafilatura/bs4 before parsing its arguments,
so on a host without them every run, a usage error included, died with an
ImportError traceback and exit 1.

Each test runs the real main.py in a subprocess with a stub ``requests`` module
first on PYTHONPATH that raises ImportError. That makes the dependency missing
whether or not the real one is installed, so the result is the same on every
host.
"""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TOOL_MAIN = REPO / "tools" / "extract-url" / "main.py"


class ExtractUrlMissingDependencyTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        stubs = self.tmp / "stubs"
        stubs.mkdir()
        (stubs / "requests.py").write_text(
            'raise ImportError("No module named \'requests\' (test stub)", '
            'name="requests")\n',
            encoding="utf-8",
        )
        self.env = {
            **os.environ,
            "PYTHONPATH": str(stubs),
            "ST_VAR": str(self.tmp / "var"),
            "ST_RUN_ID": "test-run",
        }

    def run_tool(self, *argv: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(TOOL_MAIN), *argv],
            env=self.env, capture_output=True, text=True, timeout=60,
        )

    def test_missing_url_is_a_usage_error(self):
        proc = self.run_tool()
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("usage: extract-url", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)

    def test_unknown_option_is_a_usage_error(self):
        proc = self.run_tool("https://example.com/", "--bogus")
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("unrecognized arguments: --bogus", proc.stderr)

    def test_missing_dependency_exits_1_with_a_message(self):
        proc = self.run_tool("https://example.com/")
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertIn("missing dependency", proc.stderr)
        self.assertIn("requests", proc.stderr)
        self.assertIn("requirements.txt", proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertFalse((self.tmp / "var").exists())


if __name__ == "__main__":
    unittest.main()
