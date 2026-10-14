"""scripts/docstring_ratchet.py keeps docstring coverage from falling.

Coverage is the share of public modules, classes and functions that carry a
docstring, measured per package (super_tools/ and each Python tool under
tools/). Floors live in scripts/docstring_floors.json. A package below its
floor fails; a package above it fails too, until the floor is raised, so the
floor only ever moves up.
"""

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "docstring_ratchet.py"


def load_module():
    spec = importlib.util.spec_from_file_location("docstring_ratchet", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve annotations through it
    spec.loader.exec_module(module)
    return module


dr = load_module()


def count(source: str, name: str = "mod.py") -> tuple[int, int]:
    found = dr.count_source(textwrap.dedent(source), name)
    return found.documented, found.total


class CountSourceTests(unittest.TestCase):
    def test_module_class_function_and_method_are_counted(self):
        source = '''
            """Module."""

            class A:
                """A."""

                def method(self):
                    """Method."""

            def f():
                """F."""
        '''
        self.assertEqual(count(source), (4, 4))

    def test_missing_docstrings_are_counted_as_undocumented(self):
        source = '''
            class A:
                def method(self):
                    pass

            async def f():
                return 1
        '''
        self.assertEqual(count(source), (0, 4))

    def test_private_names_and_dunder_methods_are_not_public(self):
        source = '''
            """Module."""

            def _helper():
                pass

            class _Hidden:
                def visible_but_inside_private(self):
                    pass

            class A:
                """A."""

                def __init__(self):
                    pass

                def __repr__(self):
                    return "A"

                def _private(self):
                    pass
        '''
        self.assertEqual(count(source), (2, 2))

    def test_functions_nested_in_functions_are_not_counted(self):
        source = '''
            def outer():
                """Outer."""
                def inner():
                    pass
                class Local:
                    pass
                return inner, Local
        '''
        self.assertEqual(count(source), (1, 2))  # the module and outer

    def test_definitions_under_if_and_try_are_counted(self):
        source = '''
            """Module."""
            try:
                import fast
            except ImportError:
                def fallback():
                    pass
            if True:
                class A:
                    """A."""
        '''
        self.assertEqual(count(source), (2, 3))

    def test_an_empty_docstring_does_not_count(self):
        self.assertEqual(count('""\n\ndef f():\n    """   """\n'), (0, 2))

    def test_private_module_is_skipped_but_dunder_init_is_not(self):
        self.assertEqual(count("def f():\n    pass\n", "pkg/_impl.py"), (0, 0))
        self.assertEqual(count("def f():\n    pass\n", "pkg/__init__.py"), (0, 2))

    def test_undocumented_objects_are_named_with_their_line(self):
        found = dr.count_source("class A:\n    def m(self):\n        pass\n", "pkg/mod.py")
        self.assertIn("pkg/mod.py:1: module", found.missing)
        self.assertIn("pkg/mod.py:1: class A", found.missing)
        self.assertIn("pkg/mod.py:2: def A.m", found.missing)

    def test_a_syntax_error_raises_a_typed_error(self):
        with self.assertRaises(dr.RatchetError):
            dr.count_source("def broken(:\n", "bad.py")


def git(root: Path, *args: str) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, env=env)


DOCUMENTED = '"""Module."""\n\ndef f():\n    """F."""\n'
HALF = '"""Module."""\n\ndef f():\n    pass\n'


