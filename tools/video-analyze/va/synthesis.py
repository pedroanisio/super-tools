"""The analysis the model returns: its schema, typed parse and validation.

ARCHITECTURAL REQUIREMENT: LLMs will always produce some form of error.
Absence of output verification is a design defect, not a runtime bug.
All LLM output must be treated as untrusted and validated explicitly.

`parse_synthesis` turns the model's reply into a `Synthesis` or raises
`SynthesisInvalid`, which lists every problem found. Nothing is repaired,
defaulted or truncated: a reply that fails is discarded by the caller
(`llm.Analyst.call`), which records why in the run's notes.

  * Typed parse. The reply is decoded with duplicate keys, NaN and Infinity
    rejected, then mapped onto frozen dataclasses. Unknown fields, missing
    fields and wrong JSON types are problems: a boolean is never a number, a
    fraction is never an integer, and every enum value must be one the schema
    lists. `schema_drift` checks SYNTH_SCHEMA against the dataclasses so the
    two cannot diverge unnoticed.
  * Semantic validation, against what was actually sent (`SynthesisContext`).
    Every string is non-blank and free of control characters. There is at
    least one scene; scenes run forwards, in order, without overlapping, and
    inside the video; a beat's leading timestamp falls inside its scene. Each
    rubric dimension has exactly one score, from 0 (cannot be assessed) to the
    top of the scale. Frame ids and timestamps cited in a finding's `when` or a
    technique's `where` exist in this video. Frame notes are for stills that
    were sent, once each. A finding based on stills, the transcript or the
    screenplay needs that material to have been sent, and the screenplay
    comparison is available exactly when a screenplay was sent. Retention
    moments lie inside the video and improvement priorities start at 1.
    Times may run up to TOLERANCE_S past a bound, because the timestamps the
    model sees are rounded. When the duration is unknown, only the upper
    bounds are skipped.
  * Form departures. The prompt also asks for economy and a fixed form: at
    most MAX_SCENES scenes of up to MAX_BEATS beats, each beat written as
    `mm:ss — what happens`; at most MAX_FINDINGS_PER_DIMENSION findings per
    dimension; at most MAX_CLOSING entries in each of CLOSING_LISTS; one note
    of under NOTE_WORDS_UNDER words per still sent; one sentence of evidence;
    and a timestamp or frame id in every finding's `when`. `form_departures`
    lists each departure. They do not make the reply false or unusable, and
    the tokens are already paid for (output size is bounded by the request's
    max_tokens), so the caller keeps the reply as returned and reports every
    departure; nothing is dropped or shortened. A beat whose leading
    timestamp is invalid or outside its scene is still rejected above.

The module needs only the standard library and `.rubric`.
"""

from __future__ import annotations

import dataclasses
import json
import math
import re
from dataclasses import dataclass
from typing import Any, Literal, get_args, get_origin, get_type_hints

from .rubric import DIMENSION_IDS, SCALE

TOLERANCE_S = 1.0
SCORE_RANGE = (0, max(SCALE))       # 0 = cannot be assessed from the material supplied
# The caps the prompt (llm.SYSTEM) states; a test keeps the two in step.
MAX_SCENES = 12
MAX_BEATS = 5                       # per scene
MAX_FINDINGS_PER_DIMENSION = 5
MAX_CLOSING = 6                     # per closing list
CLOSING_LISTS = ("strengths", "weaknesses", "reusable_techniques", "improvements")
NOTE_WORDS_UNDER = 25               # a frame note has fewer words than this
# C0 controls other than tab, newline and carriage return, plus DEL.
_CONTROL = {chr(c) for c in range(0x20) if chr(c) not in "\t\n\r"} | {"\x7f"}
# mm:ss or hh:mm:ss, optionally with a fraction; not part of a longer number or id.
_TIMESTAMP = re.compile(r"(?<![\w.:])(\d{1,3}(?::\d{1,2}){1,2}(?:\.\d+)?)(?![\w:])")
_FRAME = re.compile(r"(?<![A-Za-z0-9])F\d+(?![A-Za-z0-9])")
# After a leading timestamp, a beat continues " — what happens".
_BEAT_REST = re.compile(r"\s+\u2014\s+\S")
# A sentence end followed by the start of another sentence.
_SENTENCE_BREAK = re.compile(r"[.!?][\"')\]\u201d\u2019]*\s+[A-Z\"\u201c]")
# Titles and abbreviations whose period does not end a sentence, even when a
# capitalised word follows ("Dr. Lee", "vs. Blue"), compared lowercased.
_NON_TERMINAL_ABBREVIATIONS = frozenset({
    "dr", "mr", "mrs", "ms", "mx", "prof", "st", "jr", "sr",
    "vs", "etc", "e.g", "i.e", "cf", "approx",
})
_WORD_BEFORE = re.compile(r"[\w.]+$")


