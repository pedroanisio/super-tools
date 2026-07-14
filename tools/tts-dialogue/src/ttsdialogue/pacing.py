"""Conversational gap timing: how long to hold the silence between two turns.

A fixed inter-turn silence is the single most audible "this was rendered" tell.
Real turn-taking does not work that way: floor-transfer offsets cluster around
~200 ms with a heavy right tail, answers to questions land early (the responder
projects the end of the question and starts before it finishes), a trailed-off
line invites a longer wait, and a topic change gets a real beat. Pause durations
in running speech are approximately log-normal, so that is the distribution the
jitter draws from.

The model is deliberately shallow: a base gap, a small table of multiplicative
context rules, a log-normal jitter, then a clip and a quantize step.

    gap = clip( base * RULES * exp(N(0, jitter) - jitter^2/2) )   → 10 ms grid

Rules compose multiplicatively in this order (order is cosmetic — multiplication
commutes — but the backchannel floor is applied last, after every factor):

    question → trailing-off → topic shift → backchannel → floor

This module is pure and order-independent: it sees only the two adjacent turns,
never their position in the script (see ``gap_between``'s seeding).
"""

from __future__ import annotations

import hashlib
import math
import random
import re
import unicodedata
from dataclasses import dataclass

# Rule multipliers on the base gap. Exported so the integrator and the tests can
# reference them instead of re-deriving magic numbers.
QUESTION_FACTOR = 0.55  # answers come fast — the responder projects the ending
TRAILING_FACTOR = 1.5  # "..." / "," — an incomplete turn holds the floor
TOPIC_SHIFT_FACTOR = 2.0  # a blank-line break in the script: give it a beat
BACKCHANNEL_FACTOR = 0.4  # "Right." / "Mm-hmm." — these overlap in real speech

BACKCHANNEL_MAX_WORDS = 2  # at most this many words to count as a backchannel
BACKCHANNEL_FLOOR = 0.08  # seconds; below this a gap reads as a click, not a beat

# The jittered gap is clipped to this window around the post-rule base, so a
# freak draw from the log-normal tail cannot open a two-second hole.
CLIP_LO = 0.4
CLIP_HI = 2.5

# 10 ms grid. Load-bearing: audio.make_silence names its cache file
# ``silence_{round(seconds * 1000)}ms.wav``, so un-quantized gaps would mint a
# unique silence wav per turn and defeat the cache — and a NaN/inf gap would make
# that round() raise instead of writing a wav (see the guard in ``gap_between``).
GAP_QUANTUM = 0.01
# Derived, so the grid cannot silently drift away from the exported constant.
# round(x, N) rather than round(x / Q) * Q: the latter reintroduces float noise
# (0.35000000000000003), which defeats the very cache the quantum exists for.
_GAP_DECIMALS = round(-math.log10(GAP_QUANTUM))

# Terminal punctuation is read after stripping trailing whitespace and closing
# quotes/brackets, so a quoted question ('"Are you ready?" ') still counts as one.
_CLOSERS = "\"'”’\u203a»)]}"
_TRAILING_OFF = ("...", "…", ",")

# Clamping the log-normal exponent instead of the gap keeps math.exp() away from
# its overflow range; it is equivalent because exp is monotone and base > 0.
_LOG_CLIP_LO = math.log(CLIP_LO)
_LOG_CLIP_HI = math.log(CLIP_HI)


def quantize_gap(seconds: float) -> float:
    """Snap a gap to the silence-cache grid (see ``GAP_QUANTUM``)."""
    return round(seconds, _GAP_DECIMALS)


def is_backchannel(text: str) -> bool:
    """A short acknowledgement ("Right.", "Mm-hmm.", "Yeah, sure.").

    Word count only — tokens without any alphanumeric character (bare punctuation,
    emoji) do not count, so a text with no words at all is not a backchannel.
    """
    words = sum(1 for tok in text.split() if any(ch.isalnum() for ch in tok))
    return 0 < words <= BACKCHANNEL_MAX_WORDS


def _terminal(text: str) -> str:
    """The text with trailing whitespace and closing quotes/brackets removed.

    Whitespace is tested with ``str.isspace()`` rather than a literal " \\t\\n\\r"
    set: a no-break space (or any of the dozen other unicode spaces) is invisible
    in an editor but would otherwise hide the "?" and silently kill the rule.
    """
    end = len(text)
    while end and (text[end - 1].isspace() or text[end - 1] in _CLOSERS):
        end -= 1
    return text[:end]


