"""Expressive-delivery styles.

Every style field maps to a real mechanism (the engines have no emotion tags):

- ``speed`` — speech-rate multiplier (native engine speed parameter)
- ``pitch`` — semitones, time-preserving (ffmpeg asetrate + atempo)
- ``gain`` — dB (ffmpeg volume)
- ``noise`` — voice-quality / spectral-flatness excess over neutral (see below)
- ``filters`` — raw ffmpeg audio filters (compression, bandpass, echo, ...)
- ``punct`` — terminal-punctuation hint (XTTS responds weakly to "!"/"?")

Post-fx (pitch/gain/noise/filters) is applied AFTER synthesis via ffmpeg, so it
is engine-agnostic — styles work identically under any engine.

Why ``noise`` exists, and why ``angry`` no longer shouts
--------------------------------------------------------
Anger used to be modelled as ``gain: +3.0`` plus a compressor: pure loudness.
Beňuš & Rusko measured F0, energy, jitter, shimmer and HNR against perceived
emotion and found the opposite — anger correlated with *neither* F0 nor energy,
while shimmer and harmonics-to-noise ratio were its most robust correlates
(r = 0.61, p < 0.001). Loudness was the one channel carrying no anger at all.

Přibil & Přibilová give the quantitative handle: mean spectral flatness against
neutral, voiced frames only — anger 2.65/2.94, joy 2.31/2.86, sadness 1.55/1.85
(male/female). Every emotion sits *above* neutral, so emotional speech is
NOISIER than neutral, ordered anger > joy > sadness. Both papers are in Esposito
& Vích (eds.), *Cross-Modal Analysis of Speech, Gestures, Gaze and Facial
Expressions*, LNAI 5641.

``noise`` is that excess (SF ratio minus 1), realised as a high-shelf lift. Two
honest caveats, because the number looks more precise than it is:

* the ratios describe noise injected into the *excitation of voiced frames*
  during cepstral synthesis. A post-hoc shelf filter cannot tell a voiced frame
  from an unvoiced one, so it lifts both. Treat the values as a relative
  ORDERING, which is what the corpus really licenses, not as calibrated gains.
* ``NOISE_SHELF_DB`` is a taste constant. It is not from the paper.

What is deliberately NOT here: ``pitch_range``
----------------------------------------------
Arousal correlates with pitch *range*, not pitch *level*, and SSML rightly keeps
``prosody@range`` separate from ``prosody@pitch``. It is absent anyway: ``pitch``
here is an ``asetrate`` shift, which scales the whole F0 track, and expanding a
speaker's F0 *variance* needs pitch tracking and resynthesis — not something a
post-hoc ffmpeg chain can do. A ``pitch_range`` key that silently did nothing
would be worse than its absence, so there isn't one.

This module is pure math/dict handling; the ffmpeg invocation lives in
:mod:`ttsdialogue.audio`.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .const import SAMPLE_RATE
from .errors import OptionsError

# A style spec: {"speed": float, "pitch": float, "gain": float, "noise": float,
#                "filters": list[str], "punct": str|None} (all optional).
StyleSpec = dict[str, Any]

# An "effective" (merged) style always has all six keys.
EffectiveStyle = dict[str, Any]

#: Spectral-flatness excess over neutral (the measured SF ratio, minus 1), from
#: Přibil & Přibilová's table averaged across their male and female voices:
#:
#:     anger   (2.65 + 2.94) / 2 = 2.80  ->  1.80
#:     joy     (2.31 + 2.86) / 2 = 2.59  ->  1.59
#:     sadness (1.55 + 1.85) / 2 = 1.70  ->  0.70
#:
#: Rounded, because the third digit is not real. What the corpus licenses is the
#: ORDERING (anger > joy > sadness > neutral) and the fact that all of them are
#: positive; the magnitudes are a starting point, not a calibration.
NOISE_EXCESS = {
    "angry": 1.8,
    "excited": 1.6,  # no separate measurement — joy is the nearest measured state
    "happy": 1.6,
    "sad": 0.7,
}

#: dB of high-shelf lift per unit of `noise`. A taste constant — NOT from the
#: paper, which measures a synthesis-time excitation parameter, not a filter.
NOISE_SHELF_DB = 2.0
#: Corner frequency of that shelf. The SF measurements are of high-frequency
#: noise, and 3.5 kHz sits above the region carrying vowel identity, so the lift
#: adds breathiness/roughness rather than re-colouring the voice.
NOISE_SHELF_HZ = 3500

DEFAULT_STYLES: dict[str, StyleSpec] = {
    "excited": {
        "speed": 1.06,
        "pitch": +1.0,
        "gain": +2.0,
        "noise": NOISE_EXCESS["excited"],
        "punct": "!",
    },
    "happy": {"speed": 1.03, "pitch": +0.8, "gain": +1.0, "noise": NOISE_EXCESS["happy"]},
    "sad": {"speed": 0.92, "pitch": -1.2, "gain": -2.0, "noise": NOISE_EXCESS["sad"]},
    # Anger is NOT loudness. The +3.0 dB shove this used to carry was the least
    # supported number in the table: the measurements say anger correlates with
    # neither F0 nor energy, and with shimmer/HNR strongly. So the expressive
    # budget moved from `gain` to `noise`. The compressor stays — not as an anger
    # cue, but because a raised, pressed voice really is more compressed.
    "angry": {
        "speed": 1.05,
        "pitch": -0.5,
        "gain": +0.5,
        "noise": NOISE_EXCESS["angry"],
        "filters": ["acompressor=threshold=-18dB:ratio=4:attack=5:release=120"],
    },
    "calm": {"speed": 0.95, "pitch": -0.3, "gain": -1.0},
    # Approximation: true whisper needs an unvoiced reference recording — post-fx
    # can only deliver a hushed, softened read. But a whisper is the maximally
    # UNVOICED signal (spectral flatness -> 1), so the noise axis is the one thing
    # here that points the right way; the low-pass, which strips exactly the high-
    # frequency energy a whisper is made of, points backwards and is now gentler.
    "whisper": {
        "speed": 0.97,
        "gain": -7.0,
        "noise": 2.0,
        "filters": ["highpass=f=120", "lowpass=f=7500"],
    },
    "fast": {"speed": 1.18},
    "slow": {"speed": 0.85},
    "loud": {
        "gain": +4.0,
        "filters": ["acompressor=threshold=-16dB:ratio=3:attack=5:release=150"],
    },
    "quiet": {"gain": -5.0},
    "phone": {"gain": +1.0, "filters": ["highpass=f=300", "lowpass=f=3400"]},
    "radio": {
        "gain": +1.0,
        "filters": [
            "highpass=f=200",
            "lowpass=f=5000",
            "acompressor=threshold=-20dB:ratio=4:attack=5:release=120",
        ],
    },
    "echo": {"filters": ["aecho=0.8:0.6:60|90:0.3|0.2"]},
}

_STYLE_KEYS = {"speed", "pitch", "gain", "noise", "filters", "punct"}


def validate_style_spec(name: str, spec: Mapping[str, Any]) -> None:
    """Raise :class:`OptionsError` if a style spec is malformed."""
    bad = set(spec) - _STYLE_KEYS
    if bad:
        raise OptionsError(
            f"style {name!r}: unknown keys {sorted(bad)} (allowed: {sorted(_STYLE_KEYS)})"
        )
    for key in ("speed", "pitch", "gain", "noise"):
        if key in spec and not isinstance(spec[key], (int, float)):
            raise OptionsError(f"style {name!r}: {key} must be a number")
    if "speed" in spec and not spec["speed"] > 0:
        raise OptionsError(f"style {name!r}: speed must be > 0")
    if "noise" in spec and spec["noise"] < 0:
        # No emotion measured in the corpus sits below neutral, and a shelf filter
        # cannot remove noise that is already in the synthesized signal.
        raise OptionsError(f"style {name!r}: noise must be >= 0")
    if "filters" in spec and (
        not isinstance(spec["filters"], list)
        or not all(isinstance(f, str) for f in spec["filters"])
    ):
        raise OptionsError(f"style {name!r}: filters must be a list of strings")
    if "punct" in spec and not isinstance(spec["punct"], str):
        raise OptionsError(f"style {name!r}: punct must be a string")


def merge_style_tables(
    extra: Mapping[str, Mapping[str, Any]] | None,
) -> dict[str, StyleSpec]:
    """Built-in styles with user styles merged over them (validated).

    Per-style merge: a user spec updates the built-in spec of the same name
    rather than replacing it wholesale.
    """
    styles: dict[str, StyleSpec] = {k: dict(v) for k, v in DEFAULT_STYLES.items()}
    for name, spec in (extra or {}).items():
        validate_style_spec(name, spec)
        merged = dict(styles.get(name.lower(), {}))
        merged.update(spec)
        styles[name.lower()] = merged
    return styles


def load_styles_file(path: Path) -> dict[str, StyleSpec]:
    """Read a user styles JSON file. Raises :class:`OptionsError` on problems."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as e:
        raise OptionsError(f"styles file: cannot read {path}: {e}") from e
    except json.JSONDecodeError as e:
        raise OptionsError(f"styles file: invalid JSON in {path}: {e}") from e
    if not isinstance(data, dict) or not all(isinstance(v, dict) for v in data.values()):
        raise OptionsError(f"styles file: {path} must map style names to objects")
    return data


