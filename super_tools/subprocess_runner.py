from __future__ import annotations

import os
import secrets
import shlex
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from .types import Artifact, ToolExecutionError, ToolResult, ToolSpec


class CliTool:
    """Programmatic wrapper around a super-tools command-line launcher."""

    def __init__(self, spec: ToolSpec):
        self.spec = spec

    def run(
        self,
        *args: object,
        options: dict[str, object] | None = None,
        st_var: str | Path | None = None,
        run_id: str | None = None,
        timeout: float | None = None,
        cwd: str | Path | None = None,
        env: dict[str, str] | None = None,
        env_file: bool | str | Path | None = None,
        check: bool = False,
    ) -> ToolResult:
        root = self.spec.root
        actual_st_var = Path(st_var) if st_var is not None else root / "var"
        actual_run_id = run_id or os.environ.get("ST_RUN_ID") or _new_run_id()
        actual_cwd = Path(cwd) if cwd is not None else root
        argv = tuple(build_cli_args(options or {}, args))
        command = [str(root / "bin" / self.spec.name), *argv]

        child_env = os.environ.copy()
        child_env.update(load_env_file(env_file, root=root))
        if env:
            child_env.update(env)
        child_env.update(
            {
                "ST_ROOT": str(root),
                "ST_VAR": str(actual_st_var),
                "ST_RUN_ID": actual_run_id,
                "PATH": f"{root / 'bin'}{os.pathsep}{child_env.get('PATH', '')}",
            }
        )

        proc = subprocess.run(
            command,
            cwd=actual_cwd,
            env=child_env,
            text=True,
            capture_output=True,
            timeout=timeout,
        )
        ok = proc.returncode == 0
        error = None if ok else {
            "kind": "process-exit",
            "message": (proc.stderr or proc.stdout).strip(),
            "exit_code": proc.returncode,
        }
        result = ToolResult(
            ok=ok,
            tool=self.spec.name,
            run_id=actual_run_id,
            exit_code=proc.returncode,
            argv=argv,
            stdout=proc.stdout,
            stderr=proc.stderr,
            artifacts=tuple(_collect_artifacts(proc.stdout, actual_cwd, actual_st_var, self.spec.name, actual_run_id)),
            error=error,
        )
        if check and not ok:
            raise ToolExecutionError(result)
        return result


def build_cli_args(options: dict[str, object], args: Iterable[object]) -> list[str]:
    argv: list[str] = []
    for key, value in options.items():
        flag = _flag_for(key)
        if value is None or value is False:
            continue
        if value is True:
            argv.append(flag)
        elif isinstance(value, (list, tuple)):
            for item in value:
                argv.extend([flag, str(item)])
        else:
            argv.extend([flag, str(value)])
    argv.extend(str(arg) for arg in args)
    return argv


def load_env_file(env_file: bool | str | Path | None, *, root: Path) -> dict[str, str]:
    if env_file in (None, False):
        return {}
    if env_file is True:
        path = root / ".env"
        if not path.exists():
            return {}
    else:
        path = Path(env_file)
    if not path.is_absolute():
        path = root / path
    if not path.exists():
        raise FileNotFoundError(f"env file not found: {path}")
    return parse_env_file(path)


def parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        parsed = _parse_env_line(raw)
        if parsed is None:
            continue
        key, value = parsed
        values[key] = value
    return values


def _parse_env_line(line: str) -> tuple[str, str] | None:
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return None
    parts = shlex.split(stripped, comments=True, posix=True)
    if not parts:
        return None
    if parts[0] == "export":
        parts = parts[1:]
    if len(parts) != 1 or "=" not in parts[0]:
        return None
    key, value = parts[0].split("=", 1)
    if not key:
        return None
    return key, value


def _flag_for(key: str) -> str:
    normalized = key.replace("_", "-")
    prefix = "-" if len(normalized) == 1 else "--"
    return f"{prefix}{normalized}"


def _new_run_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{stamp}-{secrets.token_hex(3)}"


def _collect_artifacts(
    stdout: str,
    cwd: Path,
    st_var: Path,
    tool_name: str,
    run_id: str,
) -> list[Artifact]:
    artifacts: list[Artifact] = []
    seen: set[Path] = set()

    for line in stdout.splitlines():
        text = line.strip()
        if not text:
            continue
        path = Path(text)
        if not path.is_absolute():
            path = cwd / path
        path = path.resolve()
        if path.exists() and path not in seen:
            seen.add(path)
            artifacts.append(Artifact(path=path, kind=_artifact_kind(path), role="stdout-path"))

    run_out = st_var / "out" / tool_name / run_id
    if run_out.exists():
        for path in sorted(run_out.rglob("*")):
            resolved = path.resolve()
            if path.is_file() and resolved not in seen:
                seen.add(resolved)
                artifacts.append(Artifact(path=resolved, kind="file", role="run-output"))

    return artifacts


def _artifact_kind(path: Path) -> str:
    if path.is_dir():
        return "directory"
    return "file"
