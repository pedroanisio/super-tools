from __future__ import annotations

import math
import os
import random
import statistics
import subprocess
import sys

import pytest

from ttsdialogue.pacing import (
    _GAP_DECIMALS,
    BACKCHANNEL_FACTOR,
    BACKCHANNEL_FLOOR,
    BACKCHANNEL_MAX_WORDS,
    CLIP_HI,
    CLIP_LO,
    GAP_QUANTUM,
    QUESTION_FACTOR,
    TOPIC_SHIFT_FACTOR,
    TRAILING_FACTOR,
    gap_between,
    is_backchannel,
    quantize_gap,
)

INF = float("inf")
NAN = float("nan")

GAP = 0.35
SAME = 0.15


def g(
    prev_text: str | None,
    prev_speaker: str | None,
    next_text: str,
    next_speaker: str,
    *,
    jitter: float = 0.0,
    topic_shift: bool = False,
    seed: int | None = None,
    gap: float = GAP,
    same_gap: float = SAME,
) -> float:
    """gap_between with the library defaults and jitter OFF unless asked."""
    return gap_between(
        prev_text,
        prev_speaker,
        next_text,
        next_speaker,
        gap=gap,
        same_gap=same_gap,
        jitter=jitter,
        topic_shift=topic_shift,
        seed=seed,
    )


def gaps_for(turns: list[tuple[str, str]], *, jitter: float = 0.30) -> list[float]:
    """The gap the renderer would place before each turn of a (speaker, text) list."""
    out = []
    for i, (spk, text) in enumerate(turns):
        prev = turns[i - 1] if i else (None, None)
        out.append(
            gap_between(
                prev[1],
                prev[0],
                text,
                spk,
                gap=GAP,
                same_gap=SAME,
                jitter=jitter,
            )
        )
    return out


class TestBase:
    def test_first_item_has_no_gap(self):
        assert g(None, None, "Hello there friend.", "host") == 0.0

    def test_first_item_has_no_gap_even_with_jitter_or_rules(self):
        assert g(None, "host", "Yeah.", "host", jitter=0.9, topic_shift=True) == 0.0

    def test_different_speakers_use_gap(self):
        assert g("Welcome to the show.", "host", "Glad to be here.", "guest") == GAP

    def test_same_speaker_uses_same_gap(self):
        assert g("Welcome to the show.", "host", "Let us begin now.", "host") == SAME

    def test_speaker_compare_is_case_insensitive(self):
        assert g("Welcome to the show.", "Host", "Let us begin now.", "host") == SAME

    def test_absent_prev_speaker_counts_as_a_different_speaker(self):
        assert g("Welcome to the show.", None, "Glad to be here.", "guest") == GAP

    def test_empty_prev_text_is_still_a_previous_turn(self):
        # "" is a real (if textless) neighbour; only None means "nothing before".
        assert g("", "host", "Glad to be here.", "guest") == GAP

    def test_zero_base_gap_stays_zero(self):
        assert g("Really?", "host", "Yeah.", "guest", gap=0.0, same_gap=0.0) == 0.0

    def test_negative_base_gap_never_returns_negative(self):
        assert g("Hi.", "host", "Hello.", "guest", gap=-1.0, same_gap=-1.0) == 0.0


