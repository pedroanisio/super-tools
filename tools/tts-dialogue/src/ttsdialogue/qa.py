"""Automatic quality gating of synthesized parts.

Neural TTS output varies take to take: a truncated line, runaway repetition, a
skipped or garbled word, a long noise tail after the sentence has ended. One
such artifact breaks the illusion for the whole render, and "is the file bigger
than 1 KB?" — the only gate the renderer had — catches none of them.

Two layers, both optional, both dependency-free by default:

- :func:`check_part` — signal-level sanity checks (stdlib ``wave``, with an
  ffmpeg fallback for wavs it cannot decode). Flags a take as *obviously* broken.
- :class:`Scorer` — ranks N candidate takes of one part so the caller can keep
  the argmax. ``duration`` is dep-free and deterministic; ``asr`` round-trips the
  audio through faster-whisper and scores by word error rate — the only check
  that verifies the engine said *the words*, rather than merely producing
  speech-shaped sound (which is all a MOS predictor can tell you).

Thresholds here are deliberately WIDE. A false positive costs a re-synthesis, or
a good take losing to a worse one, so every bound errs toward passing.

Pure and standalone: nothing from render/options is imported — the caller passes
the primitives (text, speed, its running chars/sec estimate) in.
"""

from __future__ import annotations

import importlib.util
import math
import struct
import subprocess
import threading
import wave
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from .errors import DependencyError, OptionsError

# ─────────────────────────────────────────────────────────────────────────────
# Expected-duration model
# ─────────────────────────────────────────────────────────────────────────────

# Read speech runs ~14-18 characters/second; 16 is the middle of that band.
DEFAULT_SECS_PER_CHAR = 1.0 / 16.0

# Bounds without a run-level estimate: nobody speaks faster than _CPS_MAX, and
# anything slower than _CPS_MIN is babble, not delivery. Plus a flat slack for
# the leading/trailing padding engines emit and for very short lines, where a
# single drawn-out word swamps any rate model.
_CPS_MAX = 28.0
_CPS_MIN = 7.0
_SLACK_SEC = 1.0

# With a caller-supplied EMA the model is calibrated to this run/voice/engine,
# so the band can close in — but still generously (prosody varies per line).
_EMA_LO = 0.55
_EMA_HI = 1.80
_EMA_SLACK = 0.50

# One hanzi/kana/hangul syllable carries about 3 latin characters' worth of
# speech time. Without the weight every CJK part reads as "too-long".
_CJK_WEIGHT = 3.0
_CJK_RANGES = (
    (0x3040, 0x30FF),  # hiragana + katakana
    (0x3400, 0x4DBF),  # CJK ext. A
    (0x4E00, 0x9FFF),  # CJK unified ideographs
    (0xAC00, 0xD7AF),  # hangul syllables
    (0xF900, 0xFAFF),  # CJK compatibility ideographs
)

# ─────────────────────────────────────────────────────────────────────────────
# Signal thresholds
# ─────────────────────────────────────────────────────────────────────────────

_FULL_SCALE = 32768.0
_CLIP_LEVEL = 32000  # |s| within 0.23 dB of full scale
_CLIP_RATIO = 0.005  # a properly limited master never parks 0.5% of samples there

_WINDOW_SEC = 0.025  # analysis window (one pitch period is well under this)
# Audibility gate: an absolute noise floor, RAISED to a fraction of this part's
# own peak. The relative term is what keeps a hot take's reverb/noise tail — which
# clears -45 dBFS easily — from being counted as a second utterance. It can only
# tighten the gate: a take whose whole body sits under -45 dBFS is inaudible, and
# reporting it as "empty" is the right answer.
_FLOOR_DBFS = -45.0
_FLOOR_REL = 0.02  # ...or 2% (-34 dB) of this part's own peak, whichever is louder
_MIN_GAP = 0.06  # shorter silences are inside a word, not between segments
_MIN_SEG = 0.05  # shorter blips are clicks, not speech

_MAX_SILENCE = 0.65  # above this fraction of dead air, the take is mostly nothing

