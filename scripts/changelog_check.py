#!/usr/bin/env python3
"""Check that every tracked CHANGELOG.md is well formed (make conform).

A changelog follows Keep a Changelog. Every level-2 heading outside fenced code
is a version section, and only these two forms are accepted:

  ## [Unreleased]                 optional, and only as the first section
  ## [x.y.z] - YYYY-MM-DD         a semver 2.0.0 version and a calendar date

Released sections run newest first by semver precedence, with no duplicates and
no date later than the section above it. When the changelog's directory holds a
manifest that declares a version (Cargo.toml [package], package.json,
pyproject.toml [project] or [tool.poetry]), the newest released section must
carry that version: a release bump without its changelog entry fails here.

Usage:
  scripts/changelog_check.py [--root DIR]

Exit status: 0 every changelog is well formed, 1 at least one problem (each is
printed as path:line: message), 2 the tracked files cannot be listed.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

# semver.org's reference pattern for a semver 2.0.0 version string.
SEMVER_RE = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-((?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*)(?:\.(?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*))*))?"
    r"(?:\+([0-9a-zA-Z-]+(?:\.[0-9a-zA-Z-]+)*))?$"
)
UNRELEASED_RE = re.compile(r"^## \[Unreleased\]$")
RELEASE_RE = re.compile(r"^## \[([^\]]+)\] - (\d{4}-\d{2}-\d{2})$")
FENCE_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")
EXPECTED_FORMS = "`## [Unreleased]` or `## [x.y.z] - YYYY-MM-DD`"


class ChangelogCheckError(Exception):
    """The set of changelogs to check cannot be determined."""


@dataclass(frozen=True)
class Semver:
    major: int
    minor: int
    patch: int
    prerelease: tuple[str, ...]

    def key(self) -> tuple:
        """Sort key implementing semver 2.0.0 precedence (build metadata ignored)."""
        if not self.prerelease:
            pre: tuple = (1,)
        else:
            pre = (0, *((0, int(p), "") if p.isdigit() else (1, 0, p) for p in self.prerelease))
        return (self.major, self.minor, self.patch, pre)


def parse_semver(text: str) -> Semver | None:
    """The version `text` names, or None when it is not semver 2.0.0."""
    m = SEMVER_RE.match(text)
    if not m:
        return None
    pre = tuple(m.group(4).split(".")) if m.group(4) else ()
    return Semver(int(m.group(1)), int(m.group(2)), int(m.group(3)), pre)


@dataclass(frozen=True)
class Problem:
    path: str
    line: int
    message: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.message}"


@dataclass(frozen=True)
class Release:
    line: int
    text: str
    version: Semver
    date: dt.date


def _headings(text: str) -> list[tuple[int, str]]:
    """(line number, text) of every level-2 heading outside fenced code."""
    out: list[tuple[int, str]] = []
    fence: str | None = None
    for no, line in enumerate(text.splitlines(), start=1):
        m = FENCE_RE.match(line)
        if m:
            marker = m.group(1)
            if fence is None:
                fence = marker
            elif marker[0] == fence[0] and len(marker) >= len(fence) and not line.strip()[len(marker):]:
                fence = None
            continue
        if fence is None and line.startswith("## "):
            out.append((no, line.rstrip()))
    return out


def declared_versions(directory: Path) -> tuple[list[tuple[str, str]], list[str]]:
    """([(manifest name, version)], [errors]) for the manifests in `directory`."""
    found: list[tuple[str, str]] = []
    errors: list[str] = []
    for name in ("Cargo.toml", "package.json", "pyproject.toml"):
        path = directory / name
        if not path.is_file():
            continue
        try:
            raw = path.read_text(encoding="utf-8")
            data = json.loads(raw) if name == "package.json" else tomllib.loads(raw)
        except (OSError, ValueError) as exc:
            errors.append(f"cannot read {name}: {exc}")
            continue
        if name == "Cargo.toml":
            candidates = [data.get("package", {}).get("version")]
        elif name == "package.json":
            candidates = [data.get("version")]
        else:
            candidates = [
                data.get("project", {}).get("version"),
                data.get("tool", {}).get("poetry", {}).get("version"),
            ]
        # A non-string version (Cargo `version.workspace = true`) or an absent one
        # (pyproject `dynamic = ["version"]`) is declared elsewhere: nothing to match.
        version = next((v for v in candidates if isinstance(v, str)), None)
        if version is not None:
            found.append((name, version))
    return found, errors


def check_changelog(path: Path, display: str | None = None) -> list[Problem]:
    """Every problem in the changelog at `path` (an empty list when it is well formed)."""
    shown = display or str(path)
    problems: list[Problem] = []

    def add(line: int, message: str) -> None:
        problems.append(Problem(shown, line, message))

    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return [Problem(shown, 1, f"cannot read: {exc}")]

    releases: list[Release] = []
    sections = 0
    for index, (no, heading) in enumerate(_headings(text)):
        if UNRELEASED_RE.match(heading):
            sections += 1
            if index != 0:
                add(no, "`## [Unreleased]` must be the first section, and appear once")
            continue
        m = RELEASE_RE.match(heading)
        if not m:
            add(no, f"malformed version heading {heading!r}; expected {EXPECTED_FORMS}")
            continue
        sections += 1
        version = parse_semver(m.group(1))
        if version is None:
            add(no, f"{m.group(1)!r} is not a semver 2.0.0 version")
        try:
            date = dt.date.fromisoformat(m.group(2))
        except ValueError:
            add(no, f"{m.group(2)} is not a calendar date")
            date = None
        if version is not None and date is not None:
            releases.append(Release(no, m.group(1), version, date))

    if sections == 0:
        add(1, f"no version sections; expected {EXPECTED_FORMS} headings")

    for newer, older in zip(releases, releases[1:]):
        if newer.version.key() == older.version.key():
            add(older.line, f"duplicate version {older.text} (also at line {newer.line})")
        elif newer.version.key() < older.version.key():
            add(older.line, f"{older.text} is above {newer.text} (line {newer.line}); "
                            "sections must run newest first")
        if older.date > newer.date:
            add(older.line, f"{older.text} is dated after {newer.text} (line {newer.line}), "
                            "which sits above it")

    declared, errors = declared_versions(path.parent)
    for error in errors:
        add(1, error)
    for manifest, version in declared:
        if not releases:
            add(1, f"{manifest} declares {version} but there is no released section to match it")
        elif releases[0].text != version:
            add(releases[0].line, f"{manifest} declares {version} but the newest released section "
                                  f"is {releases[0].text}")
    return problems


def tracked_changelogs(root: Path) -> list[str]:
    """Repo-relative paths of every tracked file named CHANGELOG.md."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z"], check=True, capture_output=True
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        detail = (getattr(exc, "stderr", b"") or b"").decode(errors="replace").strip()
        raise ChangelogCheckError(f"cannot list tracked files under {root}: {detail or exc}") from exc
    paths = proc.stdout.decode("utf-8", errors="surrogateescape").split("\0")
    return sorted(p for p in paths if p == "CHANGELOG.md" or p.endswith("/CHANGELOG.md"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--root", type=Path, default=REPO_ROOT, help="repository root")
    args = parser.parse_args(argv)
    try:
        changelogs = tracked_changelogs(args.root)
    except ChangelogCheckError as exc:
        print(f"changelog_check: {exc}", file=sys.stderr)
        return 2
    problems = [p for rel in changelogs for p in check_changelog(args.root / rel, rel)]
    for problem in problems:
        print(problem, file=sys.stderr)
    if problems:
        print(f"changelog_check: {len(problems)} problem(s) in tracked CHANGELOG.md files",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