class TestRules:
    def test_question_speeds_up_the_answer(self):
        # 0.35 * 0.55 = 0.1925 -> 0.19 on the 10 ms grid
        assert g("Are you ready?", "host", "I am ready now.", "guest") == 0.19

    def test_question_rule_ignores_trailing_quotes_and_space(self):
        assert g('"Are you ready?" ', "host", "I am ready now.", "guest") == 0.19

    def test_trailing_off_ellipsis_stretches_the_gap(self):
        # 0.35 * 1.5 = 0.525, which is 0.5249999... in binary -> 0.52
        assert g("Well, I suppose...", "host", "You suppose what?", "guest") == 0.52

    def test_unicode_ellipsis_counts_as_trailing_off(self):
        assert g("Well, I suppose…", "host", "You suppose what?", "guest") == 0.52

    def test_trailing_comma_stretches_the_gap(self):
        assert g("And then he said,", "host", "He said what exactly?", "guest") == 0.52

    def test_topic_shift_doubles_the_gap(self):
        assert (
            g(
                "That is the whole story.",
                "host",
                "So, a new subject.",
                "guest",
                topic_shift=True,
            )
            == 0.7
        )

    def test_backchannel_shortens_the_gap(self):
        # 0.35 * 0.4 = 0.14
        assert g("The market moved sharply.", "host", "Right.", "guest") == 0.14

    def test_backchannel_word_limit_is_exclusive_above_two(self):
        assert is_backchannel("Mm-hmm.")
        assert is_backchannel("Yeah, right.")
        assert not is_backchannel("Yeah, that is right.")
        assert BACKCHANNEL_MAX_WORDS == 2

    def test_backchannel_ignores_punctuation_only_tokens(self):
        assert is_backchannel("Oh -- wow!")

    def test_backchannel_handles_unicode_words(self):
        assert is_backchannel("Não sei.")
        assert not is_backchannel("Não sei o que dizer.")

    def test_empty_next_text_is_not_a_backchannel(self):
        assert not is_backchannel("")
        assert not is_backchannel("   ")
        assert g("The market moved sharply.", "host", "", "guest") == GAP

    def test_backchannel_floor_is_absolute(self):
        # tiny base: 0.05 * 0.4 = 0.02, but a gap that short is a click, not a beat
        v = g("Go on then.", "host", "Yeah.", "host", gap=0.05, same_gap=0.05)
        assert v == BACKCHANNEL_FLOOR

    def test_backchannel_floor_holds_under_jitter(self):
        vals = [
            g(
                f"Turn number {i} of the show.",
                "host",
                "Yeah.",
                "host",
                gap=0.05,
                same_gap=0.05,
                jitter=0.6,
            )
            for i in range(200)
        ]
        assert min(vals) >= BACKCHANNEL_FLOOR

    def test_rules_compose_multiplicatively(self):
        # question x topic_shift: 0.35 * 0.55 * 2.0 = 0.385 -> 0.39
        assert (
            g("Are you ready?", "host", "I am ready now.", "guest", topic_shift=True)
            == 0.39
        )

    def test_question_and_backchannel_compose(self):
        # 0.35 * 0.55 * 0.4 = 0.077 -> below the floor
        assert g("Are you ready?", "host", "Yeah.", "guest") == BACKCHANNEL_FLOOR

    def test_rules_apply_to_the_same_speaker_base_too(self):
        # 0.15 * 0.55 = 0.0825 -> 0.08
        assert g("Where was I?", "host", "Ah, I remember now.", "host") == 0.08

    def test_question_beats_the_plain_gap_and_topic_shift_beats_both(self):
        q = g("Are you ready?", "host", "I am ready now.", "guest")
        plain = g("I am ready.", "host", "I am ready now.", "guest")
        shift = g("I am ready.", "host", "I am ready now.", "guest", topic_shift=True)
        assert q < plain < shift

    def test_constants_are_the_documented_ones(self):
        assert (QUESTION_FACTOR, TRAILING_FACTOR) == (0.55, 1.5)
        assert (TOPIC_SHIFT_FACTOR, BACKCHANNEL_FACTOR) == (2.0, 0.4)
        assert (BACKCHANNEL_FLOOR, GAP_QUANTUM) == (0.08, 0.01)
        assert (CLIP_LO, CLIP_HI) == (0.4, 2.5)


class TestQuantization:
    def test_quantize_snaps_to_the_10ms_grid(self):
        assert quantize_gap(0.3567) == 0.36
        assert quantize_gap(0.0) == 0.0

    def test_every_gap_is_a_multiple_of_10ms(self):
        for i in range(300):
            v = g(f"Line {i} of the transcript.", "a", f"Reply {i} to it.", "b", jitter=0.4)
            assert abs(v * 100 - round(v * 100)) < 1e-9, v

    def test_gap_names_a_stable_silence_cache_file(self):
        # audio.make_silence keys its cache on round(seconds * 1000); an off-grid
        # gap would mint a unique silence wav per turn instead of reusing a few.
        vals = [
            g(f"Line {i} here now.", "a", f"Reply {i} there.", "b", jitter=0.35)
            for i in range(400)
        ]
        names = {round(v * 1000) for v in vals}
        assert all(n % 10 == 0 for n in names)
        # bounded by the clip window / grid, not by the number of turns
        bound = round((CLIP_HI - CLIP_LO) * GAP / GAP_QUANTUM) + 1
        assert len(names) <= bound < len(vals)


