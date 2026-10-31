#!/usr/bin/env python3
"""Regenerate, or check, the generated blocks of the root README.md.

Each block sits between two marker lines (see `begin_marker`/`end_marker`) and
is derived from the repository itself, never written by hand:

  tree          the tracked top-level entries (`git ls-files`), each with the
                one-line description TREE_DESCRIPTIONS gives it
  tools         one row per tracked tool in bin/, summary and needs from its manpage
  make-targets  the `## target: description` comments in the Makefile

Usage:
  scripts/readme_sync.py [--root DIR]           rewrite README.md   (make docs)
  scripts/readme_sync.py [--root DIR] --check   fail if it is stale (make conform)

Exit status: 0 current/written, 1 stale (--check), 2 the repo cannot be
rendered (an undescribed top-level entry, a tool without a summary, a missing
marker, ...); the message names the cause.
"""

from __future__ import annotations

import argparse
import difflib
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from super_tools.registry import get_tool  # noqa: E402
from super_tools.types import ToolSpec  # noqa: E402

TREE_ROOT_LABEL = "super-tools/"

# One line per tracked top-level entry, in display order. A new top-level entry
# fails the check until it is described here; a removed one fails until its line
# is deleted.
TREE_DESCRIPTIONS: dict[str, str] = {
    "bin/": "everything here is on PATH — each entry is one tool",
    "tools/": "source for multi-file tools; bin/<name> launches them",
    "lib/": "shared shell helpers (common.sh: logging, var/ paths, run ids)",
    "super_tools/": "Python API for discovering and running tools",
    "tests/": "repo unittest suite (make test)",
    "scripts/": "repo maintenance scripts (readme_sync.py: make docs; md_links.py, changelog_check.py, docstring_ratchet.py: make conform; govern_architecture.py: the govern architecture frame)",
    "docs/": "design notes and shared JSON schemas",
    "generated/": "output that tools and agents produce and the repo keeps (dir 700, files 600), e.g. the govern architecture frame",
    "frontend/": "Flask web app for document vaults (see frontend/README.md)",
    "var/": "ALL ephemeral output — git-ignored, never committed",
    "_ingest_bin/": "landing zone: raw drops awaiting refactor into tools",
    "Makefile": "the gate: make check; make help lists every target",
    "setup.sh": "optional contributor setup; --path-only adds bin/ without the test venv",
    "requirements-dev.txt": "test dependencies of the gate; setup.sh installs them",
    "README.md": "this file",
    "CLAUDE.md": "binding rules for agents and contributors",
}

BLOCKS = ("tree", "tools", "make-targets")
MAKE_DOC_RE = re.compile(r"^## ([a-z][a-z0-9-]*): (\S.*)$")


class ReadmeSyncError(Exception):
    """The README cannot be rendered from the repo as it stands."""


def begin_marker(name: str) -> str:
    return f"<!-- BEGIN GENERATED: {name} (make docs; do not edit by hand) -->"


def end_marker(name: str) -> str:
    return f"<!-- END GENERATED: {name} -->"


def _git(root: Path, *args: str) -> bytes:
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), *args],
            check=True,
            capture_output=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        detail = getattr(exc, "stderr", b"") or b""
        raise ReadmeSyncError(
            f"cannot list tracked files under {root}: {detail.decode(errors='replace').strip() or exc}"
        ) from exc
    return proc.stdout


def _git_ls_files(root: Path) -> list[str]:
    """Tracked paths of the checkout whose top directory is `root`.

    A `root` inside some other checkout (not its top) is an error: `git ls-files`
    would list that checkout's files relative to `root` and render a wrong tree.
    """
    top = _git(root, "rev-parse", "--show-toplevel").decode("utf-8", errors="surrogateescape").strip()
    if Path(top).resolve() != root.resolve():
        raise ReadmeSyncError(f"{root} is not the top of a git checkout (the checkout around it is {top})")
    out = _git(root, "ls-files", "-z")
    return [p for p in out.decode("utf-8", errors="surrogateescape").split("\0") if p]


def top_level_entries(root: Path) -> list[str]:
    """Tracked top-level entries, directories suffixed with '/', dotfiles excluded."""
    entries: set[str] = set()
    for path in _git_ls_files(root):
        head, sep, _ = path.partition("/")
        if head.startswith("."):
            continue
        entries.add(head + "/" if sep else head)
    return sorted(entries)


