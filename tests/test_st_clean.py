"""st-clean refuses unsafe requests and removes only the requested var contents.

Each test runs real copies of bin/st-clean and lib/common.sh from a temporary
root, with ST_VAR pointing to a populated temporary directory. No repository
.env is copied or read; a fresh environment keeps logs and writes isolated.
"""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SH = shutil.which("sh") or "/bin/sh"


class StCleanTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.root = self.tmp / "super-tools"
        for directory in ("bin", "lib"):
            (self.root / directory).mkdir(parents=True)
        for relative in ("bin/st-clean", "lib/common.sh"):
            shutil.copy2(REPO / relative, self.root / relative)
        self.var = self.tmp / "ephemeral data"
        self.var.mkdir()
        self.home = self.tmp / "home"
        self.home.mkdir()
        # The override must leave the copy's default var untouched too.
        self.default_sentinel = self.root / "var" / "tmp" / "keep.txt"
        self.default_sentinel.parent.mkdir(parents=True)
        self.default_sentinel.write_bytes(b"outside ST_VAR\n")
        self.write(".gitignore", b"*\n!.gitignore\n")

    def write(self, relative: str, content: bytes = b"payload\n") -> None:
        path = self.var / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    def snapshot(self) -> dict[str, bytes | None]:
        """Record every directory and exact file contents, including dotfiles."""
        return {
            path.relative_to(self.var).as_posix(): (
                None if path.is_dir() else path.read_bytes()
            )
            for path in self.var.rglob("*")
        }

    def populate(self) -> dict[str, bytes | None]:
        for category in ("tmp", "cache", "log", "out"):
            self.write(f"{category}/nested/item.txt", category.encode())
            self.write(f"{category}/.hidden", b"hidden\n")
            (self.var / category / "empty").mkdir()
        self.write("stray/nested/item.txt", b"stray directory\n")
        self.write("loose.txt", b"stray file\n")
        self.write(".hidden-stray", b"hidden stray file\n")
        return self.snapshot()

    def run_clean(self, *args: str) -> subprocess.CompletedProcess:
        result = subprocess.run(
            [SH, str(self.root / "bin/st-clean"), *args],
            cwd=self.root,
            env={
                "PATH": os.defpath,
                "HOME": str(self.home),
                "LC_ALL": "C",
                "NO_COLOR": "1",
                "ST_ROOT": str(self.root),
                "ST_VAR": str(self.var),
                "ST_LOG_LEVEL": "info",
                "ST_RUN_ID": "st-clean-test",
            },
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.stdout, "")
        self.assertEqual(self.default_sentinel.read_bytes(), b"outside ST_VAR\n")
        self.assertTrue(self.var.is_dir())
        return result

    def assert_refused(self, argument: str, message: str) -> None:
        before = self.populate()
        result = self.run_clean(argument)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stderr, f"error st-clean: {message}\n")
        self.assertEqual(self.snapshot(), before)

    def assert_usage_error(self, argument: str, message: str) -> None:
        before = self.populate()
        result = self.run_clean(argument)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(result.stderr, f"error st-clean: {message}\n")
        self.assertEqual(self.snapshot(), before)

    def assert_category_removed(self, category: str, *args: str) -> None:
        before = self.populate()
        result = self.run_clean(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(
            result.stderr,
            rf"\Ainfo  st-clean: removing var/{category} \([^\n]+\)\n"
            r"info  st-clean: done\.\n\Z",
        )
        self.assertEqual(
            self.snapshot(),
            {
                name: content
                for name, content in before.items()
                if name != category and not name.startswith(category + "/")
            },
        )

    def test_out_without_yes_refuses_and_keeps_everything(self):
        self.assert_refused(
            "out", "refusing to wipe 'out' without --yes (it may hold results you want)"
        )

    def test_all_without_yes_refuses_and_keeps_everything(self):
        self.assert_refused(
            "all", "refusing to wipe 'all' without --yes (it may hold results you want)"
        )

    def test_unknown_flag_fails_and_keeps_everything(self):
        self.assert_usage_error("--bogus", "unknown flag: --bogus")

    def test_unknown_target_fails_and_keeps_everything(self):
        self.assert_usage_error("bogus", "unknown target: bogus (tmp|cache|log|out|all)")

    def test_default_removes_populated_tmp_only(self):
        self.assert_category_removed("tmp")

    def test_cache_removes_populated_cache_only(self):
        self.assert_category_removed("cache", "cache")

    def test_log_removes_populated_log_only(self):
        self.assert_category_removed("log", "log")

    def test_out_with_yes_removes_populated_out_only(self):
        self.assert_category_removed("out", "out", "--yes")

    def test_missing_target_reports_already_empty_and_keeps_everything(self):
        self.populate()
        shutil.rmtree(self.var / "tmp")
        before = self.snapshot()
        result = self.run_clean()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            result.stderr,
            "info  st-clean: var/tmp is already empty\ninfo  st-clean: done.\n",
        )
        self.assertEqual(self.snapshot(), before)

    def test_all_with_yes_removes_categories_and_strays_but_keeps_gitignore(self):
        before = self.populate()
        result = self.run_clean("all", "--yes")
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stderr.splitlines()
        self.assertEqual(len(lines), 5, result.stderr)
        for category, line in zip(("tmp", "cache", "log", "out"), lines):
            self.assertRegex(
                line, rf"\Ainfo  st-clean: removing var/{category} \(.+\)\Z"
            )
        self.assertEqual(lines[-1], "info  st-clean: done.")
        self.assertEqual(self.snapshot(), {".gitignore": before[".gitignore"]})


if __name__ == "__main__":
    unittest.main()
