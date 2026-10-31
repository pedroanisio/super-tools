#!/usr/bin/env python3
"""upscale-video — raise a video's resolution (e.g. 720p → 4K/8K) two ways.

Two backends behind one interface:

  fast  ffmpeg Lanczos rescale. Zero extra deps, runs anywhere ffmpeg does.
        Honest interpolation — it makes the frame bigger, it does NOT invent
        detail. Great for 720p→1080p; a soft-but-clean path to 4K/8K.

  ai    Real-ESRGAN super-resolution (realesrgan-ncnn-vulkan). Synthesises
        plausible detail per frame on the GPU, then re-muxes the original
        audio. Needs the realesrgan-ncnn-vulkan binary + a Vulkan-capable GPU.

Whatever the backend, the pipeline always finishes with an ffmpeg scale to the
EXACT requested height, so the AI model's fixed ×4 output is trimmed or nudged
to land on real 4K (2160) or 8K (4320). Encoding auto-selects NVENC when the
box has an NVIDIA GPU (makes 8K encodes tractable), else libx264.

Stdlib only — the AI backend is an external binary, not a Python dependency.
"""

from __future__ import annotations

# MANPAGE >>>
# NAME
#     upscale-video — upscale a video to a higher resolution (720p → 4K/8K)
# NEEDS
#     binary: python3, ffmpeg, ffprobe; Real-ESRGAN and Vulkan GPU for AI mode; credential: none; service: none after dependencies are installed.
# SYNOPSIS
#     upscale-video INPUT [-o OUT] [--mode fast|ai] [--scale 1080|1440|4k|8k]
#                   [--height PX] [--start T] [--duration T] [--model NAME]
#                   [--encoder auto|nvenc|x264|x265] [--crf N] [--force]
#                   [--keep-frames] [--dry-run]
# DESCRIPTION
#     Increases the resolution of INPUT, preserving aspect ratio (width is set
#     automatically to keep the source ratio, rounded to an even number) and the
#     original audio track and frame rate.
#
#     Two backends, chosen with --mode:
#       fast (default)  ffmpeg Lanczos rescale. No extra dependencies. This is
#                       interpolation: it enlarges frames without synthesising
#                       new detail. Fast and universal.
#       ai              Real-ESRGAN via `realesrgan-ncnn-vulkan`: extracts every
#                       frame, super-resolves it on the GPU (native ×4), then
#                       re-assembles with the original audio. Produces genuine
#                       detail but needs the binary + a Vulkan GPU, is far slower,
#                       and writes large intermediate frames to disk.
#
#     The target is a HEIGHT: pick a preset with --scale (1080=1920×1080,
#     1440=2560×1440, 4k=3840×2160, 8k=7680×4320) or an exact --height PX. Both
#     backends end with an ffmpeg scale to that exact height.
#
#     8K is gated behind --force: it is enormous (33 MP/frame), slow, and rarely
#     worth it from a 720p source. You must opt in.
#
#     To test settings cheaply before a full (slow) render, process only a time
#     window with --start / --duration — e.g. upscale a 10-second sample of a
#     long clip, check the result, then run the whole thing.
# OPTIONS
#     -o, --output OUT    output file (default: INPUT with a .<scale>.mp4 suffix)
#     --mode MODE         fast (ffmpeg, default) | ai (Real-ESRGAN)
#     --scale PRESET      target height preset: 1080 | 1440 | 4k | 8k (default 4k)
#     --height PX         exact target height in pixels (overrides --scale)
#     --start T           start offset into the source: SS[.ms], MM:SS, or
#                         HH:MM:SS (default: beginning)
#     --duration T        length to process from --start, same time formats
#                         (default: to the end)
#     --model NAME        ai model: realesrgan-x4plus (photo, default),
#                         realesr-animevideov3 (anime/cartoon), realesrgan-x4plus-anime
#     --encoder ENC       auto (default) | nvenc | x264 | x265. auto uses NVENC
#                         when an NVIDIA GPU is present, else libx264.
#     --crf N             quality 0-51 (lower = better/bigger). Default 18 (x264/x265)
#                         or the NVENC cq equivalent.
#     --force             allow the 8K target (refused otherwise)
#     --keep-frames       keep the extracted/upscaled PNG frames (ai mode)
#     --dry-run           print the ffmpeg/realesrgan commands and exit
#     -h, --help          show this manpage
# EXIT STATUS
#     0  ok
#     1  bad input / missing dependency
#     2  usage error (bad option, missing argument, invalid value)
#     3  a subprocess failed
# ENVIRONMENT
#     Requires ffmpeg + ffprobe on PATH. --mode ai also requires the
#     realesrgan-ncnn-vulkan binary and a Vulkan-capable GPU. ST_VAR, if set,
#     hosts the scratch frame directory (var/tmp/upscale-video); else the system
#     temp dir is used.
#     REALESRGAN_BIN    path to realesrgan-ncnn-vulkan; searched first, then the
#                       tool's vendor/realesrgan/ dir, then PATH
#     REALESRGAN_URL    release zip deps.py downloads into vendor/realesrgan/
#                       when it installs the binary (default: the Real-ESRGAN
#                       v0.2.5.0 release asset for this platform)
#     VK_ICD_FILENAMES  extra Vulkan driver manifests deps.py inspects, besides
#                       the standard icd.d directories, to report GPU readiness
# EXAMPLES
#     upscale-video clip.mp4                          # 720p→4K, ffmpeg, NVENC
#     upscale-video clip.mp4 --scale 1080             # 720p→1080p
#     upscale-video clip.mp4 --mode ai --scale 4k     # Real-ESRGAN to 4K
#     upscale-video clip.mp4 --mode ai --scale 8k --force
#     upscale-video clip.mp4 --height 1600 --encoder x265 --crf 20
#     upscale-video clip.mp4 --mode ai --start 00:01:30 --duration 10  # 10s sample
#     upscale-video clip.mp4 --dry-run                # show commands only
# KEYWORDS
#     upscale super-resolution superresolution resolution rescale enlarge
#     realesrgan esrgan ncnn vulkan lanczos 4k 8k uhd 2160 4320 1080 720
#     nvenc ffmpeg video enhance sharpen frames gpu sample clip trim segment
#     window start duration seek ss
# SEE ALSO
#     make-video - media-dl - to-mp3 - st-man
# MANPAGE <<<

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

