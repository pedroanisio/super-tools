from __future__ import annotations

import importlib.util
import math
import shutil
import struct
import sys
import threading
import time
import types
import wave
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any, ClassVar

import pytest

from conftest import SR, requires_ffmpeg, write_bout_wav, write_wav
from ttsdialogue import qa
from ttsdialogue.errors import DependencyError, OptionsError
from ttsdialogue.qa import (
    AsrScorer,
    DurationScorer,
    Scorer,
    check_part,
    make_scorer,
    register_scorer,
    wer,
)

HAS_WHISPER = importlib.util.find_spec("faster_whisper") is not None

# 32 latin chars ≈ 2.0 s of speech at the 16 chars/sec baseline — the "normal"
# take every false-positive regression below is measured against.
TEXT32 = "Welcome back to the show, folks."


def sculpt(
    path: Path,
    spans: Sequence[tuple[str, float]],
    amp: float = 0.3,
    sr: int = SR,
) -> Path:
    """Build a wav from alternating ("tone"|"silence", seconds) spans.

    conftest's write_wav covers a single continuous tone; the artifacts this
    module hunts (babble tails, silence padding) need internal structure.
    """
    frames = bytearray()
    for kind, secs in spans:
        n = int(secs * sr)
        if kind == "tone":
            for i in range(n):
                v = int(amp * 32767 * math.sin(2 * math.pi * 300 * i / sr))
                frames += struct.pack("<h", v)
        else:
            frames += b"\x00\x00" * n
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(bytes(frames))
    return path


def tone(
    seconds: float, amp: float = 0.3, freq: float = 300.0, sr: int = SR
) -> list[float]:
    """Float samples in [-1, 1]. ``amp > 1`` drives the signal into the rails."""
    return [amp * math.sin(2 * math.pi * freq * i / sr) for i in range(int(seconds * sr))]


def hush(seconds: float, sr: int = SR) -> list[float]:
    return [0.0] * int(seconds * sr)


