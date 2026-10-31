from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class ToolSpec:
    """Public metadata for a tool exposed through the code API."""

    name: str
    summary: str
    synopsis: str = ""
    description: str = ""
    keywords: tuple[str, ...] = ()
    root: Path = Path(".")
    manpage_path: Path | None = None
    needs: str = ""


@dataclass(frozen=True)
class Artifact:
    """A file or directory produced by a tool run."""

    path: Path
    kind: str
    role: str = "artifact"
    media_type: str | None = None


@dataclass(frozen=True)
class ToolResult:
    """Normalized result from a tool invocation."""

    ok: bool
    tool: str
    run_id: str
    exit_code: int
    argv: tuple[str, ...]
    stdout: str
    stderr: str
    artifacts: tuple[Artifact, ...] = ()
    data: dict[str, Any] | None = None
    error: dict[str, Any] | None = None


class ToolExecutionError(RuntimeError):
    """Raised when a tool exits non-zero and the caller requested check=True."""

    def __init__(self, result: ToolResult):
        message = result.error["message"] if result.error else f"{result.tool} failed"
        super().__init__(message)
        self.result = result