class TestJitter:
    def test_zero_jitter_is_exactly_the_rule_value(self):
        for seed in (None, 0, 7, 12345):
            assert (
                g(
                    "A plain statement.",
                    "host",
                    "And another one entirely.",
                    "guest",
                    jitter=0.0,
                    seed=seed,
                )
                == GAP
            )

    def test_negative_jitter_is_treated_as_no_jitter(self):
        assert (
            g(
                "A plain statement.",
                "host",
                "And another one entirely.",
                "guest",
                jitter=-0.5,
            )
            == GAP
        )

    def test_jitter_actually_moves_the_gap(self):
        vals = [
            g(
                f"Statement number {i}.",
                "host",
                f"Response number {i}.",
                "guest",
                jitter=0.30,
            )
            for i in range(120)
        ]
        assert len(set(vals)) > 10  # a real distribution, not a constant
        assert statistics.pstdev(vals) > 0.01

    def test_jitter_is_clipped_to_the_rule_base_window(self):
        vals = [
            g(
                f"Statement number {i}.",
                "host",
                f"Response number {i}.",
                "guest",
                jitter=2.5,
            )
            for i in range(400)
        ]
        assert min(vals) >= quantize_gap(CLIP_LO * GAP) - 1e-9
        assert max(vals) <= quantize_gap(CLIP_HI * GAP) + 1e-9

    def test_no_systematic_drift(self):
        # An episode must not get longer just because jitter was switched on.
        vals = [
            g(
                f"Statement number {i} of the episode.",
                "host",
                f"Response number {i} of the episode.",
                "guest",
                jitter=0.30,
            )
            for i in range(2000)
        ]
        assert abs(statistics.fmean(vals) - GAP) < 0.2 * GAP

    def test_clip_window_holds_for_rule_adjusted_bases(self):
        vals = [
            g(
                f"Is this statement number {i}?",
                "host",
                f"It is number {i}.",
                "guest",
                jitter=1.5,
            )
            for i in range(300)
        ]
        base = GAP * QUESTION_FACTOR
        assert min(vals) >= quantize_gap(CLIP_LO * base) - 1e-9
        assert max(vals) <= quantize_gap(CLIP_HI * base) + 1e-9

    def test_gaps_stay_non_negative(self):
        vals = [
            g(
                f"Line {i}.",
                "a",
                f"Line {i} reply here.",
                "b",
                jitter=3.0,
                gap=0.02,
                same_gap=0.02,
            )
            for i in range(200)
        ]
        assert min(vals) >= 0.0


class TestDeterminism:
    def test_same_inputs_same_gap(self):
        args = ("So what happened next?", "host", "It all fell apart.", "guest")
        first = g(*args, jitter=0.30)
        assert all(g(*args, jitter=0.30) == first for _ in range(20))

    def test_seed_none_equals_seed_zero(self):
        args = ("So what happened next?", "host", "It all fell apart.", "guest")
        assert g(*args, jitter=0.30, seed=None) == g(*args, jitter=0.30, seed=0)

    def test_different_seeds_give_different_streams(self):
        vals = {
            g(
                f"Statement {i} here.",
                "host",
                f"Response {i} here.",
                "guest",
                jitter=0.30,
                seed=s,
            )
            for s in (0, 1, 2)
            for i in range(40)
        }
        by_seed = [
            [
                g(
                    f"Statement {i} here.",
                    "host",
                    f"Response {i} here.",
                    "guest",
                    jitter=0.30,
                    seed=s,
                )
                for i in range(40)
            ]
            for s in (0, 1)
        ]
        assert by_seed[0] != by_seed[1]
        assert len(vals) > 10

    def test_gap_depends_on_adjacent_content(self):
        a = g("The first thing he said.", "host", "The second thing.", "guest", jitter=0.30)
        b = g("The first thing he did.", "host", "The second thing.", "guest", jitter=0.30)
        c = g(
            "The first thing he said.", "host", "A different reply.", "guest", jitter=0.30
        )
        assert len({a, b, c}) == 3

    def test_editing_an_unrelated_turn_does_not_reshuffle_this_gap(self):
        turns = [
            ("host", "Welcome to the show today."),
            ("guest", "Happy to be here with you."),
            ("host", "Let us start with the news."),
            ("guest", "The market moved sharply today."),
            ("host", "That is a big move indeed."),
        ]
        before = gaps_for(turns)
        edited = list(turns)
        edited[1] = ("guest", "Delighted to join you today.")
        after = gaps_for(edited)
        assert after[1] != before[1]  # the edited pair moves...
        assert after[2] != before[2]  # ...and so does the pair that follows it
        assert after[3:] == before[3:]  # nothing downstream is reshuffled

    def test_inserting_a_turn_does_not_reshuffle_later_gaps(self):
        turns = [
            ("host", "Welcome to the show today."),
            ("guest", "Happy to be here with you."),
            ("host", "Let us start with the news."),
            ("guest", "The market moved sharply today."),
        ]
        before = gaps_for(turns)
        inserted = [turns[0], ("host", "One more thing first."), *turns[1:]]
        after = gaps_for(inserted)
        # the gaps for the untouched adjacent pairs keep their exact values
        assert after[3:] == before[2:]

    def test_position_in_the_script_is_irrelevant(self):
        pair = g(
            "The market moved sharply today.",
            "guest",
            "That is a big move.",
            "host",
            jitter=0.30,
        )
        turns = [("a", f"Filler line number {i}.") for i in range(10)]
        turns += [
            ("guest", "The market moved sharply today."),
            ("host", "That is a big move."),
        ]
        assert gaps_for(turns)[-1] == pair


