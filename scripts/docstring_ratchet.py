#!/usr/bin/env python3
"""Hold docstring coverage at or above a committed floor (make conform).

Coverage is the share of public modules, classes and functions that carry a
non-empty docstring, measured per package: super_tools/ and each tools/<name>
with tracked Python files. Test code (test_*.py, *_test.py, conftest.py and
anything under a tests/ directory) is not measured.

Public means the name does not start with an underscore. Dunder methods,
private modules (_impl.py), members of private classes and functions defined
inside functions are not counted. Definitions under module- or class-level
if/try/with blocks are.

The floors live in scripts/docstring_floors.json:

  {"schema_version": "1.0.0", "floors": {"super_tools": 87.5, ...}}

Each floor is a percentage with at most two decimals; measured coverage is
floored to two decimals before it is compared. The check fails when a package
is below its floor, when it is above its floor (raise the floor so the gain is
kept: run with --update), when a package has no floor, and when a floor names a
package that no longer exists.

Usage:
  scripts/docstring_ratchet.py [--root DIR] [--floors FILE] [--update] [--missing]

  --update   rewrite the floors file to the measured coverage. It refuses, and
             changes nothing, while any package is below its floor.
  --missing  also print every undocumented public object as path:line: kind name.

Exit status: 0 every package sits at its floor, 1 at least one problem, 2 the
floors file or the sources cannot be read.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

REPO_ROOT = Path(__file__).resolve().parents[1]
FLOORS_REL = "scripts/docstring_floors.json"
SCHEMA_VERSION = "1.0.0"
SCHEMA_MAJOR = 1
SEMVER_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")


class RatchetError(Exception):
    """The sources or the floors file cannot be read."""


@dataclass(frozen=True)
class FileCount:
    documented: int
    total: int
    missing: tuple[str, ...]


@dataclass(frozen=True)
class PackageStats:
    name: str
    documented: int
    total: int
    missing: tuple[str, ...]

    @property
    def basis_points(self) -> int:
        """Coverage in hundredths of a percent, rounded down."""
        return 10000 if self.total == 0 else self.documented * 10000 // self.total

    @property
    def percent(self) -> float:
        """Coverage as a percentage with two decimals, rounded down."""
        return self.basis_points / 100


def _is_private(name: str) -> bool:
    return name.startswith("_")


def _is_private_module(path: str) -> bool:
    stem = PurePosixPath(path).stem
    return stem.startswith("_") and not (stem.startswith("__") and stem.endswith("__"))


def _documented(node: ast.AST) -> bool:
    doc = ast.get_docstring(node)
    return bool(doc and doc.strip())


def count_source(source: str, path: str) -> FileCount:
    """Documented and total public objects in one module's source."""
    if _is_private_module(path):
        return FileCount(0, 0, ())
    try:
        tree = ast.parse(source, filename=path)
    except SyntaxError as exc:
        raise RatchetError(f"{path}:{exc.lineno}: cannot parse: {exc.msg}") from exc

    documented = 0
    missing: list[str] = []

    def record(node: ast.AST, line: int, label: str) -> None:
        nonlocal documented
        if _documented(node):
            documented += 1
        else:
            missing.append(f"{path}:{line}: {label}")

    def visit(body: list[ast.stmt], prefix: str) -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if not _is_private(node.name):
                    record(node, node.lineno, f"def {prefix}{node.name}")
            elif isinstance(node, ast.ClassDef):
                if not _is_private(node.name):
                    record(node, node.lineno, f"class {prefix}{node.name}")
                    visit(node.body, f"{prefix}{node.name}.")
            elif isinstance(node, ast.If):
                visit(node.body, prefix)
                visit(node.orelse, prefix)
            elif isinstance(node, (ast.Try, ast.TryStar)):
                visit(node.body, prefix)
                for handler in node.handlers:
                    visit(handler.body, prefix)
                visit(node.orelse, prefix)
                visit(node.finalbody, prefix)
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                visit(node.body, prefix)

    record(tree, 1, "module")
    visit(tree.body, "")
    return FileCount(documented, len(missing) + documented, tuple(missing))


def package_of(path: str) -> str | None:
    """The measured package a tracked path belongs to, or None."""
    parts = PurePosixPath(path).parts
    if not path.endswith(".py"):
        return None
    name = parts[-1]
    if name.startswith("test_") or name.endswith("_test.py") or name == "conftest.py":
        return None
    if "tests" in parts[:-1]:
        return None
    if parts[0] == "super_tools":
        return "super_tools"
    if parts[0] == "tools" and len(parts) >= 3:
        return f"tools/{parts[1]}"
    return None


