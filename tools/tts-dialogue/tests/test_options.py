from __future__ import annotations

from pathlib import Path

import pytest

from ttsdialogue.errors import OptionsError
from ttsdialogue.options import RenderOptions, validate_output_path


class TestRenderOptionsValidate:
    def test_defaults_valid(self):
        RenderOptions().validate()  # no raise

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"device": "tpu"},
            {"nonverbal": "sometimes"},
            {"speed": 0.0},
            {"speed": -1.0},
            {"retries": -1},
            {"gap": -0.1},
            {"same_gap": -0.1},
            {"micro_gap": -0.1},
            {"sound_gap": -0.1},
            {"chatterbox_model": "v2"},
        ],
    )
    def test_invalid_values(self, kwargs: dict):
        with pytest.raises(OptionsError):
            RenderOptions(**kwargs).validate()


class TestOutputPath:
    @pytest.mark.parametrize("name", ["a.wav", "a.mp3", "a.m4a", "a.ogg", "a.opus"])
    def test_supported(self, name: str):
        validate_output_path(Path(name))

    @pytest.mark.parametrize("name", ["a.aiff", "a.flac", "a", "a.txt"])
    def test_unsupported(self, name: str):
        with pytest.raises(OptionsError, match="unsupported output format"):
            validate_output_path(Path(name))


class TestChatterboxOptions:
    def test_defaults_keep_the_watermark_on(self):
        o = RenderOptions()
        assert (o.chatterbox_model, o.chatterbox_allow_dummy_watermark) == ("auto", False)

    @pytest.mark.parametrize("m", ["auto", "pt-br", "base-v3"])
    def test_valid_models(self, m: str):
        RenderOptions(chatterbox_model=m).validate()
