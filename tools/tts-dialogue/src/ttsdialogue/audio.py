"""ffmpeg-backed audio helpers: silence, breath, sfx leveling, fx, concat,
probe, and caption writing. All pieces are produced at SAMPLE_RATE mono s16.

Every file-producing helper writes atomically (temp file + ``os.replace``),
so a killed run or two processes sharing a cache directory can never leave a
truncated wav behind that would poison later renders.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from .const import SAMPLE_RATE
from .errors import AudioError, DependencyError, OptionsError
from .styles import pitch_filters

logger = logging.getLogger(__name__)

# Bitrates are sized for what this pipeline actually produces: 24 kHz MONO
# speech, which carries no information above 12 kHz. 192k was not just waste —
# it is illegal for MPEG-2 Layer III at 24 kHz (the cap is 160k), so libmp3lame
# silently resampled the whole program to 48 kHz to honor it.
ENCODERS: dict[str, list[str]] = {
    ".mp3": ["-c:a", "libmp3lame", "-b:a", "96k"],
    ".m4a": ["-c:a", "aac", "-b:a", "96k"],
    ".ogg": ["-c:a", "libvorbis", "-q:a", "3"],
    ".opus": ["-c:a", "libopus", "-b:a", "64k"],  # opus always decodes at 48 kHz
    ".wav": ["-c:a", "pcm_s16le"],
}

#: Master-bus modes. "dry" is the raw concatenation (what a user doing their own
#: mastering wants); "podcast" puts every voice in one shared space.
MASTER_MODES = ("dry", "podcast")

# The shared voice bus, in the only order that works:
#   de-ess BEFORE the reflections — reflections re-inject copies of every
#   sibilant, so de-essing afterwards is chasing esses you just multiplied.
# Two taps under 30 ms: inside the precedence-effect window the ear FUSES them
# with the direct sound and hears a room, not an echo. On the bus (rather than
# per part) each turn's reflection tail decays into the following gap, which is
# what actually glues the edit together.
_DEESS = "deesser=i=0.4:m=0.5:f=0.5"
# aecho is in_gain:out_gain:delays_ms:decays. out_gain scales the WHOLE result,
# so the tempting-looking 0.4 would quietly drop the entire program ~9 dB; keep
# the direct sound at unity and just add two quiet reflections, with 0.95 of
# headroom so direct+reflections cannot clip.
_REFLECTIONS = "aecho=1:0.95:17|29:0.06|0.04"

#: Room tone: band-limited pink noise, so it reads as air in a room, not as hiss.
_BED_FILTERS = "highpass=f=55,lowpass=f=4500"
#: RMS of that band-limited source at unity gain. `volume=` takes a GAIN, not a
#: target, so without this constant `room_tone_db=-57` would land ~18 dB low.
#: Measured across seeds (stable to ±0.1 dB); it lets room_tone_db mean a real level.
_BED_SOURCE_DBFS = -17.55

#: The longest reflection tap: "podcast" mastering adds this much decay tail to
#: the end of the program (a room does not stop dead at the last word either).
#: It appends to the tail only — no cue start moves, so captions stay aligned.
REFLECTION_TAIL = 0.029


@dataclass(frozen=True, slots=True)
class LoudnessTarget:
    """Where the master lands: integrated loudness, true-peak ceiling, LRA.

    ``lra`` is a *target* for loudnorm's dynamic mode. Under ``linear=true`` — the
    only mode this library ships — it is inert: a pure gain cannot change a
    programme's loudness range. It is carried because loudnorm's argument list
    demands it, and reported because R 128 s.15 n) asks for it, not because it
    steers anything.
    """

    integrated: float  # LUFS
    true_peak: float  # dBTP
    lra: float  # LU
    name: str = "custom"


#: EBU R 128 (v5, 2023) s.8 h): "the Programme Loudness Level shall be normalised
#: to a Target Level of -23.0 LUFS", and s.12 m): "the True Peak Level of a
#: programme shall not exceed -1 dBTP".
#:
#: "streaming" is the default and is NOT R128 — it is 7 LU louder than the spec
#: permits (R128 s.10 j) allows a *lower* target on purpose, never a louder one).
#: It is the right default for spoken word on headphones, and it must not be
#: described as the standard. Reach the standard with ``--loudness r128``.
LOUDNESS_PRESETS: dict[str, LoudnessTarget] = {
    "streaming": LoudnessTarget(-16.0, -1.5, 11.0, "streaming"),
    "r128": LoudnessTarget(-23.0, -1.0, 11.0, "r128"),
}
DEFAULT_LOUDNESS = "streaming"

#: R 128 s.10 i): "a tolerance of +/-0.2 LU is allowed in order to take account of
#: measurement errors". This is the QC window, so it is what we verify against.
LOUDNESS_TOLERANCE_LU = 0.2

#: R 128 s.19: "For programmes shorter than 1 minute, the use of the measure
#: Loudness Range is not recommended due to too few data points (Loudness Range is
#: based on the Short-term-Loudness values (3-seconds-window))." A dialogue render
#: is very often under a minute, so the number is suppressed rather than reported
#: as junk.
LRA_MIN_PROGRAM_SECONDS = 60.0


def resolve_loudness(name: str) -> LoudnessTarget:
    """Preset name -> target."""
    try:
        return LOUDNESS_PRESETS[name]
    except KeyError:
        raise OptionsError(
            f"loudness must be one of {sorted(LOUDNESS_PRESETS)}, got {name!r}"
        ) from None


def loudnorm_filter(
    target: LoudnessTarget,
    measured: dict[str, str] | None,
    *,
    analyse: bool = False,
) -> str:
    """The loudnorm filter string for one of the two passes.

    ``analyse=True`` is pass 1 (measure the real programme). ``measured=...`` is
    pass 2 (apply a pure gain). Neither is a one-pass filter, and there is no way
    to spell one: ``measured=None, analyse=False`` raises rather than quietly
    handing back a frame-wise AGC, which is precisely the degradation this
    library used to perform in silence.
    """
    base = f"I={target.integrated}:TP={target.true_peak}:LRA={target.lra}"
    if analyse:
        return f"{base}:print_format=json"
    if measured is None:
        raise ValueError(
            "refusing to build a one-pass loudnorm filter: it is a frame-wise AGC, "
            "not a normalization (see plan_normalization)"
        )
    return (
        f"{base}"
        f":measured_I={measured['input_i']}"
        f":measured_TP={measured['input_tp']}"
        f":measured_LRA={measured['input_lra']}"
        f":measured_thresh={measured['input_thresh']}"
        f":offset={measured['target_offset']}"
        f":linear=true"
    )


def plan_normalization(
    target: LoudnessTarget, measured: dict[str, str] | None
) -> str | None:
    """The filter to apply, or None to leave the programme alone.

    A failed measurement used to fall through to a bare ``loudnorm=I=...``, i.e. a
    one-pass dynamic AGC — it pumps the pacing gaps, breathes around loud turns,
    and flattens the {quiet}/{loud} styles and the shaped laugh decays. It did so
    with no log line. Shipping the programme un-normalized is the lesser harm, and
    saying so out loud is the point.
    """
    if measured is None:
        logger.warning(
            "loudness measurement failed; shipping WITHOUT normalization rather "
            "than degrading to a one-pass AGC (which would pump the pacing gaps)"
        )
        return None
    return loudnorm_filter(target, measured)


@dataclass(frozen=True, slots=True)
class LoudnessReport:
    """What the delivered programme actually measures.

    The numbers were parsed and thrown away before: nothing logged them, nothing
    returned them, and ``qa.py`` had no way to ask. R 128 s.15 p) is explicit that
    "Loudness Metadata shall correctly indicate the actual Programme Loudness" —
    you cannot indicate what you never kept.
    """

    target: LoudnessTarget
    integrated: float  # LUFS, as delivered
    true_peak: float  # dBTP, as delivered
    _lra: float | None = field(default=None, repr=False)
    duration: float | None = None

    def __init__(
        self,
        target: LoudnessTarget,
        integrated: float,
        true_peak: float,
        lra: float | None = None,
        duration: float | None = None,
    ) -> None:
        object.__setattr__(self, "target", target)
        object.__setattr__(self, "integrated", integrated)
        object.__setattr__(self, "true_peak", true_peak)
        object.__setattr__(self, "_lra", lra)
        object.__setattr__(self, "duration", duration)

    @property
    def lra(self) -> float | None:
        """Loudness Range — or None when the programme is too short to have one."""
        if self.duration is not None and self.duration < LRA_MIN_PROGRAM_SECONDS:
            return None
        return self._lra

    @property
    def deviation(self) -> float:
        """LU away from the integrated target (signed: positive is too loud)."""
        return self.integrated - self.target.integrated

    @property
    def within_tolerance(self) -> bool:
        """Inside R 128's QC window AND under the true-peak ceiling."""
        return (
            abs(self.deviation) <= LOUDNESS_TOLERANCE_LU
            and self.true_peak <= self.target.true_peak
        )

    @property
    def summary(self) -> str:
        lra = "n/a (<1 min)" if self.lra is None else f"{self._lra:.1f} LU"
        return (
            f"loudness [{self.target.name}]: {self.integrated:.1f} LUFS "
            f"(target {self.target.integrated:.1f}, {self.deviation:+.1f} LU), "
            f"peak {self.true_peak:.1f} dBTP "
            f"(ceiling {self.target.true_peak:.1f}), LRA {lra}"
        )


