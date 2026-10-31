"""scripts/readme_sync.py fills the README's generated blocks from the repo.

The tree, the tool index and the make-target list are derived from the tracked
files, the tools' embedded manpages and the Makefile's `## target:` comments, and
`--check` fails when the committed README no longer matches them.
"""

import contextlib
import importlib.util
import io
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "readme_sync.py"


def load_module():
    spec = importlib.util.spec_from_file_location("readme_sync", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


rs = load_module()

TOOL = """#!/usr/bin/env sh
# MANPAGE >>>
# NAME
#     {name} — {summary}
# SYNOPSIS
#     {name} ARG
# MANPAGE <<<
echo ran
"""

MAKEFILE = """# fixture
## check: the gate
check: lint
\techo ok

## lint: run the linters
lint:
\techo lint
"""


def block(name: str, body: str) -> str:
    return f"{rs.begin_marker(name)}\n{body}\n{rs.end_marker(name)}"


def stale_readme() -> str:
    return "\n\n".join(
        ["# fixture", block("tree", "old tree"), block("tools", "old tools"),
         block("make-targets", "old targets"), "tail text"]
    ) + "\n"


def git(root: Path, *args: str) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, env=env)


def make_repo(test: unittest.TestCase, tree: dict[str, str]) -> Path:
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    root = Path(tmp.name)
    git(root, "init", "-q")
    for rel, body in tree.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
        if rel.startswith("bin/"):
            path.chmod(path.stat().st_mode | stat.S_IXUSR)
    git(root, "add", "-A")
    return root


class TopLevelEntriesTests(unittest.TestCase):
    def test_dirs_get_a_slash_dotfiles_and_untracked_are_left_out(self):
        root = make_repo(self, {"bin/a": "x", "lib/sub/b.sh": "x", "Makefile": "x", ".gitignore": "x"})
        (root / "untracked.txt").write_text("x", encoding="utf-8")
        self.assertEqual(rs.top_level_entries(root), ["Makefile", "bin/", "lib/"])

    def test_not_a_git_checkout_is_a_typed_error(self):
        # The ceiling stops git's upward search at the temp dir's parent, so
        # the result does not depend on whether TMPDIR sits inside a checkout.
        with tempfile.TemporaryDirectory() as tmp:
            ceiling = {"GIT_CEILING_DIRECTORIES": str(Path(tmp).resolve().parent)}
            with mock.patch.dict(os.environ, ceiling):
                with self.assertRaisesRegex(rs.ReadmeSyncError, "cannot list tracked files"):
                    rs.top_level_entries(Path(tmp))

    def test_a_subdirectory_of_a_checkout_is_a_typed_error(self):
        root = make_repo(self, {"sub/a.txt": "x", "Makefile": "x"})
        with self.assertRaisesRegex(rs.ReadmeSyncError, "not the top of a git checkout"):
            rs.top_level_entries(root / "sub")


class RenderTreeTests(unittest.TestCase):
    DESC = {"bin/": "tools on PATH", "Makefile": "the gate", "lib/": "shared helpers"}

    def test_follows_description_order_and_aligns_comments(self):
        out = rs.render_tree(["Makefile", "bin/", "lib/"], self.DESC)
        self.assertEqual(
            out,
            "```text\nsuper-tools/\n"
            "  bin/      # tools on PATH\n"
            "  Makefile  # the gate\n"
            "  lib/      # shared helpers\n"
            "```",
        )

    def test_an_undescribed_entry_fails_and_is_named(self):
        with self.assertRaisesRegex(rs.ReadmeSyncError, "newdir/"):
            rs.render_tree(["Makefile", "bin/", "lib/", "newdir/"], self.DESC)

    def test_a_description_for_an_untracked_entry_fails(self):
        with self.assertRaisesRegex(rs.ReadmeSyncError, "lib/"):
            rs.render_tree(["Makefile", "bin/"], self.DESC)


class RenderToolsTests(unittest.TestCase):
    def spec(self, name: str, summary: str):
        return rs.ToolSpec(name=name, summary=summary, needs="binary: python3; credential: none; service: none")

    def test_one_row_per_tool_with_pipes_escaped(self):
        out = rs.render_tools({"a-tool": self.spec("a-tool", "does x | y")})
        self.assertEqual(
            out, "| tool | summary | needs |\n| --- | --- | --- |\n| `a-tool` | does x \\| y | binary: python3; credential: none; service: none |"
        )

    def test_a_tool_without_a_summary_fails(self):
        with self.assertRaisesRegex(rs.ReadmeSyncError, "a-tool"):
            rs.render_tools({"a-tool": self.spec("a-tool", "")})

    def test_a_name_line_naming_another_tool_fails(self):
        with self.assertRaisesRegex(rs.ReadmeSyncError, "b-tool"):
            rs.render_tools({"a-tool": self.spec("b-tool", "summary")})

    def test_no_tools_fails(self):
        with self.assertRaises(rs.ReadmeSyncError):
            rs.render_tools({})


