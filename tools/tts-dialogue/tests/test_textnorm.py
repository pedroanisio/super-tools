from __future__ import annotations

import gc
import random
import re
import sys
import time
from pathlib import Path
from typing import ClassVar

import pytest

from ttsdialogue import textnorm
from ttsdialogue.textnorm import verbalize

# A corpus that exercises every rule at once — used for the two global
# invariants (no digits survive; the rewrite is a fixed point).
CORPUS = [
    "Meet me at 3:30pm on the 21st.",
    "It cost $1,234.56, about 15% more than in 2019.",
    "Go to https://example.com/docs/v2 or email a.b@foo.co.",
    "The 2020-2024 period saw 3.14x growth over 10-20% baselines.",
    "She ran 15km in 90 minutes and burned 1,200 kcal.",
    "Plain prose with no numerics at all.",
    "2026-07-14 was a Tuesday.",
    "The 1990s were 100% better, 1st of all.",
    "12:00 sharp, €10 each, 2-3 items, 1.5 GB.",
    "It hit -5 today; v2 costs $0.99 and runs at 2x2.",
    "Call 1-800-555-0199 or read RFC 2616.",
    "",
    "0",
    "1,000,000,000,000",
]


class TestPurity:
    def test_imports_no_sibling_modules(self):
        """The verbalizer must stay importable standalone (no import cycle)."""
        src = Path(textnorm.__file__).read_text(encoding="utf-8")
        assert "from ." not in src
        assert "import ttsdialogue" not in src


class TestProseUntouched:
    def test_no_numerics_is_byte_identical(self):
        for s in (
            "Plain prose with no numerics at all.",
            "Hello, world! How are you?",
            "A hyphen-joined word, an ellipsis... and a (parenthetical).",
            "Über café naïve — ¿qué tal, señor?",
            "He said 'no' and she said \"maybe\".",
        ):
            assert verbalize(s) == s

    def test_empty_string(self):
        assert verbalize("") == ""

    def test_none_does_not_crash(self):
        assert verbalize(None) is None  # type: ignore[arg-type]

    def test_whitespace_preserved(self):
        assert verbalize("  spaced  out  ") == "  spaced  out  "

    def test_single_char(self):
        assert verbalize("a") == "a"
        assert verbalize("7") == "seven"

    def test_prose_words_that_look_like_units_are_safe(self):
        assert verbalize("5 miles to go") == "five miles to go"
        assert verbalize("in 90 minutes") == "in ninety minutes"

    def test_hyphenated_words_untouched(self):
        assert verbalize("a state-of-the-art model") == "a state-of-the-art model"


class TestUrlsAndEmails:
    def test_url_scheme_stripped(self):
        assert verbalize("https://foo.com/bar") == "foo dot com slash bar"

    def test_www_stripped(self):
        assert verbalize("www.foo.com") == "foo dot com"

    def test_bare_domain(self):
        assert verbalize("Visit foo.com today.") == "Visit foo dot com today."

    def test_email(self):
        assert verbalize("a@b.com") == "a at b dot com"

    def test_email_with_dotted_local_part(self):
        assert verbalize("john.doe@mail.org") == "john dot doe at mail dot org"

    def test_trailing_sentence_punctuation_kept(self):
        assert verbalize("See https://foo.com/bar.") == "See foo dot com slash bar."

    def test_digits_in_url_are_spelled_out(self):
        out = verbalize("https://web3.foo.com/v2")
        assert out == "web three dot foo dot com slash v two"

    def test_path_separators_spoken(self):
        out = verbalize("https://foo.com/a-b?x=1&y=2")
        assert "slash" in out and "dash" in out and "question mark" in out
        assert "equals" in out and "and" in out
        assert not re.search(r"\d", out)

    def test_trailing_slash_dropped(self):
        assert verbalize("https://foo.com/") == "foo dot com"

    def test_decimal_is_not_a_url(self):
        assert verbalize("3.14") == "three point one four"

    def test_filename_is_not_a_url(self):
        assert verbalize("index.html") == "index.html"


