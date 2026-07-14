"""The voice-quality axis, and why `angry` was modelled on the wrong channels.

Beňuš & Rusko measured duration, F0 (min/max/mean), energy, jitter, shimmer and
HNR against perceived emotion (in Esposito & Vích (eds.), *Cross-Modal Analysis
of Speech, Gestures, Gaze and Facial Expressions*, LNAI 5641):

    "Surprisingly, supposedly high-activation ANGER correlated with neither
     general F0 nor Energy features."                                    [s.642]

    "Interestingly, voice quality features shimmer and harmonics-to-noise ratio
     showed the most robust correlation with ANGER; r(40) = 0.61, p < 0.001 for
     both."                                                              [s.646]

`styles.py` encoded anger as `gain: +3.0` plus a compressor — i.e. purely as
loudness — which is precisely the channel the measurements say carries no anger.
The predictive channel (spectral noise / voice quality) had no axis at all.

Přibil & Přibilová, in the same volume, give the quantitative handle — mean
spectral-flatness ratio against neutral, voiced frames only:

    "mean SF ratio     joy:neutral  sadness:neutral  anger:neutral
     Male voice           2.31          1.55            2.65
     Female voice         2.86          1.85            2.94"            [s.2127]

    "Our final aim was to obtain the ratio of mean values, which can be used to
     control the high frequency noise component in the mixed excitation during
     cepstral speech synthesis of voiced frames."                       [s.2145]

Every emotion measured sits ABOVE neutral: emotional speech carries *more* high-
frequency noise, ordered anger > joy > sadness > neutral. The only spectral moves
styles.py made were low-pass filters, which push the other way.
"""

from __future__ import annotations

import pytest

from ttsdialogue.errors import OptionsError
from ttsdialogue.styles import (
    DEFAULT_STYLES,
    NOISE_EXCESS,
    build_fx_filter,
    fx_fingerprint,
    merge_style_tables,
    merge_styles,
    validate_style_spec,
)


class TestNoiseAxisExists:
    def test_noise_is_a_style_key(self):
        validate_style_spec("x", {"noise": 1.5})

    def test_noise_must_be_a_number(self):
        with pytest.raises(OptionsError, match="noise"):
            validate_style_spec("x", {"noise": "loud"})

    def test_noise_must_not_be_negative(self):
        # Negative noise would mean "less noisy than neutral" — no emotion
        # measured in the corpus sits below neutral, and the filter cannot
        # subtract noise that is already in the signal.
        with pytest.raises(OptionsError, match="noise"):
            validate_style_spec("x", {"noise": -1.0})

    def test_effective_style_always_carries_noise(self):
        eff = merge_styles((), {})
        assert eff["noise"] == 0.0

    def test_noise_adds_across_stacked_styles(self):
        table = {"a": {"noise": 0.5}, "b": {"noise": 1.0}}
        assert merge_styles(("a", "b"), table)["noise"] == pytest.approx(1.5)


class TestEmotionOrdering:
    """The corpus does not give semitones or dB. It gives an ORDERING. Pin that."""

    def test_anger_is_the_noisiest(self):
        assert NOISE_EXCESS["angry"] > NOISE_EXCESS["happy"]
        assert NOISE_EXCESS["happy"] > NOISE_EXCESS["sad"]
        assert NOISE_EXCESS["sad"] > 0.0

    def test_the_defaults_use_that_ordering(self):
        angry = DEFAULT_STYLES["angry"]["noise"]
        happy = DEFAULT_STYLES["happy"]["noise"]
        sad = DEFAULT_STYLES["sad"]["noise"]
        assert angry > happy > sad > 0.0

    def test_anger_is_no_longer_modelled_as_loudness(self):
        # s.642: anger correlated with NEITHER F0 nor energy. A +3 dB shove was
        # the single least supported number in the table.
        assert DEFAULT_STYLES["angry"]["gain"] < 3.0
        # ...and it now carries the channel that DOES predict it.
        assert DEFAULT_STYLES["angry"]["noise"] > 0.0

    def test_neutral_styles_carry_no_noise(self):
        # Nothing in the corpus says "fast" or "phone" is noisier than neutral.
        for name in ("fast", "slow", "quiet", "loud", "echo"):
            assert DEFAULT_STYLES[name].get("noise", 0.0) == 0.0


class TestNoiseIsRealised:
    def test_noise_emits_a_high_shelf_boost(self):
        eff = merge_styles((), {})
        eff["noise"] = 1.8
        chain = build_fx_filter(eff)
        assert chain is not None
        assert "highshelf" in chain

    def test_more_noise_means_more_boost(self):
        low, high = merge_styles((), {}), merge_styles((), {})
        low["noise"], high["noise"] = 0.7, 1.8

        def shelf_db(eff: dict) -> float:
            chain = build_fx_filter(eff) or ""
            part = next(p for p in chain.split(",") if p.startswith("highshelf"))
            return float(part.split("g=")[1].split(":")[0])

        assert shelf_db(high) > shelf_db(low) > 0.0

    def test_zero_noise_emits_nothing(self):
        eff = merge_styles((), {})
        eff["noise"] = 0.0
        assert build_fx_filter(eff) is None

    def test_noise_is_part_of_the_cache_key(self):
        # Two styles differing ONLY in noise must not share a cached piece.
        quiet_eff = merge_styles((), {})
        noisy_eff = merge_styles((), {})
        noisy_eff["noise"] = 1.8
        assert fx_fingerprint(quiet_eff) != fx_fingerprint(noisy_eff)


class TestBackwardCompatibility:
    def test_a_style_file_without_noise_still_loads(self):
        table = merge_style_tables({"boom": {"gain": 3.0}})
        assert table["boom"]["gain"] == 3.0
        assert merge_styles(("boom",), table)["noise"] == 0.0

    def test_unknown_keys_are_still_rejected(self):
        with pytest.raises(OptionsError, match="unknown keys"):
            validate_style_spec("x", {"nosie": 1.0})