def _has_sentence_break(text: str) -> bool:
    """True when text holds more than one sentence.

    A period directly after a title or common abbreviation is not a break.
    """
    for m in _SENTENCE_BREAK.finditer(text):
        if text[m.start()] == ".":
            word = _WORD_BEFORE.search(text, 0, m.start())
            if word and word.group().lower() in _NON_TERMINAL_ABBREVIATIONS:
                continue
        return True
    return False

CONFIDENCES = ["high", "medium", "low"]
BASES = ["direct_frames", "transcript", "local_measurement", "screenplay", "inference"]
SEVERITIES = ["strength", "info", "minor", "major"]
REFERENCE_KINDS = ["verified", "inferred"]
# Everything except `content` is promotional or packaging material and is kept out of the scores.
SCENE_KINDS = ["content", "sponsor_or_ad", "title_or_ident", "call_to_action", "credits_or_end_card"]


# ════════════════════════════════════════════════════════════════════════ #
# Schema sent to the model
# ════════════════════════════════════════════════════════════════════════ #

def _strict(schema):
    """Structured outputs need every object closed and every property required."""
    if isinstance(schema, dict):
        if schema.get("type") == "object":
            schema.setdefault("additionalProperties", False)
            schema.setdefault("required", list(schema.get("properties", {})))
        for v in schema.values():
            _strict(v)
    elif isinstance(schema, list):
        for v in schema:
            _strict(v)
    return schema


_S = {"type": "string"}
_CONF = {"type": "string", "enum": CONFIDENCES}
_BASIS = {"type": "string", "enum": BASES}
_STRINGS = {"type": "array", "items": _S}

# Kept deliberately flat: the API compiles the schema into a grammar and rejects
# deeply nested arrays of objects with many enums ("compiled grammar is too large").
SYNTH_SCHEMA = _strict({"type": "object", "properties": {
    "summary": _S,
    "premise": _S,
    "frame_notes": {"type": "array", "items": {"type": "object", "properties": {
        "frame_id": _S, "note": _S}}},
    "scenes": {"type": "array", "items": {"type": "object", "properties": {
        "start_s": {"type": "number"}, "end_s": {"type": "number"},
        "kind": {"type": "string", "enum": SCENE_KINDS}, "title": _S, "purpose": _S,
        "beats": _STRINGS}}},
    "scores": {"type": "array", "items": {"type": "object", "properties": {
        "dimension": {"type": "string", "enum": DIMENSION_IDS},
        "score": {"type": "integer"}, "rationale": _S, "confidence": _CONF}}},
    "findings": {"type": "array", "items": {"type": "object", "properties": {
        "dimension": {"type": "string", "enum": DIMENSION_IDS},
        "severity": {"type": "string", "enum": SEVERITIES},
        "claim": _S, "evidence": _S, "when": _S, "basis": _BASIS, "confidence": _CONF}}},
    "references": {"type": "array", "items": {"type": "object", "properties": {
        "reference": _S, "kind": {"type": "string", "enum": REFERENCE_KINDS}, "evidence": _S}}},
    "retention_hypotheses": {"type": "array", "items": {"type": "object", "properties": {
        "t_s": {"type": "number"}, "hypothesis": _S}}},
    "screenplay_comparison": {"type": "object", "properties": {
        "available": {"type": "boolean"}, "omissions": _STRINGS, "inconsistencies": _STRINGS,
        "execution_gaps": _STRINGS}},
    "strengths": _STRINGS,
    "weaknesses": _STRINGS,
    "reusable_techniques": {"type": "array", "items": {"type": "object", "properties": {
        "technique": _S, "where": _S, "how_to_reuse": _S}}},
    "improvements": {"type": "array", "items": {"type": "object", "properties": {
        "priority": {"type": "integer"}, "change": _S, "why": _S}}},
    "not_assessable": _STRINGS,
}})