class RepoCase(unittest.TestCase):
    def repo(self, tree: dict[str, str], floors: dict | None = None) -> Path:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        git(root, "init", "-q")
        for rel, body in tree.items():
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text(body, encoding="utf-8")
        if floors is not None:
            self.write_floors(root, floors)
        git(root, "add", "-A")
        return root

    def write_floors(self, root: Path, floors: dict) -> None:
        path = root / "scripts" / "docstring_floors.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"schema_version": "1.0.0", "floors": floors}), encoding="utf-8")

    def run_main(self, root: Path, *extra: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = dr.main(["--root", str(root), *extra])
        return code, out.getvalue(), err.getvalue()


class MeasureTests(RepoCase):
    def test_packages_are_super_tools_and_each_python_tool(self):
        root = self.repo({
            "super_tools/__init__.py": DOCUMENTED,
            "tools/alpha/main.py": HALF,
            "tools/alpha/lib/util.py": DOCUMENTED,
            "tools/shell-only/run.sh": "echo hi\n",
            "scripts/other.py": HALF,
            "frontend/app.py": HALF,
        })
        measured = dr.measure(root)
        self.assertEqual(sorted(measured), ["super_tools", "tools/alpha"])
        self.assertEqual((measured["tools/alpha"].documented, measured["tools/alpha"].total), (3, 4))
        self.assertEqual(measured["tools/alpha"].basis_points, 7500)

    def test_tests_and_untracked_files_are_not_measured(self):
        root = self.repo({
            "tools/alpha/main.py": DOCUMENTED,
            "tools/alpha/test_main.py": HALF,
            "tools/alpha/main_test.py": HALF,
            "tools/alpha/conftest.py": HALF,
            "tools/alpha/tests/helpers.py": HALF,
        })
        (root / "tools" / "alpha" / "untracked.py").write_text(HALF, encoding="utf-8")
        stats = dr.measure(root)["tools/alpha"]
        self.assertEqual((stats.documented, stats.total), (2, 2))

    def test_percent_is_floored_to_two_decimals(self):
        stats = dr.PackageStats("p", documented=2, total=3, missing=())
        self.assertEqual(stats.basis_points, 6666)
        self.assertEqual(stats.percent, 66.66)

    def test_a_package_with_nothing_public_is_fully_covered(self):
        self.assertEqual(dr.PackageStats("p", 0, 0, ()).percent, 100.0)


class FloorsFileTests(RepoCase):
    def load(self, payload) -> dict:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "floors.json"
            path.write_text(payload if isinstance(payload, str) else json.dumps(payload), encoding="utf-8")
            return dr.load_floors(path)

    def test_a_valid_file_loads_as_basis_points(self):
        self.assertEqual(self.load({"schema_version": "1.0.0", "floors": {"a": 75.5}}), {"a": 7550})

    def test_invalid_files_raise_a_typed_error(self):
        cases = {
            "not json": "{",
            "not an object": [],
            "missing schema": {"floors": {}},
            "wrong major": {"schema_version": "2.0.0", "floors": {}},
            "not semver": {"schema_version": "1.0", "floors": {}},
            "unknown field": {"schema_version": "1.0.0", "floors": {}, "extra": 1},
            "floors not object": {"schema_version": "1.0.0", "floors": []},
            "floor not number": {"schema_version": "1.0.0", "floors": {"a": "75"}},
            "floor is bool": {"schema_version": "1.0.0", "floors": {"a": True}},
            "floor above 100": {"schema_version": "1.0.0", "floors": {"a": 100.5}},
            "floor below 0": {"schema_version": "1.0.0", "floors": {"a": -1}},
            "three decimals": {"schema_version": "1.0.0", "floors": {"a": 75.555}},
        }
        for label, payload in cases.items():
            with self.subTest(label), self.assertRaises(dr.RatchetError):
                self.load(payload)

    def test_a_missing_file_raises_a_typed_error(self):
        with self.assertRaises(dr.RatchetError):
            dr.load_floors(Path("/nonexistent/floors.json"))


class CheckTests(RepoCase):
    def test_coverage_at_the_floor_passes(self):
        root = self.repo({"tools/alpha/main.py": HALF}, floors={"tools/alpha": 50})
        self.assertEqual(self.run_main(root)[0], 0)

    def test_coverage_below_the_floor_fails(self):
        root = self.repo({"tools/alpha/main.py": HALF}, floors={"tools/alpha": 75})
        code, _, err = self.run_main(root)
        self.assertEqual(code, 1)
        self.assertIn("tools/alpha", err)
        self.assertIn("below its floor", err)
        self.assertIn("50.00", err)
        self.assertIn("75.00", err)

    def test_a_docstring_removed_below_the_floor_fails(self):
        root = self.repo({"tools/alpha/main.py": DOCUMENTED}, floors={"tools/alpha": 100})
        self.assertEqual(self.run_main(root)[0], 0)
        (root / "tools" / "alpha" / "main.py").write_text(HALF, encoding="utf-8")
        code, _, err = self.run_main(root)
        self.assertEqual(code, 1)
        self.assertIn("below its floor", err)

    def test_coverage_above_the_floor_fails_and_asks_to_raise_it(self):
        root = self.repo({"tools/alpha/main.py": DOCUMENTED}, floors={"tools/alpha": 50})
        code, _, err = self.run_main(root)
        self.assertEqual(code, 1)
        self.assertIn("raise its floor", err)
        self.assertIn("--update", err)

    def test_a_package_without_a_floor_fails(self):
        root = self.repo({"tools/alpha/main.py": DOCUMENTED}, floors={})
        code, _, err = self.run_main(root)
        self.assertEqual(code, 1)
        self.assertIn("no floor", err)

    def test_a_floor_for_a_package_that_is_gone_fails(self):
        root = self.repo({"tools/alpha/main.py": DOCUMENTED}, floors={"tools/alpha": 100, "tools/gone": 10})
        code, _, err = self.run_main(root)
        self.assertEqual(code, 1)
        self.assertIn("tools/gone", err)

    def test_a_broken_floors_file_exits_2(self):
        root = self.repo({"tools/alpha/main.py": DOCUMENTED})
        path = root / "scripts" / "docstring_floors.json"
        path.parent.mkdir(parents=True)
        path.write_text('{"schema_version": "9.0.0", "floors": {}}', encoding="utf-8")
        code, _, err = self.run_main(root)
        self.assertEqual(code, 2)
        self.assertIn("docstring_ratchet:", err)

    def test_missing_lists_the_undocumented_objects(self):
        root = self.repo({"tools/alpha/main.py": HALF}, floors={"tools/alpha": 50})
        code, out, _ = self.run_main(root, "--missing")
        self.assertEqual(code, 0)
        self.assertIn("tools/alpha/main.py:3: def f", out)


class UpdateTests(RepoCase):
    def floors(self, root: Path) -> dict:
        return json.loads((root / "scripts" / "docstring_floors.json").read_text(encoding="utf-8"))

    def test_update_raises_floors_adds_new_packages_and_drops_stale_ones(self):
        root = self.repo(
            {"tools/alpha/main.py": DOCUMENTED, "tools/beta/main.py": HALF},
            floors={"tools/alpha": 50, "tools/gone": 10},
        )
        code, _, err = self.run_main(root, "--update")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.floors(root), {
            "schema_version": "1.0.0",
            "floors": {"tools/alpha": 100.0, "tools/beta": 50.0},
        })
        self.assertEqual(self.run_main(root)[0], 0)

    def test_update_refuses_to_lower_a_floor(self):
        root = self.repo({"tools/alpha/main.py": HALF}, floors={"tools/alpha": 75})
        before = self.floors(root)
        code, _, err = self.run_main(root, "--update")
        self.assertEqual(code, 1)
        self.assertIn("below its floor", err)
        self.assertEqual(self.floors(root), before)


class RepositoryTests(unittest.TestCase):
    def test_the_committed_floors_match_the_repository(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = dr.main(["--root", str(REPO)])
        self.assertEqual(code, 0, err.getvalue())


if __name__ == "__main__":
    unittest.main()
