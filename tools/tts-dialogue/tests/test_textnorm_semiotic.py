"""Semiotic classes the verbalizer was missing: TELEPHONE, DIGIT, FRACTION, ROMAN,
EXPN (abbreviations) and VERBATIM (symbols), plus the context gate on YEAR.

The taxonomy is Sproat's (Zhang et al., "Neural Models of Text Normalization for
Speech Applications", Computational Linguistics 45:2): PLAIN PUNCT DATE LETTERS
CARDINAL VERBATIM MEASURE ORDINAL DECIMAL MONEY DIGIT TIME FRACTION.

The severity ordering here is theirs too. A number read as a *different number*
is an "unrecoverable error" — the listener cannot reconstruct the message — and
that is what a phone number swallowed by the range rule used to produce:

    "Call 555-1234."  ->  "Call five hundred fifty-five to one thousand
                           two hundred thirty-four."

Every case below is a regression test for a reading that changed the message.
"""

from __future__ import annotations

from typing import ClassVar

import pytest

from ttsdialogue.textnorm import verbalize


class TestTelephone:
    """Digit-by-digit, never arithmetic. The comma is a prosodic group boundary."""

    def test_seven_digit_with_a_cue_word(self):
        assert verbalize("Call 555-1234.") == ("Call five five five, one two three four.")

    def test_cue_may_be_a_few_words_back(self):
        assert verbalize("You can reach me at 555-1234.") == (
            "You can reach me at five five five, one two three four."
        )

    def test_ten_digit_dashed_needs_no_cue(self):
        # Two dashes: a range never has two, so the shape alone is decisive.
        assert verbalize("It is 555-123-4567 today.") == (
            "It is five five five, one two three, four five six seven today."
        )

    def test_parenthesised_area_code(self):
        assert verbalize("phone (555) 123-4567") == (
            "phone five five five, one two three, four five six seven"
        )

    def test_international_prefix(self):
        assert verbalize("+1-800-555-0199") == (
            "plus one, eight zero zero, five five five, zero one nine nine"
        )

    def test_ssn_is_digits(self):
        assert verbalize("SSN 123-45-6789") == (
            "SSN one two three, four five, six seven eight nine"
        )

    def test_a_page_range_is_still_a_range(self):
        # The whole point of the cue gate: "100-2000" must not become a phone.
        assert verbalize("pages 100-2000") == ("pages one hundred to two thousand")

    def test_a_bare_seven_digit_span_without_a_cue_stays_a_range(self):
        # Genuinely ambiguous with no cue word — the range reading is retained.
        assert verbalize("200-3000") == "two hundred to three thousand"


class TestFraction:
    """SSML 1.1 s.73 uses "1/2" as its canonical ambiguity example."""

    @pytest.mark.parametrize(
        ("raw", "want"),
        [
            ("1/2", "one half"),
            ("3/4", "three quarters"),
            ("2/3", "two thirds"),
            ("1/3", "one third"),
            ("5/8", "five eighths"),
            ("3/2", "three halves"),
        ],
    )
    def test_small_denominators_read_as_fractions(self, raw: str, want: str):
        assert verbalize(raw) == want

    def test_in_a_sentence(self):
        assert verbalize("Give me 1/2 of it.") == "Give me one half of it."

    def test_recipe(self):
        assert verbalize("3/4 cup") == "three quarters cup"

    def test_rating_reads_as_out_of(self):
        # coli_a_00349 s.76: "a rating 4.5/5 is read four point five out of five".
        assert verbalize("4.5/5 stars") == "four point five out of five stars"

    def test_large_denominator_reads_as_over(self):
        assert verbalize("355/113") == "three hundred fifty-five over one hundred thirteen"

    def test_us_date_beats_fraction(self):
        assert verbalize("on 7/14/2026") == "on July fourteenth, twenty twenty-six"

    def test_rate_unit_beats_fraction(self):
        assert verbalize("100 km/h") == "one hundred kilometers per hour"

    def test_a_url_path_is_not_a_fraction(self):
        assert verbalize("https://foo.com/1/2") == "foo dot com slash one slash two"


class TestRoman:
    """coli_a_00349 s.484: "misreading the Roman numeral II as the third"."""

    def test_chapter_is_a_cardinal(self):
        assert verbalize("Chapter IV") == "Chapter four"

    def test_world_war_is_a_cardinal(self):
        assert verbalize("World War II") == "World War two"

    def test_regnal_name_is_an_ordinal(self):
        assert verbalize("Henry VIII") == "Henry the eighth"

    def test_title_is_an_ordinal(self):
        assert verbalize("Pope John XXIII") == "Pope John the twenty-third"

    def test_bare_roman_is_left_alone(self):
        # No cue: "MIX" and "I" are English, and guessing would be catastrophic.
        assert verbalize("I did the MIX") == "I did the MIX"

    def test_a_lone_i_is_never_a_numeral(self):
        assert verbalize("Chapter I said") == "Chapter I said"


