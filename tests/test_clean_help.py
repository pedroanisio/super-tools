"""Every tracked launcher must offer help without credentials or runtime dependencies."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from super_tools.registry import discover_tools

ROOT = Path(__file__).resolve().parents[1]


class CleanHelpTests(unittest.TestCase):
    def test_all_tools_help_in_a_minimal_environment(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bindir = root / "bin"
            bindir.mkdir()
            # Only manpage/bootstrap utilities: no cargo, ffmpeg, Docker, credentials,
            # Python packages, tool venvs, or running services on this PATH.
            for name in ("sh", "dirname", "basename", "sed", "awk", "cat", "grep", "find", "sort", "head", "tr", "date", "python3", "node"):
                target = shutil.which(name)
                self.assertIsNotNone(target, name)
                (bindir / name).symlink_to(target)
            env = {"HOME": tmp, "PATH": str(bindir), "LANG": "C", "ST_VAR": str(root / "var")}
            tools = discover_tools(root=ROOT)
            self.assertTrue(tools)
            for tool in tools:
                with self.subTest(tool=tool.name):
                    proc = subprocess.run([str(ROOT / "bin" / tool.name), "--help"], env=env, cwd=tmp,
                                          capture_output=True, text=True, timeout=15)
                    self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                    self.assertTrue(proc.stdout.strip(), proc.stderr)

    def test_every_tool_declares_its_needs_at_its_manpage_source(self):
        for tool in discover_tools(root=ROOT):
            with self.subTest(tool=tool.name):
                self.assertTrue(tool.needs, str(tool.manpage_path))
                for category in ("binary:", "credential:", "service:"):
                    self.assertIn(category, tool.needs)