def merge_styles(names: tuple[str, ...], table: Mapping[str, StyleSpec]) -> EffectiveStyle:
    """Compose stacked styles: speeds multiply, pitch/gain add, filters chain,
    last punct hint wins."""
    eff: EffectiveStyle = {
        "speed": 1.0,
        "pitch": 0.0,
        "gain": 0.0,
        "noise": 0.0,
        "filters": [],
        "punct": None,
    }
    for n in names:
        s = table.get(n, {})
        eff["speed"] *= s.get("speed", 1.0)
        eff["pitch"] += s.get("pitch", 0.0)
        eff["gain"] += s.get("gain", 0.0)
        eff["noise"] += s.get("noise", 0.0)
        eff["filters"] += list(s.get("filters", []))
        eff["punct"] = s.get("punct", eff["punct"])
    return eff


def noise_filters(excess: float) -> list[str]:
    """Voice-quality noise as ffmpeg filter bits — a high-shelf lift.

    See the module docstring: this approximates a synthesis-time excitation
    parameter with a post-hoc filter, so it is directionally right and
    numerically indicative, no more.
    """
    if excess <= 1e-6:
        return []
    return [f"highshelf=f={NOISE_SHELF_HZ}:g={excess * NOISE_SHELF_DB:.2f}"]


def fx_fingerprint(eff: EffectiveStyle) -> str:
    """Stable id for the post-fx portion of a style (cache keying).

    `noise` is in the key: two styles that differ only in voice quality render to
    different audio, and sharing a cached piece between them would silently ship
    the wrong one.
    """
    noise = eff.get("noise", 0.0)
    if (
        abs(eff["pitch"]) < 1e-6
        and abs(eff["gain"]) < 1e-6
        and abs(noise) < 1e-6
        and not eff["filters"]
    ):
        return ""
    return (
        f"p{eff['pitch']:.2f}_g{eff['gain']:.2f}_n{noise:.2f}_"
        + hashlib.sha1("|".join(eff["filters"]).encode()).hexdigest()[:8]
    )


