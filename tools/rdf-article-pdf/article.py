"""The article the model writes: request, typed parse and validation.

ARCHITECTURAL REQUIREMENT: LLMs will always produce some form of error.
Absence of output verification is a design defect, not a runtime bug.
All LLM output must be treated as untrusted and validated explicitly.

`compose_article` makes exactly one request and returns an `Article` only when
the reply passes every check below; anything else raises `ArticleInvalid`,
which lists each problem found. There is no retry and no repair: a reply that
fails is never rendered.

  * Typed parse. The reply text is decoded with duplicate keys, NaN and
    Infinity rejected, then mapped onto frozen dataclasses. Unknown fields,
    missing fields and wrong JSON types (a boolean is never a string) are
    problems. The JSON schema sent to the model is checked against the
    dataclasses by `schema_drift`, so the two cannot diverge unnoticed.
  * Semantic validation. Every string is non-blank and free of control
    characters; there is at least one section, 5 to 8 key facts and 5 to 8
    timeline entries, as the brief demands; key-fact labels are distinct; and
    timeline markers and events fit the fixed geometry of the drawn timeline,
    with no line break in a marker (it is drawn as a single string). The
    section bodies hold at least WORDS_FLOOR words: the brief asks for
    "roughly" WORDS_TARGET, and no reading of roughly reaches half of it.
  * Length warnings. An article of WORDS_FLOOR words or more but outside
    WORDS_TARGET is kept: "roughly" names a target, not a limit, the layout
    has no length limit, and the request is already paid for. It is not
    passed silently either: `compose_article` hands each departure to `warn`
    (stderr by default) and the PDF is still written.
  * Unusable replies. A refusal, a reply cut off at the output-token limit,
    and a reply with no text block or more than one are problems too.

The module needs only the standard library; the Anthropic SDK is imported
when no client is supplied.
"""

from __future__ import annotations

import dataclasses
import json
import os
from dataclasses import dataclass
from pathlib import Path
import sys
from typing import Any, Callable, get_args, get_origin, get_type_hints

# The brief asks for 5 to 8 key facts and a timeline of 5 to 8 moments.
KEY_FACTS_RANGE = (5, 8)
TIMELINE_RANGE = (5, 8)
# The timeline is drawn with fixed geometry (main.TimelineDiagram): the marker
# is right-aligned in the ~1.35 in left of the spine plus the page margin, and
# each event gets a 46 pt row, three 12 pt lines of ~70 characters. Longer
# text runs off the page or over the next row.
MARKER_MAX = 20
EVENT_MAX = 200
# The brief asks for "roughly 700-1000 words across the sections" (PROMPT).
# Outside the target is a warning; under half its lower end is rejected.
WORDS_TARGET = (700, 1000)
WORDS_FLOOR = WORDS_TARGET[0] // 2
# C0 controls other than tab, newline and carriage return, plus DEL.
_CONTROL = {chr(c) for c in range(0x20) if chr(c) not in "\t\n\r"} | {"\x7f"}


class ArticleInvalid(Exception):
    """The model's reply cannot be used. `problems` names every defect found."""

    def __init__(self, problems: list[str]):
        self.problems = list(problems)
        super().__init__("model output failed validation: " + "; ".join(self.problems))


@dataclass(frozen=True)
class Section:
    heading: str
    body: str


@dataclass(frozen=True)
class KeyFact:
    label: str
    value: str


@dataclass(frozen=True)
class TimelineEntry:
    marker: str
    event: str


@dataclass(frozen=True)
class PullQuote:
    text: str
    attribution: str


@dataclass(frozen=True)
class Article:
    kicker: str
    headline: str
    standfirst: str
    byline: str
    dateline: str
    sections: tuple[Section, ...]
    key_facts: tuple[KeyFact, ...]
    timeline: tuple[TimelineEntry, ...]
    pull_quote: PullQuote

    def to_dict(self) -> dict:
        """Plain JSON-ready form, in schema field order."""
        return _plain(self)