class TestAbbreviations:
    """NeMo s.66: a whitelist FST, higher priority than the other classes."""

    @pytest.mark.parametrize(
        ("raw", "want"),
        [
            ("Dr. Smith", "Doctor Smith"),
            ("Mr. Smith", "Mister Smith"),
            ("Mrs. Smith", "Missus Smith"),
            ("Prof. Smith", "Professor Smith"),
            ("Mt. Everest", "Mount Everest"),
            ("No. 5", "number five"),
            ("5 vs. 6", "five versus six"),
        ],
    )
    def test_whitelist(self, raw: str, want: str):
        assert verbalize(raw) == want

    def test_saint_versus_street(self):
        # Both readings in one line, and the sentence-final period survives the
        # street one — consuming it would weld this sentence onto the next.
        assert verbalize("St. Peter lived on Main St.") == (
            "Saint Peter lived on Main Street."
        )

    def test_etc_keeps_the_sentence_boundary(self):
        # Consuming the period would weld two sentences together.
        assert verbalize("apples, etc. The next point.") == (
            "apples, et cetera. The next point."
        )

    def test_approx(self):
        assert verbalize("approx. 5 ft") == "approximately five feet"


class TestMeasureGaps:
    def test_feet_and_inches(self):
        assert verbalize("5 ft 2 in") == "five feet two inches"

    def test_fahrenheit(self):
        assert verbalize("It's 72°F outside.") == (
            "It's seventy-two degrees Fahrenheit outside."
        )

    def test_celsius(self):
        assert verbalize("21°C") == "twenty-one degrees Celsius"

    def test_bare_degrees(self):
        assert verbalize("a 90° turn") == "a ninety degrees turn"

    def test_in_is_not_a_unit_on_its_own(self):
        # "in" is far too common a word: "born in 1990 in Berlin" must survive.
        assert verbalize("born in 1990 in Berlin") == ("born in nineteen ninety in Berlin")


class TestVerbatimSymbols:
    @pytest.mark.parametrize(
        ("raw", "want"),
        [
            ("5 × 3 = 15", "five times three equals fifteen"),
            ("A & B", "A and B"),
            ("Item #3", "Item number three"),
            ("ratio 3:1", "ratio three to one"),
        ],
    )
    def test_symbols(self, raw: str, want: str):
        assert verbalize(raw) == want

    def test_a_real_time_is_still_a_time(self):
        assert verbalize("at 3:15") == "at three fifteen"


class TestYearContextGate:
    """coli_a_00349 s.88: the verbalization of a token depends on what it represents."""

    def test_plural_noun_forces_a_cardinal(self):
        assert verbalize("There were 1985 people.") == (
            "There were one thousand nine hundred eighty-five people."
        )

    def test_identifier_cue_forces_a_cardinal(self):
        assert verbalize("PIN 1234") == "PIN one thousand two hundred thirty-four"
        assert verbalize("Room 1500") == "Room one thousand five hundred"

    def test_year_cue_still_wins(self):
        assert verbalize("in 1985 people said") == "in nineteen eighty-five people said"
        assert verbalize("since 1985") == "since nineteen eighty-five"

    def test_bare_run_still_defaults_to_a_year(self):
        # Unchanged: the documented default with no context either way.
        assert verbalize("1234") == "twelve thirty-four"


class TestNumberBugs:
    def test_space_separated_thousands(self):
        assert verbalize("1 000 000") == "one million"

    def test_leading_dot_decimal(self):
        assert verbalize(".5") == "zero point five"

    def test_scientific_notation(self):
        assert verbalize("1e6") == "one times ten to the sixth"


class TestIdempotenceOfTheNewClasses:
    """The single-pass invariant must survive every new branch."""

    CORPUS: ClassVar[list[str]] = [
        "Call 555-1234.",
        "phone (555) 123-4567",
        "SSN 123-45-6789",
        "Give me 1/2 of it.",
        "4.5/5 stars",
        "on 7/14/2026",
        "100 km/h",
        "Chapter IV",
        "Henry VIII",
        "Dr. Smith",
        "St. Peter lived on Main St.",
        "apples, etc. The next point.",
        "5 ft 2 in",
        "It's 72°F outside.",
        "5 × 3 = 15",
        "Item #3",
        "There were 1985 people.",
        ".5",
    ]

    @pytest.mark.parametrize("raw", CORPUS)
    def test_verbalize_is_idempotent(self, raw: str):
        once = verbalize(raw)
        assert verbalize(once) == once

    @pytest.mark.parametrize("raw", CORPUS)
    def test_no_ascii_digit_survives(self, raw: str):
        assert not any(ch.isdigit() for ch in verbalize(raw))
