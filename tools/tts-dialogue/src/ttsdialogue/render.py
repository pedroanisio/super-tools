"""Orchestration: parse → synthesize (via an engine) → post-fx → assemble.

The public entry point is :func:`render`. Synthesis is delegated to a
pluggable :class:`~ttsdialogue.engines.Engine`; everything else here is
engine-agnostic.
"""

from __future__ import annotations

import hashlib
import logging
import os
import tempfile
import time
from collections.abc import Callable, Mapping
from pathlib import Path

from . import audio as A
from . import pacing, qa
from .engines import Engine, make_engine
from .errors import (
    OptionsError,
    ScriptError,
    StrictWarningsError,
    SynthesisError,
    VoiceError,
)
from .model import PauseDirective, PausePart, ScriptItem, SoundPart, SpeechPart, Turn
from .options import (
    Cue,
    ProgressCallback,
    ProgressEvent,
    RenderOptions,
    RenderResult,
    RenderStats,
    validate_output_path,
)
from .script import (
    ACRONYMS,
    ParsedScript,
    clean_text,
    load_script,
    normalize_acronyms,
)
from .sounds import NONVERBAL, SoundShape, scan_sfx_dir, sound_shape, voiced_sound
from .styles import (
    EffectiveStyle,
    StyleSpec,
    atempo_chain,
    build_fx_filter,
    fx_fingerprint,
    merge_style_tables,
    merge_styles,
)
from .textnorm import verbalize
from .voices import assign_voices, voice_cache_key

log = logging.getLogger(__name__)

_MIN_WAV_BYTES = 1024  # ~21 ms at 24 kHz s16 mono — anything smaller is junk

#: Word error rate above which an ASR round-trip says the engine garbled the
#: line rather than merely mispronounced a word. Deliberately lax: re-rolling a
#: good take costs real compute, so false positives are worse than misses.
_GATE_WER = 0.34


def _part_seed(base_seed: int, key: str) -> int:
    """Order-independent per-part seed: re-synthesizing one edited part must
    not shift the RNG stream of later parts (a single global seed makes
    resumed runs diverge from fresh runs)."""
    return (base_seed ^ int(hashlib.sha1(key.encode()).hexdigest()[:8], 16)) & 0x7FFFFFFF


def preview_styles(
    input_wav: Path, outdir: Path, table: Mapping[str, StyleSpec]
) -> list[Path]:
    """Render every style's post-fx onto any wav (no model load) so styles
    can be auditioned on real speech. Speed is emulated with atempo here;
    real synthesis applies it natively in the engine."""
    if not input_wav.is_file():
        raise ScriptError(f"preview input not found: {input_wav}")
    A.require_ffmpeg()
    outdir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for name in sorted(table):
        eff = merge_styles((name,), table)
        chain = build_fx_filter(eff) or "anull"
        if abs(eff["speed"] - 1.0) > 1e-6:
            chain += "," + ",".join(atempo_chain(eff["speed"]))
        dst = outdir / f"{name}.wav"
        A.apply_filter(input_wav, dst, chain)
        written.append(dst)
    return written


def assemble_pieces(
    items: list[ScriptItem],
    chunk_for: Callable[[Turn], Path],
    silence_for: Callable[[float], Path],
    gap_for: Callable[[Turn | None, Turn], float],
) -> list[tuple[Path, Turn | None]]:
    """Interleave turn chunks with pacing silences (turn level). Returns
    (path, meta) pairs — meta is the Turn for speech, None for silence — so a
    captions timeline can be derived.

    ``gap_for(prev_turn, next_turn)`` decides each inter-turn silence; ``prev`` is
    None when an explicit ``[pause: N]`` already supplied the beat.
    """
    pieces: list[tuple[Path, Turn | None]] = []
    prev: Turn | None = None
    for item in items:
        if isinstance(item, PauseDirective):
            if item.seconds > 0:
                pieces.append((silence_for(item.seconds), None))
            prev = None  # the explicit pause replaces the automatic gap
            continue
        if prev is not None:
            g = gap_for(prev, item)
            if g > 0:
                pieces.append((silence_for(g), None))
        pieces.append((chunk_for(item), item))
        prev = item
    return pieces