# A babble tail sits after a suspiciously long gap. Real intra-part pauses stay
# well under _TAIL_GAP (deliberate pauses are separate DSL parts).
_TAIL_GAP = 0.70
_TAIL_MIN = 0.25
# ...but whatever follows that gap has to be an ADDENDUM. If most of the take's
# audible content lands after the pause, that is the rest of the line being
# delivered after a long beat, and calling it noise throws away a good take.
_TAIL_SHARE = 0.50

# The fallback decoder: one ffmpeg pass to raw PCM, at the pipeline's own rate.
# Resampling preserves durations, so nothing downstream needs the native rate.
_FALLBACK_RATE = 24000
_FFMPEG_TIMEOUT = 60.0


def _is_cjk(ch: str) -> bool:
    o = ord(ch)
    return any(lo <= o <= hi for lo, hi in _CJK_RANGES)


def _sane(value: float | None, default: float) -> float:
    """Positive and finite, or ``default``.

    Guards every arithmetic path below against a caller's 0, -1, NaN or inf —
    an infinite speed silently collapses the duration band to (0, slack) and
    flags every good take as "too-long".
    """
    if value is None or not math.isfinite(value) or value <= 0:
        return default
    return value


def _speech_chars(text: str) -> float:
    """Characters weighted by the speech time they carry.

    Whitespace is collapsed but still counted — the chars/sec figures this model
    rests on are quoted over ordinary text, spaces and punctuation included.
    Text with no alphanumerics at all (``""``, ``"..."``) carries no speech and
    returns 0, which switches the duration checks off rather than inventing a
    tiny expected duration for them.
    """
    if not text or not any(ch.isalnum() for ch in text):
        return 0.0
    return sum(_CJK_WEIGHT if _is_cjk(ch) else 1.0 for ch in " ".join(text.split()))


def _expected_secs(text: str, speed: float, secs_per_char: float | None) -> float:
    """Best single guess at how long ``text`` should take to say (0 = no model)."""
    spc = _sane(secs_per_char, DEFAULT_SECS_PER_CHAR)
    return _speech_chars(text) * spc / _sane(speed, 1.0)


def _duration_bounds(
    text: str, speed: float, secs_per_char: float | None
) -> tuple[float, float] | None:
    """Plausible (min, max) seconds of *audible* speech, or None if the text
    carries no signal to model against (empty, whitespace, punctuation only)."""
    chars = _speech_chars(text)
    if chars <= 0:
        return None
    speed = _sane(speed, 1.0)
    if _sane(secs_per_char, 0.0):
        expected = chars * _sane(secs_per_char, 0.0) / speed
        return expected * _EMA_LO, expected * _EMA_HI + _EMA_SLACK
    return chars / (_CPS_MAX * speed), chars / (_CPS_MIN * speed) + _SLACK_SEC


# ─────────────────────────────────────────────────────────────────────────────
# Analysis
# ─────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class _Analysis:
    duration: float
    speech: float  # total audible seconds (padding and gaps excluded)
    segments: list[tuple[float, float]]
    clip_ratio: float  # fraction of near-full-scale samples


def _segments(
    mono: Sequence[int], rate: int, peak: int
) -> tuple[list[tuple[float, float]], float]:
    """Audible spans, from windowed RMS against the audibility gate above."""
    floor = max(10.0 ** (_FLOOR_DBFS / 20.0) * _FULL_SCALE, _FLOOR_REL * peak)
    win = max(1, int(rate * _WINDOW_SEC))
    step = win / rate
    duration = len(mono) / rate

    runs: list[tuple[float, float]] = []
    start: int | None = None
    for i in range(math.ceil(len(mono) / win)):
        chunk = mono[i * win : (i + 1) * win]
        loud = math.sqrt(sum(x * x for x in chunk) / len(chunk)) >= floor
        if loud and start is None:
            start = i
        elif not loud and start is not None:
            runs.append((start * step, i * step))
            start = None
    if start is not None:
        runs.append((start * step, duration))

    merged: list[tuple[float, float]] = []
    for a, b in runs:
        if merged and a - merged[-1][1] < _MIN_GAP:
            merged[-1] = (merged[-1][0], min(b, duration))
        else:
            merged.append((a, min(b, duration)))
    return [(a, b) for a, b in merged if b - a >= _MIN_SEG], duration


