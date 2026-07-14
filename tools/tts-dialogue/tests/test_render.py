from __future__ import annotations

import wave
from pathlib import Path

import pytest

from conftest import FakeEngine, requires_ffmpeg, write_wav
from ttsdialogue import (
    DEFAULT_STYLES,
    OptionsError,
    RenderOptions,
    ScriptError,
    StrictWarningsError,
    SynthesisError,
    VoiceError,
    parse_dialogue,
    preview_styles,
    register_engine,
    render,
)

pytestmark = [requires_ffmpeg, pytest.mark.ffmpeg]

VOICES = {"host": "Alpha", "guest": "Beta", "a": "Alpha", "b": "Beta"}


def opts(**kw) -> RenderOptions:
    kw.setdefault("voices", VOICES)
    kw.setdefault("normalize", False)  # keep tests fast
    return RenderOptions(**kw)


def render_text(tmp_path: Path, text: str, engine: FakeEngine | None = None, **kw):
    engine = engine or FakeEngine()
    out = tmp_path / "out.wav"
    result = render(parse_dialogue(text), out, opts(**kw), engine=engine)
    return result, engine


class TestFullRender:
    def test_end_to_end(self, tmp_path: Path, dialogue_file: Path):
        eng = FakeEngine()
        out = tmp_path / "episode.wav"
        result = render(dialogue_file, out, opts(), engine=eng)
        assert result.output == out and out.is_file()
        assert result.duration and result.duration > 0.5
        assert result.stats.synthesized == 3
        assert result.warnings == []
        assert eng.loaded and not eng.closed  # caller-owned engine not closed
        starts = [c.start for c in result.timeline]
        assert len(result.timeline) == 3 and starts == sorted(starts)
        assert result.timeline[1].speaker == "guest (excited)"

    def test_render_accepts_parsed_script_and_str_paths(self, tmp_path: Path):
        result, _ = render_text(tmp_path, "[a]: Just one line here.\n")
        assert result.output.is_file()

    def test_mp3_output(self, tmp_path: Path):
        eng = FakeEngine()
        out = tmp_path / "out.mp3"
        result = render(parse_dialogue("[a]: Some words.\n"), out, opts(), engine=eng)
        assert result.output.is_file() and result.output.suffix == ".mp3"

    def test_owned_engine_closed(self, tmp_path: Path):
        instances: list[FakeEngine] = []

        def factory(device: str = "auto", **_: object) -> FakeEngine:
            eng = FakeEngine(device)
            instances.append(eng)
            return eng

        register_engine("fake-owned", factory)
        render(
            parse_dialogue("[a]: Hello world.\n"),
            tmp_path / "o.wav",
            opts(engine="fake-owned"),
        )
        assert len(instances) == 1 and instances[0].closed

    def test_progress_events(self, tmp_path: Path, dialogue_file: Path):
        events = []
        render(
            dialogue_file,
            tmp_path / "o.wav",
            opts(),
            engine=FakeEngine(),
            on_progress=events.append,
        )
        assert [e.index for e in events] == [0, 1, 2]
        assert events[0].total == 3
        assert events[0].eta_seconds is None  # nothing synthesized yet
        assert events[2].eta_seconds is not None
        assert events[1].style == "excited"


class TestValidationErrors:
    def test_bad_output_format(self, tmp_path: Path):
        with pytest.raises(OptionsError, match="unsupported output"):
            render(parse_dialogue("[a]: x y z.\n"), tmp_path / "o.flac", opts())

    def test_bad_captions_suffix(self, tmp_path: Path):
        with pytest.raises(OptionsError, match="captions"):
            render(
                parse_dialogue("[a]: x y z.\n"),
                tmp_path / "o.wav",
                opts(),
                captions=tmp_path / "c.txt",
            )

    def test_no_turns(self, tmp_path: Path):
        with pytest.raises(ScriptError, match="no turns"):
            render(parse_dialogue("# only a comment\n"), tmp_path / "o.wav", opts())

    def test_strict_warnings(self, tmp_path: Path):
        parsed = parse_dialogue("[a]: hello {bogus}x{/bogus}.\n")
        with pytest.raises(StrictWarningsError) as ei:
            render(parsed, tmp_path / "o.wav", opts(strict=True))
        assert any("unknown style" in w for w in ei.value.warnings)

    def test_clone_only_missing_voice(self, tmp_path: Path):
        eng = FakeEngine(clone_only=True)
        with pytest.raises(VoiceError, match="clone-only"):
            render(
                parse_dialogue("[nobody]: hi there.\n"),
                tmp_path / "o.wav",
                opts(),
                engine=eng,
            )

    def test_unsupported_language_is_usage_error(self, tmp_path: Path):
        # exit-code parity with v0: bad language is a configuration error (2)
        with pytest.raises(OptionsError, match="unsupported language"):
            render(
                parse_dialogue("[a]: hi.\n"),
                tmp_path / "o.wav",
                opts(language="xx"),
                engine=FakeEngine(),
            )


