#!/usr/bin/env python3
"""Command-line boundary for video-rea: measure, recreate, verify, mcx, rev, orchestrate and mcp."""

# MANPAGE >>>
# NAME
#     video-rea — reverse engineer a video interval into a procedural scene-render scene
# NEEDS
#     binary: python3, ffmpeg, ffprobe; requirements.txt; scene-render for rendering; credential: none; service: none for local operations.
# SYNOPSIS
#     video-rea measure VIDEO --start S --duration D --rights R [-o DIR]
#     video-rea recreate EVIDENCE.json [--source VIDEO] [-o DIR] [--engine BIN] [--fidelity F] [--allow-raster]
#     video-rea verify EVIDENCE.json RENDER.mp4 [--source VIDEO] [-o DIR]
#     video-rea mcx EVIDENCE.json [--source VIDEO] [-o DIR] [--engine BIN]
#     video-rea rev VIDEO --start S --duration D --rights R [-o DIR] [--engine BIN] [--allow-raster]
#     video-rea orchestrate VIDEO --start S --duration D --rights R [-o DIR] [--engine BIN] [--allow-raster]
#     video-rea mcp
# DESCRIPTION
#     measure writes evidence.json (video-rea-evidence/1) and contact-sheet.png:
#     project facts, cuts, camera transforms, overlays, OCR text, shapes,
#     sprites, loudness, silence and optional offline transcription.
#     recreate authors recreate.scene.xml with the sr_core SDK from that evidence
#     as a fully procedural scene: flat backgrounds and panels as shapes,
#     measured shapes with their outline (rounded rectangles with corner radius
#     and inside stroke, ellipses, polygons as closed paths; a polygon on the
#     box corners or with a changing box is a rectangle; a panel measured as
#     textured is fitted on its own pixels as a background is, below, and
#     stays its flat median in study mode),
#     textured backgrounds as a fitted gradient paint plus traced colour layers
#     (path shapes vectorized at reduced resolution and softened by a blur of
#     one and three-quarter trace cells, with the local luminance detail they miss
#     traced at full resolution into crisper translucent black and white
#     layers whose opacities are fitted over the softened base; the plate under a
#     translucent panel is recovered from its measured alpha and colour before
#     the trace), OCR text as text assets
#     in one font per track (the best match over several probed instants, numbers
#     also tried in tabular figures, letter spacing fitted to the measured width,
#     the closest few faces each seated on a still of the asset rendered by
#     scene-render so the engine's ink lands on the measured ink, and the still
#     that best reproduces the source crop decides the face, whose stems are
#     thickened to the source's by a hairline stroke in the text colour when a
#     further still confirms it scores better, whose ink is softened by a
#     blur fitted on that still to the source's video-soft edges, and whose
#     seat is nudged by a pixel when the crop is reproduced better there; OCR
#     variants of one caption merged,
#     numeric counters interpolated per frame; study mode draws one envelope
#     per word, trimmed to its ink and at the ink's share of it, and one per
#     sprite following its keyed box at the sprite's measured occupancy, its
#     edge feathered by an eighth of the box's shorter side scaled by the
#     share of the sprite that is not its flat colour),
#     moving regions as vectorized sprites (traced colour layers as path
#     shapes), a run of negative frames (a lighting flash) as a full-frame
#     white rectangle in difference blend over those frames, last in the
#     shot, a dissolve or wipe inside a shot as a second background faded
#     in over it at the cumulative share of the measured frame change (each
#     background measured from the sampled frame that agrees
#     best with the segment's other sampled frames, never from a one-frame
#     remnant at the cut nor from a measured inverted frame), camera motion as
#     keyframes on the background alone (panels,
#     shapes, sprites and text keep their measured frame positions), blending
#     in display-encoded values as the measurements were fitted; encodes it
#     with scene-render and
#     scores every shot
#     against the source. No pixel of the source enters the scene; a shot that
#     misses --fidelity is reported in recreation.json, not replaced. Only
#     --allow-raster restores cut-out sprites and the per-shot fallback to a
#     still plate or clipped footage, and the report then says procedural=false.
#     Rights third-party never exports source pixels in either mode. recreate
#     also exports recreate.mcx.json, the scene as a Motion Composition
#     Exchange (MCX 1.0.0) document validated against the bundled schema.
#     verify measures a render against the source interval: SSIM, PSNR,
#     per-shot SSIM, cut pairing (a lighting flash whose view returns within
#     0.2 s is not a cut), loudness, compare.mp4 and compare-sheet.png.
#     mcx re-exports recreate.mcx.json from a finished directory, adding
#     verify.json's numbers as observations on the hashed render.
#     rev runs measure, recreate, verify and mcx into one directory and writes
#     report.json. mcp serves the same five commands as Model Context Protocol
#     tools over standard input and output. orchestrate runs the same pipeline
#     through that MCP server with a real stdio client: it spawns `video-rea
#     mcp`, calls measure_video, recreate_scene, verify_render and
#     export_mcx_document in turn and records every call's arguments and result
#     in orchestration.json beside report.json.
# OPTIONS
#     --start S              source start seconds, >=0 (required)
#     --duration D           positive duration seconds (required; clipped to EOF)
#     --rights R             own, licensed or third-party (required, no default)
#     -o, --output DIR       output directory; default generated/video-rea/<run-id>
#     --asr-model DIR        existing local faster-whisper model; never downloads
#     --source VIDEO         source video when evidence.json recorded another path
#     --engine BIN           scene-render binary; default $SCENE_RENDER or PATH
#     --fidelity F           per-shot SSIM a native shot must reach; default 0.95
#     --allow-raster         permit cut-out sprites, plates and footage from the source
#     -h, --help             show this manpage
# EXAMPLES
#     video-rea orchestrate input.mp4 --start 39 --duration 15 --rights licensed -o out
#     video-rea recreate out/evidence.json -o out --fidelity 0.9
# EXIT STATUS
#     0 success; 1 input, authoring, render, verification or MCP failure (JSON error on stderr); 2 usage error
# ENVIRONMENT
#     SCENE_RENDER           path of the scene-render binary when --engine is absent
# KEYWORDS
#     video evidence reverse engineer recreate procedural scene-render vector gradient mcp
# SEE ALSO
#     video-analyze, st-man
# MANPAGE <<<
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any

