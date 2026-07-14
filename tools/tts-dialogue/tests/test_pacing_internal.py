"""Within-turn prosodic breaks.

`pacing.py` modelled the silence BETWEEN turns and nothing inside them, so a long
turn came out as one unbroken run of speech. Three findings drive what is added
here, and the third is the one that makes it sound like a person.

1. Breaks land at grammatical boundaries above the word, and essentially never
   between two words inside a phrase:

       "There is a strong tendency for tone-unit boundaries to occur at
        boundaries between grammatical units of higher order than words... It is
        very unusual to find a tone-unit boundary at a place where the only
        grammatical boundary is a boundary between words."
                                          [English Phonetics and Phonology s.1837]

       "It would, for example, sound distinctly odd to have a tone-unit boundary
        between an article and a following noun, or between auxiliary and main
        verbs if they are adjacent..."                                   [s.1838]

2. Boundary strength is graded and monotone, and pause length tracks it. SSML 1.1
   gives the ladder: "none", "x-weak", "weak", "medium", "strong", "x-strong",
   "monotonically non-decreasing (conceptually increasing) break strength" [s.508],
   and "the stronger boundaries are typically accompanied by pauses" [s.509].

3. A boundary is only SOMETIMES realised as silence:

       "It might be thought that intonation group boundaries necessarily coincide
        with pauses... However, it is equally likely that the sentence would be
        produced with no pauses at all, but it would still have four intonation
        groups."                       [Introducing Phonetics and Phonology s.1144-45]

   So the realisation is a coin flip weighted by strength. Without that, inserted
   breaks are metronomic — the exact artifact the module's docstring exists to
   fight.
"""

from __future__ import annotations

from ttsdialogue.pacing import (
    BREAK_STRENGTHS,
    SILENCE_PROBABILITY,
    Break,
    internal_breaks,
)


class TestStrengthLadder:
    def test_the_ssml_ladder_is_monotone_non_decreasing(self):
        # SSML s.508. The invariant, not the values, is what the spec guarantees.
        order = ["none", "x-weak", "weak", "medium", "strong", "x-strong"]
        assert list(BREAK_STRENGTHS) == order
        values = [BREAK_STRENGTHS[k] for k in order]
        assert values == sorted(values)

    def test_none_is_no_pause_at_all(self):
        assert BREAK_STRENGTHS["none"] == 0.0

    def test_silence_probability_rises_with_strength(self):
        # s.509: "the stronger boundaries are typically accompanied by pauses" —
        # typically, not always. Probability, and it climbs.
        probs = [SILENCE_PROBABILITY[k] for k in BREAK_STRENGTHS if k != "none"]
        assert probs == sorted(probs)
        assert all(0.0 <= p <= 1.0 for p in probs)


class TestWhereBreaksFall:
    def test_a_comma_is_a_break(self):
        breaks = internal_breaks("I went home, and then I slept.", jitter=0.0)
        assert any(b.strength in ("weak", "medium") for b in breaks)

    def test_a_semicolon_is_stronger_than_a_comma(self):
        comma = internal_breaks("a, b", jitter=0.0)
        semi = internal_breaks("a; b", jitter=0.0)
        assert BREAK_STRENGTHS[semi[0].strength] > BREAK_STRENGTHS[comma[0].strength]

    def test_a_dash_is_a_break(self):
        assert internal_breaks("So — what changed?", jitter=0.0)

    def test_a_conjunction_can_open_a_clause(self):
        breaks = internal_breaks("I ran because I was late", jitter=0.0)
        assert breaks, "a subordinating conjunction should open a clause boundary"

    def test_no_break_inside_a_phrase(self):
        # s.1837: not between two words whose only boundary is a word boundary.
        assert internal_breaks("the quick brown fox", jitter=0.0) == []

    def test_never_after_a_determiner(self):
        # s.1838: "distinctly odd... between an article and a following noun".
        # "a" here is a determiner, not a conjunction site.
        for text in ("I saw the big dog", "she has a red car", "this old house"):
            assert internal_breaks(text, jitter=0.0) == [], text

    def test_never_between_auxiliary_and_main_verb(self):
        # s.1838: "...or between auxiliary and main verbs if they are adjacent".
        assert internal_breaks("I have finished and I will go", jitter=0.0) == [
            b
            for b in internal_breaks("I have finished and I will go", jitter=0.0)
            if b.offset != len("I have")
        ]

    def test_offsets_are_inside_the_text(self):
        text = "First, second; third — fourth."
        for b in internal_breaks(text, jitter=0.0):
            assert 0 < b.offset < len(text)

    def test_offsets_are_sorted_and_unique(self):
        text = "One, two, three; four — five, six."
        offsets = [b.offset for b in internal_breaks(text, jitter=0.0)]
        assert offsets == sorted(offsets)
        assert len(offsets) == len(set(offsets))

    def test_empty_and_trivial_text(self):
        assert internal_breaks("", jitter=0.0) == []
        assert internal_breaks("Hi.", jitter=0.0) == []


