#!/usr/bin/env python3
"""Offline self-tests; run with ../../.venv/bin/python test_rdf_prose_pdf.py.

Only missing ReportLab is substituted, at its public rendering boundary. The
stand-in records layout requests; it does NOT validate actual PDF rendering.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))

HAS_REPORTLAB = importlib.util.find_spec("reportlab") is not None


def reportlab_standin():
    """Minimal rendering API only, installed only if ReportLab is missing."""
    modules = {}
    for name in ("reportlab", "reportlab.lib", "reportlab.lib.colors",
                 "reportlab.lib.enums", "reportlab.lib.pagesizes",
                 "reportlab.lib.styles", "reportlab.lib.units",
                 "reportlab.platypus"):
        modules[name] = types.ModuleType(name)
    modules["reportlab.lib.colors"].HexColor = lambda value: value
    modules["reportlab.lib.enums"].TA_JUSTIFY = 4
    modules["reportlab.lib.enums"].TA_LEFT = 0
    modules["reportlab.lib.pagesizes"].LETTER = (612, 792)
    modules["reportlab.lib.units"].inch = 72

    class Style:
        def __init__(self, name, **kwargs):
            self.name = name
            self.__dict__.update(kwargs)

    class Styles(dict):
        def add(self, style):
            self[style.name] = style

    modules["reportlab.lib.styles"].ParagraphStyle = Style
    modules["reportlab.lib.styles"].getSampleStyleSheet = lambda: Styles(
        {name: Style(name) for name in ("Title", "Normal", "Heading2", "BodyText")})

    class Flowable:
        def __init__(self, *args, **kwargs):
            self.args = args
            self.kwargs = kwargs

    class Document:
        def __init__(self, path, **kwargs):
            self.path = path
            self.kwargs = kwargs

        def build(self, flow):
            # Deliberately not a PDF: tests must never mistake this for one.
            Path(self.path).write_text(json.dumps({
                "document": self.kwargs,
                "paragraphs": [item.args[0] for item in flow
                               if type(item).__name__ == "Paragraph"],
                "page_breaks": sum(type(item).__name__ == "PageBreak" for item in flow),
            }), encoding="utf-8")

    platypus = modules["reportlab.platypus"]
    for name in ("Paragraph", "Spacer", "HRFlowable", "PageBreak"):
        setattr(platypus, name, type(name, (Flowable,), {}))
    platypus.SimpleDocTemplate = Document
    return modules


# Remove only our stand-ins: restoring the entire module dictionary would
# unload newly imported rdflib classes and break isinstance checks on reimport.
_standins = reportlab_standin() if not HAS_REPORTLAB else {}
sys.modules.update(_standins)
spec = importlib.util.spec_from_file_location("rdf_prose_pdf_under_test", HERE / "main.py")
M = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = M
try:
    spec.loader.exec_module(M)
finally:
    for _name in _standins:
        sys.modules.pop(_name, None)
    sys.modules.pop(spec.name, None)

from rdflib import Graph, Literal, URIRef  # noqa: E402
from rdflib.plugins.parsers.notation3 import BadSyntax  # noqa: E402

TTL = '''# source: book & notes
# generated: fixed
# pos_model: sample
# method: deterministic
# base: https://example.invalid/
# run_id: run-1
# ignored: hidden
@prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix skos: <http://www.w3.org/2004/02/skos/core#> .
@prefix prop: <https://faz.ai/kb/prop/> .
@prefix ex: <https://example.invalid/> .
ex:alice a skos:Concept; rdfs:label "alice & friends" .
ex:zebra a skos:Concept .
prop:be a rdf:Property; rdfs:label "be" .
prop:have a rdf:Property; rdfs:label "have" .
ex:c a rdf:Statement; rdf:subject ex:zebra; rdf:predicate prop:have;
 rdf:object "stripes"; prop:occursAt "run/0002/0001"; prop:seq 1 .
ex:b a rdf:Statement; rdf:subject ex:alice; rdf:predicate prop:have;
 rdf:object "books"; prop:occursAt "run/0001/0002"; prop:seq 2 .
ex:a a rdf:Statement; rdf:subject ex:alice; rdf:predicate prop:be;
 rdf:object "curious <reader>"; prop:occursAt "run/0001/0001"; prop:seq 1 .
ex:incomplete a rdf:Statement; rdf:subject ex:alice .
'''


class ProseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=ROOT / "_tmp")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.graph = self.root / "input graph.ttl"
        self.graph.write_text(TTL, encoding="utf-8")
        env = {"ST_ROOT": str(self.root), "ST_VAR": str(self.root / "var"),
               "ST_RUN_ID": "test-run", "PYTHONDONTWRITEBYTECODE": "1"}
        self.environment = patch.dict(os.environ, env)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        # Fail immediately if any dependency attempts a network connection.
        self.network = patch("socket.socket.connect", side_effect=AssertionError("network forbidden"))
        self.network.start()
        self.addCleanup(self.network.stop)

    def invoke(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", ["rdf-prose-pdf", *map(str, args)]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            result = M.main()
        self.assertEqual(err.getvalue(), "")
        return result, out.getvalue()

    def test_cli_defaults_and_options(self):
        args = M.build_parser().parse_args([str(self.graph)])
        self.assertEqual((args.graph, args.output, args.title), (self.graph, None, None))
        for flag in ("-o", "--output"):
            args = M.build_parser().parse_args([str(self.graph), flag, "out.pdf", "--title", "A title"])
            self.assertEqual((args.output, args.title), (Path("out.pdf"), "A title"))

    def test_cli_usage_errors(self):
        usage = "usage: rdf-prose-pdf [-h] [-o OUTPUT] [--title TITLE] graph\n"
        for argv, message in (([], "the following arguments are required: graph"),
                              ([str(self.root / "absent")], f"argument graph: graph not found: {self.root / 'absent'}"),
                              ([str(self.root)], f"argument graph: graph not found: {self.root}"),
                              ([str(self.graph), "--wat"], "unrecognized arguments: --wat")):
            with self.subTest(argv=argv):
                err = io.StringIO()
                with patch.object(sys, "argv", ["rdf-prose-pdf", *argv]), contextlib.redirect_stderr(err):
                    with self.assertRaises(SystemExit) as caught:
                        M.main()
                self.assertEqual(caught.exception.code, 2)
                self.assertEqual(err.getvalue(), usage + f"rdf-prose-pdf: error: {message}\n")

    def test_metadata_leading_comments_only(self):
        self.graph.write_bytes(b"# key: first\n## key: second: value\n# no colon\n# bad: \xff\n\n# late: ignored\n")
        self.assertEqual(M.header_metadata(self.graph), {"key": "second: value", "bad": "\ufffd"})

    def test_humanize_label_literal_and_iri(self):
        self.assertEqual(M.humanize("Explicit", URIRef("https://x/ignored")), "Explicit")
        self.assertEqual(M.humanize("", Literal("literal text")), "literal text")
        self.assertEqual(M.humanize("", URIRef("https://x/a_b/")), "a b")
        self.assertEqual(M.humanize("", URIRef("https://x/ns#some_name")), "some name")

    def test_load_statements_sort_labels_and_incomplete(self):
        actual = M.load_statements(Graph().parse(data=TTL, format="turtle"))
        self.assertEqual(actual, [
            M.Statement("alice & friends", "be", "curious <reader>", "0001", "0001", 1),
            M.Statement("alice & friends", "have", "books", "0001", "0002", 2),
            M.Statement("zebra", "have", "stripes", "0002", "0001", 1)])

    def test_load_missing_address_sequence_and_token_tiebreak(self):
        graph = Graph()
        for name, address in (("z", ""), ("b", "run/0001/0002"),
                              ("a", "run/0001/0001"), ("p", "run/0002")):
            node = URIRef("https://x/" + name)
            for predicate, obj in ((M.RDF.type, M.RDF.Statement), (M.RDF.subject, URIRef("https://x/no_label")),
                                   (M.RDF.predicate, URIRef("https://x/rel_name")), (M.RDF.object, Literal(name))):
                graph.add((node, predicate, obj))
            if address:
                graph.add((node, M.PROP.occursAt, Literal(address)))
        rows = M.load_statements(graph)
        self.assertEqual([s.obj for s in rows], ["z", "a", "b", "p"])
        self.assertEqual([(s.paragraph, s.token, s.seq) for s in rows],
                         [("0000", "0000", 0), ("0001", "0001", 0), ("0001", "0002", 0), ("0002", "0000", 0)])
        self.assertTrue(all(s.subject == "no label" and s.predicate == "rel name" for s in rows))

    def test_dictionary_sorted_and_fallback(self):
        graph = Graph().parse(data=TTL, format="turtle")
        graph.add((URIRef("https://x/Bear/"), M.RDF.type, M.SKOS.Concept))
        self.assertEqual(M.dictionary(graph, M.SKOS.Concept),
                         [("alice & friends", "alice"), ("Bear", "Bear"), ("zebra", "zebra")])
        self.assertEqual(M.dictionary(Graph(), M.RDF.Property), [])

    def test_prose_fixups_merging_and_escaping(self):
        for raw, expected in (("be", "is"), ("have", "has"), ("  look_at ", "look at"), ("", "")):
            self.assertEqual(M.predicate_phrase(raw), expected)
        rows = [M.Statement("alice", "be", " curious ", "1", "1", 1),
                M.Statement("alice", "have", "books", "1", "2", 2),
                M.Statement("bob", "look_at", "stars", "1", "3", 3),
                M.Statement("alice", "be", "happy", "1", "4", 4)]
        self.assertEqual(M.weave_paragraph(rows), "Alice is curious; it has books. Bob look at stars. Alice is happy.")
        self.assertEqual(M.weave_paragraph([]), "")
        self.assertEqual(M.sentence(M.Statement("", "be", " here ", "", "", 0)), " is here.")
        self.assertEqual(M.esc('<x> & "y"'), '&lt;x&gt; &amp; "y"')

    def test_styles(self):
        styles = M.build_styles()
        self.assertEqual(styles["DocTitle"].fontSize, 24)
        self.assertEqual(styles["Body"].leading, 17)
        self.assertEqual(styles["Body"].alignment, 4)
        self.assertEqual(styles["Gloss"].leftIndent, 10)

    def assert_main_error(self, message, output=None):
        output = output or self.root / "prose.pdf"
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", ["rdf-prose-pdf", str(self.graph), "-o", str(output)]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            result = M.main()
        self.assertEqual(result, 1)
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(err.getvalue(), f"rdf-prose-pdf: error: {message}\n")
        self.assertFalse(output.exists())

    def test_invalid_sequence(self):
        for value in ('"bad"', '1.5'):
            with self.subTest(value=value):
                self.graph.write_text(TTL.replace('prop:seq 1 .\nex:incomplete',
                                                     f'prop:seq {value} .\nex:incomplete'), encoding="utf-8")
                message = ("statement https://example.invalid/a: prop:seq must be an integer "
                           f"(got: {value.strip(chr(34))!r})")
                self.assert_main_error(message)
                with self.assertRaises(M.GraphError) as caught:
                    M.load_statements(Graph().parse(self.graph, format="turtle"))
                self.assertEqual(str(caught.exception), message)

    def test_invalid_paragraph(self):
        self.check_invalid_address("run/bad/0001")

    def test_invalid_token(self):
        self.check_invalid_address("run/0001/bad")

    def check_invalid_address(self, address):
        self.graph.write_text(TTL.replace("run/0001/0001", address), encoding="utf-8")
        message = ("statement https://example.invalid/a: prop:occursAt must have integer "
                   f"paragraph/token parts (got: {address!r})")
        self.assert_main_error(message)
        with self.assertRaises(M.GraphError) as caught:
            M.load_statements(Graph().parse(self.graph, format="turtle"))
        self.assertEqual(str(caught.exception), message)

    def test_main_default_and_explicit_outputs(self):
        for extra, path in (([], self.root / "prose.pdf"),
                            (["--output", str(self.root / "custom.pdf"), "--title", "Custom <title>"], self.root / "custom.pdf")):
            result, stdout = self.invoke(self.graph, *extra)
            self.assertEqual(result, 0)
            self.assertEqual(stdout, f"{path}\nstatements: 3 · paragraphs: 2 · concepts: 2 · predicates: 2\n")
            self.assertTrue(path.is_file())
            if not HAS_REPORTLAB:
                doc = json.loads(path.read_text())
                self.assertEqual(doc["document"]["title"], "Custom <title>" if extra else f"Extended Prose — {self.root.name}")
                self.assertEqual(doc["document"]["author"], "rdf_prose_pdf")
                self.assertEqual(doc["page_breaks"], 1)
                paragraphs = doc["paragraphs"]
                self.assertIn("Narrative", paragraphs)
                self.assertIn("Alice &amp; friends is curious &lt;reader&gt;; it has books.", paragraphs)
                self.assertIn("Entity glossary (2)", paragraphs)
                self.assertIn("Relation index (2)", paragraphs)
                self.assertIn("<b>source:</b> book &amp; notes", paragraphs)
                for key, value in (("generated", "fixed"), ("pos_model", "sample"),
                                   ("method", "deterministic"), ("base", "https://example.invalid/"),
                                   ("run_id", "run-1")):
                    self.assertIn(f"<b>{key}:</b> {value}", paragraphs)
                self.assertIn("<b>alice &amp; friends</b> &nbsp;<font color='#98a2b3' size='9'>kb:alice</font>", paragraphs)
                self.assertIn("<b>be</b> &nbsp;<font color='#98a2b3' size='9'>prop:be</font>", paragraphs)
                self.assertIn("Custom &lt;title&gt;" if extra else f"Extended Prose — {self.root.name}", paragraphs)
                self.assertFalse(any("hidden" in p for p in paragraphs))
                self.assertLess(paragraphs.index("Alice &amp; friends is curious &lt;reader&gt;; it has books."),
                                paragraphs.index("Zebra has stripes."))
            else:
                self.assertTrue(path.read_bytes().startswith(b"%PDF-"))

    def test_main_empty_graph(self):
        self.graph.write_text("", encoding="utf-8")
        result, stdout = self.invoke(self.graph)
        self.assertEqual(result, 0)
        self.assertEqual(stdout, f"{self.root / 'prose.pdf'}\nstatements: 0 · paragraphs: 0 · concepts: 0 · predicates: 0\n")

    def test_main_malformed_graph(self):
        self.graph.write_text("not valid turtle !!!", encoding="utf-8")
        with self.assertRaises(BadSyntax) as caught:
            Graph().parse(self.graph, format="turtle")
        self.assert_main_error(f"cannot parse {self.graph} as Turtle: {caught.exception}")

    def test_main_creates_output_parent(self):
        output = self.root / "missing" / "nested" / "out.pdf"
        result, stdout = self.invoke(self.graph, "-o", output)
        self.assertEqual(result, 0)
        self.assertEqual(stdout, f"{output}\nstatements: 3 · paragraphs: 2 · concepts: 2 · predicates: 2\n")
        self.assertTrue(output.is_file())
        if HAS_REPORTLAB:
            self.assertTrue(output.read_bytes().startswith(b"%PDF-"))

    def test_main_output_parent_is_file(self):
        parent = self.root / "blocked"
        parent.write_text("keep me", encoding="utf-8")
        with self.assertRaises(OSError) as caught:
            parent.mkdir(parents=True, exist_ok=True)
        self.assert_main_error(str(caught.exception), parent / "out.pdf")
        self.assertEqual(parent.read_text(), "keep me")

    def test_main_output_write_error(self):
        output = self.root / "out.pdf"
        error = PermissionError(13, "Permission denied", str(output))
        with patch.object(M, "render_pdf", side_effect=error):
            self.assert_main_error(str(error), output)

    def test_manpage_exit_status(self):
        self.assertIn("#     1  unreadable/malformed graph or output not writable\n",
                      (HERE / "main.py").read_text())

    def test_launcher_help_and_error(self):
        # The launcher has no external converters. Its Python fallback is the
        # only runtime command; record exact argv, then run the real source.
        fakebin = self.root / "bin"
        fakebin.mkdir()
        record = self.root / "argv.json"
        shim = fakebin / "python3"
        shim.write_text(f"#!{sys.executable}\nimport json, os, sys\n"
                        "from pathlib import Path\n"
                        "Path(os.environ['ARGV_RECORD']).write_text(json.dumps(sys.argv[1:]))\n"
                        "os.execv(sys.executable, [sys.executable, *sys.argv[1:]])\n")
        shim.chmod(0o755)
        env = dict(os.environ, PATH=str(fakebin) + os.pathsep + os.environ["PATH"],
                   ARGV_RECORD=str(record), NO_COLOR="1")
        # Use a temporary launcher tree: real launcher, st-man, common.sh and
        # cli.py; source bytes are unchanged. No repo-local venv or .env reads.
        for relative in ("bin/rdf-prose-pdf", "bin/st-man", "lib/common.sh",
                         "tools/rdf-prose-pdf/main.py", "tools/rdf-prose-pdf/cli.py"):
            target = self.root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((ROOT / relative).read_bytes())
            target.chmod((ROOT / relative).stat().st_mode & 0o777)
        launcher = self.root / "bin/rdf-prose-pdf"
        help_run = subprocess.run([str(launcher), "--help"], cwd=self.root, env=env, text=True, capture_output=True)
        source = (HERE / "main.py").read_text()
        block = source.split("# MANPAGE >>>\n", 1)[1].split("# MANPAGE <<<", 1)[0]
        expected = "\n".join(line[2:] if line.startswith("# ") else line[1:] for line in block.splitlines()) + "\n"
        self.assertEqual((help_run.returncode, help_run.stdout, help_run.stderr), (0, expected, ""))
        self.assertFalse(record.exists())
        missing = self.root / "absent.ttl"
        error_run = subprocess.run([str(launcher), str(missing)], cwd=self.root, env=env, text=True, capture_output=True)
        self.assertEqual(json.loads(record.read_text()), [str(self.root / "tools/rdf-prose-pdf/main.py"), str(missing)])
        self.assertEqual(error_run.stdout, "")
        if HAS_REPORTLAB:
            self.assertEqual(error_run.returncode, 2)
            self.assertTrue(error_run.stderr.endswith(f"rdf-prose-pdf: error: argument graph: graph not found: {missing}\n"))
        else:
            self.assertEqual(error_run.returncode, 1)
            self.assertTrue(error_run.stderr.endswith("ModuleNotFoundError: No module named 'reportlab'\n"))

    def test_repository_launcher_help_and_error(self):
        env = dict(os.environ, NO_COLOR="1")
        launcher = ROOT / "bin/rdf-prose-pdf"
        help_run = subprocess.run([str(launcher), "--help"], cwd=self.root,
                                  env=env, text=True, capture_output=True)
        self.assertEqual(help_run.returncode, 0)
        self.assertEqual(help_run.stderr, "")
        self.assertIn("rdf-prose-pdf GRAPH.ttl [-o OUT.pdf] [--title TITLE]", help_run.stdout)
        missing = self.root / "absent.ttl"
        error_run = subprocess.run([str(launcher), str(missing)], cwd=self.root,
                                   env=env, text=True, capture_output=True)
        self.assertEqual(error_run.stdout, "")
        self.assertIn(error_run.returncode, (1, 2))
        if error_run.returncode == 2:
            self.assertTrue(error_run.stderr.endswith(
                f"rdf-prose-pdf: error: argument graph: graph not found: {missing}\n"))
        else:
            # The launcher can select a different interpreter from the repo venv.
            self.assertRegex(error_run.stderr, r"ModuleNotFoundError: No module named '(reportlab|rdflib)'\n$")

    @unittest.skipUnless(HAS_REPORTLAB, "SKIP real PDF rendering: reportlab is not installed")
    def test_real_pdf_rendering(self):
        self.invoke(self.graph)
        data = (self.root / "prose.pdf").read_bytes()
        self.assertTrue(data.startswith(b"%PDF-"))
        self.assertTrue(data.rstrip().endswith(b"%%EOF"))


if __name__ == "__main__":
    if not HAS_REPORTLAB:
        print("SKIP real PDF validation: reportlab missing; layout API uses a ReportLab-only stand-in", flush=True)
    result = unittest.TextTestRunner(stream=sys.stdout, verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(ProseTests))
    passed = result.testsRun - len(result.failures) - len(result.errors) - len(result.skipped)
    print(f"{passed}/{result.testsRun - len(result.skipped)} passed", flush=True)
    raise SystemExit(0 if result.wasSuccessful() else 1)
