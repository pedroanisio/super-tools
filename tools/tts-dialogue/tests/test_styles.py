from __future__ import annotations

import math
from pathlib import Path

import pytest

from ttsdialogue.errors import OptionsError
from ttsdialogue.styles import (
    DEFAULT_STYLES,
    atempo_chain,
    build_fx_filter,
    format_styles_table,
    fx_fingerprint,
    load_styles_file,
    merge_style_tables,
    merge_styles,
    validate_style_spec,
)


class TestMergeStyles:
    def test_compose_speed_multiplies_pitch_gain_add(self):
        table = {
            "a": {"speed": 1.2, "pitch": 1.0, "gain": 2.0},
            "b": {"speed": 0.5, "pitch": -0.5, "gain": 1.0},
        }
        eff = merge_styles(("a", "b"), table)
        assert eff["speed"] == pytest.approx(0.6)
        assert eff["pitch"] == pytest.approx(0.5)
        assert eff["gain"] == pytest.approx(3.0)

    def test_filters_chain_in_order(self):
        table = {"a": {"filters": ["f1"]}, "b": {"filters": ["f2"]}}
        assert merge_styles(("a", "b"), table)["filters"] == ["f1", "f2"]

    def test_last_punct_wins(self):
        table = {"a": {"punct": "!"}, "b": {"punct": "?"}}
        assert merge_styles(("a", "b"), table)["punct"] == "?"
        assert merge_styles(("a",), table)["punct"] == "!"

    def test_unknown_name_is_neutral(self):
        eff = merge_styles(("missing",), {})
        assert eff["speed"] == 1.0 and eff["pitch"] == 0.0 and eff["filters"] == []


class TestFingerprint:
    def test_neutral_fx_is_empty(self):
        eff = merge_styles(("fast",), DEFAULT_STYLES)  # speed-only style
        assert fx_fingerprint(eff) == ""

    def test_stable_and_distinct(self):
        e1 = merge_styles(("excited",), DEFAULT_STYLES)
        e2 = merge_styles(("sad",), DEFAULT_STYLES)
        assert fx_fingerprint(e1) == fx_fingerprint(e1)
        assert fx_fingerprint(e1) != fx_fingerprint(e2)


class TestAtempoChain:
    @pytest.mark.parametrize("factor", [0.3, 0.5, 0.9, 1.0, 1.7, 2.0, 3.7])
    def test_product_equals_factor_and_bounds(self, factor: float):
        parts = atempo_chain(factor)
        vals = [float(p.split("=")[1]) for p in parts]
        assert all(0.5 <= v <= 2.0 for v in vals)
        assert math.prod(vals) == pytest.approx(factor, rel=1e-4)


class TestBuildFxFilter:
    def test_neutral_returns_none(self):
        assert build_fx_filter(merge_styles((), {})) is None

    def test_pitch_is_time_preserving(self):
        eff = merge_styles((), {})
        eff["pitch"] = 12.0  # one octave up: rate*2, tempo/2 compensation
        chain = build_fx_filter(eff, sr=24000)
        assert chain is not None
        assert "asetrate=48000" in chain
        assert "aresample=24000" in chain
        assert "atempo=0.5" in chain

    def test_gain_only(self):
        eff = merge_styles((), {})
        eff["gain"] = -5.0
        assert build_fx_filter(eff) == "volume=-5.00dB"

    def test_extra_filters_appended(self):
        eff = merge_styles(("phone",), DEFAULT_STYLES)
        chain = build_fx_filter(eff)
        assert chain is not None and chain.endswith("highpass=f=300,lowpass=f=3400")


class TestStyleTables:
    def test_user_spec_merges_over_builtin(self):
        table = merge_style_tables({"excited": {"gain": 0.0}})
        assert table["excited"]["gain"] == 0.0
        assert table["excited"]["speed"] == DEFAULT_STYLES["excited"]["speed"]

    def test_new_style_added_lowercased(self):
        table = merge_style_tables({"Shout": {"gain": 6.0}})
        assert table["shout"]["gain"] == 6.0

    def test_unknown_key_rejected(self):
        with pytest.raises(OptionsError, match="unknown keys"):
            merge_style_tables({"x": {"volume": 3}})

    @pytest.mark.parametrize(
        "spec",
        [
            {"speed": "fast"},
            {"speed": 0},
            {"filters": "highpass"},
            {"punct": 3},
        ],
    )
    def test_bad_values_rejected(self, spec: dict):
        with pytest.raises(OptionsError):
            validate_style_spec("x", spec)

    def test_load_styles_file(self, tmp_path: Path):
        f = tmp_path / "styles.json"
        f.write_text('{"boom": {"gain": 3.0}}')
        assert load_styles_file(f) == {"boom": {"gain": 3.0}}

    def test_load_styles_file_errors(self, tmp_path: Path):
        bad = tmp_path / "bad.json"
        bad.write_text("[1, 2]")
        with pytest.raises(OptionsError, match="must map style names"):
            load_styles_file(bad)
        with pytest.raises(OptionsError, match="cannot read"):
            load_styles_file(tmp_path / "absent.json")

    def test_format_styles_table_lists_all(self):
        text = format_styles_table(DEFAULT_STYLES)
        for name in DEFAULT_STYLES:
            assert name in text