# ════════════════════════════════════════════════════════════════════════ #
# Typed form
# ════════════════════════════════════════════════════════════════════════ #

Dimension = Literal[tuple(DIMENSION_IDS)]
Confidence = Literal[tuple(CONFIDENCES)]
Basis = Literal[tuple(BASES)]
Severity = Literal[tuple(SEVERITIES)]
ReferenceKind = Literal[tuple(REFERENCE_KINDS)]
SceneKind = Literal[tuple(SCENE_KINDS)]


class SynthesisInvalid(ValueError):
    """The model's reply cannot be used. `problems` names every defect found."""

    def __init__(self, problems: list[str]):
        self.problems = list(problems)
        super().__init__("model output failed validation: " + "; ".join(self.problems))


@dataclass(frozen=True)
class FrameNote:
    frame_id: str
    note: str


@dataclass(frozen=True)
class Scene:
    start_s: float
    end_s: float
    kind: SceneKind
    title: str
    purpose: str
    beats: tuple[str, ...]


@dataclass(frozen=True)
class Score:
    dimension: Dimension
    score: int
    rationale: str
    confidence: Confidence


@dataclass(frozen=True)
class Finding:
    dimension: Dimension
    severity: Severity
    claim: str
    evidence: str
    when: str
    basis: Basis
    confidence: Confidence


@dataclass(frozen=True)
class Reference:
    reference: str
    kind: ReferenceKind
    evidence: str


@dataclass(frozen=True)
class RetentionHypothesis:
    t_s: float
    hypothesis: str


@dataclass(frozen=True)
class ScreenplayComparison:
    available: bool
    omissions: tuple[str, ...]
    inconsistencies: tuple[str, ...]
    execution_gaps: tuple[str, ...]


@dataclass(frozen=True)
class Technique:
    technique: str
    where: str
    how_to_reuse: str


@dataclass(frozen=True)
class Improvement:
    priority: int
    change: str
    why: str


@dataclass(frozen=True)
class Synthesis:
    summary: str
    premise: str
    frame_notes: tuple[FrameNote, ...]
    scenes: tuple[Scene, ...]
    scores: tuple[Score, ...]
    findings: tuple[Finding, ...]
    references: tuple[Reference, ...]
    retention_hypotheses: tuple[RetentionHypothesis, ...]
    screenplay_comparison: ScreenplayComparison
    strengths: tuple[str, ...]
    weaknesses: tuple[str, ...]
    reusable_techniques: tuple[Technique, ...]
    improvements: tuple[Improvement, ...]
    not_assessable: tuple[str, ...]

    def to_dict(self) -> dict:
        """Plain JSON-ready form, in schema field order."""
        return _plain(self)


@dataclass(frozen=True)
class SynthesisContext:
    """What the request actually carried, which the reply is checked against."""
    duration_s: float | None          # None when the probe could not tell
    frames_sent: frozenset[str]       # ids of the stills in the request
    frames_known: frozenset[str]      # ids of every sampled frame (OCR lists them too)
    transcript_sent: bool
    screenplay_sent: bool


def _plain(value: Any) -> Any:
    if dataclasses.is_dataclass(value):
        return {f.name: _plain(getattr(value, f.name)) for f in dataclasses.fields(value)}
    if isinstance(value, tuple):
        return [_plain(v) for v in value]
    return value