def require_ffmpeg() -> None:
    """Raise :class:`DependencyError` if ffmpeg is not on PATH."""
    if not shutil.which("ffmpeg"):
        raise DependencyError(
            "ffmpeg not found on PATH — required for silence/fx/concat.\n"
            "  Debian/Ubuntu: sudo apt install ffmpeg\n"
            "  macOS:         brew install ffmpeg"
        )


def _tmp_path(dst: Path) -> Path:
    """Same-directory temp target that keeps the destination's suffix (so
    ffmpeg still infers the container format)."""
    return dst.with_name(f".{dst.stem}.{os.getpid()}.tmp{dst.suffix}")


def _ffmpeg_write(dst: Path, args: list[str], context: str) -> None:
    """Run ``ffmpeg -y <args> <tmp>`` and atomically move tmp → dst."""
    tmp = _tmp_path(dst)
    proc = subprocess.run(
        ["ffmpeg", "-y", *args, str(tmp)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    if proc.returncode != 0:
        tmp.unlink(missing_ok=True)
        raise AudioError(f"{context}:\n{(proc.stderr or '')[-2000:]}")
    tmp.replace(dst)


def make_silence(td: Path, seconds: float, sample_rate: int = SAMPLE_RATE) -> Path:
    out = td / f"silence_{round(seconds * 1000)}ms.wav"
    if out.is_file():
        return out
    _ffmpeg_write(
        out,
        [
            "-f",
            "lavfi",
            "-i",
            f"anullsrc=r={sample_rate}:cl=mono",
            "-t",
            f"{seconds:g}",
            "-c:a",
            "pcm_s16le",
        ],
        f"ffmpeg silence ({seconds:g}s) failed",
    )
    return out


def make_breath(td: Path, seconds: float = 0.45) -> Path:
    """Procedural breath: band-shaped pink noise with fade in/out."""
    out = td / f"breath_{int(seconds * 1000)}ms.wav"
    if out.is_file():
        return out
    fade = seconds * 0.4
    _ffmpeg_write(
        out,
        [
            "-f",
            "lavfi",
            "-i",
            f"anoisesrc=color=pink:duration={seconds:g}:sample_rate={SAMPLE_RATE}",
            "-af",
            (
                f"highpass=f=400,lowpass=f=2000,volume=-21dB,"
                f"afade=t=in:d={fade:g},afade=t=out:st={seconds - fade:g}:d={fade:g}"
            ),
            "-ac",
            "1",
            "-c:a",
            "pcm_s16le",
        ],
        "ffmpeg breath synthesis failed",
    )
    return out


def make_inhale(td: Path, seconds: float = 0.34) -> Path:
    """The in-breath that closes a laugh.

    Laughter research treats the inhalation as part of the laugh episode, not a
    separate event — a bout of exhaled "calls" ends with an audible catch of
    breath. Shaped like one: band-limited pink noise, fast attack, slow release.
    """
    out = td / f"inhale_{int(seconds * 1000)}ms.wav"
    if out.is_file():
        return out
    _ffmpeg_write(
        out,
        [
            "-f",
            "lavfi",
            "-i",
            f"anoisesrc=color=pink:duration={seconds:g}:sample_rate={SAMPLE_RATE}",
            "-af",
            (
                f"highpass=f=350,lowpass=f=2600,volume=-19dB,"
                f"afade=t=in:d={seconds * 0.18:g},"
                f"afade=t=out:st={seconds * 0.35:g}:d={seconds * 0.65:g}"
            ),
            "-ac",
            "1",
            "-c:a",
            "pcm_s16le",
        ],
        "ffmpeg inhale synthesis failed",
    )
    return out


def detect_segments(
    src: Path, floor_db: float = -45.0, min_gap: float = 0.035, min_seg: float = 0.04
) -> list[tuple[float, float]]:
    """Find where the sound actually is, by asking ffmpeg where it isn't.

    Engines pad a synthesized clip with silence — on a short non-verbal sound
    that padding can be a third of the file. Returns (start, end) spans of
    audible content; empty if nothing is detectable.
    """
    proc = subprocess.run(
        [
            "ffmpeg",
            "-i",
            str(src),
            "-af",
            f"silencedetect=noise={floor_db}dB:d={min_gap}",
            "-f",
            "null",
            "-",
        ],
        capture_output=True,
        text=True,
    )
    dur = probe_duration(src)
    if not dur:
        return []
    silences: list[tuple[float, float]] = []
    start: float | None = None
    for m in re.finditer(r"silence_(start|end):\s*(-?[\d.]+)", proc.stderr):
        if m.group(1) == "start":
            start = float(m.group(2))
        elif start is not None:
            silences.append((start, float(m.group(2))))
            start = None
    if start is not None:  # a silence running to the end of the file
        silences.append((start, dur))

    segments: list[tuple[float, float]] = []
    cursor = 0.0
    for s0, s1 in silences:
        if s0 - cursor > min_seg:
            segments.append((cursor, s0))
        cursor = s1
    if dur - cursor > min_seg:
        segments.append((cursor, dur))
    return segments


def _slice_for_ramp(
    segments: list[tuple[float, float]], min_slices: int, min_len: float = 0.12
) -> list[tuple[float, float]]:
    """Ensure enough slices to carry a ramp: halve the longest span until there
    are ``min_slices`` of them (an engine often runs two calls together, leaving
    too few natural boundaries to decay across)."""
    slices = list(segments)
    while len(slices) < min_slices:
        i = max(range(len(slices)), key=lambda k: slices[k][1] - slices[k][0])
        a, b = slices[i]
        if b - a < min_len:
            break
        mid = (a + b) / 2
        slices[i : i + 1] = [(a, mid), (mid, b)]
    return slices


def shape_sound(
    src: Path,
    dst: Path,
    pitch: tuple[float, float] = (0.0, 0.0),
    gain: tuple[float, float] = (0.0, 0.0),
    declick: float = 0.006,
) -> None:
    """Trim engine padding and ramp pitch/gain across a sound's own segments.

    A laughter *bout* is a run of calls with gradually decreasing pitch and
    amplitude; a flat, constant-level read is the single biggest reason
    synthesized laughs sound mechanical. So each detected segment gets its own
    pitch and gain, interpolated from ``pitch[0]``/``gain[0]`` on the first to
    ``pitch[1]``/``gain[1]`` on the last — a staircase, since a static ffmpeg
    graph cannot glide. The original inter-segment gaps (the rhythm) are kept;
    the padded tail is dropped.
    """
    segments = detect_segments(src)
    if not segments:  # undetectable (very quiet, or no ffprobe) — flat fallback
        chain = [*pitch_filters(pitch[0]), f"volume={gain[0]:+.2f}dB"]
        apply_filter(src, dst, ",".join(chain) or "anull")
        return
    slices = _slice_for_ramp(segments, min_slices=3)
    n = len(slices)
    fc = [f"[0:a]asplit={n}" + "".join(f"[s{i}]" for i in range(n))]
    for i, (a, b) in enumerate(slices):
        t = i / max(1, n - 1)  # 0 -> 1 across the sound
        p = pitch[0] + (pitch[1] - pitch[0]) * t
        g = gain[0] + (gain[1] - gain[0]) * t
        bits = [
            f"atrim=start={a:.4f}:end={b:.4f}",
            "asetpts=PTS-STARTPTS",
            *pitch_filters(p),
            f"volume={g:+.2f}dB",
            # fade both edges (the areverse trick fades the tail without
            # needing its duration) so the level steps never click
            f"afade=t=in:d={declick}",
            "areverse",
            f"afade=t=in:d={declick}",
            "areverse",
        ]
        if i < n - 1:  # put the original gap back — the rhythm is the point
            gap = slices[i + 1][0] - b
            if gap > 0.001:
                bits.append(f"apad=pad_dur={gap:.4f}")
        fc.append(f"[s{i}]" + ",".join(bits) + f"[c{i}]")
    fc.append("".join(f"[c{i}]" for i in range(n)) + f"concat=n={n}:v=0:a=1[out]")
    _ffmpeg_write(
        dst,
        [
            "-i",
            str(src),
            "-filter_complex",
            ";".join(fc),
            "-map",
            "[out]",
            "-ar",
            str(SAMPLE_RATE),
            "-ac",
            "1",
            "-c:a",
            "pcm_s16le",
        ],
        "ffmpeg sound shaping failed",
    )


def apply_filter(src: Path, dst: Path, af: str) -> None:
    """Apply an ffmpeg ``-af`` chain, re-normalizing to pipeline format."""
    _ffmpeg_write(
        dst,
        [
            "-i",
            str(src),
            "-af",
            af,
            "-ar",
            str(SAMPLE_RATE),
            "-ac",
            "1",
            "-c:a",
            "pcm_s16le",
        ],
        f"ffmpeg fx failed ({af})",
    )


def measure_mean_volume(src: Path) -> float | None:
    """RMS level (dBFS) via ffmpeg volumedetect."""
    proc = subprocess.run(
        ["ffmpeg", "-i", str(src), "-af", "volumedetect", "-f", "null", "-"],
        capture_output=True,
        text=True,
    )
    m = re.search(r"mean_volume:\s*(-?[\d.]+)\s*dB", proc.stderr)
    return float(m.group(1)) if m else None


def convert_to_pipeline_format(
    src: Path, dst: Path, target_dbfs: float | None = None
) -> None:
    """Any user SFX file → 24 kHz mono s16 wav (concat compatibility).

    With ``target_dbfs``, RMS-match toward the speech level so a hot
    laugh.wav doesn't blast over the dialogue. (Plain gain via volumedetect,
    not loudnorm: loudnorm's integrated measurement is unreliable on the
    sub-3-second clips most SFX are.)
    """
    args = ["-i", str(src)]
    if target_dbfs is not None:
        mean = measure_mean_volume(src)
        if mean is not None:
            gain = max(-20.0, min(20.0, target_dbfs - mean))
            if abs(gain) > 0.5:
                args += ["-af", f"volume={gain:+.2f}dB"]
    args += ["-ar", str(SAMPLE_RATE), "-ac", "1", "-c:a", "pcm_s16le"]
    _ffmpeg_write(dst, args, f"ffmpeg sfx convert failed for {src}")


def concat_wavs(chunks: list[Path], out: Path) -> None:
    """Lossless intra-turn concat (pcm in, pcm out)."""
    concat_to_output(chunks, out, normalize=False)


def concat_parts_declick(parts: list[Path], out: Path, fade: float = 0.008) -> None:
    """Join turn parts with tiny fade-in/out on each, killing boundary clicks
    from fx-induced level jumps. The areverse/afade/areverse trick fades the
    tail without needing its duration; a concat filter then joins them."""
    n = len(parts)
    if n == 1:
        shutil.copyfile(parts[0], out)
        return
    args: list[str] = []
    for p in parts:
        args += ["-i", str(p)]
    fc = []
    for i in range(n):
        fc.append(f"[{i}:a]afade=t=in:d={fade},areverse,afade=t=in:d={fade},areverse[a{i}]")
    fc.append("".join(f"[a{i}]" for i in range(n)) + f"concat=n={n}:v=0:a=1[out]")
    args += [
        "-filter_complex",
        ";".join(fc),
        "-map",
        "[out]",
        "-ar",
        str(SAMPLE_RATE),
        "-ac",
        "1",
        "-c:a",
        "pcm_s16le",
    ]
    _ffmpeg_write(out, args, "ffmpeg declick concat failed")


def _master_inputs(
    list_file: Path, room_tone_db: float | None, seed: int | None
) -> list[str]:
    """Input args: the concat demuxer, plus an infinite noise source for the bed."""
    args = ["-f", "concat", "-safe", "0", "-i", str(list_file)]
    if room_tone_db is not None:
        args += [
            "-f",
            "lavfi",
            "-i",
            f"anoisesrc=color=pink:r={SAMPLE_RATE}:seed={seed if seed is not None else 0}",
        ]
    return args


def _master_graph(master: str, room_tone_db: float | None, loudnorm: str | None) -> str:
    """The master bus:  voice -> [de-ess -> reflections] -> +room tone -> loudness.

    The bed is mixed in AFTER the reflections on purpose — the bed *is* the room,
    so running it through a reverb would be reverberating the room itself.
    """
    if master not in MASTER_MODES:
        raise OptionsError(f"master must be one of {MASTER_MODES}, got {master!r}")
    voice = [_DEESS, _REFLECTIONS] if master == "podcast" else ["anull"]
    parts = ["[0:a]" + ",".join(voice) + "[vox]"]
    last = "[vox]"
    if room_tone_db is not None:
        gain = room_tone_db - _BED_SOURCE_DBFS  # target level -> source gain
        parts.append(f"[1:a]{_BED_FILTERS},volume={gain:.2f}dB[bed]")
        # duration=first ends the (infinite) bed with the program; normalize=0
        # stops amix from applying its automatic -6 dB per-input attenuation.
        parts.append("[vox][bed]amix=inputs=2:duration=first:normalize=0[mix]")
        last = "[mix]"
    post = [f"loudnorm={loudnorm}"] if loudnorm else []
    # loudnorm upsamples to 192 kHz internally for true-peak detection and never
    # comes back down; without this every normalized .wav shipped at 192 kHz.
    post.append(f"aresample={SAMPLE_RATE}")
    parts.append(last + ",".join(post) + "[out]")
    return ";".join(parts)


def _measure_loudness(inputs: list[str], graph: str) -> dict[str, str] | None:
    """Analysis pass for two-pass loudnorm. None if the measurement is unusable."""
    proc = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            *inputs,
            "-filter_complex",
            graph,
            "-map",
            "[out]",
            "-f",
            "null",
            "-",
        ],
        capture_output=True,
        text=True,
    )
    blocks = re.findall(r"\{[^{}]*\}", proc.stderr or "", re.DOTALL)
    for block in reversed(blocks):
        try:
            data = json.loads(block)
        except json.JSONDecodeError:
            continue
        if "input_i" not in data:
            continue
        # A silent or near-silent program measures as -inf; linear=true would
        # then ask for an infinite gain. Fall back to the single pass.
        if any(not _finite(data.get(k)) for k in ("input_i", "input_tp", "input_thresh")):
            return None
        return {str(k): str(v) for k, v in data.items()}
    return None


