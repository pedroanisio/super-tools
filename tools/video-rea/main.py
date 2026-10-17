#!/usr/bin/env python3
"""Command-line boundary for video-rea: measure, recreate, verify, rev and mcp."""

# MANPAGE >>>
# NAME
#     video-rea — reverse engineer a video interval into a procedural scene-render scene
# SYNOPSIS
#     video-rea measure VIDEO --start S --duration D --rights R [-o DIR]
#     video-rea recreate EVIDENCE.json [--source VIDEO] [-o DIR] [--engine BIN] [--fidelity F]
#     video-rea verify EVIDENCE.json RENDER.mp4 [--source VIDEO] [-o DIR]
#     video-rea mcx EVIDENCE.json [--source VIDEO] [-o DIR] [--engine BIN]
#     video-rea rev VIDEO --start S --duration D --rights R [-o DIR] [--engine BIN]
#     video-rea mcp
# DESCRIPTION
#     measure writes evidence.json (video-rea-evidence/1) and contact-sheet.png:
#     project facts, cuts, camera transforms, overlays, OCR text, shapes,
#     sprites, loudness, silence and optional offline transcription.
#     recreate authors recreate.scene.xml with the sr_core SDK from that evidence:
#     backgrounds and panels as shapes, OCR text as text assets in the best
#     matching installed font, moving regions as cut-out sprites, camera motion
#     as keyframes; encodes it with scene-render, scores every shot against the
#     source and falls back per shot to a still plate or clipped footage when
#     the native authoring misses --fidelity. recreation.json records each
#     decision. Rights third-party never exports source pixels. recreate also
#     exports recreate.mcx.json, the scene as a Motion Composition Exchange
#     (MCX 1.0.0) document validated against the bundled schema.
#     verify measures a render against the source interval: SSIM, PSNR,
#     per-shot SSIM, cut pairing, loudness, compare.mp4 and compare-sheet.png.
#     mcx re-exports recreate.mcx.json from a finished directory, adding
#     verify.json's numbers as observations on the hashed render.
#     rev runs measure, recreate, verify and mcx into one directory and writes
#     report.json. mcp serves the same five commands as Model Context Protocol
#     tools over standard input and output.
# OPTIONS
#     --start S              source start seconds, >=0 (required)
#     --duration D           positive duration seconds (required; clipped to EOF)
#     --rights R             own, licensed or third-party (required, no default)
#     -o, --output DIR       output directory; default generated/video-rea/<run-id>
#     --asr-model DIR        existing local faster-whisper model; never downloads
#     --source VIDEO         source video when evidence.json recorded another path
#     --engine BIN           scene-render binary; default $SCENE_RENDER or PATH
#     --fidelity F           per-shot SSIM a native shot must reach; default 0.95
#     -h, --help             show this manpage
# EXAMPLES
#     video-rea rev input.mp4 --start 39 --duration 15 --rights licensed -o out
#     video-rea recreate out/evidence.json -o out --fidelity 0.9
# EXIT STATUS
#     0 success; 2 invalid arguments, input, authoring, render or verification failure
# ENVIRONMENT
#     SCENE_RENDER           path of the scene-render binary when --engine is absent
# KEYWORDS
#     video evidence reverse engineer recreate scene-render text font sprite mcp
# SEE ALSO
#     video-analyze, st-man
# MANPAGE <<<
from __future__ import annotations

import argparse
import json
import sys
import uuid
from pathlib import Path
from typing import Any

from mcx import export_mcx
from measure import MeasureError, measure
from recreate import RecreateError, recreate
from verify import verify

ROOT = Path(__file__).resolve().parents[2]


def default_output() -> Path:
    """A fresh run directory under generated/video-rea."""
    return ROOT / "generated/video-rea" / uuid.uuid4().hex


def rev(
    video: Path,
    start: float,
    duration: float,
    rights: str,
    output: Path | None,
    engine: Path | None,
    fidelity: float,
    asr_model: Path | None,
) -> dict[str, Any]:
    """Measure, recreate and verify into one directory; the report names every artifact."""
    out = output if output is not None else default_output()
    evidence = measure(video, start, duration, rights, out, asr_model)
    recreation = recreate(out / "evidence.json", video, out, engine, fidelity)
    verification = verify(out / "evidence.json", Path(recreation["render"]), out, video)
    exchange = export_mcx(out / "evidence.json", out, video, engine)
    report = dict(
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
    (out / "report.json").write_text(
        json.dumps(report, indent=2, allow_nan=False) + "\n"
    )
    (out / "report.json").chmod(0o600)
    return report


def build_parser() -> argparse.ArgumentParser:
    """The argparse tree for the five subcommands."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    def interval(command: argparse.ArgumentParser) -> None:
        command.add_argument("video", type=Path)
        command.add_argument("--start", type=float, required=True)
        command.add_argument("--duration", type=float, required=True)
        command.add_argument(
            "--rights", choices=["own", "licensed", "third-party"], required=True
        )
        command.add_argument("-o", "--output", type=Path)
        command.add_argument("--asr-model", type=Path)

    def rendering(command: argparse.ArgumentParser) -> None:
        command.add_argument("--engine", type=Path)
        command.add_argument("--fidelity", type=float, default=0.95)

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
    command = commands.add_parser("rev")
    interval(command)
    rendering(command)
    commands.add_parser("mcp")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Dispatch a subcommand and serialize typed failures to stderr as JSON."""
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
                args.evidence, args.source, out, args.engine, args.fidelity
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
        elif args.command == "rev":
            result = rev(
                args.video,
                args.start,
                args.duration,
                args.rights,
                args.output,
                args.engine,
                args.fidelity,
                args.asr_model,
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
        return 2
    print(json.dumps(result, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
