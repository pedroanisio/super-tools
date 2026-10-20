"""Compare a recreation render against the measured source interval.

Whole-clip SSIM and PSNR come from ffmpeg's filters, cuts are re-measured on
both files with the same scene-score threshold V1 uses and paired, loudness
is EBU R128 integrated, and a side-by-side comparison video plus a one-frame
per-second contact sheet are written for a human to look at.
"""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np

from measure import MeasureError, scene_scores
from recreate import (
    Evidence,
    RecreateError,
    frame_at,
    load_evidence,
    sample_times,
    ssim_gray,
)

JSON = dict[str, Any]
CUT_THRESHOLD = 0.3
FLASH_WINDOW = 0.2
FLASH_MAE = 12.0


def _ffmpeg_log(args: list[str]) -> str:
    proc = subprocess.run(
        ["ffmpeg", "-v", "info", "-nostats", "-y", *args],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise RecreateError(
            "verify_failed", f"ffmpeg exited {proc.returncode}: {proc.stderr[-800:]}"
        )
    return proc.stderr


def quality(
    source: Path, start: float, duration: float, render: Path
) -> tuple[float, float]:
    """Whole-interval SSIM and average PSNR from ffmpeg; PSNR of identical input is capped at 99."""
    log = _ffmpeg_log(
        [
            "-ss",
            f"{start:.6f}",
            "-t",
            f"{duration:.6f}",
            "-i",
            str(source),
            "-i",
            str(render),
            "-lavfi",
            "[0:v][1:v]ssim;[0:v][1:v]psnr",
            "-f",
            "null",
            "-",
        ]
    )
    ssim = re.search(r"SSIM .* All:([0-9.]+)", log)
    psnr = re.search(r"PSNR .* average:([0-9.]+|inf)", log)
    if not ssim or not psnr:
        raise RecreateError(
            "verify_failed", "ffmpeg did not report SSIM/PSNR: " + log[-600:]
        )
    return float(ssim.group(1)), min(99.0, float(psnr.group(1).replace("inf", "99")))


def cuts(path: Path, start: float, end: float) -> list[float]:
    """Interval-relative cut instants where the ffmpeg scene score crosses the V1 threshold."""
    try:
        rows = scene_scores(path, 0, start, end)
    except MeasureError as exc:
        raise RecreateError("verify_failed", f"cut detection failed: {exc}") from exc
    first = rows[0]["t"] if rows else start
    return [round(r["t"] - first, 3) for r in rows[1:] if r["score"] >= CUT_THRESHOLD]


def collapse_flashes(
    instants: list[float],
    returns: Callable[[float], bool],
    frame_seconds: float,
    window: float = FLASH_WINDOW,
) -> list[float]:
    """A threshold crossing after which the previous view comes back within `window` is a flash.

    A lighting pulse or a colour card crosses the scene threshold on the way in
    and, if ffmpeg's change-of-difference score catches it, on the way out;
    measure absorbs such views into a flash transition rather than a cut, so
    verify applies the same rule to the source and the render before pairing
    cuts. `returns(t)` says whether the view just before instant `t` is seen
    again within `window` seconds after it. A flash and every crossing inside
    its window are dropped. Any other crossing is a cut, and crossings within
    three frames of it belong to the same cut (a transition spread over two
    frames scores twice).
    """
    kept: list[float] = []
    until = -math.inf
    for t in sorted(instants):
        if t <= until:
            continue
        if returns(t):
            until = t + window
            continue
        kept.append(t)
        until = t + 3 * frame_seconds
    return kept


def measured_cuts(
    path: Path, start: float, end: float, frame_seconds: float
) -> list[float]:
    """Interval-relative cuts of PATH with lighting flashes removed."""

    def returns(t: float) -> bool:
        before: np.ndarray = frame_at(path, start + t - 1.5 * frame_seconds).astype(
            float
        )
        probes = np.arange(
            1.5 * frame_seconds, max(FLASH_WINDOW, 2 * frame_seconds), frame_seconds
        )
        return any(
            float(np.abs(before - frame_at(path, start + t + dt).astype(float)).mean())
            <= FLASH_MAE
            for dt in probes
        )

    return collapse_flashes(cuts(path, start, end), returns, frame_seconds)


def pair_cuts(source_cuts: list[float], render_cuts: list[float]) -> list[JSON]:
    """Pair each source cut with the nearest render cut and their signed delta in seconds."""
    pairs = []
    for c in source_cuts:
        nearest = min(render_cuts, key=lambda r: abs(r - c)) if render_cuts else None
        pairs.append(
            dict(
                source=c,
                render=nearest,
                delta=None if nearest is None else round(nearest - c, 3),
            )
        )
    return pairs


def loudness(
    path: Path, start: float = 0.0, duration: float | None = None
) -> float | None:
    """Integrated EBU R128 loudness of a window in LUFS, or None when ffmpeg reports none."""
    args = ["-ss", f"{start:.6f}"]
    if duration is not None:
        args += ["-t", f"{duration:.6f}"]
    log = _ffmpeg_log(
        [*args, "-i", str(path), "-af", "ebur128=framelog=quiet", "-f", "null", "-"]
    )
    found = re.search(r"I:\s+(-?[0-9.]+) LUFS", log)
    return float(found.group(1)) if found else None


def per_shot(evidence: Evidence, render: Path) -> list[JSON]:
    """Mean SSIM of the render against the source over each shot's sample instants."""
    rows = []
    for shot in evidence.shots:
        scores = [
            ssim_gray(
                frame_at(render, t), frame_at(evidence.source, evidence.start + t)
            )
            for t in sample_times(shot, frame_seconds=evidence.frame_seconds)
        ]
        rows.append(
            dict(
                shot=shot.index + 1,
                t0=shot.t0,
                t1=shot.t1,
                ssim=round(sum(scores) / len(scores), 4),
            )
        )
    return rows


def comparison(
    source: Path, start: float, duration: float, render: Path, out_dir: Path
) -> tuple[Path, Path]:
    """Write a side-by-side source/recreation video and a contact sheet of it; return both paths."""
    video = out_dir / "compare.mp4"
    sheet = out_dir / "compare-sheet.png"
    label = "drawtext=text='%s':x=10:y=10:fontsize=28:fontcolor=white:box=1:boxcolor=black@0.5"
    _ffmpeg_log(
        [
            "-ss",
            f"{start:.6f}",
            "-t",
            f"{duration:.6f}",
            "-i",
            str(source),
            "-i",
            str(render),
            "-lavfi",
            f"[0:v]{label % 'source'}[a];[1:v]{label % 'recreation'}[b];[a][b]hstack",
            "-map",
            "1:a?",
            "-c:v",
            "libx264",
            "-crf",
            "20",
            "-c:a",
            "aac",
            str(video),
        ]
    )
    columns = 3
    rows = max(1, min(8, -(-int(duration) // columns)))
    _ffmpeg_log(
        [
            "-i",
            str(video),
            "-vf",
            f"fps=1,scale=960:-1,tile={columns}x{rows}",
            "-frames:v",
            "1",
            str(sheet),
        ]
    )
    video.chmod(0o600)
    sheet.chmod(0o600)
    return video, sheet


def verify(
    evidence_path: Path, render: Path, out_dir: Path, source: Path | None = None
) -> JSON:
    """Measure a render against its source interval and write verify.json plus the comparison media."""
    ev = load_evidence(evidence_path)
    if source is not None:
        ev.source = Path(source)
    if not ev.source.is_file():
        raise RecreateError("source_missing", f"Source video not found: {ev.source}")
    if not Path(render).is_file():
        raise RecreateError("render_missing", f"Render not found: {render}")
    out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    out_dir.chmod(0o700)
    ssim, psnr = quality(ev.source, ev.start, ev.duration, render)
    source_cuts = measured_cuts(ev.source, ev.start, ev.end, ev.frame_seconds)
    render_cuts = measured_cuts(render, 0.0, ev.duration, ev.frame_seconds)
    pairs = pair_cuts(source_cuts, render_cuts)
    deltas = [abs(p["delta"]) for p in pairs if p["delta"] is not None]
    shots = per_shot(ev, render)
    video, sheet = comparison(ev.source, ev.start, ev.duration, render, out_dir)
    result = dict(
        ssim_all=ssim,
        psnr_avg_db=psnr,
        shots=shots,
        min_shot_ssim=min(s["ssim"] for s in shots),
        cuts_source=source_cuts,
        cuts_render=render_cuts,
        cut_pairs=pairs,
        max_cut_delta=max(deltas) if deltas else None,
        unmatched_source_cuts=sum(
            1 for p in pairs if p["delta"] is None or abs(p["delta"]) > 0.05
        ),
        loudness_lufs=dict(
            source=loudness(ev.source, ev.start, ev.duration) if ev.has_audio else None,
            render=loudness(render),
        ),
        compare_video=str(video),
        compare_sheet=str(sheet),
    )
    old = os.umask(0o077)
    try:
        (out_dir / "verify.json").write_text(
            json.dumps(result, indent=2, allow_nan=False) + "\n"
        )
    finally:
        os.umask(old)
    return result