def _decode_wave(path: Path) -> tuple[list[int], int] | None:
    """Pure-stdlib path: the pipeline's own format (mono/stereo s16 PCM).

    Returns per-frame |amplitude| and the sample rate, or None for anything
    ``wave`` will not decode (8/24/32-bit, non-PCM, truncated, not a wav).
    """
    try:
        with wave.open(str(path), "rb") as w:
            if w.getsampwidth() != 2:
                return None  # 8/24/32-bit: let ffmpeg deal with it
            rate, channels, frames = w.getframerate(), w.getnchannels(), w.getnframes()
            if rate <= 0 or frames <= 0 or channels <= 0:
                return None
            raw = w.readframes(frames)
    except (OSError, ValueError, EOFError, wave.Error):
        return None

    count = len(raw) // 2
    if count < channels:
        return None
    samples: tuple[int, ...] = struct.unpack(f"<{count}h", raw[: count * 2])
    if channels == 1:
        return [abs(s) for s in samples], rate
    # fold to the loudest channel per frame — an artifact in either one counts
    return [
        max(abs(s) for s in samples[i : i + channels])
        for i in range(0, count - channels + 1, channels)
    ], rate


def _decode_ffmpeg(path: Path) -> tuple[list[int], int] | None:
    """Fallback for anything stdlib ``wave`` won't decode.

    Decodes to raw s16 rather than asking ffmpeg's own ``silencedetect``, so both
    paths run the *same* analysis: an exotic-format take gets its clipping and its
    peak-relative silence gate measured exactly like the pipeline's own wavs.
    One subprocess, and it is the only place qa needs a binary at all.
    """
    try:
        proc = subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-i",
                str(path),
                "-map",
                "0:a:0",
                "-f",
                "s16le",
                "-acodec",
                "pcm_s16le",
                "-ac",
                "1",
                "-ar",
                str(_FALLBACK_RATE),
                "-",
            ],
            capture_output=True,
            timeout=_FFMPEG_TIMEOUT,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None  # ffmpeg absent, hung, or handed an impossible path
    if proc.returncode != 0 or len(proc.stdout) < 2:
        return None
    count = len(proc.stdout) // 2
    samples: tuple[int, ...] = struct.unpack(f"<{count}h", proc.stdout[: count * 2])
    return [abs(s) for s in samples], _FALLBACK_RATE


def _analyze(wav: Path) -> _Analysis | None:
    """None when the file is missing, unreadable, or carries no decodable audio."""
    if not wav.is_file():  # also absorbs bad paths (NUL bytes, name too long)
        return None
    pcm = _decode_wave(wav) or _decode_ffmpeg(wav)
    if pcm is None:
        return None
    mono, rate = pcm
    if not mono or rate <= 0:
        return None
    segs, duration = _segments(mono, rate, max(mono))
    return _Analysis(
        duration=duration,
        speech=sum(b - a for a, b in segs),
        segments=segs,
        clip_ratio=sum(1 for s in mono if s >= _CLIP_LEVEL) / len(mono),
    )


def _has_trailing_noise(segments: list[tuple[float, float]], speech: float) -> bool:
    """A burst — or a train of them — hanging off the end after a long gap.

    Scans back to the LAST gap wide enough to read as an end-of-utterance boundary,
    rather than comparing only the final pair of segments: engines rarely emit the
    babble in one piece, and a tail that stutters out in two bursts 0.1 s apart
    otherwise presents a *short* final gap and slips through untouched.
    """
    for i in range(len(segments) - 1, 0, -1):
        if segments[i][0] - segments[i - 1][1] >= _TAIL_GAP:
            tail = sum(b - a for a, b in segments[i:])
            return _TAIL_MIN <= tail <= _TAIL_SHARE * speech
    return False


def _flags(a: _Analysis, text: str, speed: float, secs_per_char: float | None) -> list[str]:
    flags: list[str] = []
    if a.clip_ratio > _CLIP_RATIO:
        flags.append("clipping")

    bounds = _duration_bounds(text, speed, secs_per_char)
    if bounds is not None:
        lo, hi = bounds
        if a.speech < lo:
            flags.append("too-short")
        elif a.speech > hi:
            flags.append("too-long")

    if a.duration > 0 and 1.0 - a.speech / a.duration > _MAX_SILENCE:
        flags.append("silence-ratio")

    if _has_trailing_noise(a.segments, a.speech):
        flags.append("trailing-noise")
    return flags