def _finite(value: object) -> bool:
    try:
        return math.isfinite(float(str(value)))
    except (TypeError, ValueError):
        return False


def concat_to_output(
    chunks: list[Path],
    out: Path,
    normalize: bool,
    *,
    master: str = "dry",
    room_tone_db: float | None = None,
    seed: int | None = None,
    loudness: LoudnessTarget | None = None,
) -> LoudnessReport | None:
    """Concat-demuxer join of ready pieces into the final container, through the
    master bus.

    Defaults reproduce a bare concatenation exactly, so the intra-turn joins that
    go through :func:`concat_wavs` stay untouched — mastering belongs to the
    finished program, not to its parts.
    """
    enc = ENCODERS.get(out.suffix.lower())
    if enc is None:
        raise OptionsError(
            f"unsupported output format {out.suffix!r}; choose from {sorted(ENCODERS)}"
        )
    if master not in MASTER_MODES:
        raise OptionsError(f"master must be one of {MASTER_MODES}, got {master!r}")
    list_file = _tmp_path(out.with_suffix(".concat.txt"))

    def q(p: Path) -> str:
        return str(p.resolve()).replace("'", "'\\''")

    list_file.write_text("\n".join(f"file '{q(p)}'" for p in chunks))
    inputs = _master_inputs(list_file, room_tone_db, seed)
    target = loudness or LOUDNESS_PRESETS[DEFAULT_LOUDNESS]
    try:
        loudnorm: str | None = None
        if normalize:
            # Two passes: measure the real program, then apply a pure gain +
            # true-peak limit. One-pass loudnorm is a frame-wise AGC that pumps
            # the pacing gaps and breathes around loud turns — an artifact in
            # its own right, and it would flatten the {quiet}/{loud} styles and
            # the shaped laugh decays we deliberately put there. If the measuring
            # pass fails, plan_normalization ships the program UNNORMALIZED and
            # says so; it does not quietly fall back to the AGC.
            measured = _measure_loudness(
                inputs,
                _master_graph(
                    master,
                    room_tone_db,
                    loudnorm_filter(target, measured=None, analyse=True),
                ),
            )
            loudnorm = plan_normalization(target, measured)
        args = [
            *inputs,
            "-filter_complex",
            _master_graph(master, room_tone_db, loudnorm),
            "-map",
            "[out]",
            *enc,
        ]
        _ffmpeg_write(out, args, "ffmpeg concat failed")
    finally:
        list_file.unlink(missing_ok=True)

    if loudnorm is None:
        return None
    # Verify what actually SHIPPED, not what we asked for. The true-peak ceiling is
    # enforced before the resample and the lossy encode, and both can push the
    # decoded peak back above it (R 128 s.14: "Permitted Maximum True Peak Levels
    # may be lower for different distribution systems and data reduction rates").
    return measure_output_loudness(out, target)


