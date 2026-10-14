"""bin/repo's manpage states where plans live and the plugin discovery order
the way tools/repo implements them (docs/architecture.md, src/plugin/mod.rs).
"""

from __future__ import annotations

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MANPAGE = (ROOT / "bin" / "repo").read_text(encoding="utf-8")
PROSE = " ".join(line.lstrip("#").strip() for line in MANPAGE.splitlines())


class RepoManpageTest(unittest.TestCase):
    def test_plans_live_in_repo_storage(self) -> None:
        self.assertIn("plans in `.repo/storage/`", PROSE)
        self.assertNotIn("`_docs/` tree for plans", PROSE)

    def test_plugin_discovery_order(self) -> None:
        sources = ["`.repo/plugins/`", "`extra_paths`", "`$REPO_PLUGIN_PATH`", "`$PATH`"]
        positions = [PROSE.find(s) for s in sources]
        self.assertNotIn(-1, positions, dict(zip(sources, positions)))
        self.assertEqual(positions, sorted(positions))


if __name__ == "__main__":
    unittest.main()
