"""Speaker → voice mapping, auto-assignment, and per-turn cache keys."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping
from pathlib import Path

from .errors import OptionsError

# Sensible defaults for a 2-speaker podcast (override via voices mapping).
DEFAULT_VOICES: dict[str, str] = {
    "host": "Andrew Chipper",  # male, conversational
    "guest": "Claribel Dervla",  # female, neutral
}

# Built-in XTTS-v2 speakers used to auto-assign voices to any speaker without
# an explicit voice mapping (e.g. diarized "Speaker A/B/C..."). Ordered to
# alternate timbre so adjacent speakers sound distinct, cycled if exhausted.
# All verified present in the xtts_v2 speaker set. (Ignored by clone-only
# engines, which require an explicit reference per speaker.)
VOICE_POOL: list[str] = [
    "Andrew Chipper",
    "Claribel Dervla",
    "Damien Black",
    "Daisy Studious",
    "Viktor Eka",
    "Gracie Wise",
    "Aaron Dreschner",
    "Alison Dietlinde",
    "Baldur Sanjin",
    "Tammie Ema",
    "Luis Moray",
    "Ana Florence",
]


def parse_voice_args(
    arg_list: Iterable[str] | None,
    defaults: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Parse repeated ``TAG=VOICE`` strings over optional defaults.

    TAG may be a bare speaker ('host') or a style variant ('host.excited').
    Raises :class:`OptionsError` on a malformed entry.
    """
    voices = dict(defaults or {})
    for raw in arg_list or []:
        if "=" not in raw:
            raise OptionsError(f"bad voice mapping (expected TAG=VOICE): {raw!r}")
        tag, val = raw.split("=", 1)
        tag, val = tag.strip().lower(), val.strip()
        if not tag or not val:
            raise OptionsError(f"bad voice mapping (empty TAG or VOICE): {raw!r}")
        voices[tag] = val
    return voices


def assign_voices(speakers: list[str], user_voices: Mapping[str, str]) -> dict[str, str]:
    """Keep explicit/default mappings for the speakers that appear, then
    auto-assign any remaining speakers from VOICE_POOL (skipping voices
    already in use, cycling if exhausted), in order of first appearance.

    Lets multi-speaker inputs work with no explicit voices on built-in
    engines.
    """
    voices = dict(user_voices)
    used = {voices[s] for s in speakers if s in voices}
    pool = [v for v in VOICE_POOL if v not in used] or list(VOICE_POOL)
    i = 0
    for tag in speakers:
        if tag in voices:
            continue
        voices[tag] = pool[i % len(pool)]
        i += 1
    return voices


def voice_cache_key(
    engine: str,
    voice: str,
    language: str,
    speed: float,
    text: str,
    fx_id: str = "",
) -> str:
    """Stable id for one synthesized part.

    Keyed by engine (so chunks from different engines never collide) and by
    fx fingerprint; cloning references include file size+mtime so an updated
    reference invalidates old cache entries.
    """
    p = Path(voice)
    if p.is_file():
        st = p.stat()
        voice_id = f"ref:{p.resolve()}:{st.st_size}:{st.st_mtime_ns}"
    else:
        voice_id = f"spk:{voice}"
    payload = f"{engine}|{voice_id}|{language}|{speed:.3f}|{fx_id}|{text}"
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()
