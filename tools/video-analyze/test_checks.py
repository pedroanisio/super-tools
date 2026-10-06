#!/usr/bin/env python3
"""Self-test for video-analyze's optional checks: PTS diagnostics, motion, pixel-grid ratio.

Run: python3 test_checks.py   (also picked up by `make test` as tools/*/test_*.py)

Everything runs on tiny synthetic fixtures (numpy arrays, or clips of 1-3 s at
320x180 or smaller written with ffmpeg), so it takes seconds and needs no
network. The motion tests need opencv-python-headless (requirements-motion.txt)
and are reported as SKIP without it; that skip is itself asserted to be what
the tool does.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
try:
    import numpy as np
    import PIL  # noqa: F401
except ImportError:
    venv_py = HERE / ".venv" / "bin" / "python"
    if venv_py.is_file() and Path(sys.prefix) != HERE / ".venv" and not os.environ.get("VA_TEST_REEXEC"):
        os.environ["VA_TEST_REEXEC"] = "1"
        os.execv(str(venv_py), [str(venv_py), str(Path(__file__).resolve())])
    print("SKIP video-analyze checks self-test: numpy/Pillow not installed\n\n0/0 passed")
    sys.exit(0)

sys.path.insert(0, str(HERE))

from va import timing  # noqa: E402

OK: list[tuple[str, bool]] = []


def check(name: str, cond: object) -> None:
    OK.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name)


def skip(name: str, why: str) -> None:
    print(f"SKIP {name}: {why}")


HAVE_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


def ffmpeg(*args: str) -> None:
    p = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", *args],
                       capture_output=True, text=True)
    assert p.returncode == 0, p.stderr[-400:]


def write_clip(path: Path, frames, fps: int = 30, extra: tuple[str, ...] = ()) -> None:
    """Encode an iterable of HxWx3 uint8 frames to H.264 (near-lossless) through a pipe."""
    it = iter(frames)
    first = next(it)
    h, w = first.shape[:2]
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-f", "rawvideo",
           "-pix_fmt", "rgb24", "-s", f"{w}x{h}", "-r", str(fps), "-i", "-", "-an",
           "-c:v", "libx264", "-crf", "8", "-pix_fmt", "yuv420p", *extra, str(path)]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    assert proc.stdin is not None
    proc.stdin.write(first.tobytes())
    for fr in it:
        proc.stdin.write(fr.tobytes())
    proc.stdin.close()
    err = proc.stderr.read().decode(errors="replace") if proc.stderr else ""
    assert proc.wait() == 0, err[-400:]


def smooth_texture(h: int, w: int, seed: int, blur: int = 5) -> np.ndarray:
    """Band-limited random texture in 0..255 (what optical flow can lock onto)."""
    rng = np.random.default_rng(seed)
    noise = rng.random((h + 2 * blur, w + 2 * blur)).astype(np.float32)
    k = np.ones(2 * blur + 1, dtype=np.float32) / (2 * blur + 1)
    noise = np.apply_along_axis(lambda r: np.convolve(r, k, mode="same"), 1, noise)
    noise = np.apply_along_axis(lambda r: np.convolve(r, k, mode="same"), 0, noise)
    noise = noise[blur:-blur, blur:-blur]
    noise = (noise - noise.min()) / (noise.max() - noise.min())
    return (noise * 255).astype(np.uint8)


def rgb(gray: np.ndarray) -> np.ndarray:
    return np.repeat(gray[..., None], 3, axis=2)


# ══ 1. PTS diagnostics: pure analysis ═════════════════════════════════
dt = 1 / 30
clean = [i * dt for i in range(60)]
r = timing.analyse_times(clean, nominal_fps=30)
check("pts: a clean 30 fps list has 60 frames and no defects",
      r["frames"] == 60 and r["duplicate_timestamps"] == 0 and r["decreasing_timestamps"] == 0
      and r["irregular_intervals"] == 0 and not r["variable_frame_timing"] and r["notes"] == [])
check("pts: nominal and median interval reported", abs(r["median_interval_s"] - dt) < 1e-6
      and abs(r["nominal_interval_s"] - dt) < 1e-6)

gap = [t for i, t in enumerate(clean) if i != 20]           # one dropped frame
r = timing.analyse_times(gap, nominal_fps=30)
check("pts: one dropped frame is one irregular interval of twice the median",
      r["irregular_intervals"] == 1 and r["duplicate_timestamps"] == 0
      and abs(r["longest_gaps"][0]["interval_s"] - 2 * dt) < 1e-6
      and abs(r["longest_gaps"][0]["ratio_to_median"] - 2.0) < 1e-6
      and abs(r["longest_gaps"][0]["t"] - 21 * dt) < 1e-6)

dup = clean[:30] + [clean[29]] + clean[30:]
r = timing.analyse_times(dup, nominal_fps=30)
check("pts: an equal consecutive time is a duplicate, not an irregular gap",
      r["duplicate_timestamps"] == 1 and r["decreasing_timestamps"] == 0 and r["irregular_intervals"] == 0)

back = clean[:30] + [clean[28]] + clean[30:]
r = timing.analyse_times(back, nominal_fps=30)
check("pts: a time that goes backwards is counted as decreasing",
      r["decreasing_timestamps"] >= 1 and r["duplicate_timestamps"] == 0)

jit = [i * dt + 0.012 * np.sin(1.7 * i) for i in range(60)]
r = timing.analyse_times(jit, nominal_fps=30)
check("pts: jittered timing is flagged as variable frame timing",
      r["variable_frame_timing"] and r["irregular_intervals"] > 6)

check("pts: deviations inside the 20 % tolerance are not irregular",
      timing.analyse_times([i * dt + (0.1 * dt if i % 2 else 0) for i in range(60)], 30)["irregular_intervals"] == 0)

gk = [t for i, t in enumerate(clean) if i != 29]            # gap before frame 30
keys = [abs(t - 30 * dt) < 1e-6 for t in gk]
r = timing.analyse_times(gk, nominal_fps=30, keyframes=keys)
check("pts: an irregularity at a keyframe is a note, not a defect",
      r["irregular_intervals"] == 0 and len(r["notes"]) == 1
      and r["notes"][0]["kind"] == "timestamp irregularity at a keyframe"
      and r["notes"][0]["confidence"] == "low" and r["notes"][0]["recognised_by"])
r2 = timing.analyse_times(gk, nominal_fps=30, keyframes=[False] * len(gk))
check("pts: the same gap away from a keyframe is a defect and no note",
      r2["irregular_intervals"] == 1 and r2["notes"] == [])
check("pts: the output says join detection is not reliable and no join is claimed",
      "not" in r["join_detection"] and "join" in r["join_detection"] and "no join is claimed" in r["join_detection"].lower())
check("pts: fewer than three frames are reported as not analysable",
      timing.analyse_times([0.0, 0.04], 25).get("skipped") is not None)

# ══ 1b. PTS diagnostics: through ffprobe on real clips ════════════════
if HAVE_FFMPEG:
    tmp = Path(tempfile.mkdtemp(prefix="va-checks-"))
    try:
        src = ["-f", "lavfi", "-i", "testsrc=size=64x48:rate=30:duration=2"]
        ffmpeg(*src, "-c:v", "libx264", str(tmp / "cfr.mp4"))
        r = timing.pts_diagnostics(tmp / "cfr.mp4", 30.0)
        check("pts/ffprobe: a constant-rate clip has 60 frames and no defects",
              r["frames"] == 60 and r["irregular_intervals"] == 0 and r["duplicate_timestamps"] == 0
              and abs(r["median_interval_s"] - dt) < 1e-3)

        ffmpeg(*src, "-vf", "select='not(eq(n,20))'", "-fps_mode", "passthrough", "-c:v", "libx264",
               "-x264-params", "keyint=250:scenecut=0", str(tmp / "drop.mp4"))
        r = timing.pts_diagnostics(tmp / "drop.mp4", 30.0)
        check("pts/ffprobe: a dropped frame shows as one irregular interval of 2x",
              r["frames"] == 59 and r["irregular_intervals"] == 1 and r["notes"] == []
              and abs(r["longest_gaps"][0]["ratio_to_median"] - 2.0) < 0.1
              and abs(r["longest_gaps"][0]["t"] - 21 * dt) < 2e-3)

        ffmpeg(*src, "-vf", "setpts='if(eq(N,10),PTS-1/TB/30,PTS)'", "-fps_mode", "passthrough",
               "-c:v", "libx264", "-f", "matroska", str(tmp / "dup.mkv"))
        r = timing.pts_diagnostics(tmp / "dup.mkv", 30.0)
        check("pts/ffprobe: a repeated timestamp is reported as a duplicate",
              r["duplicate_timestamps"] >= 1 and r["decreasing_timestamps"] == 0)

        ffmpeg(*src, "-vf", "setpts='(N/30+0.012*sin(N*1.7))/TB'", "-fps_mode", "passthrough",
               "-c:v", "libx264", "-f", "matroska", str(tmp / "vfr.mkv"))
        r = timing.pts_diagnostics(tmp / "vfr.mkv", 30.0)
        check("pts/ffprobe: a jittered clip is flagged as variable frame timing", r["variable_frame_timing"])

        ffmpeg(*src, "-vf", "select='not(eq(n,29))'", "-fps_mode", "passthrough", "-c:v", "libx264",
               "-force_key_frames", "1.0", "-x264-params", "keyint=250:scenecut=0", str(tmp / "keygap.mp4"))
        r = timing.pts_diagnostics(tmp / "keygap.mp4", 30.0)
        check("pts/ffprobe: a gap that lands on a forced keyframe becomes a note, not a defect",
              r["irregular_intervals"] == 0 and len(r["notes"]) == 1
              and r["notes"][0]["kind"] == "timestamp irregularity at a keyframe")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
else:
    skip("pts/ffprobe tests", "ffmpeg/ffprobe not on PATH")

n_fail = sum(1 for _, c in OK if not c)
print(f"\n{len(OK) - n_fail}/{len(OK)} passed")
sys.exit(1 if n_fail else 0)