class TestTimes:
    @pytest.mark.parametrize(
        ("raw", "want"),
        [
            ("3:30", "three thirty"),
            ("3:30pm", "three thirty p m"),
            ("3:30 PM", "three thirty p m"),
            ("9:15 a.m.", "nine fifteen a m"),
            ("10:05", "ten oh five"),
            ("12:00", "twelve o'clock"),
            ("12:00pm", "twelve o'clock p m"),
            ("14:45", "fourteen forty-five"),
            ("0:30", "twelve thirty"),
        ],
    )
    def test_times(self, raw: str, want: str):
        assert verbalize(raw) == want

    def test_time_in_a_sentence(self):
        assert verbalize("Let's meet at 3:30.") == "Let's meet at three thirty."


class TestYears:
    @pytest.mark.parametrize(
        ("raw", "want"),
        [
            ("2026", "twenty twenty-six"),
            ("1905", "nineteen oh five"),
            ("2000", "two thousand"),
            ("2007", "two thousand seven"),
            ("2010", "twenty ten"),
            ("1900", "nineteen hundred"),
            ("1100", "eleven hundred"),
            ("1999", "nineteen ninety-nine"),
            ("2099", "twenty ninety-nine"),
        ],
    )
    def test_year_reading(self, raw: str, want: str):
        assert verbalize(raw) == want

    def test_year_at_end_of_sentence(self):
        assert verbalize("Back in 2026.") == "Back in twenty twenty-six."

    def test_outside_year_window_is_a_cardinal(self):
        assert verbalize("1066") == "one thousand sixty-six"
        assert verbalize("2100") == "two thousand one hundred"

    def test_thousands_separator_forces_cardinal(self):
        assert verbalize("2,026") == "two thousand twenty-six"

    def test_decades(self):
        assert verbalize("the 1990s") == "the nineteen nineties"
        assert verbalize("the 2020s") == "the twenty twenties"
        assert verbalize("the '80s") == "the eighties"


class TestRanges:
    def test_simple_range(self):
        assert verbalize("2-3") == "two to three"

    def test_range_with_percent(self):
        assert verbalize("10-20%") == "ten to twenty percent"

    def test_range_with_unit(self):
        assert verbalize("5-10km") == "five to ten kilometers"

    def test_range_with_spaces(self):
        assert verbalize("pages 3 - 4") == "pages three to four"

    def test_year_range_reads_as_years(self):
        assert verbalize("2020-2024") == "twenty twenty to twenty twenty-four"

    def test_en_dash_range(self):
        assert verbalize("2–3") == "two to three"

    def test_phone_like_is_not_a_range(self):
        out = verbalize("1-800-FLOWERS")
        assert " to " not in out
        assert not re.search(r"\d", out)

    def test_covid_style_token(self):
        assert verbalize("COVID-19") == "COVID-nineteen"


class TestCurrency:
    @pytest.mark.parametrize(
        ("raw", "want"),
        [
            ("$5", "five dollars"),
            ("$1", "one dollar"),
            ("$0", "zero dollars"),
            ("$1.50", "one dollar fifty"),
            ("$5.25", "five dollars twenty-five"),
            ("$5.00", "five dollars"),
            ("€10", "ten euros"),
            ("£1", "one pound"),
            ("$1,234.56", "one thousand two hundred thirty-four dollars fifty-six"),
            ("$5 million", "five million dollars"),
            ("$1 billion", "one billion dollars"),
            ("$5m", "five million dollars"),
            ("$5k", "five thousand dollars"),
            # sub-unit amounts: "zero dollars ninety-nine" is not English
            ("$0.99", "ninety-nine cents"),
            ("$0.01", "one cent"),
            ("£0.50", "fifty pence"),
            # more than two decimals is not money any more
            ("$5.999", "five point nine nine nine dollars"),
        ],
    )
    def test_currency(self, raw: str, want: str):
        assert verbalize(raw) == want

    def test_currency_in_a_sentence(self):
        assert verbalize("It costs $5, no more.") == "It costs five dollars, no more."

    def test_magnitude_word_is_not_stolen_from_a_word(self):
        assert verbalize("$5 bill") == "five dollars bill"


