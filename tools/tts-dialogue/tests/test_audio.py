from __future__ import annotations

from pathlib import Path

import pytest

from conftest import requires_ffmpeg, wav_duration, write_bout_wav, write_wav
from ttsdialogue import audio as A
from ttsdialogue.errors import AudioError, OptionsError

pytestmark = [requires_ffmpeg, pytest.mark.ffmpeg]


class TestSoundShaping:
    def test_detect_segments_finds_calls_and_ignores_padding(self, tmp_path: Path):
        src = write_bout_wav(tmp_path / "laugh.wav", calls=3, call=0.18, tail=0.5)
        segs = A.detect_segments(src)
        assert len(segs) == 3
        # the 0.5s silent tail is not part of any segment
        assert segs[-1][1] < wav_duration(src) - 0.4

    def test_shape_sound_trims_engine_padding(self, tmp_path: Path):
        src = write_bout_wav(tmp_path / "laugh.wav", tail=0.6)
        dst = tmp_path / "shaped.wav"
        A.shape_sound(src, dst)
        # the padding is gone, the calls and their rhythm survive
        assert wav_duration(dst) < wav_duration(src) - 0.5
        assert wav_duration(dst) == pytest.approx(3 * 0.18 + 2 * 0.08, abs=0.05)

    def test_shape_sound_decays_across_the_bout(self, tmp_path: Path):
        src = write_bout_wav(tmp_path / "laugh.wav")
        flat, decayed = tmp_path / "flat.wav", tmp_path / "decayed.wav"
        A.shape_sound(src, flat, gain=(0.0, 0.0))
        A.shape_sound(src, decayed, gain=(0.0, -12.0))
        # same source, same trim — only the ramp differs, so the decayed bout
        # must end up quieter overall
        v_flat, v_decayed = A.measure_mean_volume(flat), A.measure_mean_volume(decayed)
        assert v_flat is not None and v_decayed is not None
        assert v_decayed < v_flat - 2.0

    def test_shape_sound_survives_an_undetectable_source(self, tmp_path: Path):
        """A sound too quiet to segment must still render (flat), not explode."""
        src = write_wav(tmp_path / "whisper.wav", 0.3, amp=0.0005)
        dst = tmp_path / "out.wav"
        A.shape_sound(src, dst, gain=(-3.0, -9.0))
        assert dst.is_file() and wav_duration(dst) > 0

    def test_make_inhale(self, tmp_path: Path):
        p = A.make_inhale(tmp_path, 0.3)
        assert wav_duration(p) == pytest.approx(0.3, abs=0.05)
        assert A.make_inhale(tmp_path, 0.3) == p  # cached


class TestPieces:
    def test_make_silence_duration_and_reuse(self, tmp_path: Path):
        p1 = A.make_silence(tmp_path, 0.5)
        assert wav_duration(p1) == pytest.approx(0.5, abs=0.02)
        mtime = p1.stat().st_mtime_ns
        assert A.make_silence(tmp_path, 0.5) == p1
        assert p1.stat().st_mtime_ns == mtime  # cached, not regenerated

    def test_make_breath(self, tmp_path: Path):
        p = A.make_breath(tmp_path)
        assert wav_duration(p) == pytest.approx(0.45, abs=0.05)

    def test_apply_filter_gain(self, tmp_path: Path):
        src = write_wav(tmp_path / "in.wav", 0.3)
        dst = tmp_path / "out.wav"
        A.apply_filter(src, dst, "volume=-10dB")
        before = A.measure_mean_volume(src)
        after = A.measure_mean_volume(dst)
        assert before is not None and after is not None
        assert after == pytest.approx(before - 10.0, abs=1.0)

    def test_apply_filter_failure_leaves_no_files(self, tmp_path: Path):
        src = write_wav(tmp_path / "in.wav", 0.1)
        dst = tmp_path / "out.wav"
        with pytest.raises(AudioError, match="fx failed"):
            A.apply_filter(src, dst, "definitelynotafilter=1")
        assert not dst.exists()
        assert not list(tmp_path.glob("*.tmp*"))  # atomic temp cleaned up

    def test_convert_to_pipeline_format_resamples(self, tmp_path: Path):
        src = write_wav(tmp_path / "sfx.wav", 0.4, sr=8000)
        dst = tmp_path / "sfx_norm.wav"
        A.convert_to_pipeline_format(src, dst)
        import wave

        with wave.open(str(dst), "rb") as w:
            assert w.getframerate() == 24000
            assert w.getnchannels() == 1

    def test_convert_rms_matching_attenuates_hot_sfx(self, tmp_path: Path):
        src = write_wav(tmp_path / "loud.wav", 0.4, amp=0.9)
        dst = tmp_path / "leveled.wav"
        A.convert_to_pipeline_format(src, dst, target_dbfs=-20.0)
        level = A.measure_mean_volume(dst)
        assert level is not None and level == pytest.approx(-20.0, abs=2.0)


