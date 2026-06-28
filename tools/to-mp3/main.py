#!/usr/bin/env python3
"""Convert audio/video files to MP3 using ffmpeg."""

# MANPAGE >>>
# NAME
#     to-mp3 — convert audio/video files to MP3 (ffmpeg)
# SYNOPSIS
#     to-mp3 INPUT... [-o DIR] [-b BITRATE] [-r] [-f]
# DESCRIPTION
#     Re-encodes one or more audio/video files (or whole directories) to MP3
#     with libmp3lame, dropping any video stream. By default each MP3 is written
#     next to its source; -o DIR collects them elsewhere. Directories are scanned
#     for known media extensions (-r to recurse). Existing MP3s are skipped
#     unless -f. Progress goes to stdout, errors to stderr.
# OPTIONS
#     -o, --output-dir DIR   write MP3s here instead of beside each source
#     -b, --bitrate RATE     MP3 bitrate, e.g. 128k, 192k, 320k (default 192k)
#     -r, --recursive        recurse into input directories
#     -f, --force            overwrite existing MP3s
#     -h, --help             show this manpage
# EXIT STATUS
#     0  all converted     1  ffmpeg missing / no inputs     2  some failed
# ENVIRONMENT
#     Requires ffmpeg on PATH.
# KEYWORDS
#     audio convert mp3 ffmpeg transcode extract encode media m4a wav flac
#     opus aac video soundtrack batch
# SEE ALSO
#     media-dl - transcribe - make-video - st-man
# MANPAGE <<<

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

SUPPORTED_EXTS = {
    ".m4a", ".aac", ".wav", ".flac", ".ogg", ".opus", ".wma",
    ".mp4", ".mkv", ".webm", ".mov", ".avi", ".aiff", ".alac",
}


def convert(src: Path, dst: Path, bitrate: str, overwrite: bool) -> bool:
    if dst.exists() and not overwrite:
        print(f"skip (exists): {dst.name}")
        return False
    cmd = [
        "ffmpeg",
        "-y" if overwrite else "-n",
        "-i", str(src),
        "-vn",
        "-codec:a", "libmp3lame",
        "-b:a", bitrate,
        str(dst),
    ]
    result = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    if result.returncode != 0:
        print(f"FAILED: {src.name}\n{result.stderr.decode(errors='replace')}", file=sys.stderr)
        return False
    print(f"ok: {src.name} -> {dst.name}")
    return True


def main() -> int:
    p = argparse.ArgumentParser(description="Convert audio/video files to MP3.")
    p.add_argument("inputs", nargs="+", help="Files or directories to convert.")
    p.add_argument("-o", "--output-dir", type=Path, help="Output directory (default: alongside source).")
    p.add_argument("-b", "--bitrate", default="192k", help="MP3 bitrate, e.g. 128k, 192k, 320k.")
    p.add_argument("-r", "--recursive", action="store_true", help="Recurse into directories.")
    p.add_argument("-f", "--force", action="store_true", help="Overwrite existing MP3s.")
    args = p.parse_args()

    if shutil.which("ffmpeg") is None:
        print("ffmpeg not found. Install it (e.g. `sudo apt install ffmpeg`).", file=sys.stderr)
        return 1

    targets: list[Path] = []
    for raw in args.inputs:
        path = Path(raw)
        if path.is_dir():
            it = path.rglob("*") if args.recursive else path.glob("*")
            targets.extend(f for f in it if f.is_file() and f.suffix.lower() in SUPPORTED_EXTS)
        elif path.is_file():
            targets.append(path)
        else:
            print(f"not found: {path}", file=sys.stderr)

    if not targets:
        print("nothing to convert.", file=sys.stderr)
        return 1

    if args.output_dir:
        args.output_dir.mkdir(parents=True, exist_ok=True)

    ok = 0
    for src in targets:
        dst_dir = args.output_dir if args.output_dir else src.parent
        dst = dst_dir / (src.stem + ".mp3")
        if convert(src, dst, args.bitrate, args.force):
            ok += 1

    print(f"\ndone: {ok}/{len(targets)} converted")
    return 0 if ok == len(targets) else 2


if __name__ == "__main__":
    sys.exit(main())