def _plain(value: Any) -> Any:
    if dataclasses.is_dataclass(value):
        return {f.name: _plain(getattr(value, f.name)) for f in dataclasses.fields(value)}
    if isinstance(value, tuple):
        return [_plain(v) for v in value]
    return value


# ════════════════════════════════════════════════════════════════════════ #
# Request
# ════════════════════════════════════════════════════════════════════════ #

def _closed(properties: dict) -> dict:
    return {"type": "object", "additionalProperties": False,
            "properties": properties, "required": list(properties)}


def _pair(a: str, b: str) -> dict:
    return _closed({a: {"type": "string"}, b: {"type": "string"}})


ARTICLE_SCHEMA = _closed({
    "kicker": {"type": "string"},
    "headline": {"type": "string"},
    "standfirst": {"type": "string"},
    "byline": {"type": "string"},
    "dateline": {"type": "string"},
    "sections": {"type": "array", "items": _pair("heading", "body")},
    "key_facts": {"type": "array", "items": _pair("label", "value")},
    "timeline": {"type": "array", "items": _pair("marker", "event")},
    "pull_quote": _pair("text", "attribution"),
})

SYSTEM = """You are a senior staff writer and desk editor producing finished, \
publication-grade journalism. You write clean, authoritative, professional prose \
in the register of a quality national newspaper or magazine. You never mention \
data, datasets, triples, extraction, models, pipelines, or how any information \
was obtained — you write the article as a journalist who simply knows the story."""

PROMPT = """Below is a fact sheet of discrete statements about a single news \
event, followed by the named entities and the relationships that appear in them. \
Some statements are noisy, redundant, or mutually contradictory.

Write a COMPLETE, EXTENDED, publication-grade feature article that reports this \
event. Requirements:

- Cherry-pick the salient, newsworthy facts. Reconcile them into ONE coherent, \
internally consistent narrative; silently discard noise, fragments, and any \
statement that contradicts the dominant account. Do not hedge about \
inconsistencies — resolve them and write with authority.
- Professional journalistic style: a crisp headline, a one-line kicker \
(section/topic label), a compelling standfirst (dek), a plausible byline and \
dateline, and several titled sections of flowing, well-structured prose. Aim \
for a substantial article (roughly 700–1000 words across the sections).
- Each section's `body` is one or more full paragraphs; separate paragraphs \
with a blank line (\\n\\n). Write real sentences and real transitions — not \
bullet points or sentence fragments.
- Provide 5–8 `key_facts` (label/value pairs for an at-a-glance box), a \
chronological `timeline` of 5–8 key moments (each a short marker such as a \
minute, time, or phase, of at most 20 characters, plus a one-line event), and \
one strong `pull_quote` with a plausible attribution drawn from the material.
- Absolutely no meta-commentary about sources, data, extraction, or processing. \
Output only the article content.

FACT SHEET (statements, in narrative order):
{triples}

ENTITIES:
{entities}

RELATIONSHIPS:
{predicates}
"""


def load_api_key(repo_root: Path) -> None:
    if os.environ.get("ANTHROPIC_API_KEY"):
        return
    env = repo_root / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            line = line.strip()
            if line.startswith("ANTHROPIC_API_KEY="):
                os.environ["ANTHROPIC_API_KEY"] = line.split("=", 1)[1].strip()
                break


def _stderr_warning(message: str) -> None:
    print(f"rdf-article-pdf: warning: {message}", file=sys.stderr)


