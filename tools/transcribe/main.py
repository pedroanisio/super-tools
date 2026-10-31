#!/usr/bin/env python3
"""Transcribe audio/video files to text using faster-whisper (local, no API key).

Outputs alongside the source (or into --output-dir). Each run is stamped
with a short session id so repeated runs never overwrite each other:
    <name>.<sid>.txt   plain text (speaker-grouped paragraphs when --diarize)
    <name>.<sid>.srt   SubRip subtitles ("[Speaker A]" prefixes when --diarize)
    <name>.<sid>.vtt   WebVTT subtitles
    <name>.<sid>.json  structured segments (start/end/speaker/text/words)
The id is a time-ordered tag (so runs sort chronologically); override it
with --session-id for reproducible names.

Speaker diarization (--diarize) tags each segment with a stable speaker
label (Speaker A, Speaker B, ...) consistent across the whole file:
segments are embedded as speaker vectors and clustered globally, then
labels are assigned in order of first appearance.

Diarization backends (--diarize-backend):
    auto         resemblyzer if installed, else builtin (default)
    resemblyzer  neural GE2E speaker embeddings — best quality.
                 `pip install resemblyzer` (weights ship in the wheel; no
                 HuggingFace token or download needed, keeping with this
                 script's local/no-API-key premise).
    builtin      MFCC + pitch statistics, numpy/scipy only. Decent on
                 clean recordings with acoustically distinct speakers;
                 weaker than the neural backend on similar voices.

Notes and limits: a single Whisper segment is assiged one speaker, so a
mid-segment speaker change (rare with VAD on, since turns usually pause)
is not split. For best-in-class diarization use pyannote.audio — not the
default here because its models require a HuggingFace access token.
"""

from __future__ import annotations

# MANPAGE >>>
# NAME
#     transcribe — transcribe audio/video to text/SRT/VTT/JSON (faster-whisper, local)
# NEEDS
#     binary: python3; faster-whisper and model; ffmpeg for extra containers; credential: Hugging Face token for gated diarization models; service: model download on first use.
# SYNOPSIS
#     transcribe INPUT... [-m MODEL] [-l LANG] [-d auto|cpu|cuda] [-c TYPE]
#               [-f FORMATS] [-o DIR] [--word-timestamps] [--diarize]
#               [--speakers N] [--diarize-backend auto|resemblyzer|builtin]
# DESCRIPTION
#     Local speech-to-text via faster-whisper — no API key, no network. Writes
#     one or more of txt/srt/vtt/json next to each source (or into -o DIR), each
#     stamped with a time-ordered session id so reruns never overwrite. Optional
#     speaker diarization (--diarize) tags segments with stable labels (Speaker
#     A, B, ...) by embedding and globally clustering them: the resemblyzer
#     neural backend if installed, else a builtin MFCC+pitch backend (numpy/scipy
#     only). Default device is auto (CUDA if available, else CPU) at int8.
# OPTIONS
#     -m, --model NAME        tiny|base|small|medium|large-v3 (default base)
#     -l, --language CODE     e.g. en, pt, es (default: auto-detect)
#     -d, --device DEV        auto|cpu|cuda (default auto)
#     -c, --compute-type T    int8|int8_float16|float16|float32 (default int8)
#     -f, --formats LIST      comma list from txt,srt,vtt,json (default txt,srt)
#     -o, --output-dir DIR    output directory (default: beside each source)
#     --threads N             CPU threads for inference (default 0: the library's own)
#     --no-vad                turn off voice-activity filtering (vad_filter, which skips non-speech audio)
#     --word-timestamps       per-word timestamps (in the JSON output)
#     --initial-prompt TEXT   bias decoding with names/jargon/style
#     --skip-existing         skip files whose outputs already exist
#     --session-id ID         fixed id for reproducible output names
#     --diarize               tag segments with speaker labels
#     --speakers N            exact speaker count (else estimated)
#     --max-speakers N        upper bound when estimating (default 8)
#     --diarize-backend B     auto|resemblyzer|builtin
#     --diarize-threshold X   force a fixed cosine cut instead of silhouette
#     -h, --help              show this manpage
# EXIT STATUS
#     0    all ok
#     1    missing dependency
#     2    usage error (bad option, missing argument, invalid value)
#     3    no input files or one or more files failed
#     130  interrupted
# ENVIRONMENT
#     ST_RUN_ID etc. set by the launcher; the launcher also adds the venv's
#     bundled NVIDIA libs to LD_LIBRARY_PATH so CUDA works when present.
#     ffmpeg on PATH helps decode exotic containers (PyAV is tried first).
# KEYWORDS
#     transcribe speech text whisper faster-whisper subtitles srt vtt json
#     diarization speaker audio stt captions local offline asr
# SEE ALSO
#     karaoke-subs - media-dl - to-mp3 - make-video - st-man
# MANPAGE <<<

