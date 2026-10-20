#!/usr/bin/env python3
"""Offline self-tests; missing third-party packages get narrow fixture adapters.

The bs4 adapter implements only the DOM surface used here. These tests exercise
our transcription code, not BeautifulSoup's HTML recovery or encoding detection.
Run from this folder: ../../.venv/bin/python test_psd_spec_fetch.py
"""
from __future__ import annotations

import contextlib
import datetime
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import runpy
import socket
import subprocess
import sys
import tempfile
import types
import unittest
from html.parser import HTMLParser
from unittest.mock import patch

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SOURCE = HERE / "main.py"
HTML = ("<html><head><title>ignore</title></head><body>"
        "<h1> File Header </h1><p>November 2019</p>"
        "<p>Copyright © 1991-2019 Adobe</p><section>"
        "<p>8BPS <b>Color Mode Data</b></p>"
        "<table><tr><th>Bytes</th><th>Description</th></tr>"
        "<tr><td>4</td><td>A|B</td></tr></table></section></body></html>").encode()
STAMP = "2020-01-02T03:04:05+00:00"


def dependencies():
    """Install adapters only when that exact third-party package is absent."""
    try:
        import requests  # noqa: F401
    except ImportError:
        requests = types.ModuleType("requests")
        requests.get = lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("unexpected HTTP request"))
        sys.modules["requests"] = requests
        print("STAND-IN requests: transport replaced; no HTTP implementation tested")
    try:
        import bs4  # noqa: F401
    except ImportError:
        class Tag:
            def __init__(self, name):
                self.name, self.children = name, []

            def get_text(self, separator=""):
                def strings(node):
                    for child in node.children:
                        if isinstance(child, Tag):
                            yield from strings(child)
                        else:
                            yield child
                return separator.join(strings(self))

            def find_all(self, names, recursive=True):
                names = [names] if isinstance(names, str) else names
                result = []
                for child in self.children:
                    if isinstance(child, Tag):
                        if child.name in names:
                            result.append(child)
                        if recursive:
                            result.extend(child.find_all(names))
                return result

        class BeautifulSoup(Tag):
            def __init__(self, raw, parser):
                super().__init__("[document]")
                class Parser(HTMLParser):
                    def handle_starttag(inner, name, attrs):
                        tag = Tag(name)
                        inner.stack[-1].children.append(tag)
                        if name not in {"br", "meta", "hr", "img", "input", "link"}:
                            inner.stack.append(tag)

                    def handle_endtag(inner, name):
                        for index in range(len(inner.stack) - 1, 0, -1):
                            if inner.stack[index].name == name:
                                del inner.stack[index:]
                                break

                    def handle_data(inner, data):
                        inner.stack[-1].children.append(data)
                reader = Parser(convert_charrefs=True)
                reader.stack = [self]
                reader.feed(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
                bodies = self.find_all("body")
                self.body = bodies[0] if bodies else None
        bs4 = types.ModuleType("bs4")
        bs4.Tag, bs4.BeautifulSoup = Tag, BeautifulSoup
        sys.modules["bs4"] = bs4
        print("STAND-IN bs4: fixture DOM only; BeautifulSoup integration unverified")


class FrozenDatetime(datetime.datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2020, 1, 2, 3, 4, 5, tzinfo=datetime.timezone.utc)


class FetchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.tmp = Path(self.temp.name)
        self.env = {"ST_ROOT": str(self.tmp), "ST_VAR": str(self.tmp / "var"),
                    "ST_RUN_ID": "test-run", "ST_LOG_LEVEL": "error"}
        self.enterContext(patch.dict(os.environ, self.env))
        self.enterContext(patch.object(socket, "socket", side_effect=AssertionError("network forbidden")))
        spec = importlib.util.spec_from_file_location("psd_spec_fetch_test_subject", SOURCE)
        self.m = importlib.util.module_from_spec(spec)
        self.enterContext(patch.dict(sys.modules, {spec.name: self.m}))
        spec.loader.exec_module(self.m)
        self.enterContext(patch.object(self.m._dt, "datetime", FrozenDatetime))
        self.get = self.enterContext(patch.object(self.m.requests, "get",
                                                side_effect=AssertionError("unplanned HTTP")))

    def response(self, content=HTML, url="https://example.test/final", status=200, error=None):
        def raise_for_status():
            if error:
                raise error
        return types.SimpleNamespace(content=content, url=url, status_code=status,
                                     raise_for_status=raise_for_status)

    def calls(self, urls, timeout=30.0):
        self.assertEqual(self.get.call_args_list, [unittest.mock.call(
            url, headers={"User-Agent": self.m.USER_AGENT, "Accept": "text/html,*/*"},
            timeout=timeout, allow_redirects=True) for url in urls])
        self.assertEqual(self.m.USER_AGENT,
                         "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                         "(KHTML, like Gecko) Chrome/124.0 Safari/537.36 psd-spec-fetch/1.1.0")

    def invoke(self, args):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            rc = self.m.main(args)
        return rc, output.getvalue()

    def test_fetch_success_exact_transport_and_provenance(self):
        self.get.side_effect = None
        self.get.return_value = self.response()
        raw, prov = self.m.fetch_spec("https://example.test/input", timeout=1.25)
        self.assertEqual(raw, HTML)
        self.calls(["https://example.test/input"], 1.25)
        self.assertEqual(self.m.asdict(prov), {
            "requested_url": "https://example.test/input", "final_url": "https://example.test/final",
            "http_status": 200, "retrieved_at_utc": STAMP,
            "content_sha256": hashlib.sha256(HTML).hexdigest(), "content_bytes": len(HTML),
            "used_fallback": False, "run_id": "test-run", "spec_revision_label": "unknown",
            "spec_copyright": "unknown", "generator": "psd-spec-fetch", "generator_version": "1.1.0"})

    def test_fetch_default_http_failure_uses_archive(self):
        self.get.side_effect = [self.response(error=RuntimeError("HTTP 503")), self.response()]
        raw, prov = self.m.fetch_spec(self.m.DEFAULT_SOURCE_URL)
        self.calls([self.m.DEFAULT_SOURCE_URL, self.m.ARCHIVE_FALLBACK_URL])
        self.assertEqual(raw, HTML)
        self.assertTrue(prov.used_fallback)
        self.assertEqual(prov.requested_url, self.m.ARCHIVE_FALLBACK_URL)

    def test_fetch_failure_attempts_and_exact_error(self):
        for url, fallback, urls in [
            (self.m.DEFAULT_SOURCE_URL, True, [self.m.DEFAULT_SOURCE_URL, self.m.ARCHIVE_FALLBACK_URL]),
            (self.m.DEFAULT_SOURCE_URL, False, [self.m.DEFAULT_SOURCE_URL]),
            ("https://example.test/custom", True, ["https://example.test/custom"]),
        ]:
            with self.subTest(url=url, fallback=fallback):
                self.get.reset_mock()
                self.get.side_effect = RuntimeError("offline")
                with self.assertRaises(RuntimeError) as caught:
                    self.m.fetch_spec(url, allow_fallback=fallback)
                self.assertEqual(str(caught.exception),
                                 "Could not retrieve the specification from any source. Last error: offline")
                self.calls(urls)

    def test_parse_order_metadata_and_no_duplicate_inline_text(self):
        blocks, meta = self.m.parse_spec(HTML)
        self.assertEqual(blocks, [self.m.Block("heading", 1, "File Header"),
                                 self.m.Block("para", text="November 2019"),
                                 self.m.Block("para", text="Copyright © 1991-2019 Adobe"),
                                 self.m.Block("para", text="8BPS Color Mode Data"),
                                 self.m.Block("table", table_md="| Bytes | Description |\n| --- | --- |\n| 4 | A\\|B |")])
        self.assertEqual(meta, {"spec_revision_label": "November 2019", "spec_copyright": "Copyright © 1991-2019"})

    def test_parse_empty_ignored_nested_and_ragged_tables(self):
        raw = (b"<head><p>hidden</p></head><nav><p>hidden</p></nav>"
               b"<style><p>hidden</p></style><script>hidden</script>stray"
               b"<h2> </h2><p> </p><table><tr></tr><tr><td> </td></tr></table>"
               b"<div><h6>Deep</h6><p>A&nbsp; <b>B</b> C</p></div>"
               b"<table><tbody><tr><th>One</th></tr><tr><td>X<br>Y</td><td>Z</td></tr></tbody></table>")
        blocks, meta = self.m.parse_spec(raw)
        self.assertEqual(meta, {})
        self.assertEqual(blocks, [self.m.Block("heading", 6, "Deep"),
                                 self.m.Block("para", text="A B C"),
                                 self.m.Block("table", table_md="| One |  |\n| --- | --- |\n| X Y | Z |")])

    def test_marker_gate_requires_all_markers_including_tables(self):
        self.assertFalse(self.m.looks_like_spec([]))
        for missing in self.m.EXPECTED_MARKERS:
            self.assertFalse(self.m.looks_like_spec([self.m.Block(
                "para", text=" ".join(m for m in self.m.EXPECTED_MARKERS if m != missing))]))
        self.assertTrue(self.m.looks_like_spec([self.m.Block("para", text="File Header"),
                                              self.m.Block("table", table_md="8BPS Color Mode Data")]))

    def test_render_exact_frontmatter_banner_and_blocks(self):
        prov = self.m.Provenance('a"b\\c', "final", None, STAMP, "a" * 64, 4, True)
        blocks = [self.m.Block("heading", 1, "Header"), self.m.Block("heading", 6, "Deep"),
                  self.m.Block("para", text="paragraph"), self.m.Block("table", table_md="| x |")]
        rendered = self.m.render_markdown(blocks, prov)
        prefix = ('---\ntitle: "Adobe Photoshop PSD/PSB File Format - Extracted Reference"\n'
                  'requested_url: "a\\"b\\\\c"\nfinal_url: "final"\n'
                  f'retrieved_at_utc: "{STAMP}"\nhttp_status: null\n'
                  f'content_sha256: "{"a" * 64}"\ncontent_bytes: 4\n'
                  'used_archive_fallback: true\nrun_id: "test-run"\n'
                  'spec_revision_label: "unknown"\nspec_copyright: "unknown"\n'
                  'generator: "psd-spec-fetch"\ngenerator_version: "1.1.0"\ndisclaimer: >\n')
        self.assertTrue(rendered.startswith(prefix), rendered)
        front, body = rendered[len(prefix):].split("\n---\n", 1)
        self.assertEqual(" ".join(line.strip() for line in front.splitlines()), self.m.DISCLAIMER)
        self.assertEqual(body, '\n# Adobe Photoshop PSD/PSB File Format — Extracted Reference\n\n'
                         f'> **Provenance.** Extracted from `final` on {STAMP} '
                         '(HTTP None; SHA-256 `aaaaaaaaaaaaaaaa…`; 4 bytes; run `test-run`; '
                         'revision: unknown; unknown). Retrieved via Internet Archive fallback. '
                         'This is a mechanical transcription; see the `disclaimer` in the frontmatter.\n\n'
                         '## Header\n\n###### Deep\n\nparagraph\n\n| x |\n')

    def test_main_default_output_and_no_sidecars(self):
        self.get.side_effect = None
        self.get.return_value = self.response()
        path = self.tmp / "var/out/psd-spec-fetch/test-run/psd_spec.md"
        self.assertEqual(self.invoke([]), (0, str(path) + "\n"))
        self.calls([self.m.DEFAULT_SOURCE_URL])
        self.assertEqual(list(path.parent.iterdir()), [path])
        content = path.read_text()
        self.assertIn('spec_revision_label: "November 2019"\n', content)
        self.assertIn('http_status: 200\n', content)
        self.assertIn('used_archive_fallback: false\n', content)
        self.assertNotIn("Retrieved via Internet Archive fallback.", content)
        self.assertTrue(content.endswith("| 4 | A\\|B |\n"))

    def test_main_explicit_output_sidecars_and_options(self):
        self.get.side_effect = None
        self.get.return_value = self.response()
        path = self.tmp / "nested/custom.md"
        self.assertEqual(self.invoke(["--url", "https://example.test/custom", "--timeout", "2.5",
                                      "--no-fallback", "-o", str(path), "--json", "--save-html"]),
                         (0, str(path) + "\n"))
        self.calls(["https://example.test/custom"], 2.5)
        self.assertEqual((path.parent / "source.html").read_bytes(), HTML)
        provenance = json.loads((path.parent / "provenance.json").read_text())
        self.assertEqual(provenance, {
            "requested_url": "https://example.test/custom", "final_url": "https://example.test/final",
            "http_status": 200, "retrieved_at_utc": STAMP,
            "content_sha256": hashlib.sha256(HTML).hexdigest(), "content_bytes": len(HTML),
            "used_fallback": False, "run_id": "test-run", "spec_revision_label": "November 2019",
            "spec_copyright": "Copyright © 1991-2019", "generator": "psd-spec-fetch", "generator_version": "1.1.0"})
        self.assertEqual({p.name for p in path.parent.iterdir()}, {"custom.md", "source.html", "provenance.json"})

    def test_main_fetch_failure_exit_2_without_files(self):
        self.get.side_effect = RuntimeError("offline")
        with self.assertLogs(self.m.log, "ERROR") as logs:
            self.assertEqual(self.invoke(["--no-fallback"]), (2, ""))
        self.assertEqual(logs.output, ["ERROR:psd-spec-fetch:Could not retrieve the specification from any source. Last error: offline"])
        self.calls([self.m.DEFAULT_SOURCE_URL])
        self.assertEqual(list(self.tmp.rglob("*.md")), [])

    def test_main_unverified_refused_exit_3_or_overridden(self):
        self.get.side_effect = None
        self.get.return_value = self.response(b"<p>login</p>")
        path = self.tmp / "unverified.md"
        with self.assertLogs(self.m.log, "ERROR") as logs:
            self.assertEqual(self.invoke(["-o", str(path), "--json", "--save-html"]), (3, ""))
        self.assertEqual(logs.output, ["ERROR:psd-spec-fetch:retrieved content is missing expected spec markers ('8BPS', 'Color Mode Data', 'File Header'). Refusing to write a possibly-wrong document. Re-run with --allow-unverified to override."])
        self.assertEqual(list(self.tmp.iterdir()), [])
        self.assertEqual(self.invoke(["--output", str(path), "--allow-unverified"]), (0, str(path) + "\n"))
        self.assertTrue(path.read_text().endswith("login\n"))
        self.assertIn('spec_revision_label: "unknown"', path.read_text())

    def test_main_help_and_argument_validation(self):
        for args, code, message in [(["--help"], 0, "--allow-unverified"),
                                    (["--timeout", "oops"], 2, "argument --timeout: invalid float value: 'oops'"),
                                    (["--timeout", "0"], 2, "argument --timeout: must be a positive number of seconds (got: 0)"),
                                    (["--timeout", "-5"], 2, "argument --timeout: must be a positive number of seconds (got: -5)"),
                                    (["--timeout", "nan"], 2, "argument --timeout: must be a positive number of seconds (got: nan)"),
                                    (["--timeout", "inf"], 2, "argument --timeout: must be a positive number of seconds (got: inf)"),
                                    (["--url"], 2, "argument --url: expected one argument"),
                                    (["--bogus"], 2, "unrecognized arguments: --bogus")]:
            with self.subTest(args=args):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    with self.assertRaises(SystemExit) as caught:
                        self.m.main(args)
                self.assertEqual(caught.exception.code, code)
                self.assertIn(message, out.getvalue() if code == 0 else err.getvalue())
                if code:
                    self.assertTrue(err.getvalue().endswith("psd-spec-fetch: error: " + message + "\n"))
        self.get.assert_not_called()
        self.assertEqual(list(self.tmp.iterdir()), [])

    def test_launcher_help_and_error_exact_python_command(self):
        fakebin = self.tmp / "bin"
        fakebin.mkdir()
        record = self.tmp / "argv.json"
        fake = fakebin / "python3"
        fake.write_text(f"#!{sys.executable}\nimport json, os, sys\n"
                        "from pathlib import Path\n"
                        f"Path({str(record)!r}).write_text(json.dumps(sys.argv[1:]))\n"
                        f"os.execv({sys.executable!r}, [{sys.executable!r}, '-B', {str(Path(__file__).resolve())!r}, '--tool-cli', *sys.argv[1:]])\n")
        fake.chmod(0o755)
        env = {**os.environ, **self.env, "PATH": str(fakebin) + os.pathsep + os.defpath,
               "NO_COLOR": "1", "PYTHONDONTWRITEBYTECODE": "1"}
        launcher = ROOT / "bin/psd-spec-fetch"
        result = subprocess.run([str(launcher), "--help"], cwd=self.tmp, env=env,
                                text=True, capture_output=True, check=False)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        source = SOURCE.read_text()
        man = source.split("# MANPAGE >>>\n", 1)[1].split("# MANPAGE <<<", 1)[0]
        self.assertEqual(result.stdout, "\n".join(line[2:] for line in man.splitlines()) + "\n")
        self.assertFalse(record.exists(), "launcher help must bypass Python")
        result = subprocess.run([str(launcher), "--timeout", "oops"], cwd=self.tmp,
                                env=env, text=True, capture_output=True, check=False)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertTrue(result.stderr.endswith("psd-spec-fetch: error: argument --timeout: invalid float value: 'oops'\n"), result.stderr)
        self.assertEqual(json.loads(record.read_text()), [str(SOURCE), "--timeout", "oops"])

    def test_missing_dependencies_actionable_exit(self):
        for package, message in [("requests", "Missing dependency 'requests'. Install with: pip install requests"),
                                 ("bs4", "Missing dependency 'beautifulsoup4'. Install with: pip install beautifulsoup4")]:
            with self.subTest(package=package):
                # Block imports explicitly so this remains deterministic with deps installed.
                code = ("import importlib.abc, runpy, sys, types\n"
                        "class Block(importlib.abc.MetaPathFinder):\n"
                        " def find_spec(self, fullname, path=None, target=None):\n"
                        f"  if fullname == {package!r}: raise ImportError('deliberately missing')\n"
                        "sys.meta_path.insert(0, Block())\n")
                if package == "bs4":
                    code += "sys.modules['requests'] = types.ModuleType('requests')\n"
                code += f"runpy.run_path({str(SOURCE)!r}, run_name='__main__')\n"
                result = subprocess.run([sys.executable, "-I", "-S", "-B", "-c", code],
                                        cwd=self.tmp, env={**os.environ, **self.env},
                                        text=True, capture_output=True, check=False)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (1, "", message + "\n"))


if __name__ == "__main__" and len(sys.argv) > 1 and sys.argv[1] == "--tool-cli":
    # Fake executable delegates to the real tool under the same optional adapters.
    with contextlib.redirect_stdout(io.StringIO()):
        dependencies()
    sys.argv = sys.argv[2:]
    with patch.object(socket, "socket", side_effect=AssertionError("network forbidden")):
        runpy.run_path(sys.argv[0], run_name="__main__")
else:
    dependencies()
    if __name__ == "__main__":
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(FetchTests)
        result = unittest.TextTestRunner(stream=sys.stdout, verbosity=2).run(suite)
        passed = result.testsRun - len(result.failures) - len(result.errors) - len(result.skipped)
        print(f"{passed}/{result.testsRun} passed")
        raise SystemExit(0 if result.wasSuccessful() else 1)
