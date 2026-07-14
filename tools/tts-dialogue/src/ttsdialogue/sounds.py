"""Non-verbal sound vocabulary and the user SFX library scanner.

Resolution policy (see ``RenderOptions.nonverbal``) lives in ``render.py``;
this module only declares the known sounds and indexes any SFX directory.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .styles import EffectiveStyle

# Non-verbal sounds → voiced-onomatopoeia delivery spec, or None for purely
# procedural (breath). A spec has rotating text `variants` (so repeated sounds
# don't synthesize the identical clip) plus post-fx hints that shape the read
# into something laugh- or sigh-like.
#
# `pitch`/`gain` are the values on the FIRST segment of the sound. An optional
# `bout` gives the values on the LAST one, so the sound moves across its own
# duration instead of running flat:
#
#   bout = {"pitch_end": float,   # semitones on the final segment
#           "gain_end": float,    # dB on the final segment
#           "inhale": float}      # seconds of trailing in-breath (0 = none)
#
# WHY THIS EXISTS — and what it does not claim.
#
# Synthesizing a laugh by feeding the TTS model the string "Ha ha ha" is a known
# BAD baseline, not a clever trick. Xin et al. (Interspeech 2023, "Laughter
# Synthesis using Pseudo Phonetic Tokens...") benchmark exactly this method and
# score it at MOS 1.25 against 3.73 for real laughter — the floor of the scale.
#
# The same experiment says why, and what to do about it. When they feed that same
# text-driven model GROUND-TRUTH pitch and energy contours, it recovers to parity
# with the state of the art: "the performance becomes comparable to the proposed
# method, which implies that the laughter representation makes the performance of
# the baseline method bad." The defect is not the text. It is that a TTS model
# asked to read "Ha ha ha" predicts a SPEECH-like pitch/energy contour for it.
#
# So `bout` is a contour OVERRIDE, and that is the whole of its justification: it
# replaces the contour the model would have guessed. It is not a claim about the
# ethology of laughter. An earlier version of this comment asserted that "a
# laughter bout is a run of calls with gradually decreasing pitch and amplitude,
# closing with an audible inhalation" — a tidy story for which we have no source.
# The shapes below are informed guesses at a contour; the MECHANISM is the part
# with evidence behind it.
#
# Consequence worth acting on: a recorded laugh (--sfx-dir) is ground truth and
# scores 3.73. The voiced path scores 1.25 even shaped. Prefer a real sample; the
# onomatopoeia is the fallback, not the goal. See RenderOptions.nonverbal.
#
# Exhaled sounds (laugh, chuckle, sigh, groan, yawn) fall. Sounds that ARE an
# inhalation (gasp) or a closed-mouth murmur (hmm, cough) stay flat — there is no
# contour to move across.
NONVERBAL: dict[str, dict[str, Any] | None] = {
    "laugh": {
        "variants": ["Ha ha ha ha!", "Hah hah hah!", "Ahah ha ha!"],
        "speed": 1.12,
        "pitch": +4.0,
        "gain": +1.0,
        "bout": {"pitch_end": 0.0, "gain_end": -9.0, "inhale": 0.34},
    },
    "chuckle": {
        "variants": ["Heh heh heh.", "Mm-heh heh.", "Hah, heh."],
        "speed": 1.0,
        "pitch": +2.5,
        "gain": -1.0,
        "bout": {"pitch_end": 0.0, "gain_end": -7.0, "inhale": 0.22},
    },
    "sigh": {
        "variants": ["Haaahh...", "Hhhhh...", "Ohh, haaah..."],
        "speed": 0.8,
        "pitch": -1.5,
        "gain": -1.5,
        "filters": ["lowpass=f=3200"],
        "bout": {"pitch_end": -3.0, "gain_end": -8.0, "inhale": 0.0},
    },
    "gasp": {"variants": ["Hah!", "Ah-hah!"], "speed": 1.25, "pitch": +3.0},
    "hmm": {
        "variants": ["Hmm...", "Mmmm...", "Hmmm, mm."],
        "speed": 0.9,
        "pitch": -1.0,
    },
    "cough": {"variants": ["Ahem!", "Hm-hm!"], "speed": 1.0, "pitch": -1.0},
    "groan": {
        "variants": ["Ughhh...", "Uhhhh...", "Nnngh..."],
        "speed": 0.85,
        "pitch": -2.0,
        "gain": -0.5,
        "bout": {"pitch_end": -3.5, "gain_end": -6.0, "inhale": 0.0},
    },
    "yawn": {
        "variants": ["Ahhhhh...", "Haaaahhh..."],
        "speed": 0.75,
        "pitch": -0.5,
        "gain": 0.0,
        "filters": ["lowpass=f=2800"],
        "bout": {"pitch_end": -2.5, "gain_end": -6.0, "inhale": 0.0},
    },
    "breath": None,
}


def voiced_sound(name: str, occurrence: int) -> tuple[str, EffectiveStyle] | None:
    """For a voiced non-verbal sound, return ``(text, fx_spec)`` picking a text
    variant by occurrence. None for procedural-only sounds (breath) or unknown."""
    spec = NONVERBAL.get(name)
    if not spec:
        return None
    variants = spec["variants"]
    text = variants[occurrence % len(variants)]
    fx: EffectiveStyle = {
        "speed": spec.get("speed", 1.0),
        "pitch": spec.get("pitch", 0.0),
        "gain": spec.get("gain", 0.0),
        "filters": list(spec.get("filters", [])),
        "punct": None,
    }
    return text, fx


@dataclass(frozen=True, slots=True)
class SoundShape:
    """How a voiced sound's level and pitch move across its own duration.

    ``pitch``/``gain`` are (first segment, last segment) pairs; equal values
    mean a flat sound. Every voiced sound gets one — even a flat sound is
    routed through the shaper so its engine-padded silent tail is trimmed.

    This is the contour override described in the ``NONVERBAL`` comment above: it
    exists to replace the speech-like contour the TTS model predicts for a string
    like "Ha ha ha", which is the measured reason text-driven laughter sounds
    wrong (Xin et al. 2023: MOS 1.25, recovering to parity once pitch and energy
    are corrected).
    """

    pitch: tuple[float, float]
    gain: tuple[float, float]
    inhale: float = 0.0  # seconds of trailing in-breath (0 = none)

    @property
    def fingerprint(self) -> str:
        """Stable id — part of the cache key for the shaped piece."""
        return (
            f"b{self.pitch[0]:.2f}-{self.pitch[1]:.2f}"
            f"_{self.gain[0]:.2f}-{self.gain[1]:.2f}_i{self.inhale:.2f}"
        )


def sound_shape(name: str) -> SoundShape | None:
    """The delivery contour for a voiced sound (None for unknown/procedural)."""
    spec = NONVERBAL.get(name)
    if not spec:
        return None
    pitch = float(spec.get("pitch", 0.0))
    gain = float(spec.get("gain", 0.0))
    bout = spec.get("bout") or {}
    return SoundShape(
        pitch=(pitch, float(bout.get("pitch_end", pitch))),
        gain=(gain, float(bout.get("gain_end", gain))),
        inhale=float(bout.get("inhale", 0.0)),
    )


SFX_EXTS = (".wav", ".mp3", ".ogg", ".flac", ".m4a")


def scan_sfx_dir(sfx_dir: Path | None) -> dict[str, list[Path]]:
    """name → sorted variant files. 'laugh.wav', 'laugh_1.wav', 'laugh-2.mp3'
    all register under 'laugh'."""
    lib: dict[str, list[Path]] = {}
    if not sfx_dir or not sfx_dir.is_dir():
        return lib
    for f in sorted(sfx_dir.iterdir()):
        if f.suffix.lower() not in SFX_EXTS or not f.is_file():
            continue
        name = re.sub(r"[-_]\d+$", "", f.stem).lower()
        lib.setdefault(name, []).append(f)
    return lib
