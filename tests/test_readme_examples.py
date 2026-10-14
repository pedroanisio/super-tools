"""Run the shell and Python examples in every tracked README.md.

Every fenced code block in a tracked README.md must name its language. Blocks
tagged sh, shell, bash, python or py are examples. Each one runs, and the test
asserts that it exits 0, unless an HTML comment directly above its fence says
otherwise:

  <!-- readme-example: skip: REASON -->
      never run this block. REASON is required and is shown as the skip reason,
      e.g. "talks to the network", "needs scan.pdf", "installs packages".

  <!-- readme-example: cwd=repo source=lib/common.sh requires=rdflib,owlrl -->
      run the block with options (each one optional, in any order):
        cwd=repo|tmp   run from the repository root, or (default) a fresh,
                       empty directory
        source=PATH    sh/bash only: source this repo file before the block
        requires=MODS  skip the block, naming what is missing, when one of
                       these Python modules cannot be imported

Shell blocks run under `sh -e` or `bash -e`, so any failing command fails the
example; Python blocks run under the interpreter running this test. Each block
gets its own temporary HOME, ST_VAR and TMPDIR, a minimal environment, the
test's interpreter directory and the repo's bin/ at the front of PATH, and no
stdin. A timeout bounds a hung example.
"""

from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

REPO = Path(__file__).resolve().parents[1]

# Fence info-string language -> how the block runs.
GOVERNED = {"sh": "sh", "shell": "sh", "bash": "bash", "python": "python", "py": "python"}
FENCE_RE = re.compile(r"^(?P<indent>[ \t]*)(?P<fence>`{3,}|~{3,})(?P<info>.*)$")
MARKER_RE = re.compile(r"^\s*<!--\s*readme-example:(?P<body>.*?)-->\s*$")
MARKER_START_RE = re.compile(r"<!--\s*readme-example\b")
MODULE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$")
CWD_VALUES = ("tmp", "repo")
TIMEOUT_S = 300  # hang guard for one example, not a performance bound


class ReadmeExampleError(Exception):
    """A README's code fences or example markers are malformed."""


@dataclass(frozen=True)
class Marker:
    skip: str | None = None
    cwd: str = "tmp"
    source: str | None = None
    requires: tuple[str, ...] = ()


@dataclass(frozen=True)
class Block:
    path: str
    line: int
    lang: str
    code: str
    marker: Marker


@dataclass(frozen=True)
class RunResult:
    ok: bool
    returncode: int | None
    output: str


def parse_marker(body: str, where: str) -> Marker:
    """The Marker a `<!-- readme-example: BODY -->` comment states."""
    body = body.strip()
    if re.match(r"skip\b", body):
        m = re.fullmatch(r"skip:\s*(\S.*)", body)
        if not m:
            raise ReadmeExampleError(f"{where}: `skip` needs a reason: <!-- readme-example: skip: REASON -->")
        return Marker(skip=m.group(1).strip())
    if not body:
        raise ReadmeExampleError(f"{where}: empty readme-example marker")
    options: dict[str, str] = {}
    for token in body.split():
        key, sep, value = token.partition("=")
        if not sep or not value:
            raise ReadmeExampleError(f"{where}: expected key=value, got {token!r}")
        if key not in ("cwd", "source", "requires"):
            raise ReadmeExampleError(f"{where}: unknown readme-example option {key!r}")
        if key in options:
            raise ReadmeExampleError(f"{where}: option {key!r} given twice")
        options[key] = value
    cwd = options.get("cwd", "tmp")
    if cwd not in CWD_VALUES:
        raise ReadmeExampleError(f"{where}: cwd must be one of {', '.join(CWD_VALUES)}, not {cwd!r}")
    requires = tuple(options["requires"].split(",")) if "requires" in options else ()
    for module in requires:
        if not MODULE_RE.match(module):
            raise ReadmeExampleError(f"{where}: {module!r} is not a Python module name")
    return Marker(cwd=cwd, source=options.get("source"), requires=requires)


