#!/usr/bin/env python3
"""Offline regression tests; run from this folder with ../../.venv/bin/python.

Only stdlib dependencies. All fixtures, launcher shims and output live in a
TemporaryDirectory. The tool has no external programs beyond its launcher
runtime; the python3 shim records exact argv before executing the real module.
Browser-side JavaScript is included in the output but is not executed here.
"""
from __future__ import annotations

import contextlib
import html
import importlib.util
import io
import json
import math
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
SOURCE = Path(__file__).resolve().with_name("main.py")
ROOT = SOURCE.parents[2]
_spec = importlib.util.spec_from_file_location("lexicon_html_under_test", SOURCE)
M = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(M)


def entry(token, count, index, ulid=None):
    return {"token": token, "canonical": token, "count": count,
            "first_index": index, "ulid": ulid or f"U{index}",
            "positions": list(range(index, index + count))}


def document():
    return {"ulid": "DOC<&", "lexicon": [entry("cat", 3, 1),
            entry("sat", 2, 4), entry("ran", 1, 6)],
            "paragraphs": [{"address": "DOC/1", "index": 1,
                            "text": "Cat <cat> cat sat sat ran."}]}


def chart_rows(fragment):
    return re.findall(r'<div class="barrow"(?: data-ulid="([^"]*)")?>'
                      r'<span class="bl">(.*?)</span>.*?width:([\d.]+)%.*?'
                      r'<span class="bc">(.*?)</span></div>', fragment)


