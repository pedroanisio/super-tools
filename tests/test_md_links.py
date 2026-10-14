"""scripts/md_links.py checks the repo's tracked Markdown.

`backlinks` fails on any README.md below the root that has no link resolving to
the root README.md (CLAUDE.md, *Artifacts and versioning*). Each case builds a
throwaway git repository, so only tracked files are seen, exactly as in the repo.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "md_links.py"


def load_module():
    spec = importlib.util.spec_from_file_location("md_links", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve annotations through it
    spec.loader.exec_module(module)
    return module


ml = load_module()


class GitTree:
    """A temporary git repository whose files are all tracked."""

    def __init__(self, test: unittest.TestCase) -> None:
        tmp = tempfile.TemporaryDirectory()
        test.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)

    def write(self, rel: str, text: str = "", track: bool = True) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        if track:
            subprocess.run(["git", "-C", str(self.root), "add", "-f", rel], check=True)

    def run(self, *argv: str) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = ml.main(["--root", str(self.root), *argv])
        return code, out.getvalue()


class ExtractLinksTest(unittest.TestCase):
    def targets(self, text: str) -> list[str]:
        return [link.target for link in ml.extract_links(text)]

    def test_inline_image_and_reference_links(self) -> None:
        text = "[a](x.md) and ![img](pic.png \"title\")\n\n[ref]: ../y.md\n"
        self.assertEqual(self.targets(text), ["x.md", "pic.png", "../y.md"])

    def test_angle_bracket_target_and_nested_brackets(self) -> None:
        self.assertEqual(self.targets("[see [this]](<a b.md>)"), ["a b.md"])

    def test_links_inside_code_are_ignored(self) -> None:
        text = "```\n[a](fenced.md)\n```\n~~~sh\n[b](tilde.md)\n~~~\nuse `[c](span.md)` here\n[d](real.md)\n"
        self.assertEqual(self.targets(text), ["real.md"])

    def test_line_numbers_are_reported(self) -> None:
        links = ml.extract_links("# t\n\ntext [a](one.md)\n")
        self.assertEqual([(link.line, link.target) for link in links], [(3, "one.md")])


class BacklinksTest(unittest.TestCase):
    def test_passes_when_every_sub_readme_links_to_root(self) -> None:
        tree = GitTree(self)
        tree.write("README.md", "# root\n")
        tree.write("tools/a/README.md", "# a\n\nPart of [super-tools](../../README.md).\n")
        tree.write("docs/README.md", "# d\n\n[root][r]\n\n[r]: ../README.md#top\n")
        code, out = tree.run("backlinks")
        self.assertEqual(code, 0, out)

    def test_lists_every_readme_missing_a_backlink(self) -> None:
        tree = GitTree(self)
        tree.write("README.md", "# root\n")
        tree.write("tools/a/README.md", "# a\n\nno link here\n")
        tree.write("frontend/README.md", "# f\n\n[other](../tools/a/README.md)\n")
        code, out = tree.run("backlinks")
        self.assertEqual(code, 1)
        self.assertIn("tools/a/README.md (link to ../../README.md)", out)
        self.assertIn("frontend/README.md (link to ../README.md)", out)

    def test_wrong_relative_depth_is_not_a_backlink(self) -> None:
        tree = GitTree(self)
        tree.write("README.md", "# root\n")
        tree.write("tools/README.md", "# tools\n\n[up](../README.md)\n")
        tree.write("tools/a/README.md", "# a\n\nPart of [super-tools](../README.md).\n")
        code, out = tree.run("backlinks")
        self.assertEqual(code, 1)
        self.assertIn("tools/a/README.md", out)
        self.assertNotIn("tools/README.md (", out)

    def test_backlink_inside_a_code_block_does_not_count(self) -> None:
        tree = GitTree(self)
        tree.write("README.md", "# root\n")
        tree.write("tools/a/README.md", "# a\n\n```md\n[super-tools](../../README.md)\n```\n")
        code, _ = tree.run("backlinks")
        self.assertEqual(code, 1)

    def test_untracked_and_excluded_readmes_are_ignored(self) -> None:
        tree = GitTree(self)
        tree.write("README.md", "# root\n")
        tree.write("tools/a/README.md", "# a\n", track=False)
        for rel in (
            ".claude/x/README.md",
            "_tmp/README.md",
            "generated/README.md",
            "var/README.md",
            "tools/b/node_modules/pkg/README.md",
            ".venv/lib/README.md",
        ):
            tree.write(rel, "# no backlink\n")
        code, out = tree.run("backlinks")
        self.assertEqual(code, 0, out)

    def test_not_a_git_repository_is_a_usage_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                code = ml.main(["--root", tmp, "backlinks"])
        self.assertEqual(code, 2)
        self.assertIn("md_links:", err.getvalue())


class RepoBacklinksTest(unittest.TestCase):
    def test_this_repository_has_every_backlink(self) -> None:
        self.assertEqual(ml.missing_backlinks(REPO), [])


if __name__ == "__main__":
    unittest.main()
