"""`make lint` runs the repo venv's ruff and propagates its failures."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MAKEFILE = ROOT / "Makefile"
RUFF_ARGS = ["check", "--select", "E9,F63,F7,F82", "tools", "super_tools", "tests", "scripts"]


class Tree:
    def __init__(self, test: unittest.TestCase) -> None:
        tmp = tempfile.TemporaryDirectory()
        test.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        shutil.copy(MAKEFILE, self.root / "Makefile")
        self.venv_bin = self.root / ".venv" / "bin"
        self.venv_bin.mkdir(parents=True)
        (self.venv_bin / "python").symlink_to(sys.executable)
        self.path_bin = self.root / "path-bin"
        self.path_bin.mkdir()
        for command in ("make", "bash", "sh"):
            executable = shutil.which(command)
            if executable is None:
                raise RuntimeError(f"required test command missing: {command}")
            (self.path_bin / command).symlink_to(executable)
        for directory in ("tools", "super_tools", "tests", "scripts", "bin"):
            (self.root / directory).mkdir()
        (self.root / "bin" / "sample").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")

    def ruff(self, status: int) -> None:
        path = self.venv_bin / "ruff"
        path.write_text(
            f"#!{sys.executable}\n"
            "import json\n"
            "import sys\n"
            "from pathlib import Path\n"
            "Path('ruff-argv.json').write_text(json.dumps(sys.argv[1:]), encoding='utf-8')\n"
            f"raise SystemExit({status})\n",
            encoding="utf-8",
        )
        path.chmod(0o755)

    def run(self) -> subprocess.CompletedProcess[str]:
        env = {key: value for key, value in os.environ.items()
               if key not in ("MAKEFLAGS", "MFLAGS", "MAKELEVEL")}
        env["PATH"] = str(self.path_bin)
        return subprocess.run(["make", "-s", "-f", "Makefile", "lint"], cwd=self.root,
                              env=env, capture_output=True, text=True)


class MakeLintTests(unittest.TestCase):
    def test_venv_ruff_runs_with_expected_arguments(self) -> None:
        tree = Tree(self)
        tree.ruff(status=0)
        run = tree.run()
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        record = tree.root / "ruff-argv.json"
        self.assertTrue(record.exists(), run.stdout + run.stderr)
        self.assertEqual(json.loads(record.read_text(encoding="utf-8")), RUFF_ARGS)
        self.assertNotIn("SKIP: ruff not installed", run.stdout)
        self.assertIn("SKIP: cargo not installed", run.stdout)
        self.assertIn("SKIP: node not installed", run.stdout)

    def test_failing_venv_ruff_fails_lint(self) -> None:
        tree = Tree(self)
        tree.ruff(status=7)
        run = tree.run()
        self.assertNotEqual(run.returncode, 0, run.stdout + run.stderr)
        record = tree.root / "ruff-argv.json"
        self.assertTrue(record.exists(), run.stdout + run.stderr)
        self.assertEqual(json.loads(record.read_text(encoding="utf-8")), RUFF_ARGS)

    def test_missing_venv_ruff_is_skipped(self) -> None:
        tree = Tree(self)
        run = tree.run()
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("  SKIP: ruff not installed", run.stdout.splitlines())
        self.assertFalse((tree.root / "ruff-argv.json").exists())


if __name__ == "__main__":
    unittest.main()
