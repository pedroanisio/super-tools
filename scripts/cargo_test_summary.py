#!/usr/bin/env python3
"""Total a crate's `cargo test` output into one summary, for `make test`.

`cargo test` runs one test binary per target (the lib, each integration test,
the doc-tests) and prints one line per binary:

  test result: ok. 467 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 41.07s

Only those lines are counted. The totals are printed as "N passed", followed
by ", K ignored" and ", F failed" when they are non-zero:

  590 passed
  14 passed, 3 ignored

Usage:
  cargo test --quiet 2>&1 | scripts/cargo_test_summary.py

Exit status: 0 with the summary on stdout (empty when the output has no result
lines); 1 when a line starts like a result line but does not have its shape, so
a change in cargo's format is reported instead of counted wrongly.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass

RESULT_PREFIX = "test result:"
RESULT_RE = re.compile(
    r"^test result: (?:ok|FAILED)\. (\d+) passed; (\d+) failed; (\d+) ignored; "
    r"\d+ measured; \d+ filtered out(?:; finished in \S+)?\s*$"
)


class SummaryError(ValueError):
    """A `test result:` line that does not have the shape cargo prints."""


@dataclass(frozen=True)
class Totals:
    passed: int = 0
    failed: int = 0
    ignored: int = 0


def totals(text: str) -> Totals | None:
    """The sums over every result line, or None when there is none."""
    passed = failed = ignored = 0
    seen = False
    for line in text.splitlines():
        if not line.startswith(RESULT_PREFIX):
            continue
        m = RESULT_RE.match(line)
        if m is None:
            raise SummaryError(f"unrecognised cargo result line: {line!r}")
        passed += int(m[1])
        failed += int(m[2])
        ignored += int(m[3])
        seen = True
    return Totals(passed, failed, ignored) if seen else None


def summarize(text: str) -> str:
    t = totals(text)
    if t is None:
        return ""
    parts = [f"{t.passed} passed"]
    if t.ignored:
        parts.append(f"{t.ignored} ignored")
    if t.failed:
        parts.append(f"{t.failed} failed")
    return ", ".join(parts)


def main() -> int:
    try:
        line = summarize(sys.stdin.read())
    except SummaryError as exc:
        print(f"cargo_test_summary: {exc}", file=sys.stderr)
        return 1
    if line:
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
