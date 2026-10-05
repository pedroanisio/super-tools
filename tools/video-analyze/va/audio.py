"""Audio-stream measurements: loudness, levels, silences, onsets, pitch."""
from __future__ import annotations

import logging
import re
import subprocess
from pathlib import Path

import numpy as np

from .media import FFMPEG, run

LOG = logging.getLogger("video-analyze")

SR = 16000
FRAME, HOP = 1024, 512


def levels(path: Path) -> dict:
    """One full decode: EBU R128 loudness, sample statistics and silences."""
    af = "astats=metadata=0,silencedetect=n=-40dB:d=0.35,ebur128=peak=true"
    p = run(FFMPEG + ["-i", str(path), "-vn", "-af", af, "-f", "null", "-"])
    if p.returncode != 0:
        raise ValueError(f"ffmpeg audio pass failed: {p.stderr.strip()[-300:]}")
    err = p.stderr

    def last(pattern: str) -> float | None:
        found = re.findall(pattern, err)
        try:
            return float(found[-1]) if found else None
        except ValueError:
            return None

    momentary = [(float(t), float(m)) for t, m in
                 re.findall(r"t:\s*([\d.]+)\s+TARGET:.*?M:\s*(-?[\d.]+)", err)]
    overall = err.split("Overall", 1)[1] if "Overall" in err else ""

    def stat(name: str) -> float | None:
        m = re.search(rf"{name}:\s*(-?[\d.]+|-?inf)", overall)
        if not m:
            return None
        return float("-inf") if "inf" in m.group(1) else float(m.group(1))

    starts = [float(x) for x in re.findall(r"silence_start: (-?[\d.]+)", err)]
    ends = re.findall(r"silence_end: ([\d.]+) \| silence_duration: ([\d.]+)", err)
    silences = [{"start": round(max(s, 0), 3), "end": round(float(e), 3), "duration": round(float(d), 3)}
                for s, (e, d) in zip(starts, ends)]
    return {
        "integrated_lufs": last(r"I:\s+(-?[\d.]+) LUFS\s*\n"),
        "loudness_range_lu": last(r"LRA:\s+(-?[\d.]+) LU\s*\n"),
        "true_peak_dbtp": last(r"Peak:\s+(-?[\d.]+) dBFS"),
        "peak_db": stat("Peak level dB"), "rms_db": stat("RMS level dB"),
        "noise_floor_db": stat("Noise floor dB"), "dc_offset": stat("DC offset"),
        "flat_factor": stat("Flat factor"), "peak_count": stat("Peak count"),
        "momentary": momentary, "silences": silences,
    }


def decode_mono(path: Path, max_seconds: float = 3 * 3600) -> np.ndarray | None:
    """Mono 16 kHz samples in [-1, 1]; None for no audio or audio longer than `max_seconds`."""
    cmd = FFMPEG + ["-i", str(path), "-vn", "-ac", "1", "-ar", str(SR), "-t", str(max_seconds + 1),
                    "-f", "s16le", "-"]
    LOG.debug("exec: %s", " ".join(cmd))
    p = subprocess.run(cmd, capture_output=True)
    if p.returncode != 0 or not p.stdout:
        return None
    pcm = np.frombuffer(p.stdout, dtype=np.int16)
    if len(pcm) > max_seconds * SR:
        return None
    return pcm.astype(np.float32) / 32768.0


