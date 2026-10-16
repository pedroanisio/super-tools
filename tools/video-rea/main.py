#!/usr/bin/env python3
"""Command-line boundary for deterministic V1 video evidence."""

# MANPAGE >>>
# NAME
#     video-rea — measure a video into evidence with confidence and limitations
# SYNOPSIS
#     video-rea measure VIDEO --start S --duration D --rights R [-o DIR]
# DESCRIPTION
#     V1 measures local video: project facts, cuts and gradual transitions,
#     camera similarity transforms, static overlays, OCR/counters, new shapes,
#     sprites, loudness, silence and optional offline transcription. Writes
#     evidence.json (video-rea-evidence/1, version 1.0.0) and contact-sheet.png.
#     Finding times are interval-relative frame/FPS; project keeps the PTS offset.
#     Boxes are source pixels. No scene is emitted.
#     Requires ffmpeg, ffprobe, numpy, OpenCV and Pillow. Tesseract is optional;
#     absent OCR is explicitly reported. CPU only; no network or API calls.
# OPTIONS
#     --start S              source start seconds, >=0 (required)
#     --duration D           positive duration seconds (required; clipped to EOF)
#     --rights R             own, licensed or third-party (required, no default)
#     -o, --output DIR       output directory; default generated/video-rea/<run-id>
#     --asr-model DIR        existing local faster-whisper model; never downloads
#     -h, --help             show this manpage
# EXAMPLES
#     video-rea measure input.mp4 --start 0 --duration 15 --rights own
# EXIT STATUS
#     0 evidence written; 2 invalid arguments, input, or measurement failure
# ENVIRONMENT
#     No tool-specific environment variables. Optional packages are local only.
# KEYWORDS
#     video evidence reverse engineer camera overlay text counter audio measure
# SEE ALSO
#     video-analyze, st-man
# MANPAGE <<<
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from measure import MeasureError, measure


def main(argv: list[str] | None = None) -> int:
    """Parse explicit rights and serialize typed failures to stderr."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("measure")
    command.add_argument("video", type=Path)
    command.add_argument("--start", type=float, required=True)
    command.add_argument("--duration", type=float, required=True)
    command.add_argument(
        "--rights", choices=["own", "licensed", "third-party"], required=True
    )
    command.add_argument("-o", "--output", type=Path)
    command.add_argument("--asr-model", type=Path)
    args = parser.parse_args(argv)
    try:
        result = measure(
            args.video,
            args.start,
            args.duration,
            args.rights,
            args.output,
            args.asr_model,
        )
    except (MeasureError, OSError) as exc:
        print(
            json.dumps(
                dict(
                    error=dict(
                        code=exc.code if isinstance(exc, MeasureError) else "io_error",
                        message=str(exc),
                    )
                )
            ),
            file=sys.stderr,
        )
        return 2
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
