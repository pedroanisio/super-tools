"""The real repository passes both doc-coverage checks, through `st-man`.

`make conform` runs `bin/st-man --check-env` and `bin/st-man --check-flags`;
these tests run the same commands, so a tool that starts reading an
undocumented variable or defines an undocumented flag fails here, and the
st-man wiring itself (arguments passed through, exit status kept) is pinned.
"""

from __future__ import annotations

import os
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ST_MAN = ROOT / "bin" / "st-man"


def st_man(*args: str) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    return subprocess.run([str(ST_MAN), *args], cwd=ROOT, env=env, capture_output=True,
                          text=True, timeout=120, check=False)


class RepositoryDocCoverageTest(unittest.TestCase):
    def test_every_env_read_is_documented_or_allowed(self) -> None:
        r = st_man("--check-env")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("doc-coverage env: ok", r.stdout)

    def test_every_flag_is_documented_or_exempt(self) -> None:
        r = st_man("--check-flags")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("doc-coverage flags: ok", r.stdout)

    def test_named_tools_are_checked_alone(self) -> None:
        r = st_man("--check-flags", "repo", "st-man")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("2 tool(s)", r.stdout)

    def test_unknown_tool_is_a_usage_error(self) -> None:
        r = st_man("--check-env", "no-such-tool")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("unknown tool: no-such-tool", r.stderr)


if __name__ == "__main__":
    unittest.main()
