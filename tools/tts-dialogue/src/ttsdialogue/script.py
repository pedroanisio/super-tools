"""Parsing: the dialogue DSL and transcript JSON → :class:`ParsedScript`.

Also hosts the text-normalization helpers (typography cleanup and acronym
spelling) applied to speech parts before synthesis.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .errors import ScriptError
from .model import (
    Part,
    PauseDirective,
    PausePart,
    ScriptItem,
    SoundPart,
    SpeechPart,
    Turn,
)
from .sounds import NONVERBAL
from .styles import DEFAULT_STYLES, StyleSpec

TAG_RE = re.compile(r"^\s*\[([A-Za-z0-9_-]+)(?:\|([A-Za-z0-9_-]+))?\]\s*:?\s*(.*?)\s*$")
PAUSE_RE = re.compile(r"^\s*\[pause\s*[:=]?\s*([0-9]*\.?[0-9]+)\s*\]\s*$", re.IGNORECASE)
SPAN_OR_SOUND_RE = re.compile(
    r"\{(/?)([A-Za-z_][A-Za-z0-9_]*)\}"  # {style} / {/style}
    r"|\(([A-Za-z_][A-Za-z0-9_]*)(?:\s*:\s*([0-9]*\.?[0-9]+))?\)"  # (sound)/(pause:n)
)


@dataclass(slots=True)
class ParsedScript:
    """Parse result: ordered script items plus deduplicated warnings."""

    items: list[ScriptItem] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def turns(self) -> list[Turn]:
        return [t for t in self.items if isinstance(t, Turn)]

    @property
    def speakers(self) -> list[str]:
        """Speaker tags in order of first appearance."""
        return list(dict.fromkeys(t.speaker for t in self.turns))


class _WarnSink:
    """Order-preserving, deduplicating warning collector (per parse)."""

    def __init__(self) -> None:
        self._seen: set[str] = set()
        self.messages: list[str] = []

    def __call__(self, msg: str) -> None:
        if msg not in self._seen:
            self._seen.add(msg)
            self.messages.append(msg)


# ─────────────────────────────────────────────────────────────────────────────
# Dialogue DSL
# ─────────────────────────────────────────────────────────────────────────────


def _parse_turn_body(
    text: str,
    styles_table: Mapping[str, StyleSpec],
    known_sounds: set[str],
    turn_style: str | None,
    sound_counter: dict[str, int],
    warn: _WarnSink,
) -> list[Part]:
    """Tokenize one turn's text into Speech/Sound/Pause parts.

    ``{style}...{/style}`` spans nest and compose; unknown style or sound
    names stay as literal text (with a one-time warning), so ordinary
    parentheses and braces in prose are never silently eaten.
    """
    base: tuple[str, ...] = (turn_style,) if turn_style else ()
    stack: list[str] = []
    parts: list[Part] = []
    buf: list[str] = []

    def flush() -> None:
        chunk = "".join(buf).strip()
        buf.clear()
        if not chunk:
            return
        if not re.search(r"\w", chunk):
            # Punctuation-only fragment (e.g. the "." after a {/span}) —
            # attach to the previous speech part rather than synthesizing
            # a lone "." as its own audio chunk.
            for prev in reversed(parts):
                if isinstance(prev, SpeechPart):
                    prev.text += chunk
                    return
            return
        parts.append(SpeechPart(text=chunk, styles=base + tuple(stack)))

    pos = 0
    for m in SPAN_OR_SOUND_RE.finditer(text):
        buf.append(text[pos : m.start()])
        pos = m.end()
        if m.group(2):  # {style} / {/style}
            name = m.group(2).lower()
            closing = m.group(1) == "/"
            if name not in styles_table:
                warn(f"unknown style {{{name}}} — kept as literal text")
                buf.append(m.group(0))
                continue
            flush()
            if closing:
                if name in stack:
                    while stack and stack[-1] != name:  # implicit-close inner
                        stack.pop()
                    stack.pop()
                else:
                    warn(f"{{/{name}}} without opening tag — ignored")
            else:
                stack.append(name)
        else:  # (sound) / (pause:n)
            name = m.group(3).lower()
            val = m.group(4)
            if name == "pause" and val:
                flush()
                parts.append(PausePart(seconds=float(val)))
            elif name in known_sounds:
                flush()
                sound_counter[name] = sound_counter.get(name, 0)
                parts.append(SoundPart(name=name, occurrence=sound_counter[name]))
                sound_counter[name] += 1
            else:
                buf.append(m.group(0))  # ordinary parenthetical
    buf.append(text[pos:])
    flush()
    if stack:
        warn(f"unclosed style span(s) {stack} — closed at end of turn")
    return parts


def parse_dialogue(
    text: str,
    styles_table: Mapping[str, StyleSpec] | None = None,
    known_sounds: set[str] | None = None,
) -> ParsedScript:
    """Parse the dialogue DSL (see ``tts-dialogue --dsl-help``)."""
    styles_table = styles_table if styles_table is not None else DEFAULT_STYLES
    known_sounds = known_sounds if known_sounds is not None else set(NONVERBAL)
    warn = _WarnSink()
    items: list[ScriptItem] = []
    current: tuple[str, str | None, list[str]] | None = None
    sound_counter: dict[str, int] = {}
    blanks = 0  # consecutive blank lines seen since the last turn
    pending_shift = False

    def flush() -> None:
        nonlocal current, pending_shift
        if current:
            speaker, style, lines = current
            body = " ".join(lines).strip()
            if body:
                parts = _parse_turn_body(
                    body, styles_table, known_sounds, style, sound_counter, warn
                )
                if parts:
                    items.append(
                        Turn(
                            speaker=speaker,
                            style=style,
                            parts=parts,
                            topic_shift=pending_shift,
                        )
                    )
                    pending_shift = False
        current = None

    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            continue
        if not line.strip():
            flush()
            blanks += 1
            # One blank line just ends a turn; a second is the author leaving a
            # deliberate beat, so the next turn opens a new topic.
            if blanks >= 2:
                pending_shift = True
            continue
        pm = PAUSE_RE.match(line)
        if pm:
            flush()
            items.append(PauseDirective(seconds=float(pm.group(1))))
            blanks = 0
            pending_shift = False  # an explicit pause already IS the beat
            continue
        m = TAG_RE.match(line)
        if m:
            if m.group(1).lower() == "pause":
                warn("bare [pause] tag needs a duration — use [pause: 1.5]")
                continue
            flush()
            style = m.group(2).lower() if m.group(2) else None
            if style and style not in styles_table:
                warn(f"unknown turn style |{style}| — ignored")
                style = None
            current = (m.group(1).lower(), style, [m.group(3).strip()])
            blanks = 0
        elif current:
            current[2].append(line.strip())
        else:
            warn(f"text before any [speaker] tag: {line!r}")
    flush()
    return ParsedScript(items=items, warnings=warn.messages)


# ─────────────────────────────────────────────────────────────────────────────
# Transcript JSON (whisper-style: {"segments": [{speaker, text}, ...]})
# ─────────────────────────────────────────────────────────────────────────────


def _tag(speaker: str) -> str:
    """Normalize a speaker label to a voice-map key: 'Speaker A' -> 'speaker_a'."""
    return speaker.strip().lower().replace(" ", "_")


def parse_transcript(data: Any) -> ParsedScript:
    """Read a transcript dict into Turns, merging consecutive segments from
    the same speaker.

    Each turn is a single plain SpeechPart (the DSL is not parsed out of
    transcripts). Works for diarized and plain transcripts (no speaker → a
    single ``speaker_a`` voice).
    """
    if not isinstance(data, dict) or data.get("segments") is None:
        raise ScriptError("transcript JSON has no 'segments' key")
    items: list[ScriptItem] = []
    cur: Turn | None = None
    for seg in data["segments"]:
        text = (seg.get("text") or "").strip()
        if not text:
            continue
        tag = _tag(seg.get("speaker") or "Speaker A")
        if cur is None or tag != cur.speaker:
            cur = Turn(speaker=tag, style=None, parts=[SpeechPart(text=text)])
            items.append(cur)
        else:
            sp = cur.parts[0]
            assert isinstance(sp, SpeechPart)
            sp.text = f"{sp.text} {text}".strip()
    return ParsedScript(items=items)


def load_script(
    path: Path,
    input_format: str = "auto",
    styles_table: Mapping[str, StyleSpec] | None = None,
    known_sounds: set[str] | None = None,
) -> ParsedScript:
    """Load a script file, dispatching on format.

    ``auto`` treats ``.json`` files as transcripts, everything else as the
    dialogue DSL. Raises :class:`ScriptError` on unreadable/unparseable input.
    """
    fmt = input_format
    if fmt == "auto":
        fmt = "json" if path.suffix.lower() == ".json" else "dialogue"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as e:
        raise ScriptError(f"cannot read script {path}: {e}") from e
    if fmt == "json":
        try:
            return parse_transcript(json.loads(text))
        except json.JSONDecodeError as e:
            raise ScriptError(f"invalid JSON in {path}: {e}") from e
    return parse_dialogue(text, styles_table, known_sounds)


# ─────────────────────────────────────────────────────────────────────────────
# Text cleanup
# ─────────────────────────────────────────────────────────────────────────────

_TEXT_REPL = {
    "‘": "'",
    "’": "'",
    "“": '"',
    "”": '"',
    "…": "...",
    "—": ", ",
    "–": "-",
    " ": " ",  # noqa: RUF001 — NBSP → space is deliberate
}


def clean_text(text: str) -> str:
    """Light normalization so the model doesn't trip on typography/markdown."""
    for k, v in _TEXT_REPL.items():
        text = text.replace(k, v)
    text = re.sub(r"\*{1,2}([^*\n]+)\*{1,2}", r"\1", text)
    text = re.sub(r"(?<!\w)_([^_\n]+)_(?!\w)", r"\1", text)
    text = re.sub(r"`([^`\n]+)`", r"\1", text)
    text = " ".join(text.split())
    return re.sub(r"\s+([,.;:!?])", r"\1", text)