class TestCache:
    def test_second_run_fully_cached(self, tmp_path: Path, dialogue_file: Path):
        cache = tmp_path / "cache"
        o = opts(cache_dir=cache)
        r1 = render(dialogue_file, tmp_path / "a.wav", o, engine=FakeEngine())
        eng2 = FakeEngine()
        r2 = render(dialogue_file, tmp_path / "b.wav", o, engine=eng2)
        assert r1.stats.synthesized == 3
        assert r2.stats.synthesized == 0
        assert r2.stats.cached == 3
        assert eng2.calls == []

    def test_corrupt_cache_entry_resynthesized(self, tmp_path: Path, dialogue_file: Path):
        cache = tmp_path / "cache"
        o = opts(cache_dir=cache)
        render(dialogue_file, tmp_path / "a.wav", o, engine=FakeEngine())
        # A RAW synth entry: no fx suffix in the name. Picking with a bare glob()
        # made this test depend on readdir order — it silently passed only when the
        # filesystem happened to hand back a raw entry before an fx-derived one.
        victim = next(p for p in sorted(cache.glob("*.wav")) if "_p" not in p.name)
        victim.write_bytes(b"truncated")  # < 1024 bytes → treated as junk
        r2 = render(dialogue_file, tmp_path / "b.wav", o, engine=FakeEngine())
        assert r2.stats.synthesized == 1
        assert r2.stats.cached == 2

    def test_corrupt_fx_cache_entry_is_re_derived(
        self, tmp_path: Path, dialogue_file: Path
    ):
        """The fx-derived piece had no size guard, only `is_file()`.

        A truncated fx entry was therefore never detected: it stayed corrupt on
        disk and was fed to the concat on every subsequent render. The raw path
        has always guarded this; the derived path did not.
        """
        cache = tmp_path / "cache"
        o = opts(cache_dir=cache)
        render(dialogue_file, tmp_path / "a.wav", o, engine=FakeEngine())
        fx = next(p for p in sorted(cache.glob("*_p*.wav")))
        fx.write_bytes(b"truncated")

        r2 = render(dialogue_file, tmp_path / "b.wav", o, engine=FakeEngine())

        assert r2.stats.fx_processed == 1  # re-derived, not reused
        assert fx.stat().st_size > 1024
        with wave.open(str(fx)) as w:  # and it is a real wav again
            assert w.getnframes() > 0

    def test_no_temp_files_left_in_cache(self, tmp_path: Path, dialogue_file: Path):
        cache = tmp_path / "cache"
        render(
            dialogue_file, tmp_path / "a.wav", opts(cache_dir=cache), engine=FakeEngine()
        )
        assert not list(cache.glob("*.synth.wav"))
        assert not list(cache.glob("*.tmp*"))


class TestTextPipeline:
    def test_punct_hint_applied(self, tmp_path: Path):
        _, eng = render_text(tmp_path, "[guest|excited]: Great news today.\n")
        assert any(str(c["text"]).endswith("news today!") for c in eng.calls)

    def test_acronyms_normalized(self, tmp_path: Path):
        _, eng = render_text(tmp_path, "[a]: AI wins again.\n")
        assert any("A.I. wins" in str(c["text"]) for c in eng.calls)

    def test_acronyms_disabled(self, tmp_path: Path):
        _, eng = render_text(tmp_path, "[a]: AI wins again.\n", acronyms=False)
        assert any("AI wins" in str(c["text"]) for c in eng.calls)

    def test_custom_pronunciations(self, tmp_path: Path):
        _, eng = render_text(
            tmp_path, "[a]: RAG is neat.\n", pronunciations={"RAG": "R.A.G."}
        )
        assert any("R.A.G. is neat" in str(c["text"]) for c in eng.calls)

    def test_clean_disabled(self, tmp_path: Path):
        _, eng = render_text(tmp_path, "[a]: **bold** stays.\n", clean=False)
        assert any("**bold**" in str(c["text"]) for c in eng.calls)