from mcx import export_mcx
from measure import MeasureError, measure
from orchestrate import assemble_report, default_output, orchestrate, write_json
from recreate import RecreateError, recreate
from verify import verify


def rev(
    video: Path,
    start: float,
    duration: float,
    rights: str,
    output: Path | None,
    engine: Path | None,
    fidelity: float,
    asr_model: Path | None,
    allow_raster: bool = False,
) -> dict[str, Any]:
    """Measure, recreate and verify into one directory; the report names every artifact."""
    out = output if output is not None else default_output()
    evidence = measure(video, start, duration, rights, out, asr_model)
    recreation = recreate(
        out / "evidence.json", video, out, engine, fidelity, allow_raster
    )
    verification = verify(out / "evidence.json", Path(recreation["render"]), out, video)
    exchange = export_mcx(out / "evidence.json", out, video, engine)
    report = assemble_report(out, rights, evidence, recreation, verification, exchange)
    write_json(out / "report.json", report)
    return report


def bounded(name: str, low: float, high: float | None, closed_low: bool) -> Any:
    """An argparse type: a finite float above low (or at it when closed_low) and at most high; else a usage error."""
    span = (
        (">=" if closed_low else ">")
        + f" {low:g}"
        + ("" if high is None else f" and <= {high:g}")
    )

    def parse(text: str) -> float:
        try:
            value = float(text)
        except ValueError:
            raise argparse.ArgumentTypeError(
                f"{name} must be a number, got {text!r}"
            ) from None
        inside = value >= low if closed_low else value > low
        if not (math.isfinite(value) and inside and (high is None or value <= high)):
            raise argparse.ArgumentTypeError(
                f"{name} must be finite and {span}, got {text}"
            )
        return value

    return parse


def build_parser() -> argparse.ArgumentParser:
    """The argparse tree for the seven subcommands."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    def interval(command: argparse.ArgumentParser) -> None:
        command.add_argument("video", type=Path)
        command.add_argument(
            "--start", type=bounded("--start", 0, None, True), required=True
        )
        command.add_argument(
            "--duration", type=bounded("--duration", 0, None, False), required=True
        )
        command.add_argument(
            "--rights", choices=["own", "licensed", "third-party"], required=True
        )
        command.add_argument("-o", "--output", type=Path)
        command.add_argument("--asr-model", type=Path)

    def rendering(command: argparse.ArgumentParser) -> None:
        command.add_argument("--engine", type=Path)
        command.add_argument(
            "--fidelity", type=bounded("--fidelity", 0, 1, False), default=0.95
        )
        command.add_argument("--allow-raster", action="store_true")

    interval(commands.add_parser("measure"))
    command = commands.add_parser("recreate")
    command.add_argument("evidence", type=Path)
    command.add_argument("--source", type=Path)
    command.add_argument("-o", "--output", type=Path)
    rendering(command)
    command = commands.add_parser("verify")
    command.add_argument("evidence", type=Path)
    command.add_argument("render", type=Path)
    command.add_argument("--source", type=Path)
    command.add_argument("-o", "--output", type=Path)
    command = commands.add_parser("mcx")
    command.add_argument("evidence", type=Path)
    command.add_argument("--source", type=Path)
    command.add_argument("-o", "--output", type=Path)
    command.add_argument("--engine", type=Path)
    for name in ("rev", "orchestrate"):
        command = commands.add_parser(name)
        interval(command)
        rendering(command)
    commands.add_parser("mcp")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Dispatch a subcommand; a typed failure is JSON on stderr and exit 1, a usage error exits 2 (argparse)."""
    args = build_parser().parse_args(argv)
    try:
        if args.command == "measure":
            result = measure(
                args.video,
                args.start,
                args.duration,
                args.rights,
                args.output,
                args.asr_model,
            )
        elif args.command == "recreate":
            out = (
                args.output
                if args.output is not None
                else args.evidence.resolve().parent
            )
            result = recreate(
                args.evidence,
                args.source,
                out,
                args.engine,
                args.fidelity,
                args.allow_raster,
            )
        elif args.command == "verify":
            out = (
                args.output
                if args.output is not None
                else args.evidence.resolve().parent
            )
            result = verify(args.evidence, args.render, out, args.source)
        elif args.command == "mcx":
            out = (
                args.output
                if args.output is not None
                else args.evidence.resolve().parent
            )
            result = export_mcx(args.evidence, out, args.source, args.engine)
        elif args.command in ("rev", "orchestrate"):
            run = rev if args.command == "rev" else orchestrate
            result = run(
                args.video,
                args.start,
                args.duration,
                args.rights,
                args.output,
                args.engine,
                args.fidelity,
                args.asr_model,
                args.allow_raster,
            )
        else:
            from mcp_server import serve

            serve()
            return 0
    except (MeasureError, RecreateError, OSError) as exc:
        code = getattr(exc, "code", "io_error")
        print(
            json.dumps(dict(error=dict(code=code, message=str(exc)))), file=sys.stderr
        )
        return 1
    print(json.dumps(result, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