class TestNegatives:
    def test_minus(self):
        assert verbalize("-5 degrees") == "minus five degrees"

    def test_minus_mid_sentence(self):
        assert verbalize("It hit -12 last night.") == "It hit minus twelve last night."

    def test_range_hyphen_is_not_a_minus(self):
        assert verbalize("2-3") == "two to three"

    def test_percent_range_hyphen_is_not_a_minus(self):
        assert verbalize("10%-20%") == "ten percent-twenty percent"

    def test_word_hyphen_is_not_a_minus(self):
        assert verbalize("GPT-4") == "GPT-four"

    def test_dash_before_a_space_is_not_a_minus(self):
        assert verbalize("Well - 5 people came") == "Well - five people came"


class TestPercent:
    def test_percent(self):
        assert verbalize("50%") == "fifty percent"

    def test_percent_with_space(self):
        assert verbalize("50 %") == "fifty percent"

    def test_decimal_percent(self):
        assert verbalize("2.5%") == "two point five percent"


class TestUnits:
    @pytest.mark.parametrize(
        ("raw", "want"),
        [
            ("15km", "fifteen kilometers"),
            ("1km", "one kilometer"),
            ("15 km", "fifteen kilometers"),
            ("3m", "three meters"),
            ("1m", "one meter"),
            ("20cm", "twenty centimeters"),
            ("5mm", "five millimeters"),
            ("2kg", "two kilograms"),
            ("500g", "five hundred grams"),
            ("1.5GB", "one point five gigabytes"),
            ("64MB", "sixty-four megabytes"),
            ("2TB", "two terabytes"),
            ("200ms", "two hundred milliseconds"),
            ("50Hz", "fifty hertz"),
            ("2.4GHz", "two point four gigahertz"),
            ("44.1kHz", "forty-four point one kilohertz"),
        ],
    )
    def test_units(self, raw: str, want: str):
        assert verbalize(raw) == want

    def test_unit_letter_not_stolen_from_a_word(self):
        assert verbalize("5 grams") == "five grams"
        assert verbalize("10 metres away") == "ten metres away"


class TestOrdinals:
    @pytest.mark.parametrize(
        ("raw", "want"),
        [
            ("1st", "first"),
            ("2nd", "second"),
            ("3rd", "third"),
            ("4th", "fourth"),
            ("5th", "fifth"),
            ("8th", "eighth"),
            ("9th", "ninth"),
            ("12th", "twelfth"),
            ("13th", "thirteenth"),
            ("20th", "twentieth"),
            ("21st", "twenty-first"),
            ("42nd", "forty-second"),
            ("100th", "one hundredth"),
        ],
    )
    def test_ordinals(self, raw: str, want: str):
        assert verbalize(raw) == want

    def test_ordinal_in_a_sentence(self):
        assert verbalize("the 21st century") == "the twenty-first century"


class TestDecimals:
    def test_pi(self):
        assert verbalize("3.14") == "three point one four"

    def test_leading_zero(self):
        assert verbalize("0.5") == "zero point five"

    def test_trailing_zeros_are_spoken(self):
        assert verbalize("1.05") == "one point zero five"

    def test_sentence_period_is_not_a_decimal_point(self):
        assert verbalize("We have 5.") == "We have five."