class RenderMakeTargetsTests(unittest.TestCase):
    def test_lists_documented_targets_in_file_order(self):
        self.assertEqual(
            rs.render_make_targets(MAKEFILE),
            "| target | what it does |\n| --- | --- |\n"
            "| `make check` | the gate |\n| `make lint` | run the linters |",
        )

    def test_a_makefile_without_doc_comments_fails(self):
        with self.assertRaises(rs.ReadmeSyncError):
            rs.render_make_targets("all:\n\techo\n")


class ReplaceBlockTests(unittest.TestCase):
    def test_replaces_only_the_block_body(self):
        text = "head\n" + block("tree", "old\nlines") + "\ntail\n"
        self.assertEqual(
            rs.replace_block(text, "tree", "new"), "head\n" + block("tree", "new") + "\ntail\n"
        )

    def test_missing_markers_fail(self):
        with self.assertRaisesRegex(rs.ReadmeSyncError, "tree"):
            rs.replace_block("no markers here\n", "tree", "new")

    def test_duplicated_markers_fail(self):
        text = block("tree", "a") + "\n" + block("tree", "b") + "\n"
        with self.assertRaises(rs.ReadmeSyncError):
            rs.replace_block(text, "tree", "new")

    def test_end_before_begin_fails(self):
        text = rs.end_marker("tree") + "\nx\n" + rs.begin_marker("tree") + "\n"
        with self.assertRaises(rs.ReadmeSyncError):
            rs.replace_block(text, "tree", "new")


class MainTests(unittest.TestCase):
    """End to end over a throwaway git repo whose top level matches TREE_DESCRIPTIONS."""

    def fixture_repo(self) -> Path:
        tree = {}
        for entry in rs.TREE_DESCRIPTIONS:
            tree[entry + "keep" if entry.endswith("/") else entry] = "x\n"
        tree["bin/keep"] = TOOL.format(name="keep", summary="a kept tool")
        tree["bin/zz-tool"] = TOOL.format(name="zz-tool", summary="the second tool")
        tree["Makefile"] = MAKEFILE
        tree["README.md"] = stale_readme()
        return make_repo(self, tree)

    def run_main(self, *argv: str) -> tuple[int, str]:
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = rs.main(list(argv))
        return code, err.getvalue()

    def test_check_fails_on_a_stale_readme_and_leaves_it_untouched(self):
        root = self.fixture_repo()
        before = (root / "README.md").read_text(encoding="utf-8")
        code, err = self.run_main("--root", str(root), "--check")
        self.assertEqual(code, 1)
        self.assertIn("make docs", err)
        self.assertEqual((root / "README.md").read_text(encoding="utf-8"), before)

    def test_write_regenerates_then_check_passes(self):
        root = self.fixture_repo()
        self.assertEqual(self.run_main("--root", str(root))[0], 0)
        text = (root / "README.md").read_text(encoding="utf-8")
        self.assertIn("| `zz-tool` | the second tool |", text)
        self.assertIn("| `make lint` | run the linters |", text)
        self.assertIn("  bin/", text)
        self.assertTrue(text.endswith("tail text\n"))
        self.assertEqual(self.run_main("--root", str(root), "--check")[0], 0)

    def test_untracked_tools_are_not_indexed(self):
        root = self.fixture_repo()
        extra = root / "bin" / "local-only"
        extra.write_text(TOOL.format(name="local-only", summary="untracked"), encoding="utf-8")
        extra.chmod(extra.stat().st_mode | stat.S_IXUSR)
        self.run_main("--root", str(root))
        self.assertNotIn("local-only", (root / "README.md").read_text(encoding="utf-8"))

    def test_a_configuration_error_exits_2_with_the_reason(self):
        root = self.fixture_repo()
        (root / "newdir").mkdir()
        (root / "newdir" / "f").write_text("x", encoding="utf-8")
        git(root, "add", "newdir/f")
        code, err = self.run_main("--root", str(root), "--check")
        self.assertEqual(code, 2)
        self.assertIn("newdir/", err)

    def test_the_committed_readme_is_current(self):
        code, err = self.run_main("--root", str(REPO), "--check")
        self.assertEqual(code, 0, err)


if __name__ == "__main__":
    unittest.main()
