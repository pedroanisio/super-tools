#!/usr/bin/env python3
"""Offline self-tests; run from this folder: ../../.venv/bin/python test_to_mp3.py.

Only ffmpeg is substituted, by an executable that logs argv and writes canned
bytes. All inputs, outputs, environment paths and logs live in TemporaryDirectory.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
TOOL_DIR = Path(__file__).resolve().parent
ROOT = TOOL_DIR.parent.parent
spec = importlib.util.spec_from_file_location("to_mp3_under_test", TOOL_DIR / "main.py")
assert spec is not None and spec.loader is not None
M = importlib.util.module_from_spec(spec)
spec.loader.exec_module(M)


class ToMp3Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.bin = self.base / "bin"
        self.bin.mkdir()
        self.log = self.base / "argv.jsonl"
        self.ffmpeg = self.bin / "ffmpeg"
        self.ffmpeg.write_text(
            f"#!{sys.executable}\n"
            "import json, os, pathlib, sys\n"
            "args = sys.argv[1:]\n"
            "with open(os.environ['FFMPEG_LOG'], 'a') as log:\n"
            "    log.write(json.dumps(args) + '\\n')\n"
            "src = pathlib.Path(args[args.index('-i') + 1])\n"
            "if src.stem == 'fail':\n"
            "    sys.stderr.buffer.write(b'fake codec error\\xff\\n')\n"
            "    sys.exit(7)\n"
            "print('ffmpeg chatter must be suppressed')\n"
            "pathlib.Path(args[-1]).write_bytes(b'fake MP3\\x00')\n",
            encoding="utf-8",
        )
        self.ffmpeg.chmod(0o755)
        # A closed PATH prevents accidentally invoking an installed ffmpeg.
        for name in ("sh", "dirname", "grep", "awk"):
            executable = shutil.which(name)
            self.assertIsNotNone(executable, f"launcher requires {name}")
            (self.bin / name).symlink_to(executable)
        (self.bin / "python3").symlink_to(sys.executable)
        env = {
            "PATH": str(self.bin), "HOME": str(self.base),
            "TMPDIR": str(self.base), "ST_ROOT": str(self.base),
            "ST_VAR": str(self.base / "var"), "ST_RUN_ID": "to-mp3-selftest",
            "FFMPEG_LOG": str(self.log), "PYTHONDONTWRITEBYTECODE": "1",
            "NO_COLOR": "1", "LC_ALL": "C.UTF-8",
        }
        env_patch = patch.dict(os.environ, env, clear=True)
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def file(self, name, content=b"source"):
        path = self.base / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def command(self, src, dst, bitrate="192k", force=False):
        return ["-y" if force else "-n", "-i", str(src), "-vn",
                "-codec:a", "libmp3lame", "-b:a", bitrate, str(dst)]

    def main(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", ["to-mp3", *map(str, args)]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = M.main()
            except SystemExit as exc:
                rc = exc.code
        return rc, out.getvalue(), err.getvalue()

    def convert(self, src, dst, bitrate="192k", force=False):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = M.convert(src, dst, bitrate, force)
        return rc, out.getvalue(), err.getvalue()

    def launcher(self, *args):
        return subprocess.run([str(ROOT / "bin/to-mp3"), *map(str, args)],
                              cwd=self.base, capture_output=True, text=True, check=False)

    def test_convert_exact_default_command_and_output(self):
        src = self.file("space dir/a song.wav")
        dst = src.with_suffix(".mp3")
        self.assertEqual(self.convert(src, dst), (M.Outcome.CONVERTED, "ok: a song.wav -> a song.mp3\n", ""))
        self.assertEqual(self.calls(), [self.command(src, dst)])
        self.assertEqual(dst.read_bytes(), b"fake MP3\x00")
        self.assertEqual(src.read_bytes(), b"source")

    def test_convert_skip_preserves_destination_without_ffmpeg(self):
        src = self.file("a.wav")
        dst = self.file("a.mp3", b"existing")
        self.assertEqual(self.convert(src, dst), (M.Outcome.SKIPPED, "skip (exists): a.mp3\n", ""))
        self.assertEqual(dst.read_bytes(), b"existing")
        self.assertEqual(self.calls(), [])

    def test_convert_force_and_custom_bitrate(self):
        src = self.file("a.flac")
        dst = self.file("a.mp3", b"existing")
        self.assertEqual(self.convert(src, dst, "320k", True), (M.Outcome.CONVERTED, "ok: a.flac -> a.mp3\n", ""))
        self.assertEqual(self.calls(), [self.command(src, dst, "320k", True)])
        self.assertEqual(dst.read_bytes(), b"fake MP3\x00")

    def test_convert_failure_decodes_stderr_and_reports_failed(self):
        src = self.file("fail.mov")
        dst = src.with_suffix(".mp3")
        self.assertEqual(self.convert(src, dst),
                         (M.Outcome.FAILED, "", "FAILED: fail.mov\nfake codec error\ufffd\n\n"))
        self.assertEqual(self.calls(), [self.command(src, dst)])
        self.assertFalse(dst.exists())

    def test_main_multiple_files_default_and_arbitrary_extension(self):
        sources = [self.file("one.wav"), self.file("two.unknown")]
        self.assertEqual(self.main(*sources),
                         (0, "ok: one.wav -> one.mp3\nok: two.unknown -> two.mp3\n\ndone: 2/2 converted\n", ""))
        self.assertEqual(self.calls(), [self.command(s, s.with_suffix(".mp3")) for s in sources])

    def test_main_long_output_bitrate_force_options(self):
        src = self.file("a.wav")
        out = self.base / "new/nested/out"
        self.assertEqual(self.main(src, "--output-dir", out, "--bitrate", "128k", "--force"),
                         (0, "ok: a.wav -> a.mp3\n\ndone: 1/1 converted\n", ""))
        self.assertEqual(self.calls(), [self.command(src, out / "a.mp3", "128k", True)])
        self.assertEqual((out / "a.mp3").read_bytes(), b"fake MP3\x00")
        self.assertFalse(src.with_suffix(".mp3").exists())

    def test_main_short_options_overwrite_existing_output(self):
        src = self.file("a.wav")
        dst = self.file("out/a.mp3", b"existing")
        self.assertEqual(self.main(src, "-o", dst.parent, "-b", "320k", "-f"),
                         (0, "ok: a.wav -> a.mp3\n\ndone: 1/1 converted\n", ""))
        self.assertEqual(self.calls(), [self.command(src, dst, "320k", True)])
        self.assertEqual(dst.read_bytes(), b"fake MP3\x00")

    def test_main_directory_filters_extensions_and_is_not_recursive(self):
        src = self.file("media/upper.WAV")
        self.file("media/nested/deep.flac")
        self.file("media/skip.mp3")
        self.file("media/skip.txt")
        (self.base / "media/directory.wav").mkdir()
        self.assertEqual(self.main(src.parent),
                         (0, "ok: upper.WAV -> upper.mp3\n\ndone: 1/1 converted\n", ""))
        self.assertEqual(self.calls(), [self.command(src, src.with_suffix(".mp3"))])

    def test_main_recursive_short_and_long_options(self):
        for option in ("-r", "--recursive"):
            with self.subTest(option=option):
                src = self.file(f"{option}/nested/deep.OPUS")
                self.assertEqual(self.main(src.parent.parent, option),
                                 (0, "ok: deep.OPUS -> deep.mp3\n\ndone: 1/1 converted\n", ""))
                self.assertEqual(self.calls()[-1], self.command(src, src.with_suffix(".mp3")))
        self.assertEqual(len(self.calls()), 2)

    def test_main_supported_directory_extensions(self):
        expected = {".m4a", ".aac", ".wav", ".flac", ".ogg", ".opus", ".wma",
                    ".mp4", ".mkv", ".webm", ".mov", ".avi", ".aiff", ".alac"}
        self.assertEqual(M.SUPPORTED_EXTS, expected)
        for index, ext in enumerate(sorted(expected)):
            with self.subTest(ext=ext):
                src = self.file(f"format{index}/track{ext}")
                self.assertEqual(self.main(src.parent),
                                 (0, f"ok: {src.name} -> track.mp3\n\ndone: 1/1 converted\n", ""))
                self.assertEqual(self.calls()[-1], self.command(src, src.with_suffix(".mp3")))
        self.assertEqual(len(self.calls()), len(expected))

    def test_main_missing_ffmpeg_exits_one_before_creating_output(self):
        self.ffmpeg.unlink()
        out = self.base / "out"
        self.assertEqual(self.main(self.base / "missing", "-o", out),
                         (1, "", "ffmpeg not found. Install it (e.g. `sudo apt install ffmpeg`).\n"))
        self.assertFalse(out.exists())
        self.assertEqual(self.calls(), [])

    def test_main_missing_input_exits_one(self):
        src = self.base / "missing.wav"
        self.assertEqual(self.main(src), (1, "", f"not found: {src}\nnothing to convert.\n"))
        self.assertEqual(self.calls(), [])

    def test_main_empty_or_unsupported_directory_does_not_create_output(self):
        for populated in (False, True):
            with self.subTest(populated=populated):
                directory = self.base / f"input{populated}"
                directory.mkdir()
                if populated:
                    (directory / "ignored.txt").write_bytes(b"text")
                out = self.base / "unused-output"
                self.assertEqual(self.main(directory, "-o", out), (1, "", "nothing to convert.\n"))
                self.assertFalse(out.exists())
        self.assertEqual(self.calls(), [])

    def test_main_missing_path_converts_valid_file_and_exits_three(self):
        missing = self.base / "missing"
        src = self.file("valid.wav")
        self.assertEqual(self.main(missing, src),
                         (3, "ok: valid.wav -> valid.mp3\n\ndone: 1/1 converted\n", f"not found: {missing}\n"))
        self.assertEqual(self.calls(), [self.command(src, src.with_suffix(".mp3"))])

    def test_main_skip_is_not_a_failure(self):
        src = self.file("a.wav")
        dst = self.file("a.mp3", b"existing")
        self.assertEqual(self.main(src), (0, "skip (exists): a.mp3\n\ndone: 0/1 converted, 1 skipped\n", ""))
        self.assertEqual(dst.read_bytes(), b"existing")
        self.assertEqual(self.calls(), [])

    def test_main_skip_with_a_failure_still_exits_three(self):
        bad = self.file("fail.mp4")
        src = self.file("a.wav")
        self.file("a.mp3", b"existing")
        self.assertEqual(self.main(bad, src),
                         (3, "skip (exists): a.mp3\n\ndone: 0/2 converted, 1 skipped\n",
                          "FAILED: fail.mp4\nfake codec error\ufffd\n\n"))

    def test_main_failure_continues_batch_and_exits_three(self):
        bad = self.file("fail.mp4")
        good = self.file("good.aac")
        self.assertEqual(self.main(bad, good),
                         (3, "ok: good.aac -> good.mp3\n\ndone: 1/2 converted\n",
                          "FAILED: fail.mp4\nfake codec error\ufffd\n\n"))
        self.assertEqual(self.calls(), [self.command(s, s.with_suffix(".mp3")) for s in (bad, good)])
        self.assertFalse(bad.with_suffix(".mp3").exists())
        self.assertEqual(good.with_suffix(".mp3").read_bytes(), b"fake MP3\x00")

    def test_main_argument_errors_exit_two(self):
        for args, error in (([], "the following arguments are required: inputs"),
                            (["a", "--unknown"], "unrecognized arguments: --unknown"),
                            (["a", "-o"], "argument -o/--output-dir: expected one argument"),
                            (["a", "-b"], "argument -b/--bitrate: expected one argument")):
            with self.subTest(args=args):
                destination = self.base / "unused-output"
                with patch.object(M.shutil, "which") as dependency:
                    rc, out, err = self.main("-o", destination, *args)
                dependency.assert_not_called()
                self.assertFalse(destination.exists())
                self.assertEqual((rc, out), (2, ""))
                self.assertTrue(err.startswith("usage: to-mp3 "), err)
                self.assertEqual(err.splitlines()[-1], f"to-mp3: error: {error}")
        self.assertEqual(self.calls(), [])

    def test_main_help_exits_zero_without_ffmpeg(self):
        self.ffmpeg.unlink()
        for option in ("-h", "--help"):
            with self.subTest(option=option):
                rc, out, err = self.main(option)
                self.assertEqual((rc, err), (0, ""))
                self.assertIn("Convert audio/video files to MP3.", out)
                for flag in ("--output-dir", "--bitrate", "--recursive", "--force"):
                    self.assertIn(flag, out)
        self.assertEqual(self.calls(), [])

    def test_launcher_help_renders_exact_manpage_without_ffmpeg(self):
        self.ffmpeg.unlink()
        source = (TOOL_DIR / "main.py").read_text(encoding="utf-8")
        block = source.split("# MANPAGE >>>\n", 1)[1].split("# MANPAGE <<<", 1)[0]
        expected = "\n".join(line[2:] if line.startswith("# ") else line[1:]
                             for line in block.splitlines()) + "\n"
        for option in ("-h", "--help"):
            with self.subTest(option=option):
                result = self.launcher("--invalid", option)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (0, expected, ""))
        self.assertEqual(self.calls(), [])

    def test_launcher_missing_input_error_exit(self):
        missing = self.base / "not-here.wav"
        result = self.launcher(missing)
        self.assertEqual((result.returncode, result.stdout, result.stderr),
                         (1, "", f"not found: {missing}\nnothing to convert.\n"))
        self.assertEqual(self.calls(), [])

    def test_launcher_conversion_and_ffmpeg_failure_exit(self):
        for name, code, stdout, stderr in (
            ("ok.wav", 0, "ok: ok.wav -> ok.mp3\n\ndone: 1/1 converted\n", ""),
            ("fail.wav", 3, "\ndone: 0/1 converted\n", "FAILED: fail.wav\nfake codec error\ufffd\n\n"),
        ):
            with self.subTest(name=name):
                src = self.file(name)
                result = self.launcher(src)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (code, stdout, stderr))
                self.assertEqual(self.calls()[-1], self.command(src, src.with_suffix(".mp3")))
        self.assertEqual(len(self.calls()), 2)


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(ToMp3Tests)
    result = unittest.TextTestRunner(verbosity=2, stream=sys.stdout).run(suite)
    passed = result.testsRun - len(result.failures) - len(result.errors) - len(result.skipped)
    print(f"{passed}/{result.testsRun} passed")
    sys.exit(0 if result.wasSuccessful() else 1)
