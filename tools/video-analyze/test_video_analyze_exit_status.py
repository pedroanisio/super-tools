"""Offline exit-status tests; optional measurement/model imports are stubbed."""
from __future__ import annotations

import contextlib
import importlib.util
import io
import sys
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch


class ExitStatusTests(unittest.TestCase):
    def setUp(self):
        names = "audio frames grid llm media motion pdf report rubric speech text timing".split()
        modules = {"numpy": ModuleType("numpy"), "va": ModuleType("va")}
        for name in names:
            modules["va." + name] = ModuleType("va." + name)
            setattr(modules["va"], name, modules["va." + name])
        class Unavailable(Exception):
            pass
        modules["va.media"].ToolMissing = Unavailable
        modules["va.media"].require = Mock()
        modules["va.llm"].LLMUnavailable = Unavailable
        modules["va.llm"].Config = lambda **kw: SimpleNamespace(**kw)
        modules["va.llm"].MAX_CORRECTIONS = 2
        modules["va.llm"].Analyst = Mock(side_effect=Unavailable("unusable key/model"))
        modules["va.speech"].promo_candidates = Mock(return_value=[])
        spec = importlib.util.spec_from_file_location("video_exit_main", Path(__file__).with_name("main.py"))
        self.m = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, modules):
            spec.loader.exec_module(self.m)
        self.m.analyse = Mock(return_value={})
        self.m.write_outputs = Mock(return_value=Path("report.md"))
        self.quiet = contextlib.ExitStack()
        self.quiet.enter_context(contextlib.redirect_stderr(io.StringIO()))
        self.quiet.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.addCleanup(self.quiet.close)

    def test_usage_errors_have_no_effects(self):
        for argv in (["--unknown"], [], [__file__, "--llm", "invalid"],
                     [__file__, "--unknown"], [__file__, "--grid", "1"]):
            with self.subTest(argv=argv), patch.object(Path, "mkdir") as mkdir:
                with self.assertRaises(SystemExit) as exc:
                    self.m.main(argv)
                self.assertEqual(exc.exception.code, 2)
                self.m.media.require.assert_not_called()
                self.m.llm.Analyst.assert_not_called()
                self.m.analyse.assert_not_called()
                self.m.write_outputs.assert_not_called()
                mkdir.assert_not_called()

    def test_missing_media_tools_exit_3(self):
        for name in ("ffmpeg", "ffprobe"):
            with self.subTest(name=name), patch.object(Path, "mkdir") as mkdir:
                self.m.media.require.side_effect = self.m.media.ToolMissing(name)
                self.assertEqual(self.m.main([__file__, "--llm", "off"]), 3)
                self.m.analyse.assert_not_called()
                mkdir.assert_not_called()

    def test_missing_key_exits_3(self):
        with patch.object(self.m.os.environ, "get", side_effect=lambda key, default=None: "" if key == "ANTROPIC_API_KEY" else default), patch.object(Path, "mkdir") as mkdir:
            self.assertEqual(self.m.main([__file__, "--llm", "on"]), 3)
            mkdir.assert_not_called()
            self.m.analyse.assert_not_called()
            self.m.llm.Analyst.assert_not_called()

    def test_unusable_model_exits_3(self):
        ns = self.m.parse_args([__file__, "--llm", "on"])
        self.assertEqual(self.m.model_stage(ns, {}, Path("unused")), 3)

    def test_dry_run_unavailable_model_exits_3(self):
        ns = self.m.parse_args([__file__, "--dry-run-llm"])
        self.assertEqual(self.m.model_stage(ns, {}, Path("unused")), 3)

    def test_auto_model_unavailable_still_succeeds(self):
        ns = self.m.parse_args([__file__])
        result = {}
        self.assertEqual(self.m.model_stage(ns, result, Path("unused")), 0)
        self.assertIn("skipped", result["llm"])


if __name__ == "__main__":
    unittest.main()
