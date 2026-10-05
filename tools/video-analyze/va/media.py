"""Container probing and video-stream measurements via ffprobe/ffmpeg."""
from __future__ import annotations

import json
import math
import logging
import re
import shutil
import subprocess
import tempfile
from fractions import Fraction
from pathlib import Path

import numpy as np

LOG = logging.getLogger("video-analyze")

# Two decoder threads: full-speed x264 decoding of several streams at once has
# exhausted RAM on small hosts before; measurements do not need more.
FFMPEG = ["ffmpeg", "-hide_banner", "-nostdin", "-threads", "2"]


class ToolMissing(Exception):
    pass


def require(*binaries: str) -> None:
    missing = [b for b in binaries if shutil.which(b) is None]
    if missing:
        raise ToolMissing(f"required program(s) not on PATH: {', '.join(missing)}")


def run(cmd: list[str], timeout: float | None = None) -> subprocess.CompletedProcess:
    LOG.debug("exec: %s", " ".join(cmd))
    return subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout)


def _ratio(text: str | None) -> float | None:
    if not text or text in ("0/0", "N/A"):
        return None
    try:
        return float(Fraction(text))
    except (ValueError, ZeroDivisionError):
        return None


def _num(value, cast=float):
    try:
        return cast(value)
    except (TypeError, ValueError):
        return None


def probe(path: Path) -> dict:
    """Container and stream facts. Raises ValueError when ffprobe cannot read the file."""
    p = run(["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams",
             str(path)])
    if p.returncode != 0:
        raise ValueError(f"ffprobe could not read {path.name}: {p.stderr.strip()[:300]}")
    raw = json.loads(p.stdout)
    fmt = raw.get("format", {})
    streams = raw.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"
                  and s.get("disposition", {}).get("attached_pic") != 1), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    out: dict = {
        "container": fmt.get("format_name"),
        "duration_s": _num(fmt.get("duration")),
        "size_bytes": _num(fmt.get("size"), int),
        "bitrate_bps": _num(fmt.get("bit_rate"), int),
        "subtitle_streams": sum(1 for s in streams if s.get("codec_type") == "subtitle"),
        "video": None,
        "audio": None,
    }
    if video:
        fps = _ratio(video.get("avg_frame_rate")) or _ratio(video.get("r_frame_rate"))
        nominal = _ratio(video.get("r_frame_rate"))
        w, h = video.get("width"), video.get("height")
        rot = 0
        for sd in video.get("side_data_list", []):
            if "rotation" in sd:
                rot = int(sd["rotation"])
        if abs(rot) in (90, 270):
            w, h = h, w
        vbr = _num(video.get("bit_rate"), int)
        out["video"] = {
            "codec": video.get("codec_name"), "profile": video.get("profile"),
            "width": w, "height": h, "pix_fmt": video.get("pix_fmt"),
            "fps": round(fps, 3) if fps else None,
            "nominal_fps": round(nominal, 3) if nominal else None,
            "variable_frame_rate": bool(fps and nominal and abs(fps - nominal) / nominal > 0.01),
            "frames": _num(video.get("nb_frames"), int),
            "bitrate_bps": vbr,
            "bits_per_pixel": round(vbr / (w * h * fps), 4) if vbr and w and h and fps else None,
            "color_space": video.get("color_space"), "color_transfer": video.get("color_transfer"),
            "color_primaries": video.get("color_primaries"),
            "field_order": video.get("field_order"),
            "start_time_s": _num(video.get("start_time")),
            "aspect_ratio": round(w / h, 4) if w and h else None,
        }
    if audio:
        out["audio"] = {
            "codec": audio.get("codec_name"), "sample_rate": _num(audio.get("sample_rate"), int),
            "channels": audio.get("channels"), "channel_layout": audio.get("channel_layout"),
            "bitrate_bps": _num(audio.get("bit_rate"), int),
            "start_time_s": _num(audio.get("start_time")),
        }
    if out["video"] and out["audio"]:
        a, v = out["audio"]["start_time_s"], out["video"]["start_time_s"]
        if a is not None and v is not None:
            out["av_start_offset_ms"] = round((a - v) * 1000, 1)
    return out


_FRAME = re.compile(r"frame:(\d+)\s+pts:\S+\s+pts_time:([\d.]+)")
_KV = re.compile(r"lavfi\.([\w.]+)=(\S+)")


def _metadata_frames(text: str) -> list[dict]:
    """Parse `metadata=print` output into one dict per frame."""
    frames: list[dict] = []
    for line in text.splitlines():
        m = _FRAME.search(line)
        if m:
            frames.append({"t": float(m.group(2))})
            continue
        m = _KV.search(line)
        if m and frames:
            frames[-1][m.group(1)] = m.group(2)
    return frames


