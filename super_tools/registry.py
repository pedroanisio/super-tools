from __future__ import annotations

import re
import os
from pathlib import Path

from .subprocess_runner import CliTool
from .types import ToolSpec

SECTION_RE = re.compile(r"^[A-Z][A-Z ]+$")
START_RE = re.compile(r"MANPAGE\s*>>>")
END_RE = re.compile(r"MANPAGE\s*<<<")


def default_root() -> Path:
    return Path(__file__).resolve().parents[1]


def discover_tools(*, root: str | Path | None = None) -> list[ToolSpec]:
    repo = Path(root) if root is not None else default_root()
    bin_dir = repo / "bin"
    specs: list[ToolSpec] = []
    if not bin_dir.is_dir():
        return specs

    for entry in sorted(bin_dir.iterdir(), key=lambda p: p.name):
        if not _is_executable_file(entry):
            continue
        specs.append(_spec_from_tool(repo, entry.name))
    return specs


def get_tool(name: str, *, root: str | Path | None = None) -> CliTool:
    repo = Path(root) if root is not None else default_root()
    tool_path = repo / "bin" / name
    if not _is_executable_file(tool_path):
        raise KeyError(f"unknown super-tool: {name}")
    return CliTool(_spec_from_tool(repo, name))


def run_tool(
    name: str,
    *args: object,
    root: str | Path | None = None,
    options: dict[str, object] | None = None,
    **kwargs: object,
):
    return get_tool(name, root=root).run(*args, options=options, **kwargs)


def _spec_from_tool(root: Path, name: str) -> ToolSpec:
    manpage_path = _find_manpage(root, name)
    sections = _parse_sections(_manpage_text(manpage_path)) if manpage_path else {}
    title = _first_line(sections.get("NAME", ()))
    parsed_name, summary = _parse_name_line(title, fallback=name)
    synopsis = "\n".join(sections.get("SYNOPSIS", ())).strip()
    description = "\n".join(sections.get("DESCRIPTION", ())).strip()
    keywords = tuple(" ".join(sections.get("KEYWORDS", ())).split())
    return ToolSpec(
        name=parsed_name,
        summary=summary,
        synopsis=synopsis,
        description=description,
        keywords=keywords,
        needs=" ".join(line.strip() for line in sections.get("NEEDS", ()) if line.strip()),
        root=root,
        manpage_path=manpage_path,
    )


def _is_executable_file(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def _find_manpage(root: Path, name: str) -> Path | None:
    candidates = (
        root / "bin" / name,
        root / "tools" / name / "main.py",
        root / "tools" / name / "index.mjs",
        root / "tools" / name / "src" / "main.rs",
    )
    for path in candidates:
        if path.is_file() and START_RE.search(path.read_text(encoding="utf-8", errors="replace")):
            return path
    return None


def _manpage_text(path: Path) -> list[str]:
    lines: list[str] = []
    in_block = False
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if START_RE.search(raw) and not in_block:
            in_block = True
            continue
        if in_block and END_RE.search(raw):
            break
        if in_block:
            lines.append(_strip_comment_leader(raw).rstrip())
    return lines


def _strip_comment_leader(line: str) -> str:
    return re.sub(r"^\s*(#|//|--|;|\*)\s?", "", line)


def _parse_sections(lines: list[str]) -> dict[str, list[str]]:
    sections: dict[str, list[str]] = {}
    current: str | None = None
    for line in lines:
        stripped = line.strip()
        if SECTION_RE.match(stripped):
            current = stripped
            sections.setdefault(current, [])
            continue
        if current is not None:
            sections[current].append(line)
    return sections


def _first_line(lines: tuple[str, ...] | list[str]) -> str:
    for line in lines:
        if line.strip():
            return line.strip()
    return ""


def _parse_name_line(line: str, *, fallback: str) -> tuple[str, str]:
    if "—" in line:
        name, summary = line.split("—", 1)
        return name.strip() or fallback, summary.strip()
    if "-" in line:
        name, summary = line.split("-", 1)
        return name.strip() or fallback, summary.strip()
    return fallback, ""
