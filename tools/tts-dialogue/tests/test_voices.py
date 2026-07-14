from __future__ import annotations

import os
from pathlib import Path

import pytest

from ttsdialogue.errors import OptionsError
from ttsdialogue.voices import (
    DEFAULT_VOICES,
    VOICE_POOL,
    assign_voices,
    parse_voice_args,
    voice_cache_key,
)


class TestParseVoiceArgs:
    def test_defaults_then_overrides(self):
        voices = parse_voice_args(["host=Custom Voice"], defaults=DEFAULT_VOICES)
        assert voices["host"] == "Custom Voice"
        assert voices["guest"] == DEFAULT_VOICES["guest"]

    def test_style_variant_tags(self):
        voices = parse_voice_args(["host.excited=refs/excited.wav"])
        assert voices["host.excited"] == "refs/excited.wav"

    def test_tag_lowercased_value_kept(self):
        voices = parse_voice_args(["HOST=Andrew Chipper"])
        assert voices["host"] == "Andrew Chipper"

    @pytest.mark.parametrize("bad", ["hostAndrew", "=x", "host= ", " =v"])
    def test_malformed_rejected(self, bad: str):
        with pytest.raises(OptionsError):
            parse_voice_args([bad])

    def test_none_is_defaults_copy(self):
        assert parse_voice_args(None, defaults=DEFAULT_VOICES) == DEFAULT_VOICES


class TestAssignVoices:
    def test_explicit_kept_rest_assigned_distinct(self):
        speakers = ["host", "speaker_b", "speaker_c"]
        voices = assign_voices(speakers, {"host": VOICE_POOL[0]})
        assert voices["host"] == VOICE_POOL[0]
        vals = [voices[s] for s in speakers]
        assert len(set(vals)) == 3  # no duplicates
        assert voices["speaker_b"] != VOICE_POOL[0]

    def test_pool_cycles_when_exhausted(self):
        speakers = [f"s{i}" for i in range(len(VOICE_POOL) + 2)]
        voices = assign_voices(speakers, {})
        assert voices["s0"] == voices[f"s{len(VOICE_POOL)}"]  # wrapped

    def test_unused_defaults_do_not_block_pool(self):
        # 'host' default exists but host doesn't appear in this script
        voices = assign_voices(["speaker_a"], {"host": VOICE_POOL[0]})
        assert voices["speaker_a"] == VOICE_POOL[0]


class TestVoiceCacheKey:
    def test_varies_by_each_component(self):
        base = voice_cache_key("xtts", "Alpha", "en", 1.0, "hello")
        assert voice_cache_key("f5", "Alpha", "en", 1.0, "hello") != base
        assert voice_cache_key("xtts", "Beta", "en", 1.0, "hello") != base
        assert voice_cache_key("xtts", "Alpha", "pt", 1.0, "hello") != base
        assert voice_cache_key("xtts", "Alpha", "en", 1.1, "hello") != base
        assert voice_cache_key("xtts", "Alpha", "en", 1.0, "bye") != base
        assert voice_cache_key("xtts", "Alpha", "en", 1.0, "hello", "fx1") != base

    def test_stable(self):
        a = voice_cache_key("xtts", "Alpha", "en", 1.0, "hello")
        assert a == voice_cache_key("xtts", "Alpha", "en", 1.0, "hello")

    def test_reference_file_invalidation_on_change(self, tmp_path: Path):
        ref = tmp_path / "ref.wav"
        ref.write_bytes(b"aaaa")
        k1 = voice_cache_key("f5", str(ref), "en", 1.0, "hi")
        ref.write_bytes(b"bbbbbb")  # size change
        os.utime(ref, ns=(1, 2))  # mtime change
        k2 = voice_cache_key("f5", str(ref), "en", 1.0, "hi")
        assert k1 != k2

    def test_speaker_name_vs_existing_file_distinct(self, tmp_path: Path):
        ref = tmp_path / "Alpha"
        ref.write_bytes(b"x")
        as_file = voice_cache_key("e", str(ref), "en", 1.0, "hi")
        as_name = voice_cache_key("e", "Alpha", "en", 1.0, "hi")
        assert as_file != as_name