class TestStylesAndVariants:
    def test_fx_processed_for_fx_style(self, tmp_path: Path):
        result, _ = render_text(tmp_path, "[guest|excited]: Words words words.\n")
        assert result.stats.fx_processed >= 1

    def test_speed_style_passes_native_speed(self, tmp_path: Path):
        _, eng = render_text(tmp_path, "[a]: normal {fast}quick bit{/fast} end.\n")
        speeds = [c["speed"] for c in eng.calls]
        assert pytest.approx(1.18) in speeds
        assert 1.0 in speeds

    def test_voice_variant_suppresses_turn_fx(self, tmp_path: Path):
        ref = write_wav(tmp_path / "excited_ref.wav", 0.2)
        result, eng = render_text(
            tmp_path,
            "[guest|excited]: Big announcement now.\n",
            voices={"guest": "Beta", "guest.excited": str(ref)},
        )
        assert result.stats.fx_processed == 0  # tone comes from the variant voice
        assert eng.calls[0]["voice"] == str(ref)
        assert eng.calls[0]["speed"] == pytest.approx(
            DEFAULT_STYLES["excited"]["speed"]
        )  # speed hint still applies

    def test_global_speed_composes(self, tmp_path: Path):
        _, eng = render_text(tmp_path, "[a]: plain words here.\n", speed=1.5)
        assert eng.calls[0]["speed"] == pytest.approx(1.5)


class TestSounds:
    def test_voiced_onomatopoeia(self, tmp_path: Path):
        result, eng = render_text(tmp_path, "[a]: (laugh) So funny.\n")
        assert result.stats.sounds == 1
        assert any("Ha ha" in str(c["text"]) for c in eng.calls)

    def test_variant_rotation_across_turns(self, tmp_path: Path):
        _, eng = render_text(tmp_path, "[a]: (laugh) one.\n\n[b]: (laugh) two.\n")
        laughs = [str(c["text"]) for c in eng.calls if "ha" in str(c["text"]).lower()]
        assert len(laughs) == 2 and laughs[0] != laughs[1]

    def test_breath_is_procedural_not_synth(self, tmp_path: Path):
        result, eng = render_text(tmp_path, "[a]: (breath) here goes.\n")
        assert result.stats.sounds == 1
        assert all("breath" not in str(c["text"]).lower() for c in eng.calls)

    def test_sfx_file_preferred_and_no_synth(self, tmp_path: Path):
        sfx = tmp_path / "sfx"
        write_wav(sfx / "laugh.wav", 0.3, amp=0.8)
        result, eng = render_text(tmp_path, "[a]: (laugh) Good one.\n", sfx_dir=sfx)
        assert result.stats.sounds == 1
        assert all("Ha ha" not in str(c["text"]) for c in eng.calls)

    def test_nonverbal_off_strips(self, tmp_path: Path):
        result, _ = render_text(tmp_path, "[a]: (laugh) Quiet now.\n", nonverbal="off")
        assert result.stats.sounds == 0

    def test_laugh_is_shaped_not_flat(self, tmp_path: Path):
        """A voiced laugh is post-processed into a bout (decay + inhalation)
        rather than used as the engine emitted it."""
        cache = tmp_path / "cache"
        result, eng = render_text(tmp_path, "[a]: (laugh) Good one.\n", cache_dir=cache)
        assert result.stats.sounds == 1
        assert result.stats.fx_processed >= 1  # the shaper ran

        # the engine was asked for the laugh DRY: no pitch/gain baked in, since
        # the shaper ramps those itself (applying both would double them)
        laugh_call = next(c for c in eng.calls if "Ha" in str(c["text"]))
        assert laugh_call["speed"] == pytest.approx(1.12)  # speed still native

        # the shaped piece is cached alongside the dry one, keyed by its shape
        shaped = list(cache.glob("*_b*_i*.wav"))
        assert len(shaped) == 1

    def test_shaped_laugh_is_cached(self, tmp_path: Path):
        cache = tmp_path / "cache"
        o = opts(cache_dir=cache)
        text = "[a]: (laugh) Once more.\n"
        render(parse_dialogue(text), tmp_path / "a.wav", o, engine=FakeEngine())
        eng2 = FakeEngine()
        r2 = render(parse_dialogue(text), tmp_path / "b.wav", o, engine=eng2)
        assert eng2.calls == []  # nothing re-synthesized
        assert r2.stats.fx_processed == 0  # and nothing re-shaped
        assert r2.stats.sounds == 1

    def test_nonverbal_sfx_without_file_skips(self, tmp_path: Path):
        result, _ = render_text(tmp_path, "[a]: (laugh) Hmm okay.\n", nonverbal="sfx")
        assert result.stats.sounds == 0


