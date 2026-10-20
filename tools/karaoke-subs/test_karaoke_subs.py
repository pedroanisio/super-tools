#!/usr/bin/env python3
"""Offline self-tests; run with ../../.venv/bin/python test_karaoke_subs.py."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import ModuleType, SimpleNamespace as NS
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
TOOL = Path(__file__).resolve().parent
ROOT = TOOL.parent.parent
SOURCE = TOOL / "main.py"

# Fail closed if a dependency ever tries a network connection or reads .env.
def guard(event, args):
    if event in {"socket.connect", "socket.getaddrinfo"}:
        raise AssertionError("network access forbidden in karaoke-subs tests")
    if event == "open" and isinstance(args[0], (str, bytes, os.PathLike)):
        if Path(os.fsdecode(args[0])).name == ".env":
            raise AssertionError("reading .env forbidden in karaoke-subs tests")


sys.addaudithook(guard)
try:
    import faster_whisper
except ImportError:
    # Only this optional, top-level dependency is substituted, never the tool.
    print("SKIP real faster_whisper backend: package unavailable; using API stand-in")
    faster_whisper = ModuleType("faster_whisper")
    faster_whisper.WhisperModel = type("WhisperModel", (), {
        "__init__": lambda self, *a, **kw: None,
        "transcribe": lambda self, *a, **kw: None,
    })
    sys.modules["faster_whisper"] = faster_whisper

spec = importlib.util.spec_from_file_location("karaoke_subs_under_test", SOURCE)
M = importlib.util.module_from_spec(spec)
spec.loader.exec_module(M)

HEADER = """[Script Info]
ScriptType: v4.00+
PlayResX: 1280
PlayResY: 720
ScaledBorderAndShadow: yes
WrapStyle: 0

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,DejaVu Sans,46,&H0000A5FF,&H00FFFFFF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,3,2,2,80,80,72,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
DATA = {"segments": [{"text": " Hi {猫}", "end": 1.5, "words": [
    {"word": " Hi", "start": 0.25, "end": 0.75},
    {"word": " {猫}", "start": 0.75, "end": 1.5},
]}]}
DIALOGUE = "Dialogue: 0,0:00:00.25,0:00:01.50,Default,,0,0,0,,{\\kf50}Hi {\\kf75}(猫)\n"


def segments(data=DATA):
    return [NS(text=s["text"], end=s["end"], words=[NS(**w) for w in s["words"]])
            for s in data["segments"]]


class KaraokeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.audio = self.base / "talk sample.mp3"
        self.audio.write_bytes(b"fake audio: never decoded")
        self.cache = self.audio.with_suffix(".words.json")
        self.out = self.audio.with_suffix(".karaoke.ass")
        self.env = {"PATH": os.defpath, "HOME": str(self.base),
                    "ST_ROOT": str(self.base), "ST_VAR": str(self.base / "var"),
                    "ST_RUN_ID": "selftest", "PYTHONDONTWRITEBYTECODE": "1",
                    "NO_COLOR": "1", "LC_ALL": "C.UTF-8"}
        self.addCleanup(patch.stopall)
        patch.dict(os.environ, self.env, clear=True).start()
        # Patch the third-party model boundary, not any karaoke-subs function.
        self.init = patch.object(M.WhisperModel, "__init__", return_value=None).start()
        self.transcribe = patch.object(M.WhisperModel, "transcribe", return_value=(
            iter(segments()), NS(language="en", language_probability=.987, duration=1.5))).start()

    def call(self, *argv):
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", ["karaoke-subs", *map(str, argv)]), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                rc = M.main()
            except SystemExit as exc:
                rc = exc.code
        return rc, stdout.getvalue(), stderr.getvalue()

    def cached(self):
        self.cache.write_text(json.dumps(DATA), encoding="utf-8")

    def render(self, segs, limit=42):
        return M.segments_to_karaoke_ass(segs, "DejaVu Sans", 46, 1280, 720,
                                         "&H00FFFFFF", "&H0000A5FF", limit)

    def test_timestamps_clamp_round_and_carry(self):
        for seconds, expected in [(-1, "0:00:00.00"), (0, "0:00:00.00"),
                                  (1.234, "0:00:01.23"), (1.999, "0:00:02.00"),
                                  (3661.25, "1:01:01.25"),
                                  (59.999, "0:01:00.00"), (3599.999, "1:00:00.00")]:
            with self.subTest(seconds=seconds):
                self.assertEqual(M.ass_ts(seconds), expected)

    def test_escape_and_default_header(self):
        self.assertEqual(M.ass_escape("{猫} and {x}"), "(猫) and (x)")
        self.assertEqual(M.build_header("DejaVu Sans", 46, 1280, 720,
                                       "&H00FFFFFF", "&H0000A5FF"), HEADER)

    def test_render_reflow_filter_escape_and_minimum_duration(self):
        self.assertEqual(self.render(segments()), HEADER + "\n" + DIALOGUE)
        self.assertEqual(self.render([NS(words=None), NS(words=[]),
                                      NS(words=[NS(word="  ")])]), HEADER + "\n")
        words = [NS(word=" abc", start=0, end=0), NS(word=" d", start=1, end=.5),
                 NS(word=" longword", start=2, end=3)]
        self.assertEqual(self.render([NS(words=words)], 6), HEADER + "\n" +
                         "Dialogue: 0,0:00:00.00,0:00:00.50,Default,,0,0,0,,{\\kf1}abc {\\kf1}d\n" +
                         "Dialogue: 0,0:00:02.00,0:00:03.00,Default,,0,0,0,,{\\kf100}longword\n")

    def test_fresh_transcription_defaults_cache_and_progress(self):
        self.assertEqual(self.call(self.audio), (0, "",
            "loading model: small (auto, int8)\n"
            "transcribing with word timestamps: talk sample.mp3\n"
            "  language: en (p=0.99), duration: 1.5s\n"
            "  [0:00:01.50] Hi {猫}\n"
            "cached word timings: talk sample.words.json\n" + f"wrote: {self.out}\n"))
        self.init.assert_called_once_with("small", device="auto", compute_type="int8")
        self.transcribe.assert_called_once_with(str(self.audio), language=None,
            vad_filter=True, beam_size=5, word_timestamps=True)
        self.assertEqual(json.loads(self.cache.read_text()), DATA)
        self.assertEqual(self.out.read_text(encoding="utf-8"), HEADER + "\n" + DIALOGUE)

    def test_cache_reuse_ignores_model_options(self):
        self.cached()
        before = self.cache.read_bytes()
        self.assertEqual(self.call(self.audio, "-m", "large-v3", "-l", "fr", "-d", "cuda",
                                   "-c", "float16"), (0, "",
            "loading cached word timings: talk sample.words.json\n" + f"wrote: {self.out}\n"))
        self.init.assert_not_called()
        self.transcribe.assert_not_called()
        self.assertEqual(self.cache.read_bytes(), before)
        self.assertEqual(self.out.read_text(), HEADER + "\n" + DIALOGUE)

    def test_no_cache_and_all_custom_options(self):
        self.cached()
        self.cache.write_text("invalid ignored cache")
        out, cache = self.base / "custom.ass", self.base / "custom.json"
        cache.write_text("invalid ignored cache")
        rc, stdout, stderr = self.call(self.audio, "--no-cache", "--cache", cache,
            "--output", out, "--model", "tiny", "--language", "ja", "--device", "cpu",
            "--compute-type", "float32", "--font", "Example Font", "--font-size", "25",
            "--width", "640", "--height", "300", "--base-color", "&H00112233",
            "--highlight-color", "&H00445566", "--max-chars", "3")
        self.assertEqual((rc, stdout), (0, ""))
        self.assertEqual(stderr, "loading model: tiny (cpu, float32)\n"
            "transcribing with word timestamps: talk sample.mp3\n"
            "  language: en (p=0.99), duration: 1.5s\n  [0:00:01.50] Hi {猫}\n"
            f"cached word timings: custom.json\nwrote: {out}\n")
        self.init.assert_called_once_with("tiny", device="cpu", compute_type="float32")
        self.transcribe.assert_called_once_with(str(self.audio), language="ja",
            vad_filter=True, beam_size=5, word_timestamps=True)
        expected_header = HEADER.replace("1280", "640").replace("720", "300").replace(
            "DejaVu Sans,46,&H0000A5FF,&H00FFFFFF", "Example Font,25,&H00445566,&H00112233").replace(
            "80,80,72,1", "80,80,40,1")
        self.assertEqual(out.read_text(), expected_header + "\n" +
            "Dialogue: 0,0:00:00.25,0:00:00.75,Default,,0,0,0,,{\\kf50}Hi\n"
            "Dialogue: 0,0:00:00.75,0:00:01.50,Default,,0,0,0,,{\\kf75}(猫)\n")
        self.assertEqual(json.loads(cache.read_text()), DATA)
        self.assertEqual(self.cache.read_text(), "invalid ignored cache")
        self.assertFalse(self.out.exists())

    def test_transcription_empty_segments_and_missing_words(self):
        self.transcribe.return_value = (iter([NS(text="silence", end=2, words=None)]),
            NS(language="en", language_probability=1, duration=2))
        self.assertEqual(self.call(self.audio), (0, "", "loading model: small (auto, int8)\n"
            "transcribing with word timestamps: talk sample.mp3\n"
            "  language: en (p=1.00), duration: 2.0s\n"
            f"cached word timings: talk sample.words.json\nwrote: {self.out}\n"))
        self.assertEqual(json.loads(self.cache.read_text()),
                         {"segments": [{"text": "silence", "end": 2, "words": []}]})
        self.assertEqual(self.out.read_text(), HEADER + "\n")
        self.transcribe.return_value = (iter([]), NS(language="en", language_probability=1, duration=0))
        self.call(self.audio, "--no-cache")
        self.assertEqual(json.loads(self.cache.read_text()), {"segments": []})
        self.assertEqual(self.out.read_text(), HEADER + "\n")

    def test_missing_audio_and_directory(self):
        for path in [self.base / "missing.mp3", self.base]:
            with self.subTest(path=path):
                self.assertEqual(self.call(path), (1, "", f"audio not found: {path}\n"))
        self.init.assert_not_called()
        self.assertFalse(self.out.exists())
        self.assertFalse(self.cache.exists())

    def test_parser_errors_and_help(self):
        for argv, message in [([], "the following arguments are required: audio"),
            ([str(self.audio), "--device", "gpu"], "argument -d/--device: invalid choice: 'gpu' (choose from auto, cpu, cuda)"),
            ([str(self.audio), "--font-size", "oops"], "argument --font-size: invalid int value: 'oops'"),
            ([str(self.audio), "--width", "oops"], "argument --width: invalid int value: 'oops'"),
            ([str(self.audio), "--height", "oops"], "argument --height: invalid int value: 'oops'"),
            ([str(self.audio), "--max-chars", "oops"], "argument --max-chars: invalid int value: 'oops'"),
            ([str(self.audio), "--unknown"], "unrecognized arguments: --unknown"),
            ([str(self.audio), "-o"], "argument -o/--output: expected one argument")]:
            with self.subTest(argv=argv):
                rc, stdout, stderr = self.call(*argv)
                self.assertEqual((rc, stdout), (2, ""))
                self.assertTrue(stderr.startswith("usage: karaoke-subs "), stderr)
                self.assertEqual(stderr.splitlines()[-1], "karaoke-subs: error: " + message)
        rc, stdout, stderr = self.call("--help")
        self.assertEqual((rc, stderr), (0, ""))
        self.assertIn("Word-level karaoke ASS via faster-whisper.\n", stdout)
        self.init.assert_not_called()

    def test_malformed_cache_exits_1_without_transcribing(self):
        seg = '{"segments":[{"text":"a","end":1,"words":[%s]}]}'
        for content, reason in [
            ("bad", "not valid JSON (Expecting value: line 1 column 1 (char 0))"),
            ("[]", "missing a 'segments' list"),
            ("{}", "missing a 'segments' list"),
            ('{"segments":{}}', "missing a 'segments' list"),
            ('{"segments":[{}]}', "segment 0 needs text (string), end (number) and words (list)"),
            ('{"segments":[{"text":"a","end":"1","words":[]}]}',
             "segment 0 needs text (string), end (number) and words (list)"),
            (seg % '{"word":"a"}', "segment 0 word 0 needs word (string), start and end (numbers)"),
            (seg % '{"word":"a","start":0,"end":true}',
             "segment 0 word 0 needs word (string), start and end (numbers)"),
        ]:
            self.cache.write_text(content)
            with self.subTest(content=content):
                self.assertEqual(self.call(self.audio), (1, "", (
                    f"loading cached word timings: {self.cache.name}\n"
                    f"invalid word-timing cache {self.cache}: {reason}; "
                    "delete it or re-run with --no-cache\n")))
        self.init.assert_not_called()
        self.assertFalse(self.out.exists())

    def test_model_and_transcription_errors_propagate(self):
        self.init.side_effect = RuntimeError("backend unavailable")
        with self.assertRaisesRegex(RuntimeError, "^backend unavailable$"):
            self.call(self.audio)
        self.init.side_effect = None
        self.transcribe.side_effect = RuntimeError("decode failed")
        with self.assertRaisesRegex(RuntimeError, "^decode failed$"):
            self.call(self.audio)
        self.assertFalse(self.cache.exists())
        self.assertFalse(self.out.exists())

    def test_output_and_cache_write_errors(self):
        self.cached()
        with self.assertRaises(IsADirectoryError) as exc:
            self.call(self.audio, "-o", self.base)
        self.assertEqual(exc.exception.filename, str(self.base))
        with self.assertRaises(FileNotFoundError) as exc:
            self.call(self.audio, "--no-cache", "--cache", self.base / "missing" / "cache.json")
        self.assertEqual(exc.exception.filename, str(self.base / "missing" / "cache.json"))
        self.assertFalse(self.out.exists())

    def test_missing_dependency_import_exit(self):
        # Import hook at the package boundary: deterministic even when installed.
        code = """import importlib.abc, runpy, sys
class Missing(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == 'faster_whisper':
            raise ImportError('intentionally unavailable')
sys.meta_path.insert(0, Missing())
runpy.run_path(sys.argv[1], run_name='__main__')
"""
        result = subprocess.run([sys.executable, "-B", "-c", code, str(SOURCE)],
            cwd=self.base, env=self.env, capture_output=True, text=True)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (1, "",
            "Missing dependency. Install with:\n  pip install faster-whisper 'av>=11,<19'\n"))

    def fake_python(self, exit_code=None):
        bindir = self.base / "bin"
        bindir.mkdir()
        record = self.base / "argv.json"
        script = bindir / "python3"
        script.write_text(f"#!{sys.executable}\nimport json, os, sys\n"
            f"open({str(record)!r}, 'w').write(json.dumps(sys.argv[1:]))\n" +
            (f"sys.exit({exit_code})\n" if exit_code is not None else
             f"os.execv({sys.executable!r}, [{sys.executable!r}, '-B', *sys.argv[1:]])\n"))
        script.chmod(0o755)
        self.env["PATH"] = str(bindir) + os.pathsep + os.defpath
        return record

    def launcher(self, *argv):
        return subprocess.run([str(ROOT / "bin" / "karaoke-subs"), *map(str, argv)],
            cwd=self.base, env=self.env, capture_output=True, text=True)

    def test_launcher_help_exact_manpage_without_runtime(self):
        record = self.fake_python(exit_code=79)
        raw = SOURCE.read_text().split("# MANPAGE >>>\n", 1)[1].split("# MANPAGE <<<", 1)[0]
        expected = "\n".join(line[2:] if line.startswith("# ") else line[1:]
                             for line in raw.splitlines()) + "\n"
        for argv in [("--help",), ("-h",), ("missing", "--help")]:
            result = self.launcher(*argv)
            self.assertEqual((result.returncode, result.stdout, result.stderr), (0, expected, ""))
        self.assertFalse(record.exists())

    def test_launcher_runtime_argv_and_error_exit(self):
        record = self.fake_python(exit_code=73)
        argv = [str(self.audio), "-m", "tiny", "--font", "A Font"]
        result = self.launcher(*argv)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (73, "", ""))
        self.assertEqual(json.loads(record.read_text()), [str(SOURCE), *argv])

    def test_launcher_real_main_cached_output_and_missing_audio(self):
        record = self.fake_python()
        # Supply only the missing optional package when running on lean venvs.
        # The real tool source and __main__ entry run in the subprocess.
        bootstrap = self.base / "bootstrap"
        bootstrap.mkdir()
        (bootstrap / "sitecustomize.py").write_text(
            "import os, sys\n"
            "def guard(event, args):\n"
            "    if event in {'socket.connect', 'socket.getaddrinfo'}:\n"
            "        raise AssertionError('network forbidden')\n"
            "    if event == 'open' and isinstance(args[0], (str, bytes)) and os.path.basename(os.fsdecode(args[0])) == '.env':\n"
            "        raise AssertionError('.env forbidden')\n"
            "sys.addaudithook(guard)\n"
            "try:\n"
            "    import faster_whisper\n"
            "except ImportError:\n"
            "    import types\n"
            "    package = types.ModuleType('faster_whisper')\n"
            "    package.WhisperModel = type('WhisperModel', (), {})\n"
            "    sys.modules['faster_whisper'] = package\n")
        self.env["PYTHONPATH"] = str(bootstrap)
        missing = self.base / "missing.mp3"
        result = self.launcher(missing)
        self.assertEqual((result.returncode, result.stdout, result.stderr),
                         (1, "", f"audio not found: {missing}\n"))
        self.assertEqual(json.loads(record.read_text()), [str(SOURCE), str(missing)])
        self.cached()
        result = self.launcher(self.audio)
        self.assertEqual((result.returncode, result.stdout, result.stderr),
                         (0, "", "loading cached word timings: talk sample.words.json\n" +
                          f"wrote: {self.out}\n"))
        self.assertEqual(json.loads(record.read_text()), [str(SOURCE), str(self.audio)])
        self.assertEqual(self.out.read_text(), HEADER + "\n" + DIALOGUE)


if __name__ == "__main__":
    result = unittest.TextTestRunner(verbosity=2, stream=sys.stdout).run(
        unittest.defaultTestLoader.loadTestsFromTestCase(KaraokeTests))
    failed = len(result.failures) + len(result.errors) + len(result.skipped) + len(result.unexpectedSuccesses)
    print(f"{result.testsRun - failed}/{result.testsRun} passed", flush=True)
    sys.exit(0 if result.wasSuccessful() else 1)
