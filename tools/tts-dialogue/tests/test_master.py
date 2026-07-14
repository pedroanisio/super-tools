"""Mastering: room tone, the shared voice bus, and loudness.

These assert on the SAMPLES, not on the filter strings — a test that only
checked we passed `-af loudnorm` would have happily shipped the 192 kHz bug
these tests exist to catch.
"""

from __future__ import annotations

import re
import subprocess
import wave
from pathlib import Path

import pytest

from conftest import requires_ffmpeg, write_wav
from ttsdialogue import audio as A
from ttsdialogue.errors import OptionsError

pytestmark = [requires_ffmpeg, pytest.mark.ffmpeg]


# ── measurement helpers ──────────────────────────────────────────────────────
def sample_rate(path: Path) -> int:
    with wave.open(str(path), "rb") as w:
        return w.getframerate()


def region_db(path: Path, start: float, end: float) -> float:
    """Mean level (dBFS) of one time slice — how we look *inside* a gap."""
    proc = subprocess.run(
        [
            "ffmpeg",
            "-i",
            str(path),
            "-af",
            f"atrim={start}:{end},volumedetect",
            "-f",
            "null",
            "-",
        ],
        capture_output=True,
        text=True,
    )
    m = re.search(r"mean_volume:\s*(-?[\d.]+)", proc.stderr)
    assert m, f"no volumedetect output for {path}"
    return float(m.group(1))


def integrated_lufs(path: Path) -> float:
    proc = subprocess.run(
        ["ffmpeg", "-i", str(path), "-af", "ebur128=framelog=quiet", "-f", "null", "-"],
        capture_output=True,
        text=True,
    )
    m = re.findall(r"I:\s*(-?[\d.]+)\s*LUFS", proc.stderr)
    assert m, f"no ebur128 summary for {path}"
    return float(m[-1])


@pytest.fixture
def program(tmp_path: Path) -> list[Path]:
    """Two 'turns' with a 0.4s pacing silence between them — a mini episode."""
    return [
        write_wav(tmp_path / "t1.wav", 0.5, freq=220),
        A.make_silence(tmp_path, 0.4),
        write_wav(tmp_path / "t2.wav", 0.5, freq=330),
    ]


GAP = (0.55, 0.85)  # safely inside the silence, away from the joins


class TestPipelineRateRegression:
    """Regression: loudnorm upsamples to 192 kHz internally and never comes back
    down, so every normalized .wav shipped at 192 kHz — 8x too big, off-rate."""

    def test_normalized_output_stays_at_pipeline_rate(self, program, tmp_path: Path):
        out = tmp_path / "norm.wav"
        A.concat_to_output(program, out, normalize=True)
        assert sample_rate(out) == 24000

    def test_unnormalized_output_stays_at_pipeline_rate(self, program, tmp_path: Path):
        out = tmp_path / "plain.wav"
        A.concat_to_output(program, out, normalize=False)
        assert sample_rate(out) == 24000

    def test_mp3_is_not_upsampled(self, program, tmp_path: Path):
        """192 kbps is illegal for 24 kHz MPEG-2, so ffmpeg silently resampled the
        program to 48 kHz to honor it. Voice settings must preserve the rate."""
        out = tmp_path / "voice.mp3"
        A.concat_to_output(program, out, normalize=True)
        proc = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "stream=sample_rate",
                "-of",
                "csv=p=0",
                str(out),
            ],
            capture_output=True,
            text=True,
        )
        assert proc.stdout.strip() == "24000"


class TestRoomTone:
    def test_gaps_are_digital_black_without_it(self, program, tmp_path: Path):
        """The status quo this feature exists to fix: -91 dBFS between turns."""
        out = tmp_path / "dry.wav"
        A.concat_to_output(program, out, normalize=False)
        assert region_db(out, *GAP) < -85.0

    def test_bed_fills_the_gaps(self, program, tmp_path: Path):
        out = tmp_path / "bed.wav"
        A.concat_to_output(program, out, normalize=False, room_tone_db=-57.0)
        level = region_db(out, *GAP)
        assert level > -85.0, "the gap is still digital silence"
        assert level == pytest.approx(-57.0, abs=3.0), "bed is nowhere near its target"

    def test_bed_runs_under_the_speech_too(self, program, tmp_path: Path):
        """A bed that only filled the gaps would gate on and off — the very
        artifact we are removing. It must be continuous."""
        out = tmp_path / "bed.wav"
        A.concat_to_output(program, out, normalize=False, room_tone_db=-57.0)
        assert A.probe_duration(out) == pytest.approx(1.4, abs=0.05)

    def test_bed_does_not_extend_the_program(self, program, tmp_path: Path):
        """anoisesrc is an infinite source; amix must end with the program."""
        dry, wet = tmp_path / "d.wav", tmp_path / "w.wav"
        A.concat_to_output(program, dry, normalize=False)
        A.concat_to_output(program, wet, normalize=False, room_tone_db=-57.0)
        assert A.probe_duration(wet) == pytest.approx(A.probe_duration(dry), abs=0.02)

    def test_bed_is_deterministic_under_a_seed(self, program, tmp_path: Path):
        a, b = tmp_path / "a.wav", tmp_path / "b.wav"
        A.concat_to_output(program, a, normalize=False, room_tone_db=-57.0, seed=7)
        A.concat_to_output(program, b, normalize=False, room_tone_db=-57.0, seed=7)
        assert a.read_bytes() == b.read_bytes()

    def test_different_seeds_give_different_beds(self, program, tmp_path: Path):
        a, b = tmp_path / "a.wav", tmp_path / "b.wav"
        A.concat_to_output(program, a, normalize=False, room_tone_db=-57.0, seed=7)
        A.concat_to_output(program, b, normalize=False, room_tone_db=-57.0, seed=8)
        assert a.read_bytes() != b.read_bytes()


