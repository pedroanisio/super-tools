"""Drive the video-rea pipeline through its own MCP server with a real stdio client.

The orchestrator is the acceptance path: it spawns `main.py mcp` as a child
process, speaks Model Context Protocol over its standard input and output and
calls measure_video, recreate_scene, verify_render and export_mcx_document in
turn, exactly as an external MCP host would. Every call's arguments and result
are recorded in orchestration.json next to the artifacts, so the run is
auditable without trusting this process. Tool results are server output, not
model output, but they are still checked before use: a result must be a JSON
object that either carries a typed error or the keys the next step needs, and a
server that lacks a required tool is a protocol failure, not a silent skip.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from recreate import RecreateError

JSON = dict[str, Any]

SCHEMA = "video-rea-orchestration/1"
SERVER = Path(__file__).resolve().with_name("main.py")
ROOT = Path(__file__).resolve().parents[2]
REQUIRED_TOOLS: tuple[str, ...] = (
    "measure_video",
    "recreate_scene",
    "verify_render",
    "export_mcx_document",
    "rev_video",
)
MEASURE_KEYS = ("findings", "stages")
RECREATE_KEYS = ("render", "scene", "native_share", "procedural", "raster_assets")
VERIFY_KEYS = ("ssim_all", "psnr_avg_db", "min_shot_ssim", "compare_video")
MCX_KEYS = ("mcx", "observations", "valid")
# The server is a child process; a child that never answers the initialize
# request (an import that hangs, a sandbox that starves it) must not hang the
# client forever. The handshake (initialize and the tool listing) is bounded
# and a stall is a typed mcp_protocol failure. Tool calls themselves run as
# long as measuring or rendering the interval takes.
HANDSHAKE_SECONDS = 120.0


def default_output() -> Path:
    """A fresh run directory under generated/video-rea."""
    return ROOT / "generated/video-rea" / uuid.uuid4().hex


def _errlog() -> Any:
    """Where the server's stderr goes: ours, unless it is a redirected buffer without a descriptor."""
    try:
        sys.stderr.fileno()
    except (OSError, ValueError, AttributeError):
        return sys.__stderr__
    return sys.stderr


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def check_result(tool: str, payload: Any, required: Sequence[str]) -> JSON:
    """A tool result is a JSON object with a typed error or every key the caller needs."""
    if not isinstance(payload, dict):
        raise RecreateError(
            "mcp_protocol", f"{tool} returned {type(payload).__name__}, not an object"
        )
    if "error" in payload:
        error = payload["error"]
        if not isinstance(error, dict) or "code" not in error:
            raise RecreateError("mcp_protocol", f"{tool} returned an untyped error")
        return payload
    missing = [key for key in required if key not in payload]
    if missing:
        raise RecreateError("mcp_protocol", f"{tool} result lacks {', '.join(missing)}")
    return payload


def assemble_report(
    out: Path,
    rights: str,
    evidence: JSON,
    recreation: JSON,
    verification: JSON,
    exchange: JSON,
) -> JSON:
    """The report.json body shared by `rev` and the orchestrator."""
    return dict(
        evidence=str(out / "evidence.json"),
        scene=recreation["scene"],
        render=recreation["render"],
        recreation=str(out / "recreation.json"),
        verification=str(out / "verify.json"),
        mcx=exchange["mcx"],
        mcx_observations=exchange["observations"],
        compare_video=verification["compare_video"],
        compare_sheet=verification["compare_sheet"],
        rights=rights,
        shots=len([f for f in evidence["findings"] if f["kind"] == "shot"]),
        native_share=recreation["native_share"],
        procedural=recreation["procedural"],
        raster_assets=recreation["raster_assets"],
        modes={
            p["mode"]: sum(1 for q in recreation["shots"] if q["mode"] == p["mode"])
            for p in recreation["shots"]
        },
        ssim_all=verification["ssim_all"],
        psnr_avg_db=verification["psnr_avg_db"],
        min_shot_ssim=verification["min_shot_ssim"],
        max_cut_delta=verification["max_cut_delta"],
        unmatched_source_cuts=verification["unmatched_source_cuts"],
        loudness_lufs=verification["loudness_lufs"],
        text_stage=[s["status"] for s in evidence["stages"]["text"]],
    )


def write_json(path: Path, document: JSON) -> None:
    """Write a 600 JSON file."""
    old = os.umask(0o077)
    try:
        path.write_text(json.dumps(document, indent=2, allow_nan=False) + "\n")
    finally:
        os.umask(old)
    path.chmod(0o600)


