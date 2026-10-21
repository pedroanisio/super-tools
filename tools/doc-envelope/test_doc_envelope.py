#!/usr/bin/env python3
"""Offline regression tests; run ../../.venv/bin/python test_doc_envelope.py.

Only clock/entropy and process input streams are replaced. Envelope generation,
serialization, parsing, and launcher execution use the real implementation.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import runpy
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
TOOL = Path(__file__).resolve().parent
ROOT = TOOL.parents[1]
SPEC = importlib.util.spec_from_file_location("doc_envelope_under_test", TOOL / "main.py")
M = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = M
SPEC.loader.exec_module(M)
Z = "0" * 26
FIXED_MS = 1_700_000_000_000


class TerminalInput(io.StringIO):
    def isatty(self):
        return True


class EnvelopeTests(unittest.TestCase):
    def test_usage_status_before_side_effects(self):
        source = Path(__file__).resolve().with_name("main.py")
        with tempfile.TemporaryDirectory() as scratch:
            env = {**os.environ, "ST_VAR": scratch, "ST_RUN_ID": "usage-test"}
            cases = [[] + ["--unknown-option"], ['--ulid']]
            for argv in cases:
                with self.subTest(argv=argv):
                    result = subprocess.run([sys.executable, "-S", str(source), *argv],
                                            input="", text=True, capture_output=True, env=env)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertEqual(result.stdout, "")
                    self.assertIn("error:", result.stderr)
                    self.assertEqual(list(Path(scratch).iterdir()), [])

    def test_exit_status_documents_usage_error(self):
        source = Path(__file__).resolve().with_name("main.py").read_text()
        block = source.split("# EXIT STATUS\n", 1)[1].split("# MANPAGE <<<", 1)[0]
        self.assertTrue("2  usage error (bad option, missing argument, invalid value)" in block,
                        "EXIT STATUS must document usage errors as 2")

    def setUp(self):
        self.tmp_context = tempfile.TemporaryDirectory(prefix="doc-envelope-test-")
        self.addCleanup(self.tmp_context.cleanup)
        self.tmp = Path(self.tmp_context.name)
        env = {
            "PATH": os.defpath, "HOME": str(self.tmp), "TMPDIR": str(self.tmp),
            "ST_ROOT": str(self.tmp), "ST_VAR": str(self.tmp / "var"),
            "ST_RUN_ID": "test-run", "NO_COLOR": "1",
            "PYTHONDONTWRITEBYTECODE": "1", "LC_ALL": "C.UTF-8",
        }
        self.environment = patch.dict(os.environ, env, clear=True)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        # These are external sources of nondeterminism, not tool implementations.
        self.clock = patch.object(M.time, "time", return_value=FIXED_MS / 1000)
        self.entropy = patch.object(M.secrets, "randbits", return_value=0)
        self.clock.start()
        self.entropy.start()
        self.addCleanup(self.clock.stop)
        self.addCleanup(self.entropy.stop)

    def invoke(self, argv=(), text="", stdin=None):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, "stdin", stdin if stdin is not None else io.StringIO(text)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = M.main(list(argv))
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def launch(self, *args, text=""):
        return subprocess.run(
            [str(ROOT / "bin/doc-envelope"), *args], input=text,
            capture_output=True, text=True, cwd=self.tmp, check=False,
        )

    def test_crockford_known_vectors_and_timestamp(self):
        for value, width, encoded in ((0, 1, "0"), (31, 1, "Z"),
                                      (32, 2, "10"), (2**128 - 1, 26, "7" + "Z" * 25)):
            with self.subTest(value=value):
                self.assertEqual(M._encode_crockford(value, width), encoded)
                self.assertEqual(M._decode_crockford(encoded.lower()), value)
        self.assertEqual(M.ulid_timestamp_ms("0000000010" + "0" * 16), 32)
        for bad in ("", "0" * 25, "0" * 27):
            with self.assertRaisesRegex(ValueError, "^ULID must be 26 characters$"):
                M.ulid_timestamp_ms(bad)
        with self.assertRaises(KeyError) as exc:
            M.ulid_timestamp_ms("I" + "0" * 25)
        self.assertEqual(exc.exception.args, ("I",))

    def test_ulid_generation_monotonic_bounds_and_overflow(self):
        gen = M.UlidGenerator()
        self.assertEqual(gen.new(0), Z)
        self.assertEqual(gen.new(0), "0" * 25 + "1")
        self.assertEqual(gen.new(1), "0" * 9 + "1" + "0" * 16)
        self.assertEqual(M.ulid_timestamp_ms(gen.new()), FIXED_MS)
        self.assertEqual(M.ulid_timestamp_ms(gen.new(2**48 - 1)), 2**48 - 1)
        for bad in (-1, 2**48):
            with self.assertRaisesRegex(ValueError, "^timestamp does not fit in 48 bits$"):
                gen.new(bad)
        # Force entropy exhaustion without waiting for a real millisecond.
        with patch.object(M.secrets, "randbits", return_value=2**80 - 1):
            gen = M.UlidGenerator()
            previous = gen.new(FIXED_MS)
        with patch.object(M.time, "time", side_effect=[FIXED_MS / 1000, (FIXED_MS + 1) / 1000]):
            following = gen.new(FIXED_MS)
        self.assertGreater(following, previous)
        self.assertEqual(M.ulid_timestamp_ms(following), FIXED_MS + 1)
        self.assertEqual(following[-16:], "0" * 16)

    def test_paragraph_normalization_and_empty_input(self):
        self.assertEqual(M.split_paragraphs(" \r\n Alpha\rline \r\n \t\r\nBeta\r\rGamma \n\n"),
                         ["Alpha\nline", "Beta", "Gamma"])
        self.assertEqual(M.split_paragraphs(" \r\n\t\r\n"), [])
        env = M.build_envelope(" \n", ulid=Z, tokens=True, lexicon=True)
        self.assertEqual(M.asdict(env), dict(ulid=Z, paragraph_count=0, token_count=0,
                                           unique_tokens=0, paragraphs=[], lexicon=[]))

    def test_addresses_custom_numbering_and_padding(self):
        env = M.build_envelope("one\n\ntwo", ulid=Z, separator="::", start=9, pad=2)
        self.assertEqual([M.asdict(p) for p in env.paragraphs], [
            dict(address=Z + "::09", index=9, text="one", token_count=0, tokens=[]),
            dict(address=Z + "::10", index=10, text="two", token_count=0, tokens=[]),
        ])
        self.assertEqual(M._sequence_width(0, 1, None), 4)
        self.assertEqual(M._sequence_width(2, 9999, None), 5)
        auto = M.build_envelope("a b\n\nc", ulid=Z, start=9999, tokens=True)
        self.assertEqual([p.address for p in auto.paragraphs], [Z + "/09999", Z + "/10000"])
        self.assertEqual([t.address for p in auto.paragraphs for t in p.tokens],
                         [Z + "/09999/09999", Z + "/09999/10000", Z + "/10000/09999"])
        self.assertEqual(M._sequence_width(2, 9999, 1), 1)

    def test_tokenizers_unicode_punctuation_and_offsets(self):
        text = "Japão, don't!"
        expected = {
            "word": [("Japão", 0, 5), ("don", 7, 10), ("t", 11, 12)],
            "wordpunct": [("Japão", 0, 5), (",", 5, 6), ("don", 7, 10),
                          ("'", 10, 11), ("t", 11, 12), ("!", 12, 13)],
            "whitespace": [("Japão,", 0, 6), ("don't!", 7, 13)],
        }
        for mode, want in expected.items():
            with self.subTest(mode=mode):
                self.assertEqual(M.tokenize(text, mode), want)
                self.assertEqual(M.tokenize("", mode), [])
        with self.assertRaises(KeyError) as exc:
            M.tokenize(text, "unknown")
        self.assertEqual(exc.exception.args, ("unknown",))

    def test_tokens_and_lexicon_independent_and_combined(self):
        for tokens, lexicon in ((False, False), (True, False), (False, True), (True, True)):
            with self.subTest(tokens=tokens, lexicon=lexicon):
                env = M.build_envelope("Straße STRASSE\n\nCat Straße", ulid=Z,
                                       start=3, separator=":", pad=2,
                                       tokens=tokens, lexicon=lexicon)
                self.assertEqual(env.token_count, 4 if tokens or lexicon else 0)
                self.assertEqual(env.unique_tokens, 2 if lexicon else 0)
                ts = [t for p in env.paragraphs for t in p.tokens]
                self.assertEqual([p.token_count for p in env.paragraphs], [2, 2] if tokens else [0, 0])
                ids = [t.ulid for t in ts] + [e.ulid for e in env.lexicon]
                self.assertEqual(ids, sorted(set(ids)))
                self.assertTrue(all(len(u) == 26 and M.ulid_timestamp_ms(u) == FIXED_MS for u in ids))
                if tokens:
                    self.assertEqual([(t.address, t.paragraph_index, t.index, t.global_index,
                                       t.text, t.start, t.end) for t in ts], [
                        (Z + ":03:0003", 3, 3, 1, "Straße", 0, 6),
                        (Z + ":03:0004", 3, 4, 2, "STRASSE", 7, 14),
                        (Z + ":04:0003", 4, 3, 3, "Cat", 0, 3),
                        (Z + ":04:0004", 4, 4, 4, "Straße", 4, 10),
                    ])
                else:
                    self.assertEqual(ts, [])
                if lexicon:
                    self.assertEqual([(e.token, e.canonical, e.count, e.first_index, e.positions)
                                      for e in env.lexicon],
                                     [("strasse", "Straße", 3, 1, [1, 2, 4]), ("cat", "Cat", 1, 3, [3])])
                else:
                    self.assertEqual(env.lexicon, [])

    def test_generated_envelope_ulid_and_independent_defaults(self):
        first = M.build_envelope("a", tokens=True, lexicon=True)
        second = M.build_envelope("b", ulid=Z)
        self.assertEqual(first.ulid, "01HF7YAT00" + "0" * 16)
        self.assertNotEqual(first.ulid, first.paragraphs[0].tokens[0].ulid)
        first.paragraphs.clear()
        first.lexicon.clear()
        self.assertEqual(second.paragraphs[0].text, "b")
        self.assertEqual(second.lexicon, [])

    def test_main_json_file_and_stdin_exact_default_schema(self):
        expected = dict(ulid=Z, paragraph_count=1,
                        paragraphs=[dict(address=Z + "/0001", index=1, text="Japão")])
        path = self.tmp / "input with spaces.txt"
        path.write_text("Japão\n", encoding="utf-8")
        for args, text in (([str(path), "--ulid", Z], "ignored"), (["--ulid", Z], "Japão")):
            self.assertEqual(self.invoke(args, text),
                             (0, json.dumps(expected, ensure_ascii=False, indent=2) + "\n", ""))
        self.assertEqual(self.invoke(["--ulid", Z], ""),
                         (0, json.dumps(dict(ulid=Z, paragraph_count=0, paragraphs=[]), indent=2) + "\n", ""))

    def test_main_json_optional_fields_and_tokenizer_options(self):
        for flags in ([], ["--tokens"], ["--lexicon"], ["--tokens", "--lexicon"]):
            for mode, count in (("word", 2), ("wordpunct", 3), ("whitespace", 2)):
                with self.subTest(flags=flags, mode=mode):
                    rc, out, err = self.invoke(["--ulid", Z, "--separator", ":", "--start", "5",
                                                "--pad", "2", "--tokenizer", mode, *flags], "Cat cat!")
                    self.assertEqual((rc, err), (0, ""))
                    obj = json.loads(out)
                    self.assertEqual(set(obj), {"ulid", "paragraph_count", "paragraphs"}
                                     | ({"token_count"} if flags else set())
                                     | ({"unique_tokens", "lexicon"} if "--lexicon" in flags else set()))
                    p = obj["paragraphs"][0]
                    self.assertEqual(p["address"], Z + ":05")
                    self.assertEqual(set(p), {"address", "index", "text"}
                                     | ({"token_count", "tokens"} if "--tokens" in flags else set()))
                    if flags:
                        self.assertEqual(obj["token_count"], count)
                    if "--tokens" in flags:
                        self.assertEqual(p["tokens"][0]["address"], Z + ":05:0005")
                        self.assertEqual(p["token_count"], count)
                    if "--lexicon" in flags:
                        self.assertEqual(obj["lexicon"][0]["canonical"], "Cat")
                        self.assertEqual(obj["unique_tokens"], 1 if mode == "word" else 2)

    def test_main_text_exact_plain_and_optional_output(self):
        base = f"Envelope ULID: {Z}  (1 paragraphs{{suffix}})\n\n[{Z}/0001]\nCat cat\n"
        uid0, uid1, uid2 = ("01HF7YAT00" + "0" * 15 + str(i) for i in range(3))
        for flags, suffix, extra in (
            ([], "", ""),
            (["--tokens"], ", 2 tokens", f"  {Z}/0001/0001  {uid0}  'Cat'\n  {Z}/0001/0002  {uid1}  'cat'\n"),
            (["--lexicon"], ", 2 tokens, 1 unique", f"\nLexicon (by first appearance):\n  {uid0}     2x  'Cat'\n"),
            (["--tokens", "--lexicon"], ", 2 tokens, 1 unique",
             f"  {Z}/0001/0001  {uid0}  'Cat'\n  {Z}/0001/0002  {uid1}  'cat'\n"
             f"\nLexicon (by first appearance):\n  {uid2}     2x  'Cat'\n"),
        ):
            with self.subTest(flags=flags):
                self.assertEqual(self.invoke(["--ulid", Z, "--format", "text", *flags], "Cat cat"),
                                 (0, base.format(suffix=suffix) + extra, ""))

    def test_main_input_errors_and_no_terminal_input(self):
        self.assertEqual(self.invoke(stdin=TerminalInput()), (1, "",
            "doc-envelope: no input: give a FILE or pipe text in, e.g. "
            "`doc-envelope notes.md` or `… | doc-envelope` (see --help)\n"))
        for path in (self.tmp / "missing.txt", self.tmp):
            try:
                path.read_text(encoding="utf-8")
            except OSError as exc:
                expected = f"doc-envelope: cannot read input: {exc}\n"
            self.assertEqual(self.invoke([str(path)]), (1, "", expected))

    def test_main_argument_validation(self):
        for argv, message in (
            (["--start", "x"], "argument --start: invalid int value: 'x'"),
            (["--pad", "x"], "argument --pad: invalid int value: 'x'"),
            (["--format", "yaml"], "argument --format: invalid choice: 'yaml' (choose from json, text)"),
            (["--tokenizer", "bad"], "argument --tokenizer: invalid choice: 'bad' (choose from word, wordpunct, whitespace)"),
            (["--ulid"], "argument --ulid: expected one argument"),
            (["--unknown"], "unrecognized arguments: --unknown"),
            (["a", "b"], "unrecognized arguments: b"),
        ):
            with self.subTest(argv=argv):
                rc, out, err = self.invoke(argv)
                self.assertEqual((rc, out), (2, ""))
                self.assertTrue(err.startswith("usage: doc-envelope "), err)
                self.assertEqual(err.splitlines()[-1], "doc-envelope: error: " + message)

    def test_main_help_and_self_test(self):
        for flag in ("-h", "--help"):
            rc, out, err = self.invoke([flag])
            self.assertEqual((rc, err), (0, ""))
            self.assertIn("ULID-stamp a document and address its paragraphs.", out)
            for option in ("--ulid", "--separator", "--start", "--pad", "--tokens",
                           "--lexicon", "--tokenizer", "--format", "--self-test"):
                self.assertIn(option, out)
        self.assertEqual(self.invoke(["--self-test", str(self.tmp / "missing")], stdin=TerminalInput()),
                         (0, "", "doc-envelope: self-test: OK\n"))

    def test_module_entrypoint_success_and_keyboard_interrupt(self):
        class InterruptedInput(io.StringIO):
            def read(self, *args, **kwargs):
                raise KeyboardInterrupt

        for stream, expected in ((io.StringIO("ok"), 0), (InterruptedInput(), 130)):
            out, err = io.StringIO(), io.StringIO()
            with patch.object(sys, "argv", [str(TOOL / "main.py"), "--ulid", Z]), \
                    patch.object(sys, "stdin", stream), contextlib.redirect_stdout(out), \
                    contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as exc:
                runpy.run_path(str(TOOL / "main.py"), run_name="__main__")
            self.assertEqual(exc.exception.code, expected)
            self.assertEqual(err.getvalue(), "")
            if expected == 0:
                self.assertEqual(json.loads(out.getvalue()), dict(
                    ulid=Z, paragraph_count=1,
                    paragraphs=[dict(address=Z + "/0001", index=1, text="ok")]))
            else:
                self.assertEqual(out.getvalue(), "")

    def test_launcher_real_help_error_and_success(self):
        # st-man/common.sh were inspected: neither loads .env. A clean env also
        # prevents inherited logging or runtime startup settings from writing.
        for flag in ("--help", "-h"):
            result = self.launch(flag)
            self.assertEqual((result.returncode, result.stderr), (0, ""))
            self.assertTrue(result.stdout.startswith("NAME\n    doc-envelope —"))
            self.assertIn("EXIT STATUS\n    0  ok / self-test passed     1  input error\n", result.stdout)
            self.assertIn("--tokenizer MODE", result.stdout)
        path = self.tmp / "not here.txt"
        result = self.launch(str(path))
        self.assertEqual((result.returncode, result.stdout, result.stderr),
                         (1, "", f"doc-envelope: cannot read input: [Errno 2] No such file or directory: '{path}'\n"))
        result = self.launch("--ulid", Z, "--format", "text", text="ok")
        self.assertEqual((result.returncode, result.stdout, result.stderr),
                         (0, f"Envelope ULID: {Z}  (1 paragraphs)\n\n[{Z}/0001]\nok\n", ""))

    def test_launcher_exact_runtime_argv_and_exit_propagation(self):
        fakebin = self.tmp / "bin"
        fakebin.mkdir()
        fake = fakebin / "python3"
        record = self.tmp / "argv.json"
        fake.write_text(
            f"#!{sys.executable}\nimport json, sys\nfrom pathlib import Path\n"
            f"Path({str(record)!r}).write_text(json.dumps(sys.argv[1:]))\n"
            "print('fake runtime failure', file=sys.stderr)\nsys.exit(23)\n", encoding="utf-8")
        fake.chmod(0o755)
        with patch.dict(os.environ, {"PATH": str(fakebin) + os.pathsep + os.defpath}):
            result = self.launch("--ulid", Z, "input with spaces.txt")
            self.assertEqual((result.returncode, result.stdout, result.stderr),
                             (23, "", "fake runtime failure\n"))
            self.assertEqual(json.loads(record.read_text()),
                             [str(TOOL / "main.py"), "--ulid", Z, "input with spaces.txt"])
            record.unlink()
            result = self.launch("--help")
            self.assertEqual((result.returncode, result.stderr), (0, ""))
            self.assertFalse(record.exists(), "help must bypass the Python runtime")


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(EnvelopeTests)
    result = unittest.TextTestRunner(verbosity=2, stream=sys.stdout).run(suite)
    failed = len(result.failures) + len(result.errors)
    print(f"{result.testsRun - failed - len(result.skipped)}/{result.testsRun} passed")
    raise SystemExit(0 if result.wasSuccessful() else 1)
