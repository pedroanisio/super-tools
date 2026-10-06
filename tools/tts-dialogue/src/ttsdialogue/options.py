"""Public option/result types for the programmatic API."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from .chatterbox_models import MODEL_CHOICES as CHATTERBOX_MODEL_CHOICES
from .audio import DEFAULT_LOUDNESS, ENCODERS, LOUDNESS_PRESETS, MASTER_MODES
from .errors import OptionsError
from .styles import StyleSpec

NONVERBAL_POLICIES = ("auto", "sfx", "voice", "off")
DEVICES = ("auto", "cuda", "cpu")
PACING_MODES = ("fixed", "natural")
QA_MODES = ("off", "basic", "gate", "best")
SCORERS = ("auto", "duration", "asr")

__all__ = [
    "DEVICES",
    "MASTER_MODES",
    "NONVERBAL_POLICIES",
    "PACING_MODES",
    "QA_MODES",
    "SCORERS",
    "Cue",
    "ProgressCallback",
    "ProgressEvent",
    "RenderOptions",
    "RenderResult",
    "RenderStats",
    "validate_output_path",
]


@dataclass(slots=True)
class RenderOptions:
    """Everything that shapes a render, minus the script and output paths.

    All fields have production-safe defaults; construct with only what you
    need::

        RenderOptions(engine="xtts", language="en",
                      voices={"host": "Andrew Chipper"})
    """

    # Engine
    engine: str = "xtts"
    device: str = "auto"
    #: speaker tag (or "tag.style" variant) → built-in speaker name or
    #: reference-audio path. Missing speakers are auto-assigned on engines
    #: with built-in voices; clone-only engines require every speaker.
    voices: Mapping[str, str] = field(default_factory=dict)
    language: str = "en"

    # Pacing (seconds)
    gap: float = 0.35  # between turns of different speakers
    same_gap: float = 0.15  # between consecutive turns of the same speaker
    micro_gap: float = 0.07  # between phrases within a turn
    sound_gap: float = 0.12  # framing non-verbal sounds within a turn
    declick: bool = True  # 8 ms fades at intra-turn part joins
    #: "natural" varies the gaps around the values above (log-normal, seeded) and
    #: shortens them after a question; "fixed" uses them verbatim. Constant gaps
    #: are metronomic, and over an episode that is the most audible "rendered" tell.
    pacing: str = "natural"
    gap_jitter: float = 0.30  # log-normal sigma; 0 = no jitter
    #: Break a turn at its own prosodic boundaries (commas, clause openers) and
    #: hold a short silence there, instead of reading it as one unbroken run.
    #: OFF by default, and not because the pauses are wrong — they land where the
    #: phonology says they should. It is that each fragment is synthesized as its
    #: own utterance, so the engine gives every one of them utterance-final
    #: intonation: cut a sentence in two and you get two falling contours where
    #: the speaker meant one. No engine here can be told "pause, but keep the
    #: phrase open". Turn it on for long, list-like turns where the win is worth
    #: the cost; leave it off for tight conversational lines.
    internal_pauses: bool = False
    internal_pause_scale: float = 1.0  # multiplier on every within-turn break

    # Mastering — applied once to the finished program, never to cached pieces.
    #: "podcast" puts every voice in one shared space (de-ess + early reflections);
    #: "dry" is the bare concatenation, for users doing their own mastering.
    master: str = "podcast"
    #: A continuous noise floor under the whole program. Without it the pacing
    #: silences are true digital zero (-91 dBFS), which no microphone produces —
    #: the floor audibly gates on and off at every gap.
    room_tone: bool = True
    room_tone_db: float = -57.0
    #: Match speakers to one level BEFORE loudness normalization, the way an
    #: engineer sets faders. Static, so it preserves the {quiet}/{loud} styles
    #: and the shaped laugh decays that a dynamic normalizer would flatten.
    level_speakers: bool = True

    # Delivery / sounds
    speed: float = 1.0  # global multiplier, composes with styles
    styles: Mapping[str, StyleSpec] | None = None  # merged over built-ins
    sfx_dir: Path | None = None
    nonverbal: str = "auto"  # auto | sfx | voice | off
    sfx_norm: bool = True  # RMS-match sfx files toward speech level

    # Text
    clean: bool = True  # typography/markdown cleanup
    acronyms: bool = True  # spell out initialisms (AI -> A.I.)
    pronunciations: Mapping[str, str] | None = None  # extra acronym mappings
    #: Rewrite numbers, times, dates, ranges, units and URLs into their spoken
    #: form. F5 and Chatterbox do no normalization at all, and XTTS reads "2026"
    #: as "two thousand and twenty-six" — so without this the same script reads
    #: differently on every engine.
    verbalize: bool = True

    # Reliability / reproducibility
    seed: int | None = None
    retries: int = 2
    cache_dir: Path | None = None
    strict: bool = False  # script warnings become errors
    #: Automatic quality gating of synthesized parts:
    #:   off   — ship whatever the engine emits (pre-0.3 behaviour)
    #:   basic — dependency-free sanity checks (clipping, truncation, babble
    #:           tails); a failed part is re-synthesized with a different seed
    #:   gate  — additionally transcribe each part and re-roll the ones the ASR
    #:           says are garbled, escalating only suspects to best-of-N
    #:   best  — always synthesize max_candidates takes and keep the best
    #: "gate"/"best" need faster-whisper (the `qa` or `f5` extra).
    qa: str = "basic"
    max_candidates: int = 3  # takes to try when escalating a suspect part
    scorer: str = "auto"  # auto | duration | asr

    # Output
    #: Loudness normalization on/off. NOT "EBU R128" — see `loudness` below.
    normalize: bool = True
    #: Which target to normalize to. "streaming" (-16 LUFS) is the default and is
    #: NOT the EBU R128 standard: R 128 mandates -23.0 LUFS, and -16 is 7 LU
    #: louder than it permits. -16 is the right level for spoken word played on
    #: headphones; "r128" is the right level for broadcast delivery. Calling the
    #: former "R128" — which this library used to do, in this very comment — is
    #: simply false, and left a broadcast user no way to reach the real target.
    loudness: str = DEFAULT_LOUDNESS

    # Engine-specific
    f5_arch: str = "F5TTS_v1_Base"
    f5_ckpt: Path | None = None
    f5_vocab: Path | None = None
    ref_language: str | None = None  # F5 reference-transcription hint
    chatterbox_python: Path | None = None  # isolated venv interpreter
    #: "auto" (Brazilian finetune for pt, base v3 otherwise), "pt-br" or "base-v3"
    chatterbox_model: str = "auto"
    #: explicit opt-out of the Perth watermark; the default keeps it ON
    chatterbox_allow_dummy_watermark: bool = False

    def validate(self) -> None:
        """Raise :class:`OptionsError` on invalid values (cheap, no I/O)."""
        if self.device not in DEVICES:
            raise OptionsError(f"device must be one of {DEVICES}, got {self.device!r}")
        if self.chatterbox_model not in CHATTERBOX_MODEL_CHOICES:
            raise OptionsError(
                f"chatterbox_model must be one of {CHATTERBOX_MODEL_CHOICES}, got {self.chatterbox_model!r}"
            )
        if self.nonverbal not in NONVERBAL_POLICIES:
            raise OptionsError(
                f"nonverbal must be one of {NONVERBAL_POLICIES}, got {self.nonverbal!r}"
            )
        if self.speed <= 0:
            raise OptionsError(f"speed must be > 0, got {self.speed}")
        if self.retries < 0:
            raise OptionsError(f"retries must be >= 0, got {self.retries}")
        for name in ("gap", "same_gap", "micro_gap", "sound_gap"):
            v = getattr(self, name)
            if v < 0:
                raise OptionsError(f"{name} must be >= 0, got {v}")
        if self.pacing not in PACING_MODES:
            raise OptionsError(f"pacing must be one of {PACING_MODES}, got {self.pacing!r}")
        if self.gap_jitter < 0:
            raise OptionsError(f"gap_jitter must be >= 0, got {self.gap_jitter}")
        if self.internal_pause_scale < 0:
            raise OptionsError(
                f"internal_pause_scale must be >= 0, got {self.internal_pause_scale}"
            )
        if self.master not in MASTER_MODES:
            raise OptionsError(f"master must be one of {MASTER_MODES}, got {self.master!r}")
        if self.room_tone_db > -30:
            # A "room tone" you can consciously hear is not room tone, it's noise.
            raise OptionsError(f"room_tone_db must be <= -30, got {self.room_tone_db}")
        if self.qa not in QA_MODES:
            raise OptionsError(f"qa must be one of {QA_MODES}, got {self.qa!r}")
        if self.max_candidates < 1:
            raise OptionsError(f"max_candidates must be >= 1, got {self.max_candidates}")
        if self.scorer not in SCORERS:
            raise OptionsError(f"scorer must be one of {SCORERS}, got {self.scorer!r}")
        if self.loudness not in LOUDNESS_PRESETS:
            raise OptionsError(
                f"loudness must be one of {sorted(LOUDNESS_PRESETS)}, got {self.loudness!r}"
            )


@dataclass(slots=True)
class RenderStats:
    """Piece-level counters for one render."""

    synthesized: int = 0
    cached: int = 0
    fx_processed: int = 0
    sounds: int = 0
    qa_flagged: int = 0  # parts the quality gate judged suspect
    qa_escalated: int = 0  # parts that were re-rolled as a result
    candidates: int = 0  # extra takes synthesized while escalating


@dataclass(slots=True)
class Cue:
    """One caption cue, aligned to the output audio."""

    start: float
    end: float
    speaker: str  # includes the style, e.g. "host (excited)"
    text: str


@dataclass(slots=True)
class RenderResult:
    """What :func:`ttsdialogue.render` returns."""

    output: Path
    duration: float | None  # seconds, if ffprobe is available
    stats: RenderStats
    warnings: list[str]  # script warnings (also logged)
    timeline: list[Cue]  # speech cues aligned to the output


@dataclass(slots=True)
class ProgressEvent:
    """Emitted once per turn as synthesis starts."""

    index: int  # 0-based turn index
    total: int  # total turns
    speaker: str
    style: str | None
    preview: str  # first ~60 chars of the turn text
    eta_seconds: float | None  # rough remaining-synthesis estimate


ProgressCallback = Callable[[ProgressEvent], None]


def validate_output_path(output: Path) -> None:
    """Raise :class:`OptionsError` for unsupported output containers."""
    if output.suffix.lower() not in ENCODERS:
        raise OptionsError(
            f"unsupported output format {output.suffix!r}; choose from {sorted(ENCODERS)}"
        )
