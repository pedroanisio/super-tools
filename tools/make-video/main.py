#!/usr/bin/env python3
"""Render a video from audio + SRT subtitles with synced visual effects.

Pipeline:
  1. Convert SRT -> styled ASS (fade in/out per line, optional karaoke highlight).
  2. ffmpeg renders: audio-reactive background (waveform / spectrum / bars / solid)
     + burned-in ASS subtitles + the audio track.
  3. Optional NVENC (NVIDIA GPU) encoding for speed.
"""

# MANPAGE >>>
# NAME
#     make-video — render audio + subtitles into a subtitled, audio-reactive video
# NEEDS
#     binary: python3, ffmpeg with libass; NVENC GPU for GPU mode; credential: none; service: none.
# SYNOPSIS
#     make-video AUDIO [SRT] [--ass FILE] [-o OUT.mp4] [--visual STYLE]
#                [--width PX] [--height PX] [--font NAME] [--font-size N]
#                [--fade-ms MS] [--karaoke] [--gpu] [--crf N]
# DESCRIPTION
#     Builds an MP4 from an audio track plus subtitles. The SRT is converted to a
#     styled ASS (per-line fade, optional karaoke fill); pass --ass to use a
#     ready-made ASS instead (e.g. word-level output from karaoke-subs). ffmpeg
#     renders an audio-reactive background (waveform / spectrum / bars, or a solid
#     color), burns in the subtitles, and muxes the audio. --gpu uses NVENC.
#     Defaults: SRT is AUDIO with its extension replaced by .srt, output the same
#     with .mp4. On the SRT path the converted ASS is written next to the output
#     (OUT with .ass) and kept. Progress and the written path go to stderr.
# OPTIONS
#     --ass FILE             use this ASS directly (skips SRT->ASS conversion)
#     -o, --output OUT.mp4   output path (default: AUDIO with .mp4)
#     --visual STYLE         solid|waveform|spectrum|bars (default waveform)
#     --bg-color C           background color (default 0x101820)
#     --width / --height     frame size (default 1280x720)
#     --font / --font-size   subtitle font family and size (default DejaVu Sans,
#                            42; SRT path only, like --fade-ms and --karaoke)
#     --fade-ms MS           per-line fade in/out, 0 disables (default 200)
#     --karaoke              approximate per-line karaoke fill (SRT path)
#     --gpu                  encode with NVENC (h264_nvenc, preset p5)
#     --crf N                quality, lower is better (default 20): x264 -crf,
#                            or NVENC -cq with --gpu
#     --preset P             x264 preset (default medium); ignored with --gpu
#     -h, --help             show this manpage
# EXIT STATUS
#     0  wrote video      1  ffmpeg/inputs missing      2  bad usage
#     other  ffmpeg error code
# ENVIRONMENT
#     Requires ffmpeg on PATH (built with libass); --gpu needs an NVENC GPU.
# KEYWORDS
#     video render subtitles srt ass karaoke ffmpeg waveform spectrum
#     visualization audio caption burn-in nvenc mp4 podcast
# SEE ALSO
#     karaoke-subs - transcribe - to-mp3 - st-man
# MANPAGE <<<

import argparse
import re
import shutil
import subprocess
import sys
from pathlib import Path

SRT_TIME = re.compile(r"(\d{2}):(\d{2}):(\d{2})[,.](\d{3})")