def _gap_fn(opts: RenderOptions) -> Callable[[Turn | None, Turn], float]:
    """The pacing policy for one render."""
    if opts.pacing == "fixed":

        def fixed(prev: Turn | None, nxt: Turn) -> float:
            if prev is None:
                return 0.0
            return opts.same_gap if prev.speaker == nxt.speaker else opts.gap

        return fixed

    def natural(prev: Turn | None, nxt: Turn) -> float:
        return pacing.gap_between(
            prev.text if prev else None,
            prev.speaker if prev else None,
            nxt.text,
            nxt.speaker,
            gap=opts.gap,
            same_gap=opts.same_gap,
            jitter=opts.gap_jitter,
            topic_shift=nxt.topic_shift,
            seed=opts.seed,
        )

    return natural


def resolve_voices(
    speakers: list[str], user_voices: Mapping[str, str], engine: Engine
) -> dict[str, str]:
    """Complete the speaker→voice mapping for this engine (auto-assigning on
    built-in engines) or raise :class:`VoiceError`."""
    if engine.supports_builtin:
        return assign_voices(speakers, user_voices)
    voices = dict(user_voices)
    missing = [s for s in speakers if s not in voices]
    if missing:
        raise VoiceError(
            f"engine '{engine.name}' is clone-only — provide a reference "
            f"voice for: {', '.join(missing)}"
        )
    return voices


def _validate_language(engine: Engine, language: str) -> None:
    if engine.languages is not None and language not in engine.languages:
        raise OptionsError(
            f"unsupported language {language!r} for engine '{engine.name}'; "
            f"supports: {', '.join(sorted(engine.languages))}"
        )
    if engine.languages is None and language != "en":
        log.info(
            "engine '%s' uses its checkpoint's language; language=%s is only "
            "a transcription hint",
            engine.name,
            language,
        )


def _validate_turn_voices(
    turns: list[Turn], voices: Mapping[str, str], engine: Engine
) -> None:
    """Validate every voice that will actually be used (incl. style variants)
    up front, before the heavy model load."""
    for t in turns:
        tags = (f"{t.speaker}.{t.style}", t.speaker) if t.style else (t.speaker,)
        for tag in tags:
            if tag in voices:
                engine.validate_voice(voices[tag])
                break


