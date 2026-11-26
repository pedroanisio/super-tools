"""The cross-video channel study the model returns: schema, typed parse and validation.

ARCHITECTURAL REQUIREMENT: LLMs will always produce some form of error.
Absence of output verification is a design defect, not a runtime bug.
All LLM output must be treated as untrusted and validated explicitly.

`parse_study` turns the model's reply into a `Study` or raises
`SynthesisInvalid` listing every problem. Nothing is repaired, defaulted or
truncated: a reply that fails goes back to the model once for correction
(`llm.Analyst.call`) and is otherwise discarded, with the reason in the notes.

  * Typed parse: the strict decoder and dataclass mapping of `synthesis`
    (duplicate keys, NaN/Infinity, unknown or missing fields, wrong JSON types,
    enum values and nesting depth are all problems). `schema_drift` keeps
    STUDY_SCHEMA and the dataclasses in step.
  * Semantic validation against what was sent (`StudyContext`): every string
    is non-blank and free of control characters; every video key (V1, V2, ...)
    cited exists; a recurring technique cites at least two distinct videos and
    no video twice; `per_video` has exactly one entry per video, in order;
    every frame reference written `V2/F013` names a still that was sent for
    that video; no two recurring techniques share a name.
  * Deterministic bounds: list lengths are capped (MAX_* below) and the
    output size is capped by the request's max_tokens. Exceeding a cap is a
    problem, because this report is read as a short, ranked digest.

Needs only the standard library and `.synthesis`.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from .synthesis import (
    _CONTROL,
    CONFIDENCES,
    SynthesisInvalid,
    _build,
    _drift,
    _plain,
    _strict,
    _strings,
    decode_json,
)

MAX_FORMULA = 10
MAX_TECHNIQUES = 12
MAX_DIFFERENCES = 8
MAX_RECOMMENDATIONS = 8
MAX_NOT_ASSESSABLE = 8
MAX_STRING_CHARS = 1200      # one entry is a sentence or a short paragraph, not an essay

VIDEO_KEY = re.compile(r"^V[1-9]\d?$")
_FRAME_REF = re.compile(r"(?<![A-Za-z0-9])(V[1-9]\d?)/(F\d+)(?![A-Za-z0-9])")

_S = {"type": "string"}
_STRINGS = {"type": "array", "items": _S}
_CONF = {"type": "string", "enum": CONFIDENCES}

STUDY_SCHEMA = _strict({"type": "object", "properties": {
    "channel_signature": _S,
    "formula": _STRINGS,
    "recurring_techniques": {"type": "array", "items": {"type": "object", "properties": {
        "technique": _S, "videos": _STRINGS, "evidence": _S, "how_to_reuse": _S,
        "confidence": _CONF}}},
    "differences": {"type": "array", "items": {"type": "object", "properties": {
        "aspect": _S, "observation": _S}}},
    "per_video": {"type": "array", "items": {"type": "object", "properties": {
        "video": _S, "angle": _S, "standout": _S}}},
    "recommendations": _STRINGS,
    "not_assessable": _STRINGS,
}})

Confidence = Literal[tuple(CONFIDENCES)]


@dataclass(frozen=True)
class Technique:
    """Something the channel does in at least two of the videos, and how to reuse it."""

    technique: str
    videos: tuple[str, ...]
    evidence: str
    how_to_reuse: str
    confidence: Confidence


@dataclass(frozen=True)
class Difference:
    """One aspect in which the videos depart from each other."""

    aspect: str
    observation: str


@dataclass(frozen=True)
class VideoNote:
    """One video's angle and what stands out in it."""

    video: str
    angle: str
    standout: str


@dataclass(frozen=True)
class Study:
    """The typed cross-video reply; only parse_study builds one, after validation."""

    channel_signature: str
    formula: tuple[str, ...]
    recurring_techniques: tuple[Technique, ...]
    differences: tuple[Difference, ...]
    per_video: tuple[VideoNote, ...]
    recommendations: tuple[str, ...]
    not_assessable: tuple[str, ...]

    def to_dict(self) -> dict:
        """The study as plain JSON types, as study.json stores it."""
        return _plain(self)


