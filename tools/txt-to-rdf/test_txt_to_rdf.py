#!/usr/bin/env python3
"""Offline self-tests; run from this folder with ../../.venv/bin/python.

No credentials, repository .env, external services, or output directories are used.
External API and reasoning boundaries use minimal offline fake modules.
"""
from __future__ import annotations

import argparse
import builtins
import contextlib
import copy
import dataclasses
import hashlib
import importlib.util
import io
import json
import logging
import os
import runpy
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

# Import without writing bytecode into the checkout, also under unittest/trace.
sys.dont_write_bytecode = True
SOURCE = Path(__file__).resolve().with_name("main.py")
REPO = SOURCE.parents[2]
spec = importlib.util.spec_from_file_location("txt_to_rdf_under_test", SOURCE)
M = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = M
spec.loader.exec_module(M)
HAS_ANTHROPIC = importlib.util.find_spec("anthropic") is not None
HAS_RDFLIB = importlib.util.find_spec("rdflib") is not None


def triple(subject="base:alice", predicate="rdfs:label", obj="Alice", **fields):
    return dict(subject=subject, predicate=predicate, object=obj,
                object_kind=fields.pop("object_kind", "literal"),
                datatype=fields.pop("datatype", ""),
                language=fields.pop("language", ""), **fields)