class TestUnicode:
    def test_unicode_text_is_hashed_not_crashed(self):
        args = ("Você está pronto?", "anfitrião", "Estou pronto agora, sim.", "convidado")
        assert g(*args) == 0.19  # the question rule fires on non-ASCII text too
        base = GAP * QUESTION_FACTOR
        v = g(*args, jitter=0.30)
        assert quantize_gap(CLIP_LO * base) <= v <= quantize_gap(CLIP_HI * base)

    def test_inverted_question_mark_opening_is_not_a_question_ending(self):
        assert g("¿Estás seguro", "a", "Si, lo estoy ahora.", "b") == GAP

    def test_emoji_and_symbols_do_not_break_word_counting(self):
        assert not is_backchannel("\U0001f600")  # no word characters at all
        assert g("Nice work.", "a", "\U0001f600", "b") == GAP

    def test_single_character_texts(self):
        assert g("?", "a", "!", "b") == pytest.approx(0.19)


class TestTerminalPunctuationTrim:
    """Regression: the rules read the LAST character, so whatever is allowed to
    hide behind it decides whether a rule fires at all."""

    def test_nbsp_after_a_question_mark_still_fires_the_question_rule(self):
        # A no-break space is invisible in an editor but is not " \t\n\r".
        assert g("Are you ready?\u00a0", "host", "I am ready now.", "guest") == 0.19

    def test_exotic_unicode_whitespace_does_not_hide_the_ellipsis(self):
        for ws in ("\u2009", "\u2028", "\u3000", "\x0b", "\x0c"):
            assert g(f"Well, I suppose…{ws}", "h", "You suppose what?", "g") == 0.52, ws

    def test_whitespace_and_closers_interleave(self):
        assert g('"Are you ready?"\u00a0', "host", "I am ready now.", "guest") == 0.19
        assert g("(Are you ready?) ", "host", "I am ready now.", "guest") == 0.19

    def test_a_closer_only_prev_text_has_no_terminal_punctuation(self):
        assert g('"', "host", "I am ready now.", "guest") == GAP

    def test_trailing_trim_does_not_walk_off_a_long_text(self):
        long = "word " * 50_000 + "are you ready?"
        assert g(long, "host", "I am ready now.", "guest") == 0.19


class TestNonFinite:
    """Regression: a NaN/inf gap poisons audio.make_silence, whose cache key is
    ``round(seconds * 1000)`` — that raises ValueError/OverflowError, not a bad
    wav. A bad option value must degrade to "no silence", never kill a render."""

    def test_infinite_base_gap_yields_no_silence(self):
        assert g("Hi there.", "host", "Hello there now.", "guest", gap=INF) == 0.0

    def test_nan_base_gap_yields_no_silence(self):
        assert g("Hi there.", "host", "Hello there now.", "guest", gap=NAN) == 0.0
        v = g("Hi there.", "host", "Hello there now.", "guest", gap=NAN, jitter=0.3)
        assert v == 0.0

    def test_nan_jitter_is_treated_as_no_jitter(self):
        assert (
            g("A plain statement.", "h", "And another one entirely.", "g", jitter=NAN)
            == GAP
        )

    def test_infinite_jitter_never_returns_nan(self):
        # exp(gauss(0, inf) - inf) is inf - inf = NaN for ~half of all content keys.
        for i in range(200):
            v = g(f"Line {i} here.", "h", f"Reply {i} here.", "g", jitter=INF)
            assert math.isfinite(v), i
            assert quantize_gap(CLIP_LO * GAP) <= v <= quantize_gap(CLIP_HI * GAP)

    def test_absurd_but_finite_jitter_does_not_overflow(self):
        for jit in (12.0, 37.7, 500.0, 1e200):
            v = g("Line here now.", "h", "Reply here now.", "g", jitter=jit)
            assert math.isfinite(v) and v >= 0.0, jit

    def test_every_gap_is_a_usable_silence_cache_key(self):
        # the property audio.make_silence actually depends on
        cases = ((0.35, 0.3), (INF, 0.3), (NAN, 0.9), (0.35, INF), (0.0, 0.3))
        for gap_val, jit in cases:
            v = g("Is it ready?", "h", "It is ready now.", "g", gap=gap_val, jitter=jit)
            assert round(v * 1000) >= 0  # raises on NaN/inf


