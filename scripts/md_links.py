#!/usr/bin/env python3
"""Check the links in the repository's tracked Markdown files.

Checks:
  backlinks   every README.md below the root links back to the root README.md
              (CLAUDE.md, *Artifacts and versioning*)

Only files tracked by git are checked. Paths under a hidden directory, `_tmp/`,
`generated/`, `var/`, `node_modules/` or `.venv/` are skipped. Links inside
fenced code blocks and inline code spans are not links and are ignored.

Usage:
  scripts/md_links.py [--root DIR] backlinks

Exit status: 0 clean, 1 offenders found (each one is listed), 2 the check could
not run (not a git repository, unreadable file); the message names the cause.
"""

from __future__ import annotations

import argparse
import posixpath
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

EXCLUDED_DIRS = frozenset({"_tmp", "generated", "var", "node_modules", ".venv"})

_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_CODE_SPAN_RE = re.compile(r"(`+)(?:(?!\1).)+?\1")
# [text](target "title") and ![alt](target); the text may hold one level of
# nested brackets, the target may be <angle bracketed> and may hold balanced
# parentheses.
_INLINE_LINK_RE = re.compile(
    r"!?\[(?:[^\[\]]|\[[^\[\]]*\])*\]"
    r"\(\s*(<[^<>\n]*>|(?:[^\s()]|\([^\s()]*\))+)"
    r"(?:\s+(?:\"[^\"]*\"|'[^']*'|\([^()]*\)))?\s*\)"
)
_REFERENCE_DEF_RE = re.compile(r"^ {0,3}\[[^\]]+\]:\s*(<[^<>\n]*>|\S+)")


class MdLinksError(Exception):
    """The check cannot run on this tree."""


@dataclass(frozen=True)
class Link:
    line: int
    target: str


def _blank_code_spans(line: str) -> str:
    return _CODE_SPAN_RE.sub(lambda m: " " * len(m.group(0)), line)


def extract_links(text: str) -> list[Link]:
    """Every inline, image and reference-definition link target outside code."""
    links: list[Link] = []
    fence: str | None = None
    for number, raw in enumerate(text.splitlines(), start=1):
        opener = _FENCE_RE.match(raw)
        if fence is not None:
            if opener and opener.group(1)[0] == fence[0] and len(opener.group(1)) >= len(fence):
                fence = None
            continue
        if opener:
            fence = opener.group(1)
            continue
        line = _blank_code_spans(raw)
        found = [m.group(1) for m in _INLINE_LINK_RE.finditer(line)]
        definition = _REFERENCE_DEF_RE.match(line)
        if definition:
            found.append(definition.group(1))
        for target in found:
            if target.startswith("<") and target.endswith(">"):
                target = target[1:-1]
            links.append(Link(number, target))
    return links


def _git_ls_files(root: Path) -> list[str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z"],
            check=True,
            capture_output=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise MdLinksError(f"cannot list tracked files under {root}: {exc}") from exc
    return [p for p in proc.stdout.decode("utf-8").split("\0") if p]


def _is_checked(rel: str) -> bool:
    parts = rel.split("/")
    return not any(part.startswith(".") or part in EXCLUDED_DIRS for part in parts[:-1])


def tracked_markdown(root: Path) -> list[str]:
    """Tracked `*.md` files that the checks cover, repo-relative, sorted."""
    return sorted(rel for rel in _git_ls_files(root) if rel.endswith(".md") and _is_checked(rel))


def _read(root: Path, rel: str) -> str:
    try:
        return (root / rel).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise MdLinksError(f"cannot read {rel}: {exc}") from exc


def resolve(source: str, target: str) -> str | None:
    """The repo-relative path a link in `source` points at, or None if it is not a
    path in this repository (external URL, anchor-only, or outside the root)."""
    path = target.split("#", 1)[0].split("?", 1)[0]
    if not path or re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", path) or path.startswith("//"):
        return None
    if path.startswith("/"):
        joined = path.lstrip("/")
    else:
        joined = posixpath.join(posixpath.dirname(source), path)
    normal = posixpath.normpath(joined)
    if normal == ".." or normal.startswith("../"):
        return None
    return normal


def backlink_target(readme: str) -> str:
    """The relative link from `readme` to the root README.md."""
    depth = readme.count("/")
    return "../" * depth + "README.md"


def missing_backlinks(root: Path) -> list[str]:
    """Sub-READMEs with no link that resolves to the root README.md."""
    missing = []
    for rel in tracked_markdown(root):
        if rel == "README.md" or posixpath.basename(rel) != "README.md":
            continue
        links = extract_links(_read(root, rel))
        if not any(resolve(rel, link.target) == "README.md" for link in links):
            missing.append(rel)
    return missing


def check_backlinks(root: Path) -> int:
    missing = missing_backlinks(root)
    if not missing:
        print("md_links: every sub-README links back to the root README.md")
        return 0
    print(f"md_links: {len(missing)} README(s) lack a back-link to the root README.md:")
    for rel in missing:
        print(f"  {rel} (link to {backlink_target(rel)})")
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--root", type=Path, default=REPO_ROOT, help="repository root (default: this repo)")
    parser.add_argument("check", choices=("backlinks",), help="which check to run")
    args = parser.parse_args(argv)
    try:
        return check_backlinks(args.root)
    except MdLinksError as exc:
        print(f"md_links: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