# ════════════════════════════════════════════════════════════════════════ #
# Typed parse
# ════════════════════════════════════════════════════════════════════════ #

def _reject_constant(name: str) -> Any:
    raise ValueError(f"{name} is not a JSON value")


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict:
    out: dict = {}
    for k, v in pairs:
        if k in out:
            raise ValueError(f"duplicate key {k!r}")
        out[k] = v
    return out


MAX_JSON_DEPTH = 32   # the schema nests 4 levels; anything far deeper is not an analysis


def _json_depth(text: str) -> int:
    """Deepest bracket nesting in `text`, ignoring brackets inside JSON strings."""
    depth = deepest = 0
    in_string = escaped = False
    for ch in text:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch in "[{":
            depth += 1
            deepest = max(deepest, depth)
        elif ch in "]}":
            depth -= 1
    return deepest


def decode_json(text: str) -> Any:
    """Strict JSON decode: duplicate keys, NaN and Infinity are errors.

    Nesting deeper than MAX_JSON_DEPTH is an error too, checked before
    decoding so the bound does not depend on the interpreter's decoder (Python
    3.14 decodes 20,000 levels without a RecursionError); a RecursionError the
    decoder still raises is mapped the same way.
    """
    if _json_depth(text) > MAX_JSON_DEPTH:
        raise SynthesisInvalid(["the reply is nested too deeply to decode"])
    try:
        return json.loads(text, object_pairs_hook=_no_duplicates, parse_constant=_reject_constant)
    except ValueError as exc:  # JSONDecodeError is a ValueError
        raise SynthesisInvalid([f"the reply is not valid JSON: {exc}"]) from None
    except RecursionError:
        raise SynthesisInvalid(["the reply is nested too deeply to decode"]) from None