def scene_pass(path: Path) -> dict:
    """One full decode feeding two branches.

    Branch 1 examines every frame at 320 px width: scene-change score, black
    intervals, freeze intervals — so cut detection has full temporal coverage.
    Branch 2 takes one frame per second at native resolution for ffmpeg's
    blockiness and blur estimates.
    """
    with tempfile.TemporaryDirectory() as tmp:
        qfile = Path(tmp) / "quality.txt"
        graph = ("[0:v]split=2[a][b];"
                 "[a]scale=320:-2,blackdetect=d=0.2:pix_th=0.10,freezedetect=n=-60dB:d=1.0,"
                 "select='gte(scene,0)',metadata=print:file=-[cuts];"
                 f"[b]fps=1,blockdetect,blurdetect,metadata=print:file={qfile}[quality]")
        p = run(FFMPEG + ["-i", str(path), "-an", "-filter_complex", graph,
                          "-map", "[cuts]", "-f", "null", "-", "-map", "[quality]", "-f", "null", "-"])
        if p.returncode != 0:
            raise ValueError(f"ffmpeg scene pass failed: {p.stderr.strip()[-300:]}")
        qframes = _metadata_frames(qfile.read_text(errors="replace")) if qfile.is_file() else []
    frames = _metadata_frames(p.stdout)
    times = np.array([f["t"] for f in frames], dtype=np.float64)
    scores = np.array([float(f.get("scene_score", 0)) for f in frames], dtype=np.float32)
    black = [{"start": float(a), "end": float(b), "duration": float(d)} for a, b, d in re.findall(
        r"black_start:([\d.]+)\s+black_end:([\d.]+)\s+black_duration:([\d.]+)", p.stderr)]
    starts = [float(x) for x in re.findall(r"freeze_start: ([\d.]+)", p.stderr)]
    ends = [float(x) for x in re.findall(r"freeze_end: ([\d.]+)", p.stderr)]
    freezes = [{"start": s, "end": ends[i] if i < len(ends) else None} for i, s in enumerate(starts)]
    quality = {
        "samples": len(qframes), "t": np.array([f["t"] for f in qframes]),
        "block": np.array([float(f["block"]) for f in qframes if "block" in f]),
        "blur": np.array([float(f["blur"]) for f in qframes if "blur" in f]),
    }
    return {"times": times, "scores": scores, "black": black, "freezes": freezes, "quality": quality}


def shots_from_scores(times: np.ndarray, scores: np.ndarray, duration: float,
                      threshold: float = 0.30, min_len: float = 0.25) -> tuple[list[dict], list[dict]]:
    """Split into shots at hard cuts; also flag possible gradual transitions.

    A hard cut is a frame whose scene score exceeds `threshold`. A gradual
    transition (dissolve, wipe, fade) is a run of at least five consecutive
    frames with moderate scores whose sum exceeds the threshold; those are
    reported separately with low confidence and do not split shots.
    """
    cuts: list[tuple[float, float]] = []
    last = 0.0
    for t, s in zip(times, scores):
        if s >= threshold and t - last >= min_len:
            cuts.append((float(t), float(s)))
            last = float(t)
    bounds = [0.0] + [c[0] for c in cuts] + [duration]
    shots = []
    for i in range(len(bounds) - 1):
        start, end = bounds[i], bounds[i + 1]
        if end - start <= 0:
            continue
        mask = (times >= start) & (times < end)
        inner = scores[mask][1:] if mask.sum() > 1 else scores[mask]
        shots.append({
            "id": len(shots) + 1, "start": round(start, 3), "end": round(end, 3),
            "duration": round(end - start, 3),
            "cut_score": round(cuts[i - 1][1], 3) if i > 0 else None,
            "motion": round(float(inner.mean()), 4) if inner.size else 0.0,
        })

    gradual, run_start, run_sum, run_n = [], None, 0.0, 0
    lo = max(threshold / 15, 0.02)
    for t, s in zip(times, scores):
        if lo <= s < threshold:
            if run_start is None:
                run_start, run_sum, run_n = float(t), 0.0, 0
            run_sum += float(s)
            run_n += 1
            run_end = float(t)
        else:
            if run_start is not None and run_n >= 5 and run_sum >= threshold:
                gradual.append({"start": round(run_start, 3), "end": round(run_end, 3),
                                "strength": round(run_sum, 3)})
            run_start = None
    if run_start is not None and run_n >= 5 and run_sum >= threshold:
        gradual.append({"start": round(run_start, 3), "end": round(run_end, 3),
                        "strength": round(run_sum, 3)})
    return shots, gradual


