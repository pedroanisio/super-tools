"""`make test-selftests` runs the per-tool Python self-tests (tools/*/test_*.py) with the repo venv.

A tool with its own Makefile keeps its own venv and gate: its self-tests are not run with the repo venv (they need the
tool's dependencies); its `make check` runs instead when the tool's .venv exists, and the tool is reported as skipped,
with how to set it up, when it does not.
"""

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MAKEFILE = ROOT / "Makefile"

OWN_MAKEFILE = """check:
\t@echo "own gate ran"
\t@exit {status}
"""


class Tree:
    def __init__(self, test: unittest.TestCase) -> None:
        tmp = tempfile.TemporaryDirectory()
        test.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        shutil.copy(MAKEFILE, self.root / "Makefile")
        venv_bin = self.root / ".venv" / "bin"
        venv_bin.mkdir(parents=True)
        (venv_bin / "python").symlink_to(sys.executable)

    def write(self, rel: str, text: str) -> Path:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def own_gate_tool(self, status: int, venv: bool) -> None:
        self.write("tools/own/Makefile", OWN_MAKEFILE.format(status=status))
        self.write("tools/own/test_own.py", "import module_only_in_the_tool_venv\n")
        if venv:
            self.write("tools/own/.venv/bin/python", "#!/bin/sh\n").chmod(0o755)

    def run(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["make", "-s", "-f", "Makefile", "test-selftests"], cwd=self.root,
                              capture_output=True, text=True)


class MakeSelfTestsTests(unittest.TestCase):
    def test_plain_self_test_runs_with_the_repo_venv(self) -> None:
        tree = Tree(self)
        tree.write("tools/plain/test_plain.py", "print('3/3 passed')\n")
        run = tree.run()
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("PASS tools/plain/test_plain.py (3/3 passed)", run.stdout)

    def test_failing_plain_self_test_fails_with_its_output(self) -> None:
        tree = Tree(self)
        tree.write("tools/plain/test_plain.py", "raise SystemExit('plain broke')\n")
        run = tree.run()
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("FAIL tools/plain/test_plain.py", run.stdout)
        self.assertIn("plain broke", run.stdout + run.stderr)

    def test_tool_with_own_gate_runs_its_check_not_its_files(self) -> None:
        tree = Tree(self)
        tree.own_gate_tool(status=0, venv=True)
        run = tree.run()
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("PASS tools/own (make -C tools/own check)", run.stdout)
        self.assertNotIn("module_only_in_the_tool_venv", run.stdout + run.stderr)

    def test_failing_own_gate_fails_with_its_output(self) -> None:
        tree = Tree(self)
        tree.own_gate_tool(status=1, venv=True)
        run = tree.run()
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("FAIL tools/own (make -C tools/own check)", run.stdout)
        self.assertIn("own gate ran", run.stdout)

    def test_own_gate_without_its_venv_is_skipped_with_the_setup_step(self) -> None:
        tree = Tree(self)
        tree.own_gate_tool(status=1, venv=False)
        run = tree.run()
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("SKIP tools/own: no tools/own/.venv", run.stdout)


if __name__ == "__main__":
    unittest.main()