class TestConcat:
    def test_concat_wavs_sums_durations(self, tmp_path: Path):
        a = write_wav(tmp_path / "a.wav", 0.3)
        b = write_wav(tmp_path / "b.wav", 0.2)
        out = tmp_path / "ab.wav"
        A.concat_wavs([a, b], out)
        assert wav_duration(out) == pytest.approx(0.5, abs=0.03)

    def test_concat_declick_sums_durations(self, tmp_path: Path):
        parts = [write_wav(tmp_path / f"p{i}.wav", 0.2) for i in range(3)]
        out = tmp_path / "joined.wav"
        A.concat_parts_declick(parts, out)
        assert wav_duration(out) == pytest.approx(0.6, abs=0.05)

    def test_concat_declick_single_part_copies(self, tmp_path: Path):
        a = write_wav(tmp_path / "a.wav", 0.2)
        out = tmp_path / "one.wav"
        A.concat_parts_declick([a], out)
        assert wav_duration(out) == pytest.approx(0.2, abs=0.01)

    def test_concat_to_output_mp3(self, tmp_path: Path):
        a = write_wav(tmp_path / "a.wav", 0.3)
        out = tmp_path / "final.mp3"
        A.concat_to_output([a], out, normalize=False)
        assert out.is_file() and out.stat().st_size > 500
        assert not list(tmp_path.glob("*.concat.txt"))  # list file removed

    def test_concat_quotes_awkward_paths(self, tmp_path: Path):
        weird = tmp_path / "it's a 'test'"
        weird.mkdir()
        a = write_wav(weird / "a.wav", 0.2)
        out = tmp_path / "out.wav"
        A.concat_to_output([a], out, normalize=False)
        assert wav_duration(out) == pytest.approx(0.2, abs=0.01)

    def test_unsupported_format_rejected(self, tmp_path: Path):
        a = write_wav(tmp_path / "a.wav", 0.1)
        with pytest.raises(OptionsError, match="unsupported output format"):
            A.concat_to_output([a], tmp_path / "out.aiff", normalize=False)


class TestProbeAndCaptions:
    def test_probe_duration(self, tmp_path: Path):
        p = write_wav(tmp_path / "x.wav", 0.7)
        assert A.probe_duration(p) == pytest.approx(0.7, abs=0.02)

    def test_probe_duration_garbage_none(self, tmp_path: Path):
        junk = tmp_path / "junk.wav"
        junk.write_bytes(b"not audio")
        assert A.probe_duration(junk) is None

    @pytest.mark.parametrize(
        ("seconds", "expected"),
        [
            (0.0, "00:00:00,000"),
            (1.5, "00:00:01,500"),
            (0.9999, "00:00:01,000"),  # ms carry
            (3661.25, "01:01:01,250"),
            (-1.0, "00:00:00,000"),  # clamped
        ],
    )
    def test_fmt_ts(self, seconds: float, expected: str):
        assert A.fmt_ts(seconds) == expected

    def test_write_srt(self, tmp_path: Path):
        out = tmp_path / "c.srt"
        A.write_captions(out, [(0.0, 1.0, "host", "Hello."), (1.2, 2.0, "guest", "Hi.")])
        text = out.read_text()
        assert "1\n00:00:00,000 --> 00:00:01,000\n[host] Hello." in text
        assert "2\n" in text

    def test_write_vtt(self, tmp_path: Path):
        out = tmp_path / "c.vtt"
        A.write_captions(out, [(0.0, 1.0, "host", "Hello.")])
        text = out.read_text()
        assert text.startswith("WEBVTT")
        assert "00:00:00.000 --> 00:00:01.000" in text  # dot separator

    def test_bad_caption_suffix(self, tmp_path: Path):
        with pytest.raises(OptionsError, match=r"\.srt or \.vtt"):
            A.write_captions(tmp_path / "c.txt", [])