def visual_series(path: Path, width: int, height: int, fps: float = 2.0) -> dict:
    """Low-resolution colour time series: luma, contrast, saturation, colourfulness, palette.

    Frames are sampled at `fps` and scaled to 160 px wide, so this describes
    broad tone and colour over time, not fine detail.
    """
    w = 160
    h = max(2, int(round(w * height / width / 2)) * 2)
    cmd = FFMPEG + ["-i", str(path), "-an", "-vf", f"fps={fps},scale={w}:{h}",
                    "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    LOG.debug("exec: %s", " ".join(cmd))
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    size = w * h * 3
    rows, hue_hist, pool = [], np.zeros(12), []
    rng = np.random.default_rng(0)
    assert proc.stdout is not None
    while True:
        buf = proc.stdout.read(size)
        if len(buf) < size:
            break
        rgb = np.frombuffer(buf, dtype=np.uint8).reshape(h, w, 3).astype(np.float32)
        r, g, b = rgb[..., 0], rgb[..., 1], rgb[..., 2]
        luma = 0.2126 * r + 0.7152 * g + 0.0722 * b
        mx, mn = rgb.max(axis=2), rgb.min(axis=2)
        sat = np.where(mx > 0, (mx - mn) / np.maximum(mx, 1), 0)
        rg, yb = r - g, 0.5 * (r + g) - b
        colourful = float(np.hypot(rg.std(), yb.std()) + 0.3 * np.hypot(rg.mean(), yb.mean()))
        rows.append((luma.mean() / 255, luma.std() / 255, float((luma < 8).mean()),
                     float((luma > 247).mean()), float(sat.mean()), colourful))
        hue_hist += _hue_histogram(rgb, sat, mx, mn)
        flat = rgb.reshape(-1, 3)
        pool.append(flat[rng.integers(0, len(flat), 200)])
    proc.wait()
    if not rows:
        return {"samples": 0}
    arr = np.array(rows)
    t = np.arange(len(rows)) / fps
    return {
        "samples": len(rows), "fps": fps, "t": t,
        "luma": arr[:, 0], "contrast": arr[:, 1], "crushed": arr[:, 2], "clipped": arr[:, 3],
        "saturation": arr[:, 4], "colourfulness": arr[:, 5],
        "hue_histogram": (hue_hist / max(hue_hist.sum(), 1e-9)).round(4).tolist(),
        "palette": _palette(np.concatenate(pool)),
    }


def _hue_histogram(rgb, sat, mx, mn) -> np.ndarray:
    """Saturation-weighted histogram of hue in 12 bins of 30 degrees."""
    r, g, b = rgb[..., 0], rgb[..., 1], rgb[..., 2]
    d = np.maximum(mx - mn, 1e-6)
    hue = np.where(mx == r, ((g - b) / d) % 6, np.where(mx == g, (b - r) / d + 2, (r - g) / d + 4))
    bins = (hue * 2).astype(int) % 12
    return np.bincount(bins.ravel(), weights=sat.ravel(), minlength=12)[:12]


def _palette(pixels: np.ndarray, k: int = 6) -> list[dict]:
    """Dominant colours by k-means over a random pixel sample from the whole video."""
    px = pixels.astype(np.float32)
    rng = np.random.default_rng(0)
    centres = px[rng.choice(len(px), size=min(k, len(px)), replace=False)]
    for _ in range(12):
        dist = ((px[:, None, :] - centres[None, :, :]) ** 2).sum(axis=2)
        label = dist.argmin(axis=1)
        for i in range(len(centres)):
            if (label == i).any():
                centres[i] = px[label == i].mean(axis=0)
    share = np.bincount(label, minlength=len(centres)) / len(px)
    order = share.argsort()[::-1]
    return [{"hex": "#%02x%02x%02x" % tuple(int(round(c)) for c in centres[i]),
             "share": round(float(share[i]), 3)} for i in order if share[i] > 0.01]


def plan_frames(shots: list[dict], every: float, cap: int) -> list[dict]:
    """Representative frame times: each shot's midpoint, plus one per `every` seconds in long shots."""
    plan = []
    for s in shots:
        n = max(1, math.ceil(s["duration"] / every))
        for i in range(n):
            plan.append({"t": round(s["start"] + s["duration"] * (i + 0.5) / n, 3), "shot": s["id"]})
    if len(plan) > cap:
        idx = np.linspace(0, len(plan) - 1, cap).round().astype(int)
        plan = [plan[i] for i in sorted(set(idx.tolist()))]
    for i, f in enumerate(plan, 1):
        f["id"] = f"F{i:03d}"
    return plan


def extract_frame(path: Path, t: float, dest: Path, max_width: int = 1280) -> bool:
    p = run(FFMPEG + ["-ss", f"{t:.3f}", "-i", str(path), "-frames:v", "1",
                      "-vf", f"scale='min({max_width},iw)':-2", "-q:v", "3", "-y", str(dest)])
    return p.returncode == 0 and dest.is_file() and dest.stat().st_size > 0
