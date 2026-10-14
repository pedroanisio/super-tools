"""Pacing, verbalization and quality gating, as seen from render().

The unit tests for each module live in test_pacing / test_textnorm / test_qa.
These assert the render pipeline actually USES them, and that every new default
can be switched back off to recover the old behaviour exactly.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from conftest import FakeEngine, requires_ffmpeg, write_wav
from ttsdialogue import RenderOptions, parse_dialogue, render

pytestmark = [requires_ffmpeg, pytest.mark.ffmpeg]


def opts(**kw) -> RenderOptions:
    kw.setdefault("voices", {"a": "Alpha", "b": "Beta"})
    kw.setdefault("normalize", False)
    kw.setdefault("master", "dry")
    kw.setdefault("room_tone", False)
    return RenderOptions(**kw)


def gaps_of(result) -> list[float]:
    """Silence between consecutive cues, from the timeline the render reports."""
    return [
        round(b.start - a.end, 3)
        for a, b in zip(result.timeline, result.timeline[1:], strict=False)
    ]


SCRIPT = (
    "[a]: The first thing to understand is the pacing.\n\n"
    "[b]: Does the gap actually vary between turns?\n\n"
    "[a]: It does, and after a question it tightens.\n\n"
    "[b]: Good, that is what we wanted to hear.\n"
)


class TestPacing:
    def test_fixed_pacing_reproduces_constant_gaps(self, tmp_path: Path):
        r = render(
            parse_dialogue(SCRIPT),
            tmp_path / "o.wav",
            opts(pacing="fixed"),
            engine=FakeEngine(),
        )
        assert gaps_of(r) == pytest.approx([0.35, 0.35, 0.35], abs=0.02)

    def test_natural_pacing_varies_the_gaps(self, tmp_path: Path):
        r = render(
            parse_dialogue(SCRIPT),
            tmp_path / "o.wav",
            opts(pacing="natural", seed=5),
            engine=FakeEngine(),
        )
        g = gaps_of(r)
        assert len(set(g)) > 1, f"gaps are still metronomic: {g}"

    def test_answer_to_a_question_comes_faster(self, tmp_path: Path):
        """Turn 2 ends in '?', so the gap before turn 3 should tighten."""
        r = render(
            parse_dialogue(SCRIPT),
            tmp_path / "o.wav",
            opts(pacing="natural", gap_jitter=0.0),
            engine=FakeEngine(),
        )
        g = gaps_of(r)
        assert g[1] < g[0], f"post-question gap not shortened: {g}"

    def test_natural_pacing_is_reproducible(self, tmp_path: Path):
        a, b = tmp_path / "a.wav", tmp_path / "b.wav"
        ra = render(
            parse_dialogue(SCRIPT), a, opts(pacing="natural", seed=9), engine=FakeEngine()
        )
        rb = render(
            parse_dialogue(SCRIPT), b, opts(pacing="natural", seed=9), engine=FakeEngine()
        )
        assert gaps_of(ra) == gaps_of(rb)
        assert a.read_bytes() == b.read_bytes()

    def test_editing_a_later_turn_does_not_move_an_earlier_gap(self, tmp_path: Path):
        """Order-independence: the seed derives from adjacent-turn CONTENT, so
        rewriting the last turn must not reshuffle the first gap."""
        edited = SCRIPT.replace("Good, that is what we wanted to hear.", "Something else.")
        r1 = render(
            parse_dialogue(SCRIPT),
            tmp_path / "a.wav",
            opts(pacing="natural", seed=3),
            engine=FakeEngine(),
        )
        r2 = render(
            parse_dialogue(edited),
            tmp_path / "b.wav",
            opts(pacing="natural", seed=3),
            engine=FakeEngine(),
        )
        assert gaps_of(r1)[0] == gaps_of(r2)[0]

    def test_topic_shift_gets_a_longer_beat(self, tmp_path: Path):
        """A deliberate double blank line reads as a change of subject."""
        plain = "[a]: one two three four.\n\n[b]: five six seven eight.\n"
        shift = "[a]: one two three four.\n\n\n[b]: five six seven eight.\n"
        r1 = render(
            parse_dialogue(plain),
            tmp_path / "a.wav",
            opts(pacing="natural", gap_jitter=0.0),
            engine=FakeEngine(),
        )
        r2 = render(
            parse_dialogue(shift),
            tmp_path / "b.wav",
            opts(pacing="natural", gap_jitter=0.0),
            engine=FakeEngine(),
        )
        assert gaps_of(r2)[0] > gaps_of(r1)[0]

    def test_explicit_pause_still_wins(self, tmp_path: Path):
        r = render(
            parse_dialogue("[a]: one two three.\n\n[pause: 1.0]\n\n[b]: four five six.\n"),
            tmp_path / "o.wav",
            opts(pacing="natural", seed=1),
            engine=FakeEngine(),
        )
        assert gaps_of(r) == pytest.approx([1.0], abs=0.03)


class TestVerbalize:
    def _texts(self, tmp_path: Path, script: str, **kw) -> list[str]:
        eng = FakeEngine()
        render(parse_dialogue(script), tmp_path / "o.wav", opts(**kw), engine=eng)
        return [str(c["text"]) for c in eng.calls]

    def test_years_read_as_years(self, tmp_path: Path):
        texts = self._texts(tmp_path, "[a]: It happened in 2026 for sure.\n")
        assert any("twenty twenty-six" in t for t in texts), texts

    def test_no_digits_reach_the_engine(self, tmp_path: Path):
        texts = self._texts(tmp_path, "[a]: We saw 3 things at 3:30 and 50% agreed.\n")
        assert not any(any(ch.isdigit() for ch in t) for t in texts), texts

    def test_disabled_passes_digits_through(self, tmp_path: Path):
        texts = self._texts(
            tmp_path, "[a]: It happened in 2026 for sure.\n", verbalize=False
        )
        assert any("2026" in t for t in texts), texts

    def test_prose_is_untouched(self, tmp_path: Path):
        texts = self._texts(tmp_path, "[a]: Nothing numeric lives in this line.\n")
        assert texts[0] == "Nothing numeric lives in this line."


class FlakyOnce(FakeEngine):
    """Emits a truncated (bad) take for the FIRST seed it ever sees, then good
    ones — a stand-in for a neural engine that occasionally garbles a line."""

    def __init__(self, **kw: object) -> None:
        super().__init__(**kw)
        self.bad_seed: int | None = None

    def synth(self, text, voice, language, speed, dest, seed=None):  # type: ignore[no-untyped-def]
        self.calls.append(
            {
                "text": text,
                "voice": voice,
                "language": language,
                "speed": speed,
                "dest": dest,
                "seed": seed,
            }
        )
        if self.bad_seed is None:
            self.bad_seed = seed
        if seed == self.bad_seed:
            write_wav(dest, 0.05)  # far too short for the text: a truncated take
        else:
            write_wav(dest, 0.08 + len(text) / 15.0)


class TestQualityGate:
    """The basic gate, judged by duration. The scorer is pinned: the default
    'auto' becomes ASR wherever faster-whisper is installed, and these takes are
    sine waves, which ASR scores alike (WER 1.0), so which take ships would
    depend on the machine instead of on the gate."""

    def test_off_ships_the_bad_take(self, tmp_path: Path):
        eng = FlakyOnce()
        r = render(
            parse_dialogue("[a]: a reasonably long line of speech here.\n"),
            tmp_path / "o.wav",
            opts(qa="off", seed=4),
            engine=eng,
        )
        assert len(eng.calls) == 1
        assert r.stats.qa_flagged == 0

    def test_basic_flags_and_rerolls_a_bad_take(self, tmp_path: Path):
        eng = FlakyOnce()
        r = render(
            parse_dialogue("[a]: a reasonably long line of speech here.\n"),
            tmp_path / "o.wav",
            opts(qa="basic", scorer="duration", seed=4),
            engine=eng,
        )
        assert r.stats.qa_flagged == 1
        assert r.stats.qa_escalated == 1
        assert len(eng.calls) == 2, "the suspect part was not re-rolled"

    def test_reroll_uses_a_different_seed(self, tmp_path: Path):
        """REGRESSION: retries used to reuse the same seed, so a deterministic
        engine simply regenerated the identical garble. Re-rolling is pointless
        unless the seed actually changes."""
        eng = FlakyOnce()
        render(
            parse_dialogue("[a]: a reasonably long line of speech here.\n"),
            tmp_path / "o.wav",
            opts(qa="basic", scorer="duration", seed=4),
            engine=eng,
        )
        seeds = [c["seed"] for c in eng.calls]
        assert len(seeds) == 2
        assert seeds[0] != seeds[1], f"re-roll reused the seed: {seeds}"

    def test_the_better_take_is_the_one_that_ships(self, tmp_path: Path):
        eng = FlakyOnce()
        r = render(
            parse_dialogue("[a]: a reasonably long line of speech here.\n"),
            tmp_path / "o.wav",
            opts(qa="basic", scorer="duration", seed=4),
            engine=eng,
        )
        # the shipped audio must be the good (long) take, not the 0.05s stub
        assert r.duration is not None and r.duration > 1.0

    def test_clean_takes_are_not_escalated(self, tmp_path: Path):
        """The gate must be quiet on good audio — a false positive costs a whole
        extra synthesis, so this is the expensive failure mode."""
        eng = FakeEngine()
        r = render(
            parse_dialogue(SCRIPT),
            tmp_path / "o.wav",
            opts(qa="basic", scorer="duration", seed=4),
            engine=eng,
        )
        assert r.stats.qa_flagged == 0
        assert r.stats.qa_escalated == 0
        assert len(eng.calls) == 4  # exactly one take per turn

    def test_sounds_are_not_gated(self, tmp_path: Path):
        """A laugh legitimately fails every duration model built for words."""
        eng = FakeEngine()
        r = render(
            parse_dialogue("[a]: (laugh) that was funny indeed my friend.\n"),
            tmp_path / "o.wav",
            opts(qa="basic", scorer="duration", seed=4),
            engine=eng,
        )
        assert r.stats.qa_flagged == 0
        assert r.stats.sounds == 1

    def test_seeded_gate_is_reproducible(self, tmp_path: Path):
        a, b = tmp_path / "a.wav", tmp_path / "b.wav"
        for p in (a, b):
            eng = FlakyOnce()
            render(
                parse_dialogue("[a]: a reasonably long line of speech here.\n"),
                p,
                opts(qa="basic", scorer="duration", seed=4),
                engine=eng,
            )
        assert a.read_bytes() == b.read_bytes()
