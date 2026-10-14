"""Every tool's manpage has exactly one source.

st-man renders the FIRST file holding a MANPAGE block, searched in the order
bin/<tool>, tools/<tool>/main.py, tools/<tool>/index.mjs, tools/<tool>/src/main.rs.
A second block further down that list is never rendered, so it drifts silently
from the one users see. At most one of those files may carry a block (st-man
--check, run by `make conform`, enforces that at least one does).
"""

import re
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
START = re.compile(r"MANPAGE\s*>>>")  # same pattern as bin/st-man's START


def search_path(tool: str) -> list[Path]:
    """The files st-man's _man_file inspects for TOOL, in its order."""
    return [REPO / "bin" / tool,
            REPO / "tools" / tool / "main.py",
            REPO / "tools" / tool / "index.mjs",
            REPO / "tools" / tool / "src" / "main.rs"]


def tools() -> list[str]:
    """Tool names = executable files in bin/, as st-man's _tools defines them."""
    return sorted(p.name for p in (REPO / "bin").iterdir()
                  if p.is_file() and p.stat().st_mode & 0o111)


class ManpageSingleSourceTests(unittest.TestCase):
    def test_at_most_one_file_carries_a_manpage_block(self):
        names = tools()
        self.assertIn("docray-html", names)
        for tool in names:
            with self.subTest(tool=tool):
                holders = [str(p.relative_to(REPO)) for p in search_path(tool)
                           if p.is_file() and START.search(
                               p.read_text(encoding="utf-8", errors="replace"))]
                self.assertLessEqual(len(holders), 1, holders)


if __name__ == "__main__":
    unittest.main()