def extract_blocks(text: str, path: str) -> list[Block]:
    """Every runnable example in one README, validating its fences and markers."""
    out: list[Block] = []
    marker: tuple[int, Marker] | None = None
    fence: tuple[int, str, str, str, list[str]] | None = None  # line, indent, marker, lang, body
    for no, line in enumerate(text.splitlines(), start=1):
        m = FENCE_RE.match(line)
        if fence is not None:
            start, indent, opener, lang, body = fence
            if m and m.group("fence")[0] == opener[0] and len(m.group("fence")) >= len(opener) \
                    and not m.group("info").strip():
                fence = None
                stated = marker[1] if marker and marker[0] == start - 1 else None
                if lang in GOVERNED:
                    if stated and stated.source and GOVERNED[lang] == "python":
                        raise ReadmeExampleError(f"{path}:{start - 1}: source= applies to sh/bash blocks only")
                    code = "".join(f"{b[len(indent):] if b.startswith(indent) else b.lstrip()}\n" for b in body)
                    out.append(Block(path, start, lang, code, stated or Marker()))
                elif stated:
                    raise ReadmeExampleError(
                        f"{path}:{start - 1}: readme-example marker above a ```{lang} block, which is not run")
                marker = None
            else:
                body.append(line)
            continue
        if marker is not None and marker[0] == no - 1 and not m:
            raise ReadmeExampleError(
                f"{path}:{marker[0]}: a readme-example marker must sit directly above a code fence")
        if m:
            info = m.group("info").strip()
            if not info:
                raise ReadmeExampleError(
                    f"{path}:{no}: code fence has no language; tag it (`text` for output, trees or prose)")
            fence = (no, m.group("indent"), m.group("fence"), info.split()[0].lower(), [])
            continue
        mm = MARKER_RE.match(line)
        if mm:
            marker = (no, parse_marker(mm.group("body"), f"{path}:{no}"))
        elif MARKER_START_RE.search(line):
            raise ReadmeExampleError(f"{path}:{no}: malformed readme-example marker: {line.strip()!r}")
    if fence is not None:
        raise ReadmeExampleError(f"{path}:{fence[0]}: code fence is never closed")
    if marker is not None:
        raise ReadmeExampleError(
            f"{path}:{marker[0]}: a readme-example marker must sit directly above a code fence")
    return out


def skip_reason(block: Block) -> str | None:
    """Why `block` does not run here, or None when it runs."""
    if block.marker.skip:
        return block.marker.skip
    missing = []
    for module in block.marker.requires:
        try:
            found = importlib.util.find_spec(module) is not None
        except (ImportError, ValueError):
            found = False
        if not found:
            missing.append(module)
    if missing:
        return f"needs {', '.join(missing)}, which {sys.executable} cannot import"
    return None