class TestIntegers:
    @pytest.mark.parametrize(
        ("raw", "want"),
        [
            ("0", "zero"),
            ("7", "seven"),
            ("13", "thirteen"),
            ("40", "forty"),
            ("99", "ninety-nine"),
            ("100", "one hundred"),
            ("101", "one hundred one"),
            ("1,234", "one thousand two hundred thirty-four"),
            ("1,000,000", "one million"),
            ("1,000,000,000", "one billion"),
            ("1,000,000,000,000", "one trillion"),
            (
                "9,876,543,210",
                "nine billion eight hundred seventy-six million "
                "five hundred forty-three thousand two hundred ten",
            ),
        ],
    )
    def test_integers(self, raw: str, want: str):
        assert verbalize(raw) == want

    def test_bare_4_digit_run_in_the_year_window_reads_as_a_year(self):
        # Documented consequence of the year rule; the separator is the opt-out.
        assert verbalize("1234") == "twelve thirty-four"
        assert verbalize("1,234") == "one thousand two hundred thirty-four"

    def test_leading_zeros_are_spelled(self):
        assert verbalize("007") == "zero zero seven"

    def test_absurdly_long_run_is_spelled_digit_by_digit(self):
        out = verbalize("1234567890123456789")
        assert out.startswith("one two three")
        assert not re.search(r"\d", out)


class TestIsoDates:
    def test_iso_date(self):
        assert verbalize("2026-07-14") == "July fourteenth, twenty twenty-six"

    def test_iso_date_in_a_sentence(self):
        out = verbalize("Shipped on 1999-01-01.")
        assert out == "Shipped on January first, nineteen ninety-nine."


class TestNoGlueWords:
    """A number welded to a letter must not produce an unpronounceable token."""

    def test_letter_before(self):
        assert verbalize("v2") == "v two"

    def test_letter_after(self):
        assert verbalize("3.14x growth") == "three point one four x growth"

    def test_both_sides(self):
        assert verbalize("2x2") == "two x two"

    def test_no_spurious_space_when_a_rule_absorbs_the_letters(self):
        assert verbalize("15km") == "fifteen kilometers"
        assert verbalize("21st") == "twenty-first"

    def test_no_spurious_space_after_punctuation(self):
        # "p." is not a whitelisted abbreviation, so the period stays put and the
        # digit expands against it without gaining a space.
        assert verbalize("p.5 note") == "p.five note"

    def test_number_sign_expands_and_keeps_its_space(self):
        # "No." IS whitelisted now; the digit after it is not a letter, so the
        # expansion has to carry its own separator or it welds ("numberone").
        assert verbalize("No.1 hit") == "number one hit"


class TestInvariants:
    @pytest.mark.parametrize("raw", CORPUS)
    def test_no_ascii_digits_survive(self, raw: str):
        assert not re.search(r"\d", verbalize(raw))

    @pytest.mark.parametrize("raw", CORPUS)
    def test_idempotent(self, raw: str):
        once = verbalize(raw)
        assert verbalize(once) == once

    def test_mixed_sentence(self):
        out = verbalize("It cost $1,234.56, about 15% more than in 2019.")
        assert out == (
            "It cost one thousand two hundred thirty-four dollars fifty-six, "
            "about fifteen percent more than in twenty nineteen."
        )


