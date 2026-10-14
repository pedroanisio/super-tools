"""Run options for the vaults frontend (frontend/config.py).

The Werkzeug debugger executes arbitrary code for anyone who can reach the
port, so debug mode must be opt-in through VAULTS_DEBUG, default off, and a
value that is not a recognized boolean must fail loudly rather than be read
as truthy. frontend/config.py has no Flask dependency, so this runs in the
repo venv without the frontend's requirements installed.
"""

import ast
import unittest
from pathlib import Path

from frontend.config import ConfigError, debug_enabled, run_options

REPO = Path(__file__).resolve().parents[1]
APP = REPO / "frontend" / "app.py"


class DebugEnabledTests(unittest.TestCase):
    def test_unset_is_off(self):
        self.assertIs(debug_enabled({}), False)

    def test_empty_is_off(self):
        self.assertIs(debug_enabled({"VAULTS_DEBUG": ""}), False)
        self.assertIs(debug_enabled({"VAULTS_DEBUG": "   "}), False)

    def test_explicit_on(self):
        for value in ("1", "true", "TRUE", "True", "yes", "on", " on "):
            with self.subTest(value=value):
                self.assertIs(debug_enabled({"VAULTS_DEBUG": value}), True)

    def test_explicit_off(self):
        for value in ("0", "false", "FALSE", "no", "off", " off "):
            with self.subTest(value=value):
                self.assertIs(debug_enabled({"VAULTS_DEBUG": value}), False)

    def test_unrecognized_value_raises(self):
        for value in ("2", "enabled", "tru", "y", "debug", "-1", "true1"):
            with self.subTest(value=value):
                with self.assertRaises(ConfigError) as cm:
                    debug_enabled({"VAULTS_DEBUG": value})
                message = str(cm.exception)
                self.assertIn("VAULTS_DEBUG", message)
                self.assertIn(repr(value), message)

    def test_config_error_is_a_value_error(self):
        self.assertTrue(issubclass(ConfigError, ValueError))


class RunOptionsTests(unittest.TestCase):
    def test_defaults(self):
        self.assertEqual(run_options({}), {"debug": False, "port": 5000})

    def test_debug_and_port_from_env(self):
        self.assertEqual(
            run_options({"VAULTS_DEBUG": "1", "PORT": "8080"}),
            {"debug": True, "port": 8080},
        )

    def test_invalid_debug_propagates(self):
        with self.assertRaises(ConfigError):
            run_options({"VAULTS_DEBUG": "maybe"})

    def test_invalid_port_raises(self):
        for value in ("abc", "", "80.5", "0", "65536", "-1"):
            with self.subTest(value=value):
                with self.assertRaises(ConfigError) as cm:
                    run_options({"PORT": value})
                self.assertIn("PORT", str(cm.exception))


class AppEntryPointTests(unittest.TestCase):
    """frontend/app.py imports Flask, which the repo venv does not carry, so
    the entry point is checked structurally: no call in the module may pass a
    literal debug=True, and the __main__ block must take its run options from
    frontend.config."""

    def setUp(self):
        self.tree = ast.parse(APP.read_text(encoding="utf-8"))

    def test_no_literal_debug_true(self):
        for node in ast.walk(self.tree):
            if not isinstance(node, ast.Call):
                continue
            for kw in node.keywords:
                if kw.arg == "debug" and isinstance(kw.value, ast.Constant):
                    self.fail(
                        f"frontend/app.py:{node.lineno} passes a literal "
                        f"debug={kw.value.value!r}"
                    )

    def test_main_block_uses_run_options(self):
        main_blocks = [
            node for node in self.tree.body
            if isinstance(node, ast.If)
            and isinstance(node.test, ast.Compare)
            and isinstance(node.test.left, ast.Name)
            and node.test.left.id == "__name__"
        ]
        self.assertEqual(len(main_blocks), 1)
        calls = [
            node for node in ast.walk(main_blocks[0])
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "run_options"
        ]
        self.assertEqual(len(calls), 1, "__main__ must call run_options()")


if __name__ == "__main__":
    unittest.main()
