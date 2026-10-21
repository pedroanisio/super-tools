#!/usr/bin/env python3
"""Offline self-tests: real snapshot logic, fake Playwright transport, no browser.

Run from this folder with ../../.venv/bin/python test_snapshot.py.
Pillow rendering is exercised only when Pillow is available; no installs occur.
"""
from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import io
import json
import os
import runpy
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
TOOL = Path(__file__).resolve().parent
ROOT = TOOL.parents[1]
MISSING_PLAYWRIGHT = (
    "Playwright is not installed.\n"
    "  pip install playwright pillow\n"
    "  playwright install chromium\n"
)


class BrowserTransport:
    """Minimal Playwright boundary; record calls instead of rendering or waiting."""

    def __init__(self, *, height=1200, failures=None):
        self.calls = []
        self.height = height
        self.failures = failures or {}
        self.viewport_size = {"width": 4, "height": 3}
        self.scroll_y = 0

    def record(self, name, *args, **kwargs):
        self.calls.append((name, args, kwargs))
        if name in self.failures:
            raise self.failures[name]

    async def __aenter__(self):
        self.record("enter")
        return types.SimpleNamespace(chromium=self)

    async def __aexit__(self, *args):
        self.record("exit")

    async def launch(self, **kwargs):
        self.record("launch", **kwargs)
        return self

    async def new_context(self, **kwargs):
        self.record("context", **kwargs)
        return self

    async def new_page(self):
        self.record("page")
        return self

    def set_default_timeout(self, timeout):
        self.record("timeout", timeout)

    async def goto(self, *args, **kwargs):
        self.record("goto", *args, **kwargs)

    async def wait_for_load_state(self, *args, **kwargs):
        self.record("load", *args, **kwargs)

    async def evaluate(self, js, *args):
        self.record("evaluate", js, *args)
        if "const b = document.body" in js:
            return [4, self.height]
        if "return window.scrollY" in js:
            self.scroll_y = min(args[0], max(0, self.height - 3))
            return self.scroll_y

    async def eval_on_selector_all(self, *args):
        self.record("hide", *args)

    async def wait_for_timeout(self, delay):
        self.record("wait", delay)

    async def screenshot(self, **kwargs):
        self.record("shot", **kwargs)
        if "path" in kwargs:
            Path(kwargs["path"]).write_bytes(b"fake browser screenshot")
            return b""
        from PIL import Image
        tile = Image.new("RGB", (8, 6), (255, self.scroll_y * 50, 0))
        buf = io.BytesIO()
        tile.save(buf, "PNG")
        return buf.getvalue()

    async def close(self):
        self.record("close")


