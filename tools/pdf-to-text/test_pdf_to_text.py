#!/usr/bin/env python3
"""Offline self-tests; run with ../../.venv/bin/python test_pdf_to_text.py.

When PyMuPDF is absent, only that dependency gets a minimal stand-in. Its
JSON fixtures are not PDFs: these cases verify the wrapper, not PDF decoding
or Tesseract. No tool functions are replaced. All runtime writes are temporary.
"""
from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
SOURCE = Path(__file__).resolve().with_name('main.py')
ROOT = SOURCE.parents[2]
MISSING = (importlib.util.find_spec('pymupdf') is None
           and importlib.util.find_spec('fitz') is None)


class Page:
    """Minimal PyMuPDF page protocol, including recorded dependency calls."""

    def __init__(self, text):
        self.text = text
        self.calls = []
        self.ocr_error = False

    def get_text(self, kind, **kwargs):
        self.calls.append(('get_text', kind, kwargs))
        return self.text

    def get_textpage_ocr(self, **kwargs):
        self.calls.append(('get_textpage_ocr', kwargs))
        if self.ocr_error:
            raise RuntimeError('engine unavailable')
        return 'ocr-textpage'


class Document:
    """The small subset of the missing dependency consumed by process()."""

    def __init__(self, path):
        try:
            data = json.loads(Path(path).read_text(encoding='utf-8'))
        except json.JSONDecodeError as exc:
            raise RuntimeError('cannot open broken document') from exc
        self.pages = [Page(t) for t in data['pages']]
        self.page_count = len(self.pages)
        self.metadata = data.get('metadata')
        self.password = data.get('password')
        self.needs_pass = bool(self.password)
        self.closed = False

    def __getitem__(self, index):
        return self.pages[index]

    def authenticate(self, password):
        return password == self.password

    def close(self):
        self.closed = True


