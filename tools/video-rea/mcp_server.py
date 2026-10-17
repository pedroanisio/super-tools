"""Model Context Protocol surface for video-rea: the five pipeline commands as tools.

Each tool returns the command's JSON result, or an {"error": {code, message}}
object for a typed failure, so a client never has to parse prose. The server
is stdio only (mcp SDK 2.x) and runs nothing the CLI does not run.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer

from mcx import TOOL_VERSION, export_mcx
from measure import MeasureError, measure
from recreate import RecreateError, recreate
from verify import verify

JSON = dict[str, Any]

server = MCPServer(
    "video-rea",
    version=TOOL_VERSION,
    instructions=(
        "Reverse engineer a video interval into a procedural scene-render scene. "
        "Call rev_video for the whole pipeline, or measure_video, recreate_scene, verify_render and export_mcx_document in turn. "
        "The recreation is fully procedural (no source pixels) unless allow_raster is true. "
        "Rights must be declared: own, licensed or third-party (third-party exports no source pixels)."
    ),
)


def _guard(func: Any, *args: Any) -> JSON:
    try:
        return dict(func(*args))
    except (MeasureError, RecreateError, OSError) as exc:
        return dict(error=dict(code=getattr(exc, "code", "io_error"), message=str(exc)))


@server.tool()
def measure_video(
    video: str,
    start: float,
    duration: float,
    rights: str,
    output: str | None = None,
    asr_model: str | None = None,
) -> JSON:
    """Measure VIDEO from START for DURATION seconds into evidence.json and contact-sheet.png."""
    return _guard(
        measure,
        Path(video),
        start,
        duration,
        rights,
        Path(output) if output else None,
        Path(asr_model) if asr_model else None,
    )


@server.tool()
def recreate_scene(
    evidence: str,
    output: str,
    source: str | None = None,
    engine: str | None = None,
    fidelity: float = 0.95,
    allow_raster: bool = False,
) -> JSON:
    """Author recreate.scene.xml from evidence.json as a fully procedural scene (no source pixels unless allow_raster), encode it and record per-shot decisions in recreation.json."""
    return _guard(
        recreate,
        Path(evidence),
        Path(source) if source else None,
        Path(output),
        Path(engine) if engine else None,
        fidelity,
        allow_raster,
    )


@server.tool()
def verify_render(
    evidence: str, render: str, output: str, source: str | None = None
) -> JSON:
    """Score RENDER against the measured source interval: SSIM, PSNR, per-shot SSIM, cuts, loudness, comparison media."""
    return _guard(
        verify,
        Path(evidence),
        Path(render),
        Path(output),
        Path(source) if source else None,
    )


@server.tool()
def export_mcx_document(
    evidence: str, output: str, source: str | None = None, engine: str | None = None
) -> JSON:
    """Export OUTPUT's finished recreation as recreate.mcx.json (MCX 1.0.0), with verify.json's numbers as observations when present."""
    return _guard(
        export_mcx,
        Path(evidence),
        Path(output),
        Path(source) if source else None,
        Path(engine) if engine else None,
    )


@server.tool()
def rev_video(
    video: str,
    start: float,
    duration: float,
    rights: str,
    output: str | None = None,
    engine: str | None = None,
    fidelity: float = 0.95,
    asr_model: str | None = None,
    allow_raster: bool = False,
) -> JSON:
    """Measure, recreate, verify and export VIDEO's interval in one call; returns report.json."""
    from main import rev

    return _guard(
        rev,
        Path(video),
        start,
        duration,
        rights,
        Path(output) if output else None,
        Path(engine) if engine else None,
        fidelity,
        Path(asr_model) if asr_model else None,
        allow_raster,
    )


def serve() -> None:
    """Serve the tools over standard input and output."""
    server.run("stdio")
