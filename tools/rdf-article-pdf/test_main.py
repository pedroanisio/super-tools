#!/usr/bin/env python3
"""Self-test for the command-line failure path of rdf-article-pdf (main.py).

When the model's article fails validation, main() lists every problem on
stderr, writes neither the PDF nor the --save-json file, and exits with status
3. The graph is a real Turtle file read by the real fact extraction (rdflib);
the model step is replaced, so nothing touches the network or a real model.
ReportLab is not needed: it is loaded only to render a validated article.

Run: python3 test_main.py   (prints "N/M passed"; exit status 1 on failure)
"""

from __future__ import annotations

import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import article as A  # noqa: E402
import main as M  # noqa: E402
from test_article import FakeClient  # noqa: E402

GRAPH = """\
@prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix prop: <https://faz.ai/kb/prop/> .
@prefix ex: <https://example.org/> .

ex:st1 a rdf:Statement ;
    rdf:subject ex:captain ; rdf:predicate prop:scored ; rdf:object ex:winner ;
    prop:seq 1 .
ex:captain rdfs:label "the captain" .
ex:winner rdfs:label "the winning goal" .
"""


class InvalidArticle(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.dir = Path(self._dir.name)
        self.graph = self.dir / "graph.ttl"
        self.graph.write_text(GRAPH, encoding="utf-8")
        self.pdf = self.dir / "out.pdf"

    def tearDown(self):
        self._dir.cleanup()

    def run_main(self, compose):
        err = io.StringIO()
        with mock.patch.object(M, "compose_article", compose), \
                contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = M.main([str(self.graph), "-o", str(self.pdf), "--save-json"])
        return code, err.getvalue()

    def assertNothingWritten(self):
        self.assertFalse(self.pdf.exists())
        self.assertFalse(self.pdf.with_suffix(".json").exists())
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["graph.ttl"])

    def test_usage_errors_exit_2_before_processing(self):
        for argv in ([], [str(self.graph), "--unknown"], ["--model"],
                     [str(self.dir / "missing.ttl")]):
            with self.subTest(argv=argv), mock.patch.object(M, "extract_facts") as extract, \
                    mock.patch.object(M, "compose_article") as compose, \
                    contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as exc:
                    M.main(argv)
                self.assertEqual(exc.exception.code, 2)
                extract.assert_not_called()
                compose.assert_not_called()
                self.assertNothingWritten()

    def test_empty_graph_exits_1_without_model_or_output(self):
        self.graph.write_text("# empty graph\n", encoding="utf-8")
        compose = mock.Mock(side_effect=AssertionError("model must not run"))
        code, err = self.run_main(compose)
        self.assertEqual(code, 1)
        self.assertIn("no statements found in graph", err)
        compose.assert_not_called()
        self.assertNothingWritten()

    def test_invalid_article_exits_3_and_writes_nothing(self):
        seen = []

        def compose(facts, **_kwargs):
            seen.append(facts)
            raise A.ArticleInvalid(["headline: blank", "key_facts: 0 items"])

        code, err = self.run_main(compose)
        self.assertEqual(code, 3)
        self.assertEqual(seen[0]["triples"], ["the captain — scored — the winning goal"])
        self.assertIn("failed validation; no PDF written", err)
        self.assertIn("  - headline: blank", err)
        self.assertIn("  - key_facts: 0 items", err)
        self.assertNothingWritten()

    def test_reply_nested_too_deeply_exits_3_and_writes_nothing(self):
        client = FakeClient("[" * 20000 + "]" * 20000)

        def compose(facts, *, model, repo_root):
            return A.compose_article(facts, model=model, repo_root=repo_root, client=client)

        code, err = self.run_main(compose)
        self.assertEqual(code, 3)
        self.assertEqual(len(client.messages.calls), 1)
        self.assertIn("  - the reply is nested too deeply to decode", err)
        self.assertNothingWritten()


def main() -> int:
    suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
    result = unittest.TextTestRunner(verbosity=2, stream=sys.stdout).run(suite)
    total = result.testsRun
    failed = len(result.failures) + len(result.errors)
    print(f"\n{total - failed}/{total} passed")
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