class _RenderJob:
    """One render's mutable state; keeps :func:`render` readable."""

    def __init__(
        self,
        engine: Engine,
        opts: RenderOptions,
        styles_table: dict[str, StyleSpec],
        sfx_lib: dict[str, list[Path]],
        voices: dict[str, str],
        turns: list[Turn],
        td: Path,
        on_progress: ProgressCallback | None,
    ):
        self.engine = engine
        self.opts = opts
        self.styles_table = styles_table
        self.sfx_lib = sfx_lib
        self.voices = voices
        self.turns = turns
        self.td = td
        self.chunk_dir = opts.cache_dir or td
        self.stats = RenderStats()
        self.on_progress = on_progress
        self._turn_index = {id(t): i for i, t in enumerate(turns)}
        self._total_chars = sum(len(t.text) for t in turns)
        self._chars_done = 0
        self._chars_synth = 0
        self._time_synth = 0.0
        self._scorer_cache: qa.Scorer | None = None  # loading an ASR model is slow

    # -- synthesis ---------------------------------------------------------

    def synth_cached(
        self,
        text: str,
        voice: str,
        speed: float,
        fx_id: str,
        af: str | None,
        *,
        gate: bool = False,
    ) -> Path:
        raw_key = voice_cache_key(self.engine.name, voice, self.opts.language, speed, text)
        raw = self.chunk_dir / f"{raw_key}.wav"
        if raw.is_file() and raw.stat().st_size > _MIN_WAV_BYTES:
            self.stats.cached += 1
        else:
            seed = (
                _part_seed(self.opts.seed, raw_key) if self.opts.seed is not None else None
            )
            t0 = time.perf_counter()
            self._synth_with_retries(text, voice, speed, raw, seed, raw_key)
            if gate:
                self._qa_gate(text, voice, speed, raw, seed, raw_key)
            self._time_synth += time.perf_counter() - t0
            self._chars_synth += len(text)
            self.stats.synthesized += 1
        self._chars_done += len(text)
        if not af:
            return raw
        fxd = self.chunk_dir / f"{raw_key}_{fx_id}.wav"
        # Same size guard as the raw entry above, and for the same reason: a
        # killed run or a full disk leaves a truncated wav, and `is_file()` alone
        # cannot tell that from a good one — the corrupt piece then survives every
        # later render, because nothing ever re-derives it.
        if not (fxd.is_file() and fxd.stat().st_size > _MIN_WAV_BYTES):
            A.apply_filter(raw, fxd, af)
            self.stats.fx_processed += 1
        return fxd

    def _synth_with_retries(
        self,
        text: str,
        voice: str,
        speed: float,
        dest: Path,
        seed: int | None,
        raw_key: str = "",
    ) -> None:
        """engine.synth with retries, an empty-output guard, and an atomic
        move into the (possibly shared) cache directory.

        Every attempt gets its OWN seed. It used to reuse one seed for all of
        them, which made retries useless against a bad take: a deterministic
        engine handed the same seed simply regenerates the same garble.
        """
        tmp = dest.with_name(f".{dest.stem}.{os.getpid()}.synth.wav")
        retries = self.opts.retries
        last_err: Exception | None = None
        try:
            for attempt in range(retries + 1):
                try:
                    self.engine.synth(
                        text,
                        voice,
                        self.opts.language,
                        speed,
                        tmp,
                        seed=self._attempt_seed(seed, raw_key, attempt),
                    )
                    if tmp.is_file() and tmp.stat().st_size > _MIN_WAV_BYTES:
                        tmp.replace(dest)
                        return
                    last_err = SynthesisError("synthesis produced an empty/near-empty file")
                except Exception as e:
                    last_err = e
                if attempt < retries:
                    log.warning("retry %d/%d: %s", attempt + 1, retries, last_err)
        finally:
            tmp.unlink(missing_ok=True)
        raise SynthesisError(
            f"synthesis failed after {retries + 1} attempt(s) for {text[:60]!r}: {last_err}"
        )

    def _scorer(self) -> qa.Scorer:
        if self._scorer_cache is None:
            self._scorer_cache = qa.make_scorer(self.opts.scorer)
        return self._scorer_cache

    def _qa_gate(
        self,
        text: str,
        voice: str,
        speed: float,
        dest: Path,
        seed: int | None,
        raw_key: str,
    ) -> None:
        """Judge the take we just made and, if it looks bad, roll again.

        Only SUSPECT parts escalate. Blanket best-of-N triples the cost of every
        render to fix the few percent of parts that are actually broken; gating
        first buys most of the win for a fraction of the compute. A part that
        never passes still ships (the best of what we got, with a warning) —
        this must never turn a slightly-off take into a failed render.
        """
        opts = self.opts
        flags = qa.check_part(dest, text, speed)
        if flags:
            self.stats.qa_flagged += 1
            log.warning("qa: %s — %r", ", ".join(flags), text[:50])

        suspect = bool(flags)
        if opts.qa == "gate" and not suspect:
            score = self._scorer().score(dest, text, opts.language)
            if -score > _GATE_WER:  # scorers return higher-is-better (-WER)
                suspect = True
                self.stats.qa_flagged += 1
                log.warning("qa: asr-mismatch (wer %.2f) — %r", -score, text[:50])

        takes = 0
        if opts.qa == "best" or (suspect and opts.qa == "gate"):
            takes = opts.max_candidates - 1
        elif suspect and opts.qa == "basic":
            takes = 1  # one cheap re-roll; no scorer dependency
        if takes < 1:
            return

        self.stats.qa_escalated += 1
        scorer = self._scorer()
        best, best_score = dest, scorer.score(dest, text, opts.language)
        for k in range(1, takes + 1):
            cand = self.td / f"cand_{raw_key[:16]}_{k}.wav"
            try:
                self.engine.synth(
                    text,
                    voice,
                    opts.language,
                    speed,
                    cand,
                    seed=self._attempt_seed(seed, raw_key, 100 + k),
                )
            except Exception as e:  # a bad take is not a failed render
                log.warning("qa: candidate %d failed: %s", k, e)
                continue
            if not (cand.is_file() and cand.stat().st_size > _MIN_WAV_BYTES):
                continue
            self.stats.candidates += 1
            score = scorer.score(cand, text, opts.language)
            if score > best_score:
                best, best_score = cand, score
        if best is not dest:
            best.replace(dest)
            log.info("qa: kept a better take for %r", text[:50])

    @staticmethod
    def _attempt_seed(seed: int | None, raw_key: str, attempt: int) -> int | None:
        """Attempt 0 keeps the original per-part seed, so a clean render stays
        byte-identical; later attempts derive a fresh one from (part, attempt),
        which keeps them reproducible AND order-independent."""
        if seed is None or attempt == 0:
            return seed
        return _part_seed(seed, f"{raw_key}|attempt={attempt}")

    # -- pieces ------------------------------------------------------------

    def sound_piece(self, part: SoundPart, voice: str) -> Path | None:
        name = part.name
        opts = self.opts
        if opts.nonverbal == "off":
            return None
        if name in self.sfx_lib and opts.nonverbal in ("auto", "sfx"):
            variants = self.sfx_lib[name]
            src = variants[part.occurrence % len(variants)]
            st = src.stat()
            key = hashlib.sha1(
                f"sfx:{src.resolve()}:{st.st_size}:{st.st_mtime_ns}".encode()
            ).hexdigest()
            target = -20.0 if opts.sfx_norm else None  # ~speech RMS
            dst = self.chunk_dir / f"{key}{'_lvl' if target else ''}.wav"
            if not dst.is_file():
                A.convert_to_pipeline_format(src, dst, target_dbfs=target)
            return dst
        if opts.nonverbal == "sfx":
            log.warning("sound (%s) has no sfx file — skipped (nonverbal=sfx)", name)
            return None
        vs = voiced_sound(name, part.occurrence)
        if vs:
            text, eff = vs
            shape = sound_shape(name)
            if shape is None:  # unreachable via voiced_sound, but keep it total
                af = build_fx_filter(eff)
                return self.synth_cached(text, voice, eff["speed"], fx_fingerprint(eff), af)
            # Synthesize DRY: keep the speed and any timbral filters, but leave
            # pitch/gain to the shaper — it ramps them across the sound's own
            # segments, and applying them here too would double them up.
            dry: EffectiveStyle = {**eff, "pitch": 0.0, "gain": 0.0}
            raw = self.synth_cached(
                text, voice, eff["speed"], fx_fingerprint(dry), build_fx_filter(dry)
            )
            return self._shaped_sound(raw, shape)
        if name == "breath":
            return A.make_breath(self.td)
        log.warning("sound (%s) has no source — skipped", name)
        return None

    def _shaped_sound(self, raw: Path, shape: SoundShape) -> Path:
        """Trim the engine's padding, ramp pitch/gain across the sound, and
        close it with an inhalation if the sound calls for one. Cached like any
        other piece — keyed by the dry audio plus the shape."""
        dst = self.chunk_dir / f"{raw.stem}_{shape.fingerprint}.wav"
        if dst.is_file() and dst.stat().st_size > _MIN_WAV_BYTES:
            return dst
        body = dst if shape.inhale <= 0 else self.td / f"{raw.stem}_body.wav"
        A.shape_sound(raw, body, pitch=shape.pitch, gain=shape.gain)
        if shape.inhale > 0:
            A.concat_wavs(
                [body, A.make_silence(self.td, 0.05), A.make_inhale(self.td, shape.inhale)],
                dst,
            )
        self.stats.fx_processed += 1
        return dst

    def _emit_progress(self, turn: Turn, i: int) -> None:
        eta = None
        if self._chars_synth > 0:
            spc = self._time_synth / self._chars_synth
            eta = (self._total_chars - self._chars_done) * spc
        preview = turn.text[:60] + ("..." if len(turn.text) > 60 else "")
        event = ProgressEvent(
            index=i,
            total=len(self.turns),
            speaker=turn.speaker,
            style=turn.style,
            preview=preview,
            eta_seconds=eta,
        )
        if self.on_progress is not None:
            self.on_progress(event)  # the callback owns presentation
        else:
            log.info(
                "[%d/%d] %s%s: %s",
                i + 1,
                len(self.turns),
                turn.speaker,
                f"|{turn.style}" if turn.style else "",
                preview,
            )

    def chunk_for(self, turn: Turn) -> Path:
        i = self._turn_index[id(turn)]
        variant_tag = f"{turn.speaker}.{turn.style}" if turn.style else None
        use_variant = variant_tag is not None and variant_tag in self.voices
        voice = (
            self.voices[variant_tag]  # type: ignore[index]
            if use_variant
            else self.voices[turn.speaker]
        )
        self._emit_progress(turn, i)

        typed: list[tuple[str, Path]] = []
        for part in turn.parts:
            if isinstance(part, PausePart):
                if part.seconds > 0:
                    typed.append(("pause", A.make_silence(self.td, part.seconds)))
                continue
            if isinstance(part, SoundPart):
                sp = self.sound_piece(part, voice)
                if sp:
                    typed.append(("sound", sp))
                    self.stats.sounds += 1
                continue
            # SpeechPart — compose styles; an emotional voice variant supplies
            # the tone itself, so the turn-style's post-fx is suppressed (its
            # speed hint still applies).
            eff = self._effective_style(part, turn, use_variant)
            text = part.text
            if eff["punct"] and text and text[-1] in ".,":
                text = text[:-1] + eff["punct"]
            speed = eff["speed"] * self.opts.speed
            af = build_fx_filter(eff)
            for seg, pause in self._segments(text):
                typed.append(
                    (
                        "speech",
                        # Only speech is gated: a laugh or a sigh legitimately fails
                        # every duration/silence model built for words.
                        self.synth_cached(
                            seg,
                            voice,
                            speed,
                            fx_fingerprint(eff),
                            af,
                            gate=self.opts.qa != "off",
                        ),
                    )
                )
                if pause > 0:
                    typed.append(("pause", A.make_silence(self.td, pause)))

        return self._join_turn_pieces(typed, i)

    def _segments(self, text: str) -> list[tuple[str, float]]:
        """A speech part as (fragment, trailing pause) pairs.

        With ``internal_pauses`` off — the default — this is the whole part and no
        pause, i.e. exactly the old behaviour. With it on, the part is cut at the
        prosodic boundaries :func:`pacing.internal_breaks` finds, and each cut gets
        the silence that boundary earned.

        The default is OFF, and the reason is worth stating: every fragment is
        synthesized as its own utterance, so the engine gives each one utterance-
        final intonation. Cutting "I went home, and then I slept." in two yields two
        falling contours where the speaker meant one — a mid-clause full stop. The
        pauses land in the right places (the phonology is sound); it is the engines
        that have no way to be told "pause here, but keep the phrase open". Until
        one does, this trades one artifact for another, so the user picks.
        """
        if not self.opts.internal_pauses or not text:
            return [(text, 0.0)]
        breaks = [
            b
            for b in pacing.internal_breaks(
                text,
                scale=self.opts.internal_pause_scale,
                jitter=self.opts.gap_jitter if self.opts.pacing == "natural" else 0.0,
                seed=self.opts.seed,
            )
            if b.seconds > 0
        ]
        if not breaks:
            return [(text, 0.0)]
        out: list[tuple[str, float]] = []
        start = 0
        for b in breaks:
            fragment = text[start : b.offset].strip()
            if fragment:
                out.append((fragment, b.seconds))
            start = b.offset
        tail = text[start:].strip()
        if tail:
            out.append((tail, 0.0))
        elif out:  # the last break fell at the very end — it buys nothing
            out[-1] = (out[-1][0], 0.0)
        return out or [(text, 0.0)]

    def _effective_style(
        self, part: SpeechPart, turn: Turn, use_variant: bool
    ) -> EffectiveStyle:
        names = part.styles
        eff = merge_styles(names, self.styles_table)
        if use_variant:
            span_only = tuple(n for n in names if n != turn.style)
            eff_fx = merge_styles(span_only, self.styles_table)
            eff_fx["speed"] = eff["speed"]
            eff_fx["punct"] = eff["punct"]
            eff = eff_fx
        return eff

    def _join_turn_pieces(self, typed: list[tuple[str, Path]], i: int) -> Path:
        opts = self.opts
        piece_paths: list[Path] = []
        prev_kind: str | None = None
        for kind, path in typed:
            if prev_kind is not None and "pause" not in (prev_kind, kind):
                g = opts.sound_gap if "sound" in (prev_kind, kind) else opts.micro_gap
                if g > 0:
                    piece_paths.append(A.make_silence(self.td, g))
            piece_paths.append(path)
            prev_kind = kind

        if not piece_paths:
            return A.make_silence(self.td, 0.05)
        if len(piece_paths) == 1:
            return piece_paths[0]
        turn_wav = self.td / f"turn_{i:04d}.wav"
        if opts.declick:
            A.concat_parts_declick(piece_paths, turn_wav)
        else:
            A.concat_wavs(piece_paths, turn_wav)
        return turn_wav


