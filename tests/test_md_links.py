"""scripts/md_links.py checks the repo's tracked Markdown.

`backlinks` fails on any README.md below the root that has no link resolving to
the root README.md (CLAUDE.md, *Artifacts and versioning*); `relative` fails on
any relative link whose target is not a tracked file or directory. Each case
builds a throwaway git repository, so only tracked files are seen, exactly as in
the repo.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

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

    def test_footnote_definitions_are_not_links(self) -> None:
        text = "Text[^1].\n\n[^1]: See the paper.\n[ref]: real.md\n"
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

    def test_a_vendored_readme_needs_no_backlink(self) -> None:
        tree = GitTree(self)
        tree.write("README.md", "# root\n")
        tree.write("tools/a/README.md", "# a\n\nno link here\n")
        tree.write("tools/a/VENDORED.md", "# Vendored\n")
        tree.write("tools/b/README.md", "# b\n\nno link here\n")
        code, out = tree.run("backlinks")
        self.assertEqual(code, 1)
        self.assertNotIn("tools/a/README.md", out)
        self.assertIn("tools/b/README.md", out)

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
            # A TMPDIR inside a checkout must not let git find that checkout.
            ceiling = {"GIT_CEILING_DIRECTORIES": str(Path(tmp).parent)}
            err = io.StringIO()
            with mock.patch.dict(os.environ, ceiling), contextlib.redirect_stderr(err):
                code = ml.main(["--root", tmp, "backlinks"])
        self.assertEqual(code, 2)
        self.assertIn("md_links:", err.getvalue())

    def test_root_below_the_top_of_a_checkout_is_a_usage_error(self) -> None:
        tree = GitTree(self)
        tree.write("README.md", "# root\n")
        tree.write("tools/a/README.md", "# a\n\nno link here\n")
        for check in ("backlinks", "relative"):
            err = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                code = ml.main(["--root", str(tree.root / "tools"), check])
            self.assertEqual(code, 2, check)
            self.assertIn("is not the top of a git checkout", err.getvalue())


class RelativeLinksTest(unittest.TestCase):
    def tree(self) -> GitTree:
        tree = GitTree(self)
        tree.write("README.md", "# root\n")
        tree.write("docs/guide.md", "# guide\n\n## Setup\n")
        tree.write("docs/my notes.md", "# notes\n")
        tree.write("tools/a/main.py", "print()\n")
        return tree

    def test_existing_files_and_dirs_pass(self) -> None:
        tree = self.tree()
        tree.write(
            "tools/a/README.md",
            "[guide](../../docs/guide.md) [dir](../../docs/) [dir2](../a) [src](main.py)\n"
            "[root-abs](/docs/guide.md) [spaced](<../../docs/my notes.md>) "
            "[encoded](../../docs/my%20notes.md)\n",
        )
        code, out = tree.run("relative")
        self.assertEqual(code, 0, out)

    def test_external_and_anchor_only_links_are_ignored(self) -> None:
        tree = self.tree()
        tree.write(
            "docs/links.md",
            "[w](https://example.com/missing.md) [h](http://x/y) [m](mailto:a@b.c)\n"
            "[p](//cdn.example.com/x.js) [anchor](#setup)\n",
        )
        code, out = tree.run("relative")
        self.assertEqual(code, 0, out)

    def test_fragment_and_query_are_stripped(self) -> None:
        tree = self.tree()
        tree.write("docs/links.md", "[s](guide.md#setup) [q](guide.md?plain=1#L3)\n")
        code, out = tree.run("relative")
        self.assertEqual(code, 0, out)

    def test_fragment_does_not_rescue_a_missing_file(self) -> None:
        tree = self.tree()
        tree.write("docs/links.md", "[s](gone.md#setup)\n")
        code, out = tree.run("relative")
        self.assertEqual(code, 1)
        self.assertIn("docs/links.md:1: gone.md#setup (does not exist)", out)

    def test_every_broken_link_is_listed_with_its_line(self) -> None:
        tree = self.tree()
        tree.write("docs/a.md", "# a\n\n[x](missing.md)\n[d](nodir/)\n")
        tree.write("tools/a/README.md", "[r][ref]\n\n[ref]: ../../DISCLAIMER.md\n")
        code, out = tree.run("relative")
        self.assertEqual(code, 1)
        self.assertIn("3 broken relative link(s)", out)
        self.assertIn("docs/a.md:3: missing.md (does not exist)", out)
        self.assertIn("docs/a.md:4: nodir/ (does not exist)", out)
        self.assertIn("tools/a/README.md:3: ../../DISCLAIMER.md (does not exist)", out)

    def test_link_escaping_the_repository_is_broken(self) -> None:
        tree = self.tree()
        tree.write("docs/a.md", "[out](../../outside.md)\n")
        code, out = tree.run("relative")
        self.assertEqual(code, 1)
        self.assertIn("docs/a.md:1: ../../outside.md (outside the repository)", out)

    def test_untracked_target_is_broken(self) -> None:
        tree = self.tree()
        tree.write("docs/local.md", "# only here\n", track=False)
        tree.write("docs/a.md", "[l](local.md)\n")
        code, out = tree.run("relative")
        self.assertEqual(code, 1)
        self.assertIn("docs/a.md:1: local.md (not tracked by git)", out)

    def test_links_in_code_and_excluded_files_are_ignored(self) -> None:
        tree = self.tree()
        tree.write("docs/a.md", "```\n[x](missing.md)\n```\nsee `[y](gone.md)`\n")
        tree.write("generated/report.md", "[z](missing.md)\n")
        tree.write(".claude/notes.md", "[z](missing.md)\n")
        code, out = tree.run("relative")
        self.assertEqual(code, 0, out)

    def test_files_with_their_own_link_space_are_ignored(self) -> None:
        tree = self.tree()
        tree.write("tools/govern/site/content/docs/index.md", "[q](/docs/queue/)\n")
        tree.write("tools/govern/test/fixtures/SKILL.old.md", "[p](PEERS.md)\n")
        code, out = tree.run("relative")
        self.assertEqual(code, 0, out)

    def test_excluded_path_matches_whole_directories_only(self) -> None:
        tree = self.tree()
        tree.write("tools/govern/site/content-notes.md", "[q](/docs/queue/)\n")
        code, out = tree.run("relative")
        self.assertEqual(code, 1, out)
        self.assertIn("tools/govern/site/content-notes.md:1: /docs/queue/", out)


class RepoLinksTest(unittest.TestCase):
    def test_every_excluded_path_exists_and_states_its_reason(self) -> None:
        for prefix, reason in ml.EXCLUDED_PATHS:
            self.assertTrue((REPO / prefix).is_dir(), f"stale EXCLUDED_PATHS entry: {prefix}")
            self.assertTrue(reason.strip(), prefix)

    def test_this_repository_has_every_backlink(self) -> None:
        self.assertEqual(ml.missing_backlinks(REPO), [])

    def test_this_repository_has_no_broken_relative_link(self) -> None:
        self.assertEqual([str(b) for b in ml.broken_links(REPO)], [])


if __name__ == "__main__":
    unittest.main()