def check_part(
    wav: Path,
    text: str,
    speed: float = 1.0,
    *,
    secs_per_char: float | None = None,
) -> list[str]:
    """Cheap dependency-free sanity checks. Returns flag strings; [] means clean.

    Flags: ``empty``, ``clipping``, ``too-short``, ``too-long``, ``silence-ratio``,
    ``trailing-noise``. ``secs_per_char`` is the caller's run-level EMA (measured
    output seconds per input char); when given, the duration band tightens around
    it instead of using the generic speech-rate bounds. A ``speed`` or
    ``secs_per_char`` that is zero, negative or non-finite falls back to the
    default rather than poisoning the bounds.

    Never raises — it runs per take inside the render loop, where an exception
    would cost the whole program. A missing, unreadable, undecodable or inaudible
    file is simply ``["empty"]``.
    """
    a = _analyze(wav)
    if a is None or a.duration <= 0 or not a.segments:
        return ["empty"]
    return _flags(a, text, speed, secs_per_char)


# ─────────────────────────────────────────────────────────────────────────────
# Word error rate
# ─────────────────────────────────────────────────────────────────────────────


def _tokens(text: str) -> list[str]:
    """Comparison tokens: lowercased words stripped of every non-alphanumeric,
    plus each CJK character on its own.

    Punctuation is stripped *inside* the word, not treated as a boundary: the
    library feeds engines a spelled-out "A.I." (script.normalize_acronyms) while
    ASR writes "AI", and splitting on the dots would score our own spelling as
    two wrong words. The cost is that "well-known" folds to one token — a fair
    trade, since hyphenation is not a synthesis defect either.

    CJK is split per character because Chinese and Japanese are not written with
    word spaces: whitespace tokens would make a whole line ONE token, so every
    take would score exactly 0.0 or 1.0 and :class:`AsrScorer` could not rank
    them at all. Per character it is a character error rate, which is both the
    standard measure for those scripts and monotone in the number of mistakes.
    """
    if not text:
        return []
    out: list[str] = []
    for word in text.lower().split():
        buf: list[str] = []
        for ch in word:
            if _is_cjk(ch):
                if buf:
                    out.append("".join(buf))
                    buf = []
                out.append(ch)
            elif ch.isalnum():
                buf.append(ch)
        if buf:
            out.append("".join(buf))
    return out


def wer(reference: str, hypothesis: str) -> float:
    """Word error rate in [0, inf). Normalizes case/punctuation before comparing.

    Empty reference: errors are counted against a denominator of 1, so an empty
    reference with a non-empty hypothesis still scores as badly as it should
    (and two empties score 0).
    """
    ref, hyp = _tokens(reference), _tokens(hypothesis)
    if not ref and not hyp:
        return 0.0

    prev = list(range(len(hyp) + 1))  # Levenshtein, two rows
    for i, r in enumerate(ref, start=1):
        cur = [i] + [0] * len(hyp)
        for j, h in enumerate(hyp, start=1):
            cur[j] = min(
                prev[j] + 1,  # deletion
                cur[j - 1] + 1,  # insertion
                prev[j - 1] + (r != h),  # substitution
            )
        prev = cur
    return prev[len(hyp)] / max(1, len(ref))


# ─────────────────────────────────────────────────────────────────────────────
# Scorers
# ─────────────────────────────────────────────────────────────────────────────

# Deviation from the expected duration is measured in seconds, so a flag has to
# cost more than any plausible deviation to dominate the ranking.
_FLAG_PENALTY = 10.0
_UNUSABLE = -1000.0

_ASR_HINT = (
    "ASR quality scoring requires 'faster-whisper' "
    "(pip install 'ttsdialogue[f5]'), or select the dependency-free "
    "'duration' scorer"
)


@runtime_checkable
class Scorer(Protocol):
    """Ranks candidate takes of one part. HIGHER IS BETTER; the caller keeps the
    argmax, so only the ordering within a part is meaningful."""

    def score(self, wav: Path, text: str, language: str) -> float: ...