def _frames(x: np.ndarray) -> np.ndarray:
    n = 1 + max(0, (len(x) - FRAME) // HOP)
    idx = np.arange(FRAME)[None, :] + HOP * np.arange(n)[:, None]
    return x[idx]


def features(x: np.ndarray) -> dict:
    """Frame-level RMS, spectral-flux onsets and autocorrelation pitch (32 ms hop)."""
    if len(x) < FRAME:
        return {"t": np.array([]), "rms_db": np.array([]), "onsets": [], "f0": np.array([])}
    window = np.hanning(FRAME).astype(np.float32)
    rms, flux, f0 = [], [], []
    prev = None
    lag_lo, lag_hi = SR // 400, SR // 70
    n = 1 + (len(x) - FRAME) // HOP
    for a in range(0, n, 4096):
        block = _frames(x[a * HOP: (min(a + 4096, n) - 1) * HOP + FRAME])
        rms.append(np.sqrt((block ** 2).mean(axis=1) + 1e-12))
        mag = np.abs(np.fft.rfft(block * window, axis=1))
        ref = np.vstack([prev if prev is not None else mag[:1], mag[:-1]])
        flux.append(np.maximum(mag - ref, 0).sum(axis=1))
        prev = mag[-1:]
        # Autocorrelation through the power spectrum; the peak lag within 70-400 Hz is the pitch period.
        ac = np.fft.irfft(np.abs(np.fft.rfft(block, n=2 * FRAME, axis=1)) ** 2, axis=1)
        seg = ac[:, lag_lo:lag_hi]
        peak = seg.argmax(axis=1)
        strength = seg[np.arange(len(seg)), peak] / np.maximum(ac[:, 0], 1e-9)
        f0.append(np.where(strength > 0.45, SR / (peak + lag_lo), np.nan))
    rms_db = 20 * np.log10(np.concatenate(rms))
    flux_all = np.concatenate(flux)
    t = (np.arange(len(rms_db)) * HOP + FRAME / 2) / SR
    f0_all = np.concatenate(f0)
    f0_all[rms_db < -45] = np.nan
    return {"t": t, "rms_db": rms_db, "onsets": _onsets(t, flux_all), "f0": f0_all}


def _onsets(t: np.ndarray, flux: np.ndarray, min_gap: float = 0.15) -> list[float]:
    """Times where spectral flux peaks well above its typical level."""
    if len(flux) < 3:
        return []
    med = np.median(flux)
    mad = np.median(np.abs(flux - med)) + 1e-9
    thresh = med + 6 * mad
    peaks = np.where((flux[1:-1] > thresh) & (flux[1:-1] >= flux[:-2]) & (flux[1:-1] > flux[2:]))[0] + 1
    out: list[float] = []
    for i in peaks:
        if not out or t[i] - out[-1] >= min_gap:
            out.append(float(round(t[i], 3)))
    return out


def speech_mask(t: np.ndarray, segments: list[dict]) -> np.ndarray:
    mask = np.zeros(len(t), dtype=bool)
    for s in segments:
        mask |= (t >= s["start"]) & (t <= s["end"])
    return mask


def voice_and_bed(feat: dict, segments: list[dict] | None) -> dict:
    """Pitch statistics inside speech, and level of what plays between speech segments.

    Without a transcript the pitch statistics cover every voiced frame, which
    may include melodic music.
    """
    t, rms_db, f0 = feat["t"], feat["rms_db"], feat["f0"]
    out: dict = {"pitch_scope": "speech segments" if segments else "all voiced frames"}
    if not len(t):
        return out
    mask = speech_mask(t, segments) if segments else np.ones(len(t), dtype=bool)
    voiced = f0[mask & ~np.isnan(f0)]
    if len(voiced) >= 30:
        semis = 12 * np.log2(voiced / np.median(voiced))
        out.update(
            median_f0_hz=round(float(np.median(voiced)), 1),
            f0_p10_hz=round(float(np.percentile(voiced, 10)), 1),
            f0_p90_hz=round(float(np.percentile(voiced, 90)), 1),
            f0_spread_semitones=round(float(semis.std()), 2),
            voiced_frames=int(len(voiced)),
        )
    if segments:
        gaps = ~mask
        if mask.sum() > 10:
            out["speech_level_db"] = round(float(np.median(rms_db[mask])), 1)
        if gaps.sum() > 10:
            out["bed_level_db"] = round(float(np.median(rms_db[gaps])), 1)
            out["bed_share_of_runtime"] = round(float(gaps.mean()), 3)
        if "speech_level_db" in out and "bed_level_db" in out:
            out["speech_over_bed_db"] = round(out["speech_level_db"] - out["bed_level_db"], 1)
    return out


def cut_onset_alignment(cut_times: list[float], onsets: list[float], tol: float = 0.1) -> dict:
    """Share of cuts with an audio onset within `tol` seconds, against the chance rate."""
    if not cut_times or not onsets:
        return {"cuts": len(cut_times), "onsets": len(onsets)}
    on = np.array(onsets)
    hits = sum(1 for c in cut_times if np.abs(on - c).min() <= tol)
    span = max(on.max(), max(cut_times)) or 1.0
    chance = min(1.0, len(onsets) * 2 * tol / span)
    return {"cuts": len(cut_times), "onsets": len(onsets), "tolerance_s": tol,
            "aligned": hits, "aligned_share": round(hits / len(cut_times), 3),
            "chance_share": round(chance, 3)}
