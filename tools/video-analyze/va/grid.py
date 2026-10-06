"""Pixel-grid alignment ratio for pixel-art footage.

Pixel art drawn on a grid of P x P screen pixels (then upscaled by nearest
neighbour) has intensity changes only at the boundaries between logical
pixels: the columns and rows at multiples of P. For a grey image the check
compares the mean absolute gradient across those boundaries with the mean
gradient everywhere else:

    ratio = mean(gradient at boundaries) / mean(gradient elsewhere)

Smooth footage has no preferred positions, so the ratio is about 1; grid-aligned
art is far above 1. The grid origin is taken to be the top-left pixel.

The ratio at P is also well above 1 when the true logical pixel is a different
size that shares boundaries with the P grid (for a 4 px grid, P = 8 still gives
about 7 on lossless art, because every 8 px boundary is a real edge and only
one in seven of the other positions is), so it confirms that edges cluster on
the P grid, not that P is the logical pixel size. The 2P ratio is reported next
to it for comparison.

What it does not show: it does not detect codec blocking (8x8 / 16x16 block
edges also sit on a regular grid and would raise the ratio at P = 8 or 16);
it says nothing about whether the content is *good* pixel art; and a grid
offset by a crop or scale, or an animation that moves sprites by non-multiples
of P, lowers the ratio without any defect in the art.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import numpy as np

from .media import FFMPEG, LOG

CAP = 999.0          # reported when the gradient away from the boundaries is zero
FLAT = 1e-3          # mean gradient below this (grey levels) counts as a flat image


def _directional(gray: np.ndarray, axis: int, p: int) -> tuple[float, float, int, int]:
    """Sum of |gradient| on boundaries and elsewhere along one axis, with counts."""
    g = np.abs(np.diff(gray.astype(np.float32), axis=axis))   # g[j] sits between pixel j and j+1
    n = g.shape[axis]
    boundary = (np.arange(n) + 1) % p == 0                     # between logical pixels
    prof = g.sum(axis=1 - axis)                                # total per column (axis=1) or row (axis=0)
    per = g.shape[1 - axis]
    return (float(prof[boundary].sum()), float(prof[~boundary].sum()),
            int(boundary.sum()) * per, int((~boundary).sum()) * per)


def _ratio(num: float, nn: int, den: float, dn: int) -> float | None:
    if nn == 0 or dn == 0:
        return None
    a, b = num / nn, den / dn
    if a + b < FLAT:
        return None
    return round(min(a / b, CAP) if b > 1e-9 else CAP, 3)


def gradient_ratio(gray: np.ndarray, p: int) -> dict:
    """Ratio for one grey (H x W) image at logical pixel size `p`; None when the image is flat."""
    if p < 2:
        raise ValueError("pixel size P must be at least 2")
    bh, oh, nbh, noh = _directional(gray, 1, p)    # horizontal gradient, boundaries at columns
    bv, ov, nbv, nov = _directional(gray, 0, p)    # vertical gradient, boundaries at rows
    return {"ratio": _ratio(bh + bv, nbh + nbv, oh + ov, noh + nov),
            "ratio_h": _ratio(bh, nbh, oh, noh), "ratio_v": _ratio(bv, nbv, ov, nov)}


def _stats(values: list[float]) -> dict:
    return {"min": round(min(values), 3), "median": round(float(np.median(values)), 3),
            "max": round(max(values), 3)}


def grab_gray(path: Path, t: float, width: int, height: int) -> np.ndarray | None:
    """One frame at native size as grey uint8, or None."""
    cmd = FFMPEG + ["-ss", f"{t:.3f}", "-i", str(path), "-frames:v", "1", "-vf", "format=gray",
                    "-f", "rawvideo", "-"]
    LOG.debug("exec: %s", " ".join(cmd))
    p = subprocess.run(cmd, capture_output=True)
    if len(p.stdout) < width * height:
        return None
    return np.frombuffer(p.stdout[: width * height], dtype=np.uint8).reshape(height, width)


def measure(path: Path, width: int, height: int, duration: float, p: int, samples: int = 12) -> dict:
    """Ratio on `samples` frames evenly spaced through the video, at logical pixel size `p` and 2p."""
    if p < 2:
        raise ValueError("--grid P must be at least 2")
    times = [duration * (i + 0.5) / samples for i in range(samples)] if duration > 0 else [0.0]
    r1, r2, used, flat = [], [], [], 0
    for t in times:
        img = grab_gray(path, t, width, height)
        if img is None:
            continue
        a, b = gradient_ratio(img, p), gradient_ratio(img, 2 * p)
        if a["ratio"] is None:
            flat += 1
            continue
        r1.append(a["ratio"])
        used.append(round(t, 3))
        if b["ratio"] is not None:
            r2.append(b["ratio"])
    if not r1:
        return {"p": p, "samples": 0, "flat_frames": flat,
                "skipped": "no sampled frame had any gradient (flat frames) or no frame could be read"}
    return {"p": p, "samples": len(r1), "flat_frames": flat, "sampled_at_s": used, **_stats(r1),
            "ratio_2p": {"p": 2 * p, **_stats(r2)} if r2 else None,
            "note": ("ratio = mean gradient on logical-pixel boundaries / mean elsewhere; about 1 for "
                     "smooth footage; origin at the top-left pixel; does not detect codec blocking")}