def compose_article(facts: dict, *, model: str, repo_root: Path,
                    client: Any = None,
                    warn: Callable[[str], None] = _stderr_warning) -> Article:
    """Ask the model for the article once; return it only if it validates.

    ARCHITECTURAL REQUIREMENT: LLMs will always produce some form of error.
    Absence of output verification is a design defect, not a runtime bug.
    All LLM output must be treated as untrusted and validated explicitly.

    Raises ArticleInvalid on a refusal, a truncated reply, a reply without
    exactly one text block, or text that fails `parse_article`. A valid
    article whose length is outside the brief's target is returned, and each
    `length_warnings` entry is passed to `warn` first.
    """
    if client is None:
        import anthropic

        load_api_key(repo_root)
        client = anthropic.Anthropic()
    prompt = PROMPT.format(
        triples="\n".join(f"- {t}" for t in facts["triples"]),
        entities=", ".join(facts["entities"]),
        predicates=", ".join(facts["predicates"]),
    )
    response = client.messages.create(
        model=model,
        max_tokens=16000,
        thinking={"type": "adaptive"},
        output_config={"effort": "high",
                       "format": {"type": "json_schema", "schema": ARTICLE_SCHEMA}},
        system=SYSTEM,
        messages=[{"role": "user", "content": prompt}],
    )
    if response.stop_reason == "refusal":
        raise ArticleInvalid(["the model refused to write the article"])
    if response.stop_reason == "max_tokens":
        raise ArticleInvalid(["the reply stopped at the output token limit "
                              "and is incomplete"])
    texts = [b.text for b in response.content if b.type == "text"]
    if not texts:
        raise ArticleInvalid(["the reply has no text block"])
    if len(texts) > 1:
        raise ArticleInvalid([f"the reply has {len(texts)} text blocks, expected 1"])
    article = parse_article(texts[0])
    for message in length_warnings(article):
        warn(message)
    return article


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


def decode_json(text: str) -> Any:
    """Strict JSON decode: duplicate keys, NaN and Infinity are errors.

    Nesting deeper than the decoder's recursion limit is an error too: the
    decoder raises RecursionError, which is mapped here so that it reaches the
    caller as ArticleInvalid like any other defect in the reply.
    """
    try:
        return json.loads(text, object_pairs_hook=_no_duplicates,
                          parse_constant=_reject_constant)
    except ValueError as exc:  # JSONDecodeError is a ValueError
        raise ArticleInvalid([f"the reply is not valid JSON: {exc}"]) from None
    except RecursionError:
        raise ArticleInvalid(["the reply is nested too deeply to decode"]) from None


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


def _build(tp: Any, value: Any, path: str, problems: list[str]) -> Any:
    """Map decoded JSON onto `tp`, appending a problem per defect found."""
    if dataclasses.is_dataclass(tp):
        if not isinstance(value, dict):
            problems.append(f"{path or 'reply'}: expected object, got {_json_type(value)}")
            return None
        hints = get_type_hints(tp)
        names = [f.name for f in dataclasses.fields(tp)]
        for key in value:
            if key not in hints:
                problems.append(f"{_join(path, key)}: unknown field")
        kwargs, ok = {}, True
        for name in names:
            if name not in value:
                problems.append(f"{_join(path, name)}: missing")
                ok = False
                continue
            before = len(problems)
            kwargs[name] = _build(hints[name], value[name], _join(path, name), problems)
            ok = ok and len(problems) == before
        return tp(**kwargs) if ok else None
    if get_origin(tp) is tuple:
        (item_tp, _) = get_args(tp)
        if not isinstance(value, list):
            problems.append(f"{path}: expected array, got {_json_type(value)}")
            return None
        return tuple(_build(item_tp, v, f"{path}[{i}]", problems)
                     for i, v in enumerate(value))
    if tp is str:
        if not isinstance(value, str):
            problems.append(f"{path}: expected string, got {_json_type(value)}")
            return None
        return value
    raise TypeError(f"unsupported field type {tp!r} at {path}")


def _join(path: str, name: str) -> str:
    return f"{path}.{name}" if path else name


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


def _count(problems: list[str], name: str, n: int, lo: int, hi: int | None) -> None:
    if n < lo or (hi is not None and n > hi):
        want = f"{lo} to {hi}" if hi is not None else f"at least {lo}"
        problems.append(f"{name}: {n} items, expected {want}")


def article_words(art: Article) -> int:
    """Words in the section bodies, the part the brief's word count covers."""
    return sum(len(sec.body.split()) for sec in art.sections)


