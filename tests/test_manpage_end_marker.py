"""Every tool's manpage block ends at a line that is only the end marker.

st-man and the registry stop reading a block at the first line matching
`MANPAGE\\s*<<<`. A prose line that quotes the marker (for example
"MANPAGE >>> ... MANPAGE <<<") ends the block there, so every section after it
is silently dropped from `st-man TOOL`, `--help` and the registry.
"""

from __future__ import annotations

import unittest
from pathlib import Path

from super_tools.registry import (
    END_RE,
    START_RE,
    _find_manpage,
    _manpage_text,
    _parse_sections,
    _strip_comment_leader,
    discover_tools,
)

ROOT = Path(__file__).resolve().parents[1]


def terminating_line(path: Path) -> str | None:
    """The line st-man treats as the end of PATH's first manpage block."""
    in_block = False
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if START_RE.search(raw) and not in_block:
            in_block = True
            continue
        if in_block and END_RE.search(raw):
            return _strip_comment_leader(raw).strip()
    return None


class ManpageEndMarkerTest(unittest.TestCase):
    def test_every_block_ends_at_a_bare_end_marker(self) -> None:
        offenders = []
        for spec in discover_tools(root=ROOT):
            path = _find_manpage(ROOT, spec.name)
            if path is None:
                continue
            end = terminating_line(path)
            if end != "MANPAGE <<<":
                offenders.append(f"{path.relative_to(ROOT)}: block ends at {end!r}")
        self.assertEqual(offenders, [])

    def test_st_man_manpage_keeps_its_sections_after_description(self) -> None:
        sections = _parse_sections(_manpage_text(ROOT / "bin" / "st-man"))
        for name in ("OPTIONS", "EXAMPLES", "EXIT STATUS", "KEYWORDS", "SEE ALSO"):
            with self.subTest(section=name):
                self.assertIn(name, sections)


if __name__ == "__main__":
    unittest.main()