class Driver:
    """One orchestration run: a server process, a session and the call record."""

    def __init__(self, out: Path, engine: Path | None) -> None:
        self.out = out
        self.engine = engine
        self.record: JSON = dict(
            schema=SCHEMA,
            transport="stdio",
            server=None,
            command=[sys.executable, str(SERVER), "mcp"],
            tools=[],
            calls=[],
            status="running",
            started=_now(),
            finished=None,
        )
        self.session: ClientSession | None = None

    def save(self, status: str | None = None, error: JSON | None = None) -> None:
        """Write orchestration.json, stamping the final status and any typed error."""
        if status is not None:
            self.record["status"] = status
            self.record["finished"] = _now()
        if error is not None:
            self.record["error"] = error
        write_json(self.out / "orchestration.json", self.record)

    async def call(self, tool: str, arguments: JSON, required: Sequence[str]) -> JSON:
        """Call one tool, record it, and raise the server's typed error if it failed."""
        assert self.session is not None
        entry: JSON = dict(
            tool=tool, arguments=arguments, started=_now(), finished=None, ok=False
        )
        self.record["calls"].append(entry)
        result = await self.session.call_tool(tool, arguments)
        entry["finished"] = _now()
        if getattr(result, "is_error", False):
            text = " ".join(getattr(c, "text", "") for c in result.content)[:800]
            entry["result"] = dict(protocol_error=text)
            self.save()
            raise RecreateError("mcp_protocol", f"{tool} failed in the server: {text}")
        payload = getattr(result, "structured_content", None)
        if payload is None:
            texts = [getattr(c, "text", "") for c in result.content]
            try:
                payload = json.loads("".join(texts))
            except ValueError as exc:
                entry["result"] = dict(protocol_error="".join(texts)[:800])
                self.save()
                raise RecreateError(
                    "mcp_protocol", f"{tool} returned non-JSON content"
                ) from exc
        try:
            payload = check_result(tool, payload, required)
        except RecreateError:
            entry["result"] = (
                payload if isinstance(payload, dict) else dict(raw=str(payload)[:800])
            )
            self.save()
            raise
        entry["result"] = payload
        if "error" in payload:
            self.save()
            raise RecreateError(
                payload["error"]["code"],
                f"{tool}: {payload['error'].get('message', '')}",
            )
        entry["ok"] = True
        self.save()
        return payload

    async def run(
        self,
        video: Path,
        start: float,
        duration: float,
        rights: str,
        fidelity: float,
        asr_model: Path | None,
        allow_raster: bool,
    ) -> JSON:
        """Drive measure, recreate, verify and MCX export through the MCP server and return the report."""
        params = StdioServerParameters(
            command=sys.executable,
            args=[str(SERVER), "mcp"],
            cwd=str(SERVER.parent),
            env=dict(os.environ),
        )
        async with stdio_client(params, errlog=_errlog()) as (read, write):
            async with ClientSession(read, write) as session:
                self.session = session
                try:
                    init = await asyncio.wait_for(
                        session.initialize(), HANDSHAKE_SECONDS
                    )
                    info = init.server_info
                    self.record["server"] = dict(
                        name=info.name,
                        version=info.version,
                        protocol=init.protocol_version,
                    )
                    listed = await asyncio.wait_for(
                        session.list_tools(), HANDSHAKE_SECONDS
                    )
                except TimeoutError:
                    raise RecreateError(
                        "mcp_protocol",
                        "server did not complete the MCP handshake within "
                        f"{HANDSHAKE_SECONDS} s",
                    ) from None
                names = [tool.name for tool in listed.tools]
                self.record["tools"] = names
                self.save()
                missing = [name for name in REQUIRED_TOOLS if name not in names]
                if missing:
                    raise RecreateError(
                        "mcp_protocol", f"server lacks tools: {', '.join(missing)}"
                    )
                out = str(self.out)
                engine = str(self.engine) if self.engine else None
                evidence = await self.call(
                    "measure_video",
                    dict(
                        video=str(video),
                        start=start,
                        duration=duration,
                        rights=rights,
                        output=out,
                        asr_model=str(asr_model) if asr_model else None,
                    ),
                    MEASURE_KEYS,
                )
                evidence_path = str(self.out / "evidence.json")
                recreation = await self.call(
                    "recreate_scene",
                    dict(
                        evidence=evidence_path,
                        output=out,
                        source=str(video),
                        engine=engine,
                        fidelity=fidelity,
                        allow_raster=allow_raster,
                    ),
                    RECREATE_KEYS,
                )
                verification = await self.call(
                    "verify_render",
                    dict(
                        evidence=evidence_path,
                        render=recreation["render"],
                        output=out,
                        source=str(video),
                    ),
                    VERIFY_KEYS,
                )
                exchange = await self.call(
                    "export_mcx_document",
                    dict(
                        evidence=evidence_path,
                        output=out,
                        source=str(video),
                        engine=engine,
                    ),
                    MCX_KEYS,
                )
        report = assemble_report(
            self.out, rights, evidence, recreation, verification, exchange
        )
        report["orchestration"] = str(self.out / "orchestration.json")
        return report


def _error_record(exc: BaseException) -> JSON:
    """The failure as the record stores it: its typed code and message."""
    return dict(code=getattr(exc, "code", "io_error"), message=str(exc))


def _leaf(group: BaseExceptionGroup[BaseException]) -> BaseException:
    """The first non-group exception inside nested exception groups."""
    for exc in group.exceptions:
        if isinstance(exc, BaseExceptionGroup):
            return _leaf(exc)
        return exc
    return group


def orchestrate(
    video: Path,
    start: float,
    duration: float,
    rights: str,
    output: Path | None,
    engine: Path | None,
    fidelity: float,
    asr_model: Path | None = None,
    allow_raster: bool = False,
) -> JSON:
    """Run the whole pipeline through the MCP server; returns and writes report.json."""
    if not 0 < fidelity <= 1:
        raise RecreateError(
            "invalid_argument", f"fidelity must be in (0, 1]: {fidelity}"
        )
    # The server is a child process with its own working directory, so every
    # path crosses the protocol absolute.
    video = video.resolve()
    out = (output if output is not None else default_output()).resolve()
    engine = engine.resolve() if engine is not None else None
    asr_model = asr_model.resolve() if asr_model is not None else None
    out.mkdir(parents=True, exist_ok=True, mode=0o700)
    out.chmod(0o700)
    driver = Driver(out, engine)
    try:
        report = asyncio.run(
            driver.run(
                video, start, duration, rights, fidelity, asr_model, allow_raster
            )
        )
    except BaseExceptionGroup as group:
        # anyio task groups wrap the failure; surface the typed error itself.
        failure = _leaf(group)
        driver.save("failed", _error_record(failure))
        raise failure from None
    except RecreateError as exc:
        driver.save("failed", _error_record(exc))
        raise
    driver.save("completed")
    write_json(out / "report.json", report)
    return report
