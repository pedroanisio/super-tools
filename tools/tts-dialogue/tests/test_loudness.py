"""Loudness targets, and the difference between "normalized" and "EBU R128".

The library used to hard-code I=-16:TP=-1.5 and describe it to the user, in both
the CLI help and the options docstring, as "EBU R128 loudness normalization
(-16 LUFS)". EBU R 128 (v5, 2023) says the opposite:

    "recommends: ... h) that the Programme Loudness Level shall be normalised to
     a Target Level of -23.0 LUFS."                                   [R128 s.8]

-16 LUFS is 7 LU *louder* than the spec. R 128 permits a target lower than -23
on purpose (s.10, clause j) — never a louder one. So -16 is a fine default for
spoken word on headphones, and it is NOT R128; both statements have to hold, and
the user needs a way to reach the real thing.

The other half of this module is the measurement pass. A two-pass loudnorm is a
pure gain; a one-pass loudnorm is a frame-wise AGC that pumps the pacing gaps and
irons the {quiet}/{loud} styles flat. The old code silently degraded from the
first to the second whenever the measurement pass failed to parse.
"""

from __future__ import annotations

import logging

import pytest

from ttsdialogue import audio as A
from ttsdialogue.errors import OptionsError


class TestPresets:
    def test_r128_target_is_the_spec_value(self):
        # R128 s.8 h): -23.0 LUFS. s.12 m): true peak shall not exceed -1 dBTP.
        r128 = A.LOUDNESS_PRESETS["r128"]
        assert r128.integrated == -23.0
        assert r128.true_peak == -1.0

    def test_streaming_is_the_default_and_is_not_r128(self):
        assert A.DEFAULT_LOUDNESS == "streaming"
        streaming = A.LOUDNESS_PRESETS["streaming"]
        assert streaming.integrated == -16.0
        # The whole point: louder than the spec permits, so it must not claim it.
        assert streaming.integrated > A.LOUDNESS_PRESETS["r128"].integrated

    def test_resolve_by_name(self):
        assert A.resolve_loudness("r128").integrated == -23.0

    def test_unknown_preset_is_an_options_error(self):
        with pytest.raises(OptionsError, match="loudness"):
            A.resolve_loudness("loud")


class TestLoudnormFilter:
    def test_measurement_pass_asks_for_json(self):
        f = A.loudnorm_filter(A.LOUDNESS_PRESETS["r128"], measured=None, analyse=True)
        assert "I=-23.0" in f and "TP=-1.0" in f
        assert "print_format=json" in f
        assert "linear=true" not in f  # nothing to be linear about yet

    def test_apply_pass_is_linear_and_carries_every_measured_value(self):
        measured = {
            "input_i": "-19.5",
            "input_tp": "-3.2",
            "input_lra": "7.1",
            "input_thresh": "-29.7",
            "target_offset": "0.3",
        }
        f = A.loudnorm_filter(A.LOUDNESS_PRESETS["streaming"], measured=measured)
        assert "linear=true" in f
        for value in ("-19.5", "-3.2", "7.1", "-29.7", "0.3"):
            assert value in f

    def test_a_one_pass_filter_is_never_constructible_by_accident(self):
        # measured=None + analyse=False is the exact shape that used to leak a
        # dynamic AGC into the master. It must be refused, not silently built.
        with pytest.raises(ValueError, match="one-pass"):
            A.loudnorm_filter(A.LOUDNESS_PRESETS["streaming"], measured=None)