def run_block(block: Block, repo: Path, timeout: float = TIMEOUT_S) -> RunResult:
    """Run one example in a private environment and report how it went."""
    source = block.marker.source
    if source and not (repo / source).is_file():
        return RunResult(False, None, f"source={source}: no such file under {repo}")
    with tempfile.TemporaryDirectory(prefix="readme-example-") as tmp:
        base = Path(tmp)
        home, work, scripts = base / "home", base / "work", base / "scripts"
        for d in (home / "var", home / "tmp", work, scripts):
            d.mkdir(parents=True)
        kind = GOVERNED[block.lang]
        script = scripts / ("readme_example.py" if kind == "python" else "readme-example")
        prelude = f'. "$ST_ROOT/{source}"\n' if source else ""
        script.write_text(prelude + block.code, encoding="utf-8")
        env = {
            "PATH": os.pathsep.join([str(Path(sys.executable).parent), str(repo / "bin"),
                                     os.environ.get("PATH", os.defpath)]),
            "HOME": str(home),
            "ST_ROOT": str(repo),
            "ST_VAR": str(home / "var"),
            "TMPDIR": str(home / "tmp"),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "NO_COLOR": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        cmd = [sys.executable, str(script)] if kind == "python" else [kind, "-e", str(script)]
        try:
            proc = subprocess.run(
                cmd, cwd=repo if block.marker.cwd == "repo" else work, env=env,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            partial = (exc.output or b"").decode("utf-8", errors="replace")
            return RunResult(False, None, f"timed out after {timeout:g}s\n{partial}")
        output = proc.stdout.decode("utf-8", errors="replace")
        return RunResult(proc.returncode == 0, proc.returncode, output)


def tracked_readmes(root: Path) -> list[str]:
    """Every README.md that git tracks under `root`, as sorted relative paths."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    proc = subprocess.run(["git", "-C", str(root), "ls-files", "-z"],
                          check=True, capture_output=True, env=env)
    paths = proc.stdout.decode("utf-8", errors="surrogateescape").split("\0")
    return sorted(p for p in paths if p and PurePosixPath(p).name == "README.md")


def _slug(path: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", path).strip("_")


def _example_test(root: Path, block: Block):
    def test(self: unittest.TestCase) -> None:
        reason = skip_reason(block)
        if reason is not None:
            self.skipTest(f"{block.path}:{block.line}: {reason}")
        result = run_block(block, root)
        if not result.ok:
            status = "no exit status" if result.returncode is None else f"exit {result.returncode}"
            self.fail(f"{block.path}:{block.line}: ```{block.lang} example failed ({status})\n"
                      f"--- example ---\n{block.code}--- output ---\n{result.output}")
    test.__doc__ = f"{block.path}:{block.line} (```{block.lang})"
    return test


def _malformed_test(message: str):
    def test(self: unittest.TestCase) -> None:
        self.fail(message)
    return test


def build_test_case(root: Path) -> type[unittest.TestCase]:
    """A TestCase with one test per runnable example in `root`'s README.md files."""
    methods: dict[str, object] = {}
    for rel in tracked_readmes(root):
        path = root / rel
        if not path.is_file():  # tracked but deleted in the working tree
            continue
        try:
            found = extract_blocks(path.read_text(encoding="utf-8"), rel)
        except ReadmeExampleError as exc:
            methods[f"test_{_slug(rel)}_is_well_formed"] = _malformed_test(str(exc))
            continue
        for block in found:
            methods[f"test_{_slug(rel)}_line_{block.line}"] = _example_test(root, block)
    return type("ReadmeExamplesTests", (unittest.TestCase,), methods)


ReadmeExamplesTests = build_test_case(REPO)


def blocks(text: str, path: str = "README.md") -> list[Block]:
    return extract_blocks(textwrap.dedent(text), path)


class ExtractTests(unittest.TestCase):
    def test_governed_blocks_carry_language_line_and_code(self):
        found = blocks("""\
            # Title

            ```sh
            echo one
            ```

            ```python
            print(2)
            ```

            ```json
            {"not": "run"}
            ```
        """)
        self.assertEqual([(b.lang, b.line, b.code) for b in found],
                         [("sh", 3, "echo one\n"), ("python", 7, "print(2)\n")])
        self.assertTrue(all(b.marker == Marker() for b in found))

    def test_longer_and_tilde_fences_hold_inner_backticks(self):
        found = blocks("""\
            ````sh
            cat <<'EOF'
            ```
            EOF
            ````

            ~~~bash
            echo two
            ~~~
        """)
        self.assertEqual([b.lang for b in found], ["sh", "bash"])
        self.assertIn("```", found[0].code)

    def test_an_indented_fence_in_a_list_is_dedented(self):
        found = blocks("1. step\n\n   ```sh\n   echo hi\n   ```\n")
        self.assertEqual(found[0].code, "echo hi\n")

    def test_a_fence_without_a_language_is_an_error(self):
        with self.assertRaisesRegex(ReadmeExampleError, r"README.md:1: .*language"):
            blocks("```\nanything\n```\n")

    def test_an_unclosed_fence_is_an_error(self):
        with self.assertRaisesRegex(ReadmeExampleError, "never closed"):
            blocks("```sh\necho hi\n")


class MarkerTests(unittest.TestCase):
    def test_skip_marker_carries_its_reason(self):
        [b] = blocks("<!-- readme-example: skip: needs a GPU -->\n```sh\nnvidia-smi\n```\n")
        self.assertEqual(b.marker.skip, "needs a GPU")

    def test_options_marker_is_parsed(self):
        [b] = blocks("<!-- readme-example: cwd=repo source=lib/common.sh requires=rdflib,owlrl -->\n"
                     "```sh\ntrue\n```\n")
        self.assertEqual(b.marker, Marker(cwd="repo", source="lib/common.sh", requires=("rdflib", "owlrl")))

    def test_bad_markers_are_errors(self):
        cases = {
            "skip without a reason": "<!-- readme-example: skip: -->",
            "skip without a colon": "<!-- readme-example: skip -->",
            "unknown key": "<!-- readme-example: network=yes -->",
            "bad cwd": "<!-- readme-example: cwd=home -->",
            "not key=value": "<!-- readme-example: cwd -->",
            "repeated key": "<!-- readme-example: cwd=repo cwd=tmp -->",
            "empty marker": "<!-- readme-example: -->",
            "empty requires": "<!-- readme-example: requires= -->",
        }
        for label, marker in cases.items():
            with self.subTest(label), self.assertRaises(ReadmeExampleError):
                blocks(f"{marker}\n```sh\ntrue\n```\n")

    def test_a_marker_not_directly_above_a_fence_is_an_error(self):
        with self.assertRaisesRegex(ReadmeExampleError, "directly above"):
            blocks("<!-- readme-example: skip: why -->\n\n```sh\ntrue\n```\n")

    def test_a_marker_above_a_block_that_never_runs_is_an_error(self):
        with self.assertRaisesRegex(ReadmeExampleError, "not run"):
            blocks("<!-- readme-example: skip: why -->\n```json\n{}\n```\n")


class RunTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        (self.repo / "lib").mkdir()
        (self.repo / "lib" / "helpers.sh").write_text("greet() { echo \"hi $1\"; }\n", encoding="utf-8")
        (self.repo / "marker-file").write_text("", encoding="utf-8")

    def run_one(self, text: str) -> RunResult:
        [b] = blocks(text)
        return run_block(b, self.repo)

    def test_a_working_shell_example_passes(self):
        result = self.run_one("```sh\necho hello\n```\n")
        self.assertTrue(result.ok, result.output)

    def test_a_broken_example_fails_with_its_output(self):
        result = self.run_one("```sh\necho before\nfalse\necho after\n```\n")
        self.assertFalse(result.ok)
        self.assertIn("before", result.output)
        self.assertNotIn("after", result.output)

    def test_a_missing_command_fails(self):
        result = self.run_one("```bash\nno-such-command-anywhere --flag\n```\n")
        self.assertFalse(result.ok)

    def test_a_broken_python_example_fails(self):
        result = self.run_one("```python\nimport no_such_module_anywhere\n```\n")
        self.assertFalse(result.ok)
        self.assertIn("ModuleNotFoundError", result.output)

    def test_a_working_python_example_passes(self):
        self.assertTrue(self.run_one("```py\nassert 1 + 1 == 2\n```\n").ok)

    def test_bash_examples_run_under_bash(self):
        self.assertTrue(self.run_one("```bash\narr=(a b); [[ ${#arr[@]} -eq 2 ]]\n```\n").ok)

    def test_default_cwd_is_a_fresh_directory_not_the_repo(self):
        self.assertTrue(self.run_one("```sh\ntest ! -e marker-file\ntest -z \"$(ls -A)\"\n```\n").ok)

    def test_cwd_repo_runs_from_the_repo_root(self):
        self.assertTrue(self.run_one("<!-- readme-example: cwd=repo -->\n```sh\ntest -e marker-file\n```\n").ok)

    def test_source_loads_a_repo_file_first(self):
        result = self.run_one("<!-- readme-example: source=lib/helpers.sh -->\n```sh\ngreet you\n```\n")
        self.assertTrue(result.ok, result.output)
        self.assertIn("hi you", result.output)

    def test_a_source_file_that_does_not_exist_fails(self):
        result = self.run_one("<!-- readme-example: source=lib/missing.sh -->\n```sh\ntrue\n```\n")
        self.assertFalse(result.ok)
        self.assertIn("lib/missing.sh", result.output)

    def test_home_and_st_var_are_private_to_the_run(self):
        code = (
            "```sh\n"
            f'test "$HOME" != "{Path.home()}"\n'
            'case "$ST_VAR" in "$HOME"/*) ;; *) exit 1 ;; esac\n'
            'test -d "$ST_VAR"\n'
            "touch \"$HOME/written\"\n"
            "```\n"
        )
        result = self.run_one(code)
        self.assertTrue(result.ok, result.output)

    def test_the_caller_environment_does_not_leak_in(self):
        os.environ["README_EXAMPLE_LEAK_PROBE"] = "1"
        self.addCleanup(os.environ.pop, "README_EXAMPLE_LEAK_PROBE", None)
        self.assertTrue(self.run_one('```sh\ntest -z "${README_EXAMPLE_LEAK_PROBE:-}"\n```\n').ok)

    def test_the_gate_interpreter_and_repo_bin_lead_path(self):
        (self.repo / "bin").mkdir()
        tool = self.repo / "bin" / "fake-tool"
        tool.write_text("#!/bin/sh\necho fake-tool-ran\n", encoding="utf-8")
        tool.chmod(0o755)
        code = ("```sh\nfake-tool\n"
                f'test "$(command -v python3)" = "{Path(sys.executable).parent / "python3"}"\n```\n')
        result = self.run_one(code)
        self.assertTrue(result.ok, result.output)
        self.assertIn("fake-tool-ran", result.output)


class SkipTests(unittest.TestCase):
    def test_a_skip_marker_is_the_skip_reason(self):
        [b] = blocks("<!-- readme-example: skip: talks to the network -->\n```sh\ncurl x\n```\n")
        self.assertEqual(skip_reason(b), "talks to the network")

    def test_an_unimportable_requirement_skips_and_names_the_module(self):
        [b] = blocks("<!-- readme-example: requires=json,no_such_module_anywhere -->\n```sh\ntrue\n```\n")
        self.assertIn("no_such_module_anywhere", skip_reason(b))

    def test_importable_requirements_do_not_skip(self):
        [b] = blocks("<!-- readme-example: requires=json -->\n```sh\ntrue\n```\n")
        self.assertIsNone(skip_reason(b))

    def test_an_unmarked_block_runs(self):
        [b] = blocks("```sh\ntrue\n```\n")
        self.assertIsNone(skip_reason(b))


class GeneratedTestsTests(unittest.TestCase):
    """The per-block tests built from a checkout's tracked README.md files."""

    def checkout(self, tree: dict[str, str]) -> Path:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        subprocess.run(["git", "-C", str(root), "init", "-q"], check=True, env=env)
        for rel, body in tree.items():
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text(body, encoding="utf-8")
        subprocess.run(["git", "-C", str(root), "add", "-A"], check=True, env=env)
        return root

    def run_generated(self, root: Path) -> unittest.TestResult:
        case = build_test_case(root)
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(case)
        result = unittest.TestResult()
        suite.run(result)
        return result

    def test_one_test_per_block_named_by_path_and_line(self):
        root = self.checkout({
            "README.md": "# x\n\n```sh\ntrue\n```\n",
            "tools/a/README.md": "```text\nout\n```\n\n```python\nprint(1)\n```\n",
        })
        names = unittest.defaultTestLoader.getTestCaseNames(build_test_case(root))
        self.assertEqual(names, ["test_README_md_line_3", "test_tools_a_README_md_line_5"])

    def test_a_broken_example_fails_naming_its_location(self):
        root = self.checkout({"tools/a/README.md": "```sh\necho before\nfalse\necho after\n```\n"})
        result = self.run_generated(root)
        self.assertEqual((result.testsRun, len(result.failures)), (1, 1))
        message = result.failures[0][1]
        self.assertIn("tools/a/README.md:1", message)
        self.assertIn("before", message)

    def test_a_marked_skip_is_reported_with_location_and_reason(self):
        root = self.checkout({"README.md": "<!-- readme-example: skip: needs a GPU -->\n```sh\nfalse\n```\n"})
        result = self.run_generated(root)
        self.assertEqual([reason for _, reason in result.skipped], ["README.md:2: needs a GPU"])
        self.assertTrue(result.wasSuccessful())

    def test_a_malformed_readme_is_a_failing_test(self):
        root = self.checkout({"README.md": "```\nuntagged\n```\n"})
        names = unittest.defaultTestLoader.getTestCaseNames(build_test_case(root))
        self.assertEqual(names, ["test_README_md_is_well_formed"])
        result = self.run_generated(root)
        self.assertEqual(len(result.failures), 1)
        self.assertIn("language", result.failures[0][1])

    def test_untracked_readmes_are_ignored(self):
        root = self.checkout({"README.md": "```sh\ntrue\n```\n"})
        (root / "other").mkdir()
        (root / "other" / "README.md").write_text("```sh\nfalse\n```\n", encoding="utf-8")
        names = unittest.defaultTestLoader.getTestCaseNames(build_test_case(root))
        self.assertEqual(names, ["test_README_md_line_1"])


if __name__ == "__main__":
    unittest.main()