import argparse
import json
import math
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

try:
    from faster_whisper import WhisperModel
except ImportError as _exc:
    _MISSING_DEPENDENCY: ImportError | None = _exc
else:
    _MISSING_DEPENDENCY = None

MEDIA_EXTS = {".mp3", ".wav", ".m4a", ".flac", ".ogg", ".opus", ".wma", ".aac",
              ".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v"}
FORMATS = ("txt", "srt", "vtt", "json")
SAMPLE_RATE = 16000


@dataclass
class Segment:
    start: float
    end: float
    text: str
    words: list | None = None       # [{start, end, word, probability}] if requested
    speaker: int | None = None      # cluster index, stable over the file


# ─────────────────────────────────────────────────────────────────────────────
# Formatting helpers
# ─────────────────────────────────────────────────────────────────────────────

def fmt_timestamp(seconds: float, sep: str = ",") -> str:
    """HH:MM:SS,mmm (SRT, sep=',') or HH:MM:SS.mmm (VTT, sep='.')."""
    seconds = max(0.0, seconds)
    ms = int(round((seconds - int(seconds)) * 1000))
    if ms == 1000:                       # float edge: 59.9996 → carry the second
        ms = 0
        seconds = int(seconds) + 1
    h, rem = divmod(int(seconds), 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}{sep}{ms:03d}"


def speaker_name(idx: int) -> str:
    """0 → 'Speaker A' ... 25 → 'Speaker Z', then 'Speaker 27', ..."""
    if 0 <= idx < 26:
        return f"Speaker {chr(ord('A') + idx)}"
    return f"Speaker {idx + 1}"


def make_session_id() -> str:
    """Short per-run tag, e.g. 'la0bcd' — a base-36 wall-clock stamp (so
    filenames from different runs sort chronologically) plus two random
    chars to avoid collisions when runs land in the same second."""
    chars = "0123456789abcdefghijklmnopqrstuvwxyz"
    n, stamp = int(time.time()), ""
    while n:
        n, r = divmod(n, 36)
        stamp = chars[r] + stamp
    return stamp[-6:] + uuid.uuid4().hex[:2]


# ─────────────────────────────────────────────────────────────────────────────
# Transcription
# ─────────────────────────────────────────────────────────────────────────────

def transcribe(src: Path, model: WhisperModel, language: str | None,
               vad: bool, word_timestamps: bool = False,
               initial_prompt: str | None = None):
    """Run Whisper; returns (list[Segment], info). Streams progress to stderr."""
    # Decode here so transcription gets the same fallbacks as diarization. Passing
    # a path lets faster-whisper call PyAV directly, which can fail when the installed
    # PyAV no longer accepts its metadata_errors keyword.
    audio = load_audio(src, SAMPLE_RATE)
    raw_segments, info = model.transcribe(
        audio,
        language=language,
        vad_filter=vad,
        beam_size=5,
        word_timestamps=word_timestamps,
        initial_prompt=initial_prompt,
    )
    print(f"  detected language: {info.language} (p={info.language_probability:.2f}), "
          f"duration: {info.duration:.1f}s", file=sys.stderr)

    duration = max(1e-6, info.duration)
    segments: list[Segment] = []
    for seg in raw_segments:
        words = None
        if word_timestamps and seg.words:
            words = [{"start": w.start, "end": w.end,
                      "word": w.word, "probability": w.probability}
                     for w in seg.words]
        segments.append(Segment(start=seg.start, end=seg.end,
                                text=seg.text.strip(), words=words))
        pct = min(100.0, seg.end / duration * 100.0)
        print(f"  [{fmt_timestamp(seg.end)}] ({pct:3.0f}%) {segments[-1].text}",
              file=sys.stderr)
    return segments, info


