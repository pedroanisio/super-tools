#!/usr/bin/env python3
"""Transcribe audio with WORD-LEVEL timestamps and emit a karaoke ASS subtitle.

Each word fills with the highlight color as it is spoken (ASS `\\kf` tag).
Pair this output with `make-video --ass <file>` to render the video.
"""

# MANPAGE >>>
# NAME
#     karaoke-subs — word-level karaoke ASS subtitles from audio (faster-whisper)
# NEEDS
#     binary: python3; faster-whisper and model; credential: none; service: model download on first use.
# SYNOPSIS
#     karaoke-subs AUDIO [-o OUT.ass] [-m MODEL] [-l LANG] [-d auto|cpu|cuda]
#                  [-c TYPE] [--max-chars N] [--font NAME] [--font-size N]
#                  [--base-color BGR] [--highlight-color BGR] [--no-cache]
# DESCRIPTION
#     Transcribes AUDIO with per-word timestamps and emits an ASS subtitle where
#     each word fills with the highlight color as it is spoken (\\kf karaoke tag).
#     Words are reflowed into cues no wider than --max-chars. Word timings are
#     cached to <audio>.words.json so re-styling skips re-transcription. Feed the
#     result to `make-video --ass <file>`. Default device is auto (CUDA if
#     available, else CPU) at int8.
# OPTIONS
#     -o, --output OUT.ass     output (default: AUDIO with its extension replaced
#                              by .karaoke.ass)
#     -m, --model NAME         tiny|base|small|medium|large-v3 (default small)
#     -l, --language CODE      language code (default: auto)
#     -d, --device DEV         auto|cpu|cuda (default auto)
#     -c, --compute-type T     int8|float16|... (default int8)
#     --font / --font-size     subtitle font family and size
#                              (default DejaVu Sans, 46)
#     --width / --height       PlayRes for the ASS (default 1280x720)
#     --base-color BGR         unsung word color, ASS &HBBGGRR (default white)
#     --highlight-color BGR    sung-fill color (default orange)
#     --max-chars N            reflow words into cues this wide (default 42)
#     --cache PATH             word-timing JSON cache (default: AUDIO with its
#                              extension replaced by .words.json); when it
#                              exists it is used regardless of -m/-l/-d/-c
#     --no-cache               ignore the cache and re-transcribe
#     -h, --help               show this manpage
# EXIT STATUS
#     0  wrote ass      1  audio not found / missing dependency      2  bad usage
#     Progress and the written path go to stderr; nothing is printed on stdout.
# ENVIRONMENT
#     The launcher adds the venv's bundled NVIDIA libs to LD_LIBRARY_PATH so CUDA
#     works when present; otherwise runs on CPU. It runs the tool-local .venv
#     python when present, else python3.
# KEYWORDS
#     karaoke subtitles ass word-level timestamps whisper faster-whisper
#     highlight lyrics sing-along transcribe audio captions kf
# SEE ALSO
#     make-video - transcribe - st-man
# MANPAGE <<<

import argparse
import json
import sys
from pathlib import Path
from types import SimpleNamespace

try:
    from faster_whisper import WhisperModel
except ImportError:
    print("Missing dependency. Install with:\n  pip install faster-whisper 'av>=11,<19'", file=sys.stderr)
    sys.exit(1)


class CacheError(ValueError):
    """The word-timing cache is not the JSON this tool writes."""


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def load_cache(path: Path) -> list[SimpleNamespace]:
    try:
        data = json.loads(path.read_text())
    except json.JSONDecodeError as exc:
        raise CacheError(f"not valid JSON ({exc})") from None
    segments = data.get("segments") if isinstance(data, dict) else None
    if not isinstance(segments, list):
        raise CacheError("missing a 'segments' list")
    materialized = []
    for i, seg in enumerate(segments):
        if not (isinstance(seg, dict) and isinstance(seg.get("text"), str)
                and _is_number(seg.get("end")) and isinstance(seg.get("words"), list)):
            raise CacheError(f"segment {i} needs text (string), end (number) and words (list)")
        words = []
        for j, w in enumerate(seg["words"]):
            if not (isinstance(w, dict) and isinstance(w.get("word"), str)
                    and _is_number(w.get("start")) and _is_number(w.get("end"))):
                raise CacheError(f"segment {i} word {j} needs word (string), start and end (numbers)")
            words.append(SimpleNamespace(word=w["word"], start=w["start"], end=w["end"]))
        materialized.append(SimpleNamespace(text=seg["text"], end=seg["end"], words=words))
    return materialized


def ass_ts(seconds: float) -> str:
    if seconds < 0:
        seconds = 0
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    cs = int(round((s - int(s)) * 100))
    if cs == 100:
        cs = 0
        s = int(s) + 1
        h, rem = divmod(h * 3600 + m * 60 + s, 3600)
        m, s = divmod(rem, 60)
    return f"{int(h)}:{int(m):02d}:{int(s):02d}.{cs:02d}"


def ass_escape(text: str) -> str:
    # ASS uses {} for override blocks; escape literal braces.
    return text.replace("{", "(").replace("}", ")")


