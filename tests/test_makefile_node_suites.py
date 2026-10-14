"""`make test-node` runs every tools/*/test/*.test.ts suite and, on failure, prints what failed and why.

A failing suite must show the failing test's location, its assertion message and the actual-versus-expected
diff, so the gate's output is enough to start fixing the failure without re-running the suite.
"""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MAKEFILE = ROOT / "Makefile"

PASSING = """import { test } from "node:test";
test("passes", () => {});
"""

FAILING = """import { test } from "node:test";
import assert from "node:assert/strict";
test("passes", () => {});
test("fails with detail", () => { assert.equal(1 + 1, 3, "arithmetic drifted"); });
"""


def run_test_node(suite: str) -> subprocess.CompletedProcess[str]:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        shutil.copy(MAKEFILE, root / "Makefile")
        test_dir = root / "tools" / "demo" / "test"
        test_dir.mkdir(parents=True)
        (test_dir / "a.test.ts").write_text(suite, encoding="utf-8")
        return subprocess.run(
            ["make", "-s", "-f", "Makefile", "test-node"],
            cwd=root,
            capture_output=True,
            text=True,
        )


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class MakeTestNodeTests(unittest.TestCase):
    def test_a_passing_suite_reports_its_count(self):
        run = run_test_node(PASSING)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("PASS tools/demo/test (1 passed)", run.stdout)

    def test_a_failing_suite_shows_location_message_and_diff(self):
        run = run_test_node(FAILING)
        self.assertNotEqual(run.returncode, 0)
        out = run.stdout + run.stderr
        self.assertIn("FAIL tools/demo/test", out)
        self.assertIn("test at tools/demo/test/a.test.ts:4:1", out)
        self.assertIn("arithmetic drifted", out)
        self.assertIn("2 !== 3", out)
        self.assertNotIn("✔ passes", out, "a passing test's line is noise in the failure report")


if __name__ == "__main__":
    unittest.main()
