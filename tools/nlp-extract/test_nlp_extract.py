#!/usr/bin/env python3
"""Offline self-tests; run with ../../.venv/bin/python test_nlp_extract.py.

Third-party modules are faked at their import boundary; main.py runs unchanged.
No model downloads, installed NLP packages, or network access are required.
"""
from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.dont_write_bytecode = True


class Terminal(io.StringIO):
    def isatty(self):
        return True


class Interrupted(io.StringIO):
    def read(self, *args):
        raise KeyboardInterrupt


class FakeNLP:
    """A small spaCy-compatible document for 'Alice met Alice.'."""
    def __init__(self, pipes=(), interrupt=False):
        self.pipe_names = list(pipes)
        self.meta = {'version': '1.2', 'spacy_version': '3.8', 'lang': 'en'}
        self.max_length = 1
        self.inputs = []
        self.interrupt = interrupt

    def add_pipe(self, name):
        self.pipe_names.append(name)

    def __call__(self, text):
        self.inputs.append(text)
        if self.interrupt:
            raise KeyboardInterrupt
        specs = [('Alice', 0, 'PROPN', 'NNP', 'Alice', 'PERSON'),
                 (' ', 5, 'SPACE', '_SP', ' ', ''),
                 ('met', 6, 'VERB', 'VBD', 'meet', ''),
                 ('Alice', 10, 'PROPN', 'NNP', 'Alice', 'PERSON'),
                 ('.', 15, 'PUNCT', '.', '.', '')]
        tokens = [SimpleNamespace(i=i, text=t, idx=idx, pos_=pos, tag_=tag,
                    lemma_=lemma, ent_type_=ent, is_space=t.isspace(),
                    is_stop=False, is_alpha=t.isalpha(), is_punct=t == '.', like_num=False)
                  for i, (t, idx, pos, tag, lemma, ent) in enumerate(specs)]

        class Doc(list):
            ents = [SimpleNamespace(text='Alice', label_='PERSON', start_char=0,
                                    end_char=5, start=0, end=1),
                    SimpleNamespace(text='Alice', label_='PERSON', start_char=10,
                                    end_char=15, start=3, end=4)]
            sents = ('Alice met Alice.',)
        return Doc(tokens)


class FakeSpacy(ModuleType):
    def __init__(self, *, missing=(), gpu=False, pipes=(), interrupt=False):
        super().__init__('spacy')
        self.missing = set(missing)
        self.gpu = gpu
        self.loads = []
        self.gpu_calls = 0
        self.nlp = FakeNLP(pipes, interrupt)

    def prefer_gpu(self):
        self.gpu_calls += 1
        if isinstance(self.gpu, Exception):
            raise self.gpu
        return self.gpu

    def load(self, name, **kwargs):
        self.loads.append((name, kwargs))
        if name in self.missing:
            raise OSError('model absent')
        return self.nlp

    def explain(self, label):
        return {'PROPN': 'proper noun', 'VERB': 'verb', 'PUNCT': 'punctuation',
                'NNP': 'proper singular noun', 'VBD': 'past tense verb',
                'PERSON': 'People'}.get(label)


class FakeRequests(ModuleType):
    class RequestException(Exception):
        pass

    def __init__(self, events):
        super().__init__('requests')
        self.events = iter(events)
        self.calls = []
        self.sessions = 0

    def Session(self):
        self.sessions += 1
        return self

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        event = next(self.events)
        if isinstance(event, Exception):
            raise event
        return event


class FakeResponse:
    def __init__(self, status=200, html='<p>Alice met Alice.</p>', apparent='utf-8'):
        self.status_code = status
        self.url = 'https://example.invalid/final'
        self.text = html
        self.encoding = 'latin-1'
        self.apparent_encoding = apparent
        self.checked = 0

    def raise_for_status(self):
        self.checked += 1
        if self.status_code >= 400:
            raise FakeRequests.RequestException(f'HTTP {self.status_code}')