# ─────────────────────────────────────────────────────────────────────────────
# Audio loading (for transcription and diarization)
# ─────────────────────────────────────────────────────────────────────────────

def load_audio(src: Path, sr: int = SAMPLE_RATE):
    """Decode any audio/video file to mono float32 at `sr`.

    Tries faster-whisper's PyAV decoder (handles every container Whisper
    itself can read), then the ffmpeg CLI, then stdlib wave for plain WAVs.
    """
    import numpy as np

    try:
        from faster_whisper.audio import decode_audio
        return np.asarray(decode_audio(str(src), sampling_rate=sr), dtype=np.float32)
    except Exception:
        pass

    import shutil
    import subprocess
    if shutil.which("ffmpeg"):
        proc = subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-i", str(src),
             "-f", "f32le", "-ac", "1", "-ar", str(sr), "-"],
            capture_output=True)
        if proc.returncode == 0 and proc.stdout:
            return np.frombuffer(proc.stdout, dtype=np.float32).copy()

    if src.suffix.lower() == ".wav":
        import wave
        with wave.open(str(src), "rb") as wf:
            if wf.getsampwidth() == 2:
                pcm = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16)
                pcm = pcm.reshape(-1, wf.getnchannels()).mean(axis=1) / 32768.0
                src_sr = wf.getframerate()
                if src_sr != sr:                  # naive linear resample
                    t = np.linspace(0, len(pcm) - 1, int(len(pcm) * sr / src_sr))
                    pcm = np.interp(t, np.arange(len(pcm)), pcm)
                return pcm.astype(np.float32)

    raise RuntimeError(f"could not decode audio from {src} "
                       "(PyAV failed and no ffmpeg on PATH)")


# ─────────────────────────────────────────────────────────────────────────────
# Diarization — embed each segment as a speaker vector, cluster globally
# ─────────────────────────────────────────────────────────────────────────────

# Short segments (one-word backchannels: "Right.", "Yeah.") make terrible
# speaker embeddings and wreck the speaker-count estimate. Two guards:
#   * MIN_EMBED_DUR  — widen any span shorter than this with REAL surrounding
#     audio before embedding, so the encoder has enough signal to work with.
#   * MIN_RELIABLE_DUR — only segments at least this long get a vote on how
#     many speakers there are; shorter ones are assigned to the nearest
#     established speaker afterward instead of spawning spurious clusters.
MIN_EMBED_DUR = 1.5
MIN_RELIABLE_DUR = 1.0


def _widen_spans(spans, total_dur, min_dur=MIN_EMBED_DUR):
    """Grow each (start, end) shorter than min_dur symmetrically, clamped to
    [0, total_dur], pulling in genuine adjacent audio rather than padding.

    Every returned span is clamped into [0, total_dur] with positive width —
    including already-long ones — so a segment whose timestamps run past the
    decoded audio (Whisper/VAD can report a span a hair beyond EOF) still maps
    to a valid, non-empty clip instead of an empty slice."""
    out = []
    lo_cap = max(0.0, total_dur - min_dur)
    for s, e in spans:
        s2, e2 = min(max(0.0, s), total_dur), min(max(0.0, e), total_dur)
        if e2 - s2 < min_dur:
            pad = (min_dur - (e2 - s2)) / 2.0
            s2, e2 = max(0.0, s2 - pad), min(total_dur, e2 + pad)
            if e2 - s2 < min_dur:                 # hit a file edge — extend the other way
                if s2 <= 0.0:
                    e2 = min(total_dur, min_dur)
                else:
                    s2 = lo_cap
        if e2 <= s2:                              # degenerate (audio shorter than min_dur)
            s2, e2 = lo_cap, total_dur
        out.append((s2, e2))
    return out