def _sha1(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def _norm_speaker(name: str) -> str:
    """Fold away the differences a script author cannot see.

    NFKC before casefold, so a name whose accent is composed (NFC) and the same
    name with a combining accent (NFD) — byte-different, pixel-identical — are one
    speaker, as are "Host"/"host" and any fullwidth form pasted from elsewhere.
    Two spellings of one name must not silently switch the base gap.
    """
    return unicodedata.normalize("NFKC", name).strip().casefold()


def _gap_rng(
    prev_text: str,
    prev_speaker: str | None,
    next_text: str,
    next_speaker: str,
    seed: int | None,
) -> random.Random:
    """RNG seeded from the CONTENT of the two adjacent turns, never their index.

    Editing turn 3 must not reshuffle gap 17: the cache/resume design is
    order-independent (``render.py:_part_seed`` plays the same trick), and a
    stream-position seed would make a resumed run diverge from a fresh one.

    Speakers enter the key NORMALIZED, so the two spellings ``_norm_speaker``
    calls one person also draw one jitter value. Every field is then hashed to a
    fixed width before being joined, so no field can reach across a separator: a
    speaker named "x>y" must not draw the same jitter as the pair ("x", "y>...")
    merely because a flat "{prev}>{next}" key spells the two the same.
    """
    key = "|".join(
        (
            "gap",
            _sha1("\x00none" if prev_speaker is None else _norm_speaker(prev_speaker)),
            _sha1(_norm_speaker(next_speaker)),
            _sha1(prev_text),
            _sha1(next_text),
        )
    )
    return random.Random(((seed or 0) ^ int(_sha1(key)[:8], 16)) & 0x7FFFFFFF)


def gap_between(
    prev_text: str | None,
    prev_speaker: str | None,
    next_text: str,
    next_speaker: str,
    *,
    gap: float,
    same_gap: float,
    jitter: float = 0.30,
    topic_shift: bool = False,
    seed: int | None = None,
) -> float:
    """Seconds of silence to place between two turns.

    ``prev_text is None`` means the next turn is the first item — no gap. Set
    ``jitter=0.0`` for the bare rule value (deterministic, no draw).

    Never raises: a nonsensical option value (zero, negative, NaN, inf) degrades
    to "no silence" or "no jitter" rather than killing a render mid-episode.
    Validating options is options.py's job; surviving them is this function's.
    """
    if prev_text is None:
        return 0.0

    # None is not a name: an absent previous speaker can never be the same person
    # as the next one, not even when the next one is unnamed ("").
    prev_norm = None if prev_speaker is None else _norm_speaker(prev_speaker)
    same = prev_norm is not None and prev_norm == _norm_speaker(next_speaker)

    base = same_gap if same else gap
    if not math.isfinite(base) or base <= 0.0:
        # Zero/negative: the caller asked for no silence, and no rule may invent
        # any. NaN/inf: unrenderable — make_silence keys its cache on
        # round(seconds * 1000), which raises ValueError/OverflowError on both.
        return 0.0

    tail = _terminal(prev_text)
    if tail.endswith("?"):
        base *= QUESTION_FACTOR
    elif tail.endswith(_TRAILING_OFF):
        base *= TRAILING_FACTOR
    if topic_shift:
        base *= TOPIC_SHIFT_FACTOR

    back = is_backchannel(next_text)
    if back:
        base = max(base * BACKCHANNEL_FACTOR, BACKCHANNEL_FLOOR)

    g = base
    if jitter > 0.0 and math.isfinite(jitter):
        # Log-normal, mean-preserving: the -sigma^2/2 term keeps E[g] == base, so
        # switching jitter on does not systematically lengthen an episode.
        # An infinite sigma is excluded above because it makes the exponent
        # inf - inf = NaN, which then survives every min/max below.
        rng = _gap_rng(prev_text, prev_speaker, next_text, next_speaker, seed)
        z = rng.gauss(0.0, jitter) - jitter * jitter / 2.0
        z = min(max(z, _LOG_CLIP_LO), _LOG_CLIP_HI)
        g = min(max(base * math.exp(z), CLIP_LO * base), CLIP_HI * base)

    if back:
        g = max(g, BACKCHANNEL_FLOOR)  # absolute — the clip window may sit under it
    return quantize_gap(max(g, 0.0))


# ─────────────────────────────────────────────────────────────────────────────
# Within-turn breaks
# ─────────────────────────────────────────────────────────────────────────────
#
# Everything above is the silence BETWEEN two turns. A turn's INSIDE was one
# unbroken run of speech, which is the second-most audible "rendered" tell after
# a metronomic inter-turn gap: real speakers break their own sentences up.
#
# Three constraints shape this, and the third is the one that matters:
#
# 1. WHERE. Breaks fall at grammatical boundaries above the word, and essentially
#    never inside a phrase — "it is very unusual to find a tone-unit boundary at
#    a place where the only grammatical boundary is a boundary between words",
#    and it "would sound distinctly odd" between an article and its noun, or
#    between an auxiliary and an adjacent main verb. Hence: punctuation and
#    clause-opening conjunctions only, with a blocklist that refuses to break
#    after a determiner or an auxiliary.
#
# 2. HOW LONG. Boundary strength is graded and monotone, and pause length tracks
#    it. SSML 1.1 gives the ladder — none < x-weak < weak < medium < strong <
#    x-strong, "monotonically non-decreasing... break strength" — and notes that
#    "the stronger boundaries are typically accompanied by pauses". One table,
#    asserted monotone, instead of a scatter of magic numbers.
#
# 3. WHETHER. A prosodic boundary is only SOMETIMES realised as silence: a
#    sentence "is equally likely [to] be produced with no pauses at all, but it
#    would still have four intonation groups". So realisation is a weighted coin
#    flip, not a certainty. Skipping this step is what makes inserted pauses
#    sound like a machine reading punctuation aloud — which is the exact artifact
#    the rest of this module exists to avoid.
#
# Like gap_between, this is pure and order-independent: the draw is seeded from
# the turn's own text, so editing turn 3 cannot reshuffle the breaks in turn 17.

#: The SSML ladder, in order, mapped to seconds. Monotone non-decreasing — the
#: one property the spec actually guarantees, and the one the tests pin.
BREAK_STRENGTHS: dict[str, float] = {
    "none": 0.00,
    "x-weak": 0.05,
    "weak": 0.12,
    "medium": 0.22,
    "strong": 0.35,
    "x-strong": 0.50,
}

#: P(this boundary is audible as silence). "Typically accompanied by pauses" is
#: not "always": a weak boundary usually passes without one, a strong one usually
#: does not. Rises with strength, same as the durations.
SILENCE_PROBABILITY: dict[str, float] = {
    "none": 0.00,
    "x-weak": 0.15,
    "weak": 0.35,
    "medium": 0.60,
    "strong": 0.85,
    "x-strong": 0.95,
}

# Punctuation → boundary strength. The em/en dash and the colon mark a bigger
# rhetorical step than a comma, and the semicolon is a sentence in all but name.
_PUNCT_STRENGTH: dict[str, str] = {
    ",": "weak",
    ":": "medium",
    ";": "medium",
    "—": "medium",
    "–": "medium",
    ")": "weak",
}

# Conjunctions that OPEN a clause. A break goes before the word, not after it.
_CLAUSE_OPENERS = frozenset({
    "and", "but", "or", "so", "because", "which", "who", "whom", "whose", "that",
    "if", "when", "while", "although", "though", "since", "unless", "whereas",
    "whether", "after", "before", "until", "once", "whenever", "wherever",
})  # fmt: skip

# Never break AFTER one of these: "the | dog" and "have | finished" are exactly
# the boundaries the phonology says would sound distinctly odd. This gate applies
# only to conjunctions — an author's comma is not ours to overrule.
_NO_BREAK_AFTER = frozenset({
    "a", "an", "the", "this", "that", "these", "those",
    "my", "your", "his", "her", "its", "our", "their",
    "is", "are", "was", "were", "am", "be", "been", "being",
    "have", "has", "had", "do", "does", "did",
    "will", "would", "can", "could", "shall", "should", "may", "might", "must",
    "of", "to", "in", "on", "at", "by", "for", "with", "from", "as",
})  # fmt: skip

#: Two candidates this close together are one boundary, not two ("home, and").
_MIN_BREAK_SEPARATION = 3


@dataclass(frozen=True, order=True, slots=True)
class Break:
    """A prosodic boundary inside a turn.

    ``offset`` is a character index into the turn's text: the silence goes there,
    i.e. ``text[:offset]`` is spoken, then ``seconds`` of nothing, then the rest.
    ``seconds == 0.0`` is a real, meaningful value — the boundary exists and was
    simply not realised as a pause this time (see SILENCE_PROBABILITY).
    """

    offset: int
    strength: str
    seconds: float


_WORD_BEFORE = re.compile(r"([^\W\d_]+)\W*$")


def _breaks_rng(text: str, offset: int, seed: int | None) -> random.Random:
    """Seeded from the turn's CONTENT and the offset, never the turn's index."""
    key = f"break|{offset}|{_sha1(text)}"
    return random.Random(((seed or 0) ^ int(_sha1(key)[:8], 16)) & 0x7FFFFFFF)


def _blocked(text: str, offset: int) -> bool:
    """True if breaking at ``offset`` would split a phrase that must not be split."""
    m = _WORD_BEFORE.search(text[:offset])
    if m is None:
        return False
    return m.group(1).casefold() in _NO_BREAK_AFTER


def _candidates(text: str) -> list[tuple[int, str]]:
    """(offset, strength) for every boundary the grammar admits, in order.

    Punctuation is the author stating where the boundary is, so it is taken at
    face value. A conjunction is US INFERRING one, so it goes through the
    phrase-integrity blocklist — that is where "have | finished" and "the | dog"
    get refused. Running an author's comma through the same filter would be us
    overruling them about their own sentence.
    """
    found: list[tuple[int, str]] = []

    for i, ch in enumerate(text):
        strength = _PUNCT_STRENGTH.get(ch)
        # A break goes AFTER the punctuation mark, and only if something follows.
        if strength and i + 1 < len(text):
            found.append((i + 1, strength))

    for m in re.finditer(r"(?<=\s)([^\W\d_]+)", text):
        if m.group(1).casefold() not in _CLAUSE_OPENERS:
            continue
        if _blocked(text, m.start()):
            continue
        found.append((m.start(), "weak"))

    out: list[tuple[int, str]] = []
    for offset, strength in sorted(found):
        if offset <= 0 or offset >= len(text):
            continue
        # A conjunction right after a comma is the SAME boundary the comma already
        # marks ("home, and then") — one break, not two.
        if out and offset - out[-1][0] < _MIN_BREAK_SEPARATION:
            if BREAK_STRENGTHS[strength] > BREAK_STRENGTHS[out[-1][1]]:
                out[-1] = (out[-1][0], strength)
            continue
        out.append((offset, strength))
    return out


def internal_breaks(
    text: str,
    *,
    scale: float = 1.0,
    jitter: float = 0.30,
    seed: int | None = None,
) -> list[Break]:
    """Prosodic boundaries inside one turn, with the silence each one gets.

    ``jitter=0.0`` returns the bare rule values: every boundary realised, no draw,
    fully deterministic. Anything above zero turns realisation into a weighted coin
    flip and jitters the surviving durations log-normally, exactly as
    :func:`gap_between` does — a boundary that loses its flip is still returned,
    with ``seconds == 0.0``, because it is still a boundary.

    Never raises. A nonsensical ``scale`` (zero, negative, NaN, inf) degrades to
    "no silence" rather than killing a render; validating options is options.py's
    job, surviving them is this function's.
    """
    if not text:
        return []
    usable_scale = scale if math.isfinite(scale) and scale > 0.0 else 0.0

    out: list[Break] = []
    for offset, strength in _candidates(text):
        base = BREAK_STRENGTHS[strength] * usable_scale
        seconds = base
        if jitter > 0.0 and math.isfinite(jitter) and base > 0.0:
            rng = _breaks_rng(text, offset, seed)
            if rng.random() >= SILENCE_PROBABILITY[strength]:
                seconds = 0.0  # a real boundary, simply not audible this time
            else:
                z = rng.gauss(0.0, jitter) - jitter * jitter / 2.0
                z = min(max(z, _LOG_CLIP_LO), _LOG_CLIP_HI)
                seconds = min(max(base * math.exp(z), CLIP_LO * base), CLIP_HI * base)
        out.append(Break(offset, strength, quantize_gap(max(seconds, 0.0))))
    return out