def _apply_text_normalization(turns: list[Turn], opts: RenderOptions) -> None:
    """Typography -> spoken form -> acronym spelling, in that order.

    Verbalization runs BEFORE the acronym pass so a spelled-out initialism (the
    dots in "A.I.") is never mistaken for a decimal point, and before synthesis
    so the cache key covers the text the engine actually receives.
    """
    acro: dict[str, str] | None = None
    if opts.acronyms:
        acro = dict(ACRONYMS)
        if opts.pronunciations:
            acro.update(opts.pronunciations)
    if not opts.clean and acro is None and not opts.verbalize:
        return
    for t in turns:
        for part in t.parts:
            if isinstance(part, SpeechPart):
                text = clean_text(part.text) if opts.clean else part.text
                if opts.verbalize:
                    text = verbalize(text, opts.language)
                part.text = normalize_acronyms(text, acro)


def _level_speakers(
    pieces_meta: list[tuple[Path, Turn | None]], td: Path
) -> list[tuple[Path, Turn | None]]:
    """Match every speaker to one level, the way an engineer rides the faders.

    Built-in speakers and cloned references land at visibly different levels, and
    the final loudnorm can only fix the *program* average, not the balance
    between voices. The trim is STATIC per speaker, so everything we deliberately
    put inside a voice — the {quiet}/{loud}/{whisper} styles, the shaped laugh
    decays — survives intact; a dynamic normalizer would iron all of it flat.

    Leveled copies live in the render's tempdir, so the piece cache is untouched.
    """
    levels: dict[Path, float] = {}
    durations: dict[Path, float] = {}
    for piece, meta in pieces_meta:
        if meta is None or piece in levels:
            continue
        mean = A.measure_mean_volume(piece)
        if mean is None:
            continue
        levels[piece] = mean
        durations[piece] = A.probe_duration(piece) or 0.0

    by_speaker: dict[str, list[Path]] = {}
    for piece, meta in pieces_meta:
        if meta is not None and piece in levels:
            by_speaker.setdefault(meta.speaker, []).append(piece)
    if len(by_speaker) < 2:
        return pieces_meta  # nothing to balance against

    # Duration-weighted mean per speaker: a long turn should count for more than
    # a two-word interjection.
    means: dict[str, float] = {}
    for speaker, paths in by_speaker.items():
        total = sum(durations[p] for p in paths)
        if total <= 0:
            continue
        means[speaker] = sum(levels[p] * durations[p] for p in paths) / total
    if len(means) < 2:
        return pieces_meta

    ordered = sorted(means.values())
    mid = len(ordered) // 2
    target = ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) / 2

    gains = {s: max(-6.0, min(6.0, target - m)) for s, m in means.items()}
    trimmed: dict[Path, Path] = {}
    out: list[tuple[Path, Turn | None]] = []
    for i, (piece, meta) in enumerate(pieces_meta):
        gain = gains.get(meta.speaker, 0.0) if meta is not None else 0.0
        if meta is None or abs(gain) < 0.75 or piece not in levels:
            out.append((piece, meta))
            continue
        dst = trimmed.get(piece)
        if dst is None:
            dst = td / f"lvl_{i:04d}_{piece.stem[:16]}.wav"
            A.apply_filter(piece, dst, f"volume={gain:+.2f}dB")
            trimmed[piece] = dst
        out.append((dst, meta))
    for speaker, gain in sorted(gains.items()):
        if abs(gain) >= 0.75:
            log.info("level: %s %+.1f dB", speaker, gain)
    return out