def write_pcm(path: Path, samples: Sequence[float], width: int, sr: int = SR) -> Path:
    """Write float samples at a given sample width, clamping at full scale.

    ``width=2`` takes qa's stdlib path; ``width=3`` is undecodable by ``wave``
    and forces the ffmpeg fallback — so the SAME signal can be pushed through
    both decode paths and the results compared.
    """
    full = float(2 ** (8 * width - 1) - 1)
    frames = bytearray()
    for s in samples:
        v = int(max(-1.0, min(1.0, s)) * full)
        frames += v.to_bytes(width, "little", signed=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(width)
        w.setframerate(sr)
        w.writeframes(bytes(frames))
    return path


class TestWer:
    def test_identical_is_zero(self):
        assert wer("hello world", "hello world") == 0.0

    def test_case_insensitive(self):
        assert wer("Hello World", "hello world") == 0.0

    def test_punctuation_ignored(self):
        assert wer("Hello, world! Isn't it?", "hello world isnt it") == 0.0

    def test_acronym_dotted_form_is_not_an_error(self):
        # script.normalize_acronyms feeds the engine "A.I."; whisper writes "AI".
        # Naive tokenizing would score the library's own spelling as 100% wrong.
        assert wer("A.I. is transforming search.", "AI is transforming search") == 0.0

    def test_acronym_plural(self):
        assert wer("We ship A.P.I.s daily", "we ship APIs daily") == 0.0

    def test_substitution(self):
        assert wer("the cat sat down", "the dog sat down") == 0.25

    def test_deletion(self):
        assert wer("the cat sat down", "the cat down") == 0.25

    def test_insertion(self):
        assert wer("the cat sat", "the big cat sat") == pytest.approx(1 / 3)

    def test_completely_wrong_can_exceed_one(self):
        assert wer("one two", "alpha beta gamma delta") > 1.0

    def test_whitespace_collapsed(self):
        assert wer("  hello \n\t  world  ", "hello world") == 0.0

    def test_both_empty(self):
        assert wer("", "") == 0.0

    def test_empty_reference_counts_hypothesis_words(self):
        assert wer("", "two words") == 2.0

    def test_empty_hypothesis_is_total_loss(self):
        assert wer("three words here", "") == 1.0

    def test_punctuation_only_is_empty(self):
        assert wer("...", "!!!") == 0.0

    def test_unicode_preserved(self):
        assert wer("Olá, mundo!", "olá mundo") == 0.0
        assert wer("Olá mundo", "ola mundo") == 0.5  # accents are content, not noise

    def test_digits_kept(self):
        assert wer("in 2024 we shipped", "in 2024 we shipped") == 0.0

    def test_never_negative(self):
        assert wer("a b c", "x y z") >= 0.0

    def test_cjk_is_scored_per_character(self):
        # Chinese has no word spaces: whitespace tokenizing makes the whole line
        # ONE token, so every take scores exactly 0.0 or 1.0 and the ASR scorer
        # can no longer rank them. Score CJK per character instead.
        ref = "你好世界这是一个测试"  # 10 characters
        assert wer(ref, ref) == 0.0
        assert wer(ref, "你好世界这是一测试") == pytest.approx(0.1)  # one dropped
        assert wer(ref, "你好世界这是二个测试") == pytest.approx(0.1)  # one wrong
        assert wer(ref, "完全不同的句子内容") == pytest.approx(1.0)

    def test_cjk_degrades_monotonically(self):
        ref = "今天天气很好我们出发吧"
        near = wer(ref, "今天天气很好我们出发")
        far = wer(ref, "今天天气")
        assert 0.0 < near < far < 1.0

    def test_mixed_cjk_and_latin(self):
        assert wer("我们用 A.I. 工作", "我们用 AI 工作") == 0.0

    def test_japanese_kana(self):
        assert wer("こんにちは世界", "こんにちは世界") == 0.0
        assert wer("こんにちは世界", "こんにちは") > 0.0

    def test_none_is_treated_as_empty(self):
        assert wer(None, None) == 0.0  # type: ignore[arg-type]
        assert wer(None, "a b") == 2.0  # type: ignore[arg-type]


class TestCheckPartClean:
    """Regression suite: a flagged part costs a re-synthesis, so normal audio
    must come back clean."""

    def test_normal_take_is_clean(self, tmp_path: Path):
        wav = write_wav(tmp_path / "ok.wav", 2.0)
        assert check_part(wav, TEXT32) == []

    def test_loud_but_unclipped_take_is_clean(self, tmp_path: Path):
        wav = write_wav(tmp_path / "loud.wav", 2.0, amp=0.9)
        assert check_part(wav, TEXT32) == []

    def test_engine_padded_bout_is_clean(self, tmp_path: Path):
        # calls + gaps + a long silent tail: what a real laugh take looks like.
        wav = write_bout_wav(tmp_path / "laugh.wav")
        assert check_part(wav, "Ha ha ha!") == []

    def test_short_line_is_clean(self, tmp_path: Path):
        wav = write_wav(tmp_path / "hi.wav", 0.55)
        assert check_part(wav, "Hi.") == []

    def test_cjk_is_not_too_long(self, tmp_path: Path):
        # One hanzi is a syllable — under latin char/sec rates a normal Chinese
        # take reads as runaway babble.
        wav = write_wav(tmp_path / "zh.wav", 5.0)
        assert check_part(wav, "你好世界这是一个测试句子今天天气很好我们出发吧") == []

    def test_ema_keeps_a_normal_take_clean(self, tmp_path: Path):
        wav = write_wav(tmp_path / "ok.wav", 2.0)
        assert check_part(wav, TEXT32, secs_per_char=0.0625) == []

    def test_trailing_padding_is_not_trailing_noise(self, tmp_path: Path):
        wav = sculpt(tmp_path / "pad.wav", [("tone", 2.0), ("silence", 0.6)])
        assert "trailing-noise" not in check_part(wav, TEXT32)

    def test_natural_pause_is_not_trailing_noise(self, tmp_path: Path):
        wav = sculpt(
            tmp_path / "pause.wav",
            [("tone", 1.0), ("silence", 0.35), ("tone", 1.0), ("silence", 0.4)],
        )
        assert "trailing-noise" not in check_part(wav, TEXT32)


class TestCheckPartFlags:
    def test_missing_file(self, tmp_path: Path):
        assert check_part(tmp_path / "nope.wav", TEXT32) == ["empty"]

    def test_all_silence(self, tmp_path: Path):
        wav = sculpt(tmp_path / "quiet.wav", [("silence", 2.0)])
        assert check_part(wav, TEXT32) == ["empty"]

    def test_zero_length_wav(self, tmp_path: Path):
        wav = sculpt(tmp_path / "nil.wav", [])
        assert check_part(wav, TEXT32) == ["empty"]

    def test_clipping(self, tmp_path: Path):
        wav = write_wav(tmp_path / "clip.wav", 2.0, amp=0.999)
        assert check_part(wav, TEXT32) == ["clipping"]

    def test_truncated_take_is_too_short(self, tmp_path: Path):
        wav = write_wav(tmp_path / "trunc.wav", 0.3)
        assert "too-short" in check_part(wav, TEXT32)

    def test_runaway_take_is_too_long(self, tmp_path: Path):
        wav = write_wav(tmp_path / "babble.wav", 9.0)
        assert "too-long" in check_part(wav, "Hi.")

    def test_mostly_silence(self, tmp_path: Path):
        wav = sculpt(tmp_path / "sparse.wav", [("tone", 0.4), ("silence", 3.0)])
        assert check_part(wav, "Hi") == ["silence-ratio"]

    def test_trailing_noise(self, tmp_path: Path):
        # speech, a long gap, then the classic XTTS babble burst.
        wav = sculpt(
            tmp_path / "tail.wav",
            [("tone", 2.0), ("silence", 1.2), ("tone", 0.6)],
        )
        assert "trailing-noise" in check_part(wav, TEXT32)

    def test_flags_are_short_unique_strings(self, tmp_path: Path):
        wav = sculpt(tmp_path / "bad.wav", [("tone", 0.2), ("silence", 4.0)], amp=0.999)
        flags = check_part(wav, TEXT32)
        assert len(flags) >= 2
        assert len(set(flags)) == len(flags)
        assert all(f and f == f.strip() and " " not in f for f in flags)


class TestCheckPartExpectation:
    def test_speed_scales_the_bounds(self, tmp_path: Path):
        wav = write_wav(tmp_path / "x.wav", 4.0)
        assert check_part(wav, TEXT32, 1.0) == []
        assert "too-long" in check_part(wav, TEXT32, 2.0)  # half the text-time budget

    def test_zero_speed_does_not_crash(self, tmp_path: Path):
        wav = write_wav(tmp_path / "x.wav", 2.0)
        assert check_part(wav, TEXT32, 0.0) == check_part(wav, TEXT32, 1.0)

    def test_negative_speed_does_not_crash(self, tmp_path: Path):
        wav = write_wav(tmp_path / "x.wav", 2.0)
        assert check_part(wav, TEXT32, -3.0) == []

    def test_ema_tightens_bounds(self, tmp_path: Path):
        wav = write_wav(tmp_path / "slow.wav", 5.0)
        assert check_part(wav, TEXT32) == []  # inside the wide default bounds
        assert "too-long" in check_part(wav, TEXT32, secs_per_char=0.0625)

    def test_nonpositive_ema_is_ignored(self, tmp_path: Path):
        wav = write_wav(tmp_path / "slow.wav", 5.0)
        assert check_part(wav, TEXT32, secs_per_char=0.0) == []
        assert check_part(wav, TEXT32, secs_per_char=-1.0) == []

    def test_empty_text_skips_duration_checks(self, tmp_path: Path):
        wav = write_wav(tmp_path / "x.wav", 6.0)
        assert check_part(wav, "") == []
        assert check_part(wav, "   ") == []

    def test_none_text_does_not_crash(self, tmp_path: Path):
        wav = write_wav(tmp_path / "x.wav", 2.0)
        assert check_part(wav, None) == []  # type: ignore[arg-type]

    def test_punctuation_only_text_skips_duration_checks(self, tmp_path: Path):
        wav = write_wav(tmp_path / "x.wav", 6.0)
        assert check_part(wav, "...") == []

    def test_infinite_speed_is_ignored(self, tmp_path: Path):
        # speed=inf collapses the bounds to (0, slack); every real take then
        # reads as "too-long". A nonsense speed must degrade to the default.
        wav = write_wav(tmp_path / "x.wav", 2.0)
        assert check_part(wav, TEXT32, math.inf) == []

    def test_nan_speed_is_ignored(self, tmp_path: Path):
        wav = write_wav(tmp_path / "x.wav", 2.0)
        assert check_part(wav, TEXT32, math.nan) == []

    def test_nonfinite_ema_is_ignored(self, tmp_path: Path):
        # secs_per_char=inf makes the expected duration infinite, so a perfectly
        # good take reads as "too-short".
        wav = write_wav(tmp_path / "x.wav", 2.0)
        assert check_part(wav, TEXT32, secs_per_char=math.inf) == []
        assert check_part(wav, TEXT32, secs_per_char=math.nan) == []


class TestTrailingNoise:
    """Babble tails: the flag most prone to both false negatives and positives."""

    def test_single_burst_tail(self, tmp_path: Path):
        wav = write_pcm(tmp_path / "t.wav", tone(2.0) + hush(1.2) + tone(0.6), width=2)
        assert "trailing-noise" in check_part(wav, TEXT32)

    def test_multi_burst_tail(self, tmp_path: Path):
        # Engines rarely emit the tail as ONE burst — it stutters out in pieces.
        # Comparing only the last two segments looks at a 0.1 s intra-tail gap
        # and sees nothing wrong.
        wav = write_pcm(
            tmp_path / "t.wav",
            tone(2.0) + hush(1.2) + tone(0.5) + hush(0.1) + tone(0.4),
            width=2,
        )
        assert "trailing-noise" in check_part(wav, TEXT32)

    def test_long_pause_before_more_speech_is_not_noise(self, tmp_path: Path):
        # A drawn-out beat mid-part, then the rest of the line. The content after
        # the gap is the MAJORITY of the speech — that is a clause, not babble.
        wav = write_pcm(tmp_path / "p.wav", tone(1.5) + hush(0.9) + tone(2.5), width=2)
        assert "trailing-noise" not in check_part(wav, f"Well... {TEXT32} {TEXT32}")

    def test_tail_after_the_last_of_several_pauses(self, tmp_path: Path):
        wav = write_pcm(
            tmp_path / "t.wav",
            tone(2.0) + hush(0.9) + tone(2.5) + hush(0.9) + tone(0.3),
            width=2,
        )
        assert "trailing-noise" in check_part(wav, f"{TEXT32} {TEXT32}")

    def test_leading_burst_is_not_trailing_noise(self, tmp_path: Path):
        wav = write_pcm(tmp_path / "l.wav", tone(0.3) + hush(1.2) + tone(2.0), width=2)
        assert "trailing-noise" not in check_part(wav, TEXT32)

    def test_tick_below_the_minimum_is_not_a_tail(self, tmp_path: Path):
        wav = write_pcm(tmp_path / "k.wav", tone(2.0) + hush(1.2) + tone(0.1), width=2)
        assert "trailing-noise" not in check_part(wav, TEXT32)

    def test_gap_below_the_threshold_is_not_a_tail(self, tmp_path: Path):
        wav = write_pcm(tmp_path / "g.wav", tone(2.0) + hush(0.5) + tone(0.6), width=2)
        assert "trailing-noise" not in check_part(wav, TEXT32)


class TestSilenceFloor:
    """The audibility gate: an absolute -45 dBFS noise floor, raised to 2% of the
    part's own peak so a hot take's low-level tail is not mistaken for speech."""

    def test_quiet_but_audible_take_is_clean(self, tmp_path: Path):
        wav = write_wav(tmp_path / "q.wav", 2.0, amp=0.0316)  # -30 dBFS
        assert check_part(wav, TEXT32) == []

    def test_inaudible_take_is_empty(self, tmp_path: Path):
        wav = write_wav(tmp_path / "n.wav", 2.0, amp=0.002)  # -54 dBFS
        assert check_part(wav, TEXT32) == ["empty"]

    def test_low_level_tail_is_gated_against_the_peak(self, tmp_path: Path):
        # A tail 36 dB under the take is room tone, not a second utterance — it
        # sits above the absolute floor but below 2% of this part's own peak.
        wav = write_pcm(
            tmp_path / "t.wav", tone(2.0, 0.8) + hush(1.2) + tone(0.6, 0.012), width=2
        )
        assert check_part(wav, TEXT32) == []


class TestCheckPartRobustness:
    """check_part documents that it NEVER raises: it is called per take, inside
    the render loop, and a crash there loses the whole program."""

    def test_nul_byte_in_path(self, tmp_path: Path):
        assert check_part(Path("bad\x00path.wav"), TEXT32) == ["empty"]

    def test_directory_instead_of_file(self, tmp_path: Path):
        assert check_part(tmp_path, TEXT32) == ["empty"]

    def test_empty_file(self, tmp_path: Path):
        p = tmp_path / "zero.wav"
        p.write_bytes(b"")
        assert check_part(p, TEXT32) == ["empty"]

    def test_truncated_wav_header(self, tmp_path: Path):
        p = tmp_path / "cut.wav"
        p.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt ")
        assert check_part(p, TEXT32) == ["empty"]

    def test_is_idempotent(self, tmp_path: Path):
        wav = write_pcm(tmp_path / "i.wav", tone(2.0) + hush(1.2) + tone(0.6), width=2)
        first = check_part(wav, TEXT32)
        assert first == check_part(wav, TEXT32) == check_part(wav, TEXT32)


class TestCheckPartFallback:
    """Non-s16 wavs are decoded by ffmpeg instead of stdlib ``wave``."""

    pytestmark: ClassVar[list[pytest.MarkDecorator]] = [
        requires_ffmpeg,
        pytest.mark.ffmpeg,
    ]

    def test_8bit_wav_is_analyzed_via_ffmpeg(self, tmp_path: Path):
        wav = tmp_path / "u8.wav"
        frames = bytearray()
        for i in range(int(2.0 * SR)):
            frames.append(int(128 + 100 * math.sin(2 * math.pi * 300 * i / SR)))
        with wave.open(str(wav), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(1)
            w.setframerate(SR)
            w.writeframes(bytes(frames))
        assert check_part(wav, TEXT32) == []

    def test_undecodable_file_is_empty(self, tmp_path: Path):
        junk = tmp_path / "junk.wav"
        junk.write_bytes(b"not a wav at all")
        assert check_part(junk, TEXT32) == ["empty"]

    def test_clipping_is_detected_through_the_fallback(self, tmp_path: Path):
        # The fallback used to be sample-blind, so a take driven into the rails
        # was rejected as s16 and waved through in every other format.
        sig = tone(2.0, amp=1.6)  # 4 dB into the rails: a hard-clipped square
        assert check_part(write_pcm(tmp_path / "c16.wav", sig, width=2), TEXT32) == [
            "clipping"
        ]
        assert check_part(write_pcm(tmp_path / "c24.wav", sig, width=3), TEXT32) == [
            "clipping"
        ]

    def test_both_decode_paths_agree(self, tmp_path: Path):
        sig = tone(2.0, 0.5) + hush(1.0) + tone(0.5, 0.5)
        s16 = check_part(write_pcm(tmp_path / "a16.wav", sig, width=2), TEXT32)
        s24 = check_part(write_pcm(tmp_path / "a24.wav", sig, width=3), TEXT32)
        assert s16 == s24 == ["trailing-noise"]

    def test_fallback_uses_the_relative_floor_too(self, tmp_path: Path):
        sig = tone(2.0, 0.8) + hush(1.2) + tone(0.6, 0.012)
        assert check_part(write_pcm(tmp_path / "q24.wav", sig, width=3), TEXT32) == []

    def test_ffmpeg_absent_does_not_raise(self, tmp_path: Path, monkeypatch: Any):
        # ffprobe present, ffmpeg gone: the old fallback shelled out to ffmpeg
        # with no guard and blew up with FileNotFoundError inside the render loop.
        ffprobe = shutil.which("ffprobe")
        assert ffprobe
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        (bin_dir / "ffprobe").symlink_to(ffprobe)
        wav = write_pcm(tmp_path / "q.wav", tone(2.0), width=3)
        monkeypatch.setenv("PATH", str(bin_dir))
        assert check_part(wav, TEXT32) == ["empty"]


class TestDurationScorer:
    def test_is_a_scorer(self):
        assert isinstance(DurationScorer(), Scorer)

    def test_prefers_the_take_matching_the_text(self, tmp_path: Path):
        takes = {
            "short": write_wav(tmp_path / "s.wav", 0.5),
            "right": write_wav(tmp_path / "r.wav", 2.0),
            "long": write_wav(tmp_path / "l.wav", 6.0),
        }
        s = DurationScorer()
        best = max(takes, key=lambda k: s.score(takes[k], TEXT32, "en"))
        assert best == "right"

    def test_higher_is_better(self, tmp_path: Path):
        s = DurationScorer()
        good = s.score(write_wav(tmp_path / "g.wav", 2.0), TEXT32, "en")
        meh = s.score(write_wav(tmp_path / "m.wav", 3.0), TEXT32, "en")
        assert good > meh

    def test_flagged_take_is_heavily_penalized(self, tmp_path: Path):
        s = DurationScorer()
        clean = s.score(write_wav(tmp_path / "c.wav", 2.0), TEXT32, "en")
        clipped = s.score(write_wav(tmp_path / "k.wav", 2.0, amp=0.999), TEXT32, "en")
        assert clean - clipped > 5.0

    def test_deterministic(self, tmp_path: Path):
        wav = write_wav(tmp_path / "d.wav", 2.0)
        s = DurationScorer()
        assert s.score(wav, TEXT32, "en") == s.score(wav, TEXT32, "en")

    def test_missing_file_scores_last(self, tmp_path: Path):
        s = DurationScorer()
        gone = s.score(tmp_path / "gone.wav", TEXT32, "en")
        ok = s.score(write_wav(tmp_path / "o.wav", 2.0), TEXT32, "en")
        assert gone < -100.0 < ok

    def test_speed_aware(self, tmp_path: Path):
        fast = DurationScorer(speed=2.0)
        takes = [write_wav(tmp_path / "a.wav", 1.0), write_wav(tmp_path / "b.wav", 2.0)]
        assert fast.score(takes[0], TEXT32, "en") > fast.score(takes[1], TEXT32, "en")

    def test_empty_text_does_not_crash(self, tmp_path: Path):
        s = DurationScorer()
        assert s.score(write_wav(tmp_path / "e.wav", 1.0), "", "en") <= 0.0

    def test_unmodelable_text_ties_all_takes(self, tmp_path: Path):
        # "..." carries no speech chars, so there is no expected duration. The
        # scorer must abstain, not quietly rank by |audible - 0| and hand the
        # win to whichever take is SHORTEST.
        s = DurationScorer()
        short = s.score(write_wav(tmp_path / "a.wav", 0.5), "...", "en")
        long_ = s.score(write_wav(tmp_path / "b.wav", 3.0), "...", "en")
        assert short == long_ == 0.0

    def test_unmodelable_text_still_penalizes_flags(self, tmp_path: Path):
        s = DurationScorer()
        clean = s.score(write_wav(tmp_path / "c.wav", 1.0), "...", "en")
        clipped = s.score(write_wav(tmp_path / "k.wav", 1.0, amp=0.999), "...", "en")
        assert clean == 0.0
        assert clipped < clean

    def test_score_is_always_finite(self, tmp_path: Path):
        wav = write_wav(tmp_path / "f.wav", 2.0)
        scorers = [
            DurationScorer(),
            DurationScorer(speed=0.0),
            DurationScorer(speed=math.inf),
            DurationScorer(secs_per_char=math.inf),
            DurationScorer(secs_per_char=math.nan),
        ]
        for s in scorers:
            assert math.isfinite(s.score(wav, TEXT32, "en"))


class FakeSegment:
    def __init__(self, text: str) -> None:
        self.text = text


class FakeWhisper:
    """Stands in for WhisperModel — AsrScorer's logic is testable without the
    3 GB of torch that the real model drags in."""

    def __init__(self, transcript: str) -> None:
        self.transcript = transcript
        self.calls: list[dict[str, Any]] = []

    def transcribe(self, path: str, **kw: Any) -> tuple[list[FakeSegment], None]:
        self.calls.append({"path": path, **kw})
        return [FakeSegment(w) for w in self.transcript.split()], None


@pytest.fixture
def fake_whisper(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], FakeWhisper]:
    """Install a fake transcript as the module's cached whisper singleton."""

    def install(transcript: str) -> FakeWhisper:
        m = FakeWhisper(transcript)
        monkeypatch.setattr(qa, "_MODEL", m)
        return m

    return install


class TestAsrScorer:
    def test_is_a_scorer(self):
        assert isinstance(AsrScorer(), Scorer)

    def test_perfect_transcript_scores_zero(self, tmp_path: Path, fake_whisper: Any):
        fake_whisper("hello world")
        wav = write_wav(tmp_path / "a.wav", 1.0)
        assert AsrScorer().score(wav, "Hello, world!", "en") == 0.0

    def test_library_acronym_spelling_is_not_penalized(
        self, tmp_path: Path, fake_whisper: Any
    ):
        fake_whisper("AI is transforming search")
        wav = write_wav(tmp_path / "a.wav", 1.0)
        assert AsrScorer().score(wav, "A.I. is transforming search.", "en") == 0.0

    def test_higher_is_better(self, tmp_path: Path, fake_whisper: Any):
        wav = write_wav(tmp_path / "a.wav", 1.0)
        fake_whisper("the cat sat down")
        good = AsrScorer().score(wav, "the cat sat down", "en")
        fake_whisper("the bat spat clown")
        bad = AsrScorer().score(wav, "the cat sat down", "en")
        assert good > bad
        assert good == 0.0
        assert bad == pytest.approx(-0.75)

    def test_language_is_passed_through(self, tmp_path: Path, fake_whisper: Any):
        m = fake_whisper("ola mundo")
        wav = write_wav(tmp_path / "a.wav", 1.0)
        AsrScorer().score(wav, "olá mundo", "pt")
        assert m.calls[0]["language"] == "pt"
        assert m.calls[0]["path"] == str(wav)

    def test_missing_dependency_raises_with_install_hint(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(qa, "_MODEL", None)
        monkeypatch.setitem(sys.modules, "faster_whisper", None)
        with pytest.raises(DependencyError, match="faster-whisper"):
            qa._whisper()

    def test_model_is_a_cached_singleton(self, fake_whisper: Any):
        m = fake_whisper("x")
        assert qa._whisper() is m
        assert qa._whisper() is m

    def test_cjk_takes_are_rankable(self, tmp_path: Path, fake_whisper: Any):
        wav = write_wav(tmp_path / "a.wav", 1.0)
        ref = "你好世界这是一个测试"
        fake_whisper(ref)
        perfect = AsrScorer().score(wav, ref, "zh")
        fake_whisper("你好世界这是一测试")  # one character dropped
        near = AsrScorer().score(wav, ref, "zh")
        fake_whisper("完全不同的句子内容")
        far = AsrScorer().score(wav, ref, "zh")
        assert far < near < perfect == 0.0

    def test_empty_language_autodetects(self, tmp_path: Path, fake_whisper: Any):
        m = fake_whisper("hello world")
        AsrScorer().score(write_wav(tmp_path / "a.wav", 1.0), "hello world", "")
        assert m.calls[0]["language"] is None

    @pytest.mark.skipif(not HAS_WHISPER, reason="faster-whisper not installed")
    def test_real_model_transcribes(self, tmp_path: Path):
        wav = write_wav(tmp_path / "tone.wav", 1.0)
        score = AsrScorer().score(wav, "hello world", "en")
        assert score <= 0.0  # a sine is not speech; it just must not explode

    @pytest.mark.skipif(not HAS_WHISPER, reason="faster-whisper not installed")
    def test_installed_faster_whisper_decodes_a_wav_file(self, tmp_path: Path):
        # No model needed: this is the audio front end every transcription goes
        # through. faster-whisper 1.2.1 calls av.open(..., metadata_errors=...),
        # which PyAV 19 removed, so a PyAV the declarations should have excluded
        # fails here with a TypeError.
        from faster_whisper import decode_audio

        wav = write_wav(tmp_path / "tone.wav", 1.0)
        audio = decode_audio(str(wav), sampling_rate=16000)
        assert abs(len(audio) - 16000) <= 160  # 1 s at 16 kHz, resampler edge aside


class TestWhisperSingleton:
    def test_built_once_under_concurrency(self, monkeypatch: pytest.MonkeyPatch):
        # The renderer scores takes from a worker pool. Two threads racing an
        # unguarded `if _MODEL is None` each build a WhisperModel — seconds of
        # load time and ~150 MB, twice, with one copy then orphaned.
        built: list[tuple[Any, ...]] = []
        guard = threading.Lock()

        class SlowModel:
            def __init__(self, *args: Any, **kw: Any) -> None:
                time.sleep(0.05)  # widen the race window
                with guard:
                    built.append((args, kw))

        module = types.ModuleType("faster_whisper")
        module.WhisperModel = SlowModel  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "faster_whisper", module)
        monkeypatch.setattr(qa, "_MODEL", None)

        threads = [threading.Thread(target=qa._whisper) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert len(built) == 1
        # Identical config to F5Engine._transcribe_ref, so a render using both
        # loads exactly one copy — the docstring's whole reason to exist.
        assert built[0] == (("base",), {"device": "cpu", "compute_type": "int8"})


@pytest.fixture(autouse=True)
def _restore_registry() -> Iterator[None]:
    saved = dict(qa._REGISTRY)
    yield
    qa._REGISTRY.clear()
    qa._REGISTRY.update(saved)


class TestRegistry:
    def test_duration(self):
        assert isinstance(make_scorer("duration"), DurationScorer)

    def test_auto_without_asr_falls_back_to_duration(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(qa, "_asr_importable", lambda: False)
        assert isinstance(make_scorer("auto"), DurationScorer)

    def test_auto_with_asr_uses_asr(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(qa, "_asr_importable", lambda: True)
        assert isinstance(make_scorer("auto"), AsrScorer)

    def test_auto_survives_a_faster_whisper_without_a_spec(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        # A module object whose __spec__ is None — a stub, a test double, a
        # half-initialized package — makes importlib.util.find_spec raise
        # ValueError. "auto" promises it never fails.
        monkeypatch.setitem(
            sys.modules, "faster_whisper", types.ModuleType("faster_whisper")
        )
        assert isinstance(make_scorer("auto"), Scorer)

    def test_asr_without_dependency_raises_with_install_hint(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(qa, "_asr_importable", lambda: False)
        with pytest.raises(DependencyError, match="faster-whisper"):
            make_scorer("asr")

    @pytest.mark.skipif(HAS_WHISPER, reason="faster-whisper is installed here")
    def test_asr_raises_in_this_env(self):
        with pytest.raises(DependencyError):
            make_scorer("asr")

    def test_making_asr_does_not_load_the_model(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(qa, "_asr_importable", lambda: True)
        monkeypatch.setattr(qa, "_MODEL", None)
        make_scorer("asr")
        assert qa._MODEL is None  # expensive; only loaded on first score()

    def test_unknown_scorer(self):
        with pytest.raises(OptionsError, match="unknown scorer"):
            make_scorer("vibes")

    def test_register_custom_scorer(self, tmp_path: Path):
        class Always7:
            def score(self, wav: Path, text: str, language: str) -> float:
                return 7.0

        register_scorer("always7", Always7)
        s = make_scorer("always7")
        assert isinstance(s, Always7)
        assert s.score(tmp_path / "x.wav", "t", "en") == 7.0

    def test_register_overrides_a_builtin(self):
        class Nothing:
            def score(self, wav: Path, text: str, language: str) -> float:
                return 0.0

        register_scorer("duration", Nothing)
        assert isinstance(make_scorer("duration"), Nothing)

    def test_available_scorers_lists_builtins(self):
        assert {"asr", "auto", "duration"} <= set(qa.available_scorers())

    def test_available_scorers_is_sorted(self):
        names = qa.available_scorers()
        assert names == sorted(names)

    def test_unknown_scorer_message_lists_the_choices(self):
        with pytest.raises(OptionsError, match="duration"):
            make_scorer("vibes")

    def test_empty_name_is_unknown_not_a_crash(self):
        with pytest.raises(OptionsError):
            make_scorer("")
