"""rdf-prose-pdf and rdf-article-pdf take the source graph as a required argument.

Both tools once defaulted GRAPH to an absolute path inside one past pos-to-rdf run
on one machine, so a bare invocation silently depended on that host. The graph is
now a required positional, validated by the argument parser: a missing or
nonexistent graph is a usage error (exit 2) that names the graph.

The parsers live in each tool's stdlib-only ``cli.py`` so this contract is tested
without rdflib, reportlab or anthropic installed.
"""

import contextlib
import importlib.util
import io
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TOOLS = ("rdf-prose-pdf", "rdf-article-pdf")


def load_cli(tool: str):
    path = REPO / "tools" / tool / "cli.py"
    spec = importlib.util.spec_from_file_location(
        f"{tool.replace('-', '_')}_cli", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def parse(tool: str, argv: list[str]):
    """-> (namespace or None, exit code or None, captured stderr)."""
    parser = load_cli(tool).build_parser()
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        try:
            return parser.parse_args(argv), None, err.getvalue()
        except SystemExit as exc:
            return None, exc.code, err.getvalue()


class GraphArgumentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.graph = Path(tmp.name) / "graph.ttl"
        self.graph.write_text("", encoding="utf-8")
        self.missing = Path(tmp.name) / "absent.ttl"

    def test_missing_graph_is_a_usage_error(self):
        for tool in TOOLS:
            with self.subTest(tool=tool):
                ns, code, err = parse(tool, [])
                self.assertIsNone(ns)
                self.assertEqual(code, 2)
                self.assertIn("graph", err)

    def test_nonexistent_graph_is_a_usage_error(self):
        for tool in TOOLS:
            with self.subTest(tool=tool):
                ns, code, err = parse(tool, [str(self.missing)])
                self.assertIsNone(ns)
                self.assertEqual(code, 2)
                self.assertIn(f"graph not found: {self.missing}", err)

    def test_directory_is_not_a_graph(self):
        for tool in TOOLS:
            with self.subTest(tool=tool):
                ns, code, err = parse(tool, [str(self.graph.parent)])
                self.assertIsNone(ns)
                self.assertEqual(code, 2)
                self.assertIn("graph not found", err)

    def test_existing_graph_is_accepted_and_output_defaults_to_none(self):
        for tool in TOOLS:
            with self.subTest(tool=tool):
                ns, code, err = parse(tool, [str(self.graph)])
                self.assertIsNone(code, err)
                self.assertEqual(ns.graph, self.graph)
                self.assertIsNone(ns.output)

    def test_prose_options(self):
        ns, code, err = parse("rdf-prose-pdf",
                              [str(self.graph), "-o", "out.pdf", "--title", "T"])
        self.assertIsNone(code, err)
        self.assertEqual(ns.output, Path("out.pdf"))
        self.assertEqual(ns.title, "T")

    def test_article_options(self):
        ns, code, err = parse("rdf-article-pdf", [str(self.graph)])
        self.assertIsNone(code, err)
        self.assertEqual(ns.model, load_cli("rdf-article-pdf").MODEL)
        self.assertFalse(ns.save_json)
        ns, code, err = parse("rdf-article-pdf",
                              [str(self.graph), "--model", "m", "--save-json"])
        self.assertIsNone(code, err)
        self.assertEqual(ns.model, "m")
        self.assertTrue(ns.save_json)


class NoMachinePathTests(unittest.TestCase):
    """No file of either tool may name an absolute path on one host."""

    def test_sources_and_docs_carry_no_home_path(self):
        for tool in TOOLS:
            for path in sorted((REPO / "tools" / tool).glob("*")):
                if path.suffix not in {".py", ".md", ".txt"}:
                    continue
                with self.subTest(file=str(path.relative_to(REPO))):
                    lines = path.read_text(encoding="utf-8").splitlines()
                    hits = [f"{n}: {line.strip()}"
                            for n, line in enumerate(lines, start=1)
                            if "/home/" in line or "DEFAULT_GRAPH" in line]
                    self.assertEqual(hits, [])


if __name__ == "__main__":
    unittest.main()
