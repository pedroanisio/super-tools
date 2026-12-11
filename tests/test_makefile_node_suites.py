"""`make test-node` runs every tools/*/test/*.test.ts suite and, on failure, prints what failed and why.

A failing suite must show the failing test's location, its assertion message and the actual-versus-expected
diff, so the gate's output is enough to start fixing the failure without re-running the suite.

A tool whose package.json declares `engines.node` gets its suite run only on a Node that satisfies it. Otherwise
the gate names the tool, the required range and the Node it found, instead of a page of assertion failures.
"""

import json
import os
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


def run_test_node(
    suite: str, engines: str | None = None, node_version: str | None = None
) -> subprocess.CompletedProcess[str]:
    """Run `make test-node` over one demo suite.

    engines, when given, is the demo tool's package.json engines.node. node_version, when given, puts a `node`
    first on PATH that reports that version and hands every other call to the real node.
    """
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        shutil.copy(MAKEFILE, root / "Makefile")
        tool = root / "tools" / "demo"
        test_dir = tool / "test"
        test_dir.mkdir(parents=True)
        (test_dir / "a.test.ts").write_text(suite, encoding="utf-8")
        if engines is not None:
            package = {"name": "demo", "engines": {"node": engines}}
            (tool / "package.json").write_text(json.dumps(package, indent=2), encoding="utf-8")
        env = dict(os.environ)
        if node_version is not None:
            shim = root / "shim"
            shim.mkdir()
            node = shim / "node"
            real = shutil.which("node")
            node.write_text(
                f'#!/bin/sh\n[ "$1" = --version ] && {{ echo {node_version}; exit 0; }}\nexec "{real}" "$@"\n',
                encoding="utf-8",
            )
            node.chmod(0o755)
            env["PATH"] = f"{shim}{os.pathsep}{env['PATH']}"
        return subprocess.run(
            ["make", "-s", "-f", "Makefile", "test-node"],
            cwd=root,
            capture_output=True,
            text=True,
            env=env,
            check=False,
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

    def test_a_node_older_than_engines_stops_before_the_suite_runs(self):
        run = run_test_node(PASSING, engines=">=24.12.0", node_version="v24.9.1")
        self.assertNotEqual(run.returncode, 0)
        out = run.stdout + run.stderr
        self.assertIn("FAIL tools/demo/test: needs Node >=24.12.0 (tools/demo/package.json engines.node), found v24.9.1", out)
        self.assertNotIn("passed)", out, "the suite must not run on a Node it does not support")

    def test_versions_compare_numerically_not_as_text(self):
        for engines, found in ((">=24", "v24.0.0"), (">=24.12.0", "v24.12.0"), (">=24.2", "v24.12.0"),
                               (">=9", "v10.0.0"), (">=24.12.0", "v25.0.0-nightly2026")):
            with self.subTest(engines=engines, found=found):
                run = run_test_node(PASSING, engines=engines, node_version=found)
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                self.assertIn("PASS tools/demo/test (1 passed)", run.stdout)
        for engines, found in ((">=24", "v22.23.1"), (">=24.12", "v24.2.0"), (">=10", "v9.11.2")):
            with self.subTest(engines=engines, found=found):
                run = run_test_node(PASSING, engines=engines, node_version=found)
                self.assertNotEqual(run.returncode, 0)
                self.assertIn(f"needs Node {engines}", run.stdout + run.stderr)

    def test_an_engines_range_the_gate_cannot_read_fails_instead_of_being_ignored(self):
        run = run_test_node(PASSING, engines="^24")
        self.assertNotEqual(run.returncode, 0)
        self.assertIn(
            "FAIL tools/demo/test: tools/demo/package.json engines.node is \"^24\"; the gate reads only >=X[.Y[.Z]]",
            run.stdout + run.stderr,
        )


if __name__ == "__main__":
    unittest.main()