class TestReport:
    TARGET = A.LOUDNESS_PRESETS["streaming"]

    def test_within_tolerance_uses_the_r128_qc_window(self):
        # R128 s.10 i): +/- 0.2 LU is allowed for measurement error.
        assert A.LOUDNESS_TOLERANCE_LU == 0.2
        on = A.LoudnessReport(self.TARGET, integrated=-16.1, true_peak=-2.0, lra=6.0)
        off = A.LoudnessReport(self.TARGET, integrated=-15.5, true_peak=-2.0, lra=6.0)
        assert on.within_tolerance
        assert not off.within_tolerance

    def test_true_peak_over_the_ceiling_is_not_compliant(self):
        over = A.LoudnessReport(self.TARGET, integrated=-16.0, true_peak=-0.9, lra=6.0)
        assert not over.within_tolerance

    def test_lra_is_suppressed_for_a_short_programme(self):
        # R128 s.19: "For programmes shorter than 1 minute, the use of the measure
        # Loudness Range is not recommended due to too few data points".
        assert A.LRA_MIN_PROGRAM_SECONDS == 60.0
        short = A.LoudnessReport(
            self.TARGET, integrated=-16.0, true_peak=-2.0, lra=6.0, duration=40.0
        )
        assert short.lra is None
        long = A.LoudnessReport(
            self.TARGET, integrated=-16.0, true_peak=-2.0, lra=6.0, duration=120.0
        )
        assert long.lra == 6.0

    def test_lra_survives_when_the_duration_is_unknown(self):
        unknown = A.LoudnessReport(self.TARGET, integrated=-16.0, true_peak=-2.0, lra=6.0)
        assert unknown.lra == 6.0

    def test_summary_names_the_target_it_was_measured_against(self):
        r = A.LoudnessReport(self.TARGET, integrated=-16.0, true_peak=-2.0, lra=6.0)
        assert "streaming" in r.summary
        assert "-16.0" in r.summary


class TestNoSilentDegradation:
    """The regression this whole module exists for."""

    def test_a_failed_measurement_skips_normalization_and_says_so(
        self, caplog: pytest.LogCaptureFixture
    ):
        target = A.LOUDNESS_PRESETS["streaming"]
        with caplog.at_level(logging.WARNING, logger="ttsdialogue.audio"):
            decision = A.plan_normalization(target, measured=None)
        assert decision is None  # no filter at all — NOT a one-pass AGC
        assert "one-pass" in caplog.text or "skipping" in caplog.text.lower()

    def test_a_good_measurement_produces_a_linear_filter(self):
        target = A.LOUDNESS_PRESETS["streaming"]
        measured = {
            "input_i": "-19.5",
            "input_tp": "-3.2",
            "input_lra": "7.1",
            "input_thresh": "-29.7",
            "target_offset": "0.3",
        }
        decision = A.plan_normalization(target, measured=measured)
        assert decision is not None
        assert "linear=true" in decision


class TestOptionsAndCli:
    def test_default_options_are_streaming_not_r128(self):
        from ttsdialogue.options import RenderOptions

        opts = RenderOptions()
        opts.validate()
        assert opts.loudness == "streaming"

    def test_r128_is_reachable_from_options(self):
        from ttsdialogue.options import RenderOptions

        opts = RenderOptions(loudness="r128")
        opts.validate()
        assert A.resolve_loudness(opts.loudness).integrated == -23.0

    def test_bad_loudness_is_rejected(self):
        from ttsdialogue.options import RenderOptions

        with pytest.raises(OptionsError, match="loudness"):
            RenderOptions(loudness="loud").validate()

    def test_cli_exposes_the_target(self):
        from ttsdialogue.cli import build_parser

        args = build_parser().parse_args(["script.txt", "--loudness", "r128"])
        assert args.loudness == "r128"

    def test_no_help_text_calls_minus_sixteen_lufs_r128(self):
        """The regression. Both strings used to say "EBU R128 ... (-16 LUFS)"."""
        import io
        from contextlib import redirect_stdout

        from ttsdialogue.cli import build_parser
        from ttsdialogue.options import RenderOptions

        buf = io.StringIO()
        with redirect_stdout(buf):
            build_parser().print_help()
        help_text = buf.getvalue()

        # Wherever R128 and -16 are both mentioned, it must be to DENY the claim,
        # never to make it.
        assert "R128 loudness normalization (-16 LUFS)" not in help_text
        assert "-23" in help_text  # the real target is discoverable

        doc = RenderOptions.__doc__ or ""
        assert "EBU R128 loudness normalization (-16 LUFS)" not in doc