# Initialisms TTS models mis-read as words. Mapped to a dotted spelled form
# that makes the model say the letters ("AI" → "A.I."). Brand spellings
# (mixed case) are matched exactly and take priority. Extend/override per
# project with RenderOptions.pronunciations / --pronounce file.json.
# NOTE: only initialisms that are SPELLED belong here — acronyms read as
# words (NASA, NATO) must NOT be added.
ACRONYMS: dict[str, str] = {
    "OpenAI": "Open A.I.",
    "ChatGPT": "Chat G.P.T.",
    "DeepMind": "Deep Mind",
    "AI": "A.I.",
    "AGI": "A.G.I.",
    "API": "A.P.I.",
    "GPT": "G.P.T.",
    "LLM": "L.L.M.",
    "ML": "M.L.",
    "NLP": "N.L.P.",
    "GPU": "G.P.U.",
    "CPU": "C.P.U.",
    "URL": "U.R.L.",
    "UI": "U.I.",
    "UX": "U.X.",
    "IDE": "I.D.E.",
    "SDK": "S.D.K.",
    "HTTP": "H.T.T.P.",
    "PDF": "P.D.F.",
}


def normalize_acronyms(text: str, mapping: Mapping[str, str] | None) -> str:
    """Rewrite known initialisms to a spelled form.

    Whole-word, case-sensitive, longest-key-first (so 'OpenAI' wins over
    'AI'), with optional plural 's' preserved ('APIs' -> 'A.P.I.s').
    """
    if not mapping:
        return text
    keys = sorted(mapping, key=len, reverse=True)
    pattern = re.compile(r"\b(" + "|".join(re.escape(k) for k in keys) + r")(s?)\b")
    text = pattern.sub(lambda m: mapping[m.group(1)] + m.group(2), text)
    # Collapse a dotted form's trailing period meeting sentence punctuation
    # ("A.I.." -> "A.I."), without touching "..." ellipses.
    return re.sub(r"(?<!\.)\.\.(?!\.)", ".", text)
