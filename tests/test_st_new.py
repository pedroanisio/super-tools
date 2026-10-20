"""Exercise st-new scaffolding, validation, collisions and missing cargo.

Each test runs the real script and common.sh copied into a TemporaryDirectory.
Only these inputs are copied: the repository .env is never opened. Commands use
an explicit PATH and isolated HOME/Cargo configuration; no scaffold is built or
run, so these tests require no network or wall-clock values.
"""

import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


class StNewTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.root = self.tmp / "super-tools"
        for directory in ("bin", "lib", "tools"):
            (self.root / directory).mkdir(parents=True)
        for relative in ("bin/st-new", "lib/common.sh"):
            shutil.copy2(REPO / relative, self.root / relative)
        self.commands = self.tmp / "commands"
        self.commands.mkdir()
        for command in ("sh", "dirname", "basename", "grep", "cat", "chmod", "mkdir"):
            found = shutil.which(command)
            self.assertIsNotNone(found, f"required host command: {command}")
            (self.commands / command).symlink_to(found)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.cargo_home = self.tmp / "cargo"
        self.cargo_home.mkdir()
        (self.cargo_home / "config.toml").write_text(
            '[cargo-new]\nvcs = "none"\n', encoding="utf-8"
        )
        self.env = {
            "PATH": str(self.commands),
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.home / ".config"),
            "CARGO_HOME": str(self.cargo_home),
            "CARGO_NET_OFFLINE": "true",
            "RUSTUP_HOME": os.environ.get("RUSTUP_HOME", str(Path.home() / ".rustup")),
            "ST_RUN_ID": "test-run",
            "ST_LOG_LEVEL": "info",
            "NO_COLOR": "1",
            "LANG": "C.UTF-8",
        }

    def run_new(self, *args):
        return subprocess.run(
            [str(self.root / "bin/st-new"), *args],
            cwd=self.tmp,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def snapshot(self):
        """Include directory names, file contents and modes to detect side effects."""
        return {
            str(p.relative_to(self.root)): (
                stat.S_IMODE(p.stat().st_mode),
                p.read_bytes() if p.is_file() else None,
            )
            for p in self.root.rglob("*")
        }

    def assert_rejected(self, args, message):
        before = self.snapshot()
        proc = self.run_new(*args)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertEqual(proc.stderr, f"error st-new: {message}\n")
        self.assertEqual(self.snapshot(), before, "rejection changed the temporary root")

    def assert_usage_error(self, args, message):
        before = self.snapshot()
        proc = self.run_new(*args)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertEqual(proc.stderr, f"error st-new: {message}\n")
        self.assertEqual(self.snapshot(), before, "rejection changed the temporary root")

    def assert_scaffold(self, kind, sources, created, explicit=True):
        name = "sample-tool"
        before = set(self.snapshot())
        args = [name, "--type", kind] if explicit else [name]
        proc = self.run_new(*args)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stderr, "")
        self.assertEqual(proc.stdout, f"{created}\nRun it: {name} --help\n")
        paths = {f"bin/{name}", *sources}
        expected = set(paths)
        for relative in paths:
            parent = Path(relative).parent
            while str(parent) != ".":
                if str(parent) not in before:
                    expected.add(str(parent))
                parent = parent.parent
        self.assertEqual(set(self.snapshot()) - before, expected)
        for relative in paths:
            path = self.root / relative
            content = path.read_text(encoding="utf-8")
            self.assertIn(name, content, relative)
            self.assertNotIn("$NAME", content, relative)
            self.assertEqual(
                bool(path.stat().st_mode & 0o111), relative.startswith("bin/"), relative
            )
        return self.root / "bin" / name

    def test_default_shell_scaffold(self):
        launcher = self.assert_scaffold("shell", [], "Created bin/sample-tool (shell)", False)
        self.assertIn('"sample-tool"', launcher.read_text(encoding="utf-8"))

    def test_explicit_shell_scaffold(self):
        self.assert_scaffold("shell", [], "Created bin/sample-tool (shell)")

    def test_python_scaffold(self):
        launcher = self.assert_scaffold(
            "python", ["tools/sample-tool/main.py"],
            "Created tools/sample-tool/main.py + bin/sample-tool (python)",
        )
        self.assertIn('exec python3 "$ROOT/tools/sample-tool/main.py"', launcher.read_text())

    def test_node_scaffold(self):
        launcher = self.assert_scaffold(
            "node", ["tools/sample-tool/index.mjs"],
            "Created tools/sample-tool/index.mjs + bin/sample-tool (node)",
        )
        self.assertIn('exec node "$ROOT/tools/sample-tool/index.mjs"', launcher.read_text())

    @unittest.skipUnless(shutil.which("cargo") and shutil.which("rustc"), "cargo and rustc are not installed")
    def test_rust_scaffold(self):
        for command in ("cargo", "rustc"):
            (self.commands / command).symlink_to(shutil.which(command))
        launcher = self.assert_scaffold(
            "rust", ["tools/sample-tool/Cargo.toml", "tools/sample-tool/src/main.rs"],
            "Created tools/sample-tool/ (cargo) + bin/sample-tool (rust)",
        )
        self.assertIn('name = "sample-tool"', (self.root / "tools/sample-tool/Cargo.toml").read_text())
        self.assertIn('MANIFEST="$ROOT/tools/sample-tool/Cargo.toml"', launcher.read_text())

    def test_missing_name(self):
        self.assert_usage_error([], "missing tool name. Try: st-new <name> [--type ...]")

    def test_empty_name(self):
        self.assert_usage_error([""], "missing tool name. Try: st-new <name> [--type ...]")

    def test_non_kebab_case_names(self):
        for name in ("Upper", "snake_case", "two words", "1tool", "a/b", "éclair"):
            with self.subTest(name=name):
                self.assert_usage_error([name], f"name must be lowercase kebab-case (got: {name})")

    def test_existing_bin_is_preserved(self):
        (self.root / "bin/sample-tool").write_text("existing executable", encoding="utf-8")
        self.assert_rejected(["sample-tool"], "bin/sample-tool already exists")

    def test_existing_tools_directory_is_preserved(self):
        directory = self.root / "tools/sample-tool"
        directory.mkdir()
        (directory / "keep.txt").write_text("existing source", encoding="utf-8")
        self.assert_rejected(["sample-tool", "--type", "python"], "tools/sample-tool already exists")

    def test_missing_type_argument(self):
        for flag in ("-t", "--type"):
            for args in (["sample-tool", flag], ["sample-tool", flag, ""]):
                with self.subTest(args=args):
                    self.assert_usage_error(args, f"{flag} requires an argument")

    def test_unknown_type(self):
        self.assert_usage_error(["sample-tool", "--type", "unknown"],
                             "unknown type: unknown (shell|python|node|rust)")

    def test_unknown_flag(self):
        self.assert_usage_error(["sample-tool", "--unknown"], "unknown flag: --unknown")

    def test_unexpected_second_argument(self):
        self.assert_usage_error(["sample-tool", "extra"], "unexpected argument: extra")

    def test_rust_without_cargo(self):
        self.assertIsNone(shutil.which("cargo", path=self.env["PATH"]))
        self.assert_rejected(["sample-tool", "--type", "rust"],
                             "cargo not found — install Rust to scaffold a rust tool")


if __name__ == "__main__":
    unittest.main()