# Accepts SS[.ms] (e.g. 12, 12.5), MM:SS, or HH:MM:SS with optional fraction.
_TIME_RE = re.compile(r"^\d+(\.\d+)?$|^(\d+:)?\d{1,2}:\d{1,2}(\.\d+)?$")


def valid_time(s: str) -> bool:
    return bool(_TIME_RE.match(s))


def window_args(start: str | None, duration: str | None) -> "tuple[list[str], list[str]]":
    """ffmpeg seek/trim split into the parts that go BEFORE and AFTER an input.

    -ss before -i does a fast input-side seek; -t after -i caps the read
    duration. Returns (pre_input, post_input)."""
    pre = ["-ss", start] if start else []
    post = ["-t", duration] if duration else []
    return pre, post

# Target height presets. Width is derived from the source aspect ratio, so we
# only ever pin the height.
PRESETS = {
    "1080": 1080,
    "1440": 1440,
    "4k": 2160,
    "8k": 4320,
}

# Real-ESRGAN models shipped with realesrgan-ncnn-vulkan and their native scale.
AI_MODELS = {
    "realesrgan-x4plus": 4,
    "realesrgan-x4plus-anime": 4,
    "realesr-animevideov3": 4,
}

# The deps.py sidecar downloads the ai binary into vendor/; we search it here.
HERE = Path(__file__).resolve().parent
VENDOR = HERE / "vendor" / "realesrgan"
DEPS_SCRIPT = HERE / "deps.py"


def resolve_realesrgan() -> "tuple[Path | None, Path | None]":
    """Locate the realesrgan-ncnn-vulkan binary and its models dir, if present.
    Search order matches deps.py: $REALESRGAN_BIN, the tool's vendor/ dir, PATH.
    Returns (binary, models_dir); either element is None when not found."""
    candidates: list[Path] = []
    env = os.environ.get("REALESRGAN_BIN")
    if env:
        candidates.append(Path(env))
    candidates.append(VENDOR / "realesrgan-ncnn-vulkan")
    which = shutil.which("realesrgan-ncnn-vulkan")
    if which:
        candidates.append(Path(which))
    for b in candidates:
        if b.is_file() and os.access(b, os.X_OK):
            models = b.parent / "models"
            return b, (models if models.is_dir() else None)
    return None, None


