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
        for command in ("make", "bash", "sh", "dirname", "grep"):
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

    def executable(self, path: Path, body: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
        path.chmod(0o755)

    def cargo(
        self, crates: dict[str, tuple[str, int]],
        fmt: dict[str, tuple[str, int]] | None = None,
    ) -> None:
        for name in crates:
            crate = self.root / "tools" / name
            crate.mkdir()
            (crate / "Cargo.toml").write_text("", encoding="utf-8")
        self.executable(
            self.path_bin / "cargo",
            f"#!{sys.executable}\n"
            "import json\n"
            "import sys\n"
            "from pathlib import Path\n"
            "with Path('cargo-argv.jsonl').open('a', encoding='utf-8') as record:\n"
            "    record.write(json.dumps(sys.argv[1:]) + '\\n')\n"
            "assert sys.argv[1] in ('clippy', 'fmt'), sys.argv\n"
            "name = Path(sys.argv[sys.argv.index('--manifest-path') + 1]).parent.name\n"
            f"results = {crates!r} if sys.argv[1] == 'clippy' else {fmt or {}!r}\n"
            "output, status = results.get(name, ('', 0))\n"
            "print(output, file=sys.stderr)\n"
            "raise SystemExit(status)\n",
        )

    def node(self) -> None:
        self.executable(self.path_bin / "node", "#!/bin/sh\nexit 0\n")
        project = self.root / "tools" / "x"
        project.mkdir(exist_ok=True)
        (project / "tsconfig.json").write_text("{}", encoding="utf-8")
        self.executable(
            project / "node_modules" / ".bin" / "tsc", "#!/bin/sh\nexit 0\n"
        )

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
        tree.cargo({})
        tree.node()
        run = tree.run()
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        record = tree.root / "ruff-argv.json"
        self.assertTrue(record.exists(), run.stdout + run.stderr)
        self.assertEqual(json.loads(record.read_text(encoding="utf-8")), RUFF_ARGS)
        self.assertNotIn("SKIP: ruff not installed", run.stdout)
        self.assertNotIn("SKIP:", run.stdout)

    def test_failing_venv_ruff_fails_lint(self) -> None:
        tree = Tree(self)
        tree.ruff(status=7)
        run = tree.run()
        self.assertNotEqual(run.returncode, 0, run.stdout + run.stderr)
        record = tree.root / "ruff-argv.json"
        self.assertTrue(record.exists(), run.stdout + run.stderr)
        self.assertEqual(json.loads(record.read_text(encoding="utf-8")), RUFF_ARGS)

    def test_missing_venv_ruff_fails_lint(self) -> None:
        tree = Tree(self)
        tree.cargo({})
        tree.node()
        run = tree.run()
        self.assertNotEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("FAIL: ruff not installed", run.stdout)
        self.assertIn("./setup.sh", run.stdout)
        self.assertIn("requirements-dev.txt", run.stdout)
        self.assertFalse((tree.root / "ruff-argv.json").exists())

    def test_missing_cargo_fails_lint(self) -> None:
        tree = Tree(self)
        tree.ruff(status=0)
        tree.node()
        run = tree.run()
        self.assertNotEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("FAIL: cargo not installed", run.stdout)
        self.assertIn("install Rust", run.stdout)

    def test_missing_node_fails_lint(self) -> None:
        tree = Tree(self)
        tree.ruff(status=0)
        tree.cargo({})
        run = tree.run()
        self.assertNotEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("FAIL: node not installed", run.stdout)
        self.assertIn("install Node.js", run.stdout)

    def test_clippy_warning_fails_and_prints_output(self) -> None:
        tree = Tree(self)
        tree.ruff(status=0)
        tree.cargo({"a": ("warning: chosen clippy diagnostic", 0)})
        tree.node()
        run = tree.run()
        self.assertNotEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("FAIL tools/a (clippy warnings", run.stdout)
        self.assertIn("warning: chosen clippy diagnostic", run.stdout)

    def test_clippy_warning_reports_both_crates(self) -> None:
        tree = Tree(self)
        tree.ruff(status=0)
        tree.cargo({"a": ("warning: fix crate a", 0), "b": ("", 0)})
        tree.node()
        run = tree.run()
        self.assertNotEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("FAIL tools/a", run.stdout)
        self.assertIn("warning: fix crate a", run.stdout)
        self.assertIn("OK   tools/b", run.stdout)

    def test_clippy_error_reports_both_crates(self) -> None:
        tree = Tree(self)
        tree.ruff(status=0)
        tree.cargo({"a": ("error: fix crate a", 1), "b": ("", 0)})
        tree.node()
        run = tree.run()
        self.assertNotEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("FAIL tools/a", run.stdout)
        self.assertIn("error: fix crate a", run.stdout)
        self.assertIn("OK   tools/b", run.stdout)

    def test_fmt_clean_reports_every_crate(self) -> None:
        tree = Tree(self)
        tree.ruff(status=0)
        tree.cargo({"a": ("", 0), "b": ("", 0)})
        tree.node()
        run = tree.run()
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("==> lint: rust format (cargo fmt --check per crate)", run.stdout)
        section = run.stdout.split("==> lint: rust format", 1)[1].split("==> lint:", 1)[0]
        for name in ("a", "b"):
            self.assertIn(f"OK   tools/{name}", section)

    def test_fmt_failure_prints_diff_and_checks_later_crates(self) -> None:
        tree = Tree(self)
        tree.ruff(status=0)
        diff = "Diff in tools/a/src/main.rs:1:\n-fn main(){ }\n+fn main() {}"
        tree.cargo({"a": ("", 0), "b": ("", 0)}, fmt={"a": (diff, 1)})
        tree.node()
        run = tree.run()
        self.assertNotEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("FAIL tools/a", run.stdout)
        self.assertIn(diff, run.stdout)
        self.assertIn("OK   tools/b", run.stdout)
        calls = [json.loads(line) for line in
                 (tree.root / "cargo-argv.jsonl").read_text().splitlines()]
        self.assertEqual([call for call in calls if call[0] == "fmt"], [
            ["fmt", "--check", "--manifest-path", f"tools/{name}/Cargo.toml"]
            for name in ("a", "b")
        ])

    def test_fmt_uses_check_and_manifest_path_without_rewriting(self) -> None:
        tree = Tree(self)
        tree.ruff(status=0)
        tree.cargo({"a": ("", 0), "b": ("", 0)})
        tree.node()
        source = tree.root / "tools" / "a" / "main.rs"
        original = "fn main(){ }\n"
        source.write_text(original, encoding="utf-8")
        run = tree.run()
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        calls = [json.loads(line) for line in
                 (tree.root / "cargo-argv.jsonl").read_text().splitlines()]
        self.assertEqual([call for call in calls if call[0] == "fmt"], [
            ["fmt", "--check", "--manifest-path", f"tools/{name}/Cargo.toml"]
            for name in ("a", "b")
        ])
        self.assertEqual(source.read_text(encoding="utf-8"), original)

    def test_fmt_unavailable_fails_with_rustup_hint(self) -> None:
        tree = Tree(self)
        tree.ruff(status=0)
        diagnostic = "error: 'rustfmt' is not installed for the toolchain"
        tree.cargo({"a": ("", 0)}, fmt={"a": (diagnostic, 1)})
        tree.node()
        run = tree.run()
        self.assertNotEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("FAIL tools/a", run.stdout)
        self.assertIn(diagnostic, run.stdout)
        self.assertIn("rustup component add rustfmt", run.stdout)
        self.assertNotIn("SKIP:", run.stdout)

    def test_all_linters_present_and_clean_passes(self) -> None:
        tree = Tree(self)
        tree.ruff(status=0)
        tree.cargo({"a": ("", 0), "b": ("", 0)})
        tree.node()
        run = tree.run()
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("OK   tools/a", run.stdout)
        self.assertIn("OK   tools/b", run.stdout)
        self.assertIn("OK   tools/x", run.stdout)
        self.assertIn("✓ lint", run.stdout)
        self.assertNotIn("SKIP:", run.stdout)


if __name__ == "__main__":
    unittest.main()