def _json_type(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    return "object"


def _join(path: str, name: str) -> str:
    return f"{path}.{name}" if path else name


def _build(tp: Any, value: Any, path: str, problems: list[str]) -> Any:
    """Map decoded JSON onto `tp`, appending a problem per defect found.

    Returns None when the value could not be built; the caller then knows a
    problem was recorded.
    """
    if dataclasses.is_dataclass(tp):
        if not isinstance(value, dict):
            problems.append(f"{path or 'reply'}: expected object, got {_json_type(value)}")
            return None
        hints = get_type_hints(tp)
        for key in value:
            if key not in hints:
                problems.append(f"{_join(path, key)}: unknown field")
        kwargs, ok = {}, True
        for f in dataclasses.fields(tp):
            if f.name not in value:
                problems.append(f"{_join(path, f.name)}: missing")
                ok = False
                continue
            before = len(problems)
            kwargs[f.name] = _build(hints[f.name], value[f.name], _join(path, f.name), problems)
            ok = ok and len(problems) == before
        return tp(**kwargs) if ok else None
    if get_origin(tp) is tuple:
        if not isinstance(value, list):
            problems.append(f"{path}: expected array, got {_json_type(value)}")
            return None
        item_tp = get_args(tp)[0]
        return tuple(_build(item_tp, v, f"{path}[{i}]", problems) for i, v in enumerate(value))
    if get_origin(tp) is Literal:
        allowed = get_args(tp)
        if not isinstance(value, str):
            problems.append(f"{path}: expected string, got {_json_type(value)}")
            return None
        if value not in allowed:
            problems.append(f"{path}: {value!r} is not one of {', '.join(allowed)}")
            return None
        return value
    if tp is str:
        if not isinstance(value, str):
            problems.append(f"{path}: expected string, got {_json_type(value)}")
            return None
        return value
    if tp is bool:
        if not isinstance(value, bool):
            problems.append(f"{path}: expected boolean, got {_json_type(value)}")
            return None
        return value
    if tp is int:
        if isinstance(value, bool) or not isinstance(value, int):
            problems.append(f"{path}: expected integer, got {_json_type(value)}")
            return None
        return value
    if tp is float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            problems.append(f"{path}: expected number, got {_json_type(value)}")
            return None
        if not math.isfinite(value):        # 1e400 decodes to inf
            problems.append(f"{path}: not a finite number")
            return None
        return value
    raise TypeError(f"unsupported field type {tp!r} at {path}")


# ════════════════════════════════════════════════════════════════════════ #
# Semantic validation
# ════════════════════════════════════════════════════════════════════════ #

def _strings(value: Any, path: str):
    if dataclasses.is_dataclass(value):
        for f in dataclasses.fields(value):
            yield from _strings(getattr(value, f.name), _join(path, f.name))
    elif isinstance(value, tuple):
        for i, v in enumerate(value):
            yield from _strings(v, f"{path}[{i}]")
    elif isinstance(value, str):
        yield path, value


def parse_timestamp(token: str) -> float | None:
    """Seconds for `mm:ss` or `hh:mm:ss` (with an optional fraction), or None if malformed."""
    whole, _, frac = token.partition(".")
    parts = [int(p) for p in whole.split(":")]
    if any(p >= 60 for p in parts[1:]):
        return None
    seconds = 0
    for p in parts:
        seconds = seconds * 60 + p
    return seconds + (float("0." + frac) if frac else 0.0)


def _past_end(t: float, ctx: SynthesisContext) -> bool:
    return ctx.duration_s is not None and t > ctx.duration_s + TOLERANCE_S


def _end_msg(ctx: SynthesisContext) -> str:
    return f"is past the end of the {ctx.duration_s} s video"


def _check_moments(text: str, path: str, ctx: SynthesisContext, problems: list[str]) -> None:
    """Frame ids and timestamps cited in `text` must exist in this video."""
    for frame in _FRAME.findall(text):
        if frame not in ctx.frames_known:
            problems.append(f"{path}: {frame} is not a frame of this video")
    for token in _TIMESTAMP.findall(text):
        t = parse_timestamp(token)
        if t is None:
            problems.append(f"{path}: {token} is not a valid timestamp")
        elif _past_end(t, ctx):
            problems.append(f"{path}: {token} {_end_msg(ctx)}")


def validate_synthesis(syn: Synthesis, ctx: SynthesisContext) -> list[str]:
    """Constraints the schema cannot express; returns the problems found."""
    problems: list[str] = []
    for path, s in _strings(syn, ""):
        if not s.strip():
            problems.append(f"{path}: blank")
        elif _CONTROL & set(s):
            problems.append(f"{path}: control character in text")

    # Scenes: forwards, in order, inside the video; beats inside their scene.
    if not syn.scenes:
        problems.append("scenes: 0 items, expected at least 1")
    for i, sc in enumerate(syn.scenes):
        p = f"scenes[{i}]"
        if sc.start_s < 0:
            problems.append(f"{p}.start_s: {sc.start_s} is negative")
        if sc.end_s <= sc.start_s:
            problems.append(f"{p}: end_s {sc.end_s} is not after start_s {sc.start_s}")
        if _past_end(sc.end_s, ctx):
            problems.append(f"{p}.end_s: {sc.end_s} {_end_msg(ctx)}")
        if i and sc.start_s < syn.scenes[i - 1].end_s - TOLERANCE_S:
            problems.append(f"{p}: starts at {sc.start_s}, before scenes[{i - 1}] "
                            f"ends at {syn.scenes[i - 1].end_s}")
        for j, beat in enumerate(sc.beats):
            m = _TIMESTAMP.match(beat.lstrip())
            if not m:
                continue
            t = parse_timestamp(m.group(1))
            if t is None:
                problems.append(f"{p}.beats[{j}]: {m.group(1)} is not a valid timestamp")
            elif not sc.start_s - TOLERANCE_S <= t <= sc.end_s + TOLERANCE_S:
                problems.append(f"{p}.beats[{j}]: {m.group(1)} is outside the scene "
                                f"({sc.start_s}–{sc.end_s} s)")

    # Scores: exactly one per rubric dimension, on the scale.
    lo, hi = SCORE_RANGE
    seen: set[str] = set()
    for i, sc in enumerate(syn.scores):
        if sc.dimension in seen:
            problems.append(f"scores[{i}].dimension: second score for {sc.dimension}")
        seen.add(sc.dimension)
        if not lo <= sc.score <= hi:
            problems.append(f"scores[{i}].score: {sc.score} is outside {lo} to {hi}")
    for d in DIMENSION_IDS:
        if d not in seen:
            problems.append(f"scores: no score for {d}")

    # Findings: cited moments exist; the basis was actually available.
    for i, f in enumerate(syn.findings):
        p = f"findings[{i}]"
        _check_moments(f.when, f"{p}.when", ctx, problems)
        if f.basis == "direct_frames" and not ctx.frames_sent:
            problems.append(f"{p}.basis: direct_frames, but no stills were sent")
        elif f.basis == "transcript" and not ctx.transcript_sent:
            problems.append(f"{p}.basis: transcript, but no transcript was sent")
        elif f.basis == "screenplay" and not ctx.screenplay_sent:
            problems.append(f"{p}.basis: screenplay, but no screenplay was sent")
    for i, t in enumerate(syn.reusable_techniques):
        _check_moments(t.where, f"reusable_techniques[{i}].where", ctx, problems)

    # Frame notes: only for stills that were sent, once each.
    noted: set[str] = set()
    for i, n in enumerate(syn.frame_notes):
        p = f"frame_notes[{i}].frame_id"
        if n.frame_id not in ctx.frames_sent:
            problems.append(f"{p}: {n.frame_id} was not sent")
        elif n.frame_id in noted:
            problems.append(f"{p}: second note for {n.frame_id}")
        noted.add(n.frame_id)

    for i, h in enumerate(syn.retention_hypotheses):
        p = f"retention_hypotheses[{i}].t_s"
        if h.t_s < 0:
            problems.append(f"{p}: {h.t_s} is negative")
        elif _past_end(h.t_s, ctx):
            problems.append(f"{p}: {h.t_s} {_end_msg(ctx)}")

    for i, imp in enumerate(syn.improvements):
        if imp.priority < 1:
            problems.append(f"improvements[{i}].priority: {imp.priority} is below 1")

    # The screenplay comparison exists exactly when a screenplay was sent.
    cmp_ = syn.screenplay_comparison
    if cmp_.available and not ctx.screenplay_sent:
        problems.append("screenplay_comparison.available: true, but no screenplay was sent")
    elif not cmp_.available and ctx.screenplay_sent:
        problems.append("screenplay_comparison.available: false, but a screenplay was sent")
    if not cmp_.available:
        for name in ("omissions", "inconsistencies", "execution_gaps"):
            if getattr(cmp_, name):
                problems.append(f"screenplay_comparison.{name}: must be empty when available is false")
    return problems


def form_departures(syn: Synthesis, ctx: SynthesisContext) -> list[str]:
    """Where a valid reply departs from the caps and form the prompt asks for.

    Each departure is one message; a list over its cap is one message however
    long it is. The reply is not changed and nothing is raised: the caller
    keeps the reply and reports these.
    """
    out: list[str] = []
    if len(syn.scenes) > MAX_SCENES:
        out.append(f"scenes: {len(syn.scenes)} scenes, at most {MAX_SCENES}")
    for i, sc in enumerate(syn.scenes):
        if len(sc.beats) > MAX_BEATS:
            out.append(f"scenes[{i}].beats: {len(sc.beats)} beats, at most {MAX_BEATS}")
        for j, beat in enumerate(sc.beats):
            m = _TIMESTAMP.match(beat)
            if not m:
                out.append(f"scenes[{i}].beats[{j}]: does not start with a mm:ss timestamp")
            elif not _BEAT_REST.match(beat, m.end()):
                out.append(f'scenes[{i}].beats[{j}]: not in the form "mm:ss \u2014 what happens"')

    per_dimension: dict[str, int] = {}
    for f in syn.findings:
        per_dimension[f.dimension] = per_dimension.get(f.dimension, 0) + 1
    for d in DIMENSION_IDS:
        if per_dimension.get(d, 0) > MAX_FINDINGS_PER_DIMENSION:
            out.append(f"findings: {per_dimension[d]} for {d}, at most {MAX_FINDINGS_PER_DIMENSION}")
    for i, f in enumerate(syn.findings):
        if not _FRAME.search(f.when) and not _TIMESTAMP.search(f.when):
            out.append(f"findings[{i}].when: cites no timestamp or frame id")

    for name in CLOSING_LISTS:
        n = len(getattr(syn, name))
        if n > MAX_CLOSING:
            out.append(f"{name}: {n} entries, at most {MAX_CLOSING}")

    for i, note in enumerate(syn.frame_notes):
        words = len(note.note.split())
        if words >= NOTE_WORDS_UNDER:
            out.append(f"frame_notes[{i}].note: {words} words, the limit is under {NOTE_WORDS_UNDER}")
    missing = ctx.frames_sent - {n.frame_id for n in syn.frame_notes}
    if missing:
        out.append(f"frame_notes: no note for {', '.join(sorted(missing))}")

    for field_name, items in (("findings", syn.findings), ("references", syn.references)):
        for i, item in enumerate(items):
            if _has_sentence_break(item.evidence):
                out.append(f"{field_name}[{i}].evidence: more than one sentence")
    return out


def parse_synthesis(text: str, ctx: SynthesisContext) -> Synthesis:
    """Decode, type and validate the model's reply, or raise SynthesisInvalid.

    ARCHITECTURAL REQUIREMENT: LLMs will always produce some form of error.
    Absence of output verification is a design defect, not a runtime bug.
    All LLM output must be treated as untrusted and validated explicitly.
    """
    data = decode_json(text)
    problems: list[str] = []
    syn = _build(Synthesis, data, "", problems)
    if syn is not None:  # typed despite unknown fields: report semantics too
        problems += validate_synthesis(syn, ctx)
    if problems:
        raise SynthesisInvalid(problems)
    return syn


# ════════════════════════════════════════════════════════════════════════ #
# Schema drift
# ════════════════════════════════════════════════════════════════════════ #

_SCALAR = {str: "string", int: "integer", float: "number", bool: "boolean"}


def _drift(tp: Any, schema: dict, path: str) -> list[str]:
    out: list[str] = []
    where = path or "root"
    if dataclasses.is_dataclass(tp):
        names = [f.name for f in dataclasses.fields(tp)]
        hints = get_type_hints(tp)
        if schema.get("type") != "object" or schema.get("additionalProperties") is not False:
            out.append(f"{where}: schema is not a closed object")
        props = schema.get("properties", {})
        if list(props) != names:
            out.append(f"{where}: schema fields {list(props)} != {names}")
        if sorted(schema.get("required", [])) != sorted(names):
            out.append(f"{where}: not every field is required")
        for n in names:
            if n in props:
                out += _drift(hints[n], props[n], _join(path, n))
    elif get_origin(tp) is tuple:
        if schema.get("type") != "array":
            out.append(f"{where}: schema is not an array")
        out += _drift(get_args(tp)[0], schema.get("items", {}), f"{path}[]")
    elif get_origin(tp) is Literal:
        if schema != {"type": "string", "enum": list(get_args(tp))}:
            out.append(f"{where}: schema enum differs from {list(get_args(tp))}")
    elif tp in _SCALAR:
        if schema != {"type": _SCALAR[tp]}:
            out.append(f"{where}: schema is not a plain {_SCALAR[tp]}")
    else:
        out.append(f"{where}: unsupported type {tp!r}")
    return out


def schema_drift() -> list[str]:
    """Differences between SYNTH_SCHEMA and the Synthesis dataclasses."""
    return _drift(Synthesis, SYNTH_SCHEMA, "")