def _build_timeline(pieces_meta: list[tuple[Path, Turn | None]]) -> list[Cue]:
    cum = 0.0
    timeline: list[Cue] = []
    dur_cache: dict[Path, float] = {}
    for piece, meta in pieces_meta:
        d = dur_cache.get(piece)
        if d is None:
            d = A.probe_duration(piece) or 0.0
            dur_cache[piece] = d
        if meta is not None:
            label = meta.speaker + (f" ({meta.style})" if meta.style else "")
            timeline.append(Cue(start=cum, end=cum + d, speaker=label, text=meta.text))
        cum += d
    return timeline


def render(
    script: Path | str | ParsedScript,
    output: Path | str,
    options: RenderOptions | None = None,
    *,
    engine: Engine | None = None,
    captions: Path | str | None = None,
    on_progress: ProgressCallback | None = None,
) -> RenderResult:
    """Render a dialogue script to an audio file.

    Args:
        script: Path to a DSL script / transcript JSON, or an already-parsed
            :class:`ParsedScript` (see :func:`ttsdialogue.parse_dialogue`).
        output: Output audio path (.wav/.mp3/.m4a/.ogg/.opus).
        options: Render configuration; defaults to ``RenderOptions()``.
        engine: Pre-built engine instance (it will NOT be closed for you).
            When omitted, one is created from ``options.engine`` and closed
            after the render.
        captions: Optional .srt/.vtt path, aligned to the output.
        on_progress: Callback invoked once per turn as synthesis starts.

    Returns:
        A :class:`~ttsdialogue.options.RenderResult`.

    Raises:
        OptionsError, ScriptError, StrictWarningsError, VoiceError,
        DependencyError, EngineError, SynthesisError, AudioError
    """
    opts = options or RenderOptions()
    opts.validate()
    out = Path(output)
    validate_output_path(out)
    captions_path = Path(captions) if captions is not None else None
    if captions_path and captions_path.suffix.lower() not in (".srt", ".vtt"):
        raise OptionsError(f"captions must end in .srt or .vtt, got {captions_path}")

    styles_table = merge_style_tables(opts.styles)
    sfx_lib = scan_sfx_dir(opts.sfx_dir)
    known_sounds = set(NONVERBAL) | set(sfx_lib)

    if isinstance(script, ParsedScript):
        parsed = script
    else:
        parsed = load_script(Path(script), "auto", styles_table, known_sounds)
    for w in parsed.warnings:
        log.warning("script: %s", w)
    if opts.strict and parsed.warnings:
        raise StrictWarningsError(parsed.warnings)
    turns = parsed.turns
    if not turns:
        raise ScriptError("no turns parsed from input")

    _apply_text_normalization(turns, opts)

    own_engine = engine is None
    eng = engine or make_engine(
        opts.engine,
        opts.device,
        f5_arch=opts.f5_arch,
        f5_ckpt=str(opts.f5_ckpt) if opts.f5_ckpt else None,
        f5_vocab=str(opts.f5_vocab) if opts.f5_vocab else None,
        ref_language=opts.ref_language,
        chatterbox_python=opts.chatterbox_python,
        chatterbox_model=opts.chatterbox_model,
        chatterbox_allow_dummy_watermark=opts.chatterbox_allow_dummy_watermark,
        language=opts.language,
    )
    try:
        _validate_language(eng, opts.language)
        voices = resolve_voices(parsed.speakers, opts.voices, eng)
        log.info(
            "voice mapping: %s",
            ", ".join(f"{s} -> {voices[s]}" for s in parsed.speakers),
        )
        _validate_turn_voices(turns, voices, eng)

        A.require_ffmpeg()
        eng.load()

        if opts.cache_dir:
            opts.cache_dir.mkdir(parents=True, exist_ok=True)
        out.parent.mkdir(parents=True, exist_ok=True)

        with tempfile.TemporaryDirectory(prefix="tts_") as td_str:
            td = Path(td_str)
            job = _RenderJob(
                eng, opts, styles_table, sfx_lib, voices, turns, td, on_progress
            )
            pieces_meta = assemble_pieces(
                parsed.items,
                job.chunk_for,
                silence_for=lambda s: A.make_silence(td, s),
                gap_for=_gap_fn(opts),
            )
            if opts.level_speakers:
                pieces_meta = _level_speakers(pieces_meta, td)
            pieces = [p for p, _ in pieces_meta]
            timeline = _build_timeline(pieces_meta)
            if captions_path:
                A.write_captions(
                    captions_path,
                    [(c.start, c.end, c.speaker, c.text) for c in timeline],
                )
                log.info("wrote captions: %s (%d cues)", captions_path, len(timeline))

            log.info(
                "mastering %d pieces -> %s (%s%s%s)",
                len(pieces),
                out,
                opts.master,
                ", room tone" if opts.room_tone else "",
                f", loudness {opts.loudness}" if opts.normalize else "",
            )
            A.concat_to_output(
                pieces,
                out,
                normalize=opts.normalize,
                master=opts.master,
                room_tone_db=opts.room_tone_db if opts.room_tone else None,
                # The bed is cosmetic, so it takes the render's seed when there is
                # one (reproducible) and a fixed constant otherwise — it must never
                # perturb the synthesis seed stream.
                seed=_part_seed(opts.seed, "room-tone") if opts.seed is not None else 0,
                loudness=A.resolve_loudness(opts.loudness),
            )
            # measure_output_loudness already logs the delivered figures (and warns
            # when they miss the window) — it measures what SHIPPED, after the
            # resample and the lossy encode. Logging `report` again here only said
            # the same sentence twice.
            stats = job.stats
        log.info(
            "parts: %d synthesized, %d cached, %d fx-processed, %d sounds",
            stats.synthesized,
            stats.cached,
            stats.fx_processed,
            stats.sounds,
        )
    finally:
        if own_engine:
            eng.close()

    duration = A.probe_duration(out)
    return RenderResult(
        output=out,
        duration=duration,
        stats=stats,
        warnings=list(parsed.warnings),
        timeline=timeline,
    )
