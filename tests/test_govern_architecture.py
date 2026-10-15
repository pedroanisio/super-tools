"""scripts/govern_architecture.py: the govern architecture document and its one-frame 4K scene.

The scene tests need sr_core (pip install sr-core, or PYTHONPATH at an sr-core checkout); without it they are
skipped with that reason, and the tests that need no SDK still run.
"""

import importlib.util
import io
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("govern_architecture", ROOT / "scripts" / "govern_architecture.py")
ga = importlib.util.module_from_spec(spec)
sys.modules["govern_architecture"] = ga  # dataclasses resolve their module through sys.modules
spec.loader.exec_module(ga)

HAS_SDK = importlib.util.find_spec("sr_core") is not None


class DocumentTest(unittest.TestCase):
    def test_every_lib_module_is_named_in_the_document(self):
        doc = (ROOT / "tools" / "govern" / "ARCHITECTURE.md").read_text()
        modules = sorted(p.name for p in (ROOT / "tools" / "govern" / "lib").glob("*.ts"))
        self.assertEqual([m for m in modules if m not in doc], [])

    def test_every_subsystem_card_is_in_the_document(self):
        doc = (ROOT / "tools" / "govern" / "ARCHITECTURE.md").read_text()
        for card in ga.SUBSYSTEMS:
            self.assertIn(f"| {card.title} |", doc)

    def test_both_servers_are_documented(self):
        doc = (ROOT / "tools" / "govern" / "ARCHITECTURE.md").read_text()
        self.assertIn("## Servers", doc)
        for heading in ("### `govern remote serve`", "### `govern event-listen`"):
            self.assertIn(heading, doc)

    def test_every_front_door_has_an_actor_level_with_it(self):
        self.assertEqual(sorted(ga.DOOR_ROWS), sorted(c.key for c in ga.DOORS))
        self.assertEqual(sorted(ga.ACTOR_ROWS), sorted(c.key for c in ga.ACTORS))
        entering = {row for row, kind, *_ in ga.LINKS if kind in ("in", "both")}
        for key, (first, last) in ga.DOOR_ROWS.items():
            rows = set(range(first, last + 1))
            self.assertTrue(rows & entering, f"no actor arrow enters door {key}")
            self.assertTrue(any(rows & set(range(a, b + 1)) for a, b in ga.ACTOR_ROWS.values()),
                            f"no actor sits level with door {key}")

    def test_the_dispatch_row_has_no_door_in_its_way(self):
        door_rows = {r for first, last in ga.DOOR_ROWS.values() for r in range(first, last + 1)}
        for row, kind, *_ in ga.LINKS:
            if kind == "out":
                self.assertNotIn(row, door_rows)

    def test_every_token_sink_in_the_frame_is_in_the_document(self):
        doc = (ROOT / "tools" / "govern" / "ARCHITECTURE.md").read_text()
        self.assertIn("## How govern keeps token use low", doc)
        for sink, _, _ in ga.TOKENS:
            self.assertIn(f"| {sink} |", doc)

    def test_lane_examples_sit_on_stages_of_the_drawn_process(self):
        for _, stage in ga.LANE_EXAMPLES:
            self.assertIn(stage, ga.DEV_STAGES)

    def test_every_card_colour_is_explained_by_the_legend(self):
        legend = {color for kind, color, _ in ga.LEGEND if kind == "swatch"}
        used = {c.color for c in ga.ACTORS + ga.DOORS + ga.SUBSYSTEMS}
        self.assertEqual(used - legend, set())

    def test_png_size_rejects_non_png(self):
        with tempfile.TemporaryDirectory() as d:
            bogus = Path(d) / "x.png"
            bogus.write_bytes(b"not a png at all, just bytes")
            with self.assertRaisesRegex(ga.BuildError, "not a PNG"):
                ga.png_size(bogus)

    def test_failing_engine_is_a_build_error(self):
        with self.assertRaisesRegex(ga.BuildError, "exited 1"):
            ga.run_engine("false")


@unittest.skipUnless(HAS_SDK, "sr_core is not importable: pip install sr-core")
class SceneTest(unittest.TestCase):
    def test_scene_checks_clean_at_4k(self):
        scene = ga.build()
        self.assertEqual(scene.check(), [])
        xml = scene.to_bytes(layout="pretty").decode()
        self.assertIn('width="3840"', xml)
        self.assertIn('height="2160"', xml)

    def test_scene_only_writes_private_files(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "out"
            self.assertEqual(ga.main(["--scene-only", "--out", str(out)]), 0)
            self.assertEqual((out / "govern-architecture.scene.xml").stat().st_mode & 0o777, 0o600)
            self.assertEqual(out.stat().st_mode & 0o777, 0o700)

    def test_missing_font_fails_with_exit_1(self):
        with tempfile.TemporaryDirectory() as d, redirect_stderr(io.StringIO()) as err:
            self.assertEqual(ga.main(["--scene-only", "--font-dir", d, "--out", str(Path(d) / "o")]), 1)
        self.assertIn("font not found", err.getvalue())

    def test_missing_engine_fails_with_exit_1(self):
        with tempfile.TemporaryDirectory() as d, redirect_stderr(io.StringIO()) as err:
            self.assertEqual(ga.main(["--engine", "", "--out", d]), 1)
        self.assertIn("no scene-render engine", err.getvalue())


if __name__ == "__main__":
    unittest.main()