class SnapshotTests(unittest.TestCase):
    def test_usage_status_before_side_effects(self):
        source = Path(__file__).resolve().with_name("main.py")
        with tempfile.TemporaryDirectory() as scratch:
            env = {**os.environ, "ST_VAR": scratch, "ST_RUN_ID": "usage-test"}
            cases = [['offline-input'] + ["--unknown-option"], []]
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
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.base = Path(self.tmp)
        self.enterContext(patch.dict(os.environ, {
            "ST_ROOT": self.tmp, "ST_VAR": self.tmp, "ST_RUN_ID": "test-run",
            "ST_LOG_LEVEL": "info", "PYTHONDONTWRITEBYTECODE": "1",
        }))
        self.transport = BrowserTransport()
        # Stand in ONLY for the missing top-level third-party package. All
        # snapshot functions below are imported from the real source unchanged.
        api = types.ModuleType("playwright.async_api")
        api.async_playwright = lambda: self.transport
        api.Page = BrowserTransport
        api.TimeoutError = type("BrowserTimeout", (Exception,), {})
        self.api = api
        package = types.ModuleType("playwright")
        package.async_api = api
        self.enterContext(patch.dict(sys.modules, {
            "playwright": package, "playwright.async_api": api,
        }))
        spec = importlib.util.spec_from_file_location("snapshot_under_test", TOOL / "main.py")
        self.m = importlib.util.module_from_spec(spec)
        self.enterContext(patch.dict(sys.modules, {spec.name: self.m}))
        spec.loader.exec_module(self.m)

    def cfg(self, **kwargs):
        return self.m.SnapshotConfig("https://offline.invalid/", self.base / "nested" / "shot.png", **kwargs)

    def run_async(self, coro):
        return asyncio.run(coro)

    def calls(self, name):
        return [(args, kw) for n, args, kw in self.transport.calls if n == name]

    def main(self, argv):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout), self.assertLogs("snapshot", level="INFO") as logs:
            rc = self.m.main(argv)
        return rc, stdout.getvalue(), logs.output

    def test_parser_defaults_and_run_output(self):
        cfg = self.m._config_from_args(self.m._build_parser().parse_args(["https://offline.invalid/"]))
        self.assertEqual(cfg.output, self.base / "out/snapshot/test-run/snapshot.png")
        self.assertEqual((cfg.width, cfg.scale, cfg.image_format, cfg.full_page), (1280, 2.0, "png", True))
        self.assertEqual((cfg.wait_until, cfg.extra_wait_ms, cfg.timeout_ms, cfg.idle_timeout_ms),
                         ("networkidle", 600, 60000, 12000))
        self.assertEqual((cfg.auto_scroll, cfg.neutralize_fixed, cfg.hide_selectors,
                          cfg.color_scheme, cfg.user_agent, cfg.jpeg_quality, cfg.stitch, cfg.headed),
                         (True, False, (), "light", None, 90, False, False))
        self.assertEqual(self.m.RUN_ID, "test-run")
        rc, out, logs = self.main([cfg.url])
        self.assertEqual((rc, out), (0, str(cfg.output) + "\n"))
        self.assertEqual(cfg.output.read_bytes(), b"fake browser screenshot")
        self.assertEqual(logs, [f"INFO:snapshot:capturing {cfg.url}", f"INFO:snapshot:saved {cfg.output} (0 KB)"])

    def test_parser_all_options(self):
        dest = self.base / "custom.jpg"
        args = self.m._build_parser().parse_args([
            "file:///local.html", "--output", str(dest), "--width", "800", "--scale", "3",
            "--format", "jpeg", "--jpeg-quality", "75", "--viewport-only", "--wait-until", "commit",
            "--extra-wait", "0", "--timeout", "120", "--idle-timeout", "30", "--no-scroll",
            "--neutralize-fixed", "--hide", ".cookie", "--hide", "#ad", "--dark", "--user-agent",
            "test UA", "--stitch", "--headed",
        ])
        self.assertEqual(self.m._config_from_args(args), self.m.SnapshotConfig(
            "file:///local.html", dest, width=800, scale=3, image_format="jpeg", jpeg_quality=75,
            full_page=False, wait_until="commit", extra_wait_ms=0, timeout_ms=120, idle_timeout_ms=30,
            auto_scroll=False, neutralize_fixed=True, hide_selectors=(".cookie", "#ad"),
            color_scheme="dark", user_agent="test UA", stitch=True, headed=True))

    def test_parser_errors_and_help(self):
        for argv, message in [([], "the following arguments are required: url"),
                              (["url", "--format", "gif"], "argument --format: invalid choice: 'gif' (choose from png, jpeg)"),
                              (["url", "--wait-until", "bad"], "argument --wait-until: invalid choice: 'bad' (choose from load, domcontentloaded, networkidle, commit)"),
                              (["url", "--width", "wide"], "argument --width: must be a positive integer (got: wide)"),
                              (["url", "--scale", "large"], "argument --scale: must be a positive number (got: large)"),
                              (["url", "--bogus"], "unrecognized arguments: --bogus")]:
            with self.subTest(argv=argv), contextlib.redirect_stderr(io.StringIO()) as err:
                with self.assertRaises(SystemExit) as exc:
                    self.m.main(argv)
                self.assertEqual(exc.exception.code, 2)
                self.assertTrue(err.getvalue().startswith("usage: snapshot "))
                self.assertEqual(err.getvalue().splitlines()[-1], "snapshot: error: " + message)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            with self.assertRaises(SystemExit) as exc:
                self.m.main(["--help"])
        self.assertEqual(exc.exception.code, 0)
        self.assertIn("Capture a complete, high-resolution full-page snapshot of a URL.", out.getvalue())
        self.assertEqual(self.transport.calls, [])

    def test_numeric_options_rejected_before_browser_launch(self):
        cases = [
            ("--width", "positive integer", ("0", "-5", "1.5", "wide")),
            ("--timeout", "positive integer", ("0", "-1", "1.5", "slow")),
            ("--extra-wait", "non-negative integer", ("-1", "1.5", "slow")),
            ("--idle-timeout", "non-negative integer", ("-1", "1.5", "slow")),
            ("--scale", "positive number", ("0", "-1", "nan", "inf", "-inf", "large")),
            ("--jpeg-quality", "integer from 1 to 100", ("0", "101", "-1", "1.5", "high")),
        ]
        for option, constraint, values in cases:
            for value in values:
                with self.subTest(option=option, value=value):
                    self.transport.calls.clear()
                    stderr = io.StringIO()
                    with contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(io.StringIO()):
                        with self.assertRaises(SystemExit) as exc:
                            self.m.main(["https://offline.invalid/", f"{option}={value}"])
                    self.assertEqual(exc.exception.code, 2)
                    self.assertTrue(stderr.getvalue().endswith(
                        f"snapshot: error: argument {option}: must be a {constraint} (got: {value})\n"
                        if constraint != "integer from 1 to 100" else
                        f"snapshot: error: argument {option}: must be an {constraint} (got: {value})\n"))
                    self.assertEqual(self.calls("launch"), [])
                    self.assertEqual(self.transport.calls, [])

    def test_numeric_option_valid_boundaries(self):
        parser = self.m._build_parser()
        for quality in ("1", "100"):
            with self.subTest(quality=quality):
                args = parser.parse_args([
                    "url", "--width=1", "--timeout=1", "--extra-wait=0",
                    "--idle-timeout=0", "--scale=0.125", f"--jpeg-quality={quality}",
                ])
                self.assertEqual((args.width, args.timeout, args.extra_wait, args.idle_timeout,
                                  args.scale, args.jpeg_quality), (1, 1, 0, 0, 0.125, int(quality)))

    def test_prepare_order_and_options(self):
        cfg = self.cfg(hide_selectors=(".cookie", "#ad"), neutralize_fixed=True, extra_wait_ms=17)
        self.run_async(self.m._prepare_page(self.transport, cfg))
        hide_js = "els => els.forEach(e => e.style.setProperty('display','none','important'))"
        self.assertEqual(self.transport.calls, [
            ("evaluate", (self.m._AUTO_SCROLL_JS,), {}),
            ("hide", (".cookie", hide_js), {}), ("hide", ("#ad", hide_js), {}),
            ("evaluate", (self.m._NEUTRALIZE_FIXED_JS,), {}), ("wait", (17,), {}),
        ])
        self.transport.calls.clear()
        self.run_async(self.m._prepare_page(self.transport, self.cfg(auto_scroll=False, extra_wait_ms=0)))
        self.assertEqual(self.transport.calls, [])

    def test_prepare_best_effort_errors(self):
        self.transport.failures = {"evaluate": self.api.TimeoutError("slow"), "hide": ValueError("bad selector")}
        with self.assertLogs("snapshot", "WARNING") as logs:
            self.run_async(self.m._prepare_page(self.transport, self.cfg(hide_selectors=("[", "#ad"), neutralize_fixed=True)))
        self.assertEqual(logs.output, [
            "WARNING:snapshot:--hide '[' not applied: bad selector",
            "WARNING:snapshot:--hide '#ad' not applied: bad selector",
            "WARNING:snapshot:fixed-element neutralising not applied: slow",
        ])
        self.assertEqual(self.calls("wait"), [((600,), {})])
        self.assertEqual(len(self.calls("evaluate")), 2)
        self.assertEqual(len(self.calls("hide")), 2)

    def test_auto_scroll_timeout_stays_silent_and_capture_continues(self):
        self.transport.failures["evaluate"] = self.api.TimeoutError("slow")
        with self.assertNoLogs("snapshot", "WARNING"):
            self.run_async(self.m._prepare_page(self.transport, self.cfg()))
        self.assertEqual(self.calls("wait"), [((600,), {})])

    def test_preparation_warnings_do_not_prevent_capture(self):
        self.transport.failures = {"hide": ValueError("bad selector")}
        with self.assertLogs("snapshot", "WARNING") as logs:
            result = self.run_async(self.m.snapshot(self.cfg(hide_selectors=("[",))))
        self.assertEqual(logs.output, ["WARNING:snapshot:--hide '[' not applied: bad selector"])
        self.assertTrue(result.is_file())
        self.assertEqual(len(self.calls("shot")), 1)
        self.assertEqual(self.calls("close"), [((), {})])

    def test_native_png_and_jpeg_exact_arguments(self):
        for fmt, full, extra in [("png", True, {}), ("jpeg", False, {"quality": 42})]:
            with self.subTest(fmt=fmt):
                cfg = self.cfg(image_format=fmt, full_page=full, jpeg_quality=42)
                cfg.output.parent.mkdir(parents=True, exist_ok=True)
                self.run_async(self.m._capture_native(self.transport, cfg))
                self.assertEqual(self.calls("shot")[-1], ((), {
                    "path": str(cfg.output), "full_page": full, "type": fmt,
                    "animations": "disabled", **extra}))
                self.assertEqual(cfg.output.read_bytes(), b"fake browser screenshot")

    def test_navigation_states_and_browser_options(self):
        for state in ("networkidle", "load", "domcontentloaded", "commit"):
            with self.subTest(state=state):
                self.transport.calls.clear()
                cfg = self.cfg(wait_until=state, headed=True, width=640, scale=3,
                               color_scheme="dark", user_agent="offline UA", timeout_ms=57, idle_timeout_ms=23)
                self.assertEqual(self.run_async(self.m.snapshot(cfg)), cfg.output)
                self.assertEqual(self.calls("launch"), [((), {"headless": False, "args": ["--hide-scrollbars", "--disable-gpu"]})])
                self.assertEqual(self.calls("context"), [((), {
                    "viewport": {"width": 640, "height": 900}, "device_scale_factor": 3,
                    "color_scheme": "dark", "user_agent": "offline UA"})])
                self.assertEqual(self.calls("timeout"), [((57,), {})])
                self.assertEqual(self.calls("goto"), [((cfg.url,), {
                    "wait_until": "domcontentloaded" if state in ("load", "networkidle") else state, "timeout": 57})])
                self.assertEqual(self.calls("load"), [((state,), {"timeout": 23})] if state in ("load", "networkidle") else [])
                self.assertEqual(self.transport.calls[-2:], [("close", (), {}), ("exit", (), {})])

    def test_idle_timeout_warns_and_continues(self):
        self.transport.failures["load"] = self.api.TimeoutError("never idle")
        with self.assertLogs("snapshot", "WARNING") as logs:
            result = self.run_async(self.m.snapshot(self.cfg(idle_timeout_ms=7)))
        self.assertEqual(logs.output, ["WARNING:snapshot:'networkidle' not reached after 7ms; proceeding"])
        self.assertTrue(result.is_file())
        self.assertEqual(self.calls("close"), [((), {})])

    def test_main_failure_and_interrupt_close_browser(self):
        for error, code, message in [(ValueError("navigation broke"), 1, "ERROR:snapshot:failed: ValueError: navigation broke"),
                                     (KeyboardInterrupt(), 130, "WARNING:snapshot:aborted")]:
            with self.subTest(code=code):
                self.transport.calls.clear()
                self.transport.failures = {"goto": error}
                rc, out, logs = self.main(["https://offline.invalid/", "-o", str(self.base / "failed.png")])
                self.assertEqual((rc, out), (code, ""))
                self.assertEqual(logs[-1], message)
                self.assertEqual(self.calls("close"), [((), {})])
                self.assertEqual(self.calls("shot"), [])

    def test_context_failure_closes_browser(self):
        self.transport.failures["context"] = RuntimeError("context broke")
        with self.assertRaisesRegex(RuntimeError, "^context broke$"):
            self.run_async(self.m.snapshot(self.cfg()))
        self.assertEqual(self.calls("close"), [((), {})])

    def test_stitch_selection_and_missing_pillow(self):
        # Block only the optional dependency, including on machines that have it.
        with patch.dict(sys.modules, {"PIL": None}):
            for height, forced, full, stitch in [
                (15000, False, True, False), (15001, False, True, True),
                (1200, True, True, True), (15001, False, False, False),
            ]:
                with self.subTest(height=height, forced=forced, full=full):
                    self.transport.calls.clear()
                    self.transport.height = height
                    cfg = self.cfg(stitch=forced, full_page=full)
                    if stitch:
                        with self.assertLogs("snapshot", "INFO") as logs:
                            with self.assertRaises(SystemExit) as exc:
                                self.run_async(self.m.snapshot(cfg))
                        self.assertEqual(str(exc.exception), "Stitch mode needs Pillow:  pip install pillow")
                        reason = "forced" if forced else "15001px > limit"
                        self.assertEqual(logs.output, [f"INFO:snapshot:stitch mode ({reason})"])
                        self.assertEqual(self.calls("shot"), [])
                    else:
                        self.assertEqual(self.run_async(self.m.snapshot(cfg)), cfg.output)
                        self.assertEqual(len(self.calls("shot")), 1)
                    self.assertEqual(self.calls("close"), [((), {})])

    def test_stitch_pixels_when_pillow_available(self):
        try:
            from PIL import Image
        except ImportError:
            print("SKIP Pillow absent: successful stitch image assembly")
            self.skipTest("Pillow absent")
        self.transport.height = 5
        for fmt in ("png", "jpeg"):
            cfg = self.cfg(image_format=fmt)
            cfg.output.parent.mkdir(parents=True, exist_ok=True)
            self.run_async(self.m._capture_stitch(self.transport, cfg))
            with Image.open(cfg.output) as image:
                self.assertEqual(image.size, (8, 10))
                self.assertEqual(image.format, fmt.upper())
                if fmt == "png":
                    self.assertEqual(image.getpixel((0, 0)), (255, 0, 0))
                    self.assertEqual(image.getpixel((0, 4)), (255, 100, 0))
                    self.assertEqual(image.getpixel((0, 9)), (255, 100, 0))

    def test_missing_playwright_import_message(self):
        with patch.dict(sys.modules, {"playwright": None, "playwright.async_api": None}):
            with self.assertRaises(SystemExit) as exc:
                module = runpy.run_path(str(TOOL / "main.py"), run_name="snapshot_dependency_check")
                module["main"](["https://offline.invalid/"])
        self.assertEqual(str(exc.exception) + "\n", MISSING_PLAYWRIGHT)

    def test_capture_and_launch_failures(self):
        for boundary in ("launch", "evaluate", "shot"):
            with self.subTest(boundary=boundary):
                self.transport.calls.clear()
                self.transport.failures = {boundary: RuntimeError("boundary broke")}
                rc, out, logs = self.main(["https://offline.invalid/", "--no-scroll", "--extra-wait", "0"])
                self.assertEqual((rc, out), (1, ""))
                self.assertEqual(logs[-1], "ERROR:snapshot:failed: RuntimeError: boundary broke")
                self.assertEqual(self.calls("close"), [] if boundary == "launch" else [((), {})])

    def test_launcher_help_and_missing_dependency(self):
        # python3 is the launcher's only runtime executable. Record exact argv,
        # then run the real interpreter with -S so missing dependency is stable.
        fakebin = self.base / "bin"
        fakebin.mkdir()
        record = self.base / "argv.json"
        runtime = fakebin / "python3"
        runtime.write_text(
            f"#!{sys.executable}\nimport json, os, sys\n"
            "with open(os.environ['SNAPSHOT_ARGV'], 'w') as f: json.dump(sys.argv[1:], f)\n"
            f"os.execv({sys.executable!r}, [{sys.executable!r}, '-S'] + sys.argv[1:])\n")
        runtime.chmod(0o755)
        env = {"PATH": str(fakebin) + os.pathsep + "/usr/bin:/bin", "ST_ROOT": self.tmp,
               "ST_VAR": self.tmp, "ST_RUN_ID": "test-run", "ST_LOG_LEVEL": "info",
               "PYTHONDONTWRITEBYTECODE": "1", "NO_COLOR": "1", "SNAPSHOT_ARGV": str(record)}
        def launch(*args):
            return subprocess.run([str(ROOT / "bin/snapshot"), *args], cwd=self.tmp,
                                  env=env, text=True, capture_output=True, check=False)
        help_result = launch("--help")
        source = (TOOL / "main.py").read_text()
        man = source.split("# MANPAGE >>>\n", 1)[1].split("# MANPAGE <<<", 1)[0]
        expected = "".join(line[2:] + "\n" for line in man.splitlines())
        self.assertEqual((help_result.returncode, help_result.stdout, help_result.stderr), (0, expected, ""))
        self.assertFalse(record.exists(), "help must bypass Python")
        error_result = launch("https://offline.invalid/", "-o", str(self.base / "out.png"))
        self.assertEqual((error_result.returncode, error_result.stdout, error_result.stderr),
                         (1, "", MISSING_PLAYWRIGHT))
        self.assertEqual(json.loads(record.read_text()),
                         [str(ROOT / "tools/snapshot/main.py"), "https://offline.invalid/", "-o", str(self.base / "out.png")])
        self.assertFalse((self.base / "out.png").exists())


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(SnapshotTests)
    result = unittest.TextTestRunner(verbosity=2, stream=sys.stdout).run(suite)
    failed = len(result.failures) + len(result.errors)
    print(f"{result.testsRun - failed - len(result.skipped)}/{result.testsRun} passed")
    raise SystemExit(0 if result.wasSuccessful() else 1)
