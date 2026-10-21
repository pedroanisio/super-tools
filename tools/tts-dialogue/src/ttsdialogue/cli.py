"""Command-line interface — a thin wrapper over :func:`ttsdialogue.render`.

All real work lives in the library; this module only parses arguments,
configures logging, prints progress, and maps exceptions to exit codes
(2: usage/configuration, 1: runtime failure, 3: strict script warnings).
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

from . import __version__
from .audio import DEFAULT_LOUDNESS, LOUDNESS_PRESETS
from .docs import DSL_HELP
from .engines import XTTSEngine, available_engines, make_engine
from .errors import OptionsError, StrictWarningsError, TTSDialogueError
from .model import PauseDirective, SoundPart, SpeechPart
from .options import ProgressEvent, RenderOptions
from .render import preview_styles, render
from .script import ParsedScript, load_script
from .sounds import NONVERBAL, scan_sfx_dir
from .styles import format_styles_table, load_styles_file, merge_style_tables
from .voices import DEFAULT_VOICES, parse_voice_args

log = logging.getLogger(__name__)


def build_parser() -> argparse.ArgumentParser:
    langs = ", ".join(sorted(XTTSEngine.languages or ()))
    p = argparse.ArgumentParser(
        prog="tts-dialogue",
        description="Multi-voice dialogue TTS with an expressive-delivery DSL, "
        "pluggable engines (XTTS-v2 / F5-TTS / Chatterbox), and "
        "transcript input (see --dsl-help).",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    p.add_argument(
        "script",
        type=Path,
        nargs="?",
        help="Dialogue script ([tag]: lines) OR a transcript JSON file.",
    )
    p.add_argument(
        "--input-format",
        choices=["auto", "dialogue", "json"],
        default="auto",
        help="Input type. 'auto' detects .json transcripts by extension.",
    )
    p.add_argument(
        "-o",
        "--output",
        type=Path,
        help="Output .wav/.mp3/.m4a/.ogg/.opus. Default: <script>.mp3",
    )

    # Engine selection
    p.add_argument(
        "-e",
        "--engine",
        choices=available_engines(),
        default="xtts",
        help="TTS backend: 'xtts' (built-in voices + cloning, 17 langs); "
        "'f5' (F5-TTS, clone-only); 'chatterbox' (Chatterbox Multilingual, "
        "clone-only, 23 langs incl. pt — runs in an isolated venv).",
    )
    p.add_argument(
        "--f5-ckpt",
        type=Path,
        default=None,
        help="F5: custom checkpoint (.safetensors/.pt), e.g. a pt-br model.",
    )
    p.add_argument(
        "--f5-vocab",
        type=Path,
        default=None,
        help="F5: custom vocab file (default: the architecture's vocab).",
    )
    p.add_argument(
        "--f5-arch",
        choices=["F5TTS_v1_Base", "F5TTS_Base"],
        default="F5TTS_v1_Base",
        help="F5: base architecture of the checkpoint (auto-falls back).",
    )
    p.add_argument(
        "--ref-language",
        default=None,
        help="F5: language hint for transcribing voice references (e.g. pt). "
        "Default: auto-detect.",
    )
    p.add_argument(
        "--chatterbox-python",
        type=Path,
        default=None,
        help="Chatterbox: python interpreter of the isolated venv "
        "(default: ./.venv-chatterbox/bin/python or "
        "$TTSDIALOGUE_CHATTERBOX_PYTHON).",
    )
    p.add_argument(
        "--chatterbox-model",
        choices=("auto", "pt-br", "base-v3"),
        default="auto",
        help="Chatterbox: 'pt-br' is Resemble's Brazilian-Portuguese finetune "
        "(Portuguese only), 'base-v3' the 23-language v3 model; 'auto' (default) "
        "uses pt-br for --language pt and base-v3 otherwise.",
    )
    p.add_argument(
        "--chatterbox-allow-dummy-watermark",
        action="store_true",
        help="Chatterbox: run WITHOUT the Perth watermark. Default off: the "
        "watermark stays on, and a missing watermarker is an error.",
    )

    # Voices
    p.add_argument(
        "-v",
        "--voice",
        action="append",
        help="TAG=VOICE; repeat per speaker. VOICE is a built-in XTTS speaker "
        "name OR an audio reference for cloning (clone-only engines need a "
        "reference for every speaker). Style variants: "
        "'host.excited=refs/host_excited.wav'.",
    )
    p.add_argument("-l", "--language", default="en", help=f"Language code (xtts): {langs}.")
    p.add_argument(
        "-d",
        "--device",
        default="auto",
        choices=["auto", "cuda", "cpu"],
        help="Compute device (auto = cuda if available).",
    )

    # Pacing
    p.add_argument(
        "--gap",
        type=float,
        default=0.35,
        help="Silence between turns of different speakers (s).",
    )
    p.add_argument(
        "--same-gap",
        type=float,
        default=0.15,
        help="Silence between consecutive turns of the same speaker (s).",
    )
    p.add_argument(
        "--micro-gap",
        type=float,
        default=0.07,
        help="Breathing room between phrases within a turn (s).",
    )
    p.add_argument(
        "--sound-gap",
        type=float,
        default=0.12,
        help="Silence framing non-verbal sounds within a turn (s).",
    )
    p.add_argument(
        "--no-declick",
        action="store_true",
        help="Skip 8 ms declick fades at intra-turn part joins.",
    )
    p.add_argument(
        "--pacing",
        choices=["natural", "fixed"],
        default="natural",
        help="'natural' varies the gaps (seeded) and tightens them after a "
        "question; 'fixed' uses --gap/--same-gap verbatim.",
    )
    p.add_argument(
        "--gap-jitter",
        type=float,
        default=0.30,
        help="Spread of the natural-pacing gap variation (0 = none).",
    )
    p.add_argument(
        "--internal-pauses",
        action="store_true",
        help="Pause WITHIN a turn at its prosodic boundaries (commas, clause "
        "openers), not just between turns. Off by default: each fragment is "
        "synthesized separately, so the engine gives each one a sentence-final "
        "contour. Worth it on long list-like turns; not on tight dialogue.",
    )
    p.add_argument(
        "--internal-pause-scale",
        type=float,
        default=1.0,
        help="Multiplier on every within-turn pause (0 = none).",
    )

    # Mastering
    p.add_argument(
        "--master",
        choices=["podcast", "dry"],
        default="podcast",
        help="'podcast' puts every voice in one space (de-ess + early "
        "reflections); 'dry' is the bare concatenation.",
    )
    p.add_argument(
        "--no-room-tone",
        action="store_true",
        help="Leave the pacing gaps as digital silence (no noise floor).",
    )
    p.add_argument(
        "--room-tone-db",
        type=float,
        default=-57.0,
        help="Level of the room-tone bed (dBFS).",
    )
    p.add_argument(
        "--no-level-speakers",
        action="store_true",
        help="Skip matching speakers to a common level before normalization.",
    )

    # Delivery / sounds
    p.add_argument(
        "--speed",
        type=float,
        default=1.0,
        help="Global speech-speed multiplier (composes with styles).",
    )
    p.add_argument(
        "--styles",
        type=Path,
        default=None,
        help="JSON file of custom styles, merged over built-ins.",
    )
    p.add_argument(
        "--sfx-dir",
        type=Path,
        default=None,
        help="Directory of non-verbal sound files (laugh.wav, sigh_1.wav, ...). "
        "Variants rotate per occurrence.",
    )
    p.add_argument(
        "--nonverbal",
        default="auto",
        choices=["auto", "sfx", "voice", "off"],
        help="Sound policy: auto = sfx file if present else voiced "
        "onomatopoeia; sfx = files only; voice = voiced only; off = strip "
        "all sounds.",
    )
    p.add_argument(
        "--no-sfx-norm",
        action="store_true",
        help="Skip RMS-matching of --sfx-dir sounds to speech level.",
    )

    # Output / reliability
    p.add_argument(
        "--captions",
        type=Path,
        default=None,
        help="Write speaker-labeled subtitles (.srt or .vtt) aligned to the output audio.",
    )
    p.add_argument(
        "--seed",
        type=int,
        default=None,
        help="Random seed (improves run-to-run reproducibility).",
    )
    p.add_argument(
        "--retries",
        type=int,
        default=2,
        help="Retries per part on synthesis failure.",
    )
    p.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help="Persistent piece cache: re-runs only synthesize new/changed "
        "parts (resume after a crash or edit).",
    )
    p.add_argument(
        "--no-normalize",
        action="store_true",
        help="Skip loudness normalization.",
    )
    p.add_argument(
        "--loudness",
        choices=sorted(LOUDNESS_PRESETS),
        default=DEFAULT_LOUDNESS,
        help="Loudness target: 'streaming' (-16 LUFS, -1.5 dBTP; the default, "
        "right for spoken word on headphones) or 'r128' (-23 LUFS, -1 dBTP; "
        "the EBU R 128 broadcast standard). Note -16 LUFS is NOT R128 — the "
        "standard mandates -23.",
    )
    p.add_argument(
        "--no-clean",
        action="store_true",
        help="Skip typography/markdown text cleanup.",
    )
    p.add_argument(
        "--pronounce",
        type=Path,
        default=None,
        help='JSON map of extra spellings (e.g. {"RAG": "R.A.G."}), merged '
        "over the built-in acronym fixes (AI, API, ...).",
    )
    p.add_argument(
        "--no-acronyms",
        action="store_true",
        help="Disable acronym spelling-out (AI -> A.I., etc.).",
    )
    p.add_argument(
        "--no-verbalize",
        action="store_true",
        help="Disable spoken-form rewriting of numbers, times, dates, units "
        "and URLs (2026 -> 'twenty twenty-six').",
    )
    p.add_argument(
        "--qa",
        choices=["off", "basic", "gate", "best"],
        default="basic",
        help="Quality gating: 'basic' re-rolls parts that look truncated or "
        "garbled; 'gate' additionally transcribes each part and re-rolls the "
        "ones the ASR says are wrong; 'best' always keeps the best of "
        "--max-candidates takes. 'gate'/'best' need faster-whisper.",
    )
    p.add_argument(
        "--max-candidates",
        type=int,
        default=3,
        help="Takes to try when escalating a suspect part.",
    )
    p.add_argument(
        "--scorer",
        choices=["auto", "duration", "asr"],
        default="auto",
        help="How candidate takes are ranked ('auto' = asr when available).",
    )
    p.add_argument(
        "--strict",
        action="store_true",
        help="Treat script warnings (unknown styles/sounds) as errors.",
    )
    p.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="Only warnings and errors on stderr.",
    )
    p.add_argument("--debug", action="store_true", help="Verbose debug logging.")

    # Modes that exit early
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Parse and print the delivery plan, then exit.",
    )
    p.add_argument(
        "--dsl-help",
        action="store_true",
        help="Print the script DSL reference and exit.",
    )
    p.add_argument(
        "--list-styles",
        action="store_true",
        help="Print the style table (after --styles merge) and exit.",
    )
    p.add_argument(
        "--preview-styles",
        nargs=2,
        metavar=("WAV", "OUTDIR"),
        default=None,
        help="Render every style's fx onto WAV into OUTDIR and exit (no model "
        "load) — audition styles on real speech.",
    )
    p.add_argument(
        "--list-speakers",
        action="store_true",
        help="List the engine's built-in speakers and exit.",
    )
    return p


def _configure_logging(quiet: bool, debug: bool) -> None:
    level = logging.DEBUG if debug else logging.WARNING if quiet else logging.INFO
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(message)s"))
    pkg_logger = logging.getLogger("ttsdialogue")
    pkg_logger.setLevel(level)
    # Idempotent: main() may be called repeatedly in one process (tests, REPL).
    for h in [h for h in pkg_logger.handlers if isinstance(h, logging.StreamHandler)]:
        pkg_logger.removeHandler(h)
    pkg_logger.addHandler(handler)


def _load_user_styles(args: argparse.Namespace) -> dict[str, dict[str, object]] | None:
    return load_styles_file(args.styles) if args.styles else None


def _build_options(args: argparse.Namespace) -> RenderOptions:
    pronunciations = None
    if args.pronounce:
        try:
            pronunciations = json.loads(args.pronounce.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            raise OptionsError(f"--pronounce: could not load {args.pronounce}: {e}") from e
    return RenderOptions(
        engine=args.engine,
        device=args.device,
        voices=parse_voice_args(args.voice, defaults=DEFAULT_VOICES),
        language=args.language,
        gap=args.gap,
        same_gap=args.same_gap,
        micro_gap=args.micro_gap,
        sound_gap=args.sound_gap,
        declick=not args.no_declick,
        pacing=args.pacing,
        gap_jitter=args.gap_jitter,
        internal_pauses=args.internal_pauses,
        internal_pause_scale=args.internal_pause_scale,
        master=args.master,
        room_tone=not args.no_room_tone,
        room_tone_db=args.room_tone_db,
        level_speakers=not args.no_level_speakers,
        speed=args.speed,
        styles=_load_user_styles(args),
        sfx_dir=args.sfx_dir,
        nonverbal=args.nonverbal,
        sfx_norm=not args.no_sfx_norm,
        clean=not args.no_clean,
        acronyms=not args.no_acronyms,
        verbalize=not args.no_verbalize,
        pronunciations=pronunciations,
        seed=args.seed,
        retries=args.retries,
        cache_dir=args.cache_dir,
        strict=args.strict,
        qa=args.qa,
        max_candidates=args.max_candidates,
        scorer=args.scorer,
        normalize=not args.no_normalize,
        loudness=args.loudness,
        f5_arch=args.f5_arch,
        f5_ckpt=args.f5_ckpt,
        f5_vocab=args.f5_vocab,
        ref_language=args.ref_language,
        chatterbox_python=args.chatterbox_python,
        chatterbox_model=args.chatterbox_model,
        chatterbox_allow_dummy_watermark=args.chatterbox_allow_dummy_watermark,
    )


def _print_plan(parsed: ParsedScript, sfx_lib: dict[str, list[Path]]) -> None:
    per_speaker: dict[str, int] = {}
    for item in parsed.items:
        if isinstance(item, PauseDirective):
            print(f"  -- pause {item.seconds:.2f}s")
            continue
        per_speaker[item.speaker] = per_speaker.get(item.speaker, 0) + 1
        style_s = f"|{item.style}" if item.style else ""
        bits = []
        for part in item.parts:
            if isinstance(part, SpeechPart):
                sp = "+".join(part.styles)
                txt = part.text[:48] + ("..." if len(part.text) > 48 else "")
                bits.append(f"{{{sp}}}{txt!r}" if sp else repr(txt))
            elif isinstance(part, SoundPart):
                src = (
                    "sfx"
                    if part.name in sfx_lib
                    else ("voiced" if NONVERBAL.get(part.name) else "noise")
                )
                bits.append(f"({part.name}:{src})")
            else:
                bits.append(f"(pause:{part.seconds:g})")
        print(f"  [{item.speaker}{style_s}] " + "  ".join(bits))
    turns = parsed.turns
    print(
        f"\n{len(turns)} turns, {sum(len(t.text) for t in turns)} chars, "
        "speakers: " + ", ".join(f"{s}×{n}" for s, n in sorted(per_speaker.items())),
        file=sys.stderr,
    )


def _print_progress(ev: ProgressEvent) -> None:
    eta = ""
    if ev.eta_seconds is not None:
        eta = f" (eta ~{int(ev.eta_seconds // 60)}m{int(ev.eta_seconds % 60):02d}s)"
    style_s = f"|{ev.style}" if ev.style else ""
    print(
        f"[{ev.index + 1}/{ev.total}] {ev.speaker}{style_s}: {ev.preview}{eta}",
        file=sys.stderr,
    )


def _run_standalone_modes(args: argparse.Namespace) -> int | None:
    """Handle the exit-early modes; return an exit code or None to continue."""
    if args.dsl_help:
        print(DSL_HELP)
        return 0
    if args.list_styles:
        print(format_styles_table(merge_style_tables(_load_user_styles(args))))
        return 0
    if args.preview_styles:
        wav, outdir = args.preview_styles
        table = merge_style_tables(_load_user_styles(args))
        for dst in preview_styles(Path(wav), Path(outdir), table):
            print(f"  {dst.stem:<10} -> {dst}")
        log.info(
            "note: preview emulates style speed with atempo; real synthesis "
            "uses the engine's native speed parameter."
        )
        return 0
    if args.list_speakers:
        engine = make_engine(args.engine, args.device)
        if not engine.supports_builtin:
            log.warning("engine '%s' is clone-only — no built-in speakers.", engine.name)
            return 0
        with engine:
            engine.load()
            for name in engine.builtin_speakers():
                print(name)
        return 0
    return None


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    _configure_logging(args.quiet, args.debug)
    try:
        code = _run_standalone_modes(args)
        if code is not None:
            return code

        if not args.script:
            log.error("missing script argument (or use --list-speakers / --dsl-help).")
            return 2
        if not args.script.is_file():
            log.error("script not found: %s", args.script)
            return 1

        options = _build_options(args)
        options.validate()

        if args.dry_run:
            styles_table = merge_style_tables(options.styles)
            sfx_lib = scan_sfx_dir(options.sfx_dir)
            parsed = load_script(
                args.script,
                args.input_format,
                styles_table,
                set(NONVERBAL) | set(sfx_lib),
            )
            for w in parsed.warnings:
                log.warning("script: %s", w)
            if options.strict and parsed.warnings:
                raise StrictWarningsError(parsed.warnings)
            _print_plan(parsed, sfx_lib)
            return 0

        out = args.output or args.script.with_suffix(".mp3")
        parsed = load_script(
            args.script,
            args.input_format,
            merge_style_tables(options.styles),
            set(NONVERBAL) | set(scan_sfx_dir(options.sfx_dir)),
        )
        result = render(
            parsed,
            out,
            options,
            captions=args.captions,
            on_progress=_print_progress,
        )
        dur = result.duration
        dur_s = f" ({int(dur // 60)}m{int(dur % 60):02d}s)" if dur else ""
        if result.stats.qa_flagged:
            print(
                f"qa: {result.stats.qa_flagged} part(s) flagged, "
                f"{result.stats.qa_escalated} re-rolled "
                f"({result.stats.candidates} extra take(s))",
                file=sys.stderr,
            )
        print(f"wrote: {result.output}{dur_s}", file=sys.stderr)
        return 0
    except StrictWarningsError as e:
        log.error("%s", e)
        return 3
    except OptionsError as e:
        log.error("%s", e)
        return 2
    except TTSDialogueError as e:
        log.error("%s", e)
        return 1
    except KeyboardInterrupt:
        log.error("interrupted")
        return 130


if __name__ == "__main__":
    sys.exit(main())
