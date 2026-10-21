#!/usr/bin/env python3
"""Offline self-tests: python test_page_archive.py (no browser installation needed).

Only Playwright's boundary is simulated. Parsing, capture orchestration, asset
collection, rewriting, writers, main, and the shell launcher are real code.
"""
from __future__ import annotations

import asyncio
import base64
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import hashlib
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
ROOT = Path(__file__).resolve().parents[2]
SOURCE = Path(__file__).resolve().with_name('main.py')
URL = 'https://site.invalid/page'
FINAL = 'https://site.invalid/final'
IMAGE = 'https://site.invalid/img.png'
CSS = 'https://site.invalid/style.css'


class FixedDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2020, 1, 2, 3, 4, 5, tzinfo=timezone.utc)


class Response:
    def __init__(self, url, body=b'png', status=200, ctype='image/png'):
        self.url, self.payload, self.code, self.ctype = url, body, status, ctype
        self.reads = 0

    @property
    def status(self):
        if self.code is None:
            raise RuntimeError('status unavailable')
        return self.code

    @property
    def headers(self):
        if self.ctype is None:
            raise RuntimeError('headers unavailable')
        return {'content-type': self.ctype}

    async def body(self):
        self.reads += 1
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload


class BrowserBoundary:
    """Small in-memory Playwright API: records calls and emits canned responses."""
    def __init__(self, module, responses=(), error=None, idle_timeout=False,
                 scroll_timeout=False, hide_error=False):
        self.module, self.responses, self.error = module, responses, error
        self.idle_timeout, self.scroll_timeout = idle_timeout, scroll_timeout
        self.hide_error = hide_error
        self.calls = []
        self.chromium = self
        self.url = FINAL

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        self.calls.append(('exit',))

    async def launch(self, **kwargs):
        self.calls.append(('launch', kwargs))
        return self

    async def new_context(self, **kwargs):
        self.calls.append(('context', kwargs))
        return self

    async def new_page(self):
        self.calls.append(('page',))
        return self

    def set_default_timeout(self, value):
        self.calls.append(('timeout', value))

    def on(self, event, callback):
        self.calls.append(('on', event))
        self.callback = callback

    async def goto(self, url, **kwargs):
        self.calls.append(('goto', url, kwargs))
        if self.error:
            raise self.error
        for response in self.responses:
            self.callback(response)

    async def wait_for_load_state(self, state, **kwargs):
        self.calls.append(('load', state, kwargs))
        if self.idle_timeout:
            raise self.module.PlaywrightTimeoutError('busy')

    async def evaluate(self, script):
        self.calls.append(('evaluate', script))
        if self.scroll_timeout and script == self.module._AUTO_SCROLL_JS:
            raise self.module.PlaywrightTimeoutError('slow scroll')

    async def eval_on_selector_all(self, selector, script):
        self.calls.append(('hide', selector, script))
        if self.hide_error:
            raise RuntimeError('bad selector')

    async def wait_for_timeout(self, value):
        self.calls.append(('settle', value))

    async def title(self):
        return 'Café'

    async def content(self):
        return f'<link href="{CSS}"><img src="{IMAGE}">'

    async def close(self):
        self.calls.append(('close',))


class PageArchiveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        env = {'ST_ROOT': str(self.base), 'ST_VAR': str(self.base / 'var'),
               'ST_RUN_ID': 'test-run', 'ST_LOG_LEVEL': 'error'}
        self.env_patch = patch.dict(os.environ, env)
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        try:
            import playwright.async_api  # noqa: F401
            modules = {}
        except ImportError:
            api = types.ModuleType('playwright.async_api')
            api.async_playwright = None
            api.Page = object
            api.TimeoutError = type('BrowserTimeout', (Exception,), {})
            modules = {'playwright': types.ModuleType('playwright'),
                       'playwright.async_api': api}
        self.modules_patch = patch.dict(sys.modules, modules)
        self.modules_patch.start()
        self.addCleanup(self.modules_patch.stop)
        spec = importlib.util.spec_from_file_location('page_archive_under_test', SOURCE)
        self.m = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {spec.name: self.m}):
            spec.loader.exec_module(self.m)
        self.clock = patch.object(self.m, 'datetime', FixedDatetime)
        self.clock.start()
        self.addCleanup(self.clock.stop)
        # Any accidental real network access fails immediately.
        self.network = patch('socket.socket.connect', side_effect=AssertionError('network forbidden'))
        self.network.start()
        self.addCleanup(self.network.stop)

    def cfg(self, **kwargs):
        return self.m.ArchiveConfig(URL, self.base / 'out', **kwargs)

    def test_options_defaults_and_output_paths(self):
        parser = self.m._build_parser()
        cfg = self.m._config_from_args(parser.parse_args([URL]))
        self.assertEqual(vars(parser.parse_args([URL])), {
            'url': URL, 'output': None, 'single_file': False, 'width': 1280,
            'wait_until': 'networkidle', 'idle_timeout': 12000, 'timeout': 60000,
            'extra_wait': 600, 'no_scroll': False, 'hide': [], 'dark': False,
            'user_agent': None, 'max_asset_mb': 0, 'headed': False})
        default = self.base / 'var/out/page-archive/test-run'
        self.assertEqual(cfg.out_path, default)
        self.assertEqual(cfg.hide_selectors, ())
        self.assertEqual(cfg.color_scheme, 'light')
        self.assertTrue(cfg.auto_scroll)
        for flags, expected in [(['--single-file'], default / 'page.html'),
                                (['-o', str(self.base)], self.base),
                                (['--single-file', '-o', str(self.base)], self.base / 'page.html'),
                                (['--single-file', '-o', str(self.base / 'X.HTM')], self.base / 'X.HTM')]:
            self.assertEqual(self.m._config_from_args(parser.parse_args([URL, *flags])).out_path, expected)
        cfg = self.m._config_from_args(parser.parse_args([
            URL, '--width', '700', '--wait-until', 'commit', '--idle-timeout', '11',
            '--timeout', '22', '--extra-wait', '0', '--no-scroll', '--hide', '.a',
            '--hide', '#b', '--dark', '--user-agent', 'test-UA', '--max-asset-mb', '0.5', '--headed']))
        self.assertEqual((cfg.width, cfg.wait_until, cfg.idle_timeout_ms, cfg.timeout_ms,
                          cfg.extra_wait_ms, cfg.auto_scroll, cfg.hide_selectors,
                          cfg.color_scheme, cfg.user_agent, cfg.max_asset_bytes, cfg.headed),
                         (700, 'commit', 11, 22, 0, False, ('.a', '#b'), 'dark', 'test-UA', 524288, True))

    def test_usage_errors_and_python_help(self):
        for argv, message in [([], 'the following arguments are required: url'),
                              ([URL, '--width', 'bad'], "argument --width: invalid int value: 'bad'"),
                              ([URL, '--max-asset-mb', 'bad'], "argument --max-asset-mb: invalid float value: 'bad'"),
                              ([URL, '--wait-until', 'bad'], "argument --wait-until: invalid choice: 'bad' (choose from 'load', 'domcontentloaded', 'networkidle', 'commit')"),
                              ([URL, '--unknown'], 'unrecognized arguments: --unknown')]:
            with self.subTest(argv=argv), redirect_stderr(io.StringIO()) as err:
                with self.assertRaises(SystemExit) as caught:
                    self.m.main(argv)
                self.assertEqual(caught.exception.code, 2)
                # Python versions differ in whether argparse quotes each choice.
                alternatives = (message, message.replace("'load', 'domcontentloaded', 'networkidle', 'commit'",
                                                         'load, domcontentloaded, networkidle, commit'))
                self.assertTrue(any(err.getvalue().endswith(f'page-archive: error: {text}\n')
                                    for text in alternatives), err.getvalue())
        with redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit) as caught:
            self.m.main(['--help'])
        self.assertEqual(caught.exception.code, 0)
        self.assertIn('Save a URL\'s rendered DOM', out.getvalue())

    def test_asset_names_data_uris_and_rewriting(self):
        m = self.m
        name = 'img.' + hashlib.sha1(IMAGE.encode()).hexdigest()[:10] + '.png'
        self.assertEqual(m._local_name(IMAGE, 'image/png'), name)
        url = 'https://site.invalid/a%20b'
        self.assertEqual(m._local_name(url, 'image/png'), 'a_b.' + hashlib.sha1(url.encode()).hexdigest()[:10] + '.png')
        self.assertTrue(m._local_name('https://site.invalid/', '').startswith('asset.'))
        self.assertEqual(m._data_uri('', b'\x00\xff'), 'data:application/octet-stream;base64,AP8=')
        self.assertEqual(m._data_uri('text/plain; charset=utf-8', b'hi'), 'data:text/plain;base64,aGk=')
        self.assertTrue(m._is_css('https://s/A.CSS?q=1', ''))
        self.assertTrue(m._is_css(IMAGE, 'TEXT/CSS'))
        self.assertFalse(m._is_css(IMAGE, 'image/png'))
        ref = {IMAGE: 'pic', CSS: 'sheet'}.get
        css = '@import "style.css"; @import "data:x"; @import "missing"; a{a:url( img.png );b:url(data:x);c:url();d:url(missing)}'
        self.assertEqual(m._rewrite_css(css, CSS, ref), '@import "sheet"; @import "data:x"; @import "missing"; a{a:url(pic);b:url(data:x);c:url();d:url(missing)}')
        html = f'{IMAGE}?long {IMAGE} url(img.png) url(assets/a) url(data:x) url() url(missing)'
        self.assertEqual(m._rewrite_html(html, URL, [IMAGE, IMAGE + '?long'],
                                        {IMAGE: 'short', IMAGE + '?long': 'long'}.get),
                         'long short url(short) url(assets/a) url(data:x) url() url(missing)')
        self.assertEqual(m._rewrite_html(IMAGE, URL, [IMAGE], lambda _: None), IMAGE)

    def test_malformed_reference_does_not_abandon_rewriting(self):
        # urljoin raises ValueError for an unparsable URL such as "http://[bad";
        # only that reference stays as it was, the rest is still localised.
        m, ref = self.m, {IMAGE: 'pic', CSS: 'sheet'}.get
        css = '@import "http://[bad"; @import "style.css"; a{a:url(http://[bad/x.png);b:url(img.png)}'
        self.assertEqual(m._rewrite_css(css, CSS, ref),
                         '@import "http://[bad"; @import "sheet"; a{a:url(http://[bad/x.png);b:url(pic)}')
        html = 'url(http://[bad/x.png) url(img.png)'
        self.assertEqual(m._rewrite_html(html, URL, [], {IMAGE: 'pic'}.get),
                         'url(http://[bad/x.png) url(pic)')

    def test_collect_filters_duplicates_errors_and_limit(self):
        responses = [Response(URL), Response(FINAL), Response('data:abc'),
                     *[Response(f'https://s/{status}', status=status) for status in (400, 500, 204, 205, 304)],
                     Response('https://s/unreadable', RuntimeError('opaque')),
                     Response('https://s/empty', b''), Response('https://s/large', b'1234'),
                     Response(IMAGE, b'123'), Response(IMAGE, b'duplicate'),
                     Response('https://s/no-status', status=None),
                     Response('https://s/no-headers', ctype=None)]
        assets = asyncio.run(self.m._collect_assets(responses, FINAL, self.cfg(max_asset_bytes=3)))
        self.assertEqual(assets, {IMAGE: (b'123', 'image/png'),
                                 'https://s/no-status': (b'png', 'image/png'),
                                 'https://s/no-headers': (b'png', '')})
        self.assertEqual(responses[0].reads, 0)
        self.assertEqual(responses[-3].reads, 0)
        self.assertEqual(asyncio.run(self.m._collect_assets([Response(IMAGE, b'1234')], FINAL, self.cfg())),
                         {IMAGE: (b'1234', 'image/png')})

    def test_directory_writer_files_and_manifest(self):
        m = self.m
        assets = {IMAGE: (b'png', 'image/png'), CSS: (b'a{background:url(img.png)}', 'text/css')}
        path = m._write_directory(self.cfg(), f'<img src="{IMAGE}"><link href="{CSS}">', FINAL, 'Café', assets)
        image_name, css_name = m._local_name(IMAGE, 'image/png'), m._local_name(CSS, 'text/css')
        rewritten = f'a{{background:url({image_name})}}'.encode()
        self.assertEqual(path, self.base / 'out/index.html')
        self.assertEqual(path.read_text(), f'<img src="assets/{image_name}"><link href="assets/{css_name}">')
        self.assertEqual((path.parent / 'assets' / image_name).read_bytes(), b'png')
        self.assertEqual((path.parent / 'assets' / css_name).read_bytes(), rewritten)
        expected_assets = [{'url': IMAGE, 'local': f'assets/{image_name}', 'type': 'image/png', 'bytes': 3},
                           {'url': CSS, 'local': f'assets/{css_name}', 'type': 'text/css', 'bytes': len(rewritten)}]
        self.assert_manifest(path, expected_assets, 'directory')
        self.assertEqual(sorted(p.relative_to(path.parent).as_posix() for p in path.parent.rglob('*')),
                         sorted(['index.html', 'manifest.json', 'assets', 'assets/' + image_name, 'assets/' + css_name]))

    def assert_manifest(self, path, assets, mode):
        self.assertEqual(json.loads((path.parent / 'manifest.json').read_text()), {
            'url': URL, 'final_url': FINAL, 'title': 'Café', 'run_id': 'test-run',
            'captured_utc': '2020-01-02T03:04:05Z', 'mode': mode,
            'asset_count': len(assets), 'asset_bytes': sum(a['bytes'] for a in assets), 'assets': assets})

    def test_single_writer_inlines_css_and_image(self):
        path = self.base / 'nested/page.html'
        cfg = self.m.ArchiveConfig(URL, path, single_file=True)
        image_uri = 'data:image/png;base64,cG5n'
        rewritten = f'a{{background:url({image_uri})}}'.encode()
        css_uri = 'data:text/css;base64,' + base64.b64encode(rewritten).decode()
        # CSS is deliberately first in input; image must still be available to it.
        result = self.m._write_single_file(cfg, f'{CSS} {IMAGE}', FINAL, 'Café',
                                          {CSS: (b'a{background:url(img.png)}', 'text/css'), IMAGE: (b'png', 'image/png')})
        self.assertEqual(result, path)
        self.assertEqual(path.read_text(), f'{css_uri} {image_uri}')
        self.assertEqual(sorted(p.name for p in path.parent.iterdir()), ['manifest.json', 'page.html'])
        self.assert_manifest(path, [{'url': IMAGE, 'type': 'image/png', 'bytes': 3, 'inlined': True},
                                    {'url': CSS, 'type': 'text/css', 'bytes': len(rewritten), 'inlined': True}], 'single-file')

    def test_archive_main_success_exact_browser_calls(self):
        browser = BrowserBoundary(self.m, [Response(IMAGE)])
        with patch.object(self.m, 'async_playwright', return_value=browser), redirect_stdout(io.StringIO()) as out:
            rc = self.m.main([URL, '-o', str(self.base / 'capture'), '--hide', '.banner'])
        self.assertEqual(rc, 0)
        self.assertEqual(out.getvalue(), str(self.base / 'capture/index.html') + '\n')
        self.assertTrue((self.base / 'capture/manifest.json').exists())
        self.assertEqual(browser.calls, [
            ('launch', {'headless': True, 'args': ['--hide-scrollbars']}),
            ('context', {'viewport': {'width': 1280, 'height': 900}, 'color_scheme': 'light', 'user_agent': None}),
            ('page',), ('timeout', 60000), ('on', 'response'),
            ('goto', URL, {'wait_until': 'domcontentloaded', 'timeout': 60000}),
            ('load', 'networkidle', {'timeout': 12000}),
            ('evaluate', self.m._AUTO_SCROLL_JS),
            ('hide', '.banner', "els => els.forEach(e => e.style.setProperty('display','none','important'))"),
            ('settle', 600), ('evaluate', self.m._ABSOLUTIZE_JS), ('close',), ('exit',)])

    def test_archive_wait_modes_and_preparation_fallbacks(self):
        for state in ('load', 'domcontentloaded', 'commit'):
            with self.subTest(state=state):
                browser = BrowserBoundary(self.m, idle_timeout=True, scroll_timeout=True, hide_error=True)
                cfg = self.cfg(single_file=True, wait_until=state, hide_selectors=('[bad',),
                               width=700, color_scheme='dark', user_agent='UA', headed=True,
                               timeout_ms=20, idle_timeout_ms=10)
                cfg.out_path = self.base / state / 'page.html'
                with patch.object(self.m, 'async_playwright', return_value=browser), \
                        self.assertLogs('page-archive', level='WARNING') as logs:
                    path = asyncio.run(self.m.archive(cfg))
                self.assertEqual(logs.output, (
                    ["WARNING:page-archive:'load' not reached after 10ms; proceeding"] if state == 'load' else []
                ) + ["WARNING:page-archive:--hide '[bad' not applied: bad selector"])
                self.assertTrue(path.exists())
                self.assertIn(('launch', {'headless': False, 'args': ['--hide-scrollbars']}), browser.calls)
                self.assertIn(('context', {'viewport': {'width': 700, 'height': 900}, 'color_scheme': 'dark', 'user_agent': 'UA'}), browser.calls)
                self.assertIn(('goto', URL, {'wait_until': 'domcontentloaded' if state == 'load' else state, 'timeout': 20}), browser.calls)
                self.assertEqual([c for c in browser.calls if c[0] == 'load'], [('load', 'load', {'timeout': 10})] if state == 'load' else [])
        browser = BrowserBoundary(self.m)
        asyncio.run(self.m._prepare_page(browser, self.cfg(auto_scroll=False, extra_wait_ms=0)))
        self.assertEqual(browser.calls, [])

    def test_main_failure_and_interrupt_close_browser(self):
        for error, code, message in [(RuntimeError('navigation failed'), 1, 'ERROR:page-archive:failed: RuntimeError: navigation failed'),
                                     (KeyboardInterrupt(), 130, 'WARNING:page-archive:aborted')]:
            browser = BrowserBoundary(self.m, error=error)
            with patch.object(self.m, 'async_playwright', return_value=browser), redirect_stdout(io.StringIO()) as out:
                with self.assertLogs('page-archive', level='WARNING') as logs:
                    self.assertEqual(self.m.main([URL, '-o', str(self.base / 'failed')]), code)
            self.assertEqual(logs.output, [message])
            self.assertEqual(out.getvalue(), '')
            self.assertEqual(browser.calls[-2:], [('close',), ('exit',)])
            self.assertFalse((self.base / 'failed').exists())

    def test_launcher_help_and_missing_dependency_error(self):
        fakebin = self.base / 'bin'
        fakebin.mkdir()
        record = self.base / 'argv.json'
        # Shadow the launcher's external Python executable; record its exact argv,
        # then run real source with site-packages disabled to test missing imports.
        shim = fakebin / 'python3'
        shim.write_text('#!' + sys.executable + '\nimport json,os,sys\n'
                        'from pathlib import Path\n'
                        'Path(os.environ["ARGV_RECORD"]).write_text(json.dumps(sys.argv[1:]))\n'
                        'os.execv(sys.executable, [sys.executable,"-S",*sys.argv[1:]])\n')
        shim.chmod(0o755)
        env = {'PATH': str(fakebin) + ':/usr/bin:/bin', 'ST_VAR': str(self.base / 'var'),
               'ST_ROOT': str(self.base), 'ST_RUN_ID': 'test-run', 'NO_COLOR': '1',
               'PYTHONDONTWRITEBYTECODE': '1', 'ARGV_RECORD': str(record), 'HOME': str(self.base)}
        launcher = ROOT / 'bin/page-archive'
        for flag in ('--help', '-h'):
            proc = subprocess.run([str(launcher), flag], env=env, cwd=self.base,
                                  capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0)
            # Expected text comes from the actual embedded manpage, no tool substitute.
            lines = SOURCE.read_text().split('# MANPAGE >>>\n', 1)[1].split('# MANPAGE <<<', 1)[0].splitlines()
            self.assertEqual(proc.stdout, ''.join(line.removeprefix('# ') + '\n' for line in lines))
            self.assertEqual(proc.stderr, '')
            self.assertFalse(record.exists())
        proc = subprocess.run([str(launcher), URL, '--no-scroll'], env=env, cwd=self.base,
                              capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(proc.stdout, '')
        self.assertEqual(proc.stderr, 'Playwright is not installed.\n  pip install -r requirements.txt\n  playwright install chromium\n')
        self.assertEqual(json.loads(record.read_text()), [str(SOURCE), URL, '--no-scroll'])


if __name__ == '__main__':
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(PageArchiveTests)
    result = unittest.TextTestRunner(stream=sys.stdout, verbosity=2).run(suite)
    passed = result.testsRun - len(result.failures) - len(result.errors) - len(result.skipped)
    print(f'{passed}/{result.testsRun} passed', flush=True)
    raise SystemExit(0 if result.wasSuccessful() else 1)
