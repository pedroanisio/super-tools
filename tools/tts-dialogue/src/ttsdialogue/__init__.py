"""ttsdialogue — modular multi-voice dialogue TTS.

Pipeline: parse (DSL or transcript JSON) → synthesize via a pluggable
Engine (XTTS-v2 / F5-TTS / Chatterbox) → per-part post-fx → assemble with
pacing, non-verbal sounds, captions, and loudness normalization.

Programmatic use::

    from ttsdialogue import RenderOptions, render

    result = render(
        "episode.txt",
        "episode.mp3",
        RenderOptions(engine="xtts", voices={"host": "Andrew Chipper"}),
    )
    print(result.duration, result.stats)

The library is silent by default (standard ``logging`` under the
``ttsdialogue`` logger namespace); the CLI attaches a stderr handler.
"""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version

from .engines import (
    ChatterboxEngine,
    Engine,
    F5Engine,
    XTTSEngine,
    available_engines,
    make_engine,
    register_engine,
)
from .errors import (
    AudioError,
    DependencyError,
    EngineError,
    OptionsError,
    ScriptError,
    StrictWarningsError,
    SynthesisError,
    TTSDialogueError,
    VoiceError,
)
from .model import Part, PauseDirective, PausePart, ScriptItem, SoundPart, SpeechPart, Turn
from .options import (
    Cue,
    ProgressCallback,
    ProgressEvent,
    RenderOptions,
    RenderResult,
    RenderStats,
)
from .pacing import gap_between
from .qa import Scorer, check_part, make_scorer, register_scorer, wer
from .render import preview_styles, render
from .script import (
    ACRONYMS,
    ParsedScript,
    clean_text,
    load_script,
    normalize_acronyms,
    parse_dialogue,
    parse_transcript,
)
from .styles import DEFAULT_STYLES
from .textnorm import verbalize
from .voices import DEFAULT_VOICES, VOICE_POOL

try:
    __version__ = version("ttsdialogue")
except PackageNotFoundError:  # running from a source tree
    __version__ = "0.0.0.dev0"

__all__ = [
    "ACRONYMS",
    "DEFAULT_STYLES",
    "DEFAULT_VOICES",
    "VOICE_POOL",
    "AudioError",
    "ChatterboxEngine",
    "Cue",
    "DependencyError",
    "Engine",
    "EngineError",
    "F5Engine",
    "OptionsError",
    "ParsedScript",
    "Part",
    "PauseDirective",
    "PausePart",
    "ProgressCallback",
    "ProgressEvent",
    "RenderOptions",
    "RenderResult",
    "RenderStats",
    "Scorer",
    "ScriptError",
    "ScriptItem",
    "SoundPart",
    "SpeechPart",
    "StrictWarningsError",
    "SynthesisError",
    "TTSDialogueError",
    "Turn",
    "VoiceError",
    "XTTSEngine",
    "__version__",
    "available_engines",
    "check_part",
    "clean_text",
    "gap_between",
    "load_script",
    "make_engine",
    "make_scorer",
    "normalize_acronyms",
    "parse_dialogue",
    "parse_transcript",
    "preview_styles",
    "register_engine",
    "register_scorer",
    "render",
    "verbalize",
    "wer",
]
