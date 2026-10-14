"""Every tool's manpage NAME section is exactly one `tool — summary` line.

st-man --list, the registry (ToolSpec.summary) and the README tool index all
read only the first line of NAME, so a wrapped NAME silently truncates the
summary everywhere it is shown.
"""

from __future__ import annotations

import unittest
from pathlib import Path

from super_tools.registry import (
    _find_manpage,
    _manpage_text,
    _parse_sections,
    discover_tools,
)

ROOT = Path(__file__).resolve().parents[1]


def name_lines(sections: dict[str, list[str]]) -> list[str]:
    return [line.strip() for line in sections.get("NAME", []) if line.strip()]


class ManpageNameLineTest(unittest.TestCase):
    def test_every_tool_name_section_is_one_line(self) -> None:
        offenders = []
        for spec in discover_tools(root=ROOT):
            path = _find_manpage(ROOT, spec.name)
            if path is None:
                continue
            lines = name_lines(_parse_sections(_manpage_text(path)))
            if len(lines) != 1:
                offenders.append(f"{path.relative_to(ROOT)}: NAME has {len(lines)} lines")
        self.assertEqual(offenders, [])

    def test_wrapped_name_is_detected(self) -> None:
        sections = _parse_sections(
            ["NAME", "    tool — a summary that", "    wraps onto a second line", "SYNOPSIS", "    tool"]
        )
        self.assertEqual(len(name_lines(sections)), 2)


if __name__ == "__main__":
    unittest.main()