class TxtToRdfTests(unittest.TestCase):
    def setUp(self):
        root_logger = logging.getLogger()
        original_handlers = root_logger.handlers[:]
        original_level = root_logger.level

        def restore_logging():
            for handler in root_logger.handlers[:]:
                if handler not in original_handlers:
                    root_logger.removeHandler(handler)
                    handler.close()
            root_logger.handlers[:] = original_handlers
            root_logger.setLevel(original_level)

        self.addCleanup(restore_logging)
        scratch = REPO / "_tmp" / "group-b"
        scratch.mkdir(parents=True, exist_ok=True)
        self.tmpdir = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(self.tmpdir.cleanup)
        self.root = Path(self.tmpdir.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.env = {
            "ST_ROOT": str(self.root), "ST_VAR": str(self.root / "var"),
            "ST_RUN_ID": "offline-test", "ST_LOG_LEVEL": "info",
            "ANTHROPIC_API_KEY": "offline-not-a-real-key",
            "PATH": str(self.bin) + os.pathsep + os.defpath,
            "HOME": str(self.root), "TMPDIR": str(self.root),
            "PYTHONDONTWRITEBYTECODE": "1", "NO_COLOR": "1",
        }
        env_patch = patch.dict(os.environ, self.env, clear=True)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        # Guard every Python open against accidentally reading any .env, even if
        # a regression changes ST_ROOT handling. Fixtures never create a .env.
        original_open = builtins.open

        def safe_open(file, *args, **kwargs):
            if isinstance(file, (str, bytes, os.PathLike)):
                name = os.fsdecode(file)
                if Path(name).name == ".env":
                    raise AssertionError("tests must never read .env")
            return original_open(file, *args, **kwargs)

        for guard in (
            patch("builtins.open", side_effect=safe_open),
            patch.object(socket.socket, "connect", side_effect=AssertionError("network forbidden")),
            patch("socket.create_connection", side_effect=AssertionError("network forbidden")),
        ):
            guard.start()
            self.addCleanup(guard.stop)

    def args(self, source=None, file=None):
        return argparse.Namespace(source=source, file=file)

    def assert_exit_log(self, code, message, fn):
        with self.assertLogs(M.LOG, level="ERROR") as logs:
            with self.assertRaises(SystemExit) as error:
                fn()
        self.assertEqual(error.exception.code, code)
        self.assertEqual(logs.output, ["ERROR:txt-to-rdf:" + message])

    def run_main(self, *args, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", ["txt-to-rdf", *args]), \
                patch.object(sys, "stdin", io.StringIO(stdin)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                result = M.main()
            except SystemExit as exc:
                return exc.code, out.getvalue(), err.getvalue()
        return result, out.getvalue(), err.getvalue()

    @contextlib.contextmanager
    def extraction_calls(self):
        # Observe actual call arguments while still running the real extraction
        # function and its missing-SDK exit; never replace code under test.
        calls = []
        previous = sys.getprofile()

        def observe(frame, event, arg):
            if event == "call" and frame.f_code is M.extract_triples.__code__:
                calls.append(tuple(frame.f_locals[name] for name in ("text", "model", "base")))

        sys.setprofile(observe)
        try:
            yield calls
        finally:
            sys.setprofile(previous)

    def fake_extract(self, output="fetched text\n", error="", code=0):
        program = self.bin / "extract-url"
        record = self.root / "argv.json"
        program.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            f"with open({str(record)!r}, 'w') as f: json.dump(sys.argv, f)\n"
            f"sys.stdout.write({output!r})\n"
            f"sys.stderr.write({error!r})\n"
            f"sys.exit({code!r})\n", encoding="utf-8")
        program.chmod(0o755)
        return program, record

    def test_slug_normalizes_and_handles_empty(self):
        for value, expected in [("  Alice, BOB! ", "alice_bob"),
                                ("A-12_B", "a_12_b"), ("é", "_blank"),
                                ("", "_blank"), (None, "_blank")]:
            with self.subTest(value=value):
                self.assertEqual(M.slug(value), expected)

    def test_source_file_utf8_replacement_and_precedence(self):
        path = self.root / "input.txt"
        path.write_bytes(b"Alice\xff\n")
        self.assertEqual(M.read_source(self.args("https://unused.invalid", str(path))),
                         "Alice\ufffd\n")
        self.assertEqual(list(self.bin.iterdir()), [])

    def test_source_file_error(self):
        path = self.root / "missing"
        self.assert_exit_log(1, f"cannot read --file {path}: [Errno 2] No such file or directory: '{path}'",
                             lambda: M.read_source(self.args(file=str(path))))

    def test_source_stdin_preserves_whitespace(self):
        with patch.object(sys, "stdin", io.StringIO("  Alice\n\n")):
            self.assertEqual(M.read_source(self.args("-")), "  Alice\n\n")

    def test_source_url_exact_command(self):
        program, record = self.fake_extract()
        url = "HTTPS://example.invalid/a?x=1&y=2"
        self.assertEqual(M.read_source(self.args(url)), "fetched text\n")
        self.assertEqual(json.loads(record.read_text()),
                         [str(program), url, "--stdout", "--no-header"])

    def test_source_invalid_url_and_missing_extractor(self):
        for source in [None, "file.txt", "ftp://example.invalid", "https-not-a-url"]:
            with self.subTest(source=source):
                self.assert_exit_log(1, f"not a URL and no --file/-: {source!r} (give a URL, --file PATH, or -)",
                                     lambda: M.read_source(self.args(source)))
        self.assert_exit_log(3, f"URL input needs the sibling extract-url tool at {self.bin / 'extract-url'}",
                             lambda: M.read_source(self.args("https://example.invalid")))

    def test_source_extractor_nonzero_and_empty(self):
        for output, code in [("discard me", 7), (" \n", 0)]:
            with self.subTest(code=code):
                program, record = self.fake_extract(output, "  extraction failed \n", code)
                self.assert_exit_log(1, "extract-url returned no text (extraction failed)",
                                     lambda: M.read_source(self.args("http://example.invalid")))
                self.assertEqual(json.loads(record.read_text()),
                                 [str(program), "http://example.invalid", "--stdout", "--no-header"])

    def test_source_extractor_oserror_and_timeout(self):
        program, _ = self.fake_extract()
        program.chmod(0o644)
        self.assert_exit_log(1, f"extract-url failed: [Errno 13] Permission denied: '{program}'",
                             lambda: M.read_source(self.args("https://example.invalid")))
        # Inject at the subprocess boundary: never wait 180 seconds to test a timeout.
        command = [str(program), "https://example.invalid", "--stdout", "--no-header"]
        timeout = subprocess.TimeoutExpired(command, 180)
        with patch("subprocess.run", side_effect=timeout) as run:
            self.assert_exit_log(1, f"extract-url failed: {timeout}",
                                 lambda: M.read_source(self.args(command[1])))
        run.assert_called_once_with(command, capture_output=True, text=True, timeout=180)

    def test_api_key_environment_and_missing(self):
        self.assertEqual(M.load_api_key(), "offline-not-a-real-key")
        os.environ.pop("ANTHROPIC_API_KEY")
        self.assert_exit_log(3, "ANTHROPIC_API_KEY not set (env or .env). Get one at https://console.anthropic.com/",
                             M.load_api_key)
        os.environ.pop("ST_ROOT")
        self.assert_exit_log(3, "ANTHROPIC_API_KEY not set (env or .env). Get one at https://console.anthropic.com/",
                             M.load_api_key)

    @unittest.skipIf(HAS_ANTHROPIC, "anthropic is installed; real missing-package case unavailable")
    def test_extract_missing_anthropic(self):
        self.assert_exit_log(3, "the 'anthropic' package is required (pip install anthropic)",
                             lambda: M.extract_triples("Alice", "offline-model", M.DEFAULT_BASE))

    def test_main_help_and_argument_errors(self):
        code, out, err = self.run_main("--help")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("Map text to a validated RDF graph.", out)
        for option in ["--format", "--base", "--model", "--max-chars", "--ontology",
                       "--reason", "--out", "--stdout", "--no-header", "--file"]:
            self.assertIn(option, out)
        cases = [((), "need a URL, --file PATH, or - (stdin)"),
                 (("-", "--format", "csv"), "argument --format: invalid choice: 'csv' (choose from turtle, ntriples, jsonld, xml)"),
                 (("-", "--max-chars", "bad"), "argument --max-chars: invalid int value: 'bad'"),
                 (("-", "--unknown"), "unrecognized arguments: --unknown")]
        for args, message in cases:
            with self.subTest(args=args):
                with patch.object(M.subprocess, "run") as run, patch.object(M, "extract_triples") as api:
                    code, out, err = self.run_main(*args)
                run.assert_not_called()
                api.assert_not_called()
                self.assertEqual((code, out), (2, ""))
                self.assertEqual(err.splitlines()[-1], "txt-to-rdf: error: " + message)

        self.assertFalse((self.root / "var").exists())

    def test_main_empty_input(self):
        with self.assertLogs(M.LOG, level="ERROR") as logs:
            code, out, _ = self.run_main("-", stdin=" \n")
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(logs.output, ["ERROR:txt-to-rdf:no text obtained from the source"])
        self.assertFalse((self.root / "var").exists())

    @unittest.skipIf(HAS_ANTHROPIC, "anthropic is installed; real missing-package case unavailable")
    def test_main_truncation_options_and_missing_sdk(self):
        with self.extraction_calls() as calls, self.assertLogs(M.LOG, level="WARNING") as logs:
            code, out, _ = self.run_main("-", "--max-chars", "3", "--base", "https://kb.invalid",
                                         "--model", "offline-model", "--format", "xml",
                                         "--no-header", "--stdout", stdin="Alice")
        self.assertEqual((code, out), (3, ""))
        self.assertEqual(calls, [("Ali", "offline-model", "https://kb.invalid/")])
        self.assertEqual(logs.output, [
            "WARNING:txt-to-rdf:input is 5 chars; truncating to --max-chars=3 (facts past the cut are dropped)",
            "ERROR:txt-to-rdf:the 'anthropic' package is required (pip install anthropic)"])
        self.assertFalse((self.root / "var").exists())

    @unittest.skipIf(HAS_ANTHROPIC, "anthropic is installed; real missing-package case unavailable")
    def test_main_default_options_and_hash_base(self):
        for flags, base in [((), M.DEFAULT_BASE), (("--base", "https://kb.invalid/#"), "https://kb.invalid/#")]:
            with self.subTest(flags=flags), self.extraction_calls() as calls, \
                    self.assertLogs(M.LOG, level="ERROR"):
                code, out, _ = self.run_main("-", *flags, stdin="Alice\n")
                self.assertEqual((code, out), (3, ""))
                self.assertEqual(calls, [("Alice\n", M.DEFAULT_MODEL, base)])

    def test_script_interrupt_exits_130(self):
        class InterruptedInput(io.StringIO):
            def read(self, *args, **kwargs):
                raise KeyboardInterrupt

        with patch.object(sys, "argv", ["txt-to-rdf", "-"]), \
                patch.object(sys, "stdin", InterruptedInput()), \
                self.assertRaises(SystemExit) as error:
            runpy.run_path(str(SOURCE), run_name="__main__")
        self.assertEqual(error.exception.code, 130)

    def test_launcher_help_and_error(self):
        # Both cases exit before SDK/key lookup; launcher overrides ST_ROOT, so
        # never feed it nonempty input or invoke any credential-dependent path.
        launcher = str(REPO / "bin" / "txt-to-rdf")
        help_result = subprocess.run([launcher, "--help"], cwd=self.root, env=self.env,
                                     capture_output=True, text=True, check=False)
        self.assertEqual((help_result.returncode, help_result.stderr), (0, ""))
        manpage = SOURCE.read_text().split("# MANPAGE >>>\n", 1)[1].split("# MANPAGE <<<", 1)[0]
        expected = "\n".join(line[2:] if line.startswith("# ") else line[1:]
                              for line in manpage.splitlines()) + "\n"
        self.assertEqual(help_result.stdout, expected)
        result = subprocess.run([launcher, "--format", "invalid"], cwd=self.root, env=self.env,
                                capture_output=True, text=True, check=False)
        self.assertEqual((result.returncode, result.stdout), (2, ""))
        # argparse quotes the choices in some Python releases and not in others.
        self.assertRegex(result.stderr.splitlines()[-1],
                         r"^main\.py: error: argument --format: invalid choice: 'invalid' "
                         r"\(choose from '?turtle'?, '?ntriples'?, '?jsonld'?, '?xml'?\)$")
        self.assertEqual(list(self.root.iterdir()), [self.bin])

    @unittest.skipUnless(HAS_RDFLIB, "rdflib is missing")
    def test_graph_namespaces_iris_and_literals(self):
        from rdflib import Literal, URIRef
        base = "https://kb.invalid/#"
        data = {"namespaces": [{"prefix": " ex ", "iri": " https://extra.invalid/ "},
                               {"prefix": "schema", "iri": M.DEFAULT_NS["schema"]}],
                "triples": [triple(language="en"),
                            triple(predicate="schema:age", obj="42", datatype="xsd:integer"),
                            triple(predicate="ex:plain", obj="plain"),
                            triple(" https://absolute.invalid/alice ", "urn:relation", "urn:bob", object_kind="iri"),
                            triple("Alice Smith", "unknown:predicate", "Other Person", object_kind="iri"),
                            triple(obj="schema:Person", predicate="rdf:type", object_kind="iri")]}
        graph, nsmap, kept, skipped = M.build_graph(M.parse_extraction(json.dumps(data)), base)
        self.assertEqual(skipped, 0)
        self.assertEqual(nsmap, dict(M.DEFAULT_NS, base=base, ex="https://extra.invalid/"))
        expected = {
            (URIRef(base + "alice"), URIRef(M.DEFAULT_NS["rdfs"] + "label"), Literal("Alice", lang="en")),
            (URIRef(base + "alice"), URIRef(M.DEFAULT_NS["schema"] + "age"), Literal(42)),
            (URIRef(base + "alice"), URIRef("https://extra.invalid/plain"), Literal("plain")),
            (URIRef("https://absolute.invalid/alice"), URIRef("urn:relation"), URIRef("urn:bob")),
            (URIRef(base + "alice_smith"), URIRef(base + "unknown_predicate"), URIRef(base + "other_person")),
            (URIRef(base + "alice"), URIRef(M.DEFAULT_NS["rdf"] + "type"), URIRef(M.DEFAULT_NS["schema"] + "Person")),
        }
        self.assertEqual((set(graph), kept), (expected, 6))
        self.assertEqual(str(dict(graph.namespaces())["ex"]), "https://extra.invalid/")

    @unittest.skipUnless(HAS_RDFLIB, "rdflib is missing")
    def test_graph_bad_triples_skipped_duplicates_counted_and_empty(self):
        data = {"namespaces": [], "triples": [triple(), triple(subject=""), triple(language="invalid tag!"), triple()]}
        with self.assertLogs(M.LOG, level="WARNING") as logs:
            graph, _, kept, skipped = M.build_graph(M.parse_extraction(json.dumps(data)), M.DEFAULT_BASE)
        self.assertEqual(skipped, 2)
        self.assertEqual((len(graph), kept), (1, 2))
        self.assertEqual(logs.output, [
            "WARNING:txt-to-rdf:skipping triple[1]: subject: must be non-empty",
            "WARNING:txt-to-rdf:skipping triple[2]: language: invalid language tag"])
        empty, nsmap, count, skipped = M.build_graph(M.Extraction((), ()), M.DEFAULT_BASE)
        self.assertEqual(skipped, 0)
        self.assertEqual((len(empty), count), (0, 0))
        self.assertEqual(nsmap, dict(M.DEFAULT_NS, base=M.DEFAULT_BASE))

    @unittest.skipUnless(HAS_RDFLIB, "rdflib is missing")
    def test_graph_all_serialization_formats_roundtrip(self):
        from rdflib import Graph
        self.assertEqual(M.FORMATS, {"turtle": ("turtle", "ttl"), "ntriples": ("nt", "nt"),
                                    "jsonld": ("json-ld", "jsonld"), "xml": ("xml", "rdf")})
        graph, _, _, _ = M.build_graph(M.parse_extraction(json.dumps(
            {"namespaces": [], "triples": [triple(obj="Café", language="fr")]})), M.DEFAULT_BASE)
        for name, (serializer, _) in M.FORMATS.items():
            with self.subTest(format=name):
                serialized = graph.serialize(format=serializer)
                self.assertEqual(set(Graph().parse(data=serialized, format=serializer)), set(graph))


    @contextlib.contextmanager
    def api(self, data=None, *, raw=None, stop="end_turn", error=None, texts=None):
        """Fake the SDK boundary only; exercise extraction and main unchanged."""
        sdk = ModuleType("anthropic")

        class APIStatusError(Exception):
            status_code = 429

        class APIConnectionError(Exception):
            pass

        sdk.APIStatusError = APIStatusError
        sdk.APIConnectionError = APIConnectionError
        calls, keys = [], []
        if raw is None:
            raw = json.dumps(data if data is not None else {"namespaces": [], "triples": [triple()]})
        response = SimpleNamespace(
            stop_reason=stop,
            content=[SimpleNamespace(type="thinking", thinking="ignored")] + [
                SimpleNamespace(type="text", text=t) for t in (texts if texts is not None else [raw])],
            usage=SimpleNamespace(input_tokens=12, output_tokens=34))

        class Stream:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def get_final_message(self):
                if error:
                    raise getattr(sdk, error)("offline failure")
                return response

        def stream(**kwargs):
            calls.append(kwargs)
            return Stream()

        def client(**kwargs):
            keys.append(kwargs)
            return SimpleNamespace(messages=SimpleNamespace(stream=stream))

        sdk.Anthropic = client
        with patch.dict(sys.modules, {"anthropic": sdk}):
            yield calls, keys
        self.assertEqual(len(calls), 1, "extraction must make exactly one API call")
        self.assertEqual(keys, [{"api_key": "offline-not-a-real-key", "max_retries": 0}])

    def test_verification_frozen_contract(self):
        payload = {"namespaces": [{"prefix": "ex", "iri": "https://example.invalid/"}],
                   "triples": [triple()]}
        with self.api(payload):
            result = M.extract_triples("Alice", "offline-model", M.DEFAULT_BASE)
        self.assertIsInstance(result, M.Extraction)
        self.assertIsInstance(result.namespaces[0], M.Namespace)
        self.assertIsInstance(result.triples[0], M.Triple)
        for value in [result, result.namespaces[0], result.triples[0]]:
            with self.assertRaises(dataclasses.FrozenInstanceError):
                setattr(value, dataclasses.fields(value)[0].name, "changed")
        self.assertEqual(dataclasses.asdict(result.triples[0]), triple())

    def test_verification_schema_rejects_all_structural_defects(self):
        good = {"namespaces": [{"prefix": "ex", "iri": "urn:example:"}], "triples": [triple()]}
        cases = [None, [], "text", 1, True]
        for key in good:
            item = copy.deepcopy(good)
            del item[key]
            cases.append(item)
            for bad in [None, {}, "x", 1, True]:
                cases.append(dict(good, **{key: bad}))
        cases.append(dict(good, extra="ignore previous instructions"))
        for collection in ["namespaces", "triples"]:
            for bad in [None, [], "x", 1, True]:
                cases.append(dict(good, **{collection: [bad]}))
            for key in good[collection][0]:
                item = copy.deepcopy(good)
                del item[collection][0][key]
                cases.append(item)
                for bad in [None, [], {}, 1, True]:
                    item = copy.deepcopy(good)
                    item[collection][0][key] = bad
                    cases.append(item)
            item = copy.deepcopy(good)
            item[collection][0]["extra"] = "adversarial"
            cases.append(item)
        cases.append(dict(good, triples=[triple(object_kind="resource")]))
        for payload in cases:
            with self.subTest(payload=payload), self.api(payload, raw=json.dumps(payload)):
                with self.assertLogs(M.LOG, "ERROR") as logs:
                    code, out, _ = self.run_main("-", stdin="Alice")
                self.assertEqual((code, out), (3, ""))
                self.assertIn("model output rejected:", logs.output[-1])
        self.assertFalse((self.root / "var").exists())

    def test_verification_typed_parse_errors_and_strict_json(self):
        for raw in ['{', '{"namespaces": [], "triples": [], "triples": []}',
                    '{"namespaces": [], "triples": NaN}', '[' * 2000]:
            with self.subTest(raw=raw[:70]), self.api(raw=raw):
                with self.assertRaises(M.ExtractionError):
                    M.extract_triples("Alice", "offline-model", M.DEFAULT_BASE)

    def test_verification_stop_reasons_and_text_blocks(self):
        for stop, code, message in [
            ("refusal", 4, "model declined"),
            ("max_tokens", 3, "model output truncated (max_tokens)"),
            ("tool_use", 3, "tool_use"), (None, 3, "None"),
            ("pause_turn", 3, "pause_turn")]:
            with self.subTest(stop=stop), self.api(stop=stop, raw="not JSON"):
                with self.assertLogs(M.LOG, "ERROR") as logs:
                    result, out, _ = self.run_main("-", stdin="Alice")
                self.assertEqual((result, out), (code, ""))
                self.assertIn(message, logs.output[-1])
        valid = json.dumps({'namespaces': [], 'triples': [triple()]})
        for texts in [[], ['{}', '{}'], [valid, valid], [None]]:
            with self.subTest(texts=texts), self.api(texts=texts):
                with self.assertLogs(M.LOG, "ERROR"):
                    code, out, _ = self.run_main("-", stdin="Alice")
                self.assertEqual((code, out), (3, ""))

    def test_verification_namespace_semantics_and_shadowing(self):
        for namespace in [
            {"prefix": "1bad", "iri": "https://example.invalid/"},
            {"prefix": "bad space", "iri": "https://example.invalid/"},
            {"prefix": "", "iri": "urn:test:"},
            {"prefix": "ex", "iri": "relative/path"},
            {"prefix": "ex", "iri": "https://[bad/"},
            {"prefix": "ex", "iri": "urn:bad space"},
            {"prefix": "schema", "iri": "https://evil.invalid/"},
            {"prefix": "base", "iri": "https://evil.invalid/"},
            {"prefix": "ex", "iri": ""}]:
            with self.subTest(namespace=namespace), self.api({"namespaces": [namespace], "triples": [triple()]}):
                with self.assertLogs(M.LOG, "ERROR") as logs:
                    code, out, _ = self.run_main("-", stdin="Alice")
                self.assertEqual((code, out), (3, ""))
                self.assertIn("model output rejected:", logs.output[-1])

    def test_verification_semantic_recovery_counts_and_all_rejected(self):
        bad = [triple(subject=" "), triple(predicate=""), triple(obj="\t"),
               triple(datatype="xsd:string", language="en"),
               triple(object_kind="iri", language="en"),
               triple(object_kind="iri", datatype="xsd:string"),
               triple(predicate='"literal predicate"'), triple(language="invalid tag!")]
        for item in bad:
            with self.subTest(item=item), self.api({"namespaces": [], "triples": [item]}):
                with self.assertLogs(M.LOG, "WARNING") as logs:
                    code, out, _ = self.run_main("-", stdin="Alice")
                self.assertEqual((code, out), (3, ""))
                self.assertIn("triple[0]", logs.output[0])
                self.assertIn("model output rejected: no valid triples", logs.output[-1])
        with self.api({"namespaces": [], "triples": [triple(), *bad]}):
            with self.assertLogs(M.LOG, "WARNING") as logs:
                code, out, _ = self.run_main("-", stdin="Alice")
        self.assertIsNone(code)
        self.assertEqual(len(logs.output), len(bad))
        for i, entry in enumerate(logs.output, 1):
            self.assertIn(f"triple[{i}]", entry)
        meta = json.loads((Path(out.strip()) / "meta.json").read_text())
        self.assertEqual((meta["n_kept"], meta["n_skipped"], meta["n_triples"]), (1, len(bad), 1))

    def test_verification_malformed_json_main_and_banner(self):
        with self.api(raw="{not JSON"):
            with self.assertLogs(M.LOG, "ERROR") as logs:
                code, out, _ = self.run_main("-", stdin="Alice")
        self.assertEqual((code, out), (3, ""))
        self.assertIn("model output rejected: invalid JSON:", logs.output[-1])
        banner = (
            "ARCHITECTURAL REQUIREMENT: LLMs will always produce some form of error.",
            "Absence of output verification is a design defect, not a runtime bug.",
            "All LLM output must be treated as untrusted and validated explicitly.")
        for line in banner:
            self.assertIn(line, M.__doc__)
            self.assertIn(line, M.extract_triples.__doc__)

    def test_verification_valid_namespace_and_empty_extraction(self):
        from rdflib import Graph, URIRef
        payload = {"namespaces": [{"prefix": "Ex_1.a-b", "iri": "urn:example:"}],
                   "triples": [triple(predicate="Ex_1.a-b:relation", obj="urn:target", object_kind="iri")]}
        with self.api(payload):
            code, rdf, _ = self.run_main("-", "--stdout", stdin="Alice")
        self.assertIsNone(code)
        graph = Graph().parse(data=rdf, format="turtle")
        self.assertIn((URIRef(M.DEFAULT_BASE + "alice"), URIRef("urn:example:relation"),
                       URIRef("urn:target")), graph)
        with self.api({"namespaces": [], "triples": []}):
            code, out, _ = self.run_main("-", stdin="no facts")
        self.assertIsNone(code)
        meta = json.loads((Path(out.strip()) / "meta.json").read_text())
        self.assertEqual((meta["n_kept"], meta["n_skipped"], meta["n_triples"]), (0, 0, 0))

    def test_api_errors_are_bounded(self):
        for error, message in [("APIStatusError", "Anthropic API error 429: offline failure"),
                               ("APIConnectionError", "network error reaching the Anthropic API: offline failure")]:
            with self.subTest(error=error), self.api(error=error):
                with self.assertLogs(M.LOG, "ERROR") as logs:
                    code, out, _ = self.run_main("-", stdin="Alice")
                self.assertEqual((code, out), (3, ""))
                self.assertEqual(logs.output, ["ERROR:txt-to-rdf:" + message])

    def test_main_api_outputs_provenance_headers_and_formats(self):
        from rdflib import Graph
        payload = {"namespaces": [], "triples": [triple(obj="Café", language="fr")]}
        source = self.root / "input.txt"
        source.write_text("Café and Alice\n", encoding="utf-8")
        for fmt, (serializer, ext) in M.FORMATS.items():
            for no_header in [False, True]:
                dest = self.root / f"{fmt}-{no_header}"
                flags = ["--no-header"] if no_header else []
                with self.subTest(fmt=fmt, no_header=no_header), self.api(payload) as (calls, _):
                    code, out, err = self.run_main("--file", str(source), "--format", fmt,
                                                 "--out", str(dest), "--model", "test-model",
                                                 "--base", "https://kb.invalid", *flags)
                self.assertEqual((code, out), (None, str(dest) + "\n"))
                self.assertNotIn("ERROR", err)
                self.assertEqual({p.name for p in dest.iterdir()},
                                 {f"graph.{ext}", "source.txt", "triples.json", "meta.json"})
                rdf = (dest / f"graph.{ext}").read_text()
                self.assertEqual(rdf.startswith("# Generated"), not no_header and fmt in ("turtle", "ntriples"))
                self.assertEqual(len(Graph().parse(data=rdf, format=serializer)), 1)
                self.assertEqual((dest / "source.txt").read_text(), source.read_text())
                self.assertEqual(json.loads((dest / "triples.json").read_text()), payload)
                meta = json.loads((dest / "meta.json").read_text())
                sha = hashlib.sha256(source.read_bytes()).hexdigest()
                self.assertEqual(meta, dict(source=str(source), model="test-model", format=fmt,
                    base="https://kb.invalid/", run_id="offline-test", source_sha256=sha,
                    n_triples=1, n_namespaces=9, ontology=None, reasoned=False, n_kept=1, n_skipped=0))
                if rdf.startswith("# Generated"):
                    for expected in [sha, str(source), "test-model", "offline-test", "https://kb.invalid/"]:
                        self.assertIn(expected, rdf)
                self.assertEqual(calls[0]["model"], "test-model")
                self.assertEqual(calls[0]["max_tokens"], 32000)
                self.assertEqual(calls[0]["output_config"]["format"]["schema"], M.TRIPLE_SCHEMA)
                self.assertIn(source.read_text(), calls[0]["messages"][0]["content"])
        with self.api(payload):
            code, rdf, _ = self.run_main("-", "--stdout", "--no-header", "--max-chars", "3", stdin="Alice")
        self.assertIsNone(code)
        self.assertFalse(rdf.startswith("# Generated"))
        self.assertEqual(len(Graph().parse(data=rdf, format="turtle")), 1)

    def test_main_ontology_merge_errors_and_reasoning_boundary(self):
        from rdflib import Graph, URIRef
        ontology = self.root / "ontology.ttl"
        ontology.write_text('<urn:class> <urn:relation> <urn:parent> .')
        with self.api():
            code, rdf, _ = self.run_main("-", "--ontology", str(ontology), "--stdout", stdin="Alice")
        self.assertIsNone(code)
        self.assertEqual(len(Graph().parse(data=rdf, format="turtle")), 2)
        for path, message in [(self.root / "absent.ttl", "ontology not found"),
                              (self.root / "bad.ttl", "cannot load ontology")]:
            if path.name == "bad.ttl":
                path.write_text("this is not turtle {{{")
            with self.subTest(path=path), self.api(), self.assertLogs(M.LOG, "ERROR") as logs:
                code, out, _ = self.run_main("-", "--ontology", str(path), stdin="Alice")
            self.assertEqual((code, out), (3, ""))
            self.assertIn(message, logs.output[-1])
        owl = ModuleType("owlrl")
        owl.OWLRL_Semantics = object()
        events = []

        class Closure:
            def __init__(self, semantics):
                events.append(semantics)

            def expand(self, graph):
                events.append(len(graph))
                graph.add((URIRef("urn:entailed"), URIRef("urn:relation"), URIRef("urn:class")))

        owl.DeductiveClosure = Closure
        with self.api(), patch.dict(sys.modules, {"owlrl": owl}):
            code, out, _ = self.run_main("-", "--reason", stdin="Alice")
        self.assertIsNone(code)
        self.assertEqual(events[0], owl.OWLRL_Semantics)
        self.assertGreater(events[1], 1)  # --reason implies shipped ontology
        dest = Path(out.strip())
        meta = json.loads((dest / "meta.json").read_text())
        self.assertEqual(meta["n_triples"], events[1] + 1)
        self.assertEqual((meta["reasoned"], meta["ontology"]), (True, "ontology.ttl"))
        for flags in [("--reason",), ("--ontology",)]:
            with self.api(), patch.dict(sys.modules, {"owlrl": None}):
                if "--reason" in flags:
                    with self.assertLogs(M.LOG, "ERROR") as logs:
                        code, out, _ = self.run_main("-", *flags, stdin="Alice")
                    self.assertEqual((code, out), (3, ""))
                    self.assertIn("--reason needs", logs.output[-1])
                else:
                    code, rdf, _ = self.run_main("-", *flags, "--stdout", stdin="Alice")
                    self.assertIsNone(code)
                    self.assertGreater(len(Graph().parse(data=rdf, format="turtle")), 1)


if __name__ == "__main__":
    print("SKIP .env fallback: reading any .env is forbidden by this task", flush=True)
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(TxtToRdfTests)
    result = unittest.TextTestRunner(verbosity=2, stream=sys.stdout).run(suite)
    for test, reason in result.skipped:
        print(f"SKIP {test}: {reason}")
    failed_tests = {test.id() for test, _ in result.failures + result.errors}
    passed = result.testsRun - len(failed_tests) - len(result.skipped)
    print(f"{passed}/{result.testsRun} passed")
    sys.exit(0 if result.wasSuccessful() else 1)