class TestStochasticRealisation:
    """s.1145: a boundary is equally likely to be produced with NO pause."""

    def test_some_boundaries_are_silent_and_some_are_not(self):
        # A weak boundary, drawn many times over different content, must
        # sometimes yield a pause and sometimes none. If it always pauses, the
        # result is metronomic; if it never does, the feature is dead.
        text = "Well, {}, and so it went."
        realised = [
            bool(
                [
                    b
                    for b in internal_breaks(text.format(f"item {i}"), seed=i)
                    if b.seconds > 0
                ]
            )
            for i in range(60)
        ]
        assert any(realised), "no boundary was ever realised as silence"
        assert not all(realised), "every boundary was realised — that is metronomic"

    def test_zero_jitter_is_deterministic_and_always_realises(self):
        # The escape hatch: jitter=0 means "give me the bare rule value", which is
        # what every structural test above depends on.
        a = internal_breaks("One, two, three.", jitter=0.0)
        b = internal_breaks("One, two, three.", jitter=0.0)
        assert a == b
        assert all(x.seconds > 0 for x in a)

    def test_same_content_same_seed_gives_the_same_breaks(self):
        # Order-independence, like gap_between: editing turn 3 must not reshuffle
        # the internal breaks of turn 17.
        text = "So, here is the thing; it works — mostly."
        assert internal_breaks(text, seed=7) == internal_breaks(text, seed=7)

    def test_different_seeds_can_differ(self):
        text = "So, here is the thing; it works — mostly."
        runs = {tuple(internal_breaks(text, seed=s)) for s in range(30)}
        assert len(runs) > 1


class TestDurations:
    def test_a_stronger_break_is_a_longer_pause(self):
        weak = internal_breaks("a, b", jitter=0.0)[0]
        strong = internal_breaks("a; b", jitter=0.0)[0]
        assert strong.seconds > weak.seconds

    def test_durations_are_quantized_to_the_silence_cache_grid(self):
        # Same constraint as gap_between: audio.make_silence names its cache file
        # from round(seconds * 1000), so an un-quantized value defeats the cache.
        for b in internal_breaks("One, two; three — four.", jitter=0.0):
            assert b.seconds == round(b.seconds, 2)

    def test_scale_zero_yields_no_silence(self):
        for b in internal_breaks("One, two; three.", jitter=0.0, scale=0.0):
            assert b.seconds == 0.0

    def test_a_nonsense_scale_never_raises(self):
        # Same contract as gap_between: surviving a bad option is this module's
        # job, validating it is options.py's.
        for bad in (float("nan"), float("inf"), -1.0):
            for b in internal_breaks("One, two.", jitter=0.0, scale=bad):
                assert b.seconds >= 0.0


class TestBreakType:
    def test_break_is_hashable_and_ordered_by_offset(self):
        b1 = Break(offset=3, strength="weak", seconds=0.1)
        b2 = Break(offset=9, strength="strong", seconds=0.3)
        assert sorted([b2, b1]) == [b1, b2]
        assert len({b1, b2}) == 2


class TestRenderWiring:
    """internal_breaks is only worth having if the renderer calls it."""

    def _segments(self, text: str, **kw):
        from unittest.mock import Mock

        from ttsdialogue.options import RenderOptions
        from ttsdialogue.render import _RenderJob

        opts = RenderOptions(**kw)
        opts.validate()
        job = Mock(spec=_RenderJob)
        job.opts = opts
        return _RenderJob._segments(job, text)

    def test_off_by_default_is_the_old_behaviour(self):
        # One fragment, no pause: byte-identical to the pre-change render path.
        text = "I went home, and then I slept."
        assert self._segments(text) == [(text, 0.0)]

    def test_on_splits_at_prosodic_boundaries(self):
        segs = self._segments(
            "Well, I went home, and then I slept.",
            internal_pauses=True,
            pacing="fixed",  # jitter=0 -> every boundary realised, deterministic
        )
        assert len(segs) > 1
        # Every fragment is non-empty and the text is preserved in order.
        assert all(frag.strip() for frag, _ in segs)
        assert "".join(f for f, _ in segs).replace(" ", "") == (
            "Well,Iwenthome,andthenIslept."
        )

    def test_the_last_fragment_never_trails_a_pause(self):
        # A trailing pause inside a turn would double up with the inter-turn gap.
        segs = self._segments("One, two, three.", internal_pauses=True, pacing="fixed")
        assert segs[-1][1] == 0.0

    def test_scale_zero_collapses_back_to_one_fragment(self):
        text = "One, two, three."
        segs = self._segments(
            text, internal_pauses=True, pacing="fixed", internal_pause_scale=0.0
        )
        assert segs == [(text, 0.0)]

    def test_text_with_no_boundaries_is_one_fragment(self):
        text = "the quick brown fox"
        segs = self._segments(text, internal_pauses=True, pacing="fixed")
        assert segs == [(text, 0.0)]

    def test_a_negative_scale_is_rejected_by_options(self):
        import pytest as _pytest

        from ttsdialogue.errors import OptionsError
        from ttsdialogue.options import RenderOptions

        with _pytest.raises(OptionsError, match="internal_pause_scale"):
            RenderOptions(internal_pause_scale=-1.0).validate()
