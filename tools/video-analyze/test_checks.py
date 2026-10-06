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

import main as M  # noqa: E402
from va import grid, media, motion, report, rubric, timing  # noqa: E402

OK: list[tuple[str, bool]] = []


def check(name: str, cond: object) -> None:
    OK.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name)


def skip(name: str, why: str) -> None:
    print(f"SKIP {name}: {why}")


HAVE_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None
HAVE_CV2 = motion.available()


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

# ══ 2. Motion: pure pair metrics ═════════════════════════════════════
W, H = 320, 180
bg = smooth_texture(H, W, 1)
if HAVE_CV2:
    still = motion.pair_metrics(bg, bg.copy(), dt=0.1)
    check("motion: identical frames give ~0 global and residual motion, no active area",
          still["global_pct_per_s"] < 0.2 and still["residual_pct_per_s"] < 0.2 and still["active_fraction"] == 0.0)

    shift = 6                                     # 6 px in 0.1 s at 320 px wide = 18.75 % of width per second
    pan = np.roll(bg, shift, axis=1)
    m = motion.pair_metrics(bg, pan, dt=0.1)
    expect = shift / W * 100 / 0.1
    check(f"motion: a pure pan of {expect:.2f} %/s is measured as global motion within 15 %",
          abs(m["global_pct_per_s"] - expect) / expect < 0.15)
    check("motion: a pure pan leaves little residual and a small active area",
          m["residual_pct_per_s"] < 0.15 * expect and m["active_fraction"] < 0.1)

    obj = smooth_texture(60, 60, 7, blur=2)
    f0 = bg.copy()
    f0[60:120, 40:100] = obj
    f1 = bg.copy()
    f1[60:120, 46:106] = obj                      # only the object moves, by 6 px
    m = motion.pair_metrics(f0, f1, dt=0.1)
    check("motion: a moving object over a static scene has ~0 global motion",
          m["global_pct_per_s"] < 0.25 * expect)
    check("motion: the object's own speed shows as active-area residual within 30 %",
          abs(m["residual_active_pct_per_s"] - expect) / expect < 0.30)
    check("motion: the active fraction is the object's footprint (a few percent of the frame)",
          0.01 < m["active_fraction"] < 0.20)

    pan_obj0 = np.roll(f0, 0, axis=1)
    pan_obj1 = np.roll(f1, 3, axis=1)             # object +6 px, whole scene +3 px
    m = motion.pair_metrics(pan_obj0, pan_obj1, dt=0.1)
    g_expect = 3 / W * 100 / 0.1
    check("motion: pan plus object separates global (pan) from residual (object)",
          abs(m["global_pct_per_s"] - g_expect) / g_expect < 0.25 and m["residual_active_pct_per_s"] > 0.5 * g_expect)

    # one sampled clip, end to end
    if HAVE_FFMPEG:
        tmp = Path(tempfile.mkdtemp(prefix="va-checks-"))
        try:
            def pan_frames(px_per_frame: int, n: int = 45):
                for i in range(n):
                    yield rgb(np.roll(bg, px_per_frame * i, axis=1))
            write_clip(tmp / "pan.mp4", pan_frames(2))         # 2 px/frame * 30 = 60 px/s = 18.75 %/s
            r = motion.measure(tmp / "pan.mp4", fps=30.0, pairs=5, gap_frames=3, duration=1.5)
            check("motion/clip: a 60 px/s pan at 320 px wide reads 18.75 %/s (median over pairs, 15 %)",
                  r.get("skipped") is None and r["pairs"] == 5
                  and abs(r["global_pct_per_s"]["median"] - 18.75) / 18.75 < 0.15)
            write_clip(tmp / "static.mp4", (rgb(bg) for _ in range(30)))
            r = motion.measure(tmp / "static.mp4", fps=30.0, pairs=4, gap_frames=3, duration=1.0)
            check("motion/clip: a static clip reads ~0 global, residual and active area",
                  r["global_pct_per_s"]["median"] < 0.5 and r["residual_pct_per_s"]["median"] < 0.5
                  and r["active_fraction"]["median"] < 0.01)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
else:
    skip("motion value tests", "opencv-python-headless not installed")

# the skip path must work with or without cv2: simulate absence
_real = motion.available
motion.available = lambda: False
try:
    r = motion.measure(Path("/nonexistent.mp4"), fps=30.0)
finally:
    motion.available = _real
check("motion: without opencv the check is skipped with the stated reason and does not touch the file",
      r == {"skipped": "opencv-python-headless not installed"})

