"""Bridge between the Flask app and the super-tools code API.

Wraps `super_tools.discover_tools` / `run_tool` so the webapp can list the
available command-line tools and run any of them against a vault file. The
file's on-disk path is appended as the final positional argument; the tool
writes run-stamped artifacts under ST_VAR, which `run_tool` collects for us.
"""

from __future__ import annotations

import shlex
import sys
from pathlib import Path
from typing import Optional

# The super_tools package lives at the repo root (one level above frontend/).
REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from super_tools import ToolResult, discover_tools, run_tool  # noqa: E402


def list_tools() -> list[dict]:
    """Discovered tools as plain dicts for templating."""
    specs = discover_tools(root=REPO_ROOT)
    return [
        {
            "name": s.name,
            "summary": s.summary,
            "synopsis": s.synopsis,
            "keywords": list(s.keywords),
        }
        for s in specs
    ]


def tool_names() -> set[str]:
    return {s.name for s in discover_tools(root=REPO_ROOT)}


def run_on_file(
    tool: str,
    file_path: Path,
    extra_args: str = "",
    *,
    st_var: Path,
    timeout: float = 300.0,
) -> ToolResult:
    """Run `tool` with optional flags, then the vault file path positionally.

    Artifacts land under `st_var/out/<tool>/<run-id>/` and are gathered into
    the returned ToolResult. The repo `.env` is loaded so tools that need API
    keys (Claude, Brave, …) work.
    """
    args = shlex.split(extra_args or "")
    args.append(str(file_path))
    return run_tool(
        tool,
        *args,
        root=REPO_ROOT,
        st_var=st_var,
        timeout=timeout,
        env_file=True,
    )


def artifacts_as_dicts(result: ToolResult, *, st_var: Path) -> list[dict]:
    """Normalize ToolResult artifacts; `name` is relative to st_var when possible."""
    out: list[dict] = []
    for art in result.artifacts:
        path = Path(art.path)
        try:
            name = str(path.relative_to(st_var))
        except ValueError:
            name = path.name
        out.append({
            "path": str(path),
            "name": name,
            "kind": art.kind,
            "role": art.role,
        })
    return out


def safe_under(path: str | Path, root: Path) -> Optional[Path]:
    """Return the resolved path iff it lives under `root` (traversal guard)."""
    resolved = Path(path).resolve()
    root = root.resolve()
    if resolved == root or root in resolved.parents:
        return resolved
    return None