class TestMasterBus:
    def test_dry_master_is_the_old_behaviour(self, program, tmp_path: Path):
        """Regression guard: master='dry' with no bed must be byte-identical to
        what the library produced before any of this existed."""
        a, b = tmp_path / "a.wav", tmp_path / "b.wav"
        A.concat_to_output(program, a, normalize=False)
        A.concat_to_output(program, b, normalize=False, master="dry")
        assert a.read_bytes() == b.read_bytes()

    def test_podcast_master_changes_the_audio(self, program, tmp_path: Path):
        dry, wet = tmp_path / "d.wav", tmp_path / "w.wav"
        A.concat_to_output(program, dry, normalize=False, master="dry")
        A.concat_to_output(program, wet, normalize=False, master="podcast")
        assert dry.read_bytes() != wet.read_bytes()

    def test_podcast_master_adds_only_a_bounded_decay_tail(self, program, tmp_path: Path):
        """The reflections append their longest tap (~29 ms) to the end — a room
        doesn't stop dead at the last word. What matters is that it is bounded and
        lands only at the TAIL: no cue start shifts, so captions stay aligned."""
        dry, wet = tmp_path / "d.wav", tmp_path / "w.wav"
        A.concat_to_output(program, dry, normalize=False, master="dry")
        A.concat_to_output(program, wet, normalize=False, master="podcast")
        grew = A.probe_duration(wet) - A.probe_duration(dry)
        assert 0 <= grew <= A.REFLECTION_TAIL + 0.005

    def test_reflections_do_not_shift_the_timeline(self, program, tmp_path: Path):
        """The second turn must still start where it started — a filter that
        delayed the body (rather than appending a tail) would desync every cue."""
        dry, wet = tmp_path / "d.wav", tmp_path / "w.wav"
        A.concat_to_output(program, dry, normalize=False, master="dry")
        A.concat_to_output(program, wet, normalize=False, master="podcast")
        # turn 2 starts at 0.9s; sample just inside it in both renders
        assert region_db(wet, 0.92, 1.30) == pytest.approx(
            region_db(dry, 0.92, 1.30), abs=2.0
        )

    def test_reflections_decay_into_the_gap(self, program, tmp_path: Path):
        """The point of a bus reverb: one turn's tail bleeds into the silence
        after it, which is what glues the edit."""
        dry, wet = tmp_path / "d.wav", tmp_path / "w.wav"
        A.concat_to_output(program, dry, normalize=False, master="dry")
        A.concat_to_output(program, wet, normalize=False, master="podcast")
        # just after the first turn ends (0.5s), before the bed would matter
        assert region_db(wet, 0.50, 0.56) > region_db(dry, 0.50, 0.56) + 1.0

    def test_unknown_master_is_rejected(self, program, tmp_path: Path):
        with pytest.raises(OptionsError, match="master"):
            A.concat_to_output(program, tmp_path / "x.wav", normalize=False, master="bogus")


class TestLoudness:
    def test_two_pass_loudnorm_hits_the_target(self, program, tmp_path: Path):
        out = tmp_path / "norm.wav"
        A.concat_to_output(program, out, normalize=True)
        assert integrated_lufs(out) == pytest.approx(-16.0, abs=1.5)

    def test_loudnorm_composes_with_the_full_master(self, program, tmp_path: Path):
        out = tmp_path / "full.wav"
        A.concat_to_output(
            program, out, normalize=True, master="podcast", room_tone_db=-57.0, seed=3
        )
        assert sample_rate(out) == 24000
        assert integrated_lufs(out) == pytest.approx(-16.0, abs=1.5)
        assert region_db(out, *GAP) > -85.0  # bed survived the master chain
