"""Offline CLI status regressions, discovered by make test."""
import contextlib
import importlib.util
import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType
from unittest import mock

PATH = Path(__file__).with_name("main.py")


def load_tool():
    whisper = ModuleType("faster_whisper")
    whisper.WhisperModel = mock.Mock()
    spec = importlib.util.spec_from_file_location("transcribe_status_test", PATH)
    module = importlib.util.module_from_spec(spec)
    with mock.patch.dict(sys.modules, {"faster_whisper": whisper, spec.name: module}):
        spec.loader.exec_module(module)
    return module


class ExitStatusTests(unittest.TestCase):
    def setUp(self):
        self.tool = load_tool()
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stdout = self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
        self.tmp = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.out = self.tmp / "out"

    def run_main(self, args):
        with mock.patch.object(sys, "argv", [str(PATH), *args]):
            return self.tool.main()

    def test_usage_errors_before_work(self):
        for args in (["input.wav", "--unknown"], [], ["input.wav", "--device", "bad"],
                     ["input.wav", "--formats", "bad"]):
            with self.subTest(args=args), mock.patch.object(self.tool, "expand_inputs") as expand:
                try:
                    rc = self.run_main([*args, "-o", str(self.out)])
                except SystemExit as exc:
                    rc = exc.code
                self.assertEqual(rc, 2)
                expand.assert_not_called()
                self.tool.WhisperModel.assert_not_called()
                self.assertFalse(self.out.exists())
                self.assertEqual(self.stdout.getvalue(), "")

    def test_usage_without_optional_dependencies(self):
        for args in (["input.wav", "--unknown"], []):
            proc = subprocess.run([sys.executable, "-S", str(PATH), *args],
                                  capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 2, proc.stderr)
            self.assertEqual(proc.stdout, "")

    def test_no_matching_inputs_exits_3(self):
        self.assertEqual(self.run_main([str(self.tmp), "-o", str(self.out)]), 3)
        self.tool.WhisperModel.assert_not_called()
        self.assertFalse(self.out.exists())

    def test_failed_input_exits_3(self):
        audio = self.tmp / "audio.wav"
        audio.touch()
        with mock.patch.object(self.tool, "process_file", side_effect=RuntimeError("decode failed")):
            self.assertEqual(self.run_main([str(audio), "--session-id", "test"]), 3)
        self.assertEqual(list(self.tmp.iterdir()), [audio])

    def test_success_exits_0_and_interrupt_exits_130(self):
        audio = self.tmp / "audio.wav"
        audio.touch()
        with mock.patch.object(self.tool, "process_file") as process:
            self.assertEqual(self.run_main([str(audio)]), 0)
            process.side_effect = KeyboardInterrupt
            self.assertEqual(self.run_main([str(audio)]), 130)


if __name__ == "__main__":
    unittest.main()
