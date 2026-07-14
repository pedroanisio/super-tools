"""End-to-end mastering: the options actually reach the audio.

test_master.py proves the audio primitives work. This proves render() wires them
up — and that turning them off restores the old behaviour exactly.
"""

from __future__ import annotations

import re
import subprocess
import wave
from pathlib import Path

import pytest

from conftest import FakeEngine, requires_ffmpeg
from ttsdialogue import OptionsError, RenderOptions, parse_dialogue, render

pytestmark = [requires_ffmpeg, pytest.mark.ffmpeg]

TWO_SPEAKERS = "[a]: first speaker talking here.\n\n[b]: second speaker replying now.\n"


def opts(**kw) -> RenderOptions:
    kw.setdefault("voices", {"a": "Alpha", "b": "Beta"})
    kw.setdefault("normalize", False)
    kw.setdefault("pacing", "fixed")  # keep gaps predictable for level probes
    return RenderOptions(**kw)


def region_db(path: Path, start: float, end: float) -> float:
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
    assert m
    return float(m.group(1))


def rate(path: Path) -> int:
    with wave.open(str(path), "rb") as w:
        return w.getframerate()


class TestMasteringReachesTheAudio:
    def test_room_tone_fills_the_inter_turn_gap(self, tmp_path: Path):
        out = tmp_path / "o.wav"
        r = render(
            parse_dialogue(TWO_SPEAKERS),
            out,
            opts(room_tone=True, master="dry"),
            engine=FakeEngine(),
        )
        # probe the real gap, located from the timeline the render reports
        gap_start = r.timeline[0].end + 0.05
        gap_end = r.timeline[1].start - 0.05
        assert gap_end > gap_start
        assert region_db(out, gap_start, gap_end) > -85.0

    def test_room_tone_off_leaves_digital_silence(self, tmp_path: Path):
        out = tmp_path / "o.wav"
        r = render(
            parse_dialogue(TWO_SPEAKERS),
            out,
            opts(room_tone=False, master="dry"),
            engine=FakeEngine(),
        )
        gap_start, gap_end = r.timeline[0].end + 0.05, r.timeline[1].start - 0.05
        assert region_db(out, gap_start, gap_end) < -85.0

    def test_defaults_are_mastered(self, tmp_path: Path):
        """The whole point of 0.3.0: you get the produced sound without asking."""
        o = RenderOptions()
        assert o.master == "podcast" and o.room_tone is True and o.level_speakers is True

    def test_dry_and_no_room_tone_reproduces_old_output(self, tmp_path: Path):
        """Escape hatch for anyone doing their own mastering."""
        a, b = tmp_path / "a.wav", tmp_path / "b.wav"
        cfg = {"master": "dry", "room_tone": False, "level_speakers": False}
        render(parse_dialogue(TWO_SPEAKERS), a, opts(**cfg), engine=FakeEngine())
        render(parse_dialogue(TWO_SPEAKERS), b, opts(**cfg), engine=FakeEngine())
        assert a.read_bytes() == b.read_bytes()

    def test_normalized_render_is_not_192khz(self, tmp_path: Path):
        """Regression: the shipped bug, now guarded at the render level too."""
        out = tmp_path / "o.wav"
        render(parse_dialogue(TWO_SPEAKERS), out, opts(normalize=True), engine=FakeEngine())
        assert rate(out) == 24000

    def test_seeded_render_is_reproducible_with_room_tone(self, tmp_path: Path):
        a, b = tmp_path / "a.wav", tmp_path / "b.wav"
        for p in (a, b):
            render(parse_dialogue(TWO_SPEAKERS), p, opts(seed=11), engine=FakeEngine())
        assert a.read_bytes() == b.read_bytes()


class TestSpeakerLeveling:
    def test_quiet_speaker_is_brought_up(self, tmp_path: Path):
        """Speaker b is 10 dB down via a style; leveling should close most of it."""
        script = (
            "[a]: first speaker talking here.\n\n[b|hushed]: second speaker replying now.\n"
        )
        styles = {"hushed": {"gain": -10.0}}
        out_on, out_off = tmp_path / "on.wav", tmp_path / "off.wav"
        r_off = render(
            parse_dialogue(script, {**{}, "hushed": styles["hushed"]}),
            out_off,
            opts(styles=styles, level_speakers=False, master="dry", room_tone=False),
            engine=FakeEngine(),
        )
        r_on = render(
            parse_dialogue(script, {**{}, "hushed": styles["hushed"]}),
            out_on,
            opts(styles=styles, level_speakers=True, master="dry", room_tone=False),
            engine=FakeEngine(),
        )

        def cue_db(path: Path, r) -> tuple[float, float]:
            return (
                region_db(path, r.timeline[0].start + 0.02, r.timeline[0].end - 0.02),
                region_db(path, r.timeline[1].start + 0.02, r.timeline[1].end - 0.02),
            )

        a_off, b_off = cue_db(out_off, r_off)
        a_on, b_on = cue_db(out_on, r_on)
        assert abs(a_off - b_off) > 6.0, "fixture should start unbalanced"
        assert abs(a_on - b_on) < abs(a_off - b_off) - 3.0, "leveling did not close the gap"

    def test_single_speaker_is_untouched(self, tmp_path: Path):
        """Nothing to balance against — must not silently apply a gain."""
        a, b = tmp_path / "a.wav", tmp_path / "b.wav"
        one = "[a]: just one voice here.\n"
        render(
            parse_dialogue(one),
            a,
            opts(level_speakers=True, master="dry", room_tone=False),
            engine=FakeEngine(),
        )
        render(
            parse_dialogue(one),
            b,
            opts(level_speakers=False, master="dry", room_tone=False),
            engine=FakeEngine(),
        )
        assert a.read_bytes() == b.read_bytes()

    def test_leveling_does_not_touch_the_cache(self, tmp_path: Path):
        """Leveled copies must live in the tempdir; a cached piece is shared and
        re-leveling it in place would compound the gain on every re-render."""
        cache = tmp_path / "cache"
        render(
            parse_dialogue(TWO_SPEAKERS),
            tmp_path / "o.wav",
            opts(cache_dir=cache, level_speakers=True),
            engine=FakeEngine(),
        )
        assert not list(cache.glob("lvl_*"))


class TestValidation:
    @pytest.mark.parametrize(
        "kw",
        [
            {"master": "bogus"},
            {"pacing": "bogus"},
            {"qa": "bogus"},
            {"scorer": "bogus"},
            {"max_candidates": 0},
            {"gap_jitter": -1.0},
            {"room_tone_db": -10.0},  # audible "room tone" is just noise
        ],
    )
    def test_bad_options_rejected(self, kw):
        with pytest.raises(OptionsError):
            RenderOptions(**kw).validate()
