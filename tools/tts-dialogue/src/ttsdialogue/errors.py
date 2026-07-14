"""Exception hierarchy.

Library code raises these instead of printing/exiting; the CLI maps them to
exit codes (2 for usage/configuration problems, 1 for runtime failures).
"""

from __future__ import annotations


class TTSDialogueError(Exception):
    """Base class for all ttsdialogue errors."""


class OptionsError(TTSDialogueError):
    """Invalid options / configuration (bad format, language, style file...)."""


class DependencyError(TTSDialogueError):
    """A required external dependency is missing (ffmpeg, an engine package).

    The message includes an install hint.
    """


class ScriptError(TTSDialogueError):
    """The input script/transcript could not be parsed."""


class StrictWarningsError(TTSDialogueError):
    """Script warnings encountered while ``strict`` mode is enabled."""

    def __init__(self, warnings: list[str]):
        self.warnings = list(warnings)
        super().__init__(
            f"strict mode: {len(warnings)} script warning(s): " + "; ".join(warnings)
        )


class VoiceError(TTSDialogueError):
    """A speaker→voice mapping is missing or invalid."""


class EngineError(TTSDialogueError):
    """An engine failed to load or misbehaved."""


class SynthesisError(EngineError):
    """Synthesis of one part failed (after retries)."""


class AudioError(TTSDialogueError):
    """An ffmpeg/ffprobe processing step failed."""
