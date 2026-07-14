"""Script model: the parsed representation of a dialogue.

A parsed script is a sequence of :class:`Turn` and :class:`PauseDirective`
items. Each ``Turn`` holds an ordered list of parts (:class:`SpeechPart` /
:class:`SoundPart` / :class:`PausePart`) so a single utterance can mix spoken
spans, non-verbal sounds, and inline micro-pauses.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(slots=True)
class SpeechPart:
    """A spoken span with the composed style names that apply to it."""

    text: str
    styles: tuple[str, ...] = ()  # composed style names (turn + inline spans)


@dataclass(slots=True)
class SoundPart:
    """A non-verbal sound such as ``(laugh)``."""

    name: str
    occurrence: int = 0  # global index → sfx/onomatopoeia variant rotation


@dataclass(slots=True)
class PausePart:
    """An inline ``(pause:N)`` within a turn."""

    seconds: float


Part = SpeechPart | SoundPart | PausePart


@dataclass(slots=True)
class Turn:
    """One speaker utterance: an ordered list of parts."""

    speaker: str
    style: str | None
    parts: list[Part] = field(default_factory=list)
    #: Set when the script left a deliberate break (a blank line beyond the one
    #: that ends a turn) before this turn — a change of subject. Natural pacing
    #: leaves a longer beat there, the way people do.
    topic_shift: bool = False

    @property
    def text(self) -> str:
        """Joined speech text (previews, validation, char counts)."""
        return " ".join(p.text for p in self.parts if isinstance(p, SpeechPart))


@dataclass(slots=True)
class PauseDirective:
    """A standalone ``[pause: N]`` between turns."""

    seconds: float


ScriptItem = Turn | PauseDirective