def load_tool():
    spec = importlib.util.spec_from_file_location('pdf_to_text_under_test', SOURCE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class PdfToTextTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        env = {'ST_ROOT': str(self.root), 'ST_VAR': str(self.root / 'var'),
               'ST_RUN_ID': 'test-run', 'ST_LOG_LEVEL': 'info',
               'PYTHONDONTWRITEBYTECODE': '1', 'NO_COLOR': '1'}
        self.env = patch.dict(os.environ, env)
        self.env.start()
        self.addCleanup(self.env.stop)
        if MISSING:
            dependency = types.ModuleType('pymupdf')
            dependency.open = Document
            dependency.__version__ = 'test-dependency'
            modules = patch.dict(sys.modules, {'pymupdf': dependency})
            modules.start()
            self.addCleanup(modules.stop)
        self.tool = load_tool()

    def pdf(self, name='input.pdf', texts=(' Alpha\n\n', 'Beta\n'), password=None):
        path = self.root / name
        if MISSING:
            path.write_text(json.dumps({'pages': texts, 'password': password,
                                        'metadata': {'title': 'Title', 'author': 'Author'}}),
                            encoding='utf-8')
        else:
            doc = self.tool.fitz.open()
            for text in texts:
                page = doc.new_page()
                if text:
                    page.insert_text((72, 72), text)
            doc.set_metadata({'title': 'Title', 'author': 'Author'})
            options = ({'encryption': self.tool.fitz.PDF_ENCRYPT_AES_256,
                        'owner_pw': 'owner', 'user_pw': password} if password else {})
            doc.save(path, **options)
            doc.close()
        return path

    def invoke(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        handler = logging.StreamHandler(err)
        handler.setFormatter(logging.Formatter('%(levelname)s pdf-to-text: %(message)s'))
        logger = self.tool.log
        with patch.object(logger, 'handlers', [handler]), patch.object(logger, 'propagate', False), \
                patch.object(logger, 'level', logging.INFO), \
                patch.object(sys, 'argv', ['pdf-to-text', *map(str, argv)]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = self.tool.main()
            except SystemExit as exc:
                rc = exc.code
        return rc, out.getvalue(), err.getvalue()

    def test_page_ranges(self):
        for spec, count, want in [('3,1-2,2,, 5-', 6, [0, 1, 2, 4, 5]),
                                  ('-2', 4, [0, 1]), ('2-99', 3, [1, 2]),
                                  ('-', 3, [0, 1, 2]), ('9', 3, []), (' , ', 4, [])]:
            with self.subTest(spec=spec):
                self.assertEqual(self.tool.parse_pages(spec, count), want)
        for spec in ('0', '4-2', '0-2'):
            with self.subTest(spec=spec), self.assertRaisesRegex(ValueError, 'bad page range:'):
                self.tool.parse_pages(spec, 5)
        for spec in ('x', '1-x', '1-2-3', 'x-'):
            with self.subTest(spec=spec), self.assertRaisesRegex(ValueError, f"^bad page range: '{spec}'$"):
                self.tool.parse_pages(spec, 5)

    def test_extract_layout_and_ocr_calls(self):
        page = Page('  Olá\n\n')
        want = [{'page': 1, 'text': '  Olá', 'chars': 3}]
        self.assertEqual(self.tool.extract_doc([page], [0], True, False, 'eng'), want)
        self.assertEqual(page.calls, [('get_text', 'text', {'sort': True})])
        page.calls.clear()
        self.assertEqual(self.tool.extract_doc([page], [0], False, True, 'por+eng'), want)
        self.assertEqual(page.calls, [('get_textpage_ocr', {'flags': 0, 'language': 'por+eng', 'full': True}),
                                      ('get_text', 'text', {'textpage': 'ocr-textpage'})])

    def test_ocr_failure_falls_back(self):
        page = Page('Fallback\n')
        page.ocr_error = True
        with self.assertLogs('pdf-to-text', level='WARNING') as logs:
            result = self.tool.extract_doc([page], [0], True, True, 'eng')
        self.assertEqual(result, [{'page': 1, 'text': 'Fallback', 'chars': 8}])
        self.assertEqual(logs.output, ['WARNING:pdf-to-text:OCR failed on page 1 (engine unavailable); falling back to plain extract'])
        self.assertEqual(page.calls, [('get_textpage_ocr', {'flags': 0, 'language': 'eng', 'full': True}),
                                      ('get_text', 'text', {'sort': True})])

    def test_render_and_hash(self):
        pages = [{'page': 2, 'text': 'A'}, {'page': 5, 'text': 'B'}]
        self.assertEqual(self.tool.render_text(pages, False), 'A\fB')
        self.assertEqual(self.tool.render_text(pages, True), '----- page 2 -----\nA\f----- page 5 -----\nB')
        self.assertEqual(self.tool.render_text([], True), '')
        path = self.root / 'large'
        path.write_bytes(b'a' * ((1 << 20) + 3))
        self.assertEqual(self.tool.sha256_file(path), hashlib.sha256(path.read_bytes()).hexdigest())
        path.write_bytes(b'')
        self.assertEqual(self.tool.sha256_file(path), hashlib.sha256(b'').hexdigest())

    def test_stdout_selection_json_and_markers(self):
        path = self.pdf(texts=('Alpha\n', 'Olá\n'))
        self.assertEqual(self.invoke(path, '--stdout', '-p', '2', '--page-markers'),
                         (0, '----- page 2 -----\nOlá\n', ''))
        rc, out, err = self.invoke(path, '--stdout', '--json', '--layout')
        self.assertEqual((rc, err), (0, ''))
        self.assertEqual(out, json.dumps([{'page': 1, 'text': 'Alpha', 'chars': 5},
                                          {'page': 2, 'text': 'Olá', 'chars': 3}],
                                         ensure_ascii=False, indent=2) + '\n')
        self.assertFalse((self.root / 'var').exists())

    def test_default_output_manifest(self):
        path = self.pdf(texts=('Alpha\n', 'Beta\n'))
        dest = self.root / 'var/out/pdf-to-text/test-run/input.txt'
        self.assertEqual(self.invoke(path), (0, str(dest) + '\n',
                         'INFO pdf-to-text: input.pdf: 2 page(s), 9 chars\n'))
        self.assertEqual(dest.read_text(), 'Alpha\fBeta')
        meta = json.loads(dest.with_name('manifest.json').read_text())
        timestamp = meta.pop('extracted_at')
        from datetime import datetime
        self.assertIsNotNone(datetime.fromisoformat(timestamp).tzinfo)
        version = getattr(self.tool.fitz, '__version__', getattr(self.tool.fitz, 'version', ['?'])[0])
        self.assertEqual(meta, {'source': str(path), 'source_abspath': str(path.resolve()),
                               'sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
                               'page_count': 2, 'pages_extracted': [1, 2], 'char_count': 9,
                               'mode': 'text', 'ocr': False, 'ocr_lang': None,
                               'title': 'Title', 'author': 'Author',
                               'pymupdf_version': version, 'run_id': 'test-run'})

    def test_process_direct_and_close(self):
        path = self.pdf(texts=('Direct\n',))
        args = types.SimpleNamespace(password=None, pages=None, layout=False,
                                     ocr=False, ocr_lang='eng', json=False,
                                     page_markers=False)
        output, manifest = self.tool.process(path, args)
        self.assertEqual(output, 'Direct')
        self.assertEqual(manifest['char_count'], 6)
        if MISSING:
            # Observe objects at the dependency boundary, not a tool function.
            opened = []
            def open_document(path):
                doc = Document(path)
                opened.append(doc)
                return doc
            self.tool.fitz.open = open_document
            data = json.loads(path.read_text())
            data['metadata'] = None
            path.write_text(json.dumps(data))
            _, manifest = self.tool.process(path, args)
            self.assertTrue(opened[0].closed)
            self.assertEqual((manifest['title'], manifest['author']), (None, None))

    def test_explicit_file_directory_and_multiple_outputs(self):
        a, b = self.pdf('a.pdf', ('A\n',)), self.pdf('b.pdf', ('B\n',))
        file = self.root / 'nested/result.txt'
        self.assertEqual(self.invoke(a, '-o', file)[0], 0)
        self.assertEqual(file.read_text(), 'A')
        directory = self.root / 'directory'
        directory.mkdir()
        self.assertEqual(self.invoke(a, '--layout', '-o', directory)[0], 0)
        self.assertEqual(json.loads((directory / 'manifest.json').read_text())['mode'], 'layout')
        rc, out, err = self.invoke(a, b, '--json', '-o', directory)
        self.assertEqual(rc, 0)
        self.assertEqual(out, f'{directory}/a.json\n{directory}/b.json\n')
        self.assertEqual(err, 'INFO pdf-to-text: a.pdf: 1 page(s), 1 chars\nINFO pdf-to-text: b.pdf: 1 page(s), 1 chars\n')
        self.assertEqual(json.loads((directory / 'b.json').read_text()), [{'page': 1, 'text': 'B', 'chars': 1}])
        metas = json.loads((directory / 'manifest.json').read_text())
        self.assertEqual([m['source'] for m in metas], [str(a), str(b)])
        self.assertEqual([m['mode'] for m in metas], ['json', 'json'])
        self.assertEqual(self.invoke(a, b, '--stdout'),
                         (0, 'A\nB\n', 'INFO pdf-to-text: ---- a.pdf ----\nINFO pdf-to-text: ---- b.pdf ----\n'))

    def test_input_errors(self):
        missing = self.root / 'missing.pdf'
        self.assertEqual(self.invoke(missing, self.root),
                         (1, '', f'ERROR pdf-to-text: no such file: {missing}\nERROR pdf-to-text: no such file: {self.root}\n'))
        self.assertFalse((self.root / 'var').exists())
        path = self.pdf()
        for spec, message in [('0', "bad page range: '0'"), ('1-x', "bad page range: '1-x'"),
                               ('99', "page selection '99' matched no pages (1-2)")]:
            self.assertEqual(self.invoke(path, '--stdout', '-p', spec),
                             (1, '', f'ERROR pdf-to-text: {message}\n'))
        rc, out, err = self.invoke()
        self.assertEqual((rc, out), (2, ''))
        self.assertTrue(err.endswith('pdf-to-text: error: the following arguments are required: files\n'))
        rc, out, err = self.invoke(path, '--unknown')
        self.assertEqual((rc, out), (2, ''))
        self.assertTrue(err.endswith('pdf-to-text: error: unrecognized arguments: --unknown\n'))

    def test_usage_errors_have_no_side_effects(self):
        for argv in [(), ('input.pdf', '--unknown'), ('input.pdf', '--output')]:
            with self.subTest(argv=argv), patch.object(self.tool.fitz, 'open') as opened, \
                    patch.object(subprocess, 'run') as run:
                rc, out, err = self.invoke(*argv)
                self.assertEqual((rc, out), (2, ''))
                self.assertIn('error:', err)
                opened.assert_not_called()
                run.assert_not_called()
                self.assertEqual(list(self.root.iterdir()), [])

    def test_document_closed_when_processing_fails(self):
        opened = []
        real_open = self.tool.fitz.open
        def open_document(path):
            doc = real_open(path)
            opened.append(doc)
            return doc
        locked = self.pdf('locked.pdf', password='secret')
        plain = self.pdf('plain.pdf')
        args = types.SimpleNamespace(password=None, pages=None, layout=False, ocr=False,
                                     ocr_lang='eng', json=False, page_markers=False)
        with patch.object(self.tool.fitz, 'open', open_document):
            with self.assertRaises(PermissionError):
                self.tool.process(locked, args)
            with self.assertRaisesRegex(ValueError, 'matched no pages'):
                self.tool.process(plain, types.SimpleNamespace(**{**vars(args), 'pages': '9'}))
        self.assertEqual(len(opened), 2)
        for doc in opened:
            self.assertTrue(getattr(doc, 'is_closed', getattr(doc, 'closed', None)))

    def test_passwords(self):
        path = self.pdf(password='secret', texts=('Private\n',))
        for flags in ((), ('--password', 'wrong')):
            self.assertEqual(self.invoke(path, '--stdout', *flags),
                             (1, '', 'ERROR pdf-to-text: input.pdf is password-protected; pass --password\n'))
        self.assertEqual(self.invoke(path, '--stdout', '--password', 'secret'), (0, 'Private\n', ''))

    def test_empty_and_partial_failure(self):
        empty = self.pdf('empty.pdf', ('',))
        warning = ('WARNING pdf-to-text: empty.pdf yielded no text — it may be scanned/image-only; '
                   'try --ocr (needs the Tesseract engine).\n')
        self.assertEqual(self.invoke(empty, '--stdout'), (3, '\n', warning))
        good = self.pdf('good.pdf', ('Good\n',))
        bad = self.root / 'bad.pdf'
        bad.write_bytes(b'not a PDF')
        # Dependency-specific decoder text is checked against the real exception.
        try:
            self.tool.fitz.open(bad)
        except Exception as exc:
            detail = str(exc)
        else:
            self.fail('invalid fixture unexpectedly accepted')
        dest = self.root / 'partial'
        rc, out, err = self.invoke(bad, good, empty, '-o', dest)
        self.assertEqual(rc, 1)  # read error takes precedence over empty status
        self.assertEqual(out, f'{dest}/good.txt\n{dest}/empty.txt\n')
        self.assertEqual(err, f'ERROR pdf-to-text: failed to read {bad}: {detail}\n'
                         'INFO pdf-to-text: good.pdf: 1 page(s), 4 chars\n' + warning +
                         'INFO pdf-to-text: empty.pdf: 1 page(s), 0 chars\n')
        self.assertEqual([m['char_count'] for m in json.loads((dest / 'manifest.json').read_text())], [4, 0])
        faildir = self.root / 'failed'
        self.assertEqual(self.invoke(bad, '-o', faildir / 'out.txt')[0], 1)
        self.assertEqual(list(faildir.iterdir()), [])

    @unittest.skipUnless(MISSING, 'OCR fixture requires the missing-package stand-in; real Tesseract is not run')
    def test_ocr_options_manifest(self):
        path = self.pdf(texts=('',))
        dest = self.root / 'ocr.txt'
        self.assertEqual(self.invoke(path, '--ocr', '--ocr-lang', 'por+eng', '-o', dest),
                         (3, str(dest) + '\n', 'INFO pdf-to-text: input.pdf: 1 page(s), 0 chars [ocr]\n'))
        meta = json.loads(dest.with_name('manifest.json').read_text())
        self.assertEqual((meta['ocr'], meta['ocr_lang']), (True, 'por+eng'))

    def child(self, code, *args):
        return subprocess.run([sys.executable, '-B', '-c', code, str(SOURCE), *map(str, args)],
                              cwd=self.root, env=dict(os.environ), capture_output=True, text=True, check=False)

    def test_import_failure_and_legacy_import(self):
        blocker = "import sys; sys.modules['pymupdf']=None; sys.modules['fitz']=None; "
        result = self.child(blocker + "import runpy; runpy.run_path(sys.argv[1], run_name='__main__')")
        self.assertEqual((result.returncode, result.stdout), (1, ''))
        self.assertEqual(result.stderr, 'PyMuPDF not installed. Run: uv pip install pymupdf '
                         '(or: cd tools/pdf-to-text && uv venv .venv && uv pip install -r requirements.txt)\n')
        code = ("import sys,types,runpy; sys.modules['pymupdf']=None; "
                "sys.modules['fitz']=types.ModuleType('fitz'); "
                "sys.argv=[sys.argv[1],'--help']; runpy.run_path(sys.argv[0],run_name='__main__')")
        result = self.child(code)
        self.assertEqual((result.returncode, result.stderr), (0, ''))
        self.assertIn('--password', result.stdout)

    def test_interrupt_exit(self):
        path = self.pdf()
        code = ("import sys,types,runpy\n"
                "dep=types.ModuleType('pymupdf')\n"
                "def interrupted(path): raise KeyboardInterrupt\n"
                "dep.open=interrupted\nsys.modules['pymupdf']=dep\n"
                "sys.argv=[sys.argv[1],sys.argv[2],'--stdout']\n"
                "runpy.run_path(sys.argv[0],run_name='__main__')\n")
        result = self.child(code, path)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (130, '', ''))

    def test_launcher_help_and_error(self):
        result = subprocess.run([str(ROOT / 'bin/pdf-to-text'), '--help'], cwd=self.root,
                                env=dict(os.environ), capture_output=True, text=True, check=False)
        self.assertEqual((result.returncode, result.stderr), (0, ''))
        source = SOURCE.read_text()
        block = source.split('# MANPAGE >>>\n', 1)[1].split('# MANPAGE <<<', 1)[0]
        expected = ''.join(line[2:] + '\n' for line in block.splitlines())
        self.assertEqual(result.stdout, expected)
        missing = self.root / 'missing.pdf'
        result = subprocess.run([str(ROOT / 'bin/pdf-to-text'), str(missing), '--stdout'],
                                cwd=self.root, env=dict(os.environ), capture_output=True, text=True, check=False)
        self.assertEqual((result.returncode, result.stdout), (1, ''))
        if 'PyMuPDF not installed.' in result.stderr:
            self.assertEqual(result.stderr, 'PyMuPDF not installed. Run: uv pip install pymupdf '
                             '(or: cd tools/pdf-to-text && uv venv .venv && uv pip install -r requirements.txt)\n')
        else:
            self.assertEqual(result.stderr, f'ERROR pdf-to-text: no such file: {missing}\n')


if __name__ == '__main__':
    if MISSING:
        print('SKIP real PDF decoding and Tesseract: PyMuPDF is absent; using a minimal dependency stand-in', flush=True)
    result = unittest.TextTestRunner(stream=sys.stdout, verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(PdfToTextTests))
    passed = result.testsRun - len(result.failures) - len(result.errors) - len(result.skipped)
    print(f'{passed}/{result.testsRun} passed', flush=True)
    sys.exit(0 if result.wasSuccessful() else 1)
