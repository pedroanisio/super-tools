"""scripts/changelog_check.py keeps every tracked CHANGELOG.md well formed.

Each `## ` heading is `## [Unreleased]` (first, at most once) or
`## [x.y.z] - YYYY-MM-DD` with a valid semver and calendar date; released
sections run newest first with no duplicates; and where the changelog's
directory declares a version (Cargo.toml, package.json, pyproject.toml), the
newest released section carries it.
"""

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "changelog_check.py"


def load_module():
    spec = importlib.util.spec_from_file_location("changelog_check", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve annotations through it
    spec.loader.exec_module(module)
    return module


cc = load_module()

GOOD = """# Changelog

## [Unreleased]

### Added
- something

## [1.2.0] - 2026-07-16

- more

## [1.2.0-rc.2] - 2026-07-01

## [1.2.0-rc.1] - 2026-07-01

## [1.1.10] - 2026-06-02

## [1.1.9] - 2026-06-01
"""


def messages(text: str, manifests: dict[str, str] | None = None) -> list[str]:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "CHANGELOG.md").write_text(text, encoding="utf-8")
        for name, body in (manifests or {}).items():
            (root / name).write_text(body, encoding="utf-8")
        return [p.message for p in cc.check_changelog(root / "CHANGELOG.md")]


class SemverTests(unittest.TestCase):
    def test_parses_core_prerelease_and_build(self):
        v = cc.parse_semver("1.2.3-rc.1+build.5")
        self.assertEqual((v.major, v.minor, v.patch), (1, 2, 3))
        self.assertEqual(v.prerelease, ("rc", "1"))

    def test_rejects_invalid_versions(self):
        for bad in ("1.2", "01.2.3", "1.2.3-", "1.2.3-01", "v1.2.3", "1.2.3.4", "1.2.3-rc..1"):
            with self.subTest(bad=bad):
                self.assertIsNone(cc.parse_semver(bad))

    def test_precedence_follows_semver_2(self):
        ordered = [
            "1.0.0-alpha", "1.0.0-alpha.1", "1.0.0-alpha.beta", "1.0.0-beta",
            "1.0.0-beta.2", "1.0.0-beta.11", "1.0.0-rc.1", "1.0.0", "1.0.1", "1.10.0",
        ]
        keys = [cc.parse_semver(v).key() for v in ordered]
        self.assertEqual(keys, sorted(keys))
        self.assertEqual(len(set(keys)), len(keys))

    def test_build_metadata_does_not_change_precedence(self):
        self.assertEqual(cc.parse_semver("1.0.0+a").key(), cc.parse_semver("1.0.0+b").key())