class LexiconHtmlTests(unittest.TestCase):
    def test_usage_status_before_side_effects(self):
        source = Path(__file__).resolve().with_name("main.py")
        with tempfile.TemporaryDirectory() as scratch:
            env = {**os.environ, "ST_VAR": scratch, "ST_RUN_ID": "usage-test"}
            cases = [[] + ["--unknown-option"], ['--title']]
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
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.env = {"PATH": os.defpath, "HOME": str(self.tmp),
                    "ST_ROOT": str(self.tmp), "ST_VAR": str(self.tmp / "var"),
                    "ST_RUN_ID": "test-run", "NO_COLOR": "1",
                    "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1"}
        self.enterContext(patch.dict(os.environ, self.env, clear=True))

    def call_main(self, argv, raw="", tty=False):
        stdin = io.StringIO(raw)
        stdin.isatty = lambda: tty
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(sys, "stdin", stdin), contextlib.redirect_stdout(stdout), \
                contextlib.redirect_stderr(stderr):
            try:
                rc = M.main(argv)
            except SystemExit as exc:
                rc = exc.code
        return rc, stdout.getvalue(), stderr.getvalue()

    def test_casefold_map_and_escape(self):
        first = entry("Straße", 2, 1)
        last = entry("STRASSE", 1, 3)
        self.assertEqual(M.build_lexicon_map({}), {})
        self.assertEqual(M.build_lexicon_map({"lexicon": [first, last]}),
                         {"strasse": last})
        self.assertEqual(M._esc('<&>"\''), '&lt;&amp;&gt;&quot;&#x27;')
        self.assertEqual(M._esc(42), "42")
        self.assertEqual(M._pct(1, 3), "33.3%")
        self.assertEqual(M._pct(1, 0), "0.0%")

    def test_paragraph_modes_and_exact_preservation(self):
        for mode, token, text in (("word", "strasse", " Straße,<&! \n"),
                                  ("wordpunct", "!", " !? & \n"),
                                  ("whitespace", "cat!", " Cat!\t<& \n")):
            with self.subTest(mode=mode):
                item = entry(token, 3, 1, 'U"&')
                lex = M.build_lexicon_map({"lexicon": [item]})
                out = M.render_paragraph(text, lex, mode, math.log(4))
                matched = {"word": "Straße", "wordpunct": "!",
                           "whitespace": "Cat!"}[mode]
                span = (f'<span class="tok" data-ulid="U&quot;&amp;"'
                        f' style="--heat:1.000" title="{html.escape(token)} · 3×'
                        f' · U&quot;&amp;">{matched}</span>')
                self.assertEqual(out, html.escape(text).replace(matched, span))
                self.assertEqual(html.unescape(re.sub(r"<[^>]*>", "", out)), text)
        self.assertEqual(M.render_paragraph("<>& \n", {}, "word", 0),
                         "&lt;&gt;&amp; \n")
        self.assertIn('--heat:0.000', M.render_paragraph(
            "zero", {"zero": entry("zero", 0, 1)}, "word", 0))
        self.assertIn('--heat:0.500', M.render_paragraph(
            "one", {"one": entry("one", 1, 1)}, "word", math.log(4)))

    def test_ngrams_stay_in_paragraphs_and_limits(self):
        tokens = [["a", "b", "a", "b", "c"], ["d", "e"]]
        self.assertEqual(M.count_ngrams(tokens, 2),
                         {("a", "b"): 2, ("b", "a"): 1,
                          ("b", "c"): 1, ("d", "e"): 1})
        self.assertEqual(M.count_ngrams(tokens, 3),
                         {("a", "b", "a"): 1, ("b", "a", "b"): 1,
                          ("a", "b", "c"): 1})
        self.assertEqual(M.count_ngrams(tokens, 4),
                         {("a", "b", "a", "b"): 1, ("b", "a", "b", "c"): 1})
        self.assertEqual(M.count_ngrams([], 2), {})
        self.assertEqual(M._phrase_rows([], 0), "")
        self.assertIn('width:0.00%', M._phrase_rows([(("<&", "x"), 0)], 0))
        for limit in (1, 0, -4):
            out = M._ngram_panel(tokens, 2, "Bigrams", limit)
            self.assertIn("4 distinct · 1 repeated", out)
            self.assertEqual(out.count('class="prow"'), 1)
            self.assertIn('<div class="pl">a b</div>', out)
        self.assertEqual(M._ngram_panel([], 4, "Quadgrams", 15),
                         '<div class="panel"><h3>Quadgrams <small>0 distinct · '
                         '0 repeated</small></h3><div class="chart phrases"></div></div>')

    def test_dashboard_stats_charts_and_table(self):
        data = document()
        out = M.build_html(data, title='T <&"', top_n=2, phrases_n=1)
        self.assertTrue(out.startswith("<!doctype html>\n"))
        self.assertTrue(out.endswith("</html>\n"))
        self.assertIn('<title>T &lt;&amp;&quot;</title>', out)
        self.assertIn('<h1>T &lt;&amp;&quot;</h1>', out)
        self.assertIn('<code>DOC&lt;&amp;</code> · 1 paragraphs', out)
        for label, value in (("Tokens", "6"), ("Unique words", "3"),
                             ("Type/token ratio", "50.0%"),
                             ("Hapax (seen once)", "1 <small>(33.3%)</small>"),
                             ("Most frequent", "cat <small>(3×)</small>")):
            self.assertIn(f'<div class="k">{label}</div><div class="v">{value}</div>', out)
        self.assertEqual(chart_rows(out)[:2],
                         [("U1", "cat", "100.00", "3"),
                          ("U4", "sat", "66.67", "2")])
        self.assertIn('<h3>Top 2 words</h3>', out)
        self.assertEqual(out.count('class="prow"'), 3)
        for gram in ("cat cat", "cat cat cat", "cat cat cat sat"):
            self.assertIn(f'<div class="pl">{gram}</div>', out)
        self.assertIn('<section class="para" id="DOC/1">', out)
        self.assertEqual(out.count('class="tok"'), 6)
        self.assertIn('<tr id="lex-U1" data-ulid="U1" data-token="cat">'
                      '<td><code>U1</code></td><td>cat</td><td><code>cat</code></td>'
                      '<td class="num">3</td><td class="num">1</td>'
                      '<td class="pos">1, 2, 3</td></tr>', out)
        self.assertNotRegex(out, r'@[A-Z]+@')
        self.assertNotRegex(out, r'<(?:script|link)[^>]*(?:src|href)=')
        for control in ('id="heat" aria-pressed="false"', 'id="filter"',
                        'id="lex"', '<style>', '<script>'):
            self.assertIn(control, out)

    def test_frequency_bucket_boundaries_and_tie_order(self):
        counts = [1, 2, 3, 5, 6, 10, 11, 25, 26, 100, 101, 1000]
        lex = [entry(f"w{i}", c, i) for i, c in enumerate(counts)]
        data = {"lexicon": lex, "paragraphs": []}
        out = M.build_html(data, top_n=1)
        self.assertEqual(chart_rows(out)[1:],
                         [("", label, width, count) for label, width, count in
                          [("1", "50.00", "1"), ("2", "50.00", "1"),
                           ("3–5", "100.00", "2"), ("6–10", "100.00", "2"),
                           ("11–25", "100.00", "2"), ("26–100", "100.00", "2"),
                           ("100+", "100.00", "2")]])
        data["lexicon"] = [entry("late", 2, 9), entry("early", 2, 1)]
        for limit in (0, -3, 1):
            out = M.build_html(data, top_n=limit)
            self.assertEqual(chart_rows(out)[0], ("U1", "early", "100.00", "2"))
            self.assertEqual(len(chart_rows(out)), 8)

    def test_build_tokenizers_and_untrusted_metadata(self):
        data = {"lexicon": [entry("cat", 1, 1), entry("!", 1, 2),
                            entry("cat!", 1, 3)],
                "paragraphs": [{"address": 'P"<&', "index": "<1>",
                                "text": "CAT! cat!"}]}
        for mode, tokens, phrase in (("word", 2, "cat cat"),
                                     ("wordpunct", 4, "cat !"),
                                     ("whitespace", 2, "cat! cat!")):
            with self.subTest(mode=mode):
                out = M.build_html(data, mode=mode)
                self.assertEqual(out.count('class="tok"'), tokens)
                self.assertIn(f'<div class="pl">{phrase}</div>', out)
                self.assertIn('id="P&quot;&lt;&amp;"', out)
                self.assertIn('¶ &lt;1&gt;', out)
        malicious = entry('<tag>&"', 1, 1, 'U"<&')
        malicious.pop("positions")
        data = {"lexicon": [malicious], "paragraphs": []}
        out = M.build_html(data)
        self.assertIn('id="lex-U&quot;&lt;&amp;"', out)
        self.assertIn('data-token="&lt;tag&gt;&amp;&quot;"', out)
        self.assertIn('<td>&lt;tag&gt;&amp;&quot;</td>', out)
        self.assertIn('<td class="pos"></td>', out)
        self.assertIn('<span class="bl">&lt;tag&gt;&amp;&quot;</span>', out)
        self.assertNotIn('<tag>', out)

    def test_empty_document_and_metadata_overrides(self):
        data = {"lexicon": [], "paragraphs": []}
        out = M.build_html(data)
        self.assertIn('<title>Lexicon view</title>', out)
        self.assertIn('<h3>Top 0 words</h3>', out)
        self.assertIn('<div class="v">—</div>', out)
        self.assertIn('<div class="v">0.0%</div>', out)
        self.assertEqual(len(chart_rows(out)), 7)
        self.assertTrue(all(row[2:] == ("0.00", "0") for row in chart_rows(out)))
        data.update(token_count=1234, unique_tokens=100, paragraph_count=9)
        out = M.build_html(data)
        self.assertIn('<div class="v">1,234</div>', out)
        self.assertIn('<div class="v">100</div>', out)
        self.assertIn('<div class="v">8.1%</div>', out)
        self.assertIn('</code> · 9 paragraphs', out)

    def test_build_validation_errors(self):
        for data in (None, [], "x", {}, {"paragraphs": []}, {"lexicon": []}):
            with self.subTest(data=data), self.assertRaises(ValueError) as exc:
                M.build_html(data)
            self.assertEqual(str(exc.exception),
                             "input is not a doc-envelope --lexicon document "
                             "(missing 'lexicon'/'paragraphs')")
        with self.assertRaises(ValueError) as exc:
            M.build_html(document(), mode="invalid")
        self.assertEqual(str(exc.exception), "unknown tokenizer: invalid")

    def test_main_stdin_defaults_and_explicit_tokenizers(self):
        data = document()
        self.assertEqual(self.call_main([], json.dumps(data)),
                         (0, M.build_html(data), ""))
        for mode in ("word", "wordpunct", "whitespace"):
            args = ["--title", 'Title <&', "--top", "1", "--phrases", "2",
                    "--tokenizer", mode]
            self.assertEqual(self.call_main(args, json.dumps(data)),
                             (0, M.build_html(data, title='Title <&', top_n=1,
                                              phrases_n=2, mode=mode), ""))

    def test_main_file_and_both_output_options(self):
        source = self.tmp / "in.json"
        source.write_text(json.dumps(document()), encoding="utf-8")
        self.assertEqual(self.call_main([str(source)]),
                         (0, M.build_html(document()), ""))
        for option in ("-o", "--output"):
            output = self.tmp / "résultat.html"
            self.assertEqual(self.call_main([str(source), option, str(output)]),
                             (0, "", f"lexicon-html: wrote {output}\n"))
            self.assertEqual(output.read_bytes(), M.build_html(document()).encode("utf-8"))

    def test_main_input_errors_and_hint(self):
        self.assertEqual(self.call_main([], tty=True), (1, "",
                         "lexicon-html: no input: give a FILE or pipe JSON in, e.g. "
                         "`doc-envelope --lexicon notes.md | lexicon-html` (see --help)\n"))
        for raw in ("", "{", "{} trailing"):
            try:
                json.loads(raw)
            except json.JSONDecodeError as exc:
                expected = f"lexicon-html: input is not valid JSON: {exc}\n"
            self.assertEqual(self.call_main([], raw), (1, "", expected))
        message = ("lexicon-html: input is not a doc-envelope --lexicon document "
                   "(missing 'lexicon'/'paragraphs')\n")
        for data in ([], None, "x", {"lexicon": []}, {"paragraphs": []}):
            hint = ("lexicon-html: hint: re-run doc-envelope with --lexicon to "
                    "include the vocabulary\n") if isinstance(data, dict) and "lexicon" not in data else ""
            self.assertEqual(self.call_main([], json.dumps(data)), (1, "", message + hint))

    def test_main_read_and_write_errors(self):
        missing = self.tmp / "missing.json"
        self.assertEqual(self.call_main([str(missing)]), (1, "",
                         f"lexicon-html: cannot read input: [Errno 2] No such file or directory: '{missing}'\n"))
        output = self.tmp / "absent" / "out.html"
        self.assertEqual(self.call_main(["-o", str(output)], json.dumps(document())),
                         (1, "", f"lexicon-html: cannot write output: [Errno 2] No such file or directory: '{output}'\n"))
        self.assertFalse(output.parent.exists())

    def test_main_argument_errors_and_help(self):
        usage = ("usage: lexicon-html [-h] [--tokenizer {word,wordpunct,whitespace}]\n"
                 "                    [--title TITLE] [--top TOP] [--phrases PHRASES]\n"
                 "                    [-o OUTPUT] [--self-test]\n                    [path]\n")
        for args, error in ((["--tokenizer", "bad"], "argument --tokenizer: invalid choice: 'bad' (choose from word, wordpunct, whitespace)"),
                            (["--top", "x"], "argument --top: invalid int value: 'x'"),
                            (["--phrases", "x"], "argument --phrases: invalid int value: 'x'"),
                            (["--unknown"], "unrecognized arguments: --unknown"),
                            (["--output"], "argument -o/--output: expected one argument")):
            with self.subTest(args=args):
                self.assertEqual(self.call_main(args),
                                 (2, "", usage + f"lexicon-html: error: {error}\n"))
        rc, stdout, stderr = self.call_main(["--help"])
        self.assertEqual((rc, stderr), (0, ""))
        self.assertTrue(stdout.startswith(usage))
        self.assertIn("Render a doc-envelope --lexicon JSON document as standalone HTML.", stdout)

    def test_self_test_option(self):
        self.assertEqual(self.call_main(["--self-test"], tty=True),
                         (0, "", "lexicon-html: self-test: OK\n"))

    def test_script_entry_and_keyboard_interrupt(self):
        for interrupt in (False, True):
            stdin = io.StringIO(json.dumps(document()))
            if interrupt:
                def interrupted():
                    raise KeyboardInterrupt
                stdin.read = interrupted
            stdout, stderr = io.StringIO(), io.StringIO()
            with patch.object(sys, "argv", [str(SOURCE)]), patch.object(sys, "stdin", stdin), \
                    contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr), \
                    self.assertRaises(SystemExit) as exc:
                runpy.run_path(str(SOURCE), run_name="__main__")
            self.assertEqual(exc.exception.code, 130 if interrupt else 0)
            self.assertEqual(stdout.getvalue(), "" if interrupt else M.build_html(document()))
            self.assertEqual(stderr.getvalue(), "")

    def test_launcher_help_error_success_and_exact_runtime_argv(self):
        shimdir = self.tmp / "bin"
        shimdir.mkdir()
        log = self.tmp / "argv.jsonl"
        shim = shimdir / "python3"
        shim.write_text(f"#!{sys.executable}\nimport json, os, sys\n"
                        f"with open({str(log)!r}, 'a', encoding='utf-8') as f:\n"
                        "    f.write(json.dumps(sys.argv[1:]) + '\\n')\n"
                        f"os.execv({sys.executable!r}, [{sys.executable!r}] + sys.argv[1:])\n",
                        encoding="utf-8")
        shim.chmod(0o755)
        env = dict(os.environ, PATH=str(shimdir) + os.pathsep + os.defpath)
        def launch(args, raw=""):
            return subprocess.run([str(ROOT / "bin/lexicon-html"), *args], input=raw,
                                  text=True, encoding="utf-8", capture_output=True,
                                  env=env, cwd=self.tmp, check=False)
        lines = SOURCE.read_text(encoding="utf-8").splitlines()
        start = lines.index("# MANPAGE >>>") + 1
        end = lines.index("# MANPAGE <<<")
        expected = "\n".join(line[2:] if line.startswith("# ") else line[1:]
                             for line in lines[start:end]) + "\n"
        for flag in ("--help", "-h"):
            result = launch(["--unknown", flag])
            self.assertEqual((result.returncode, result.stdout, result.stderr), (0, expected, ""))
            self.assertFalse(log.exists(), "help must bypass the runtime")
        result = launch([], "{")
        self.assertEqual((result.returncode, result.stdout, result.stderr),
                         (1, "", "lexicon-html: input is not valid JSON: Expecting property name enclosed in double quotes: line 1 column 2 (char 1)\n"))
        args = ["--title", "Launch <&", "--top", "1", "--phrases", "1"]
        result = launch(args, json.dumps(document()))
        self.assertEqual((result.returncode, result.stdout, result.stderr),
                         (0, M.build_html(document(), title="Launch <&", top_n=1, phrases_n=1), ""))
        self.assertEqual([json.loads(line) for line in log.read_text().splitlines()],
                         [[str(SOURCE)], [str(SOURCE), *args]])


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(LexiconHtmlTests)
    result = unittest.TextTestRunner(stream=sys.stdout, verbosity=2).run(suite)
    failed = len(result.failures) + len(result.errors)
    print(f"{result.testsRun - failed}/{result.testsRun} passed")
    sys.exit(0 if result.wasSuccessful() else 1)