class DurationScorer:
    """Dep-free default: how close the audible length lands to the text's expected
    length, with sanity-check failures heavily penalized. Deterministic.

    It cannot hear *what* was said — it only rejects takes that are the wrong
    shape. Use ``asr`` when correctness of the words matters.
    """

    def __init__(self, speed: float = 1.0, secs_per_char: float | None = None) -> None:
        self.speed = speed
        self.secs_per_char = secs_per_char

    def score(self, wav: Path, text: str, language: str) -> float:
        a = _analyze(wav)
        if a is None or a.duration <= 0 or not a.segments:
            return _UNUSABLE
        cost = _FLAG_PENALTY * len(_flags(a, text, self.speed, self.secs_per_char))
        # Text with no speech chars (a sound, a punctuation-only part) has no
        # expected duration to deviate from: abstain and rank on flags alone.
        # Scoring |audible - 0| there quietly hands the part to the SHORTEST take.
        if _speech_chars(text) > 0:
            cost += abs(a.speech - _expected_secs(text, self.speed, self.secs_per_char))
        return -cost if cost else 0.0  # not -0.0: these scores get logged


_MODEL: Any = None  # lazy singleton: loading it costs seconds and ~150 MB
_MODEL_LOCK = threading.Lock()


def _whisper() -> Any:
    """The shared faster-whisper model. Same config as F5Engine._transcribe_ref
    so a render using both loads exactly one copy.

    Locked: takes are scored from a worker pool, and racing threads would each
    pay the load — seconds and ~150 MB apiece — with all but one copy orphaned.
    """
    global _MODEL
    if _MODEL is None:
        with _MODEL_LOCK:
            if _MODEL is None:  # another thread may have won the race
                try:
                    from faster_whisper import WhisperModel
                except ImportError as e:
                    raise DependencyError(_ASR_HINT) from e
                _MODEL = WhisperModel("base", device="cpu", compute_type="int8")
    return _MODEL


class AsrScorer:
    """Round-trips the take through ASR and scores ``-wer(text, transcript)``.

    This is the only check that catches the failures that matter most — a dropped
    word, a garbled one, a repetition loop — because it asks whether the engine
    said the *words*, not whether the output sounds like speech.
    """

    def __init__(self, beam_size: int = 1) -> None:
        self.beam_size = beam_size

    def score(self, wav: Path, text: str, language: str) -> float:
        segments, _ = _whisper().transcribe(
            str(wav), beam_size=self.beam_size, language=language or None
        )
        transcript = " ".join(s.text.strip() for s in segments).strip()
        return -wer(text, transcript)


# ─────────────────────────────────────────────────────────────────────────────
# Registry (mirrors engines.register_engine)
# ─────────────────────────────────────────────────────────────────────────────

ScorerFactory = Callable[[], Scorer]

_REGISTRY: dict[str, ScorerFactory] = {}


def register_scorer(name: str, factory: ScorerFactory) -> None:
    """Register a custom scorer factory under ``name`` (overrides built-ins)."""
    _REGISTRY[name] = factory


def available_scorers() -> list[str]:
    """Registered scorer names, sorted."""
    return sorted(_REGISTRY)


def make_scorer(name: str) -> Scorer:
    """'duration' (dep-free) | 'asr' (faster-whisper) | 'auto' (asr if importable,
    else duration). Cheap — no model is loaded until the first score()."""
    factory = _REGISTRY.get(name)
    if factory is None:
        raise OptionsError(f"unknown scorer {name!r}; choose from {available_scorers()}")
    return factory()


def _asr_importable() -> bool:
    """find_spec raises rather than returning None when faster_whisper is present
    in sys.modules but has no __spec__ (a stub, a test double, a package caught
    mid-import) — and 'auto' is documented never to fail."""
    try:
        return importlib.util.find_spec("faster_whisper") is not None
    except (ImportError, ValueError):
        return False


def _make_duration() -> Scorer:
    return DurationScorer()


def _make_asr() -> Scorer:
    if not _asr_importable():
        raise DependencyError(_ASR_HINT)
    return AsrScorer()


def _make_auto() -> Scorer:
    """Never fails: falls back to the dep-free scorer when ASR is unavailable."""
    return _make_asr() if _asr_importable() else _make_duration()


register_scorer("duration", _make_duration)
register_scorer("asr", _make_asr)
register_scorer("auto", _make_auto)