class CheckChangelogTests(unittest.TestCase):
    def test_a_well_formed_changelog_passes(self):
        self.assertEqual(messages(GOOD), [])

    def test_unreleased_is_optional(self):
        self.assertEqual(messages("# Changelog\n\n## [0.1.0] - 2026-01-01\n"), [])

    def test_headings_inside_fenced_code_are_ignored(self):
        text = "## [0.1.0] - 2026-01-01\n\n```md\n## not a version\n```\n"
        self.assertEqual(messages(text), [])

    def test_malformed_version_headers_fail(self):
        for header in (
            "## 0.3.0 — 2026-07-14",
            "## [0.3.0] 2026-07-14",
            "## [0.3.0] — 2026-07-14",
            "## Unreleased",
            "## [0.3.0] - 14/07/2026",
            "## Notes",
        ):
            with self.subTest(header=header):
                out = messages(f"# Changelog\n\n{header}\n")
                self.assertTrue(any("malformed" in m for m in out), out)

    def test_invalid_semver_fails(self):
        for version in ("0.3", "v0.3.0", "0.3.0-01"):
            with self.subTest(version=version):
                out = messages(f"## [{version}] - 2026-07-14\n")
                self.assertTrue(any("not a semver" in m for m in out), out)

    def test_invalid_calendar_date_fails(self):
        out = messages("## [0.1.0] - 2026-02-30\n")
        self.assertTrue(any("2026-02-30" in m for m in out), out)

    def test_unreleased_after_a_release_fails(self):
        out = messages("## [0.1.0] - 2026-01-01\n\n## [Unreleased]\n")
        self.assertTrue(any("Unreleased" in m and "first" in m for m in out), out)

    def test_out_of_order_versions_fail(self):
        out = messages("## [0.1.0] - 2026-01-01\n\n## [0.2.0] - 2026-01-02\n")
        self.assertTrue(any("newest first" in m for m in out), out)

    def test_numeric_not_lexical_order(self):
        self.assertEqual(messages("## [0.10.0] - 2026-01-02\n\n## [0.9.0] - 2026-01-01\n"), [])

    def test_duplicate_versions_fail(self):
        out = messages("## [0.2.0] - 2026-01-02\n\n## [0.2.0] - 2026-01-02\n")
        self.assertTrue(any("duplicate" in m for m in out), out)

    def test_dates_going_forward_down_the_file_fail(self):
        out = messages("## [0.2.0] - 2026-01-01\n\n## [0.1.0] - 2026-03-01\n")
        self.assertTrue(any("dated after" in m for m in out), out)

    def test_no_version_section_fails(self):
        out = messages("# Changelog\n\nnothing yet\n")
        self.assertTrue(any("no version sections" in m for m in out), out)

    def test_problems_carry_the_line_number(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "CHANGELOG.md"
            path.write_text("# Changelog\n\n## [0.1.0] - 2026-01-01\n\n## 0.0.1\n", encoding="utf-8")
            [problem] = cc.check_changelog(path)
            self.assertEqual(problem.line, 5)
            self.assertIn("CHANGELOG.md:5:", str(problem))


class ManifestVersionTests(unittest.TestCase):
    CARGO = '[package]\nname = "x"\nversion = "{v}"\n'
    PYPROJECT = '[project]\nname = "x"\nversion = "{v}"\n'

    def test_matching_cargo_version_passes(self):
        self.assertEqual(messages(GOOD, {"Cargo.toml": self.CARGO.format(v="1.2.0")}), [])

    def test_cargo_version_mismatch_fails(self):
        out = messages(GOOD, {"Cargo.toml": self.CARGO.format(v="1.3.0")})
        self.assertTrue(any("Cargo.toml" in m and "1.3.0" in m and "1.2.0" in m for m in out), out)

    def test_pyproject_version_mismatch_fails(self):
        out = messages(GOOD, {"pyproject.toml": self.PYPROJECT.format(v="1.1.9")})
        self.assertTrue(any("pyproject.toml" in m for m in out), out)

    def test_package_json_version_mismatch_fails(self):
        out = messages(GOOD, {"package.json": json.dumps({"name": "x", "version": "2.0.0"})})
        self.assertTrue(any("package.json" in m for m in out), out)

    def test_a_manifest_with_only_unreleased_fails(self):
        out = messages("## [Unreleased]\n", {"pyproject.toml": self.PYPROJECT.format(v="0.1.0")})
        self.assertTrue(any("no released section" in m for m in out), out)

    def test_a_dynamic_or_workspace_version_is_not_compared(self):
        manifests = {
            "pyproject.toml": '[project]\nname = "x"\ndynamic = ["version"]\n',
            "Cargo.toml": '[package]\nname = "x"\nversion.workspace = true\n',
        }
        self.assertEqual(messages(GOOD, manifests), [])

    def test_an_unparseable_manifest_fails(self):
        out = messages(GOOD, {"Cargo.toml": "[package\n"})
        self.assertTrue(any("Cargo.toml" in m and "cannot read" in m for m in out), out)


def git(root: Path, *args: str) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, env=env)


class MainTests(unittest.TestCase):
    def repo(self, tree: dict[str, str]) -> Path:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        git(root, "init", "-q")
        for rel, body in tree.items():
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text(body, encoding="utf-8")
        git(root, "add", "-A")
        return root

    def run_main(self, root: Path) -> tuple[int, str]:
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = cc.main(["--root", str(root)])
        return code, err.getvalue()

    def test_only_tracked_changelogs_are_checked(self):
        root = self.repo({"a/CHANGELOG.md": GOOD})
        (root / "b").mkdir()
        (root / "b" / "CHANGELOG.md").write_text("## broken\n", encoding="utf-8")
        self.assertEqual(self.run_main(root), (0, ""))

    def test_a_bad_tracked_changelog_exits_1_and_is_named(self):
        root = self.repo({"a/CHANGELOG.md": GOOD, "b/CHANGELOG.md": "## broken\n"})
        code, err = self.run_main(root)
        self.assertEqual(code, 1)
        self.assertIn("b/CHANGELOG.md:1:", err)

    def test_not_a_git_checkout_exits_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            # A TMPDIR inside a checkout must not let git find that checkout.
            with mock.patch.dict(os.environ, {"GIT_CEILING_DIRECTORIES": str(Path(tmp).parent)}):
                code, err = self.run_main(Path(tmp))
        self.assertEqual(code, 2)
        self.assertIn("changelog_check:", err)


class RepositoryTests(unittest.TestCase):
    def test_the_repository_changelogs_pass(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = cc.main(["--root", str(REPO)])
        self.assertEqual(code, 0, err.getvalue())


if __name__ == "__main__":
    unittest.main()