def atempo_chain(factor: float) -> list[str]:
    """atempo only accepts [0.5, 2.0] per instance — chain as needed."""
    parts = []
    while factor < 0.5:
        parts.append("atempo=0.5")
        factor /= 0.5
    while factor > 2.0:
        parts.append("atempo=2.0")
        factor /= 2.0
    parts.append(f"atempo={factor:.6f}")
    return parts


def pitch_filters(semitones: float, sr: int = SAMPLE_RATE) -> list[str]:
    """Time-preserving pitch shift as ffmpeg filter bits.

    Factor f = 2^(semitones/12); asetrate scales pitch AND tempo, so atempo=1/f
    compensates the duration back.
    """
    if abs(semitones) < 1e-6:
        return []
    f = 2.0 ** (semitones / 12.0)
    return [f"asetrate={sr * f:.0f}", f"aresample={sr}", *atempo_chain(1.0 / f)]


def build_fx_filter(eff: EffectiveStyle, sr: int = SAMPLE_RATE) -> str | None:
    """ffmpeg ``-af`` chain for pitch (time-preserving), gain, noise, extra filters.

    Noise goes in before the user's own ``filters``, so a style that deliberately
    band-limits (``phone``, ``radio``) still gets the last word on its own colour.
    """
    chain: list[str] = list(pitch_filters(eff["pitch"], sr))
    if abs(eff["gain"]) > 1e-6:
        chain.append(f"volume={eff['gain']:+.2f}dB")
    chain += noise_filters(eff.get("noise", 0.0))
    chain += eff["filters"]
    return ",".join(chain) if chain else None


def format_styles_table(table: Mapping[str, StyleSpec]) -> str:
    """Human-readable style table (for ``--list-styles``)."""
    lines = [
        f"{'style':<10} {'speed':>6} {'pitch':>6} {'gain':>6} {'noise':>6}  filters / punct"
    ]
    for name in sorted(table):
        s = table[name]
        extra = "; ".join(s.get("filters", []))
        if s.get("punct"):
            extra = (extra + "  " if extra else "") + f"punct={s['punct']!r}"
        lines.append(
            f"{name:<10} {s.get('speed', 1.0):>6.2f} {s.get('pitch', 0.0):>+6.1f} "
            f"{s.get('gain', 0.0):>+6.1f} {s.get('noise', 0.0):>6.2f}  {extra}"
        )
    return "\n".join(lines)