def measure_output_loudness(path: Path, target: LoudnessTarget) -> LoudnessReport | None:
    """Measure a finished file and report it against ``target`` (None if unmeasurable)."""
    analyse = loudnorm_filter(target, measured=None, analyse=True)
    measured = _measure_loudness(["-i", str(path)], f"[0:a]loudnorm={analyse}[out]")
    if not measured:
        logger.warning("could not verify delivered loudness of %s", path.name)
        return None
    try:
        report = LoudnessReport(
            target=target,
            integrated=float(measured["input_i"]),
            true_peak=float(measured["input_tp"]),
            lra=(
                float(measured["input_lra"]) if _finite(measured.get("input_lra")) else None
            ),
            duration=probe_duration(path),
        )
    except (KeyError, ValueError):
        logger.warning("could not parse delivered loudness of %s", path.name)
        return None
    if report.within_tolerance:
        logger.info("%s", report.summary)
    else:
        logger.warning("%s — OUTSIDE tolerance", report.summary)
    return report


def probe_duration(path: Path) -> float | None:
    if not shutil.which("ffprobe"):
        return None
    proc = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "csv=p=0",
            str(path),
        ],
        capture_output=True,
        text=True,
    )
    try:
        return float(proc.stdout.strip())
    except ValueError:
        return None


def fmt_ts(seconds: float, sep: str = ",") -> str:
    seconds = max(0.0, seconds)
    ms = round((seconds - int(seconds)) * 1000)
    if ms == 1000:
        ms = 0
        seconds = int(seconds) + 1
    h, rem = divmod(int(seconds), 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}{sep}{ms:03d}"


def write_captions(path: Path, timeline: list[tuple[float, float, str, str]]) -> None:
    """timeline: (start, end, speaker, text) per turn, aligned to the output."""
    suffix = path.suffix.lower()
    if suffix == ".srt":
        parts = [
            f"{i}\n{fmt_ts(s)} --> {fmt_ts(e)}\n[{spk}] {txt}\n"
            for i, (s, e, spk, txt) in enumerate(timeline, start=1)
        ]
        path.write_text("\n".join(parts), encoding="utf-8")
    elif suffix == ".vtt":
        parts = ["WEBVTT\n"]
        parts += [
            f"{fmt_ts(s, '.')} --> {fmt_ts(e, '.')}\n[{spk}] {txt}\n"
            for s, e, spk, txt in timeline
        ]
        path.write_text("\n".join(parts), encoding="utf-8")
    else:
        raise OptionsError(f"captions must be .srt or .vtt, got {path.suffix!r}")