class ExtractTests(unittest.TestCase):
    def setUp(self):
        scratch = ROOT / '_tmp' / 'group-a'
        scratch.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(prefix='nlp-extract-', dir=scratch)
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.env = {**os.environ, 'ST_VAR': str(self.base / 'var'),
                    'ST_ROOT': str(self.base), 'ST_RUN_ID': 'offline-test',
                    'ST_LOG_LEVEL': 'info', 'PYTHONDONTWRITEBYTECODE': '1',
                    'NO_COLOR': '1'}
        self.enterContext(patch.dict(os.environ, self.env))
        # Fail closed if a future regression attempts a real network connection.
        self.enterContext(patch.object(socket.socket, 'connect',
                                      side_effect=AssertionError('network forbidden')))
        spec = importlib.util.spec_from_file_location('nlp_extract_under_test', HERE / 'main.py')
        self.m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.m)

    def args(self, *args):
        return self.m._build_parser().parse_args(args)

    def invoke(self, args, stdin=''):
        out = io.StringIO()
        with patch.object(sys, 'stdin', io.StringIO(stdin)), contextlib.redirect_stdout(out):
            code = self.m.main(args)
        return code, out.getvalue()

    def test_unknown_option_exits_two_without_acquisition(self):
        with patch.object(self.m, 'acquire_text') as acquire, \
                patch.object(subprocess, 'Popen') as spawn, \
                contextlib.redirect_stderr(io.StringIO()), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            with self.assertRaises(SystemExit) as cm:
                self.m.main(['https://example.invalid', '--unknown-option'])
        self.assertEqual(cm.exception.code, 2)
        self.assertEqual(out.getvalue(), '')
        acquire.assert_not_called()
        spawn.assert_not_called()
        self.assertFalse((self.base / 'var').exists())

    def test_parser_defaults_and_all_options(self):
        args = self.args()
        self.assertEqual(vars(args), dict(source=None, file=None, model=None, render=False,
            raw=False, no_tokens=False, include_text=False, max_chars=0, output=None, stdout=False))
        args = self.args('https://example.invalid', '--file', 'x.txt', '--model', 'custom',
                         '--render', '--raw', '--no-tokens', '--include-text', '--max-chars', '12',
                         '-o', 'out', '--stdout')
        self.assertEqual(vars(args), dict(source='https://example.invalid', file=Path('x.txt'),
            model='custom', render=True, raw=True, no_tokens=True, include_text=True,
            max_chars=12, output=Path('out'), stdout=True))

    def test_parser_error_and_help(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as cm:
            self.args('--max-chars', 'bad')
        self.assertEqual(cm.exception.code, 2)
        self.assertTrue(err.getvalue().endswith("nlp-extract: error: argument --max-chars: invalid int value: 'bad'\n"))
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as cm:
            self.args('--help')
        self.assertEqual(cm.exception.code, 0)
        self.assertIn('Extract all POS tags and named entities (NER)', out.getvalue())

    def test_negative_max_chars_is_usage_error(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as cm:
            self.args('--max-chars', '-1')
        self.assertEqual(cm.exception.code, 2)
        self.assertTrue(err.getvalue().endswith(
            'nlp-extract: error: argument --max-chars: must be >= 0 (got: -1)\n'))

    def test_file_sources_and_precedence(self):
        p = self.base / 'article.txt'
        p.write_bytes(b'caf\xc3\xa9\xff\n')
        expected = ('café\ufffd\n', {'source': 'file', 'path': str(p), 'method': 'file-text'})
        self.assertEqual(self.m.read_file(p), expected)
        self.assertEqual(self.m.acquire_text(self.args(str(p))), expected)
        self.assertEqual(self.m.acquire_text(self.args('ignored', '--file', str(p))), expected)
        with self.assertRaises(FileNotFoundError):
            self.m.read_file(self.base / 'absent')

    def test_stdin_and_invalid_sources(self):
        for argv in ([], ['-']):
            with patch.object(sys, 'stdin', io.StringIO('hello\n')):
                self.assertEqual(self.m.acquire_text(self.args(*argv)),
                    ('hello\n', {'source': 'stdin', 'method': 'stdin'}))
        with patch.object(sys, 'stdin', Terminal()):
            self.assertEqual(self.m.acquire_text(self.args()), (None, {'source': 'none',
                'error': 'no URL/--file given and stdin is a terminal'}))
        self.assertEqual(self.m.acquire_text(self.args('ftp://invalid')), (None,
            {'source': 'unknown', 'error': "'ftp://invalid' is neither an http(s) URL nor an existing file"}))

    def test_html_last_resort_and_optional_user_agent(self):
        self.enterContext(patch.dict(sys.modules, trafilatura=None, bs4=None, fake_useragent=None))
        html = '<p>Hello</p><p>world</p>'
        self.assertEqual(self.m._html_to_text(html), ' Hello  world ')
        for suffix in ('.html', '.HTM', '.xhtml'):
            p = self.base / ('page' + suffix)
            p.write_text(html)
            self.assertEqual(self.m.read_file(p), (' Hello  world ',
                {'source': 'file', 'path': str(p), 'method': 'file-html+trafilatura'}))
        self.assertEqual(self.m._random_ua(), self.m._UA_FALLBACK)
        self.assertEqual(self.m._browser_headers(), {
            'User-Agent': self.m._UA_FALLBACK,
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8',
            'Accept-Language': 'en;q=0.9,pt;q=0.8', 'Upgrade-Insecure-Requests': '1',
            'Sec-Fetch-Dest': 'document', 'Sec-Fetch-Mode': 'navigate', 'Sec-Fetch-Site': 'none'})

    def test_cleaning_end_matter_and_markers(self):
        raw = 'One[12]  \nTwo[a]\nThree[citation needed]\nFour\nFive\nReferences:\nbook'
        text, meta = self.m.clean_text(raw)
        self.assertEqual(text, 'One\nTwo\nThree\nFour\nFive')
        self.assertEqual(meta, {'applied': True, 'chars_before': len(raw), 'cut_heading': 'References:',
            'lines_removed': 2, 'citation_markers_removed': 3, 'chars_after': len(text)})
        self.assertEqual(self.m._cleaning_line(meta),
            f"- Cleaned: {len(raw)} → {len(text)} chars; cut from 'References:' (2 lines); 3 citation markers removed")

    def test_cleaning_short_heading_whitespace_and_nonmarkers(self):
        raw = 'References\nkeep [xylophone] [NASA]\n\n\nlast [SIC]\t\n'
        text, meta = self.m.clean_text(raw)
        self.assertEqual(text, 'References\nkeep [xylophone] [NASA]\n\nlast')
        self.assertNotIn('cut_heading', meta)
        self.assertEqual(meta['citation_markers_removed'], 1)
        self.assertEqual(self.m.clean_text('  \n')[0], '')
        self.assertEqual(self.m._cleaning_line(None), '- Cleaning: disabled (--raw)')
        self.assertEqual(self.m._cleaning_line({'applied': False}), '- Cleaning: disabled (--raw)')

    def test_main_failure_exits_and_diagnostics(self):
        cases = [(['ftp://invalid'], '', "no text could be obtained ('ftp://invalid' is neither an http(s) URL nor an existing file)"),
                 (['-'], '  ', 'no text could be obtained (stdin)'),
                 (['-'], '[12]', 'text was empty after cleaning; re-run with --raw to keep it')]
        for args, stdin, message in cases:
            with self.subTest(args=args, stdin=stdin), self.assertLogs(self.m.log, level='ERROR') as logs:
                self.assertEqual(self.invoke(args, stdin), (4, ''))
            self.assertEqual(logs.output, ['ERROR:nlp-extract:' + message])
        p = self.base / 'missing.txt'
        with self.assertLogs(self.m.log, level='ERROR') as logs:
            self.assertEqual(self.invoke(['--file', str(p)]), (4, ''))
        self.assertEqual(logs.output, [f"ERROR:nlp-extract:[Errno 2] No such file or directory: '{p}'"])
        with patch.object(sys, 'stdin', Interrupted()), self.assertLogs(self.m.log, level='WARNING') as logs:
            self.assertEqual(self.m.main(['-']), 130)
        self.assertEqual(logs.output, ['WARNING:nlp-extract:aborted'])
        self.assertFalse((self.base / 'var').exists())

    def test_missing_spacy_error_with_raw_and_truncation(self):
        self.enterContext(patch.dict(sys.modules, spacy=None))
        for extra, text in (([], 'hello'), (['--raw'], '[12]'),
                            (['--max-chars', '2'], 'hello'), (['--max-chars', '0'], 'hello')):
            with self.subTest(extra=extra), self.assertLogs(self.m.log, level='INFO') as logs:
                with self.assertRaises(SystemExit) as cm:
                    self.invoke(['-', '--model', 'custom', *extra], text)
            if extra == ['--max-chars', '2']:
                self.assertIn('INFO:nlp-extract:truncating text to 2 chars (was 5)', logs.output)
            if extra == ['--raw']:
                self.assertEqual(logs.output, ['INFO:nlp-extract:loading model custom ...'])
            self.assertEqual(cm.exception.code,
                "Missing dependency 'spacy'. Install with: pip install -r requirements.txt")
        with self.assertRaises(SystemExit) as cm:
            self.m.load_model('custom')
        self.assertEqual(cm.exception.code,
            "Missing dependency 'spacy'. Install with: pip install -r requirements.txt")

    def test_missing_requests_url_dispatch(self):
        self.enterContext(patch.dict(sys.modules, requests=None))
        for url in ('http://example.invalid', 'HTTPS://example.invalid'):
            with self.assertRaises(SystemExit) as cm:
                self.m.acquire_text(self.args(url, '--render'))
            self.assertEqual(cm.exception.code,
                "Missing dependency 'requests'. Install with: pip install -r requirements.txt")

    def test_missing_playwright_render(self):
        self.enterContext(patch.dict(sys.modules, {'playwright': None, 'playwright.sync_api': None}))
        with self.assertLogs(self.m.log, level='WARNING') as logs:
            self.assertEqual(self.m._fetch_render('https://example.invalid'),
                (None, {'method': 'headless-chrome-render', 'error': 'playwright not installed'}))
        self.assertEqual(logs.output, ['WARNING:nlp-extract:--render needs playwright (pip install playwright && playwright install chromium); skipping render'])

    def install_spacy(self, **kwargs):
        fake = FakeSpacy(**kwargs)
        self.enterContext(patch.dict(sys.modules, spacy=fake))
        return fake

    def install_http(self, events, extracted=' Alice met Alice. '):
        requests = FakeRequests(events)
        trafilatura = ModuleType('trafilatura')
        calls = []

        def extract(html, **kwargs):
            calls.append((html, kwargs))
            if isinstance(extracted, Exception):
                raise extracted
            return extracted

        trafilatura.extract = extract
        ua = ModuleType('fake_useragent')
        ua.calls = []

        def user_agent(**kwargs):
            ua.calls.append(kwargs)
            return SimpleNamespace(random=f'offline-agent-{len(ua.calls)}')

        ua.UserAgent = user_agent
        self.enterContext(patch.dict(sys.modules, requests=requests,
                                    trafilatura=trafilatura, fake_useragent=ua))
        return requests, calls, ua

    def test_load_model_gpu_cpu_and_sentence_components(self):
        for gpu, pipes, device in [(True, (), True), (False, ('senter',), False),
                                  (RuntimeError('no CUDA'), ('sentencizer',), False)]:
            with self.subTest(gpu=gpu, pipes=pipes):
                fake = self.install_spacy(gpu=gpu, pipes=pipes)
                self.assertIs(self.m.load_model('custom'), fake.nlp)
                self.assertEqual(fake.loads, [('custom', {'exclude': ['parser']})])
                self.assertEqual(fake.gpu_calls, 1)
                self.assertEqual(self.m._GPU_ACTIVE, device)
                self.assertEqual(fake.nlp.pipe_names, list(pipes) or ['sentencizer'])
        fake = self.install_spacy(missing=['absent'])
        with self.assertRaises(self.m.ModelMissing) as cm:
            self.m.load_model('absent')
        self.assertEqual(str(cm.exception), 'absent')
        self.assertIsInstance(cm.exception.__cause__, OSError)

    def test_analyze_pos_ner_offsets_and_no_tokens(self):
        fake = self.install_spacy()
        nlp = self.m.load_model('custom')
        with self.assertLogs(self.m.log, level='WARNING') as logs:
            result = self.m.analyze('Alice met Alice.', nlp)
        self.assertEqual(logs.output,
                         ['WARNING:nlp-extract:raised model max_length to 17 for a long document'])
        self.assertEqual(nlp.max_length, 17)
        self.assertEqual(result['counts'], {'characters': 16, 'tokens': 4, 'sentences': 1,
            'entities': 2, 'unique_entities': 1, 'pos_tags': 3, 'entity_labels': 1})
        self.assertEqual(result['pos_counts'], {'PROPN': 2, 'VERB': 1, 'PUNCT': 1})
        self.assertEqual(result['tag_counts'], {'NNP': 2, 'VBD': 1, '.': 1})
        self.assertEqual(result['entity_counts'], {'PERSON': 2})
        self.assertEqual(result['unique_entities'], {'PERSON': [{'text': 'Alice', 'count': 2}]})
        self.assertEqual(result['entities'], [
            {'text': 'Alice', 'label': 'PERSON', 'description': 'People', 'start': 0,
             'end': 5, 'start_token': 0, 'end_token': 1},
            {'text': 'Alice', 'label': 'PERSON', 'description': 'People', 'start': 10,
             'end': 15, 'start_token': 3, 'end_token': 4}])
        self.assertEqual(result['tokens'], [
            {'i': 0, 'text': 'Alice', 'lemma': 'Alice', 'pos': 'PROPN', 'tag': 'NNP',
             'start': 0, 'end': 5, 'is_stop': False, 'is_alpha': True,
             'is_punct': False, 'like_num': False, 'ent_type': 'PERSON'},
            {'i': 2, 'text': 'met', 'lemma': 'meet', 'pos': 'VERB', 'tag': 'VBD',
             'start': 6, 'end': 9, 'is_stop': False, 'is_alpha': True,
             'is_punct': False, 'like_num': False, 'ent_type': None},
            {'i': 3, 'text': 'Alice', 'lemma': 'Alice', 'pos': 'PROPN', 'tag': 'NNP',
             'start': 10, 'end': 15, 'is_stop': False, 'is_alpha': True,
             'is_punct': False, 'like_num': False, 'ent_type': 'PERSON'},
            {'i': 4, 'text': '.', 'lemma': '.', 'pos': 'PUNCT', 'tag': '.',
             'start': 15, 'end': 16, 'is_stop': False, 'is_alpha': False,
             'is_punct': True, 'like_num': False, 'ent_type': None}])
        self.assertEqual(result['legend'], {
            'pos': {'PROPN': 'proper noun', 'VERB': 'verb', 'PUNCT': 'punctuation'},
            'tag': {'NNP': 'proper singular noun', 'VBD': 'past tense verb', '.': None},
            'entity': {'PERSON': 'People'}})
        without = self.m.analyze('Alice met Alice.', nlp, include_tokens=False)
        self.assertNotIn('tokens', without)
        self.assertEqual(without, {k: v for k, v in result.items() if k != 'tokens'})
        self.assertEqual(fake.nlp.inputs, ['Alice met Alice.'] * 2)

    def assert_artifacts(self, out_dir, doc, text):
        self.assertEqual({p.name for p in out_dir.iterdir()},
                         {'nlp.json', 'entities.csv', 'summary.md', 'text.txt'})
        self.assertEqual(json.loads((out_dir / 'nlp.json').read_text()), doc)
        self.assertEqual((out_dir / 'text.txt').read_text(), text)
        self.assertEqual((out_dir / 'entities.csv').read_bytes(),
            b'text,label,description,start,end\r\nAlice,PERSON,People,0,5\r\nAlice,PERSON,People,10,15\r\n')
        summary = (out_dir / 'summary.md').read_text()
        self.assertIn('| PERSON | People | 2 | 1 |', summary)
        self.assertIn('| Alice | PERSON | 2 |', summary)
        self.assertIn('| tokens | 4 |', summary)
        self.assertIn(f"- Text SHA-256: `{hashlib.sha256(text.encode()).hexdigest()}`", summary)

    def test_main_default_model_fallback_and_output_artifacts(self):
        fake = self.install_spacy(missing=[self.m.DEFAULT_MODEL], gpu=True)
        target = self.base / 'custom-output'
        with self.assertLogs(self.m.log, level='INFO') as logs:
            code, out = self.invoke(['-', '--output', str(target), '--include-text',
                                     '--max-chars', '16'], 'Alice[12] met Alice. trailing')
        self.assertEqual((code, out), (0, str(target) + '\n'))
        self.assertEqual(fake.loads, [(self.m.DEFAULT_MODEL, {'exclude': ['parser']}),
                                      (self.m.FALLBACK_MODEL, {'exclude': ['parser']})])
        self.assertTrue(any('falling back' in line for line in logs.output))
        self.assertEqual(fake.nlp.inputs, ['Alice met Alice.'])
        doc = json.loads((target / 'nlp.json').read_text())
        self.assertEqual(doc['model'], {'name': self.m.FALLBACK_MODEL, 'version': '1.2',
            'spacy_version': '3.8', 'lang': 'en', 'pipeline': ['sentencizer'], 'device': 'gpu'})
        self.assertEqual(doc['text'], 'Alice met Alice.')
        self.assertEqual(doc['source']['truncated_to'], 16)
        self.assertEqual(doc['source']['cleaning']['citation_markers_removed'], 1)
        self.assertEqual(doc['counts']['entities'], 2)
        self.assertEqual(len(doc['tokens']), 4)
        self.assert_artifacts(target, doc, 'Alice met Alice.')

    def test_main_stdout_no_tokens_raw_and_default_output(self):
        fake = self.install_spacy(gpu=RuntimeError('no CUDA'), pipes=('senter',))
        with self.assertLogs(self.m.log, level='INFO') as logs:
            code, out = self.invoke(['-', '--model', 'custom', '--stdout', '--no-tokens', '--raw'],
                                    'Alice met Alice.')
        self.assertIn('INFO:nlp-extract:model custom ready on cpu', logs.output)
        self.assertEqual(code, 0)
        doc = json.loads(out)
        self.assertNotIn('tokens', doc)
        self.assertNotIn('text', doc)
        self.assertEqual(doc['counts']['tokens'], 4)
        self.assertEqual(doc['entity_counts'], {'PERSON': 2})
        self.assertEqual(doc['source']['cleaning'], {'applied': False})
        self.assertEqual(doc['model']['name'], 'custom')
        self.assertEqual(doc['model']['device'], 'cpu')
        self.assertEqual(doc['model']['pipeline'], ['senter'])
        self.assertEqual(fake.loads, [('custom', {'exclude': ['parser']})])
        self.assert_artifacts(self.base / 'var/out/nlp-extract/offline-test', doc, 'Alice met Alice.')

    def test_main_default_model_success_and_missing_model_exit_three(self):
        fake = self.install_spacy()
        with self.assertLogs(self.m.log, level='INFO'):
            self.assertEqual(self.invoke(['-', '--stdout'], 'Alice met Alice.')[0], 0)
        self.assertEqual(fake.loads, [(self.m.DEFAULT_MODEL, {'exclude': ['parser']})])
        for args, missing, expected in [
                ([], [self.m.DEFAULT_MODEL, self.m.FALLBACK_MODEL],
                 [self.m.DEFAULT_MODEL, self.m.FALLBACK_MODEL]),
                (['--model', 'absent'], ['absent'], ['absent'])]:
            with self.subTest(args=args):
                fake = self.install_spacy(missing=missing)
                target = self.base / ('missing-' + str(len(args)))
                with self.assertLogs(self.m.log, level='ERROR') as logs:
                    self.assertEqual(self.invoke(['-', '-o', str(target), *args], 'Alice'), (3, ''))
                self.assertEqual([name for name, _ in fake.loads], expected)
                self.assertIn('-m spacy download', logs.output[-1])
                self.assertFalse(target.exists())
                self.assertEqual(fake.nlp.inputs, [])

    def test_main_analysis_interruption(self):
        fake = self.install_spacy(interrupt=True)
        with self.assertLogs(self.m.log, level='WARNING') as logs:
            self.assertEqual(self.invoke(['-'], 'Alice met Alice.'), (130, ''))
        self.assertEqual(logs.output[-1], 'WARNING:nlp-extract:aborted')
        self.assertEqual(fake.nlp.inputs, ['Alice met Alice.'])
        self.assertFalse((self.base / 'var').exists())

    def test_http_success_and_primary_html_provenance(self):
        response = FakeResponse()
        requests, calls, ua = self.install_http([response])
        url = 'https://example.invalid/article'
        text, meta = self.m.acquire_text(self.args(url))
        self.assertEqual(text, 'Alice met Alice.')
        self.assertEqual(meta, {'source': 'url', 'url': url, 'method': 'requests+trafilatura',
            'http_status': 200, 'final_url': response.url, 'user_agent': 'offline-agent-1'})
        self.assertEqual(requests.sessions, 1)
        self.assertEqual(requests.calls, [(url, {'timeout': 30, 'allow_redirects': True,
            'headers': {'User-Agent': 'offline-agent-1',
                'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8',
                'Accept-Language': 'en;q=0.9,pt;q=0.8', 'Upgrade-Insecure-Requests': '1',
                'Sec-Fetch-Dest': 'document', 'Sec-Fetch-Mode': 'navigate', 'Sec-Fetch-Site': 'none',
                'Referer': 'https://example.invalid/'}})])
        self.assertEqual(calls, [(response.text, {'url': url, 'include_comments': False,
                                    'include_tables': True, 'favor_recall': True})])
        self.assertEqual(ua.calls, [{'os': 'Linux', 'browsers': 'Chrome', 'platforms': 'desktop'}])
        self.assertEqual(response.checked, 1)
        self.assertEqual(response.encoding, 'utf-8')

    def test_http_retry_rotates_agent_and_retains_final_status(self):
        bad, good = FakeResponse(503), FakeResponse(apparent=None)
        requests, calls, ua = self.install_http([
            FakeRequests.RequestException('connection lost'), bad, good])
        text, meta = self.m.fetch_url('https://example.invalid/article')
        self.assertEqual(text, 'Alice met Alice.')
        self.assertEqual(len(requests.calls), 3)
        self.assertEqual([kw['headers']['User-Agent'] for _, kw in requests.calls],
                         ['offline-agent-1', 'offline-agent-2', 'offline-agent-3'])
        self.assertEqual(meta['http_status'], 200)
        self.assertEqual(meta['final_url'], good.url)
        self.assertEqual(meta['user_agent'], 'offline-agent-3')
        self.assertNotIn('error', meta)
        self.assertEqual((bad.checked, good.checked), (1, 1))
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(ua.calls), 3)
        self.assertEqual(good.encoding, 'latin-1')

    def test_http_exhaustion_status_and_render_missing(self):
        requests, calls, _ = self.install_http([FakeResponse(403) for _ in range(3)])
        with self.assertLogs(self.m.log, level='INFO'):
            text, meta = self.m.fetch_url('https://example.invalid')
        self.assertIsNone(text)
        self.assertEqual(len(requests.calls), 3)
        self.assertEqual(calls, [])
        self.assertEqual(meta, {'source': 'url', 'url': 'https://example.invalid',
            'method': 'requests+trafilatura', 'http_status': 403,
            'final_url': 'https://example.invalid/final', 'user_agent': 'offline-agent-3',
            'error': 'HTTP 403'})
        requests, _, _ = self.install_http([FakeRequests.RequestException('offline')] * 2)
        self.enterContext(patch.dict(sys.modules, {'playwright': None, 'playwright.sync_api': None}))
        with self.assertLogs(self.m.log, level='WARNING'):
            text, meta = self.m.fetch_url('https://example.invalid', attempts=2, render=True)
        self.assertIsNone(text)
        self.assertEqual(len(requests.calls), 2)
        self.assertNotIn('http_status', meta)
        self.assertEqual(meta['error'], 'offline')
        self.assertEqual(meta['render_error'], 'playwright not installed')
        self.assertEqual(meta['render_method'], 'headless-chrome-render')

    def test_html_bs4_fallback_removes_invisible_tags(self):
        for extracted in ('   ', RuntimeError('extract failed')):
            with self.subTest(extracted=extracted):
                self.install_http([], extracted=extracted)
                bs4 = ModuleType('bs4')
                removed = []
                calls = []

                class Soup:
                    def __call__(self, tags):
                        calls.append(tags)
                        return [SimpleNamespace(decompose=lambda tag=tag: removed.append(tag))
                                for tag in tags]

                    def get_text(self, **kwargs):
                        calls.append(kwargs)
                        return 'Visible prose'

                def beautiful_soup(html, parser):
                    calls.append((html, parser))
                    return Soup()

                bs4.BeautifulSoup = beautiful_soup
                self.enterContext(patch.dict(sys.modules, bs4=bs4))
                html = '<p>Visible prose</p><script>hidden</script>'
                path = self.base / 'page.html'
                path.write_text(html)
                self.assertEqual(self.m.read_file(path), ('Visible prose',
                    {'source': 'file', 'path': str(path), 'method': 'file-html+trafilatura'}))
                self.assertEqual(removed, ['script', 'style', 'noscript', 'template'])
                self.assertEqual(calls, [(html, 'lxml'), removed, {'separator': '\n', 'strip': True}])

    def document(self, entities=True):
        analysis = {'counts': {'characters': 5, 'tokens': 1, 'sentences': 1,
                    'entities': int(entities), 'unique_entities': int(entities),
                    'pos_tags': 1, 'entity_labels': int(entities)},
                    'pos_counts': {'PROPN': 1}, 'tag_counts': {'NNP': 1},
                    'entity_counts': {'PERSON': 1} if entities else {},
                    'unique_entities': {'PERSON': [{'text': 'Alice', 'count': 1}]} if entities else {},
                    'entities': [{'text': 'Alice', 'label': 'PERSON', 'description': 'People',
                                  'start': 0, 'end': 5}] if entities else [],
                    'legend': {'pos': {'PROPN': 'proper noun'}, 'entity': {'PERSON': 'People'}}}
        return self.m.build_document('Alice', {'source': 'stdin', 'method': 'stdin'}, analysis,
                    {'name': 'fixture', 'version': '1', 'spacy_version': '3'}, include_text=True)

    def test_document_provenance_and_output_directory(self):
        doc = self.document()
        self.assertEqual(doc['tool'], 'nlp-extract')
        self.assertEqual(doc['run_id'], 'offline-test')
        self.assertEqual(doc['text'], 'Alice')
        self.assertEqual(doc['text_sha256'], hashlib.sha256(b'Alice').hexdigest())
        self.assertRegex(doc['generated_at_utc'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$')
        self.assertEqual(self.m.build_document('x', {}, {}, {}, include_text=False).keys(),
                         {'tool', 'run_id', 'generated_at_utc', 'source', 'model', 'text_sha256'})
        expected = self.base / 'var/out/nlp-extract/offline-test'
        self.assertEqual(self.m.run_out_dir(), expected)
        self.assertTrue(expected.is_dir())
        self.assertEqual(self.m.run_out_dir(), expected)

    def test_csv_exact_quoting_unicode_and_empty(self):
        path = self.base / 'entities.csv'
        entity = {'text': 'é, "name"', 'label': 'PERSON', 'description': None, 'start': 1, 'end': 10}
        self.m.write_entities_csv(path, [entity])
        self.assertEqual(path.read_bytes(), 'text,label,description,start,end\r\n"é, ""name""",PERSON,,1,10\r\n'.encode())
        self.m.write_entities_csv(path, [])
        self.assertEqual(path.read_bytes(), b'text,label,description,start,end\r\n')

    def test_summary_exact_entities_and_empty(self):
        doc = self.document()
        prefix = (f"# nlp-extract — stdin\n\n- Run id: `offline-test`\n- Generated: {doc['generated_at_utc']}\n"
                  '- Source method: stdin\n- Cleaning: disabled (--raw)\n'
                  '- Model: fixture (v1, spaCy 3)\n'
                  f"- Text SHA-256: `{doc['text_sha256']}`\n\n## Counts\n\n"
                  '| metric | value |\n| --- | ---: |\n| characters | 5 |\n| tokens | 1 |\n'
                  '| sentences | 1 |\n| entities | 1 |\n| unique entities | 1 |\n\n'
                  '## Part-of-speech distribution (Universal POS)\n\n| POS | description | count |\n'
                  '| --- | --- | ---: |\n| PROPN | proper noun | 1 |\n\n## Named entities by label\n\n'
                  '| label | description | total | unique |\n| --- | --- | ---: | ---: |\n')
        self.assertEqual(self.m.render_summary_md(doc), prefix + '| PERSON | People | 1 | 1 |\n\n'
            '## Top entities\n\n| entity | label | count |\n| --- | --- | ---: |\n| Alice | PERSON | 1 |\n')
        empty = self.m.render_summary_md(self.document(False))
        self.assertTrue(empty.endswith('| — | (no entities found) | 0 | 0 |\n\n## Top entities\n\n_None found._\n'))

    def test_launcher_help_and_error(self):
        # Real launcher and st-man; fake only its external Python executable.
        fakebin = self.base / 'bin'
        fakebin.mkdir()
        record = self.base / 'argv.json'
        fake = fakebin / 'python3'
        fake.write_text(f'#!{sys.executable}\nimport json, os, sys\n'
            "with open(os.environ['ARGV_RECORD'], 'w') as f: json.dump(sys.argv[1:], f)\n"
            'os.execv(sys.executable, [sys.executable, "-B", *sys.argv[1:]])\n')
        fake.chmod(0o755)
        env = {**self.env, 'PATH': str(fakebin) + os.pathsep + os.environ['PATH'],
               'ARGV_RECORD': str(record)}
        result = subprocess.run([str(ROOT / 'bin/nlp-extract'), '--help'], env=env,
            cwd=self.base, input='', text=True, capture_output=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, '')
        source = (HERE / 'main.py').read_text()
        man = source.split('# MANPAGE >>>\n', 1)[1].split('# MANPAGE <<<', 1)[0]
        expected = '\n'.join(line[2:] if line.startswith('# ') else line[1:] for line in man.splitlines()) + '\n'
        self.assertEqual(result.stdout, expected)
        self.assertFalse(record.exists())
        missing = self.base / 'absent.txt'
        result = subprocess.run([str(ROOT / 'bin/nlp-extract'), '--file', str(missing)], env=env,
            cwd=self.base, input='', text=True, capture_output=True, check=False)
        self.assertEqual(result.returncode, 4)
        self.assertEqual(result.stdout, '')
        self.assertEqual(result.stderr, f"ERROR nlp-extract: [Errno 2] No such file or directory: '{missing}'\n")
        if not (HERE / '.venv/bin/python').exists():
            self.assertEqual(json.loads(record.read_text()), [str(HERE / 'main.py'), '--file', str(missing)])


if __name__ == '__main__':
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(ExtractTests)
    result = unittest.TextTestRunner(stream=sys.stdout, verbosity=2).run(suite)
    passed = result.testsRun - len(result.failures) - len(result.errors) - len(result.skipped)
    print(f'{passed}/{result.testsRun} passed')
    sys.exit(0 if result.wasSuccessful() else 1)