@dataclass(frozen=True)
class StudyContext:
    """What the request sent, which a reply's video and still citations are checked against."""

    videos: tuple[str, ...]                       # keys in order: ("V1", "V2", ...)
    frames_sent: dict[str, frozenset[str]]        # key -> frame ids sent for that video


def validate_study(st: Study, ctx: StudyContext) -> list[str]:
    """Every semantic problem in a typed reply; an empty list means it can be used.

    Checks what the schema cannot: blank, oversized or control-character
    strings, citations of unknown videos or of stills that were not sent, list
    caps, duplicate techniques, techniques cited from fewer than two videos,
    and a per_video list that is not exactly one entry per video in order.
    """
    problems: list[str] = []
    for path, s in _strings(st, ""):
        if not s.strip():
            problems.append(f"{path}: blank")
        elif any(c in _CONTROL for c in s):
            problems.append(f"{path}: contains control characters")
        elif len(s) > MAX_STRING_CHARS:
            problems.append(f"{path}: {len(s)} characters, more than {MAX_STRING_CHARS}")
        for key, fid in _FRAME_REF.findall(s):
            if key not in ctx.frames_sent:
                problems.append(f"{path}: {key}/{fid} names an unknown video")
            elif fid not in ctx.frames_sent[key]:
                problems.append(f"{path}: {key}/{fid} is not a still that was sent")
    for name, items, cap in (("formula", st.formula, MAX_FORMULA),
                             ("recurring_techniques", st.recurring_techniques, MAX_TECHNIQUES),
                             ("differences", st.differences, MAX_DIFFERENCES),
                             ("recommendations", st.recommendations, MAX_RECOMMENDATIONS),
                             ("not_assessable", st.not_assessable, MAX_NOT_ASSESSABLE)):
        if len(items) > cap:
            problems.append(f"{name}: {len(items)} entries, at most {cap}")
    if not st.recurring_techniques:
        problems.append("recurring_techniques: empty; a channel study needs at least one")
    known = set(ctx.videos)
    seen_names: set[str] = set()
    for i, t in enumerate(st.recurring_techniques):
        path = f"recurring_techniques[{i}]"
        name = " ".join(t.technique.lower().split())
        if name in seen_names:
            problems.append(f"{path}.technique: {t.technique!r} is listed twice")
        seen_names.add(name)
        for v in t.videos:
            if v not in known:
                problems.append(f"{path}.videos: {v!r} is not one of {', '.join(ctx.videos)}")
        if len(set(t.videos)) != len(t.videos):
            problems.append(f"{path}.videos: a video is listed twice")
        if len(set(t.videos) & known) < min(2, len(known)):
            problems.append(f"{path}.videos: a recurring technique needs at least two of the videos")
    got = [n.video for n in st.per_video]
    if got != list(ctx.videos):
        problems.append(f"per_video: expected one entry per video in order {list(ctx.videos)}, got {got}")
    return problems


def parse_study(text: str, ctx: StudyContext) -> Study:
    """Decode, type and validate the model's reply, or raise SynthesisInvalid.

    ARCHITECTURAL REQUIREMENT: LLMs will always produce some form of error.
    Absence of output verification is a design defect, not a runtime bug.
    All LLM output must be treated as untrusted and validated explicitly.
    """
    data = decode_json(text)
    problems: list[str] = []
    st = _build(Study, data, "", problems)
    if st is not None:
        problems += validate_study(st, ctx)
    if problems:
        raise SynthesisInvalid(problems)
    return st


def schema_drift() -> list[str]:
    """Differences between STUDY_SCHEMA and the Study dataclasses."""
    return _drift(Study, STUDY_SCHEMA, "")