def log(msg: str) -> None:
    print(f"upscale-video: {msg}", file=sys.stderr)


def die(msg: str, code: int = 1) -> "int":
    log(msg)
    return code


def have(binary: str) -> bool:
    return shutil.which(binary) is not None


def has_nvidia() -> bool:
    """True when an NVIDIA GPU is usable for NVENC encoding."""
    if not have("nvidia-smi"):
        return False
    try:
        return subprocess.run(
            ["nvidia-smi"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        ).returncode == 0
    except OSError:
        return False


def ffmpeg_has_encoder(name: str) -> bool:
    try:
        out = subprocess.run(
            ["ffmpeg", "-hide_banner", "-encoders"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
        ).stdout
    except OSError:
        return False
    return any(line.split()[1:2] == [name] for line in out.splitlines() if line.strip())


@dataclass
class Probe:
    width: int
    height: int
    fps: str          # kept as a rational string like "30000/1001" for exactness
    has_audio: bool


class ProbeError(RuntimeError):
    """ffprobe failed or reported no usable video stream."""


_RATIONAL = re.compile(r"\d+/\d+")


def _positive_dimension(stream: dict, key: str) -> int:
    value = stream.get(key)
    if type(value) is not int or value < 1:
        raise ProbeError(f"video stream has no valid {key} (got: {value!r})")
    return value


def probe(path: Path) -> Probe:
    """Read width/height/fps/audio via ffprobe (JSON), raising ProbeError on failure."""
    proc = subprocess.run(
        [
            "ffprobe", "-v", "error", "-print_format", "json",
            "-show_streams", str(path),
        ],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    if proc.returncode != 0:
        raise ProbeError(proc.stderr.strip() or "ffprobe failed")
    data = json.loads(proc.stdout)
    streams = data.get("streams", []) if isinstance(data, dict) else None
    if not isinstance(streams, list) or not all(isinstance(s, dict) for s in streams):
        raise ProbeError("unexpected ffprobe output: no stream list")
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    if v is None:
        raise ProbeError("no video stream found")
    width, height = _positive_dimension(v, "width"), _positive_dimension(v, "height")
    has_audio = any(s.get("codec_type") == "audio" for s in streams)
    fps = v.get("r_frame_rate") or v.get("avg_frame_rate") or "30/1"
    if not isinstance(fps, str) or not _RATIONAL.fullmatch(fps):
        raise ProbeError(f"video stream has no valid frame rate (got: {fps!r})")
    if fps in ("0/0", "0/1"):
        fps = "30/1"
    return Probe(width, height, fps, has_audio)


def video_encoder_args(encoder: str, crf: int) -> list[str]:
    """Map the chosen encoder to ffmpeg -c:v … args. 'auto' prefers NVENC."""
    if encoder == "auto":
        encoder = "nvenc" if (has_nvidia() and ffmpeg_has_encoder("h264_nvenc")) else "x264"
    if encoder == "nvenc":
        # NVENC uses -cq rather than -crf; p5 is a balanced quality preset.
        return ["-c:v", "h264_nvenc", "-preset", "p5", "-rc", "vbr",
                "-cq", str(crf), "-pix_fmt", "yuv420p"]
    if encoder == "x265":
        return ["-c:v", "libx265", "-preset", "medium", "-crf", str(crf),
                "-pix_fmt", "yuv420p"]
    # default: x264
    return ["-c:v", "libx264", "-preset", "medium", "-crf", str(crf),
            "-pix_fmt", "yuv420p"]


def run(cmd: list[str], dry_run: bool) -> int:
    log("$ " + " ".join(cmd))
    if dry_run:
        return 0
    return subprocess.run(cmd).returncode


def scale_filter(height: int) -> str:
    """Scale to the exact target height, width auto (even) via Lanczos."""
    return f"scale=-2:{height}:flags=lanczos"


def scratch_root() -> Path:
    st_var = os.environ.get("ST_VAR")
    base = Path(st_var) / "tmp" / "upscale-video" if st_var else Path(tempfile.gettempdir())
    base.mkdir(parents=True, exist_ok=True)
    return base


# --------------------------------------------------------------------------- #
# fast backend — pure ffmpeg
# --------------------------------------------------------------------------- #

def run_fast(src: Path, out: Path, target_h: int, enc_args: list[str],
             dry_run: bool, start: str | None, duration: str | None) -> int:
    pre, post = window_args(start, duration)
    cmd = [
        "ffmpeg", "-hide_banner", "-y",
        *pre, "-i", str(src), *post,
        "-vf", scale_filter(target_h),
        *enc_args,
        "-c:a", "copy",          # keep the original audio untouched
        "-movflags", "+faststart",
        str(out),
    ]
    rc = run(cmd, dry_run)
    return 0 if rc == 0 else 3


# --------------------------------------------------------------------------- #
# ai backend — Real-ESRGAN per frame, then re-mux
# --------------------------------------------------------------------------- #

def run_ai(src: Path, out: Path, target_h: int, model: str, native_scale: int,
           enc_args: list[str], info: Probe, keep_frames: bool,
           dry_run: bool, start: str | None, duration: str | None) -> int:
    binary, models_dir = resolve_realesrgan()
    if binary is None:
        return die(
            "mode 'ai' needs the realesrgan-ncnn-vulkan binary, which is not "
            "installed.\n"
            f"  Install it automatically:  python3 {DEPS_SCRIPT} --ai\n"
            "  (downloads the Real-ESRGAN ncnn-vulkan build into this tool's "
            "vendor/ dir; a Vulkan-capable GPU driver is needed to run it).\n"
            "  Or use --mode fast for an ffmpeg-only (interpolated) upscale."
        )

    work = Path(tempfile.mkdtemp(prefix="upscale-", dir=scratch_root()))
    frames_in = work / "in"
    frames_out = work / "out"
    frames_in.mkdir()
    frames_out.mkdir()
    log(f"scratch frame dir: {work}")

    pre, post = window_args(start, duration)
    try:
        # 1) explode source into PNG frames (lossless, so the model sees clean
        #    input). The --start/--duration window is applied HERE, so only the
        #    sampled frames get extracted and (expensively) upscaled.
        rc = run([
            "ffmpeg", "-hide_banner", "-y",
            *pre, "-i", str(src), *post,
            str(frames_in / "%08d.png"),
        ], dry_run)
        if rc != 0:
            return 3

        # 2) super-resolve every frame at the model's native scale (×4)
        sr_cmd = [
            str(binary),
            "-i", str(frames_in),
            "-o", str(frames_out),
            "-n", model,
            "-s", str(native_scale),
            "-f", "png",
        ]
        if models_dir is not None:
            sr_cmd += ["-m", str(models_dir)]  # use the vendored models, not CWD
        rc = run(sr_cmd, dry_run)
        if rc != 0:
            return 3

        # 3) reassemble: upscaled frames as video, original file as audio source.
        #    A final Lanczos scale trims the ×4 output to the EXACT target height.
        map_args = ["-map", "0:v:0"]
        audio_args = ["-an"]
        inputs = ["-framerate", info.fps, "-i", str(frames_out / "%08d.png")]
        if info.has_audio:
            # Seek/trim the audio to the SAME window so it lines up with the
            # sampled frames (the frames already cover only [start, start+dur]).
            inputs += [*pre, *post, "-i", str(src)]
            map_args += ["-map", "1:a:0"]
            audio_args = ["-c:a", "aac", "-b:a", "192k"]
        cmd = [
            "ffmpeg", "-hide_banner", "-y",
            *inputs,
            "-vf", scale_filter(target_h),
            *map_args,
            *enc_args,
            *audio_args,
            "-movflags", "+faststart",
            str(out),
        ]
        rc = run(cmd, dry_run)
        return 0 if rc == 0 else 3
    finally:
        if keep_frames or dry_run:
            if not dry_run:
                log(f"kept frames in {work}")
        else:
            shutil.rmtree(work, ignore_errors=True)


# --------------------------------------------------------------------------- #

def _bounded_int(low: int, high: int | None = None):
    """argparse type: an int in [low, high] (no upper bound when high is None)."""
    def parse(value: str) -> int:
        try:
            n = int(value)
        except ValueError:
            raise argparse.ArgumentTypeError(f"invalid int value: '{value}'") from None
        if n < low or (high is not None and n > high):
            raise argparse.ArgumentTypeError(
                f"must be a positive integer (got: {n})" if high is None
                else f"must be an integer from {low} to {high} (got: {n})")
        return n
    return parse


def main() -> int:
    p = argparse.ArgumentParser(add_help=False, description=__doc__.splitlines()[0])
    p.add_argument("input", type=Path, help="Source video file.")
    p.add_argument("-o", "--output", type=Path, help="Output file path.")
    p.add_argument("--mode", choices=("fast", "ai"), default="fast",
                   help="fast = ffmpeg Lanczos (default); ai = Real-ESRGAN.")
    p.add_argument("--scale", choices=tuple(PRESETS), default="4k",
                   help="Target height preset (default: 4k).")
    p.add_argument("--height", type=_bounded_int(1),
                   help="Exact target height in px (overrides --scale).")
    p.add_argument("--start", metavar="T",
                   help="Start offset (SS[.ms], MM:SS, HH:MM:SS). Process only "
                        "from here — useful to sample a clip before a full run.")
    p.add_argument("--duration", metavar="T",
                   help="Length to process from --start (same time formats).")
    p.add_argument("--model", choices=tuple(AI_MODELS), default="realesrgan-x4plus",
                   help="Real-ESRGAN model for --mode ai.")
    p.add_argument("--encoder", choices=("auto", "nvenc", "x264", "x265"),
                   default="auto", help="Video encoder (default: auto).")
    p.add_argument("--crf", type=_bounded_int(0, 51), default=18,
                   help="Quality; lower = better/bigger (default: 18).")
    p.add_argument("--force", action="store_true",
                   help="Allow the 8K target (refused without this).")
    p.add_argument("--keep-frames", action="store_true",
                   help="Keep extracted/upscaled PNG frames (ai mode).")
    p.add_argument("--dry-run", action="store_true",
                   help="Print the commands that would run, then exit.")
    args = p.parse_args()

    # Dependency floor: ffmpeg + ffprobe are needed by every path.
    for dep in ("ffmpeg", "ffprobe"):
        if not have(dep):
            return die(f"{dep} not found on PATH. Install it (e.g. "
                       f"`sudo apt install ffmpeg`).")

    if not args.input.is_file():
        return die(f"input not found: {args.input}")

    for label, val in (("--start", args.start), ("--duration", args.duration)):
        if val is not None and not valid_time(val):
            return die(f"{label} {val!r} is not a valid time "
                       "(use SS[.ms], MM:SS, or HH:MM:SS).")

    target_h = args.height if args.height else PRESETS[args.scale]
    if target_h % 2:
        return die(f"target height must be even (got {target_h}).")

    # 8K guardrail.
    is_8k = args.height is None and args.scale == "8k" or target_h >= 4320
    if is_8k and not args.force:
        return die("8K (≥4320p) is huge and slow; re-run with --force to confirm.")

    try:
        info = probe(args.input)
    except (ProbeError, json.JSONDecodeError) as e:
        return die(f"could not probe {args.input}: {e}")

    if target_h <= info.height:
        log(f"note: target {target_h}p is not larger than the source "
            f"{info.height}p — this will down/re-scale, not upscale.")

    # Default output name: <stem>.<scale>.mp4 next to the input.
    scale_tag = args.scale if args.height is None else f"{target_h}p"
    out = args.output or args.input.with_suffix(f".{scale_tag}.mp4")
    if out.resolve() == args.input.resolve():
        return die("output path equals input path; choose a different -o.")
    out.parent.mkdir(parents=True, exist_ok=True)

    enc_args = video_encoder_args(args.encoder, args.crf)

    window = ""
    if args.start or args.duration:
        window = (f"  window=[start={args.start or '0'}"
                  f"{' dur=' + args.duration if args.duration else ''}]")
    log(f"{info.width}x{info.height} → target {target_h}p  "
        f"mode={args.mode}  encoder={args.encoder}{window}  out={out}")

    if args.mode == "fast":
        rc = run_fast(args.input, out, target_h, enc_args, args.dry_run,
                      args.start, args.duration)
    else:
        rc = run_ai(args.input, out, target_h, args.model,
                    AI_MODELS[args.model], enc_args, info,
                    args.keep_frames, args.dry_run, args.start, args.duration)

    if rc == 0 and not args.dry_run:
        log(f"done → {out}")
    return rc


if __name__ == "__main__":
    sys.exit(main())