class TestSpeakerIdentity:
    def test_absent_speaker_is_not_the_same_as_an_empty_name(self):
        # "" is a real (if unnamed) speaker; None means "there is no previous turn's
        # speaker at all", which can never be the same person as the next one.
        assert g("Hi there now.", None, "Hello to you.", "") == GAP

    def test_empty_names_on_both_sides_are_the_same_speaker(self):
        assert g("Hi there now.", "", "Hello to you all.", "") == SAME

    def test_speaker_compare_is_unicode_normalization_insensitive(self):
        nfc, nfd = "José", "José"  # identical on screen, different bytes
        assert nfc != nfd
        assert g("Line one here.", nfc, "Line two here.", nfd) == SAME

    def test_speaker_compare_is_width_insensitive(self):
        wide = "\uff28\uff4f\uff53\uff54"  # fullwidth "Host"
        assert g("Line one here.", wide, "Line two follows it.", "host") == SAME

    def test_one_speaker_spelled_two_ways_draws_the_same_jitter(self):
        # _norm_speaker says these are one person, so the seed key must agree:
        # "Host:" on one line and "host:" on another cannot pace differently.
        args = ("So what happened next?", "It all fell apart.")
        a = g(args[0], "Host", args[1], "guest", jitter=0.30)
        b = g(args[0], " host ", args[1], "guest", jitter=0.30)
        assert a == b


class TestSeedKey:
    def test_speaker_names_cannot_alias_each_other_in_the_seed_key(self):
        # A key built as "{prev}>{next}" makes ("x", "y>z") and ("x>y", "z") collide:
        # two different speaker pairs would share one jitter draw.
        a = g("Some line here.", "x", "Reply line here.", "y>z", jitter=0.30)
        b = g("Some line here.", "x>y", "Reply line here.", "z", jitter=0.30)
        assert a != b

    def test_separator_chars_in_a_name_cannot_alias_the_text_fields(self):
        a = g("Some line here.", "x|y", "Reply line here.", "z", jitter=0.30)
        b = g("Some line here.", "x", "Reply line here.", "y|z", jitter=0.30)
        assert a != b

    def test_gap_does_not_disturb_the_global_random_stream(self):
        # render.py seeds the global RNG elsewhere; a module-level random.gauss()
        # here would silently reshuffle everything downstream of the first gap.
        random.seed(1234)
        expected = [random.random() for _ in range(3)]
        random.seed(1234)
        g("So what happened next?", "host", "It all fell apart.", "guest", jitter=0.30)
        assert [random.random() for _ in range(3)] == expected

    def test_gap_is_stable_across_processes_and_hash_seeds(self):
        # Guards against ever seeding from builtin hash(), which is salted per process:
        # a resumed render would then diverge from a fresh one.
        args = ("So what happened next?", "host", "It all fell apart.", "guest")
        code = (
            "from ttsdialogue.pacing import gap_between as f;"
            f"print(f(*{args!r}, gap=0.35, same_gap=0.15, jitter=0.30, seed=7))"
        )
        seen = set()
        for hashseed in ("0", "1", "2"):
            out = subprocess.run(
                [sys.executable, "-c", code],
                env={**os.environ, "PYTHONHASHSEED": hashseed},
                capture_output=True,
                text=True,
                check=True,
            )
            seen.add(out.stdout.strip())
        assert len(seen) == 1
        assert float(seen.pop()) == g(*args, jitter=0.30, seed=7)


class TestGridInvariants:
    def test_quantize_honours_the_exported_quantum(self):
        # the grid must be derived from the constant, not hardcoded next to it
        assert pytest.approx(10.0**-_GAP_DECIMALS) == GAP_QUANTUM

    def test_quantize_lands_on_the_grid_and_moves_less_than_half_a_step(self):
        rng = random.Random(7)
        for _ in range(500):
            raw = rng.uniform(0.0, 3.0)
            q = quantize_gap(raw)
            assert abs(q - raw) <= GAP_QUANTUM / 2 + 1e-9
            assert abs(q / GAP_QUANTUM - round(q / GAP_QUANTUM)) < 1e-6

    def test_jitter_does_not_lengthen_an_episode(self):
        # tighter than "within 20%": the -sigma^2/2 correction has to actually work
        vals = [
            g(
                f"Statement {i} of the episode.",
                "h",
                f"Response {i} of it.",
                "g",
                jitter=0.30,
            )
            for i in range(2000)
        ]
        assert statistics.fmean(vals) == pytest.approx(GAP, rel=0.05)
