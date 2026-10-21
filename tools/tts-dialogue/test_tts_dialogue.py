#!/usr/bin/env python3
"""Offline exit-status regressions, discovered by make test-selftests."""
import builtins
import contextlib
import importlib.util
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "src"))
from ttsdialogue import cli

spec = importlib.util.spec_from_file_location("tts_entry", HERE / "main.py")
entry = importlib.util.module_from_spec(spec)
spec.loader.exec_module(entry)


class ExitStatus(unittest.TestCase):
    def test_usage_exits_2_without_processing(self):
        for argv in (["--unknown"], [], ["--engine", "invalid"], ["--output"]):
            with self.subTest(argv=argv), mock.patch.object(cli, "load_script") as load, \
                    mock.patch.object(cli, "render") as render, \
                    mock.patch("subprocess.run") as subprocess_run, \
                    contextlib.redirect_stderr(io.StringIO()):
                try:
                    code = cli.main(argv)
                except SystemExit as exc:
                    code = exc.code
                self.assertEqual(code, 2)
                load.assert_not_called()
                render.assert_not_called()
                subprocess_run.assert_not_called()

    def test_strict_warnings_exit_3_without_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "script.txt"
            script.write_text("[a]: hello {bogus}x{/bogus}.\n")
            for flags in ([], ["--dry-run"]):
                with self.subTest(flags=flags), mock.patch("subprocess.run") as run:
                    self.assertEqual(cli.main([str(script), "--strict", *flags]), 3)
                    run.assert_not_called()
                    self.assertEqual(list(Path(tmp).iterdir()), [script])

    def test_package_import_failure_exits_3(self):
        real_import = builtins.__import__

        def importing(name, *args, **kwargs):
            if name == "ttsdialogue.cli":
                raise ImportError("offline missing package")
            return real_import(name, *args, **kwargs)

        with mock.patch("builtins.__import__", side_effect=importing), \
                mock.patch("subprocess.run") as run, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(entry.main(), 3)
            self.assertIn("cannot import", err.getvalue())
            run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