def length_warnings(art: Article) -> list[str]:
    """Departures from the brief's length target that do not make the article unusable."""
    n, (lo, hi) = article_words(art), WORDS_TARGET
    if lo <= n <= hi:
        return []
    return [f"the article has {n} words in its section bodies; the brief asks for "
            f"roughly {lo} to {hi}. It is rendered as written."]


def validate_article(art: Article) -> list[str]:
    """Constraints the schema cannot express; returns the problems found."""
    problems: list[str] = []
    for path, s in _strings(art, ""):
        if not s.strip():
            problems.append(f"{path}: blank")
        elif _CONTROL & set(s):
            problems.append(f"{path}: control character in text")
    _count(problems, "sections", len(art.sections), 1, None)
    words = article_words(art)
    if words < WORDS_FLOOR:
        problems.append(f"sections: {words} words in the bodies, at least {WORDS_FLOOR}")
    _count(problems, "key_facts", len(art.key_facts), *KEY_FACTS_RANGE)
    _count(problems, "timeline", len(art.timeline), *TIMELINE_RANGE)
    seen: dict[str, int] = {}
    for i, fact in enumerate(art.key_facts):
        norm = " ".join(fact.label.split()).casefold()
        if norm in seen:
            problems.append(f"key_facts[{i}].label: duplicates key_facts[{seen[norm]}]")
        else:
            seen[norm] = i
    for i, entry in enumerate(art.timeline):
        if "\n" in entry.marker or "\r" in entry.marker:
            problems.append(f"timeline[{i}].marker: line break in a one-line marker")
        if len(entry.marker) > MARKER_MAX:
            problems.append(f"timeline[{i}].marker: {len(entry.marker)} characters, "
                            f"at most {MARKER_MAX} fit the timeline")
        if len(entry.event) > EVENT_MAX:
            problems.append(f"timeline[{i}].event: {len(entry.event)} characters, "
                            f"at most {EVENT_MAX} fit the timeline")
    return problems


def parse_article(text: str) -> Article:
    """Decode, type and validate the model's reply, or raise ArticleInvalid.

    ARCHITECTURAL REQUIREMENT: LLMs will always produce some form of error.
    Absence of output verification is a design defect, not a runtime bug.
    All LLM output must be treated as untrusted and validated explicitly.
    """
    data = decode_json(text)
    problems: list[str] = []
    art = _build(Article, data, "", problems)
    if art is not None:  # typed despite unknown fields: report semantics too
        problems += validate_article(art)
    if problems:
        raise ArticleInvalid(problems)
    return art


# ════════════════════════════════════════════════════════════════════════ #
# Schema drift
# ════════════════════════════════════════════════════════════════════════ #

def _drift(tp: Any, schema: dict, path: str) -> list[str]:
    out: list[str] = []
    if dataclasses.is_dataclass(tp):
        names = [f.name for f in dataclasses.fields(tp)]
        hints = get_type_hints(tp)
        if schema.get("type") != "object" or schema.get("additionalProperties") is not False:
            out.append(f"{path or 'root'}: schema is not a closed object")
        props = schema.get("properties", {})
        if list(props) != names:
            out.append(f"{path or 'root'}: schema fields {list(props)} != {names}")
        if sorted(schema.get("required", [])) != sorted(names):
            out.append(f"{path or 'root'}: not every field is required")
        for n in names:
            if n in props:
                out += _drift(hints[n], props[n], _join(path, n))
    elif get_origin(tp) is tuple:
        if schema.get("type") != "array":
            out.append(f"{path}: schema is not an array")
        out += _drift(get_args(tp)[0], schema.get("items", {}), f"{path}[]")
    elif tp is str:
        if schema != {"type": "string"}:
            out.append(f"{path}: schema is not a plain string")
    else:
        out.append(f"{path}: unsupported type {tp!r}")
    return out


def schema_drift() -> list[str]:
    """Differences between ARTICLE_SCHEMA and the Article dataclasses."""
    return _drift(Article, ARTICLE_SCHEMA, "")
