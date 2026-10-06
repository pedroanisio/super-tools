"""Global and residual motion from dense optical flow (OpenCV Farneback).

Optional: needs opencv-python-headless (requirements-motion.txt). Without it
the check is skipped and says so; the rest of the tool is unaffected.

Method, per sampled pair of frames (grey, downscaled to ~320 px wide):
  flow     = Farneback dense optical flow from frame A to frame B (pixels);
  global   = per-component median of the flow field (camera / whole-scene
             translation; robust while less than half the frame moves otherwise);
  residual = flow - global, per pixel;
  all values in percent of frame width per second (flow px / small width /
  seconds between the two frames * 100).
Per pair this gives the global speed (length of the median vector), the mean
residual speed over the frame, the active-area fraction (share of pixels whose
residual exceeds ACTIVE_PCT_PER_S) and the mean residual speed over just those
active pixels. The report gives min / median / max over the sampled pairs.

Accuracy and limits (measured on synthetic textures in test_checks.py): global
translation is recovered within about 15 %, and a textured object's own speed
within about 30 %. Farneback needs texture: the interior of a flat-coloured
shape has no measurable flow, only its edges do, so such objects are
under-counted. Motion much larger than a few percent of the width per frame gap
is under-estimated (use a smaller --motion-gap). Rotation, zoom and parallax
are not translation, so they appear as residual. Frames are sampled, not every
frame. Compression noise sets a floor of a fraction of a percent per second.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import numpy as np

from .media import FFMPEG, LOG

SMALL_WIDTH = 320
ACTIVE_PCT_PER_S = 3.0      # residual faster than this (percent of width per second) counts as active
SKIP_REASON = "opencv-python-headless not installed"

try:  # optional dependency
    import cv2  # type: ignore
except ImportError:  # pragma: no cover - exercised through available()
    cv2 = None


def available() -> bool:
    return cv2 is not None


def pair_metrics(a: np.ndarray, b: np.ndarray, dt: float, threshold: float = ACTIVE_PCT_PER_S) -> dict:
    """Motion between two grey uint8 images of equal size, `dt` seconds apart."""
    h, w = a.shape
    flow = cv2.calcOpticalFlowFarneback(a, b, None, 0.5, 4, 21, 5, 7, 1.5, 0)
    scale = 100.0 / w / dt                                   # px -> percent of width per second
    gx, gy = float(np.median(flow[..., 0])), float(np.median(flow[..., 1]))
    res = np.hypot(flow[..., 0] - gx, flow[..., 1] - gy) * scale
    active = res > threshold
    return {
        "global_pct_per_s": round(float(np.hypot(gx, gy) * scale), 3),
        "global_vector_pct_per_s": [round(gx * scale, 3), round(gy * scale, 3)],
        "residual_pct_per_s": round(float(res.mean()), 3),
        "active_fraction": round(float(active.mean()), 4),
        "residual_active_pct_per_s": round(float(res[active].mean()), 3) if active.any() else 0.0,
    }


def grab_pair(path: Path, t: float, gap_frames: int, fps: float, width: int, height: int) -> tuple[np.ndarray, np.ndarray] | None:
    """Two grey frames, `gap_frames` apart, starting at `t`, scaled to width x height."""
    cmd = FFMPEG + ["-ss", f"{t:.3f}", "-i", str(path), "-frames:v", str(gap_frames + 1),
                    "-vf", f"scale={width}:{height}:flags=area,format=gray", "-f", "rawvideo", "-"]
    LOG.debug("exec: %s", " ".join(cmd))
    p = subprocess.run(cmd, capture_output=True)
    size = width * height
    if len(p.stdout) < size * (gap_frames + 1):
        return None
    buf = np.frombuffer(p.stdout[: size * (gap_frames + 1)], dtype=np.uint8).reshape(gap_frames + 1, height, width)
    return buf[0], buf[gap_frames]


def _stats(values: list[float]) -> dict:
    return {"min": round(min(values), 3), "median": round(float(np.median(values)), 3),
            "max": round(max(values), 3)}


def measure(path: Path, fps: float, pairs: int = 12, gap_frames: int | None = None,
            duration: float = 0.0, width: int = 0, height: int = 0) -> dict:
    """Motion metrics over `pairs` evenly spaced frame pairs. Skipped without opencv."""
    if not available():
        return {"skipped": SKIP_REASON}
    if fps <= 0:
        return {"skipped": "frame rate unknown"}
    if gap_frames is None:
        gap_frames = max(1, round(0.1 * fps))
    sw = SMALL_WIDTH if width == 0 or width > SMALL_WIDTH else width
    sh = max(2, round(sw * (height / width if width and height else 9 / 16) / 2) * 2)
    span = max(duration - gap_frames / fps, 0.0)
    times = [span * (i + 0.5) / pairs for i in range(pairs)] if span > 0 else [0.0]
    rows = []
    for t in times:
        pr = grab_pair(path, t, gap_frames, fps, sw, sh)
        if pr is not None:
            rows.append(pair_metrics(pr[0], pr[1], gap_frames / fps))
    if not rows:
        return {"skipped": "no frame pair could be read"}
    out = {"pairs": len(rows), "pair_gap_s": round(gap_frames / fps, 4), "gap_frames": gap_frames,
           "analysis_width_px": sw, "active_threshold_pct_per_s": ACTIVE_PCT_PER_S,
           "method": "OpenCV Farneback dense optical flow; global = median flow vector; residual = flow - global"}
    for key in ("global_pct_per_s", "residual_pct_per_s", "active_fraction", "residual_active_pct_per_s"):
        out[key] = _stats([r[key] for r in rows])
    return out
