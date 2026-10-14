"""`make test` reports each Rust crate as one total, e.g. "PASS tools/repo (590 passed)".

`cargo test --quiet` prints one `test result:` line per test binary (the lib,
each integration test, the doc-tests), and other lines can contain "N passed"
too. The Makefile used to grep every "N passed" and join them with "+", which
printed "PASS tools/repo (467passed+0passed+3passed+... passed)".
scripts/cargo_test_summary.py reads cargo's output and prints the total.
"""

from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "cargo_test_summary.py"


def _load():
    spec = importlib.util.spec_from_file_location("cargo_test_summary", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["cargo_test_summary"] = module
    spec.loader.exec_module(module)
    return module


summary = _load()


def result(passed: int, ignored: int = 0, failed: int = 0, secs: str = "0.03") -> str:
    status = "ok" if failed == 0 else "FAILED"
    return (
        f"test result: {status}. {passed} passed; {failed} failed; {ignored} ignored; "
        f"0 measured; 0 filtered out; finished in {secs}s"
    )


def binary(passed: int, ignored: int = 0, secs: str = "0.03") -> str:
    """One test binary's block as `cargo test --quiet` prints it."""
    total = passed + ignored
    if total == 0:
        return f"\nrunning 0 tests\n\n{result(0)}\n\n"
    dots = "." * total
    return f"\nrunning {total} tests\n{dots}\n{result(passed, ignored, secs=secs)}\n\n"


# tools/repo: the lib (with progress counters), 11 integration-test binaries,
# and the doc-tests, as `cargo test --quiet` printed them.
REPO_LIB = (
    "\nrunning 467 tests\n"
    + ("." * 87 + " 87/467\n")
    + ("." * 87 + " 174/467\n")
    + ("." * 87 + " 261/467\n")
    + ("." * 87 + " 348/467\n")
    + ("." * 87 + " 435/467\n")
    + ("." * 32 + "\n")
    + result(467, secs="41.07")
    + "\n\n"
)
REPO_BINARIES = [0, 3, 3, 21, 7, 11, 4, 21, 12, 10, 31]
REPO_OUTPUT = REPO_LIB + "".join(binary(n) for n in REPO_BINARIES) + binary(0)


class SummarizeTests(unittest.TestCase):
    def test_sums_every_test_binary_of_a_multi_binary_crate(self):
        self.assertEqual(summary.summarize(REPO_OUTPUT), "590 passed")

    def test_lines_that_mention_passed_outside_a_result_line_are_not_counted(self):
        noisy = (
            "   Compiling repo v0.4.0\n"
            "warning: 3 passed checks were skipped\n"
            "health: 12 passed, 0 failed\n" + REPO_OUTPUT
        )
        self.assertEqual(summary.summarize(noisy), "590 passed")

    def test_ignored_tests_are_reported_next_to_the_total(self):
        out = binary(10) + binary(4, ignored=2) + binary(0, ignored=1)
        self.assertEqual(summary.summarize(out), "14 passed, 3 ignored")

    def test_failed_tests_are_never_hidden(self):
        out = binary(10) + "\nrunning 3 tests\n..F\n" + result(2, failed=1) + "\n"
        self.assertEqual(summary.summarize(out), "12 passed, 1 failed")

    def test_no_result_lines_is_an_empty_summary(self):
        self.assertEqual(summary.summarize(""), "")
        self.assertEqual(summary.summarize("   Compiling x v0.1.0\n"), "")

    def test_an_unrecognised_result_line_is_an_error_not_a_guess(self):
        for line in (
            "test result: ok. many passed; 0 failed; 0 ignored",
            "test result: ok. 3 passed",
            "test result: maybe. 3 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out",
        ):
            with self.subTest(line=line), self.assertRaises(summary.SummaryError):
                summary.summarize(binary(5) + line + "\n")


class CliTests(unittest.TestCase):
    def run_script(self, stdin: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPT)],
            input=stdin,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_prints_the_total_for_cargo_output_on_stdin(self):
        proc = self.run_script(REPO_OUTPUT)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "590 passed\n")

    def test_prints_nothing_when_there_is_nothing_to_sum(self):
        proc = self.run_script("")
        self.assertEqual((proc.returncode, proc.stdout), (0, ""))

    def test_an_unrecognised_result_line_exits_nonzero_and_names_it(self):
        proc = self.run_script("test result: ok. 3 passed\n")
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(proc.stdout, "")
        self.assertIn("test result: ok. 3 passed", proc.stderr)


class MakefileTests(unittest.TestCase):
    """The Makefile's rust loop prints the script's summary, not its own grep."""

    def rust_block(self) -> str:
        text = (ROOT / "Makefile").read_text(encoding="utf-8")
        start = text.index('echo "==> test: rust crates')
        return text[start : text.index("\n\t", text.index("done", start))]

    def test_rust_loop_summarizes_with_the_script(self):
        block = self.rust_block()
        self.assertIn("scripts/cargo_test_summary.py", block)
        self.assertNotIn("paste -sd+", block)

    def test_rust_pass_line_renders_as_one_total(self):
        block = self.rust_block()
        echo = re.search(r'echo "  PASS \$\$td([^"]*)"', block)
        self.assertIsNotNone(echo, block)
        # Expand the shell parameter as sh would for sum="590 passed".
        rendered = subprocess.run(
            [
                "sh",
                "-c",
                'td=tools/repo; sum="590 passed"; echo "  PASS $td'
                + echo[1].replace("$$", "$")
                + '"',
            ],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        self.assertEqual(rendered, "  PASS tools/repo (590 passed)\n")


if __name__ == "__main__":
    unittest.main()
