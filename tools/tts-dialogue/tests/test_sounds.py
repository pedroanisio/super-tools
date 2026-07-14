from __future__ import annotations

from pathlib import Path

from ttsdialogue.sounds import NONVERBAL, scan_sfx_dir, sound_shape, voiced_sound


class TestVoicedSound:
    def test_variant_rotation(self):
        spec = NONVERBAL["laugh"]
        assert spec is not None
        n = len(spec["variants"])
        texts = [voiced_sound("laugh", i)[0] for i in range(n + 1)]  # type: ignore[index]
        assert texts[0] != texts[1]
        assert texts[n] == texts[0]  # wraps

    def test_fx_spec_complete(self):
        _, fx = voiced_sound("sigh", 0)  # type: ignore[misc]
        assert set(fx) == {"speed", "pitch", "gain", "filters", "punct"}
        assert fx["punct"] is None

    def test_breath_is_procedural(self):
        assert voiced_sound("breath", 0) is None

    def test_unknown_is_none(self):
        assert voiced_sound("kazoo", 0) is None


class TestSoundShape:
    def test_exhaled_sounds_decay_and_breathe(self):
        shape = sound_shape("laugh")
        assert shape is not None
        # a bout falls in both pitch and level across its calls...
        assert shape.pitch[1] < shape.pitch[0]
        assert shape.gain[1] < shape.gain[0]
        assert shape.inhale > 0  # ...and closes with an in-breath

    def test_sigh_decays_without_inhale(self):
        shape = sound_shape("sigh")
        assert shape is not None
        assert shape.gain[1] < shape.gain[0]
        assert shape.inhale == 0.0  # a sigh IS the exhalation

    def test_flat_sounds_stay_flat(self):
        # gasp is an inhalation, hmm a closed-mouth murmur: no bout to decay
        for name in ("gasp", "hmm", "cough"):
            shape = sound_shape(name)
            assert shape is not None
            assert shape.pitch[0] == shape.pitch[1]
            assert shape.gain[0] == shape.gain[1]
            assert shape.inhale == 0.0

    def test_none_for_procedural_and_unknown(self):
        assert sound_shape("breath") is None
        assert sound_shape("kazoo") is None

    def test_fingerprint_separates_shapes(self):
        laugh, chuckle = sound_shape("laugh"), sound_shape("chuckle")
        assert laugh is not None and chuckle is not None
        assert laugh.fingerprint != chuckle.fingerprint
        assert laugh.fingerprint == sound_shape("laugh").fingerprint  # stable


class TestScanSfxDir:
    def test_variants_group_under_base_name(self, tmp_path: Path):
        for name in ("laugh.wav", "laugh_1.wav", "laugh-2.mp3", "sigh.ogg"):
            (tmp_path / name).write_bytes(b"x")
        lib = scan_sfx_dir(tmp_path)
        assert sorted(lib) == ["laugh", "sigh"]
        assert len(lib["laugh"]) == 3

    def test_non_audio_and_dirs_ignored(self, tmp_path: Path):
        (tmp_path / "notes.txt").write_text("x")
        (tmp_path / "laugh.wav").write_bytes(b"x")
        (tmp_path / "cough.wav").mkdir()  # a directory with an audio name
        lib = scan_sfx_dir(tmp_path)
        assert sorted(lib) == ["laugh"]

    def test_missing_dir_is_empty(self, tmp_path: Path):
        assert scan_sfx_dir(tmp_path / "absent") == {}
        assert scan_sfx_dir(None) == {}

    def test_case_insensitive_names(self, tmp_path: Path):
        (tmp_path / "Laugh_1.WAV").write_bytes(b"x")
        assert list(scan_sfx_dir(tmp_path)) == ["laugh"]