def render_tree(entries: list[str], descriptions: dict[str, str]) -> str:
    present = set(entries)
    undescribed = sorted(present - descriptions.keys())
    if undescribed:
        raise ReadmeSyncError(
            "top-level entries with no description in TREE_DESCRIPTIONS "
            f"(scripts/readme_sync.py): {', '.join(undescribed)}"
        )
    gone = [e for e in descriptions if e not in present]
    if gone:
        raise ReadmeSyncError(
            f"TREE_DESCRIPTIONS describes entries that are not tracked: {', '.join(gone)}"
        )
    width = max(len(e) for e in descriptions) + 2
    lines = ["```text", TREE_ROOT_LABEL]
    lines += [f"  {e.ljust(width)}# {d}" for e, d in descriptions.items()]
    lines.append("```")
    return "\n".join(lines)


def render_tools(specs: dict[str, ToolSpec]) -> str:
    if not specs:
        raise ReadmeSyncError("no tools found in bin/")
    rows = ["| tool | summary | needs |", "| --- | --- | --- |"]
    for name in sorted(specs):
        spec = specs[name]
        if spec.name != name:
            raise ReadmeSyncError(
                f"bin/{name}: its manpage NAME line names `{spec.name}`, not `{name}`"
            )
        summary = spec.summary.strip()
        if not summary:
            raise ReadmeSyncError(
                f"bin/{name}: manpage NAME line has no summary (`{name} — summary`)"
            )
        rows.append(f"| `{name}` | {summary.replace('|', chr(92) + '|')} | {spec.needs.replace('|', chr(92) + '|')} |")
    return "\n".join(rows)


def render_make_targets(makefile_text: str) -> str:
    docs = [m.groups() for line in makefile_text.splitlines() if (m := MAKE_DOC_RE.match(line))]
    if not docs:
        raise ReadmeSyncError("the Makefile has no `## target: description` comments")
    rows = ["| target | what it does |", "| --- | --- |"]
    rows += [f"| `make {t}` | {d.replace('|', chr(92) + '|')} |" for t, d in docs]
    return "\n".join(rows)


def replace_block(text: str, name: str, body: str) -> str:
    begin, end = begin_marker(name), end_marker(name)
    nb, ne = text.count(begin), text.count(end)
    if nb != 1 or ne != 1:
        raise ReadmeSyncError(
            f"README.md must hold exactly one `{name}` block "
            f"(found {nb} begin and {ne} end markers)"
        )
    start = text.index(begin) + len(begin)
    stop = text.index(end)
    if stop < start:
        raise ReadmeSyncError(f"README.md: the `{name}` end marker precedes its begin marker")
    return text[:start] + "\n" + body.strip("\n") + "\n" + text[stop:]


def tracked_tools(root: Path, tracked: list[str]) -> dict[str, ToolSpec]:
    """Spec of every tracked bin/<name>, keyed by file name (untracked tools are local)."""
    names = sorted(p[len("bin/"):] for p in tracked if p.startswith("bin/") and p.count("/") == 1)
    specs: dict[str, ToolSpec] = {}
    for name in names:
        try:
            specs[name] = get_tool(name, root=root).spec
        except KeyError as exc:
            raise ReadmeSyncError(f"bin/{name} is tracked but not an executable file") from exc
    return specs


def expected_readme(root: Path, text: str, descriptions: dict[str, str] = TREE_DESCRIPTIONS) -> str:
    tracked = _git_ls_files(root)
    makefile = root / "Makefile"
    if not makefile.is_file():
        raise ReadmeSyncError(f"no Makefile at {makefile}")
    bodies = {
        "tree": render_tree(top_level_entries(root), descriptions),
        "tools": render_tools(tracked_tools(root, tracked)),
        "make-targets": render_make_targets(makefile.read_text(encoding="utf-8")),
    }
    for name in BLOCKS:
        text = replace_block(text, name, bodies[name])
    return text


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--root", type=Path, default=REPO_ROOT, help="repository root")
    parser.add_argument("--check", action="store_true", help="fail if README.md is stale")
    args = parser.parse_args(argv)
    readme = args.root / "README.md"
    try:
        current = readme.read_text(encoding="utf-8")
        expected = expected_readme(args.root, current)
    except (OSError, ReadmeSyncError) as exc:
        print(f"readme_sync: {exc}", file=sys.stderr)
        return 2
    if current == expected:
        return 0
    if args.check:
        diff = difflib.unified_diff(
            current.splitlines(keepends=True),
            expected.splitlines(keepends=True),
            "README.md (committed)",
            "README.md (generated)",
        )
        sys.stderr.write("".join(diff))
        print("readme_sync: README.md is stale — run `make docs` and commit it", file=sys.stderr)
        return 1
    readme.write_text(expected, encoding="utf-8")
    print(f"readme_sync: wrote {readme}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