def _resolve_device(device: str) -> str:
    """Map the CLI device choice to a concrete torch device for resemblyzer."""
    if device in ("auto", "cuda"):
        try:
            import torch
            if torch.cuda.is_available():
                return "cuda"
        except Exception:
            pass
        if device == "cuda":
            print("  diarize: CUDA requested but unavailable — using CPU.",
                  file=sys.stderr)
    return "cpu"


def _embed_resemblyzer(audio, sr, spans, device="auto"):
    """Neural GE2E embeddings (256-dim) via resemblyzer."""
    import numpy as np
    from resemblyzer import VoiceEncoder, preprocess_wav

    dev = _resolve_device(device)
    print(f"  diarize: resemblyzer on {dev}", file=sys.stderr)
    encoder = VoiceEncoder(dev, verbose=False)
    embeds = []
    for s, e in spans:
        clip = audio[int(s * sr):int(e * sr)]
        try:
            wav = preprocess_wav(clip, source_sr=sr)
        except Exception:
            wav = clip
        if len(wav) < int(0.3 * sr):              # too short after trimming
            wav = np.pad(clip, (0, max(0, int(0.5 * sr) - len(clip))), mode="reflect")
        embeds.append(encoder.embed_utterance(wav))
    return np.stack(embeds)


def _mel_filterbank(n_filters, n_fft, sr, fmin=50.0, fmax=7600.0):
    import numpy as np

    def hz_to_mel(f):
        return 2595.0 * np.log10(1.0 + np.asarray(f) / 700.0)

    def mel_to_hz(m):
        return 700.0 * (10.0 ** (np.asarray(m) / 2595.0) - 1.0)

    mels = np.linspace(hz_to_mel(fmin), hz_to_mel(min(fmax, sr / 2)), n_filters + 2)
    bins = np.floor((n_fft + 1) * mel_to_hz(mels) / sr).astype(int)
    fb = np.zeros((n_filters, n_fft // 2 + 1), dtype=np.float64)
    for i in range(n_filters):
        lo, ctr, hi = bins[i], bins[i + 1], bins[i + 2]
        if ctr == lo:
            ctr += 1
        if hi == ctr:
            hi += 1
        fb[i, lo:ctr] = (np.arange(lo, ctr) - lo) / (ctr - lo)
        fb[i, ctr:hi] = (hi - np.arange(ctr, hi)) / (hi - ctr)
    return fb


def _pitch_stats(clip, sr):
    """(median, IQR) of log2 F0 over voiced frames via autocorrelation."""
    import numpy as np

    frame = int(0.04 * sr)
    hop = int(0.02 * sr)
    lag_min = int(sr / 400)                       # 400 Hz ceiling
    lag_max = int(sr / 60)                        # 60 Hz floor
    f0s = []
    for off in range(0, max(1, len(clip) - frame), hop):
        x = clip[off:off + frame]
        x = x - x.mean()
        r0 = float(np.dot(x, x))
        if r0 < 1e-8:
            continue
        ac = np.correlate(x, x, mode="full")[len(x) - 1:]
        if lag_max >= len(ac):
            continue
        seg = ac[lag_min:lag_max]
        peak = int(np.argmax(seg)) + lag_min
        if ac[peak] / r0 > 0.35:                  # voiced
            f0s.append(sr / peak)
    if not f0s:
        return 0.0, 0.0
    lf = np.log2(np.asarray(f0s))
    return float(np.median(lf)), float(np.percentile(lf, 75) - np.percentile(lf, 25))


_FB_CACHE: dict = {}


def _embed_builtin(audio, sr, spans):
    """MFCC mean+std plus pitch statistics — numpy/scipy only."""
    import numpy as np
    from scipy.fft import dct, rfft

    n_fft, frame, hop, n_mels, n_ceps = 512, int(0.025 * sr), int(0.010 * sr), 40, 20
    key = (n_mels, n_fft, sr)
    if key not in _FB_CACHE:
        _FB_CACHE[key] = _mel_filterbank(n_mels, n_fft, sr)
    fb = _FB_CACHE[key]
    win = np.hamming(frame)

    embeds = []
    for s, e in spans:
        clip = audio[int(s * sr):int(e * sr)].astype(np.float64)
        if len(clip) > 6 * sr:                    # analyze the middle 6 s
            c0 = (len(clip) - 6 * sr) // 2
            clip = clip[c0:c0 + 6 * sr]
        if len(clip) < 3 * frame:                 # too short — or empty if the span
            clip = np.pad(clip, (0, 3 * frame - len(clip)),  # fell past decoded EOF
                          mode="reflect" if len(clip) else "constant")
        y = clip.copy()
        y[1:] -= 0.97 * y[:-1]                    # pre-emphasis

        frames = np.lib.stride_tricks.sliding_window_view(y, frame)[::hop] * win
        power = np.abs(rfft(frames, n=n_fft, axis=1)) ** 2
        mel = np.log(power @ fb.T + 1e-10)
        mfcc = dct(mel, type=2, norm="ortho", axis=1)[:, 1:n_ceps]
        p_med, p_iqr = _pitch_stats(clip, sr)
        embeds.append(np.concatenate([
            mfcc.mean(axis=0), mfcc.std(axis=0), [p_med * 4.0, p_iqr * 2.0]]))
    return np.stack(embeds)


# When the speaker count is unknown we pick k by silhouette rather than a
# fixed cosine cut: on real audio the within- and between-speaker distance
# distributions overlap heavily (no threshold separates them), but silhouette
# is scale-invariant and peaks at the natural cluster count. SIL_MIN is the
# floor below which we declare a single speaker (best 2-way split too weak to
# be real). --diarize-threshold overrides this with an explicit distance cut.
SIL_MIN = 0.20


def _silhouette_cosine(D, labels) -> float:
    """Mean silhouette over a precomputed square cosine-distance matrix.
    Singleton clusters score 0, which discourages spurious 1-point splits."""
    import numpy as np

    labels = np.asarray(labels)
    uniq = np.unique(labels)
    n = len(labels)
    means = np.empty((n, len(uniq)))              # mean dist from each pt to each cluster
    sizes = np.empty(len(uniq), dtype=int)
    for j, c in enumerate(uniq):
        mask = labels == c
        sizes[j] = int(mask.sum())
        means[:, j] = D[:, mask].mean(axis=1)
    cidx = {c: j for j, c in enumerate(uniq)}
    sil = np.zeros(n)
    for i in range(n):
        j = cidx[labels[i]]
        if sizes[j] <= 1:
            continue                              # singleton → 0
        a = means[i, j] * sizes[j] / (sizes[j] - 1)   # exclude self (D[i,i]=0)
        b = min(means[i, k] for k in range(len(uniq)) if k != j)
        sil[i] = (b - a) / max(a, b) if max(a, b) > 0 else 0.0
    return float(sil.mean())


def _cluster(X, n_speakers, max_speakers, threshold):
    """Average-linkage cosine clustering. Three modes:
      * n_speakers given  → cut the dendrogram at exactly k.
      * threshold given   → explicit distance cut (manual override).
      * neither (default)  → pick k by silhouette over 2..max_speakers,
        falling back to a single speaker if the best split is too weak."""
    import numpy as np
    from scipy.cluster.hierarchy import fcluster, linkage
    from scipy.spatial.distance import pdist, squareform

    n = len(X)
    if n == 1:
        return np.zeros(1, dtype=int)
    dvec = pdist(X, metric="cosine")
    Z = linkage(dvec, method="average")

    if n_speakers:
        return fcluster(Z, t=min(n_speakers, n), criterion="maxclust") - 1

    if threshold is not None:                     # explicit distance cut
        labels = fcluster(Z, t=threshold, criterion="distance") - 1
        if len(set(labels.tolist())) > max_speakers:
            labels = fcluster(Z, t=max_speakers, criterion="maxclust") - 1
        return labels

    # Silhouette model selection.
    D = squareform(dvec)
    best_s, best_labels = -1.0, np.zeros(n, dtype=int)
    for k in range(2, min(max_speakers, n - 1) + 1):
        labels = fcluster(Z, t=k, criterion="maxclust") - 1
        if len(set(labels.tolist())) < 2:
            continue
        s = _silhouette_cosine(D, labels)
        if s > best_s:
            best_s, best_labels = s, labels
    if best_s < SIL_MIN:                          # no convincing split → 1 speaker
        return np.zeros(n, dtype=int)
    return best_labels


def _cluster_and_assign(X, durations, n_speakers, max_speakers, threshold):
    """Estimate speakers from the reliable (long enough) segments only, then
    assign EVERY segment — including the tiny ones — to its nearest speaker
    centroid by cosine similarity. This keeps backchannels from inflating the
    speaker count while still labelling them."""
    import numpy as np

    n = len(X)
    if n == 1:
        return np.zeros(1, dtype=int)

    reliable = durations >= MIN_RELIABLE_DUR
    if reliable.sum() < 2:                         # not enough to estimate from
        reliable = np.ones(n, dtype=bool)
    idx = np.where(reliable)[0]
    labels_r = _cluster(X[idx], n_speakers, max_speakers, threshold)

    k = int(labels_r.max()) + 1
    if k <= 1:                                     # single speaker — done
        return np.zeros(n, dtype=int)

    centroids = np.zeros((k, X.shape[1]), dtype=X.dtype)
    for c in range(k):
        v = X[idx][labels_r == c].mean(axis=0)
        centroids[c] = v / (np.linalg.norm(v) + 1e-10)
    return np.argmax(X @ centroids.T, axis=1)


def diarize(audio, sr: int, segments: list[Segment],
            n_speakers: int | None = None, max_speakers: int = 8,
            backend: str = "auto", threshold: float | None = None,
            device: str = "auto") -> int:
    """Assign a stable speaker index to every segment (in place).

    Labels are remapped by first appearance, so the first voice heard is
    always Speaker A regardless of cluster numbering. Returns the number
    of speakers found.
    """
    import numpy as np

    if not segments:
        return 0
    durations = np.array([seg.end - seg.start for seg in segments], dtype=np.float64)
    total_dur = len(audio) / sr
    # Embed on widened spans (real surrounding audio) so short utterances
    # still yield usable embeddings.
    spans = _widen_spans([(seg.start, seg.end) for seg in segments], total_dur)

    if backend == "auto":
        try:
            import resemblyzer  # noqa: F401
            backend = "resemblyzer"
        except ImportError:
            backend = "builtin"
            print("  diarize: resemblyzer not installed — using builtin "
                  "MFCC backend (pip install resemblyzer for better accuracy)",
                  file=sys.stderr)

    if backend == "resemblyzer":
        X = _embed_resemblyzer(audio, sr, spans, device=device)
    elif backend == "builtin":
        # NOTE: do NOT z-score features across segments — for a recording
        # with one speaker that amplifies pure noise to unit variance and
        # makes identical voices look maximally different (over-clustering).
        X = _embed_builtin(audio, sr, spans)
    else:
        raise ValueError(f"unknown diarization backend: {backend!r}")

    X = X / (np.linalg.norm(X, axis=1, keepdims=True) + 1e-10)
    raw = _cluster_and_assign(X, durations, n_speakers, max_speakers, threshold)

    remap: dict[int, int] = {}
    for seg, lab in zip(segments, raw):           # stable: order of first appearance
        if int(lab) not in remap:
            remap[int(lab)] = len(remap)
        seg.speaker = remap[int(lab)]
    return len(remap)


# ─────────────────────────────────────────────────────────────────────────────
# Output writers
# ─────────────────────────────────────────────────────────────────────────────

def to_txt(segments: list[Segment], diarized: bool) -> str:
    if not diarized:
        return "\n".join(seg.text for seg in segments) + "\n"
    # Group consecutive same-speaker segments into one paragraph per turn.
    parts: list[str] = []
    cur_speaker, cur_lines = None, []
    for seg in segments:
        if seg.speaker != cur_speaker:
            if cur_lines:
                parts.append(f"{speaker_name(cur_speaker)}: " + " ".join(cur_lines))
            cur_speaker, cur_lines = seg.speaker, []
        cur_lines.append(seg.text)
    if cur_lines:
        parts.append(f"{speaker_name(cur_speaker)}: " + " ".join(cur_lines))
    return "\n\n".join(parts) + "\n"


def _cue_text(seg: Segment, diarized: bool) -> str:
    return f"[{speaker_name(seg.speaker)}] {seg.text}" if diarized else seg.text


def to_srt(segments: list[Segment], diarized: bool) -> str:
    parts = [f"{i}\n{fmt_timestamp(seg.start)} --> {fmt_timestamp(seg.end)}\n"
             f"{_cue_text(seg, diarized)}\n"
             for i, seg in enumerate(segments, start=1)]
    return "\n".join(parts)


def to_vtt(segments: list[Segment], diarized: bool) -> str:
    parts = ["WEBVTT\n"]
    parts += [f"{fmt_timestamp(seg.start, '.')} --> {fmt_timestamp(seg.end, '.')}\n"
              f"{_cue_text(seg, diarized)}\n"
              for seg in segments]
    return "\n".join(parts)


def to_json(segments: list[Segment], info, diarized: bool) -> str:
    payload = {
        "language": getattr(info, "language", None),
        "language_probability": getattr(info, "language_probability", None),
        "duration": getattr(info, "duration", None),
        "diarized": diarized,
        "segments": [],
    }
    for i, seg in enumerate(segments, start=1):
        item = {"id": i, "start": round(seg.start, 3), "end": round(seg.end, 3),
                "text": seg.text}
        if diarized:
            item["speaker"] = speaker_name(seg.speaker)
        if seg.words:
            item["words"] = seg.words
        payload["segments"].append(item)
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


WRITERS = {"txt": to_txt, "srt": to_srt, "vtt": to_vtt}


# ─────────────────────────────────────────────────────────────────────────────
# Per-file pipeline (kept separate from main() so it is testable)
# ─────────────────────────────────────────────────────────────────────────────

def process_file(src: Path, model, args) -> bool:
    """Transcribe (and optionally diarize) one file, write outputs.
    Returns True on success."""
    dst_dir = args.output_dir if args.output_dir else src.parent
    out_paths = {fmt: dst_dir / f"{src.stem}.{args.session_id}.{fmt}"
                 for fmt in args.formats}

    if args.skip_existing and all(p.exists() for p in out_paths.values()):
        print(f"skipping (outputs exist): {src.name}", file=sys.stderr)
        return True

    print(f"\ntranscribing: {src.name}", file=sys.stderr)
    t0 = time.perf_counter()
    segments, info = transcribe(src, model, args.language, vad=not args.no_vad,
                                word_timestamps=args.word_timestamps,
                                initial_prompt=args.initial_prompt)

    diarized = False
    if args.diarize and segments:
        print("  diarizing...", file=sys.stderr)
        audio = load_audio(src, SAMPLE_RATE)
        n_found = diarize(audio, SAMPLE_RATE, segments,
                          n_speakers=args.speakers,
                          max_speakers=args.max_speakers,
                          backend=args.diarize_backend,
                          threshold=args.diarize_threshold,
                          device=args.device)
        diarized = True
        print(f"  speakers found: {n_found} "
              f"({', '.join(speaker_name(i) for i in range(n_found))})",
              file=sys.stderr)

    for fmt, path in out_paths.items():
        if fmt == "json":
            content = to_json(segments, info, diarized)
        else:
            content = WRITERS[fmt](segments, diarized)
        path.write_text(content, encoding="utf-8")

    elapsed = time.perf_counter() - t0
    speed = (info.duration / elapsed) if elapsed > 0 and info.duration else 0.0
    print(f"wrote: {', '.join(p.name for p in out_paths.values())} "
          f"({elapsed:.1f}s, {speed:.1f}x realtime)", file=sys.stderr)
    return True


def expand_inputs(raw_inputs: list[str]) -> list[Path]:
    """Files pass through; directories expand to contained media files."""
    out: list[Path] = []
    for raw in raw_inputs:
        p = Path(raw)
        if p.is_dir():
            found = sorted(q for q in p.iterdir()
                           if q.is_file() and q.suffix.lower() in MEDIA_EXTS)
            if not found:
                print(f"no media files in directory: {p}", file=sys.stderr)
            out.extend(found)
        else:
            out.append(p)
    return out


def main() -> int:
    p = argparse.ArgumentParser(
        description="Transcribe audio to text (faster-whisper), with optional "
                    "speaker diarization.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    p.add_argument("inputs", nargs="+",
                   help="Audio/video files (or directories) to transcribe.")
    p.add_argument("-m", "--model", default="base",
                   help="Model size: tiny, base, small, medium, large-v3.")
    p.add_argument("-l", "--language", default=None,
                   help="Language code (e.g. en, pt, es). Default: auto-detect.")
    p.add_argument("-d", "--device", default="auto", choices=["auto", "cpu", "cuda"],
                   help="Compute device.")
    p.add_argument("-c", "--compute-type", default="int8",
                   help="Compute precision: int8, int8_float16, float16, float32.")
    p.add_argument("--threads", type=int, default=0,
                   help="CPU threads for inference (0 = library default).")
    p.add_argument("--no-vad", action="store_true",
                   help="Disable voice-activity filtering.")
    p.add_argument("--word-timestamps", action="store_true",
                   help="Per-word timestamps (stored in the JSON output).")
    p.add_argument("--initial-prompt", default=None,
                   help="Optional prompt to bias decoding (names, jargon, style).")
    p.add_argument("-f", "--formats", default="txt,srt",
                   help=f"Comma-separated outputs from: {','.join(FORMATS)}.")
    p.add_argument("-o", "--output-dir", type=Path,
                   help="Output directory (default: alongside each source).")
    p.add_argument("--skip-existing", action="store_true",
                   help="Skip files whose outputs all already exist.")
    p.add_argument("--session-id", default=None,
                   help="Tag inserted into every output name (<name>.<id>.<fmt>) "
                        "so runs don't overwrite each other. Default: a fresh "
                        "time-ordered id per run.")
    # Diarization
    p.add_argument("--diarize", action="store_true",
                   help="Tag segments with stable speaker labels (Speaker A, B, ...).")
    p.add_argument("--speakers", type=int, default=None,
                   help="Exact number of speakers, if known (otherwise estimated).")
    p.add_argument("--max-speakers", type=int, default=8,
                   help="Upper bound when estimating the number of speakers.")
    p.add_argument("--diarize-backend", default="auto",
                   choices=["auto", "resemblyzer", "builtin"],
                   help="Speaker-embedding backend.")
    p.add_argument("--diarize-threshold", type=float, default=None,
                   help="Override auto speaker-count estimation with a fixed "
                        "cosine cut distance (0..2). By default the count is "
                        "chosen by silhouette; set this only to force a "
                        "specific distance cut.")
    args = p.parse_args()

    args.formats = [f.strip().lower() for f in args.formats.split(",") if f.strip()]
    bad = [f for f in args.formats if f not in FORMATS]
    if bad or not args.formats:
        print(f"invalid --formats {bad or '(empty)'}; choose from {FORMATS}",
              file=sys.stderr)
        return 2

    if _MISSING_DEPENDENCY is not None:
        print("Missing dependency. Install with:\n  pip install faster-whisper 'av>=11,<19'", file=sys.stderr)
        return 1

    if not args.session_id:
        args.session_id = make_session_id()

    files = expand_inputs(args.inputs)
    if not files:
        print("no input files.", file=sys.stderr)
        return 3

    print(f"session id: {args.session_id}", file=sys.stderr)

    print(f"loading model: {args.model} (device={args.device}, "
          f"compute_type={args.compute_type})", file=sys.stderr)
    model = WhisperModel(args.model, device=args.device,
                         compute_type=args.compute_type,
                         cpu_threads=args.threads)

    if args.output_dir:
        args.output_dir.mkdir(parents=True, exist_ok=True)

    ok = failed = 0
    for src in files:
        if not src.is_file():
            print(f"not found: {src}", file=sys.stderr)
            failed += 1
            continue
        try:
            process_file(src, model, args)
            ok += 1
        except KeyboardInterrupt:
            print("\ninterrupted.", file=sys.stderr)
            return 130
        except Exception as e:
            print(f"FAILED: {src.name}: {e}", file=sys.stderr)
            failed += 1

    if len(files) > 1:
        print(f"\ndone: {ok} ok, {failed} failed.", file=sys.stderr)
    return 0 if failed == 0 else 3


if __name__ == "__main__":
    sys.exit(main())
