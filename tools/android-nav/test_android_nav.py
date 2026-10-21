#!/usr/bin/env python3
"""Offline self-tests; run from this folder with ../../.venv/bin/python.

Only external boundaries are faked: adb/aapt executables and the clock. Each
case imports the real source afresh and confines its files to a temporary root.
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
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from unittest.mock import patch

SOURCE = Path(__file__).resolve().with_name("main.py")
ROOT = SOURCE.parents[2]

# A strict executable transport: every permitted argv has a canned response.
# Lists of responses model device changes without replacing explorer code.
FAKE = r'''import json, os, sys
from pathlib import Path
root = Path(os.environ['FAKE_ROOT'])
name = Path(sys.argv[0]).name
args = sys.argv[1:]
with (root / 'calls.jsonl').open('a') as f:
    f.write(json.dumps([name, *args]) + '\n')
key = json.dumps([name, *args])
rules = json.loads((root / 'rules.json').read_text())
counts_path = root / 'counts.json'
counts = json.loads(counts_path.read_text()) if counts_path.exists() else {}
i = counts.get(key, 0)
counts[key] = i + 1
counts_path.write_text(json.dumps(counts))
if key not in rules:
    print('unexpected command: ' + key, file=sys.stderr)
    sys.exit(97)
responses = rules[key]
r = responses[min(i, len(responses) - 1)]
if 'hex' in r:
    sys.stdout.buffer.write(bytes.fromhex(r['hex']))
else:
    sys.stdout.write(r.get('out', ''))
sys.stderr.write(r.get('err', ''))
sys.exit(r.get('rc', 0))
'''


def hierarchy(*nodes):
    return '<hierarchy>' + ''.join(nodes) + '</hierarchy>'


def node(**attrs):
    # Fixtures contain known XML-safe strings; escaping tests use parse input
    # with entities or dataclass replacement below.
    base = {'class': 'android.widget.Button', 'package': 'com.demo',
            'resource-id': 'com.demo:id/go', 'text': 'Go',
            'clickable': 'true', 'bounds': '[0,0][100,200]'}
    base.update(attrs)
    return '<node ' + ' '.join(f'{k}="{v}"' for k, v in base.items()) + '/>'


class AndroidNavTests(unittest.TestCase):
    def test_usage_status_before_side_effects(self):
        source = Path(__file__).resolve().with_name("main.py")
        with tempfile.TemporaryDirectory() as scratch:
            env = {**os.environ, "ST_VAR": scratch, "ST_RUN_ID": "usage-test"}
            cases = [[] + ["--unknown-option"], []]
            for argv in cases:
                with self.subTest(argv=argv):
                    result = subprocess.run([sys.executable, "-S", str(source), *argv],
                                            input="", text=True, capture_output=True, env=env)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertEqual(result.stdout, "")
                    self.assertIn("error:", result.stderr)
                    self.assertEqual(list(Path(scratch).iterdir()), [])
                    self.assertEqual(self.calls(), [])

    def test_exit_status_documents_usage_error(self):
        source = Path(__file__).resolve().with_name("main.py").read_text()
        block = source.split("# EXIT STATUS\n", 1)[1].split("# MANPAGE <<<", 1)[0]
        self.assertTrue("2  usage error (bad option, missing argument, invalid value)" in block,
                        "EXIT STATUS must document usage errors as 2")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='android-nav-test-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        self.rules = {}
        self.env = patch.dict(os.environ, {
            'ST_ROOT': str(self.root), 'ST_VAR': str(self.root / 'var'),
            'ST_RUN_ID': 'test-run', 'ST_LOG_LEVEL': 'error',
            'ST_LOG_FILE': '', 'ADB': 'adb', 'FAKE_ROOT': str(self.root),
            'PATH': str(self.bin), 'PYTHONDONTWRITEBYTECODE': '1',
            'NO_COLOR': '1',
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        for name in ('adb', 'aapt', 'aapt2'):
            f = self.bin / name
            f.write_text('#!' + sys.executable + '\n' + FAKE)
            f.chmod(0o755)
        (self.bin / 'python3').symlink_to(sys.executable)
        # Only the shell manual renderer needs these system programs.
        for name in ('dirname', 'awk', 'grep', 'sh'):
            (self.bin / name).symlink_to('/usr/bin/' + name)
        self.rule('aapt', 'dump', 'badging', str(self.root / 'app.apk'), out='')
        self.rule('aapt2', 'dump', 'badging', str(self.root / 'app.apk'), out='')
        self.old_bytecode = sys.dont_write_bytecode
        sys.dont_write_bytecode = True
        self.addCleanup(setattr, sys, 'dont_write_bytecode', self.old_bytecode)
        spec = importlib.util.spec_from_file_location('android_nav_under_test', SOURCE)
        self.m = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {spec.name: self.m}):
            spec.loader.exec_module(self.m)
        # Zero-time virtual clock: no actual sleeping or elapsed-time assertions.
        for attr, value in (('sleep', None), ('monotonic', 100.0)):
            p = patch.object(self.m.time, attr, return_value=value)
            p.start()
            self.addCleanup(p.stop)
        clock = patch.object(self.m, 'datetime', wraps=datetime)
        clock.start().now.return_value = datetime(2026, 1, 2, tzinfo=timezone.utc)
        self.addCleanup(clock.stop)
        self.adb = self.m.Adb('dev')
        self.rule('adb', 'devices', out='List of devices attached\ndev\tdevice\n')

    def rule(self, *argv, out='', rc=0, err='', responses=None):
        self.rules[json.dumps(list(argv))] = responses or [dict(out=out, rc=rc, err=err)]
        (self.root / 'rules.json').write_text(json.dumps(self.rules))

    def device(self, *args, **kwargs):
        self.rule('adb', '-s', 'dev', *args, **kwargs)

    def calls(self):
        p = self.root / 'calls.jsonl'
        return [json.loads(s) for s in p.read_text().splitlines()] if p.exists() else []

    def clear_calls(self):
        (self.root / 'calls.jsonl').unlink(missing_ok=True)

    def assert_commands(self, *args):
        self.assertEqual(self.calls(), [['adb', '-s', 'dev', *a] for a in args])

    def capture_rules(self, xml=None, focus=None):
        self.xml = xml or hierarchy(node())
        self.device('shell', 'uiautomator', 'dump', '/sdcard/window_dump.xml')
        self.device('exec-out', 'cat', '/sdcard/window_dump.xml', out=self.xml)
        self.device('shell', 'dumpsys', 'window', 'windows',
                    out=focus if focus is not None else 'mCurrentFocus=Window{ab u0 com.demo/.Main}')
        self.device('exec-out', 'screencap', '-p', responses=[{'hex': '89504e470d0a1a0a00ff'}])

    def launch_rules(self):
        for args in [('shell', 'am', 'force-stop', 'com.demo'),
                     ('shell', 'am', 'start', '-W', '-n', 'com.demo/.Main'),
                     ('shell', 'input', 'keyevent', 'KEYCODE_BACK')]:
            self.device(*args)

    def main_rules(self):
        for prop, value in [('ro.product.model', 'Pixel'),
                            ('ro.product.manufacturer', 'Google'),
                            ('ro.build.version.release', '14'),
                            ('ro.build.version.sdk', '34')]:
            self.device('shell', 'getprop', prop, out=value + '\n')
        for ev in ('KEYCODE_WAKEUP', 'KEYCODE_MENU'):
            self.device('shell', 'input', 'keyevent', ev)
        self.device('shell', 'wm', 'dismiss-keyguard')
        self.device('shell', 'pm', 'list', 'packages', 'com.demo', out='package:com.demo\n')
        self.device('shell', 'cmd', 'package', 'resolve-activity', '--brief', 'com.demo',
                    out='priority=0\ncom.demo/.Main\n')
        self.launch_rules()
        self.capture_rules()

    def explorer(self, **opts):
        return self.m.Explorer(self.adb, self.m.ExploreConfig(
            package='com.demo', settle_ms=0, **opts), self.root / 'out', 'com.demo/.Main')

    def test_bounds_and_xml_validation(self):
        m = self.m
        b = m.Bounds.parse(' [-2,0][10,20] ')
        self.assertEqual((b.center, b.area, str(b)), ((4, 10), 240, '[-2,0][10,20]'))
        for raw in ('', 'bad', '[0,0][1,2]junk'):
            self.assertIsNone(m.Bounds.parse(raw))
        self.assertEqual(m.Bounds(5, 5, 0, 0).area, 0)
        self.assertEqual(m.parse_hierarchy(b' '), [])
        with self.assertRaisesRegex(m.AdbError, '^could not parse UI hierarchy:'):
            m.parse_hierarchy('<hierarchy>')
        n = m.parse_hierarchy(hierarchy(node(text='A &amp; B'), '<node/>').encode())
        self.assertEqual((n[0].text, n[0].short_class, n[0].short_id), ('A & B', 'Button', 'go'))
        self.assertTrue(n[0].enabled)
        self.assertFalse(n[1].is_interactive)
        self.assertIsNone(n[1].bounds)
        self.assertEqual(n[1].label(), '?')
        for changes, label in [({'text': 'x' * 70}, 'x' * 60),
                               ({'text': '', 'content_desc': 'Desc'}, 'Desc'),
                               ({'text': ''}, 'go'),
                               ({'text': '', 'resource_id': ''}, 'Button')]:
            self.assertEqual(replace(n[0], **changes).label(), label)

    def test_signature_and_action_enumeration(self):
        m = self.m
        n = m.parse_hierarchy(hierarchy(node(**{'long-clickable': 'true', 'scrollable': 'true'})))[0]
        edit = replace(n, cls='android.widget.EditText', resource_id='edit', text='')
        disabled = replace(n, enabled=False)
        invalid = replace(n, bounds=None)
        zero = replace(n, bounds=m.Bounds(0, 0, 0, 0))
        acts = m.enumerate_actions([n, edit, disabled, invalid, zero],
                                  long_press=True, scroll=True, input_text='hello')
        self.assertEqual([a.kind for a in acts],
                         ['input', 'tap', 'tap', 'long_tap', 'long_tap', 'scroll', 'scroll'])
        self.assertEqual(acts[1].key, 'tap|com.demo:id/go|Button||Go|[0,0][100,200]')
        self.assertEqual([a.label() for a in [acts[0], acts[1], acts[3], acts[5]]],
                         ['type: edit', 'tap: Go', 'long-press: Go', 'scroll: Go'])
        self.assertEqual([a.kind for a in m.enumerate_actions([n], long_press=False,
                                                             scroll=False, input_text=None)], ['tap'])
        self.assertTrue(replace(n, cls='AutoCompleteTextView').is_editable)
        sig = m.state_signature('Main', [n, edit], False)
        self.assertEqual(len(sig), 10)
        self.assertEqual(sig, m.state_signature('Main', [edit, replace(n, text='new')], False))
        self.assertNotEqual(sig, m.state_signature('Other', [n, edit], False))
        self.assertNotEqual(m.state_signature('Main', [n], True),
                            m.state_signature('Main', [replace(n, content_desc='new')], True))
        self.assertNotEqual(m.state_signature('Main', [n], True),
                            m.state_signature('Main', [replace(n, text='new')], True))
        self.assertNotEqual(sig, m.state_signature('Main', [edit], False))

    def test_adb_transport_and_errors(self):
        self.device('shell', 'echo', 'a b', out='a b\n')
        self.assertEqual(self.adb.shell('echo', 'a b'), 'a b\n')
        self.device('exec-out', 'bytes', responses=[{'hex': '00ff0a'}])
        self.assertEqual(self.adb.exec_out('bytes'), b'\x00\xff\n')
        self.device('fail', rc=7, err='denied\n')
        with self.assertRaisesRegex(self.m.AdbError, r'^adb fail failed \(7\): denied$'):
            self.adb.run('fail')
        self.assertEqual(self.adb.run('fail', check=False).returncode, 7)
        self.device('exec-out', 'bad', rc=8, err='bad bytes\n')
        with self.assertRaisesRegex(self.m.AdbError, r'^adb exec-out bad failed \(8\): bad bytes$'):
            self.adb.exec_out('bad')
        self.assert_commands(('shell', 'echo', 'a b'), ('exec-out', 'bytes'), ('fail',),
                             ('fail',), ('exec-out', 'bad'))
        self.assertEqual(self.m.Adb()._base(), ['adb'])

    def test_device_selection(self):
        m = self.m
        self.assertEqual(m.select_device(None).serial, 'dev')
        self.assertEqual(m.select_device('dev').serial, 'dev')
        self.rule('adb', 'devices', out='List of devices attached\n\nnoise\na\tdevice\nb\tdevice\n')
        self.assertEqual(m.list_devices(), [('a', 'device'), ('b', 'device')])
        with self.assertRaisesRegex(m.AdbError,
                                    '^multiple devices attached \\(a, b\\); pick one with --serial SERIAL\\.$'):
            m.select_device(None)
        with self.assertRaises(m.AdbError) as cm:
            m.select_device('absent')
        self.assertEqual(str(cm.exception), "requested --serial absent is not an authorized device. adb devices: [('a', 'device'), ('b', 'device')]")
        self.rule('adb', 'devices', out='List of devices attached\ndev\tunauthorized\n')
        with self.assertRaises(m.AdbError) as cm:
            m.select_device(None)
        self.assertEqual(str(cm.exception), "no authorized device/emulator found. Start an emulator or plug in a device with USB debugging enabled, then check `adb devices`. One device is 'unauthorized' — accept the USB-debugging prompt on the device screen.")
        (self.bin / 'adb').unlink()
        self.assertEqual(m.list_devices(), [])
        with self.assertRaises(m.AdbError) as cm:
            m.select_device(None)
        self.assertEqual(str(cm.exception), "'adb' not found on PATH. Install the Android platform-tools (adb) and connect a device or start an emulator. See https://developer.android.com/tools/releases/platform-tools")

    def test_apk_probe_install_and_skip(self):
        m = self.m
        apk = self.root / 'app.apk'
        apk.write_bytes(b'fake apk')
        self.rule('aapt', 'dump', 'badging', str(apk), out="package: name='com.demo' versionCode='1'\n")
        self.device('shell', 'pm', 'list', 'packages', 'com.demo', out='package:com.demo\n')
        self.assertEqual(m.install_apk(self.adb, apk, False), ('com.demo', False))
        self.assertEqual(self.calls(), [['aapt', 'dump', 'badging', str(apk)],
                                       ['adb', '-s', 'dev', 'shell', 'pm', 'list', 'packages', 'com.demo']])
        self.clear_calls()
        self.device('install', '-r', '-g', str(apk))
        self.assertEqual(m.install_apk(self.adb, apk, True), ('com.demo', True))
        self.assertEqual(self.calls()[-1], ['adb', '-s', 'dev', 'install', '-r', '-g', str(apk)])
        self.rule('aapt', 'dump', 'badging', str(apk), out='badging unavailable', rc=1)
        self.rule('aapt2', 'dump', 'badging', str(apk), out="package: name='fallback'\n")
        self.assertEqual(m.apk_package_name(apk), 'fallback')
        (self.bin / 'aapt').unlink()
        (self.bin / 'aapt2').unlink()
        self.device('shell', 'pm', 'list', 'packages', responses=[
            {'out': 'package:old\nignore\n'}, {'out': 'package:old\npackage:com.demo\n'}])
        self.assertEqual(m.install_apk(self.adb, apk, True), ('com.demo', True))
        self.assertEqual(self.calls()[-3:], [
            ['adb', '-s', 'dev', 'shell', 'pm', 'list', 'packages'],
            ['adb', '-s', 'dev', 'install', '-r', '-g', str(apk)],
            ['adb', '-s', 'dev', 'shell', 'pm', 'list', 'packages']])

    def test_apk_validation_and_install_failures(self):
        m = self.m
        apk = self.root / 'app.apk'
        with self.assertRaises(m.AdbError) as cm:
            m.install_apk(self.adb, apk, True)
        self.assertEqual(str(cm.exception), f'APK not found: {apk}')
        self.assertEqual(self.calls(), [])
        apk.write_bytes(b'apk')
        self.device('shell', 'pm', 'list', 'packages', out='package:old\n')
        self.device('install', '-r', '-g', str(apk))
        with self.assertRaises(m.AdbError) as cm:
            m.install_apk(self.adb, apk, True)
        self.assertEqual(str(cm.exception), 'could not determine the package name from the APK. Install build-tools (aapt) or pass --package NAME explicitly.')
        self.device('install', '-r', '-g', str(apk), rc=1, out='INSTALL_FAILED')
        with self.assertRaisesRegex(m.AdbError, 'INSTALL_FAILED$'):
            m.install_apk(self.adb, apk, True)
        self.device('shell', 'pm', 'list', 'packages', 'com.demo', out='package:com.demo.other\n')
        self.assertFalse(m.package_installed(self.adb, 'com.demo'))

    def test_device_facts_launch_and_focus_fallbacks(self):
        m = self.m
        self.main_rules()
        self.assertEqual(m.device_info(self.adb), dict(serial='dev', model='Pixel',
                         manufacturer='Google', android_version='14', sdk='34'))
        self.device('shell', 'getprop', 'ro.build.version.sdk', rc=1)
        self.assertEqual(m.device_info(self.adb)['sdk'], '')
        self.assertEqual(m.resolve_launch_activity(self.adb, 'com.demo'), 'com.demo/.Main')
        self.clear_calls()
        m.wake_device(self.adb)
        m.launch_app(self.adb, 'com.demo', 'com.demo/.Main', True)
        self.device('shell', 'monkey', '-p', 'com.demo', '-c', 'android.intent.category.LAUNCHER', '1')
        m.launch_app(self.adb, 'com.demo', None, False)
        self.assert_commands(('shell', 'input', 'keyevent', 'KEYCODE_WAKEUP'),
                             ('shell', 'input', 'keyevent', 'KEYCODE_MENU'),
                             ('shell', 'wm', 'dismiss-keyguard'),
                             ('shell', 'am', 'force-stop', 'com.demo'),
                             ('shell', 'am', 'start', '-W', '-n', 'com.demo/.Main'),
                             ('shell', 'monkey', '-p', 'com.demo', '-c', 'android.intent.category.LAUNCHER', '1'))
        self.assertEqual(m.current_focus(self.adb), ('com.demo', 'com.demo.Main'))
        self.device('shell', 'dumpsys', 'window', 'windows', out='mFocusedApp=xx com.demo/.Other')
        self.assertEqual(m.current_focus(self.adb), ('com.demo', 'com.demo.Other'))
        self.device('shell', 'dumpsys', 'window', 'windows', out='no focus')
        self.device('shell', 'dumpsys', 'activity', 'activities', out='mResumedActivity: xx com.demo/com.demo.Full')
        self.assertEqual(m.current_focus(self.adb), ('com.demo', 'com.demo.Full'))
        self.device('shell', 'dumpsys', 'activity', 'activities', out='none')
        self.assertEqual(m.current_focus(self.adb), ('', ''))
        for response in ({'out': 'No activity found'}, {'rc': 1}):
            self.device('shell', 'cmd', 'package', 'resolve-activity', '--brief', 'com.demo', responses=[response])
            self.assertIsNone(m.resolve_launch_activity(self.adb, 'com.demo'))

    def test_actions_exact_commands(self):
        m = self.m
        n = m.parse_hierarchy(hierarchy(node()))[0]
        commands = [('shell', 'input', 'tap', '50', '100'),
                    ('shell', 'input', 'text', 'a%sb;&'),
                    ('shell', 'input', 'keyevent', 'KEYCODE_BACK'),
                    ('shell', 'input', 'swipe', '50', '100', '50', '100', '700'),
                    ('shell', 'input', 'swipe', '50', '160', '50', '40', '400')]
        for args in commands:
            self.device(*args)
        for kind in ('input', 'tap', 'long_tap', 'scroll'):
            m.do_action(self.adb, m.Action(kind, n), 'a b;&')
        m.press_back(self.adb)
        m.do_action(self.adb, m.Action('tap', replace(n, bounds=None)), None)
        self.assert_commands(commands[0], commands[1], commands[2], commands[0],
                             commands[3], commands[4], commands[2])

    def test_capture_retries_and_errors(self):
        m = self.m
        self.capture_rules()
        self.device('exec-out', 'cat', '/sdcard/window_dump.xml', responses=[
            {'rc': 2, 'err': 'busy'}, {'out': 'not xml'}, {'out': self.xml}])
        self.assertEqual(m.dump_hierarchy(self.adb), self.xml.encode())
        self.assert_commands(*[a for _ in range(3) for a in [
            ('shell', 'uiautomator', 'dump', '/sdcard/window_dump.xml'),
            ('exec-out', 'cat', '/sdcard/window_dump.xml')]])
        self.device('exec-out', 'cat', '/sdcard/window_dump.xml', out='not xml')
        with self.assertRaisesRegex(m.AdbError, '^uiautomator dump failed after 2 tries: not xml$'):
            m.dump_hierarchy(self.adb, retries=2)
        self.assertEqual(m.screencap(self.adb), bytes.fromhex('89504e470d0a1a0a00ff'))

    def test_observe_dedup_files_and_capture_failures(self):
        self.capture_rules()
        e = self.explorer()
        a = e.observe()
        self.assertIs(e.observe(), a)
        self.assertEqual(a.id, 'S0001')
        self.assertEqual((e.outdir / a.screenshot).read_bytes(), bytes.fromhex('89504e470d0a1a0a00ff'))
        self.assertEqual((e.outdir / a.hierarchy).read_bytes(), self.xml.encode())
        self.assertEqual(len([c for c in self.calls() if c[-2:] == ['screencap', '-p']]), 1)
        self.assertFalse(a.fully_explored)
        self.assertEqual(a.next_untried(), a.actions[0])
        a.tried.add(a.actions[0].key)
        self.assertTrue(a.fully_explored)
        self.assertIsNone(a.next_untried())
        self.assertTrue(e._in_app(a))
        self.assertTrue(e._in_app(replace(a, package='com.android.systemui')))
        self.assertFalse(e._in_app(None))
        self.assertFalse(e._in_app(replace(a, package='other')))
        self.device('exec-out', 'cat', '/sdcard/window_dump.xml', out='invalid')
        with self.assertLogs(self.m.log, level='WARNING') as logs:
            self.assertIsNone(e.observe())
        self.assertEqual(logs.output, ['WARNING:android-nav:hierarchy dump failed: uiautomator dump failed after 3 tries: invalid'])
        self.device('exec-out', 'cat', '/sdcard/window_dump.xml', out=hierarchy(node(text='new')))
        self.device('exec-out', 'screencap', '-p', rc=1, err='no image')
        self.device('shell', 'dumpsys', 'window', 'windows', out='')
        self.device('shell', 'dumpsys', 'activity', 'activities', out='')
        with self.assertLogs(self.m.log, level='WARNING') as logs:
            b = e.observe()
        self.assertEqual(b.package, 'com.demo')
        self.assertEqual(logs.output, ['WARNING:android-nav:screenshot failed for S0002: adb exec-out screencap -p failed (1): no image'])
        self.assertTrue((e.outdir / b.hierarchy).exists())
        self.assertFalse((e.outdir / b.screenshot).exists())

    def test_exploration_transitions_and_budgets(self):
        self.capture_rules()
        self.device('shell', 'input', 'tap', '50', '100')
        e = self.explorer()
        e.run()
        self.assertEqual((e.steps, e.stopped_reason), (1, 'explored-all'))
        self.assertEqual(len(e.states), 1)
        t = e.transitions[0]
        self.assertEqual((t.src, t.dst, t.kind, t.label), ('S0001', 'S0001', 'tap', 'tap: Go'))
        for opts, reason in [({'max_steps': 0}, 'max-steps'),
                             ({'max_states': 1}, 'max-states'),
                             ({'time_budget': 0}, 'time-budget')]:
            with self.subTest(reason=reason):
                e = self.explorer(**opts)
                e.run()
                self.assertEqual((e.steps, e.stopped_reason), (0, reason))

    def test_exploration_frontier_recovery(self):
        # Two actions at the first screen; either tap reaches an empty screen.
        self.capture_rules()
        first = hierarchy(node(), node(**{'resource-id': 'com.demo:id/second'}))
        empty = hierarchy(node(clickable='false', text='End'))
        self.device('exec-out', 'cat', '/sdcard/window_dump.xml',
                    responses=[{'out': first}, {'out': empty}])
        self.launch_rules()
        self.device('shell', 'input', 'tap', '50', '100')
        e = self.explorer()
        e.run()
        self.assertEqual((e.steps, len(e.states), e.stopped_reason), (1, 2, 'frontier-unreachable'))
        inputs = [c[3:] for c in self.calls() if c[3:5] == ['shell', 'input']]
        self.assertEqual(inputs, [['shell', 'input', 'tap', '50', '100']] +
                         [['shell', 'input', 'keyevent', 'KEYCODE_BACK']] * 3)
        self.assertEqual([c for c in self.calls() if c[3:5] == ['shell', 'am']], [
            ['adb', '-s', 'dev', 'shell', 'am', 'force-stop', 'com.demo'],
            ['adb', '-s', 'dev', 'shell', 'am', 'start', '-W', '-n', 'com.demo/.Main']])

    def test_exploration_off_app_relaunch(self):
        self.capture_rules()
        self.launch_rules()
        self.device('shell', 'dumpsys', 'window', 'windows', responses=[
            {'out': 'mCurrentFocus=Window{a u0 other/.Main}'},
            {'out': 'mCurrentFocus=Window{a u0 other/.Main}'},
            {'out': 'mCurrentFocus=Window{a u0 com.demo/.Main}'}])
        self.device('exec-out', 'cat', '/sdcard/window_dump.xml',
                    out=hierarchy(node(clickable='false')))
        e = self.explorer()
        e.run()
        self.assertEqual((e.steps, e.stopped_reason, len(e.states)), (0, 'explored-all', 2))
        self.assertIn(['adb', '-s', 'dev', 'shell', 'input', 'keyevent', 'KEYCODE_BACK'], self.calls())
        self.assertIn(['adb', '-s', 'dev', 'shell', 'am', 'start', '-W', '-n', 'com.demo/.Main'], self.calls())

    def test_graph_and_html_report(self):
        self.capture_rules()
        e = self.explorer()
        s = e.observe()
        a = s.actions[0]
        s.tried.add(a.key)
        t = self.m.Transition(s.id, s.id, a.key, a.kind, '<Go & "yes">')
        graph = self.m.build_graph(e.states, [t])
        self.assertEqual(graph, {'states': [{
            'id': 'S0001', 'signature': s.signature, 'activity': 'com.demo.Main',
            'package': 'com.demo', 'screenshot': 'screens/S0001.png',
            'hierarchy': 'states/S0001.xml', 'n_actions': 1, 'n_tried': 1,
            'actions': [{'kind': 'tap', 'key': a.key, 'label': 'tap: Go',
                         'resource_id': 'com.demo:id/go', 'text': 'Go', 'content_desc': '',
                         'bounds': '[0,0][100,200]', 'tried': True}]}],
            'transitions': [{'from': 'S0001', 'to': 'S0001', 'kind': 'tap',
                             'label': '<Go & "yes">', 'action_key': a.key}]})
        html = self.m.render_index_html(graph, {'app': {'package': '<demo>'}})
        for text in ('android-nav — &lt;demo&gt;', 'src="screens/S0001.png"',
                     '1/1 actions explored', 'href="#S0001"', '&lt;Go &amp; &quot;yes&quot;&gt;'):
            self.assertIn(text, html)
        empty = self.m.render_index_html({'states': [], 'transitions': []}, {})
        self.assertIn('No screens captured.', empty)
        self.assertIn('No transitions recorded.', empty)
        self.assertNotIn('<script', html)

    def test_main_outputs_and_all_options(self):
        self.main_rules()
        out = self.root / 'chosen output'
        stdout = io.StringIO()
        argv = ['--package', 'com.demo', '--serial', 'dev', '--max-steps', '0',
                '--max-states', '9', '--time-budget', '12.5', '--settle-ms', '0',
                '--include-text', '--long-press', '--scroll', '--input-text', 'hello',
                '--no-reinstall', '--uninstall', '-o', str(out)]
        with contextlib.redirect_stdout(stdout):
            self.assertEqual(self.m.main(argv), 0)
        self.assertEqual(stdout.getvalue(), str(out) + '\n')
        manifest = json.loads((out / 'manifest.json').read_text())
        self.assertEqual(manifest['app'], dict(package='com.demo', apk=None,
                         launch_activity='com.demo/.Main', installed_by_run=False))
        self.assertEqual(manifest['config'], dict(max_steps=0, max_states=9, time_budget=12.5,
                         settle_ms=0, include_text=True, long_press=True, scroll=True, input_text='hello'))
        self.assertEqual(manifest['stats'], dict(states=1, transitions=0, steps=0,
                         stopped_reason='max-steps', duration_s=0.0))
        self.assertEqual((manifest['run_id'], manifest['tool']), ('test-run', 'android-nav'))
        self.assertEqual(manifest['started_utc'], '2026-01-02T00:00:00+00:00')
        self.assertEqual(manifest['finished_utc'], manifest['started_utc'])
        self.assertEqual(manifest['duration_s'], 0.0)
        self.assertEqual(json.loads((out / 'graph.json').read_text())['states'][0]['id'], 'S0001')
        self.assertEqual((out / 'index.html').read_text(), self.m.render_index_html(
            json.loads((out / 'graph.json').read_text()), manifest))
        self.assertEqual(sorted(str(p.relative_to(out)) for p in out.rglob('*') if p.is_file()),
                         ['graph.json', 'index.html', 'manifest.json', 'screens/S0001.png', 'states/S0001.xml'])
        self.assertFalse(any('uninstall' in c for c in self.calls()))

    def test_main_apk_uninstall_and_default_output(self):
        self.main_rules()
        apk = self.root / 'app.apk'
        apk.write_bytes(b'apk')
        self.rule('aapt', 'dump', 'badging', str(apk), out="package: name='com.demo'")
        self.device('install', '-r', '-g', str(apk))
        self.device('uninstall', 'com.demo')
        with contextlib.redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(self.m.main(['--apk', str(apk), '--max-steps', '0', '--uninstall']), 0)
        out = self.root / 'var/out/android-nav/test-run'
        self.assertEqual(stdout.getvalue(), str(out) + '\n')
        manifest = json.loads((out / 'manifest.json').read_text())
        self.assertEqual(manifest['app']['apk'], str(apk))
        self.assertTrue(manifest['app']['installed_by_run'])
        self.assertEqual(self.calls()[-1], ['adb', '-s', 'dev', 'uninstall', 'com.demo'])

    def test_main_validation_and_error_exits(self):
        with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as exc:
            self.m.main([])
        self.assertEqual(exc.exception.code, 2)
        self.assertIn('nothing to explore: pass --apk FILE or --package NAME', err.getvalue())
        self.assertEqual(self.calls(), [])
        for argv, text in [(['--max-steps', 'oops'], "argument --max-steps: invalid int value: 'oops'"),
                           (['--time-budget', 'oops'], "argument --time-budget: invalid float value: 'oops'"),
                           (['--wat'], 'unrecognized arguments: --wat')]:
            with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as cm:
                self.m.main(argv)
            self.assertEqual(cm.exception.code, 2)
            self.assertEqual(err.getvalue().splitlines()[-1], 'android-nav: error: ' + text)
        with contextlib.redirect_stdout(io.StringIO()) as stdout, self.assertRaises(SystemExit) as cm:
            self.m.main(['--help'])
        self.assertEqual(cm.exception.code, 0)
        self.assertIn('--input-text STR', stdout.getvalue())
        self.main_rules()
        self.device('shell', 'pm', 'list', 'packages', 'com.demo', out='')
        with self.assertLogs(self.m.log, level='ERROR') as logs:
            self.assertEqual(self.m.main(['--package', 'com.demo']), 1)
        self.assertEqual(logs.output, ['ERROR:android-nav:package com.demo is not installed on dev'])
        # A filesystem failure reaches main's generic exception handler.
        self.device('shell', 'pm', 'list', 'packages', 'com.demo', out='package:com.demo\n')
        bad = self.root / 'file'
        bad.write_text('occupied')
        with self.assertLogs(self.m.log, level='ERROR') as logs:
            self.assertEqual(self.m.main(['--package', 'com.demo', '-o', str(bad)]), 1)
        self.assertEqual(logs.output, [f"ERROR:android-nav:failed: FileExistsError: [Errno 17] File exists: '{bad}'"])
        # Inject only at the subprocess boundary to simulate Ctrl-C, not main.
        with patch.object(subprocess, 'run', side_effect=KeyboardInterrupt), \
                self.assertLogs(self.m.log, level='WARNING') as logs:
            self.assertEqual(self.m.main(['--package', 'com.demo']), 130)
        self.assertEqual(logs.output, ['WARNING:android-nav:interrupted'])

    def test_launcher_help_and_error_exit(self):
        env = os.environ.copy()
        help_run = subprocess.run([str(ROOT / 'bin/android-nav'), '--help'],
                                  cwd=self.root, env=env, text=True, capture_output=True)
        self.assertEqual(help_run.returncode, 0, help_run.stderr)
        lines = SOURCE.read_text().splitlines()
        start, end = lines.index('# MANPAGE >>>'), lines.index('# MANPAGE <<<')
        expected = '\n'.join(line[2:] if line.startswith('# ') else line[1:]
                             for line in lines[start + 1:end]) + '\n'
        self.assertEqual(help_run.stdout, expected)
        self.assertEqual(help_run.stderr, '')
        error = subprocess.run([str(ROOT / 'bin/android-nav')], cwd=self.root,
                               env=env, text=True, capture_output=True)
        self.assertEqual((error.returncode, error.stdout), (2, ''))
        self.assertIn('android-nav: error: nothing to explore: pass --apk FILE or --package NAME', error.stderr)
        self.assertEqual(self.calls(), [])


if __name__ == '__main__':
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(AndroidNavTests)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    passed = result.testsRun - len(result.failures) - len(result.errors) - len(result.skipped)
    print(f'{passed}/{result.testsRun} passed', flush=True)
    raise SystemExit(0 if result.wasSuccessful() else 1)
