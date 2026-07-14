#!/usr/bin/env python3
"""tts-dialogue — multi-voice dialogue text-to-speech with an expressive DSL.

Feed it a script (or a diarized transcript JSON) and get a produced
conversation: distinct voices per speaker, expressive delivery styles,
non-verbal sounds, natural pacing, aligned captions, and broadcast loudness
normalization — with pluggable TTS engines behind a single interface.

This file is the super-tools entry point. The implementation is a real,
pip-installable library that lives beside it in `src/ttsdialogue/`, and it stays
that way on purpose: it has 830 tests, a public Python API, and a life outside
this repo. The tool is a thin skin over its CLI, not a fork of it.
"""

from __future__ import annotations

# MANPAGE >>>
# NAME
#     tts-dialogue — render a written dialogue into a produced, multi-voice audio program
# SYNOPSIS
#     tts-dialogue SCRIPT [-o OUT] [-e xtts|f5|chatterbox] [-v TAG=VOICE ...]
#                  [--captions FILE] [--loudness streaming|r128] [--pacing natural|fixed]
#                  [--internal-pauses] [--master podcast|dry] [--seed N] [--dsl-help]
# DESCRIPTION
#     Turns a plain-text dialogue script into a finished audio program: one voice
#     per speaker, expressive delivery, conversational pacing, non-verbal sounds,
#     time-aligned captions, and a mastered, loudness-normalized mixdown.
#
#     A script is speaker-tagged lines. The DSL adds delivery on top:
#
#         [host]: Welcome to today's deep dive.
#         [guest|excited]: Thrilled to be here. (laugh) Let's get into it.
#         [pause: 1.0]
#         [host]: So — {slow}what actually changed{/slow} this year?
#
#       [tag]:            the speaker; each tag maps to a voice via -v
#       |style           turn-level delivery (excited, sad, angry, calm, whisper...)
#       {style}...{/style}  span-level delivery inside a line
#       (laugh)          non-verbal sound (laugh, chuckle, sigh, gasp, breath...)
#       [pause: N]       an explicit beat, in seconds
#
#     Run `tts-dialogue --dsl-help` for the full DSL, and `--list-styles` for the
#     delivery table.
#
#     TEXT is normalized before it reaches the engine, because the engines
#     disagree about how to read one: F5 and Chatterbox do none at all, and XTTS
#     reads "2026" as "two thousand and twenty-six". Numbers, dates, times,
#     money, units, phone numbers, fractions and Roman numerals are rewritten to
#     the single canonical spoken form, so a script reads identically on every
#     engine.
#
#     PACING is modelled, not fixed. Constant inter-turn silence is the most
#     audible "this was rendered" tell, so gaps are drawn from a log-normal and
#     shaped by context: answers to questions come fast, a trailed-off line holds
#     the floor, a topic change gets a real beat. --internal-pauses additionally
#     breaks a turn at its own prosodic boundaries (off by default; see CAVEATS).
#
#     LOUDNESS defaults to -16 LUFS ("streaming"), which suits spoken word on
#     headphones. That is NOT EBU R 128: the standard mandates -23.0 LUFS, and
#     -16 is 7 LU louder than it permits. Use --loudness r128 for broadcast
#     delivery. The delivered file is measured after encoding and reported, and a
#     miss against the target is a warning, not a silence.
# ENGINES
#     xtts        50+ built-in speakers or cloning from a reference file; 17
#                 languages; the default. Voices may be a built-in speaker name
#                 ("host=Andrew Chipper") or a path to reference audio.
#     f5          F5-TTS, zero-shot cloning; needs a reference per speaker.
#     chatterbox  Chatterbox Multilingual (23 langs incl. pt); clone-only, and it
#                 pins its own torch, so it runs in a SEPARATE venv that you point
#                 at with --chatterbox-python.
#
#     Engines are optional: the core is dependency-free (stdlib + ffmpeg). Run
#     `deps.py` to see what is present and install what is not.
# OPTIONS
#     -o, --output FILE     .wav/.mp3/.m4a/.ogg/.opus  (default: <script>.mp3)
#     -e, --engine NAME     xtts (default) | f5 | chatterbox
#     -v, --voice TAG=VOICE repeat per speaker; VOICE is a built-in name or a
#                           reference audio path. Style variants are allowed:
#                           "host.excited=refs/host_excited.wav"
#     -l, --language CODE   language code (default: en)
#     -d, --device DEV      auto | cuda | cpu
#     --captions FILE       write speaker-labeled .srt/.vtt aligned to the audio
#     --loudness TARGET     streaming (-16 LUFS, default) | r128 (-23 LUFS)
#     --no-normalize        skip loudness normalization entirely
#     --pacing MODE         natural (default, varied+seeded) | fixed
#     --internal-pauses     also pause WITHIN a turn, at its prosodic boundaries
#     --master MODE         podcast (shared space: de-ess + reflections) | dry
#     --sfx-dir DIR         real recordings for non-verbal sounds (laugh.wav, ...)
#     --styles FILE         JSON of custom styles, merged over the built-ins
#     --seed N              reproducible pacing/synthesis
#     --qa MODE             off | basic (default) | gate | best
#     --dsl-help            print the full script DSL and exit
#     --list-styles         print the delivery-style table and exit
# CAVEATS
#     --internal-pauses is OFF by default, and not because the pauses land in the
#     wrong places — they land where the phonology says they should. It is that
#     each fragment is synthesized as its own utterance, so the engine gives every
#     one of them utterance-final intonation: cut a sentence in two and you get
#     two falling contours where the speaker meant one. No engine here can be told
#     "pause, but keep the phrase open". Worth it on long, list-like turns; not on
#     tight conversational lines.
# EXAMPLES
#     tts-dialogue episode.txt
#     tts-dialogue episode.txt -o show.mp3 --captions show.srt
#     tts-dialogue episode.txt -v "host=Andrew Chipper" -v "guest=Daisy Studious"
#     tts-dialogue episode.txt -e f5 -v host=refs/host.wav -v guest=refs/guest.wav
#     tts-dialogue episode.txt --loudness r128            # broadcast: -23 LUFS
#     tts-dialogue transcript.json --sfx-dir refs/sfx     # diarized JSON input
#     tts-dialogue episode.txt --dsl-help                 # the DSL, in full
# FILES
#     src/ttsdialogue/   the library (pip-installable; the CLI is a thin wrapper)
#     demo/episode.txt   a short script exercising most of the DSL
#     deps.py            idempotent dependency check/installer for this tool
#     vendor/ffmpeg/     vendored ffmpeg+ffprobe when the system has none
# KEYWORDS
#     tts text-to-speech speech synthesis voice dialogue conversation podcast
#     narration audiobook xtts f5 chatterbox coqui clone cloning speaker
#     prosody pacing pause emotion style expressive nonverbal laugh sigh
#     captions subtitles srt vtt loudness lufs r128 ebu normalize master ffmpeg
# SEE ALSO
#     transcribe - to-mp3 - make-video - karaoke-subs - st-man
# MANPAGE <<<

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def main() -> int:
    """Delegate to the library CLI, with the tool's own package importable.

    `src/` goes on sys.path so the tool runs straight from the checkout even when
    nothing has been `pip install`ed — the same way the other multi-file tools in
    this repo run from source.
    """
    src = HERE / "src"
    if src.is_dir() and str(src) not in sys.path:
        sys.path.insert(0, str(src))

    try:
        from ttsdialogue.cli import main as cli_main
    except ImportError as e:  # pragma: no cover - environment problem, not logic
        print(
            f"tts-dialogue: cannot import the ttsdialogue package: {e}\n"
            f"Run {HERE / 'deps.py'} to check and install this tool's dependencies.",
            file=sys.stderr,
        )
        return 2

    return int(cli_main() or 0)


if __name__ == "__main__":
    raise SystemExit(main())
