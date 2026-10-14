"""`make help` is derived from the Makefile's `## target: description` comments.

The comment above each target is the single source for its description, so the
help listing cannot drift from the targets the Makefile actually defines.
"""

import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MAKEFILE = ROOT / "Makefile"
DOC_RE = re.compile(r"^## ([a-z][a-z0-9-]*): (\S.*)$")
HELP_RE = re.compile(r"^  make ([a-z][a-z0-9-]*) +(\S.*)$")
TARGET_RE = re.compile(r"^([a-z][a-z0-9-]*):(?!=)")


def documented_targets(text: str) -> list[tuple[str, str]]:
    return [(m[1], m[2]) for line in text.splitlines() if (m := DOC_RE.match(line))]


def phony_targets(text: str) -> list[str]:
    m = re.search(r"^\.PHONY:(.*)$", text, re.M)
    if m is None:
        raise AssertionError("Makefile has no .PHONY line")
    return m.group(1).split()


def run_help(makefile: Path) -> list[tuple[str, str]]:
    out = subprocess.run(
        ["make", "-s", "-f", str(makefile), "help"],
        cwd=makefile.parent,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    rows = []
    for line in out.splitlines():
        m = HELP_RE.match(line)
        if m:
            rows.append((m[1], m[2]))
    return rows


class MakeHelpTests(unittest.TestCase):
    def setUp(self) -> None:
        self.text = MAKEFILE.read_text(encoding="utf-8")

    def test_every_phony_target_has_a_doc_comment(self):
        documented = {name for name, _ in documented_targets(self.text)}
        missing = [t for t in phony_targets(self.text) if t not in documented]
        self.assertEqual(missing, [], "phony targets without a `## target: text` comment")

    def test_each_doc_comment_sits_directly_above_its_target(self):
        lines = self.text.splitlines()
        for i, line in enumerate(lines):
            m = DOC_RE.match(line)
            if not m:
                continue
            j = i + 1
            while j < len(lines) and lines[j].startswith("#"):
                j += 1
            self.assertLess(j, len(lines), f"`## {m[1]}:` is the last line")
            target = TARGET_RE.match(lines[j])
            self.assertIsNotNone(target, f"`## {m[1]}:` is not followed by a target line")
            self.assertEqual(target[1], m[1], f"`## {m[1]}:` documents `{target[1]}:`")

    def test_help_lists_exactly_the_documented_targets_in_order(self):
        self.assertEqual(run_help(MAKEFILE), documented_targets(self.text))

    def test_help_picks_up_a_newly_documented_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / "Makefile"
            copy.write_text(
                self.text + "\n## zz-new: a target added after the fact\nzz-new:\n\techo new\n",
                encoding="utf-8",
            )
            rows = run_help(copy)
        self.assertIn(("zz-new", "a target added after the fact"), rows)


if __name__ == "__main__":
    unittest.main()