def build_header(font: str, size: int, width: int, height: int,
                 base_color: str, highlight_color: str) -> str:
    """ASS header. Karaoke fills SecondaryColour -> PrimaryColour as `\\kf` advances."""
    return f"""[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
ScaledBorderAndShadow: yes
WrapStyle: 0

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,{font},{size},{highlight_color},{base_color},&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,3,2,2,80,80,{max(40, height // 10)},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def segments_to_karaoke_ass(segments, font: str, size: int, width: int, height: int,
                            base_color: str, highlight_color: str,
                            max_chars_per_line: int) -> str:
    """Build karaoke ASS from faster-whisper segments (with word timestamps)."""
    lines = [build_header(font, size, width, height, base_color, highlight_color)]

    for seg in segments:
        words = [w for w in (seg.words or []) if w.word.strip()]
        if not words:
            continue

        # Re-flow words into shorter cues so long segments don't fill the screen.
        bucket: list = []
        bucket_chars = 0
        cues: list[list] = []
        for w in words:
            piece = w.word
            if bucket and bucket_chars + len(piece) > max_chars_per_line:
                cues.append(bucket)
                bucket, bucket_chars = [], 0
            bucket.append(w)
            bucket_chars += len(piece)
        if bucket:
            cues.append(bucket)

        for cue_words in cues:
            start = cue_words[0].start
            end = cue_words[-1].end
            parts = []
            for w in cue_words:
                dur_cs = max(1, int(round((w.end - w.start) * 100)))
                parts.append(f"{{\\kf{dur_cs}}}{ass_escape(w.word.strip())} ")
            text = "".join(parts).rstrip()
            lines.append(
                f"Dialogue: 0,{ass_ts(start)},{ass_ts(end)},Default,,0,0,0,,{text}"
            )

    return "\n".join(lines) + "\n"


def main() -> int:
    p = argparse.ArgumentParser(description="Word-level karaoke ASS via faster-whisper.")
    p.add_argument("audio", type=Path)
    p.add_argument("-o", "--output", type=Path, help="Output .ass (default: <audio>.karaoke.ass)")
    p.add_argument("-m", "--model", default="small",
                   help="Whisper model: tiny, base, small, medium, large-v3 (default: small).")
    p.add_argument("-l", "--language", default=None, help="Language code (default: auto).")
    p.add_argument("-d", "--device", default="auto", choices=["auto", "cpu", "cuda"])
    p.add_argument("-c", "--compute-type", default="int8")
    p.add_argument("--font", default="DejaVu Sans")
    p.add_argument("--font-size", type=int, default=46)
    p.add_argument("--width", type=int, default=1280)
    p.add_argument("--height", type=int, default=720)
    p.add_argument("--base-color", default="&H00FFFFFF",
                   help="Unsung word color in ASS BGR hex (default: white).")
    p.add_argument("--highlight-color", default="&H0000A5FF",
                   help="Sung-fill color in ASS BGR hex (default: orange).")
    p.add_argument("--max-chars", type=int, default=42,
                   help="Reflow words into cues no wider than this many characters.")
    p.add_argument("--cache", type=Path,
                   help="Path to word-timing JSON cache. Default: <audio>.words.json. "
                        "If it exists, transcription is skipped.")
    p.add_argument("--no-cache", action="store_true", help="Ignore the cache and re-transcribe.")
    args = p.parse_args()

    if not args.audio.is_file():
        print(f"audio not found: {args.audio}", file=sys.stderr)
        return 1

    out = args.output or args.audio.with_suffix(".karaoke.ass")
    cache_path = args.cache or args.audio.with_suffix(".words.json")

    if cache_path.is_file() and not args.no_cache:
        print(f"loading cached word timings: {cache_path.name}", file=sys.stderr)
        try:
            materialized = load_cache(cache_path)
        except CacheError as exc:
            print(f"invalid word-timing cache {cache_path}: {exc}; "
                  "delete it or re-run with --no-cache", file=sys.stderr)
            return 1
    else:
        print(f"loading model: {args.model} ({args.device}, {args.compute_type})", file=sys.stderr)
        model = WhisperModel(args.model, device=args.device, compute_type=args.compute_type)

        print(f"transcribing with word timestamps: {args.audio.name}", file=sys.stderr)
        segments, info = model.transcribe(
            str(args.audio),
            language=args.language,
            vad_filter=True,
            beam_size=5,
            word_timestamps=True,
        )
        print(f"  language: {info.language} (p={info.language_probability:.2f}), "
              f"duration: {info.duration:.1f}s", file=sys.stderr)

        materialized = []
        for seg in segments:
            materialized.append(seg)
            if seg.words:
                print(f"  [{ass_ts(seg.end)}] {seg.text.strip()[:80]}", file=sys.stderr)

        cache_path.write_text(json.dumps({
            "segments": [
                {
                    "text": seg.text,
                    "end": seg.end,
                    "words": [{"word": w.word, "start": w.start, "end": w.end}
                              for w in (seg.words or [])],
                }
                for seg in materialized
            ]
        }))
        print(f"cached word timings: {cache_path.name}", file=sys.stderr)

    ass = segments_to_karaoke_ass(
        materialized, args.font, args.font_size, args.width, args.height,
        args.base_color, args.highlight_color, args.max_chars,
    )
    out.write_text(ass, encoding="utf-8")
    print(f"wrote: {out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