def srt_to_ass(srt_path: Path, ass_path: Path, font: str, size: int,
               width: int, height: int, fade_ms: int, karaoke: bool) -> None:
    """Convert SRT to ASS with fade-in/out and (optional) karaoke highlight."""
    raw = srt_path.read_text(encoding="utf-8", errors="replace")
    # Split into cues (separated by blank lines).
    blocks = re.split(r"\n\s*\n", raw.strip())

    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,{font},{size},&H00FFFFFF,&H0000A5FF,&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,3,2,2,80,80,{max(40, height // 12)},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

    def ass_ts(srt_ts: str) -> str:
        m = SRT_TIME.match(srt_ts)
        if not m:
            return "0:00:00.00"
        h, mi, s, ms = m.groups()
        return f"{int(h)}:{int(mi):02d}:{int(s):02d}.{int(ms) // 10:02d}"

    events: list[str] = []
    for block in blocks:
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        if len(lines) < 2:
            continue
        # Line 0 = index (skip), line 1 = "start --> end", rest = text.
        timing = lines[1] if "-->" in lines[1] else lines[0]
        if "-->" not in timing:
            continue
        start_s, _, end_s = timing.partition("-->")
        text_lines = lines[2:] if "-->" in lines[1] else lines[1:]
        text = "\\N".join(text_lines).replace("{", "(").replace("}", ")")

        effect_tags = []
        if fade_ms > 0:
            effect_tags.append(f"\\fad({fade_ms},{fade_ms})")
        if karaoke:
            # Approximate karaoke: highlight over the cue's duration in centiseconds.
            try:
                def to_cs(ts: str) -> int:
                    m = SRT_TIME.match(ts.strip())
                    h, mi, s, ms = m.groups()
                    return (int(h) * 3600 + int(mi) * 60 + int(s)) * 100 + int(ms) // 10
                duration_cs = max(1, to_cs(end_s) - to_cs(start_s))
                effect_tags.append(f"\\kf{duration_cs}")
            except Exception:
                pass

        prefix = "{" + "".join(effect_tags) + "}" if effect_tags else ""
        events.append(
            f"Dialogue: 0,{ass_ts(start_s.strip())},{ass_ts(end_s.strip())},Default,,0,0,0,,{prefix}{text}"
        )

    ass_path.write_text(header + "\n".join(events) + "\n", encoding="utf-8")


def build_filter(visual: str, width: int, height: int, color: str) -> str:
    """ffmpeg filter graph that produces a video stream of size WxH driven by audio."""
    if visual == "solid":
        # Just a colored canvas; needs no audio input.
        return f"color=c={color}:s={width}x{height}:r=30[bg]"

    if visual == "waveform":
        return (
            f"color=c={color}:s={width}x{height}:r=30[bg];"
            f"[0:a]showwaves=s={width}x{height // 3}:mode=cline:colors=white|0x00A5FF:rate=30,format=yuva420p[wave];"
            f"[bg][wave]overlay=0:H-h:format=auto[bgv]"
        )

    if visual == "spectrum":
        return (
            f"color=c={color}:s={width}x{height}:r=30[bg];"
            f"[0:a]showspectrum=s={width}x{height // 2}:mode=combined:color=intensity:slide=scroll:scale=log,format=yuva420p[spec];"
            f"[bg][spec]overlay=0:H-h:format=auto[bgv]"
        )

    if visual == "bars":
        return (
            f"color=c={color}:s={width}x{height}:r=30[bg];"
            f"[0:a]showfreqs=s={width}x{height // 3}:mode=bar:ascale=log:fscale=log:colors=0x00A5FF,format=yuva420p[freq];"
            f"[bg][freq]overlay=0:H-h:format=auto[bgv]"
        )

    raise ValueError(f"unknown visual: {visual}")


# libavutil's WHITESPACES: av_get_token trims these at both ends of a token unless escaped.
FFMPEG_WHITESPACES = " \n\t\r"


def ffmpeg_escape(text: str, special: str) -> str:
    """Backslash-escape TEXT for one ffmpeg parse level, as av_escape(AV_ESCAPE_MODE_BACKSLASH) does.

    Escapes every character in SPECIAL, the two escape characters ``\\`` and ``'``,
    and whitespace at either end (which the tokenizer would otherwise trim).
    """
    out: list[str] = []
    last = len(text) - 1
    for i, c in enumerate(text):
        at_end = i == 0 or i == last
        if c in special or c in "'\\" or (at_end and c in FFMPEG_WHITESPACES):
            out.append("\\")
        out.append(c)
    return "".join(out)


def filter_arg(value: str) -> str:
    """Escape VALUE as one filter option value inside a filtergraph.

    Level 1 is the filter's option list (split on ``:``); level 2 is the
    filtergraph description (split on ``[],;``), applied to the level-1 result.
    """
    return ffmpeg_escape(ffmpeg_escape(value, ":"), "[],;")


def subtitles_filter(ass: Path) -> str:
    """The ``ass`` filter burning in ASS. The explicit key keeps a path with ``=`` from reading as an option name."""
    return f"ass=filename={filter_arg(str(ass))}"


def render_graph(visual: str, width: int, height: int, color: str, ass: Path) -> str:
    """Full -filter_complex graph: background (from input 0) with ASS burned in, output label [v].

    For ``solid``, input 0 is a color source; otherwise input 0 is the audio.
    """
    if visual == "solid":
        return f"[0:v]{subtitles_filter(ass)}[v]"
    return f"{build_filter(visual, width, height, color)};[bgv]{subtitles_filter(ass)}[v]"


def main() -> int:
    p = argparse.ArgumentParser(description="Render audio + SRT into a subtitled video.")
    p.add_argument("audio", type=Path, help="Audio file (mp3/m4a/wav/...).")
    p.add_argument("srt", type=Path, nargs="?", help="SRT subtitle file. Default: <audio>.srt")
    p.add_argument("--ass", type=Path, help="Use this ASS file directly (skips SRT->ASS conversion).")
    p.add_argument("-o", "--output", type=Path, help="Output mp4. Default: <audio>.mp4")
    p.add_argument("--visual", choices=["solid", "waveform", "spectrum", "bars"], default="waveform",
                   help="Audio-reactive background style (default: waveform).")
    p.add_argument("--bg-color", default="0x101820", help="Background color (default: 0x101820, dark navy).")
    p.add_argument("--width", type=int, default=1280)
    p.add_argument("--height", type=int, default=720)
    p.add_argument("--font", default="DejaVu Sans", help="Subtitle font family.")
    p.add_argument("--font-size", type=int, default=42)
    p.add_argument("--fade-ms", type=int, default=200, help="Per-line fade in/out, ms. 0 disables.")
    p.add_argument("--karaoke", action="store_true",
                   help="Per-line karaoke fill (approximate; SRT lacks word-level timing).")
    p.add_argument("--gpu", action="store_true", help="Use NVENC (h264_nvenc) for encoding.")
    p.add_argument("--crf", type=int, default=20, help="Quality (lower = better, x264 only).")
    p.add_argument("--preset", default="medium", help="Encoder preset.")
    args = p.parse_args()

    if shutil.which("ffmpeg") is None:
        print("ffmpeg not found.", file=sys.stderr)
        return 1
    if not args.audio.is_file():
        print(f"audio not found: {args.audio}", file=sys.stderr)
        return 1

    out = args.output or args.audio.with_suffix(".mp4")

    if args.ass:
        if not args.ass.is_file():
            print(f"ass not found: {args.ass}", file=sys.stderr)
            return 1
        ass = args.ass
        print(f"using ASS: {ass.name}", file=sys.stderr)
    else:
        srt = args.srt or args.audio.with_suffix(".srt")
        if not srt.is_file():
            print(f"srt not found: {srt}", file=sys.stderr)
            return 1
        ass = out.with_suffix(".ass")
        print(f"building ASS from SRT: {ass.name}", file=sys.stderr)
        srt_to_ass(srt, ass, args.font, args.font_size, args.width, args.height,
                   args.fade_ms, args.karaoke)

    # Burn the ASS on top of the background.
    full_filter = render_graph(args.visual, args.width, args.height, args.bg_color, ass)

    if args.visual == "solid":
        # No audio-driven visual, but ass still needs a video stream.
        inputs = ["-f", "lavfi", "-i", f"color=c={args.bg_color}:s={args.width}x{args.height}:r=30",
                  "-i", str(args.audio)]
        map_args = ["-map", "[v]", "-map", "1:a"]
    else:
        inputs = ["-i", str(args.audio)]
        map_args = ["-map", "[v]", "-map", "0:a"]

    if args.gpu:
        video_codec = ["-c:v", "h264_nvenc", "-preset", "p5", "-cq", str(args.crf), "-b:v", "0"]
    else:
        video_codec = ["-c:v", "libx264", "-preset", args.preset, "-crf", str(args.crf)]

    cmd = [
        "ffmpeg", "-y",
        *inputs,
        "-filter_complex", full_filter,
        *map_args,
        *video_codec,
        "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k",
        "-shortest",
        "-movflags", "+faststart",
        str(out),
    ]

    print("rendering:", " ".join(cmd), file=sys.stderr)
    result = subprocess.run(cmd)
    if result.returncode != 0:
        print("ffmpeg failed.", file=sys.stderr)
        return result.returncode

    print(f"\nwrote: {out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