class TestPacing:
    def _dur(self, tmp_path: Path, name: str, text: str, **kw) -> float:
        out = tmp_path / f"{name}.wav"
        result = render(parse_dialogue(text), out, opts(**kw), engine=FakeEngine())
        assert result.duration is not None
        return result.duration

    def test_pause_directive_replaces_gap(self, tmp_path: Path):
        base = "[a]: one two three.\n\n[b]: four five six.\n"
        paused = "[a]: one two three.\n\n[pause: 1.0]\n\n[b]: four five six.\n"
        d_base = self._dur(tmp_path, "base", base)
        d_paused = self._dur(tmp_path, "paused", paused)
        # pause (1.0s) replaces the default speaker gap (0.35s)
        assert d_paused - d_base == pytest.approx(0.65, abs=0.08)

    def test_same_speaker_gap_shorter(self, tmp_path: Path):
        same = "[a]: exactly ten chars.\n\n[a]: exactly ten chars.\n"
        diff = "[a]: exactly ten chars.\n\n[b]: exactly ten chars.\n"
        d_same = self._dur(tmp_path, "same", same)
        d_diff = self._dur(tmp_path, "diff", diff)
        assert d_diff - d_same == pytest.approx(0.35 - 0.15, abs=0.05)

    def test_inline_pause_extends_turn(self, tmp_path: Path):
        base = "[a]: alpha beta gamma delta.\n"
        paused = "[a]: alpha beta (pause:0.8) gamma delta.\n"
        d_base = self._dur(tmp_path, "b2", base)
        d_paused = self._dur(tmp_path, "p2", paused)
        assert d_paused - d_base == pytest.approx(0.8, abs=0.15)


class TestCaptions:
    def test_srt_written_aligned(self, tmp_path: Path, dialogue_file: Path):
        cap = tmp_path / "ep.srt"
        result = render(
            dialogue_file, tmp_path / "o.wav", opts(), engine=FakeEngine(), captions=cap
        )
        text = cap.read_text()
        assert text.count("-->") == 3
        assert "[guest (excited)]" in text
        assert len(result.timeline) == 3


class TestReliability:
    def test_retry_recovers(self, tmp_path: Path):
        eng = FakeEngine(fail_times=1)
        result, _ = render_text(tmp_path, "[a]: recover me please.\n", engine=eng)
        assert result.stats.synthesized == 1
        assert len(eng.calls) == 2  # one failure + one success

    def test_retries_exhausted(self, tmp_path: Path):
        eng = FakeEngine(fail_times=99)
        with pytest.raises(SynthesisError, match="failed after 2 attempt"):
            render(
                parse_dialogue("[a]: never works.\n"),
                tmp_path / "o.wav",
                opts(retries=1),
                engine=eng,
            )

    def test_seed_stable_across_runs_and_distinct_per_part(self, tmp_path: Path):
        text = "[a]: part one here.\n\n[b]: part two here.\n"
        _, e1 = render_text(tmp_path, text, seed=42)
        _, e2 = render_text(tmp_path, text, seed=42)
        seeds1 = {str(c["text"]): c["seed"] for c in e1.calls}
        seeds2 = {str(c["text"]): c["seed"] for c in e2.calls}
        assert seeds1 == seeds2
        assert len(set(seeds1.values())) == 2  # per-part seeds differ

    def test_no_seed_passes_none(self, tmp_path: Path):
        _, eng = render_text(tmp_path, "[a]: random every time.\n")
        assert eng.calls[0]["seed"] is None


class TestPreviewStyles:
    def test_writes_one_wav_per_style(self, tmp_path: Path):
        src = write_wav(tmp_path / "voice.wav", 0.4)
        outdir = tmp_path / "previews"
        written = preview_styles(src, outdir, DEFAULT_STYLES)
        assert len(written) == len(DEFAULT_STYLES)
        assert all(p.is_file() for p in written)

    def test_missing_input(self, tmp_path: Path):
        with pytest.raises(ScriptError, match="not found"):
            preview_styles(tmp_path / "absent.wav", tmp_path, DEFAULT_STYLES)