class TestNonEnglish:
    def test_portuguese_cardinals(self):
        pytest.importorskip("num2words")
        assert verbalize("São 5 casas", "pt") == "São cinco casas"

    def test_portuguese_year(self):
        pytest.importorskip("num2words")
        out = verbalize("em 2026", "pt")
        assert not re.search(r"\d", out)
        assert out != "em 2026"

    def test_unsupported_language_is_a_passthrough(self):
        assert verbalize("5 things", "zz") == "5 things"

    def test_missing_num2words_is_a_passthrough(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setitem(sys.modules, "num2words", None)
        assert verbalize("São 5 casas", "pt") == "São 5 casas"

    def test_locale_variant_is_accepted(self):
        pytest.importorskip("num2words")
        assert not re.search(r"\d", verbalize("5 casas", "pt-br"))

    def test_english_locale_variant_uses_english_rules(self):
        assert verbalize("in 2026", "en-us") == "in twenty twenty-six"

    def test_non_english_leaves_prose_alone(self):
        assert verbalize("Olá, tudo bem?", "pt") == "Olá, tudo bem?"


# ─────────────────────────────────────────────────────────────────────────────
# Regressions found by adversarial review of the first implementation.
# Each of these produced a crash or a mangled reading.
# ─────────────────────────────────────────────────────────────────────────────


class TestAmPmDoesNotEatAWord:
    """The am/pm suffix had no letter boundary: "5:00 Amsterdam" lost its word."""

    def test_capitalised_word_after_a_time(self):
        out = verbalize("Meet at 5:00 Amsterdam time")
        assert out == "Meet at five o'clock Amsterdam time"

    def test_word_glued_to_a_time(self):
        assert verbalize("3:30amazing") == "three thirty amazing"

    def test_real_am_pm_still_works(self):
        assert verbalize("3:30pm") == "three thirty p m"
        assert verbalize("9:15 a.m.") == "nine fifteen a m"
        assert verbalize("at 3:30 PM.") == "at three thirty p m."


class TestUnicodeLookalikes:
    """re's IGNORECASE folds 'ſ'->'s' and 'İ'->'i', but str.lower() does not — the
    unit/magnitude dict lookups raised KeyError on text that merely *looked* like a
    unit. The alternations are ASCII-scoped now, so such tokens simply are not units."""

    def test_long_s_unit_does_not_crash(self):
        assert verbalize("5 lbſ") == "five lbſ"

    def test_long_s_magnitude_does_not_crash(self):
        assert verbalize("$5 thouſand") == "five dollars thouſand"

    def test_dotted_capital_i_magnitude_does_not_crash(self):
        assert verbalize("$5 mİllion") == "five dollars mİllion"

    def test_kelvin_sign_is_not_a_unit(self):
        out = verbalize("5Kg")  # U+212A KELVIN SIGN, not "k"
        assert not re.search(r"\d", out)
        assert out.startswith("five")

    def test_ascii_units_still_case_insensitive(self):
        assert verbalize("5 LBS") == "five pounds"
        assert verbalize("$5 Million") == "five million dollars"

    def test_accented_word_keeps_its_letters(self):
        # "m" is a unit, but only when no letter follows — including "è".
        assert verbalize("10 mètres") == "ten mètres"


class TestAbsurdlyLongRuns:
    """int(str) raises above 4300 digits (CPython's DoS guard) — every int() on an
    unbounded capture was a crash."""

    def test_huge_ordinal_does_not_crash(self):
        out = verbalize("1" * 4400 + "th")
        assert not re.search(r"\d", out)
        assert out.startswith("one one one")

    def test_huge_money_does_not_crash(self):
        out = verbalize("$" + "1" * 4400)
        assert not re.search(r"\d", out)
        assert out.endswith("dollars")

    def test_huge_money_with_cents_does_not_crash(self):
        out = verbalize("$" + "1" * 4400 + ".50")
        assert not re.search(r"\d", out)
        assert out.endswith("dollars fifty")

    def test_huge_money_with_magnitude_does_not_crash(self):
        out = verbalize("$" + "1" * 4400 + "m")
        assert not re.search(r"\d", out)
        assert out.endswith("million dollars")

    def test_ordinal_beyond_the_cardinal_limit_is_spelled(self):
        # 20 digits is an id, not a rank: don't read it as a quantity.
        out = verbalize("9" * 20 + "th")
        assert out.startswith("nine nine nine")
        assert "million" not in out

    def test_ordinal_at_the_cardinal_limit_is_still_a_rank(self):
        assert verbalize("9" * 15 + "th").startswith("nine hundred ninety-nine trillion")

    def test_huge_foreign_run_does_not_crash(self):
        pytest.importorskip("num2words")
        raw = "1" * 4400
        assert verbalize(raw, "pt") == raw  # left written, but no crash


class TestNumberPlurals:
    """A trailing plural "s" belongs to the number's last word — padding it apart
    ("747s" -> "seven hundred forty-seven s") produces an audible stray letter, and
    gluing it on raw ("six" + "s") produces a word English does not have."""

    def test_plural_of_a_number(self):
        assert verbalize("The 747s are old") == "The seven hundred forty-sevens are old"

    def test_plural_of_a_single_digit(self):
        assert verbalize("5s") == "fives"

    def test_sibilant_plural_takes_es(self):
        assert verbalize("6s") == "sixes"
        assert verbalize("the 6s and 7s") == "the sixes and sevens"

    def test_plural_of_a_decimal(self):
        assert verbalize("3.14s") == "three point one fours"

    def test_plural_with_a_thousands_separator(self):
        assert verbalize("1,000s") == "one thousands"

    def test_plural_of_a_year_is_sibilant_too(self):
        assert verbalize("2026s") == "twenty twenty-sixes"

    def test_a_word_after_a_number_still_gets_a_space(self):
        assert verbalize("5see") == "five see"
        assert verbalize("v2") == "v two"

    def test_decade_still_wins_over_the_plural(self):
        assert verbalize("the 90s") == "the nineties"
        assert verbalize("the 1990s") == "the nineteen nineties"


class TestNegativeCurrency:
    def test_minus_before_a_currency_symbol(self):
        assert verbalize("-$5") == "minus five dollars"

    def test_minus_before_a_currency_in_a_sentence(self):
        assert verbalize("Q3 came in at -$5.2m.") == (
            "Q three came in at minus five point two million dollars."
        )

    def test_hyphenated_word_before_a_currency_is_not_a_minus(self):
        assert verbalize("low-$5 range") == "low-five dollars range"


class TestDeepDomains:
    """Bounding the label chain (for the backtracking fix) must not start dropping
    labels off real hosts — a half-matched domain leaves an unspoken ".com"."""

    def test_deep_bare_domain(self):
        assert verbalize("a.b.c.d.e.f.com") == "a dot b dot c dot d dot e dot f dot com"

    def test_deep_email_domain(self):
        out = verbalize("john.doe@a.b.c.d.example.com")
        assert out == "john dot doe at a dot b dot c dot d dot example dot com"

    def test_multi_label_public_suffix(self):
        assert verbalize("www.foo.bar.example.co.uk") == (
            "foo dot bar dot example dot co dot uk"
        )

    def test_long_local_part(self):
        assert verbalize("first.middle.last.jr@example.com") == (
            "first dot middle dot last dot jr at example dot com"
        )


class TestPathologicalPerformance:
    """Both the email and the bare-domain rules used to backtrack quadratically:
    10 KB of "a.a.a..." took 1.7 s, so a long line could stall a render. The
    quantifiers are bounded now (an email local part is 64 chars, a domain has a
    handful of labels), which makes the scan linear.

    Linear is checked as a growth rate, not a time limit: the input grows
    ``SCALE`` times and the CPU time this thread spends must grow by well under
    ``SCALE**2``. A machine's speed and its load cancel out of that ratio, and
    thread CPU time does not count the time other processes hold the core."""

    SCALE = 4
    # Linear growth is SCALE (4); quadratic is SCALE**2 (16). The cut sits at the
    # geometric midpoint, a factor of two from each.
    MAX_GROWTH = 8.0
    TRIES = 5

    @staticmethod
    def _cpu(raw: str) -> float:
        start = time.thread_time()
        verbalize(raw)
        return time.thread_time() - start

    @pytest.mark.parametrize(
        "family",
        [
            lambda n: "a." * (n // 2) + "x",  # bare-domain label chain, never a TLD
            lambda n: "1-" * (n // 2) + "2",  # email local-part class, never an "@"
            lambda n: "a" * n + "@",  # local part with no domain
            lambda n: "1" * n,  # one absurd digit run
        ],
        ids=["dotted", "dashed", "at-less", "digits"],
    )
    def test_cost_grows_linearly(self, family):
        small, large = family(8_000), family(8_000 * self.SCALE)
        verbalize(small)  # first call warms the caches; it is not measured
        gc_was = gc.isenabled()
        gc.disable()
        try:
            # Interleaved, and the cheapest of each: a stray stall can only
            # inflate a sample, never shrink one.
            pairs = [(self._cpu(small), self._cpu(large)) for _ in range(self.TRIES)]
        finally:
            if gc_was:
                gc.enable()
        t_small = max(min(s for s, _ in pairs), 1e-6)
        t_large = min(big for _, big in pairs)
        growth = t_large / t_small
        assert growth < self.MAX_GROWTH, (
            f"{self.SCALE}x the input cost {growth:.1f}x the CPU time "
            f"({t_small * 1e3:.2f} ms -> {t_large * 1e3:.2f} ms): super-linear backtracking"
        )

    @pytest.mark.parametrize(
        "raw",
        [
            "a." * 50_000 + "x",
            "a" * 100_000 + "@",
        ],
        ids=["dotted", "at-less"],
    )
    def test_long_tokens_come_back_whole(self, raw: str):
        # No rule matches these: the text is returned as it came, character for
        # character, rather than split into a matched tail and an orphan.
        assert verbalize(raw) == raw


class TestRangeEdges:
    def test_zero_is_allowed_in_a_range(self):
        assert verbalize("0-5 items") == "zero to five items"
        assert verbalize("scores 5-0") == "scores five to zero"

    def test_decimal_range(self):
        assert verbalize("0.5-1.5") == "zero point five to one point five"

    def test_leading_zero_is_not_a_range(self):
        # "01-02" is an id/date fragment, not a span.
        assert " to " not in verbalize("01-02")

    def test_abbreviated_year_range(self):
        out = verbalize("the 1990-95 period")
        assert out == "the nineteen ninety to ninety-five period"

    def test_abbreviated_year_range_2020s(self):
        assert verbalize("2020-24") == "twenty twenty to twenty-four"

    def test_abbreviated_year_range_1939_45(self):
        assert verbalize("1939-45") == "nineteen thirty-nine to forty-five"

    def test_round_century_is_a_quantity_not_an_abbreviated_year(self):
        # "1500-20" has no year half to abbreviate — it is a span of quantities.
        assert verbalize("1500-20 grams") == "one thousand five hundred to twenty grams"

    def test_descending_span_is_not_an_abbreviated_year(self):
        assert verbalize("2020-19") == "two thousand twenty to nineteen"

    def test_percent_suffix_forces_a_quantity_range(self):
        out = verbalize("1990-95%")
        assert out.endswith("percent")
        assert "nineteen ninety to" not in out


class TestUnitAgreement:
    def test_decimal_one_is_plural(self):
        assert verbalize("1.0km") == "one point zero kilometers"

    def test_exact_one_is_singular(self):
        assert verbalize("1km") == "one kilometer"


class TestLanguageTag:
    def test_underscore_locale_uses_english_rules(self):
        # "en_US" is the other half of the locale-tag convention; it must not fall
        # through to the numbers-only foreign path (which skips $ and URLs).
        assert verbalize("$5 at foo.com", "en_US") == "five dollars at foo dot com"

    def test_language_tag_is_stripped_and_case_folded(self):
        assert verbalize("5 things", " EN ") == "five things"
        assert verbalize("5 things", "EN-GB") == "five things"

    def test_blank_language_is_english(self):
        assert verbalize("5 things", "") == "five things"
        assert verbalize("5 things", "   ") == "five things"

    def test_underscore_locale_is_still_foreign_for_others(self):
        pytest.importorskip("num2words")
        assert not re.search(r"\d", verbalize("5 casas", "pt_BR"))


class TestForeignSeparators:
    """The foreign matcher demanded a non-separator on both sides, so any number
    hugging a period or comma — i.e. most sentences — silently kept its digits."""

    def test_number_at_the_end_of_a_sentence(self):
        pytest.importorskip("num2words")
        assert verbalize("Temos 5.", "pt") == "Temos cinco."

    def test_number_before_a_comma(self):
        pytest.importorskip("num2words")
        out = verbalize("5, 6 e 7", "pt")
        assert not re.search(r"\d", out)

    def test_decimal_comma_is_left_alone(self):
        pytest.importorskip("num2words")
        # "3,14" is pi in pt/de — guessing the separator would mangle it.
        assert verbalize("3,14 e 5", "pt") == "3,14 e cinco"

    def test_thousands_dot_is_left_alone(self):
        pytest.importorskip("num2words")
        assert verbalize("1.000 casas", "pt") == "1.000 casas"

    def test_foreign_is_idempotent(self):
        pytest.importorskip("num2words")
        once = verbalize("Temos 5 casas e 2 carros.", "pt")
        assert verbalize(once, "pt") == once


class TestFuzz:
    """Property sweep over realistic tokens: nothing crashes, no ASCII digit ever
    survives, and the rewrite is a fixed point."""

    TOKENS: ClassVar[list[str]] = [
        "2026", "1990s", "$5", "$1,234.56", "3:30pm", "15km", "21st", "10-20%",
        "-5", "3.14", "foo.com", "a@b.com", "https://x.io/a", "2026-07-14",
        "COVID-19", "v2", "5 grams", "1.0km", "747s", "0-5", "the", "and",
        "hello,", "world.", "5s", "50%", "$0.99", "1,000", "007", "2x2", "$5m",
        "9:15 a.m.", "1990-95", "5 mètres", "0", "1", "12:00", "£0.50", "1st",
    ]  # fmt: skip

    def _corpus(self) -> list[str]:
        rng = random.Random(20260714)  # seeded: a failure is reproducible
        return [
            " ".join(rng.choice(self.TOKENS) for _ in range(rng.randint(1, 8)))
            for _ in range(400)
        ]

    def test_no_ascii_digit_survives(self):
        for raw in self._corpus():
            out = verbalize(raw)
            assert not re.search(r"\d", out), f"{raw!r} -> {out!r}"

    def test_idempotent(self):
        for raw in self._corpus():
            once = verbalize(raw)
            assert verbalize(once) == once, f"{raw!r} -> {once!r}"

    def test_deterministic(self):
        for raw in self._corpus():
            assert verbalize(raw) == verbalize(raw)

    def test_no_stray_single_letters(self):
        # A padded rewrite must never leave an orphan letter ("... seven s ...").
        for raw in self._corpus():
            out = verbalize(raw)
            assert not re.search(r"(?<= )s(?= |$)", out), f"{raw!r} -> {out!r}"


class TestKnownLimits:
    """Pinned, not accidental: these readings are the documented cost of the rules."""

    def test_bare_four_digit_run_is_a_year(self):
        assert verbalize("1234") == "twelve thirty-four"

    def test_a_cueless_seven_digit_number_is_still_a_range(self):
        # No longer a blanket limit: "555-1234" reads as a phone number next to a
        # cue word (see test_textnorm_semiotic.TestTelephone). What survives is the
        # narrow case — a bare 7-digit span with nothing around it is genuinely
        # indistinguishable from "pages 100-2000", so the range reading is kept.
        assert verbalize("555-1234") == (
            "five hundred fifty-five to one thousand two hundred thirty-four"
        )
        assert verbalize("Call 555-1234") == "Call five five five, one two three four"

    def test_five_g_is_grams(self):
        # Single-letter units are lowercase-only, so "5G" survives as a word.
        assert verbalize("5g") == "five grams"
        assert verbalize("5G") == "five G"

    def test_pluralised_unit_is_left_as_an_abbreviation(self):
        # "kms" is not expanded: accepting a plural "s" on every unit would turn
        # "2 tbs of sugar" into terabytes. Unexpanded still speaks; wrong does not.
        assert verbalize("15kms") == "fifteen kms"

    def test_a_rewrite_abutting_a_bare_tld_is_re_read_as_a_domain(self):
        # The "$" hides ".co" from the URL rule on pass 1, and nothing hides it on
        # pass 2 — "dollars.co" is genuinely indistinguishable from a domain. Only
        # reachable from a missing space after a period, so: pinned, not fixed.
        assert verbalize("$5.co") == "five dollars.co"
        assert verbalize("five dollars.co") == "five dollars dot co"