# ══ 3. Pixel-grid alignment ratio ════════════════════════════════════
def blocky(p: int, h: int = 144, w: int = 192, seed: int = 3) -> np.ndarray:
    rng = np.random.default_rng(seed)
    small = rng.integers(0, 256, (h // p, w // p), dtype=np.uint8)
    return np.kron(small, np.ones((p, p), dtype=np.uint8))


art = blocky(4)
g = grid.gradient_ratio(art, 4)
check("grid: random 4 px blocks give a very high ratio at P=4", g["ratio"] > 20 and g["ratio_h"] > 20 and g["ratio_v"] > 20)
check("grid: the same art read at P=3 is not grid-aligned (ratio near 1 or below)", grid.gradient_ratio(art, 3)["ratio"] < 1.6)
shifted = np.roll(art, 1, axis=1)
check("grid: shifting the art by 1 px off the grid removes the alignment at P=4",
      grid.gradient_ratio(shifted, 4)["ratio_h"] < 1.6)
sm = smooth_texture(144, 192, 5, blur=6)
gs = grid.gradient_ratio(sm, 4)
check("grid: smooth texture gives about 1 (0.8 to 1.25)", 0.8 < gs["ratio"] < 1.25)
from PIL import Image, ImageFilter  # noqa: E402
blur_art = np.asarray(Image.fromarray(art).filter(ImageFilter.GaussianBlur(2)))
check("grid: blurring the art lowers the ratio substantially", grid.gradient_ratio(blur_art, 4)["ratio"] < 0.5 * g["ratio"])
g8 = grid.gradient_ratio(art, 8)
check("grid: the 2P ratio is lower than the P ratio for a 4 px grid (the 8 px boundaries hold only half the edges)",
      1.0 < g8["ratio"] < g["ratio"])
check("grid: a flat image has no gradient, so no ratio", grid.gradient_ratio(np.full((64, 64), 9, np.uint8), 4)["ratio"] is None)
try:
    grid.gradient_ratio(art, 1)
    bad_p = False
except ValueError:
    bad_p = True
check("grid: P below 2 is rejected", bad_p)

if HAVE_FFMPEG:
    tmp = Path(tempfile.mkdtemp(prefix="va-checks-"))
    try:
        write_clip(tmp / "art.mp4", (rgb(blocky(4, seed=s)) for s in range(12)))
        r = grid.measure(tmp / "art.mp4", 192, 144, 0.4, p=4, samples=3)
        check("grid/clip: P=4 art clip reports min/median/max, P and sample count, all well above 1",
              r["p"] == 4 and r["samples"] == 3 and r["min"] > 5 and r["min"] <= r["median"] <= r["max"]
              and "ratio_2p" in r)
        write_clip(tmp / "smooth.mp4", (rgb(smooth_texture(144, 192, 5, blur=6)) for _ in range(12)))
        r = grid.measure(tmp / "smooth.mp4", 192, 144, 0.4, p=4, samples=3)
        check("grid/clip: a smooth clip reads about 1", 0.75 < r["median"] < 1.3)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

# ══ 4. Integration: CLI, JSON, report ════════════════════════════════
ns = M.parse_args(["x.mp4"])
check("cli: the three checks are opt-in (default run unchanged)", ns.pts is False and ns.motion is False and ns.grid is None)
ns = M.parse_args(["x.mp4", "--pts", "--motion", "--grid", "4"])
check("cli: --pts --motion --grid P parse", ns.pts and ns.motion and ns.grid == 4)

a_skip = {"motion": {"skipped": "opencv-python-headless not installed"}}
lines = report.checks_section(a_skip)
check("report: a skipped motion check says exactly why",
      any("motion: skipped (opencv-python-headless not installed)" in l for l in lines))
check("report: nothing is added when no optional check was requested", report.checks_section({}) == [])
pts_res = timing.analyse_times(gk, nominal_fps=30, keyframes=keys)
rep = "\n".join(report.checks_section({"pts": pts_res}))
check("report: PTS section lists counts, notes separately and the join caveat",
      "Frames" in rep and "Notes (not defects)" in rep and "timestamp irregularity at a keyframe" in rep)
rep = "\n".join(report.checks_section({"grid": {"p": 4, "samples": 3, "min": 1.2, "median": 1.9, "max": 2.4,
                                                  "ratio_2p": {"min": 1.0, "median": 1.4, "max": 1.6}}}))
check("report: grid section states P, min/median/max and that it does not detect codec blocking",
      "P = 4" in rep and "1.9" in rep and "codec blocking" in rep)

if HAVE_FFMPEG:
    tmp = Path(tempfile.mkdtemp(prefix="va-checks-"))
    try:
        write_clip(tmp / "art.mp4", (rgb(blocky(4, seed=s % 3)) for s in range(60)))
        out = tmp / "o"
        with contextlib.redirect_stdout(io.StringIO()):
            rc = M.main([str(tmp / "art.mp4"), "-o", str(out), "--llm", "off", "--no-asr", "--no-ocr", "--no-pdf",
                         "--pts", "--motion", "--grid", "4", "--grid-samples", "3", "--motion-pairs", "3"])
        a = json.loads((out / "analysis.json").read_text(encoding="utf-8"))
        rep = (out / "report.md").read_text(encoding="utf-8")
        check("e2e: exit 0 and the three sections are in analysis.json",
              rc == 0 and a["pts"]["frames"] == 60 and a["grid"]["p"] == 4
              and ("skipped" in a["motion"]) == (not HAVE_CV2))
        check("e2e: the human report carries the optional-check sections",
              "## Optional checks" in rep and "Pixel-grid alignment" in rep and "PTS" in rep
              and ("motion: skipped (opencv-python-headless not installed)" in rep if not HAVE_CV2 else "Global motion" in rep))
        with contextlib.redirect_stdout(io.StringIO()):
            M.main([str(tmp / "art.mp4"), "-o", str(tmp / "o2"), "--llm", "off", "--no-asr", "--no-ocr", "--no-pdf"])
        a2 = json.loads((tmp / "o2" / "analysis.json").read_text(encoding="utf-8"))
        rep2 = (tmp / "o2" / "report.md").read_text(encoding="utf-8")
        check("e2e: without the flags there are no new sections at all",
              not any(k in a2 for k in ("pts", "motion", "grid")) and "## Optional checks" not in rep2)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
else:
    skip("e2e optional-check tests", "ffmpeg/ffprobe not on PATH")

n_fail = sum(1 for _, c in OK if not c)
print(f"\n{len(OK) - n_fail}/{len(OK)} passed")
sys.exit(1 if n_fail else 0)
