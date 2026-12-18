#!/usr/bin/env python3
"""Check the links in the repository's tracked Markdown files.

Checks:
  backlinks   every README.md below the root links back to the root README.md
              (CLAUDE.md, *Artifacts and versioning*)
  relative    every relative link target is a tracked file, or a directory
              holding one; `#fragment` and `?query` suffixes are stripped, and
              external (scheme:, //host) and anchor-only links are skipped. A
              leading `/` is the repository root.

Only files tracked by git are checked. Paths under a hidden directory, `_tmp/`,
`generated/`, `var/`, `node_modules/` or `.venv/` are skipped, and so are the
directories in EXCLUDED_PATHS, whose Markdown is not repository documentation. `backlinks` also
skips the README of a vendored copy (a directory holding VENDORED.md), which belongs to another repository. Links inside
fenced code blocks and inline code spans are not links and are ignored.

Usage:
  scripts/md_links.py [--root DIR] backlinks
  scripts/md_links.py [--root DIR] relative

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
from urllib.parse import unquote

REPO_ROOT = Path(__file__).resolve().parents[1]

EXCLUDED_DIRS = frozenset({"_tmp", "generated", "var", "node_modules", ".venv"})
# (repo-relative directory, why its Markdown is not checked here)
EXCLUDED_PATHS: tuple[tuple[str, str], ...] = (
    ("tools/govern/site/content",
     "website pages: a leading / is a site URL, not the repository root; the site build checks every one "
     "(tools/govern/site/lib/links.ts, gated by tools/govern/test/site-content.test.ts)"),
    ("tools/govern/test/fixtures",
     "test data read verbatim by the govern tests; its links belong to the document it preserves"),
)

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
# [label]: target; a label starting with ^ is a footnote definition, not a link.
_REFERENCE_DEF_RE = re.compile(r"^ {0,3}\[(?!\^)[^\]]+\]:\s*(<[^<>\n]*>|\S+)")
_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


class MdLinksError(Exception):
    """The check cannot run on this tree."""


@dataclass(frozen=True)
class Link:
    line: int
    target: str


@dataclass(frozen=True)
class BrokenLink:
    source: str
    line: int
    target: str
    reason: str

    def __str__(self) -> str:
        return f"{self.source}:{self.line}: {self.target} ({self.reason})"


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


def _git(root: Path, *args: str) -> bytes:
    try:
        proc = subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)
    except (OSError, subprocess.CalledProcessError) as exc:
        raise MdLinksError(f"cannot list tracked files under {root}: {exc}") from exc
    return proc.stdout


def _git_ls_files(root: Path) -> list[str]:
    """Tracked files, relative to `root`, which must be the top of its checkout.

    A `root` inside some other checkout would make the root README the wrong file
    and judge every sub-README's back-link against it.
    """
    top = _git(root, "rev-parse", "--show-toplevel").decode("utf-8").strip()
    if Path(top).resolve() != root.resolve():
        raise MdLinksError(f"{root} is not the top of a git checkout (the checkout around it is {top})")
    return [p for p in _git(root, "ls-files", "-z").decode("utf-8").split("\0") if p]


def _is_checked(rel: str) -> bool:
    parts = rel.split("/")
    if any(rel.startswith(prefix + "/") for prefix, _ in EXCLUDED_PATHS):
        return False
    return not any(part.startswith(".") or part in EXCLUDED_DIRS for part in parts[:-1])


def checked_markdown(tracked: list[str]) -> list[str]:
    """The tracked `*.md` files that the checks cover, repo-relative, sorted."""
    return sorted(rel for rel in tracked if rel.endswith(".md") and _is_checked(rel))


def _read(root: Path, rel: str) -> str:
    try:
        return (root / rel).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise MdLinksError(f"cannot read {rel}: {exc}") from exc


def local_path(target: str) -> str | None:
    """The path part of a link target that points into the repository, or None for
    an external link (`scheme:`, `//host`) or an anchor-only one (`#section`)."""
    path = target.split("#", 1)[0].split("?", 1)[0]
    if not path or _SCHEME_RE.match(path) or path.startswith("//"):
        return None
    return path


def resolve(source: str, path: str) -> str | None:
    """The repo-relative, normalized path that `path` (a `local_path`) in the file
    `source` points at, or None when it climbs out of the repository root."""
    if path.startswith("/"):
        joined = path.lstrip("/")
    else:
        joined = posixpath.join(posixpath.dirname(source), path)
    normal = posixpath.normpath(unquote(joined))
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
    tracked = _git_ls_files(root)
    # A vendored copy (its directory holds VENDORED.md) is another repository's README: it cannot link here.
    vendored = {posixpath.dirname(rel) for rel in tracked if posixpath.basename(rel) == "VENDORED.md"}
    for rel in checked_markdown(tracked):
        if rel == "README.md" or posixpath.basename(rel) != "README.md" or posixpath.dirname(rel) in vendored:
            continue
        paths = (local_path(link.target) for link in extract_links(_read(root, rel)))
        if not any(path is not None and resolve(rel, path) == "README.md" for path in paths):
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


def _tracked_paths(tracked: list[str]) -> set[str]:
    """Every tracked file plus every directory that holds one ('.' is the root)."""
    paths = {"."}
    for rel in tracked:
        paths.add(rel)
        parent = posixpath.dirname(rel)
        while parent:
            paths.add(parent)
            parent = posixpath.dirname(parent)
    return paths


def broken_links(root: Path) -> list[BrokenLink]:
    """Relative links in the checked Markdown whose target is not tracked."""
    tracked = _git_ls_files(root)
    known = _tracked_paths(tracked)
    broken = []
    for rel in checked_markdown(tracked):
        for link in extract_links(_read(root, rel)):
            path = local_path(link.target)
            if path is None:
                continue
            target = resolve(rel, path)
            if target is None:
                reason = "outside the repository"
            elif not (root / target).exists():
                reason = "does not exist"
            elif target not in known:
                reason = "not tracked by git"
            else:
                continue
            broken.append(BrokenLink(rel, link.line, link.target, reason))
    return broken


def check_relative(root: Path) -> int:
    broken = broken_links(root)
    if not broken:
        print("md_links: every relative link in the tracked Markdown resolves")
        return 0
    print(f"md_links: {len(broken)} broken relative link(s):")
    for item in broken:
        print(f"  {item}")
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--root", type=Path, default=REPO_ROOT, help="repository root (default: this repo)")
    parser.add_argument("check", choices=("backlinks", "relative"), help="which check to run")
    args = parser.parse_args(argv)
    try:
        if args.check == "relative":
            return check_relative(args.root)
        return check_backlinks(args.root)
    except MdLinksError as exc:
        print(f"md_links: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