def _tracked_files(root: Path) -> list[str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z"], check=True, capture_output=True
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        detail = (getattr(exc, "stderr", b"") or b"").decode(errors="replace").strip()
        raise RatchetError(f"cannot list tracked files under {root}: {detail or exc}") from exc
    return [p for p in proc.stdout.decode("utf-8", errors="surrogateescape").split("\0") if p]


def measure(root: Path) -> dict[str, PackageStats]:
    """Docstring coverage of every measured package under `root`."""
    by_package: dict[str, list[FileCount]] = {}
    for rel in sorted(_tracked_files(root)):
        package = package_of(rel)
        if package is None:
            continue
        path = root / rel
        if not path.is_file():  # tracked but deleted in the working tree
            continue
        try:
            source = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise RatchetError(f"{rel}: cannot read: {exc}") from exc
        by_package.setdefault(package, []).append(count_source(source, rel))
    return {
        name: PackageStats(
            name,
            sum(c.documented for c in counts),
            sum(c.total for c in counts),
            tuple(m for c in counts for m in c.missing),
        )
        for name, counts in sorted(by_package.items())
    }


def load_floors(path: Path) -> dict[str, int]:
    """The floors in `path`, in basis points, after validating the file."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RatchetError(f"{path}: cannot read: {exc}") from exc
    if not isinstance(data, dict):
        raise RatchetError(f"{path}: expected a JSON object")
    unknown = sorted(set(data) - {"schema_version", "floors"})
    if unknown:
        raise RatchetError(f"{path}: unknown field(s): {', '.join(unknown)}")
    version = data.get("schema_version")
    m = SEMVER_RE.match(version) if isinstance(version, str) else None
    if m is None:
        raise RatchetError(f"{path}: schema_version must be a major.minor.patch string")
    if int(m.group(1)) != SCHEMA_MAJOR:
        raise RatchetError(f"{path}: schema_version {version} is not {SCHEMA_MAJOR}.x.y")
    floors = data.get("floors")
    if not isinstance(floors, dict):
        raise RatchetError(f"{path}: floors must be an object of package -> percentage")
    out: dict[str, int] = {}
    for name, value in floors.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise RatchetError(f"{path}: floor for {name} must be a number")
        if not 0 <= value <= 100:
            raise RatchetError(f"{path}: floor for {name} must be between 0 and 100")
        bp = round(value * 100)
        if abs(value * 100 - bp) > 1e-6:
            raise RatchetError(f"{path}: floor for {name} has more than two decimals")
        out[name] = bp
    return out


def write_floors(path: Path, measured: dict[str, PackageStats]) -> None:
    """Write the measured coverage of every package as its floor."""
    payload = {
        "schema_version": SCHEMA_VERSION,
        "floors": {name: stats.percent for name, stats in sorted(measured.items())},
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _pct(bp: int) -> str:
    return f"{bp / 100:.2f}%"


def compare(measured: dict[str, PackageStats], floors: dict[str, int]) -> tuple[list[str], list[str]]:
    """(packages below their floor, every other mismatch), as messages."""
    below: list[str] = []
    other: list[str] = []
    for name, stats in measured.items():
        detail = f"{stats.documented}/{stats.total} public objects documented"
        if name not in floors:
            other.append(f"{name}: no floor in {FLOORS_REL} ({_pct(stats.basis_points)}, {detail}); "
                         "add it with --update")
        elif stats.basis_points < floors[name]:
            below.append(f"{name}: coverage {_pct(stats.basis_points)} is below its floor "
                         f"{_pct(floors[name])} ({detail}); document what --missing lists")
        elif stats.basis_points > floors[name]:
            other.append(f"{name}: coverage {_pct(stats.basis_points)} is above its floor "
                         f"{_pct(floors[name])}; raise its floor to keep the gain (run with --update)")
    for name in sorted(set(floors) - set(measured)):
        other.append(f"{name}: has a floor in {FLOORS_REL} but no measured Python files; "
                     "drop it with --update")
    return below, other


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--root", type=Path, default=REPO_ROOT, help="repository root")
    parser.add_argument("--floors", type=Path, help=f"floors file (default: ROOT/{FLOORS_REL})")
    parser.add_argument("--update", action="store_true", help="raise the floors to the measured coverage")
    parser.add_argument("--missing", action="store_true", help="print every undocumented public object")
    args = parser.parse_args(argv)
    floors_path = args.floors or args.root / FLOORS_REL

    try:
        measured = measure(args.root)
        floors = load_floors(floors_path) if floors_path.exists() or not args.update else {}
    except RatchetError as exc:
        print(f"docstring_ratchet: {exc}", file=sys.stderr)
        return 2

    if args.missing:
        for stats in measured.values():
            for item in stats.missing:
                print(item)

    below, other = compare(measured, floors)
    if args.update:
        if below:
            for message in below:
                print(message, file=sys.stderr)
            print("docstring_ratchet: --update never lowers a floor; nothing written", file=sys.stderr)
            return 1
        write_floors(floors_path, measured)
        print(f"docstring_ratchet: wrote {floors_path}")
        return 0

    problems = below + other
    for message in problems:
        print(message, file=sys.stderr)
    if problems:
        print(f"docstring_ratchet: {len(problems)} problem(s)", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
