"""Local video measurements with explicit uncertainty and interval-relative evidence.

Camera transforms map the first frame of each shot into the current frame.
No scene, plate, sprite or audio assets are exported by this V1 module.
"""

from __future__ import annotations

import csv
import io
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from concurrent.futures import ThreadPoolExecutor
from difflib import SequenceMatcher
from fractions import Fraction
from itertools import islice
from pathlib import Path
from threading import Lock
from typing import Any, Iterator

import cv2
import numpy as np
from PIL import Image, ImageDraw

JSON = dict[str, Any]
cv2.setNumThreads(1)
cv2.setRNGSeed(0)


class MeasureError(Exception):
    """A stable machine-readable failure at the measurement boundary."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def _run(
    args: list[str], data: bytes | None = None, *, env: dict[str, str] | None = None
) -> bytes:
    if args[0] == "tesseract" and env is None:
        env = {**os.environ, "OMP_THREAD_LIMIT": "1"}
    try:
        p = subprocess.run(args, input=data, capture_output=True, check=False, env=env)
    except OSError as exc:
        raise MeasureError("dependency_missing", f"{args[0]}: {exc}") from exc
    if p.returncode:
        raise MeasureError("decode_failed", p.stderr.decode(errors="replace")[-1500:])
    return p.stdout


def _finding(
    kind: str,
    t0: float,
    t1: float,
    value: JSON,
    method: str,
    frames: list[float],
    metric: JSON,
    confidence: float,
    limitations: list[str],
) -> JSON:
    return dict(
        id="",
        kind=kind,
        t0=float(t0),
        t1=float(t1),
        value=value,
        method=method,
        evidence=dict(frames=[float(t) for t in frames], metric=metric),
        confidence=float(confidence),
        limitations=limitations,
    )


def _probe(path: Path) -> tuple[JSON, JSON]:
    try:
        meta = json.loads(
            _run(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-show_streams",
                    "-show_format",
                    "-of",
                    "json",
                    str(path),
                ]
            )
        )
    except (MeasureError, ValueError) as exc:
        raise MeasureError("probe_failed", f"Cannot probe {path}: {exc}") from exc
    videos = [
        s
        for s in meta["streams"]
        if s["codec_type"] == "video"
        and not s.get("disposition", {}).get("attached_pic")
    ]
    if not videos:
        raise MeasureError("no_video_stream", "Input has no video stream")
    return meta, videos[0]


def scene_scores(path: Path, stream: int, start: float, end: float) -> list[JSON]:
    """Read ffmpeg scene scores and original PTS for every selected video frame."""
    graph = "select='gte(scene,0)',metadata=print:file=-"
    raw = _run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-threads",
            "1",
            "-i",
            str(path),
            "-t",
            str(end + 1),
            "-map",
            f"0:{stream}",
            "-an",
            "-vf",
            graph,
            "-f",
            "null",
            "-",
        ]
    ).decode()
    rows: list[JSON] = []
    current = None
    for line in raw.splitlines():
        m = re.search(r"frame:(\d+).*pts_time:([-\d.e+]+)", line)
        if m:
            current = dict(frame=int(m[1]), t=float(m[2]), score=0.0)
            if start <= current["t"] < end:
                rows.append(current)
        elif line.startswith("lavfi.scene_score=") and current is not None:
            current["score"] = float(line.split("=")[1])
    if not rows:
        raise MeasureError(
            "empty_interval", "No decoded video frames in requested interval"
        )
    return rows


def _decode(
    path: Path, stream: JSON, rows: list[JSON]
) -> tuple[list[np.ndarray], float]:
    """Decode every selected frame with ffmpeg, independent of OpenCV codecs."""
    width, height = stream["width"], stream["height"]
    factor = min(1.0, 480 / max(width, height))
    w, h = max(2, round(width * factor)), max(2, round(height * factor))
    # PTS selection agrees with the all-frame scene pass, including VFR inputs.
    graph = f"select='between(n,{rows[0]['frame']},{rows[-1]['frame']})',scale={w}:{h}"
    raw = _run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-threads",
            "1",
            "-i",
            str(path),
            "-map",
            f"0:{stream['index']}",
            "-an",
            "-vf",
            graph,
            "-fps_mode",
            "passthrough",
            "-frames:v",
            str(len(rows)),
            "-pix_fmt",
            "rgb24",
            "-f",
            "rawvideo",
            "-",
        ]
    )
    n = len(raw) // (h * w * 3)
    if n != len(rows):
        raise MeasureError(
            "frame_count_mismatch", f"Expected {len(rows)} frames, decoded {n}"
        )
    pixels: Any = np.frombuffer(raw, np.uint8)
    frames = list(pixels.reshape(n, h, w, 3))
    return frames, factor


def _components(
    mask: np.ndarray, minimum: int = 20
) -> list[tuple[list[int], np.ndarray]]:
    n, labels, stats, _ = cv2.connectedComponentsWithStats(mask.astype(np.uint8))
    return [
        (list(map(int, stats[i, :4])), labels == i)
        for i in range(1, n)
        if stats[i, 4] >= minimum
    ]


def _component_pixels(
    mask: np.ndarray, minimum: int = 20
) -> list[tuple[list[int], np.ndarray]]:
    """Label once and group sorted pixel indices in O(A log A), not O(seeds*A).

    Keep OpenCV's component order and exact membership. Each later seed
    operation visits its selected pixels instead of constructing/scanning a
    frame-sized boolean mask, including on highly fragmented residuals.
    """
    n, labels, stats, _ = cv2.connectedComponentsWithStats(mask.astype(np.uint8))
    order = np.argsort(labels.ravel(), kind="stable")
    ends = np.r_[0, np.cumsum(stats[:, 4])]
    return [
        (list(map(int, stats[i, :4])), order[ends[i] : ends[i + 1]])
        for i in range(1, n)
        if stats[i, 4] >= minimum
    ]


def overlays(
    frames: list[np.ndarray], box_tolerance: float = 2.0
) -> tuple[np.ndarray, list[JSON]]:
    """Locate static rectangular fills by temporal attenuation and stable edges.

    Alpha's initial estimate uses local high-frequency energy. The camera pass
    later replaces it with a plate regression where exposed plate pixels exist.
    """
    h, w = frames[0].shape[:2]
    if len(frames) < 3:
        return np.zeros((h, w), np.uint8), []
    a = np.stack(frames).astype(np.float32)
    gray = np.mean(a, axis=3)
    # Stable panel edges survive a median of *signed* spatial derivatives;
    # moving texture cancels. Closing assembles a panel's four edges.
    med = np.median(gray, axis=0).astype(np.uint8)
    contrast = float(np.clip(np.percentile(gray, 75) / 128, 0.15, 1))
    edges = cv2.Canny(med, 25 * contrast, 65 * contrast)
    edges = cv2.morphologyEx(edges, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    contours, _ = cv2.findContours(edges, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    candidates = []
    strong_rectangles = []
    for c in contours:
        x, y, bw, bh = cv2.boundingRect(c)
        area = cv2.contourArea(c)
        if bw >= 20 and bh >= 15 and bw * bh < h * w * 0.7 and area > bw * bh * 0.65:
            candidates.append([x, y, bw, bh])
    # Long horizontal boundaries survive photo texture and text interruptions.
    # Recover the other sides from median vertical derivatives between them.
    lines = cv2.HoughLinesP(
        edges,
        1,
        np.pi / 180,
        max(20, w // 10),
        minLineLength=max(20, w // 3),
        maxLineGap=10,
    )
    # Row derivatives have h-1 entries, so a line on the first or last image
    # row has no derivative of its own and cannot bound a panel.
    horizontal = sorted(
        set(
            y
            for y in (
                int(round((y1 + y2) / 2))
                for x1, y1, x2, y2 in ([] if lines is None else lines.reshape(-1, 4))
                if abs(y2 - y1) <= 1
            )
            if 1 <= y <= h - 2
        )
    )
    for top in horizontal:
        for bottom in horizontal:
            if not 15 < bottom - top < h * 0.7:
                continue
            dx = np.median(
                np.abs(np.diff(med[top + 2 : bottom - 1].astype(float), axis=1)), axis=0
            )
            sides = np.flatnonzero(dx > max(5, float(np.median(dx)) * 5))
            groups = np.split(sides, np.where(np.diff(sides) > 2)[0] + 1)
            positions = [int(g[np.argmax(dx[g])]) + 1 for g in groups if len(g)]
            for left, right in zip(positions, positions[1:]):
                if (
                    right - left > w * 0.3
                    and (right - left) * (bottom - top) < h * w * 0.7
                ):
                    dy = np.abs(np.diff(med.astype(float), axis=0))
                    if min(
                        np.median(dy[top, left:right]),
                        np.median(dy[bottom, left:right]),
                    ) > max(3, 12 * contrast):
                        signed_x = np.diff(med.astype(float), axis=1)
                        signed_y = np.diff(med.astype(float), axis=0)
                        top_sign = np.median(signed_y[top, left:right])
                        bottom_sign = np.median(signed_y[bottom, left:right])
                        left_sign = np.median(signed_x[top + 2 : bottom - 1, left - 1])
                        right_sign = np.median(
                            signed_x[top + 2 : bottom - 1, right - 1]
                        )
                        if (
                            top_sign * bottom_sign < 0
                            and left_sign * right_sign < 0
                            and top_sign * left_sign > 0
                        ):
                            rectangle = [left, top + 1, right - left, bottom - top]
                            candidates.append(rectangle)
                            strong_rectangles.append(rectangle)
    # Temporal contrast provides a second detector when fill edges are weak.
    variation = np.std(gray, axis=0)
    typical = float(np.median(variation))
    if typical > 1:
        low = (variation < typical * 0.7).astype(np.uint8)
        low = cv2.morphologyEx(low, cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))
        low = cv2.morphologyEx(low, cv2.MORPH_CLOSE, np.ones((9, 9), np.uint8))
        for box, component in _components(low, 200):
            x, y, bw, bh = box
            if (
                bw >= 20
                and bh >= 15
                and bw * bh < h * w * 0.7
                and component.sum() > bw * bh * 0.65
            ):
                candidates.append(box)
    result = []
    mask = np.zeros((h, w), np.uint8)
    for box in sorted(candidates, key=lambda b: b[2] * b[3], reverse=True):
        box = refine_panel(frames[0], box, 2)
        x, y, bw, bh = box
        if not _stable_panel(frames, box, box_tolerance):
            continue
        if np.mean(mask[y : y + bh, x : x + bw]) > 0.5:
            continue
        # Compare interior texture to a surrounding ring, removing boundaries.
        inside = np.zeros((h, w), bool)
        inside[y + 3 : y + bh - 3, x + 3 : x + bw - 3] = True
        ring = np.zeros_like(inside)
        ring[
            max(0, y - 15) : min(h, y + bh + 15), max(0, x - 15) : min(w, x + bw + 15)
        ] = True
        ring[max(0, y - 3) : y + bh + 3, max(0, x - 3) : x + bw + 3] = False
        if inside.sum() < 20 or ring.sum() < 20:
            continue
        lap = np.stack([cv2.Laplacian(g, cv2.CV_32F) for g in gray])
        energy_in = float(np.std(lap[:, inside]))
        energy_out = float(np.std(lap[:, ring]))
        alpha = float(np.clip(1 - energy_in / max(energy_out, 0.01), 0, 1))
        if alpha < 0.12:
            energy_in = float(np.percentile(np.abs(lap[:, inside]), 65))
            energy_out = float(np.percentile(np.abs(lap[:, ring]), 65))
            alpha = float(np.clip(1 - energy_in / max(energy_out, 0.01), 0, 1))
        if alpha < 0.12 and not any(
            _overlap(box, other) > 0.95
            and 0.9 < box[2] * box[3] / (other[2] * other[3]) < 1.1
            for other in strong_rectangles
        ):
            continue
        flat_colours = []
        for image in a:
            pixels = image[inside]
            flat_colours.append(
                float(
                    np.max(
                        np.percentile(pixels, 90, axis=0)
                        - np.percentile(pixels, 10, axis=0)
                    )
                )
            )
        if np.median(flat_colours) < 2.5:
            continue
        colour = np.median(a[:, inside], axis=(0, 1))
        outside = np.median(a[:, ring], axis=(0, 1))
        colour = np.clip((colour - (1 - alpha) * outside) / max(alpha, 0.01), 0, 255)
        result.append(
            dict(
                box=box,
                fill="solid" if alpha > 0.97 else "translucent",
                alpha=alpha,
                plate_samples=0,
                colour=colour.tolist(),
                residual=float(
                    np.sqrt(
                        np.mean(
                            (
                                np.std(lap[:, inside], axis=1)
                                - (1 - alpha) * np.std(lap[:, ring], axis=1)
                            )
                            ** 2
                        )
                    )
                ),
                alpha_method="local texture attenuation",
                limitations=[
                    "Alpha and colour assume comparable texture statistics inside and outside the box; not identifiable for arbitrary hidden plates. Residual units are Laplacian intensity, not plate pixels.",
                    "Axis-aligned panel candidates can include stationary texture; motion-exposed plate regression provides stronger evidence.",
                ],
            )
        )
        mask[y : y + bh, x : x + bw] = 1
    return mask, result


def _stable_panel(
    frames: list[np.ndarray], box: list[int], tolerance: float = 2.0
) -> bool:
    """Require fixed edges and mean RGB within 8/255 over the whole lifetime.

    Colour is the interior mean, excluding a two-pixel boundary. Translucent
    plates can vary within this tolerance; stronger variation is unidentifiable
    as a fixed fill here. Edge tolerance is supplied in analysis-pixel units.
    """
    colours = [_panel_colour(frame, box, tolerance) for frame in frames]
    if any(colour is None for colour in colours):
        return False
    return bool(np.max(np.ptp(colours, axis=0)) <= 8)


def _panel_colour(
    frame: np.ndarray, box: list[int], tolerance: float
) -> np.ndarray | None:
    """Observe one panel in a padded crop, rejecting a displaced boundary."""
    x, y, w, h = box
    left, top = max(0, x - 8), max(0, y - 8)
    tile = frame[top : y + h + 8, left : x + w + 8]
    measured = refine_panel(tile, [x - left, y - top, w, h], 4)
    edges = np.array(
        [
            measured[0] + left,
            measured[1] + top,
            measured[0] + left + measured[2],
            measured[1] + top + measured[3],
        ]
    )
    if np.max(np.abs(edges - [x, y, x + w, y + h])) > tolerance:
        return None
    pixels = frame[y + 2 : y + h - 2, x + 2 : x + w - 2]
    return pixels.mean(axis=(0, 1)) if pixels.size else None


def _texture(frame: np.ndarray) -> np.ndarray:
    """Dense local texture, eroded to exclude isolated glyph and graphic edges."""
    gray = frame.astype(np.float32).mean(axis=2)
    variance = np.maximum(
        0, cv2.blur(gray * gray, (5, 5)) - cv2.blur(gray, (5, 5)) ** 2
    )
    contrast = float(np.clip(np.mean(gray) / 128, 0.15, 1))
    return cv2.erode(
        (variance > 9 * contrast**2).astype(np.uint8), np.ones((5, 5), np.uint8)
    )


def _registration_texture(frame: np.ndarray) -> np.ndarray:
    """Include dense fine noise that downsampling removes from edge texture.

    Nine-pixel neighbourhood high-pass energy above two squared display levels,
    eroded by nine pixels, requires distributed detail, not an isolated edge.
    Sigma-six RGB noise retains about 3--4 squared levels at analysis resolution;
    flat fields, smooth gradients and near-flat quantization do not qualify.
    """
    gray = frame.astype(np.float32).mean(axis=2)
    high = gray - cv2.GaussianBlur(gray, (5, 5), 0)
    fine = cv2.erode(
        (cv2.blur(high * high, (9, 9)) > 2).astype(np.uint8),
        np.ones((9, 9), np.uint8),
    )
    return np.maximum(_texture(frame), fine)


def _camera_texture(frames: list[np.ndarray]) -> np.ndarray:
    """Admit fine texture only when identity already explains its majority.

    Moving-camera registration retains the dense-texture criterion: stationary
    graphic outlines must not seed a photographic camera fit. Fine noise adds
    support only when at least 12% of the image, and 75% of that fine detail,
    repeats within two display levels throughout the sampled shot.
    """
    texture = _texture(frames[0])
    fine = _registration_texture(frames[0]) > 0
    stable = np.ones(fine.shape, bool)
    for frame in frames[1:]:
        stable &= np.max(np.abs(frame.astype(float) - frames[0]), axis=2) <= 2
    persistent = float(np.mean(fine & stable))
    if persistent >= 0.12 and persistent >= float(np.mean(fine)) * 0.75:
        return np.maximum(texture, fine.astype(np.uint8))
    return texture


def _shared_background(a: np.ndarray, b: np.ndarray) -> bool:
    """Veto foreground-only boundaries on a persistent dominant flat field."""
    textures = [_texture(frame) for frame in (a, b)]
    # Shared letterboxing is not evidence that the photographic views agree.
    if all(float(texture.mean()) > 0.4 for texture in textures):
        return False
    unchanged = np.max(np.abs(a.astype(float) - b), axis=2) < 8
    if (
        min(float(texture.mean()) for texture in textures) < 0.12
        and np.mean(unchanged & (textures[0] == 0) & (textures[1] == 0)) > 0.25
    ):
        return True
    colours = []
    for frame, texture in zip((a, b), textures):
        quantized: np.ndarray = (frame // 8).astype(np.int32)
        bins = quantized[:, :, 0] * 1024 + quantized[:, :, 1] * 32 + quantized[:, :, 2]
        counts = np.bincount(bins[texture == 0], minlength=32768)
        supported = np.flatnonzero(counts >= frame.shape[0] * frame.shape[1] * 0.2)
        colours.append([np.median(frame[bins == index], axis=0) for index in supported])
    unchanged = np.max(np.abs(a.astype(float) - b), axis=2) < 8
    for first in colours[0]:
        for last in colours[1]:
            if np.max(np.abs(first - last)) <= 8:
                background = np.max(np.abs(a.astype(float) - first), axis=2) < 8
                if np.mean(unchanged & background) > 0.05:
                    return True
    return False


def camera_exclusions(frames: list[np.ndarray], mask: np.ndarray) -> np.ndarray:
    """Mask fixed edges and uniform graphics, including late appearances."""
    a = np.stack(frames).astype(np.float32)
    gray = a.mean(axis=3)
    stable = np.ptp(gray, axis=0) < 1.5
    gradient = np.max(
        np.stack(
            [
                np.abs(cv2.Sobel(g, cv2.CV_32F, 1, 0))
                + np.abs(cv2.Sobel(g, cv2.CV_32F, 0, 1))
                for g in gray
            ]
        ),
        axis=0,
    )
    fixed = stable & (gradient > 30)
    textured = _camera_texture(frames) > 0
    fixed_mask = cv2.dilate(fixed.astype(np.uint8), np.ones((3, 3), np.uint8))
    remaining = cv2.erode(
        ((mask == 0) & (fixed_mask == 0)).astype(np.uint8), np.ones((9, 9), np.uint8)
    )
    # Near-static photos also have fixed edges. Do not remove their dense
    # texture when the fixed-edge hypothesis would erase registration support.
    if np.mean(textured & (remaining > 0)) < 0.02:
        fixed &= ~textured
    result = mask.copy()
    result[cv2.dilate(fixed.astype(np.uint8), np.ones((3, 3), np.uint8)) > 0] = 1
    for f in a:
        mean = cv2.blur(f, (3, 3))
        variance = np.maximum(0, cv2.blur(f * f, (3, 3)) - mean * mean).mean(axis=2)
        flat = (variance < 5) & (np.ptp(f, axis=2) > 25)
        for box, region in _components(flat, 6):
            x, y, bw, bh = box
            pixels = f[region]
            if bw * bh < mask.size * 0.7 and np.max(np.std(pixels, axis=0)) < 3:
                # Mask the observed graphics, not their bounding rectangle:
                # an outline can surround valid photographic registration area.
                result[
                    cv2.dilate(region.astype(np.uint8), np.ones((9, 9), np.uint8)) > 0
                ] = 1
    return result


def refine_box(frame: np.ndarray, box: list[int], colour: list[float]) -> list[int]:
    """Recover solid fill edges from source pixels around the coarse box."""
    x, y, w, h = box
    pad = 12
    x0, y0 = max(0, x - pad), max(0, y - pad)
    tile = frame[
        y0 : min(frame.shape[0], y + h + pad), x0 : min(frame.shape[1], x + w + pad)
    ]
    selected = np.max(np.abs(tile.astype(float) - np.array(colour)), axis=2) < 16
    regions = _components(selected, 4)
    if not regions:
        return box
    best = max(regions, key=lambda b: b[1].sum())[0]
    measured = [best[0] + x0, best[1] + y0, best[2], best[3]]
    return refine_panel(frame, measured, 3)


def refine_panel(frame: np.ndarray, box: list[int], pad: int = 8) -> list[int]:
    """Locate straight rectangle boundaries by median edge contrast."""
    x, y, w, h = box
    # Edge searches inspect only the box and its padding. Preserve the exact
    # stencil while avoiding full-resolution image derivatives for every key.
    origin_x, origin_y = max(0, x - pad - 1), max(0, y - pad - 1)
    tile = frame[origin_y : y + h + pad + 2, origin_x : x + w + pad + 2]
    x, y = x - origin_x, y - origin_y
    gray = tile.astype(float).mean(axis=2)
    dx = np.abs(np.diff(gray, axis=1))
    dy = np.abs(np.diff(gray, axis=0))

    def edge(image: np.ndarray, centre: int, lo: int, hi: int, vertical: bool) -> int:
        a, b = (
            max(0, centre - pad),
            min(image.shape[1 if vertical else 0], centre + pad + 1),
        )
        tile = image[lo:hi, a:b] if vertical else image[a:b, lo:hi]
        score = np.median(tile, axis=0 if vertical else 1)
        return a + int(np.argmax(score)) + 1 if len(score) else centre

    left = edge(dx, x, y + 3, y + h - 3, True)
    right = edge(dx, x + w, y + 3, y + h - 3, True)
    top = edge(dy, y, x + 3, x + w - 3, False)
    bottom = edge(dy, y + h, x + 3, x + w - 3, False)
    return [origin_x + left, origin_y + top, max(1, right - left), max(1, bottom - top)]


SELECT_TERMS_PER_PASS = 1024
"""Bound expression size; balanced sums keep ffmpeg parser depth small."""


def _select_expression(frames: list[int]) -> str:
    """Build a select expression from sorted frame numbers, one term per run."""
    terms: list[list[int]] = []
    for n in frames:
        if terms and n == terms[-1][1] + 1:
            terms[-1][1] = n
        else:
            terms.append([n, n])
    expressions = [f"eq(n,{a})" if a == b else f"between(n,{a},{b})" for a, b in terms]

    def balanced(items: list[str]) -> str:
        # A long left-associative sum exhausts ffmpeg's recursive parser.
        # Parenthesized halves have logarithmic depth and identical selection.
        if len(items) <= 16:
            return "+".join(items)
        middle = len(items) // 2
        return f"({balanced(items[:middle])})+({balanced(items[middle:])})"

    return balanced(expressions)


def decode_selected(
    path: Path, stream: JSON, frames: list[int]
) -> Iterator[tuple[int, np.ndarray]]:
    """Yield (frame number, source-resolution RGB frame) for the given frames.

    Frame numbers are sorted and deduplicated. The selection is split so that
    no decoder pass carries more than SELECT_TERMS_PER_PASS terms, and a pass
    that returns fewer frames than requested is a typed failure that names the
    first missing frame and quotes ffmpeg's own message.
    """
    width, height = stream["width"], stream["height"]
    count = width * height * 3
    wanted = sorted(set(frames))
    pending = wanted
    while pending:
        terms: list[list[int]] = []
        for n in pending:
            if terms and n == terms[-1][1] + 1:
                terms[-1][1] = n
            elif len(terms) == SELECT_TERMS_PER_PASS:
                break
            else:
                terms.append([n, n])
        batch = [n for n in pending if n <= terms[-1][1]]
        pending = pending[len(batch) :]
        args = [
            "ffmpeg",
            "-v",
            "error",
            "-threads",
            "1",
            "-i",
            str(path),
            "-map",
            f"0:{stream['index']}",
            "-an",
            "-vf",
            "select='" + _select_expression(batch) + "'",
            "-fps_mode",
            "passthrough",
            "-frames:v",
            str(len(batch)),
            "-pix_fmt",
            "rgb24",
            "-f",
            "rawvideo",
            "-",
        ]
        try:
            proc = subprocess.Popen(
                args, stdout=subprocess.PIPE, stderr=subprocess.PIPE
            )
        except OSError as exc:
            raise MeasureError("dependency_missing", f"{args[0]}: {exc}") from exc
        with proc:
            assert proc.stdout is not None and proc.stderr is not None
            for n in batch:
                raw = proc.stdout.read(count)
                if len(raw) != count:
                    proc.stdout.close()
                    error = proc.stderr.read().decode(errors="replace")[-1500:]
                    proc.wait()
                    raise MeasureError(
                        "frame_count_mismatch",
                        f"Source geometry pass ended before frame {n}: "
                        + (error.strip() or "no ffmpeg diagnostic"),
                    )
                pixels: Any = np.frombuffer(raw, np.uint8)
                yield n, pixels.reshape(height, width, 3)
            tail = proc.stderr.read().decode(errors="replace")[-1500:]
            if proc.wait():
                raise MeasureError("decode_failed", tail)


def _source_frame_indices(
    rows: list[JSON],
    boxes: list[JSON],
    shapes: list[JSON],
    texts: list[JSON],
    text_samples: list[int],
) -> list[int]:
    """Plan the shared geometry/OCR selection without retaining native pixels."""
    times = np.array([r["t"] for r in rows])
    return sorted(
        set(range(len(rows)) if boxes else [])
        | {
            int(np.argmin(np.abs(times - key["t"])))
            for item in shapes + texts
            for key in item["value"]["keys"]
        }
        | set(text_samples)
    )


def source_geometry(
    path: Path,
    stream: JSON,
    rows: list[JSON],
    factor: float,
    boxes: list[JSON],
    shapes: list[JSON],
    keys: list[JSON],
    texts: list[JSON] | None = None,
    text_samples: list[int] | None = None,
    full_samples: dict[int, np.ndarray] | None = None,
    source_frames: Iterator[tuple[int, np.ndarray]] | None = None,
) -> None:
    """Stream source-resolution edges, glyph colours and motion-exposed plates."""
    if not boxes and not shapes and not texts and not text_samples:
        return
    times = np.array([r["t"] for r in rows])
    # Include the exposed reference plus late frames, when zoom reveals most plate.
    sampled = sorted(
        set(
            [0]
            + list(np.linspace(max(0, len(rows) * 3 // 4), len(rows) - 1, 5, dtype=int))
        )
    )
    shape_keys: dict[int, list[tuple[JSON, JSON]]] = {}
    for shape in shapes:
        for key in shape["value"]["keys"]:
            i = int(np.argmin(np.abs(times - key["t"])))
            shape_keys.setdefault(i, []).append((key, shape))
    text_keys: dict[int, list[JSON]] = {}
    for text in texts or []:
        for key in text["value"]["keys"]:
            i = int(np.argmin(np.abs(times - key["t"])))
            text_keys.setdefault(i, []).append(key)
    # Every source frame must support an overlay's fixed box and colour;
    # downscaled integer edges alone cannot certify a two-source-pixel bound.
    wanted = _source_frame_indices(rows, boxes, shapes, texts or [], text_samples or [])
    still_poses: dict[tuple[int, tuple[int, ...]], list[int]] = {}
    background_shapes: set[int] = set()
    full_frames: list[np.ndarray] = []
    full_keys: list[JSON] = []
    full_boxes = [dict(b, box=[round(v / factor) for v in b["box"]]) for b in boxes]
    panel_colours: list[list[np.ndarray]] = [[] for _ in boxes]
    panel_valid = [True for _ in boxes]
    by_frame = {rows[i]["frame"]: i for i in wanted}
    if source_frames is None:
        source_frames = decode_selected(
            path, stream, [rows[i]["frame"] for i in wanted]
        )
    for number, frame in source_frames:
        i = by_frame[number]
        if full_samples is not None and i in (text_samples or []):
            full_samples[i] = frame
        for key in text_keys.get(i, []):
            key["colour"] = _glyph_colour(
                frame, [round(v / factor) for v in key["box"]]
            )
        stage_regions: list[JSON] | None = None
        for key, shape in shape_keys.get(i, []):
            coarse = [round(v / factor) for v in key["box"]]
            if shape["method"].startswith("textured-stage"):
                if stage_regions is None:
                    stage_regions = _stage_regions(
                        frame,
                        statistics=any(
                            k is s["value"]["keys"][0]
                            for k, s in shape_keys.get(i, [])
                            if s["method"].startswith("textured-stage")
                        ),
                    )
                regions = [
                    v
                    for v in stage_regions
                    if (v.get("fill") == "textured")
                    == (shape["value"].get("fill") == "textured")
                ]
                if regions:
                    measured = min(
                        regions,
                        key=lambda v: sum(abs(a - b) for a, b in zip(v["box"], coarse)),
                    )
                    key["box"] = [v * factor for v in measured["box"]]
                    if key is shape["value"]["keys"][0]:
                        shape["value"].update(measured)
                        shape["value"]["box"] = [v * factor for v in measured["box"]]
            elif shape["method"].startswith("still-layout"):
                signature = (id(shape), tuple(coarse))
                if signature not in still_poses:
                    measured = _flat_geometry(frame, coarse, shape["value"]["colour"])
                    still_poses[signature] = measured["box"]
                    if key is shape["value"]["keys"][0]:
                        shape["value"].pop("stroke", None)
                        shape["value"].update(measured)
                        _scale_geometry(shape["value"], factor)
                        shape["value"]["box"] = [v * factor for v in measured["box"]]
                if _background_fill(
                    frame, still_poses[signature], shape["value"]["colour"]
                ):
                    background_shapes.add(id(shape))
                key["box"] = [v * factor for v in still_poses[signature]]
            else:
                key["box"] = [
                    v * factor
                    for v in refine_box(frame, coarse, shape["value"]["colour"])
                ]
                if key is shape["value"]["keys"][0]:
                    measured = _flat_geometry(frame, coarse, shape["value"]["colour"])
                    shape["value"]["geometry"] = measured["geometry"]
                    if "stroke" in measured:
                        shape["value"]["stroke"] = measured["stroke"]
                    _scale_geometry(shape["value"], factor)
        if boxes:
            if i == 0:
                for box in full_boxes:
                    box["box"] = refine_panel(
                        frame, box["box"], max(4, round(3 / factor))
                    )
            for j, box in enumerate(full_boxes):
                if panel_valid[j]:
                    colour = _panel_colour(frame, box["box"], 2)
                    if colour is None:
                        panel_valid[j] = False
                    else:
                        panel_colours[j].append(colour)
        if boxes and i in sampled:
            full_frames.append(frame)
            k = {
                name: float(
                    np.interp(
                        rows[i]["t"],
                        [k["t"] for k in keys],
                        [k[name] for k in keys],
                    )
                )
                for name in ("scale", "rotation", "tx", "ty")
            }
            k.update(t=rows[i]["t"], tx=k["tx"] / factor, ty=k["ty"] / factor)
            full_keys.append(k)
    if boxes:
        _refine_alpha(full_frames, full_keys, full_boxes)
        accepted_boxes = []
        for j, (box, full) in enumerate(zip(boxes, full_boxes)):
            if panel_valid[j] and np.max(np.ptp(panel_colours[j], axis=0)) <= 8:
                box.update(full)
                box["box"] = [v * factor for v in full["box"]]
                accepted_boxes.append(box)
        boxes[:] = accepted_boxes
    for shape in shapes:
        value = shape["value"]
        value["size_segments"] = _size_segments(value["keys"])
        sizes = np.array([key["box"][2:] for key in value["keys"]])
        if value.get("geometry", {}).get("type") == "polygon" and np.max(
            np.ptp(sizes, axis=0)
        ) > max(3 * factor, 0.02 * np.min(sizes)):
            outline = value.pop("geometry")
            # Keep the fitted points and their key box in the same coordinates.
            shape["evidence"]["metric"]["withheld_polygon"] = dict(
                points=outline["points"], key_box=list(value["keys"][0]["box"])
            )
            shape["limitations"].append(
                "A single-key absolute polygon cannot describe resizing boxes; "
                "geometry withheld."
            )
    shapes[:] = [shape for shape in shapes if id(shape) not in background_shapes]


def _fit(keys: list[JSON]) -> tuple[list[JSON], JSON]:
    t = np.array([k["t"] for k in keys], dtype=float)
    if len(t) < 2 or t[-1] == t[0]:
        return keys, dict(
            interpolation="linear", fit_residual_px=0.0, scale_residual=0.0
        )
    u = (t - t[0]) / (t[-1] - t[0])
    values = np.array([[k[n] for n in ("scale", "rotation", "tx", "ty")] for k in keys])
    best = None
    for name, x in [("linear", u), ("eased", u * u * (3 - 2 * u))]:
        weights = np.array([max(0.01, k.get("correlation", 1)) ** 8 for k in keys])
        slope = np.sum(weights[:, None] * x[:, None] * (values - values[0]), axis=0)
        slope /= max(float(np.sum(weights * x * x)), 1e-12)
        coeff = np.stack([values[0], slope])
        residual = values - np.column_stack([np.ones(len(t)), x]) @ coeff
        score = float(
            np.mean(residual[:, 2:] ** 2) + 10000 * np.mean(residual[:, :2] ** 2)
        )
        if best is None or score < best[0]:
            best = (score, name, residual, coeff)
    assert best is not None
    _, name, residual, coeff = best
    fitted = [
        dict(
            t=float(t[i]),
            **dict(
                zip(
                    ("scale", "rotation", "tx", "ty"),
                    (coeff[0] + coeff[1] * j).tolist(),
                )
            ),
        )
        for i, j in [(0, 0), (-1, 1)]
    ]
    return fitted, dict(
        interpolation=name,
        fit_residual_px=float(np.sqrt(np.mean(residual[:, 2:] ** 2))),
        scale_residual=float(np.sqrt(np.mean(residual[:, 0] ** 2))),
    )


def _similarity(
    reference: np.ndarray, target: np.ndarray, valid: np.ndarray, initial: np.ndarray
) -> tuple[float, np.ndarray]:
    """Maximize normalized correlation with four similarity parameters.

    Feature flow seeds large displacements; normalized photometric Gauss-Newton
    updates keep scale/rotation coupled throughout fitting (no affine projection).
    """
    matrix: np.ndarray = initial.astype(np.float64).copy()
    points = cv2.goodFeaturesToTrack(
        (reference * 255).astype(np.uint8), 400, 0.01, 7, mask=valid
    )
    if points is not None and len(points) >= 6:
        moved, status, _ = cv2.calcOpticalFlowPyrLK(
            (reference * 255).astype(np.uint8),
            (target * 255).astype(np.uint8),
            points,
            None,
        )
        good = status.ravel() == 1
        if good.sum() >= 6:
            estimate, inliers = cv2.estimateAffinePartial2D(
                points[good], moved[good], method=cv2.RANSAC, ransacReprojThreshold=1.5
            )
            if estimate is not None and inliers.sum() >= 6:
                matrix = estimate
    yy, xx = np.mgrid[: reference.shape[0], : reference.shape[1]].astype(np.float32)
    stride = max(1, math.ceil(math.sqrt(reference.size / 16000)))
    selected = (
        (valid > 0) & (xx.astype(int) % stride == 0) & (yy.astype(int) % stride == 0)
    )
    x, y = xx[selected], yy[selected]
    r = reference[selected].astype(float)
    gx = cv2.Sobel(target, cv2.CV_32F, 1, 0, ksize=3) / 8
    gy = cv2.Sobel(target, cv2.CV_32F, 0, 1, ksize=3) / 8
    corr = 0.0
    for _ in range(50):
        mx = (matrix[0, 0] * x + matrix[0, 1] * y + matrix[0, 2]).astype(np.float32)
        my = (matrix[1, 0] * x + matrix[1, 1] * y + matrix[1, 2]).astype(np.float32)
        inside = (
            (mx > 3)
            & (my > 3)
            & (mx < target.shape[1] - 4)
            & (my < target.shape[0] - 4)
        )
        inside &= (
            cv2.remap(valid, mx[:, None], my[:, None], cv2.INTER_NEAREST).ravel() > 0
        )
        if inside.sum() < 30 or np.std(r[inside]) < 0.001:
            raise cv2.error("Unobservable similarity")

        def sample(image: np.ndarray) -> np.ndarray:
            return (
                cv2.remap(image, mx[:, None], my[:, None], cv2.INTER_LINEAR)
                .ravel()[inside]
                .astype(float)
            )

        observed = sample(target)
        ref = r[inside]
        if observed.std() < 0.001:
            raise cv2.error("Unobservable similarity")
        gain = ref.std() / observed.std()
        residual = ref - ref.mean() - gain * (observed - observed.mean())
        dx, dy = sample(gx) * gain, sample(gy) * gain
        ix, iy = x[inside], y[inside]
        jac = np.column_stack(
            (dx * ix + dy * iy, -dx * iy + dy * ix, dx, dy, observed, np.ones(len(ref)))
        )
        weights = np.minimum(1.0, 0.04 / np.maximum(np.abs(residual), 1e-6))
        gram = np.einsum("ni,nj,n->ij", jac, jac, weights)
        rhs = np.einsum("ni,n,n->i", jac, residual, weights)
        try:
            delta = np.linalg.solve(gram, rhs)
        except np.linalg.LinAlgError as exc:
            raise cv2.error("Singular similarity fit") from exc
        matrix += np.array(
            [[delta[0], -delta[1], delta[2]], [delta[1], delta[0], delta[3]]]
        )
        corr = float(np.corrcoef(ref, observed)[0, 1])
        if np.linalg.norm(delta[:4]) < 0.0001:
            break
    return corr, matrix.astype(np.float32)


def camera(
    frames: list[np.ndarray], times: list[float], mask: np.ndarray
) -> tuple[list[JSON], JSON, list[str]]:
    """Fit a free-rotation ECC similarity relative to this shot's first frame."""
    reference = cv2.cvtColor(frames[0], cv2.COLOR_RGB2GRAY).astype(np.float32) / 255
    valid = cv2.erode(((1 - mask) * 255).astype(np.uint8), np.ones((9, 9), np.uint8))
    keys = [dict(t=times[0], scale=1.0, rotation=0.0, tx=0.0, ty=0.0, correlation=1.0)]
    texture = _camera_texture(frames) > 0
    supported = texture & (valid > 0)
    support = float(np.mean(supported))
    dense_support = float(np.mean(texture))
    # Identity is independently testable on a persistent textured majority.
    # Exclude changing foreground before assessing its residual; require 75% of
    # registration support to survive, so a small fixed graphic cannot certify
    # an otherwise moving view.
    delta = np.max(
        np.stack([np.max(np.abs(f.astype(float) - frames[0]), axis=2) for f in frames]),
        axis=0,
    )
    persistent = supported & (delta <= 2)
    static_support = float(np.mean(persistent))
    static = static_support >= 0.12 and static_support >= support * 0.75
    limits = []
    if dense_support < 0.12 or support < 0.01:
        failures = []
        if support < 0.01:
            failures.append(f"Textured support {support:.1%} < 1% required.")
        if dense_support < 0.12:
            failures.append(f"Dense texture {dense_support:.1%} < 12% required.")
        limits.append(" ".join(failures))
    if static:
        for frame, t in zip(frames[1:], times[1:]):
            gray = cv2.cvtColor(frame, cv2.COLOR_RGB2GRAY).astype(np.float32) / 255
            correlation = float(
                np.corrcoef(reference[persistent], gray[persistent])[0, 1]
            )
            keys.append(dict(keys[0], t=t, correlation=correlation))
    last: np.ndarray = np.eye(2, 3, dtype=np.float32)
    for f, t in zip(frames[1:] if not limits and not static else [], times[1:]):
        target = cv2.cvtColor(f, cv2.COLOR_RGB2GRAY).astype(np.float32) / 255
        try:
            corr, last = _similarity(reference, target, valid, last)
            aa, bb = float(last[0, 0]), float(last[1, 0])
            keys.append(
                dict(
                    t=t,
                    scale=math.hypot(aa, bb),
                    rotation=math.degrees(math.atan2(bb, aa)),
                    tx=float(last[0, 2]),
                    ty=float(last[1, 2]),
                    correlation=corr,
                )
            )
        except cv2.error:
            limits.append(
                f"ECC did not converge at {t:.6f}s; no transform estimated for this frame."
            )
    if len(keys) > 1 and (
        len(keys) < len(frames) * 0.8
        or np.median([k["correlation"] for k in keys[1:]]) < 0.8
    ):
        limits.append(
            "Camera not identifiable: registration support is inconsistent across the shot."
        )
        keys = keys[:1]
    fitted, metric = _fit(keys)
    small_rotation = all(abs(k["rotation"]) < 0.05 for k in keys)
    if small_rotation:
        for key in fitted:
            key["rotation"] = 0.0
    metric.update(
        keyframes=fitted,
        estimated_frames=len(keys),
        requested_frames=len(frames),
        rotation_dropped=small_rotation,
        rotation_threshold_degrees=0.05,
        identifiable=not limits,
        reason=" ".join(limits)
        if limits
        else (
            f"Static identity: persistent textured support {static_support:.1%} >= 12% required; "
            f"identity residual {float(np.max(delta[persistent])):.2f}/255 <= 2/255 "
            "on at least 75% of registration support."
            if static
            else f"Textured support {support:.1%} >= 1% required; consistent similarity registration."
        ),
        textured_support_fraction=support,
    )
    return keys, metric, limits


def _structure(a: np.ndarray, b: np.ndarray) -> tuple[float, float]:
    """Compare edge energy and locations, independent of brightness/polarity.

    Normalised Sobel magnitude handles global gains, tints and contrast
    reversal. Bidirectional edge support (one analysis pixel tolerance) keeps
    a single shared outline from hiding a replacement of the rest of the view.
    Empty/flat maps supply no positive evidence of matching structure.
    """
    # A shared letterbox is screen furniture, not structure of the view.
    flat_rows = (
        np.maximum(
            np.ptp(a.astype(float), axis=1).max(axis=1),
            np.ptp(b.astype(float), axis=1).max(axis=1),
        )
        < 2
    )
    active = np.flatnonzero(~flat_rows)
    if len(active):
        a, b = a[active[0] : active[-1] + 1], b[active[0] : active[-1] + 1]
    maps = []
    masks = []
    for frame in (a, b):
        gray = cv2.cvtColor(frame, cv2.COLOR_RGB2GRAY).astype(np.float32)
        dx = cv2.Sobel(gray, cv2.CV_32F, 1, 0)
        dy = cv2.Sobel(gray, cv2.CV_32F, 0, 1)
        # OpenCV magnitude's sqrt approximation can depend on destination
        # buffer alignment, changing the edge maps for identical pixels.
        # Elementwise arithmetic and sqrt give each pixel the same operations.
        magnitude = np.sqrt(dx * dx + dy * dy)
        maps.append(magnitude)
        masks.append(
            (magnitude > max(5, np.percentile(magnitude, 99.5) * 0.12)).astype(np.uint8)
        )
    norm = float(np.linalg.norm(maps[0]) * np.linalg.norm(maps[1]))
    cosine = float(np.sum(maps[0] * maps[1]) / max(norm, 0.001))
    support = min(
        float(np.sum(first * cv2.dilate(last, np.ones((3, 3), np.uint8))))
        / max(int(first.sum()), 1)
        for first, last in (masks, masks[::-1])
    )
    return cosine, support


def _same_structure(a: np.ndarray, b: np.ndarray) -> bool:
    cosine, support = _structure(a, b)
    return cosine >= 0.82 and support >= 0.75


def negative_frames(
    frames: list[np.ndarray], candidates: set[int] | None = None
) -> dict[int, tuple[int, float]]:
    """Test only large-difference gate candidates for isolated polarity reversal.

    Twelve RGB levels tolerate codec error without matching unrelated views.
    A normal neighbour match disqualifies the ordinary end of an inverse pair.
    The measure pipeline supplies candidates from its existing cut gate.
    """
    plain: dict[tuple[int, int], float] = {}

    def difference(i: int, j: int) -> float:
        pair = (min(i, j), max(i, j))
        if pair not in plain:
            plain[pair] = float(cv2.absdiff(frames[i], frames[j]).mean())
        return plain[pair]

    if candidates is None:
        candidates = set()
        for i in range(1, len(frames)):
            if difference(i - 1, i) >= 8:
                candidates.update((i - 1, i))
    result = {}
    for i in sorted(candidates):
        neighbours = [j for j in (i - 1, i + 1) if 0 <= j < len(frames)]
        if not neighbours or min(difference(i, j) for j in neighbours) <= 12:
            continue
        matches = [
            (float(cv2.absdiff(255 - frames[i], frames[j]).mean()), j)
            for j in neighbours
        ]
        mae, j = min(matches)
        if mae <= 12:
            result[i] = (j, mae)
    return {i: match for i, match in result.items() if match[0] not in result}


def lighting_changes(
    frames: list[np.ndarray],
    rows: list[JSON],
    inversions: dict[int, tuple[int, float]] | None = None,
) -> list[JSON]:
    """Report >=8/255 RGB impulses over >=70% of pixels with unchanged edges."""
    if inversions is None:
        inversions = negative_frames(frames)
    changes = []
    for i in range(1, len(frames)):
        if i in inversions or i - 1 in inversions:
            continue
        delta = np.abs(frames[i].astype(float) - frames[i - 1])
        difference = float(np.mean(delta))
        if (
            difference >= 8
            and np.mean(delta.max(axis=2) > 8) >= 0.7
            and _same_structure(frames[i - 1], frames[i])
        ):
            cosine, support = _structure(frames[i - 1], frames[i])
            changes.append(
                dict(
                    t=rows[i]["t"],
                    type="lighting change",
                    difference=difference,
                    structure_cosine=cosine,
                    edge_support=support,
                )
            )
    return changes


def _merge_short_shots(frames: list[np.ndarray], breaks: dict[int, JSON]) -> None:
    """Shots <3 frames require dense texture and a distinct view on both sides.

    Explicit separate-view evidence is texture support >0.35 and normalised
    edge cosine <0.5 against both neighbours. Otherwise absorb the short view
    into one flash transition, keeping the boundary into the following view.
    At interval edges the available neighbour supplies the comparison.
    """
    for a, b in zip([0] + sorted(breaks), sorted(breaks) + [len(frames)]):
        if b - a >= 3:
            continue
        neighbours = ([a - 1] if a else []) + ([b] if b < len(frames) else [])
        evidence: list[JSON] = [
            dict(
                frame=i,
                texture_support=float(_texture(frames[i]).mean()),
                neighbour_structure_cosines=[
                    _structure(frames[i], frames[j])[0] for j in neighbours
                ],
            )
            for i in range(a, b)
        ]
        if neighbours and all(
            item["texture_support"] > 0.35
            and max(item["neighbour_structure_cosines"]) < 0.5
            for item in evidence
        ):
            # For a leading short view, the outgoing boundary carries its proof.
            breaks[a if a in breaks else b]["short_view_evidence"] = evidence
            continue
        if a in breaks:
            del breaks[a]
        if b in breaks:
            breaks[b].update(
                transition="flash", transition_start_frame=a, transition_end_frame=b
            )


def _raw_cut_breaks(
    frames: list[np.ndarray], rows: list[JSON], candidates: set[int] | None = None
) -> dict[int, JSON]:
    """Veto matching edges; require scene score or an impulse and view break.

    Flash/short-view frame indices in the metrics use interval-relative indices.
    """
    differences = np.array(
        [0.0]
        + [
            float(np.mean(np.abs(b.astype(float) - a)))
            for a, b in zip(frames, frames[1:])
        ]
    )
    result = {}
    for i in range(1, len(frames)):
        neighbours = np.concatenate(
            (differences[max(1, i - 6) : i], differences[i + 1 : i + 7])
        )
        typical = float(np.median(neighbours)) if len(neighbours) else 0.0
        jump = differences[i] / max(typical, 0.25)
        if rows[i]["score"] < 0.3 and (jump < 4 or differences[i] < 4):
            continue
        if candidates is not None:
            candidates.update((i - 1, i))
        cosine, support = _structure(frames[i - 1], frames[i])
        if cosine >= 0.82 and support >= 0.75:
            continue
        if _shared_background(frames[i - 1], frames[i]):
            continue
        prev = cv2.cvtColor(frames[i - 1], cv2.COLOR_RGB2GRAY).astype(np.float32) / 255
        curr = cv2.cvtColor(frames[i], cv2.COLOR_RGB2GRAY).astype(np.float32) / 255
        distance = 0.0
        correlation: float | None = None
        try:
            correlation, matrix = _similarity(
                prev,
                curr,
                np.full(prev.shape, 255, np.uint8),
                np.eye(2, 3, dtype=np.float32),
            )
            h, w = prev.shape
            pts = np.array([[0, w, w, 0], [0, 0, h, h], [1, 1, 1, 1]])
            distance = float(np.median(np.linalg.norm(matrix @ pts - pts[:2], axis=0)))
        except cv2.error:
            pass
        if rows[i]["score"] >= 0.3 or (
            jump >= 4
            and (
                distance > 4
                or (correlation is not None and correlation < 0.75)
                or (cosine < 0.5 and support < 0.5)
            )
        ):
            result[i] = dict(
                scene_score=rows[i]["score"],
                difference=float(differences[i]),
                difference_jump=jump,
                transform_jump_px=distance,
                correlation=correlation,
                structure_cosine=cosine,
                edge_support=support,
            )
    _merge_short_shots(frames, result)
    # A one/two-frame illumination pulse can cover the outgoing view before
    # its structure is replaced. The transition starts at that pulse, not one
    # frame later on the first unobscured incoming view.
    for i in sorted(result):
        if result[i].get("transition") == "flash":
            continue
        first = i
        for j in range(i - 1, max(0, i - 3), -1):
            if (
                j in result
                or differences[j] < 8
                or np.mean(
                    np.max(np.abs(frames[j].astype(float) - frames[j - 1]), axis=2) > 8
                )
                < 0.7
                or not _same_structure(frames[j - 1], frames[j])
            ):
                break
            first = j
        if first != i:
            value = result.pop(i)
            value.update(
                transition="flash", transition_start_frame=first, transition_end_frame=i
            )
            result[first] = value
    return result


def _negative_cuts(
    frames: list[np.ndarray],
    rows: list[JSON],
    breaks: dict[int, JSON],
    inversions: dict[int, tuple[int, float]],
) -> dict[int, JSON]:
    """Resolve a negative pulse at its content boundary after flash heuristics."""
    result = dict(breaks)
    for i in sorted(inversions):
        # Suppress only edges certified to show the same content in reverse.
        for edge in (i, i + 1):
            neighbour = i - 1 if edge == i else i + 1
            if (
                0 <= neighbour < len(frames)
                and neighbour not in inversions
                and float(cv2.absdiff(255 - frames[i], frames[neighbour]).mean()) <= 12
            ):
                result.pop(edge, None)
        if i - 1 not in inversions:
            continue
        left, right = inversions[i - 1][0], inversions[i][0]
        if float(cv2.absdiff(frames[left], frames[right]).mean()) <= 12:
            result.pop(i, None)
            continue
        # Each member matches the normal content on its own side of the cut.
        if left < i - 1 and right > i:
            cosine, support = _structure(frames[left], frames[right])
            result[i] = dict(
                scene_score=rows[i]["score"],
                difference=float(cv2.absdiff(frames[i - 1], frames[i]).mean()),
                structure_cosine=cosine,
                edge_support=support,
                transition="negative flash",
                transition_start_frame=i - 1,
                transition_end_frame=i + 1,
            )
    return result


def cut_breaks(
    frames: list[np.ndarray],
    rows: list[JSON],
    inversions: dict[int, tuple[int, float]] | None = None,
    legacy: dict[int, JSON] | None = None,
) -> dict[int, JSON]:
    """Detect ordinary cuts and resolve negative flashes at the content change."""
    return _negative_cuts(
        frames,
        rows,
        _raw_cut_breaks(frames, rows) if legacy is None else legacy,
        negative_frames(frames) if inversions is None else inversions,
    )


def gradual_spans(
    frames: list[np.ndarray], rows: list[JSON], breaks: dict[int, JSON]
) -> list[tuple[int, int]]:
    """Find sustained replacement before partitioning shots; retain real impulses.

    Scene-score runs catch irregular wipes; absolute-difference runs also catch
    constant-speed wipes and dissolves whose scene-score derivative cancels.
    A persistent shared background identifies foreground animation instead.
    """
    differences = np.array(
        [0.0]
        + [
            float(np.mean(np.abs(b.astype(float) - a)))
            for a, b in zip(frames, frames[1:])
        ]
    )
    candidates: list[tuple[int, int]] = []
    for active in (
        np.array([r["score"] > 0.005 for r in rows]),
        differences > 0.8,
    ):
        begin = None
        for i in range(1, len(rows) + 1):
            if i < len(rows) and active[i]:
                if begin is None:
                    begin = i
                continue
            if begin is not None:
                end = i - 1
                if (
                    end - begin >= 3
                    and rows[end]["t"] - rows[begin]["t"] <= 1.5
                    and differences[begin:i].sum() > 8
                    and differences[begin:i].max() < differences[begin:i].sum() * 0.6
                    and np.mean(
                        np.max(
                            np.abs(frames[begin - 1].astype(float) - frames[end]),
                            axis=2,
                        )
                        > 16
                    )
                    > 0.75
                    and not _shared_background(frames[begin - 1], frames[end])
                    and not _same_structure(frames[begin - 1], frames[end])
                    and not any(
                        first <= end and begin <= last for first, last in candidates
                    )
                ):
                    # An abrupt replacement of almost the whole frame is still
                    # a hard cut even when surrounded by animated content.
                    abrupt = any(
                        np.mean(
                            np.max(
                                np.abs(frames[k].astype(float) - frames[k - 1]), axis=2
                            )
                            < 8
                        )
                        < 0.15
                        for k in breaks
                        if begin <= k <= end
                    )
                    if not abrupt:
                        candidates.append((begin, end))
                begin = None
    merged: list[tuple[int, int]] = []
    for begin, end in sorted(candidates):
        if merged and begin <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((begin, end))
    return merged


def _refine_alpha(
    frames: list[np.ndarray], keys: list[JSON], boxes: list[JSON]
) -> None:
    # Recover plate samples that become exposed outside a panel at another time.
    h, w = frames[0].shape[:2]
    by_time = {k["t"]: k for k in keys}
    if len(by_time) != len(frames):
        return
    matrices = []
    for k in keys:
        a = math.radians(k["rotation"])
        s = k["scale"]
        matrices.append(
            np.array(
                [
                    [s * math.cos(a), -s * math.sin(a), k["tx"]],
                    [s * math.sin(a), s * math.cos(a), k["ty"]],
                    [0, 0, 1],
                ],
                np.float32,
            )
        )
    for box in boxes:
        x, y, bw, bh = box["box"]
        observed = []
        plates = []
        yy, xx = np.mgrid[y : y + bh, x : x + bw]
        points = np.stack([xx.ravel(), yy.ravel(), np.ones(xx.size)])
        for i in range(0, len(frames), max(1, len(frames) // 8)):
            for j in (0, len(frames) - 1):
                if i == j:
                    continue
                mapped = matrices[j] @ np.linalg.inv(matrices[i]) @ points
                mx, my = mapped[0].astype(np.float32), mapped[1].astype(np.float32)
                valid = (
                    (mx >= 1)
                    & (my >= 1)
                    & (mx < w - 2)
                    & (my < h - 2)
                    & ((mx < x - 1) | (mx > x + bw) | (my < y - 1) | (my > y + bh))
                )
                # Exclude all other detected overlay boxes too.
                for other in boxes:
                    ox, oy, ow, oh = other["box"]
                    valid &= ~(
                        (mx >= ox - 1)
                        & (mx <= ox + ow)
                        & (my >= oy - 1)
                        & (my <= oy + oh)
                    )
                if valid.sum() < 10:
                    continue
                plate = cv2.remap(
                    frames[j].astype(np.float32),
                    mx.reshape(xx.shape),
                    my.reshape(yy.shape),
                    cv2.INTER_LINEAR,
                ).reshape(-1, 3)
                observed.append(
                    frames[i][yy.ravel()[valid], xx.ravel()[valid]].astype(float)
                )
                plates.append(plate[valid])
        if not observed:
            continue
        obs = np.concatenate(observed)
        plate = np.concatenate(plates)
        weights: Any = np.ones(len(plate))
        beta = 0.5
        intercept = np.zeros(3)
        for _ in range(12):
            mean_plate = np.average(plate, axis=0, weights=weights)
            mean_obs = np.average(obs, axis=0, weights=weights)
            centered = plate - mean_plate
            beta = float(
                np.sum(weights[:, None] * centered * (obs - mean_obs))
                / max(np.sum(weights[:, None] * centered**2), 1)
            )
            intercept = mean_obs - beta * mean_plate
            errors = np.max(np.abs(obs - (beta * plate + intercept)), axis=1)
            weights = np.minimum(1, 2 / np.maximum(errors, 1e-6)) ** 2
        if 0 <= beta <= 1 and np.std(plate) > 1:
            alpha = 1 - beta
            box.update(
                alpha=alpha,
                plate_samples=len(obs),
                colour=np.clip(intercept / max(alpha, 0.001), 0, 255).tolist(),
                residual=float(
                    np.sqrt(np.mean((obs - (beta * plate + intercept)) ** 2))
                ),
                alpha_method="robust least squares against motion-exposed plate",
                plate_inliers=int(np.sum(weights > 0.25)),
                limitations=[
                    "Plate regression uses only pixels exposed outside every overlay in another frame; interpolation and registration affect alpha."
                ],
            )


def _overlap(a: list[int], b: list[int]) -> float:
    x = max(0, min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0]))
    y = max(0, min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1]))
    return x * y / max(1, min(a[2] * a[3], b[2] * b[3]))


def _glyph_colour(frame: np.ndarray, box: list[int]) -> list[float]:
    """Two RGB clusters; the cluster matching the padded box border is surround."""
    x, y, w, h = box
    tile = frame[max(0, y - 2) : y + h + 2, max(0, x - 2) : x + w + 2]
    if not tile.size:
        return [0.0, 0.0, 0.0]
    pixels: np.ndarray = tile.reshape(-1, 3).astype(float)
    brightness = pixels.mean(axis=1)
    centres = pixels[[int(brightness.argmin()), int(brightness.argmax())]].copy()
    for _ in range(12):
        # Compare squared distances algebraically. Integer/half-integer RGB
        # centres make this exact, including argmin's preference for cluster 0
        # on ties, without allocating an N x 2 x 3 distance tensor.
        delta = centres[1] - centres[0]
        boundary = np.sum(centres[1] ** 2 - centres[0] ** 2)
        labels = (
            2
            * (
                pixels[:, 0] * delta[0]
                + pixels[:, 1] * delta[1]
                + pixels[:, 2] * delta[2]
            )
            > boundary
        ).astype(np.intp)
        updated = np.array(
            [
                np.median(pixels[labels == i], axis=0)
                if np.any(labels == i)
                else centres[i]
                for i in range(2)
            ]
        )
        if np.allclose(centres, updated):
            break
        centres = updated
    border = np.concatenate((tile[0], tile[-1], tile[:, 0], tile[:, -1])).astype(float)
    surround = int(
        np.argmin(np.median(np.sum((border[:, None] - centres) ** 2, axis=2), axis=0))
    )
    return centres[1 - surround].tolist()


def _ocr_word(text: str, confidence: float) -> bool:
    """Accept confidence >=75 and >=2 alphanumerics (>=half the token).

    Single-letter words A/I and numeric tokens (including counters and %) are
    exceptions to the two-character floor. A separate percent token may follow
    a number. This is a lexical filter, not an English dictionary: confident
    short words and names remain eligible.
    """
    alphanumeric = sum(c.isalnum() for c in text)
    return confidence >= 75 and (
        bool(re.fullmatch(r"[-+]?\d+(?:[.,]\d+)?%?", text))
        or text in ("A", "a", "I", "i", "%")
        or (alphanumeric >= 2 and alphanumeric / max(len(text), 1) >= 0.5)
    )


def ocr_tracks(
    frames: list[np.ndarray],
    times: list[float],
    boxes: list[list[int]],
    scratch: Path,
    readings: dict[tuple, str] | None = None,
) -> tuple[list[JSON], JSON]:
    """Run system tesseract at 2 fps and group overlapping text into tracks."""
    if not shutil.which("tesseract"):
        return [], dict(status="skipped", reason="tesseract system binary is absent")
    tracks: list[JSON] = []
    dropped = 0
    last = -math.inf
    for frame, t in zip(frames, times):
        if t - last < 0.5 - 1e-6:
            continue
        last = t
        for x, y, w, h in boxes or [[0, 0, frame.shape[1], frame.shape[0]]]:
            # Crops are temporary analysis inputs, never exported as assets.
            crop = frame[y : y + h, x : x + w]
            image = scratch / "ocr-input.png"
            Image.fromarray(crop).save(image)
            image.chmod(0o600)
            try:
                raw = _run(
                    ["tesseract", str(image), "-", "--psm", "11", "tsv"]
                ).decode()
            except MeasureError as exc:
                return tracks, dict(status="failed", reason=str(exc))
            finally:
                image.unlink(missing_ok=True)
            if readings is not None:
                readings[(t, x, y, w, h)] = raw
            lines: dict[tuple, list[JSON]] = {}
            for row in csv.DictReader(
                io.StringIO(raw), delimiter="\t", quoting=csv.QUOTE_NONE
            ):
                if row.get("level") != "5":
                    continue
                word = row.get("text") or ""
                # TSV has no quoting. Extra fields and control bytes are protocol
                # errors, counted as dropped words before stripping whitespace.
                if None in row or any(ord(c) < 32 or 127 <= ord(c) < 160 for c in word):
                    dropped += 1
                    continue
                if not word.strip():
                    continue
                try:
                    if not _ocr_word(row["text"].strip(), float(row["conf"])):
                        dropped += 1
                        continue
                    item = dict(
                        text=row["text"],
                        box=[
                            x + int(row["left"]),
                            y + int(row["top"]),
                            int(row["width"]),
                            int(row["height"]),
                        ],
                    )
                    lines.setdefault(
                        (row["block_num"], row["par_num"], row["line_num"]), []
                    ).append(item)
                except (KeyError, ValueError) as exc:
                    raise MeasureError(
                        "ocr_protocol", f"Invalid tesseract TSV: {exc}"
                    ) from exc
            for words in lines.values():
                bx = min(v["box"][0] for v in words)
                by = min(v["box"][1] for v in words)
                bw = max(v["box"][0] + v["box"][2] for v in words) - bx
                bh = max(v["box"][1] + v["box"][3] for v in words) - by
                box = [bx, by, bw, bh]
                text = " ".join(v["text"] for v in words)
                number = re.fullmatch(r"\s*([-+]?\d+(?:[.,]\d+)?)\s*%?\s*", text)
                colour = _glyph_colour(frame, box)
                key = dict(t=t, text=text, box=box, size_px=bh, colour=colour)
                if number:
                    key["number"] = float(number[1].replace(",", "."))
                track = next(
                    (v for v in tracks if _overlap(v["value"]["box"], box) > 0.35), None
                )
                if track is None:
                    track = _finding(
                        "text",
                        t,
                        t,
                        dict(box=box, type="text", keys=[]),
                        "tesseract TSV; overlap tracks",
                        [],
                        {},
                        0.75,
                        [
                            "OCR sampled at 2 fps; font identity and exact glyph size are not recovered.",
                            "Colour uses two RGB clusters and excludes the padded box border's surround cluster; multicolour glyphs or textured surrounds can be ambiguous.",
                        ],
                    )
                    tracks.append(track)
                track["t1"] = t
                track["evidence"]["frames"].append(t)
                track["value"]["keys"].append(key)
    filter_limit = f"Dropped {dropped} OCR tokens in this shot: protocol errors (control characters / extra TSV fields), confidence <75 or fewer than two alphanumerics / less than half alphanumeric; numeric tokens, A/I and percent signs are retained subject to confidence. Confident nonwords can survive this lexical rule."
    for track in tracks:
        track["limitations"].append(filter_limit)
        if all("number" in k for k in track["value"]["keys"]):
            track["value"]["type"] = "counter"
        track["evidence"]["metric"]["samples"] = len(track["value"]["keys"])
    return tracks, dict(
        status="ok",
        samples_per_second=2,
        dropped_tokens=dropped,
        limitations=[filter_limit],
    )


def _glyph_line(frame: np.ndarray, box: list[int], text: str | None = None) -> bool:
    """Reject empty and multi-row icon envelopes independently of OCR confidence.

    Ink must include connected components >=55% of the claimed line height.
    This cannot distinguish a single icon designed to look exactly like a letter.
    """
    x, y, w, h = box
    crop = frame[max(0, y) : y + h, max(0, x) : x + w]
    if not crop.size:
        return False
    # Repeated filled tiles are a layout behind icons, not glyph ink. A
    # tightly cropped text line's connected surround reaches all four sides;
    # individual tiles have their own interior boundaries and broad flat faces.
    kernel: np.ndarray = np.ones((3, 3), np.uint8)
    flat = (
        np.max(
            cv2.dilate(crop, kernel).astype(int) - cv2.erode(crop, kernel).astype(int),
            axis=2,
        )
        <= 12
    )
    padded = frame[max(0, y - 2) : y + h + 2, max(0, x - 2) : x + w + 2]
    border = np.concatenate((padded[0], padded[-1], padded[:, 0], padded[:, -1]))
    surround = np.median(border, axis=0)
    tiled_area = 0
    for (tx, ty, tw, th), region in _component_pixels(
        flat, max(4, round(w * h * 0.02))
    ):
        if tw < 0.6 * h or th < 0.65 * h or len(region) / (tw * th) <= 0.80:
            continue
        face_colour = np.median(crop.reshape(-1, 3)[region], axis=0)
        if np.max(np.abs(face_colour - surround)) <= 20 or (
            tx == 0 and ty == 0 and tw == crop.shape[1] and th == crop.shape[0]
        ):
            continue
        patch = crop[ty : ty + th, tx : tx + tw]
        different = (
            np.max(np.abs(patch.astype(float) - face_colour), axis=2) > 20
        ).astype(np.uint8)
        interior = np.pad(different, 1, constant_values=1)
        cv2.floodFill(interior, None, (0, 0), 0, flags=8)
        # Empty word spaces on a gradient also form flat rectangles. Icon
        # tiles additionally contain enclosed contrasting strokes.
        if np.count_nonzero(interior) > max(2, tw * th * 0.01):
            tiled_area += tw * th
    if tiled_area > w * h * 0.45:
        return False
    gray = cv2.cvtColor(crop, cv2.COLOR_RGB2GRAY)
    if int(gray.max()) - int(gray.min()) < 12:
        return False
    _, binary = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    if np.mean(binary > 0) > 0.5:
        binary = 255 - binary
    _, labels, stats, _ = cv2.connectedComponentsWithStats(binary)
    glyphs = [v for v in stats[1:] if v[4] >= 2 and v[3] >= 0.55 * h and v[2] <= 2 * h]
    if glyphs:
        if (
            text is not None
            and sum(c.isalnum() for c in text) >= 2
            and w < 1.15 * h
            and len(glyphs) < 2
        ):
            _, hierarchy = cv2.findContours(
                binary, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE
            )
            return bool(hierarchy is not None and np.any(hierarchy[0, :, 3] >= 0))
        return True
    # Offset shadows and heavy type can join a whole word. Multiple enclosed
    # counters support lettering even when no narrow component survives.
    for label, (gx, gy, gw, gh, area) in enumerate(stats[1:], 1):
        if area < 2 or gh < 0.55 * h or gw <= 2 * h:
            continue
        component = (labels[gy : gy + gh, gx : gx + gw] == label).astype(np.uint8)
        _, hierarchy = cv2.findContours(
            component, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE
        )
        if hierarchy is not None and np.count_nonzero(hierarchy[0, :, 3] >= 0) >= 2:
            return True
    return False


def _line_has_endpoints(frame: np.ndarray, box: list[int]) -> bool:
    """An unbounded straight panel strip cannot support a text identity.

    Use native surroundings after discovery/confirmation, so rejecting a panel
    does not reshuffle bounded OCR pages or change other lines' readings.
    """
    x, y, w, h = box
    crop = frame[max(0, y) : y + h, max(0, x) : x + w]
    if not crop.size:
        return False
    gray = cv2.cvtColor(crop, cv2.COLOR_RGB2GRAY)
    cutoff, binary = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    reverse = np.mean(binary > 0) > 0.5
    if reverse:
        binary = 255 - binary
    # A panel boundary has no glyph endpoints: its foreground continues above
    # and below the OCR envelope. Inspect the same threshold outside that
    # envelope before treating its connected strip as a letter.
    pad = max(3, round(h * 0.25))
    top, bottom = max(0, y - pad), min(frame.shape[0], y + h + pad)
    outer = cv2.cvtColor(frame[top:bottom, max(0, x) : x + w], cv2.COLOR_RGB2GRAY)
    extended = ((outer <= cutoff) if reverse else (outer > cutoff)).astype(np.uint8)
    _, outside_labels, outside_stats, _ = cv2.connectedComponentsWithStats(extended)
    removed = False
    for label, (_, by, _, bh, _) in enumerate(outside_stats[1:], 1):
        if by < y - top - h * 0.15 and by + bh > y + h - top + h * 0.15:
            core = outside_labels[y - top : y + h - top] == label
            # Only a straight, effectively constant cross-section certifies a
            # panel edge. A glyph touching other ink can also leave the crop;
            # its changing contour is not evidence for rejecting the reading.
            if float(np.mean(core != np.median(core, axis=0))) <= 0.02:
                binary[core] = 0
                removed = True
    # Preserve bounded ink even when it shares an envelope with a panel edge.
    if not removed:
        return True
    _, _, remaining, _ = cv2.connectedComponentsWithStats(binary)
    return any(area >= 2 and bh >= 0.55 * h for _, _, _, bh, area in remaining[1:])


def _reading_size(text: str) -> int:
    """Whitespace inserted by OCR does not add recovered glyphs."""
    return len("".join(text.split()))


def _line_consensus(
    tracks: list[JSON], frames: list[np.ndarray], times: list[float]
) -> None:
    """Use the longest observed reading only where its full pixel envelope agrees."""
    lookup = {t: frame for t, frame in zip(times, frames)}
    for track in tracks:
        keys = track["value"]["keys"]
        for key in keys:
            if "number" in key:
                continue
            for best in sorted(
                keys,
                key=lambda k: (_reading_size(k["text"]), k["confidence"]),
                reverse=True,
            ):
                if _reading_size(best["text"]) < _reading_size(key["text"]):
                    continue
                x = min(key["box"][0], best["box"][0])
                y = min(key["box"][1], best["box"][1])
                right = max(k["box"][0] + k["box"][2] for k in (key, best))
                bottom = max(k["box"][1] + k["box"][3] for k in (key, best))
                a = lookup[key["t"]][y:bottom, x:right]
                b = lookup[best["t"]][y:bottom, x:right]
                difference = cv2.absdiff(a, b) if a.size else None
                if (
                    difference is not None
                    and np.mean(difference) <= 1.5
                    and np.mean(np.max(difference, axis=2) > 8) < 0.01
                ):
                    key.update(
                        text=best["text"],
                        box=best["box"].copy(),
                        size_px=best["size_px"],
                    )
                    break
        x = min(k["box"][0] for k in keys)
        y = min(k["box"][1] for k in keys)
        track["value"]["box"] = [
            x,
            y,
            max(k["box"][0] + k["box"][2] for k in keys) - x,
            max(k["box"][1] + k["box"][3] for k in keys) - y,
        ]


def _spaced_glyph_words(words: list[JSON]) -> list[JSON]:
    """Recover tracked-letter words before applying the single-token filter."""
    result = []
    cursor = 0
    while cursor < len(words):
        end = cursor
        while (
            end < len(words)
            and len(words[end]["text"].strip()) == 1
            and words[end]["text"].isalpha()
        ):
            end += 1
        run = words[cursor:end]
        if len(run) < 3 or all(word["text"] in ("A", "a", "I", "i") for word in run):
            result.append(words[cursor])
            cursor += 1
            continue
        gaps = [b["box"][0] - a["box"][0] - a["box"][2] for a, b in zip(run, run[1:])]
        height = float(np.median([word["box"][3] for word in run]))
        gap_limit = min(
            1.5 * height, max(3.0, 1.5 * float(np.median(gaps)), 0.3 * height)
        )
        chunks: list[list[JSON]] = [[]]
        for j, word in enumerate(run):
            if j and gaps[j - 1] > gap_limit:
                chunks.append([])
            chunks[-1].append(word)
        for chunk in chunks:
            if len(chunk) < 2:
                result.extend(chunk)
                continue
            left = min(v["box"][0] for v in chunk)
            top = min(v["box"][1] for v in chunk)
            result.append(
                dict(
                    text="".join(v["text"] for v in chunk),
                    confidence=float(np.mean([v["confidence"] for v in chunk])),
                    box=[
                        left,
                        top,
                        max(v["box"][0] + v["box"][2] for v in chunk) - left,
                        max(v["box"][1] + v["box"][3] for v in chunk) - top,
                    ],
                )
            )
        cursor = end
    return result


def _line_present_between(
    frames: list[np.ndarray], times: list[float], first: JSON, second: JSON
) -> bool:
    """A known line cannot bridge a sample with neither foreground colour."""
    a, b = first["box"], second["box"]
    left, top = min(a[0], b[0]), min(a[1], b[1])
    right, bottom = max(a[0] + a[2], b[0] + b[2]), max(a[1] + a[3], b[1] + b[3])
    for frame, t in zip(frames, times):
        if not first["t"] < t < second["t"]:
            continue
        crop = frame[top:bottom, left:right]
        if not crop.size or np.max(np.ptp(crop.reshape(-1, 3), axis=0)) <= 12:
            return False
        present = False
        for colour in (first["colour"], second["colour"]):
            rgb = np.array(colour)
            mask = cv2.inRange(
                crop,
                np.clip(rgb - 32, 0, 255).astype(np.uint8),
                np.clip(rgb + 32, 0, 255).astype(np.uint8),
            )
            if np.count_nonzero(mask) >= 2:
                present = True
                break
        if not present:
            return False
    return True


def _line_ocr_tracks(
    frames: list[np.ndarray],
    times: list[float],
    boxes: list[list[int]],
    scratch: Path,
    psm: int = 11,
    whole_frame: bool = True,
    readings: dict[tuple, str] | None = None,
) -> tuple[list[JSON], JSON]:
    """Read full-frame lines at 2 fps, retaining confidence and pixel consensus.

    Overlay boxes cannot restrict OCR: credits and detached captions often lie
    outside them. Callers supply source pixels rather than 480px analysis frames.
    """
    if not shutil.which("tesseract"):
        return [], dict(status="skipped", reason="tesseract system binary is absent")
    deferred: list[JSON] = []
    tracks: list[JSON] = []
    dropped = 0
    last = -math.inf
    for frame, t in zip(frames, times):
        if t - last < 0.5 - 1e-6:
            continue
        last = t
        for x, y, w, h in (
            boxes
            if boxes and not whole_frame
            else [[0, 0, frame.shape[1], frame.shape[0]]]
        ):
            # Crops are temporary analysis inputs, never exported as assets.
            crop = frame[y : y + h, x : x + w]
            image = scratch / "ocr-input.png"
            try:
                raw = (readings or {}).get((t, x, y, w, h))
                if raw is None:
                    Image.fromarray(crop).save(image, compress_level=1)
                    image.chmod(0o600)
                    raw = _run(
                        ["tesseract", str(image), "-", "--psm", str(psm), "tsv"],
                        env={**os.environ, "OMP_THREAD_LIMIT": "1"},
                    ).decode()
            except MeasureError as exc:
                return tracks, dict(status="failed", reason=str(exc))
            finally:
                image.unlink(missing_ok=True)
            lines: dict[tuple, list[JSON]] = {}
            for row in csv.DictReader(
                io.StringIO(raw), delimiter="\t", quoting=csv.QUOTE_NONE
            ):
                if row.get("level") != "5":
                    continue
                word = row.get("text") or ""
                # TSV has no quoting. Extra fields and control bytes are protocol
                # errors, counted as dropped words before stripping whitespace.
                if None in row or any(ord(c) < 32 or 127 <= ord(c) < 160 for c in word):
                    dropped += 1
                    continue
                if not word.strip():
                    continue
                try:
                    if (
                        not _ocr_word(row["text"].strip(), max(75, float(row["conf"])))
                        and row["text"].strip() not in ("/", "·", "-")
                        and not (len(word.strip()) == 1 and word.strip().isalpha())
                    ) or float(row["conf"]) < 45:
                        dropped += 1
                        continue
                    item: JSON = dict(
                        text=row["text"],
                        confidence=float(row["conf"]) / 100,
                        box=[
                            x + int(row["left"]),
                            y + int(row["top"]),
                            int(row["width"]),
                            int(row["height"]),
                        ],
                    )
                    if word.strip() not in ("/", "·", "-") and not _glyph_line(
                        frame, item["box"]
                    ):
                        dropped += 1
                        continue
                    lines.setdefault(
                        (row["block_num"], row["par_num"], row["line_num"]), []
                    ).append(item)
                except (KeyError, ValueError) as exc:
                    raise MeasureError(
                        "ocr_protocol", f"Invalid tesseract TSV: {exc}"
                    ) from exc
            # Sparse PSM may place adjacent words in different blocks. Rejoin
            # only disjoint horizontal neighbours sharing a baseline and height.
            grouped: list[list[JSON]] = []
            for words in lines.values():
                # Keep genuine TSV lines intact. A bad multi-row line is split
                # into baseline groups before any track envelope is constructed.
                heights = [
                    word["box"][3]
                    for word in words
                    if word["text"].strip() not in ("/", "·", "-")
                ] or [1]
                top = min(word["box"][1] for word in words)
                bottom = max(word["box"][1] + word["box"][3] for word in words)
                if bottom - top <= 1.6 * min(heights):
                    grouped.append(words)
                else:
                    grouped.extend([[word] for word in words])
            for i in range(len(grouped) - 1, -1, -1):
                words = grouped[i]
                if not words:
                    continue
                box = [
                    min(v["box"][0] for v in words),
                    min(v["box"][1] for v in words),
                    max(v["box"][0] + v["box"][2] for v in words),
                    max(v["box"][1] + v["box"][3] for v in words),
                ]
                box[2] -= box[0]
                box[3] -= box[1]
                for previous in grouped[:i]:
                    if previous and any(
                        _line_neighbour(v["box"], box) and _overlap(v["box"], box) == 0
                        for v in previous
                    ):
                        previous.extend(words)
                        grouped[i] = []
                        break
            for words in grouped:
                if not words:
                    continue
                words.sort(key=lambda v: v["box"][0])
                words = _spaced_glyph_words(words)
                for word in words:
                    if (
                        len(word["text"]) == 1
                        and word["text"].isalpha()
                        and word["text"] not in ("A", "a", "I", "i")
                    ):
                        deferred.append(
                            dict(
                                word,
                                t=t,
                                size_px=word["box"][3],
                                box=word["box"].copy(),
                                colour=_glyph_colour(frame, word["box"]),
                            )
                        )
                words = [
                    word
                    for word in words
                    if _ocr_word(word["text"], max(75, word["confidence"] * 100))
                    or word["text"] in ("/", "·", "-")
                ]
                if not words:
                    continue
                confidence = float(
                    np.average(
                        [v["confidence"] for v in words],
                        weights=[max(1, len(v["text"])) for v in words],
                    )
                )
                if confidence < 0.75:
                    dropped += len(words)
                    continue
                bx = min(v["box"][0] for v in words)
                by = min(v["box"][1] for v in words)
                bw = max(v["box"][0] + v["box"][2] for v in words) - bx
                bh = max(v["box"][1] + v["box"][3] for v in words) - by
                box = [bx, by, bw, bh]
                if not _glyph_line(frame, box, " ".join(v["text"] for v in words)):
                    dropped += len(words)
                    continue
                text = " ".join(v["text"] for v in words)
                number = re.fullmatch(r"\s*([-+]?\d+(?:[.,]\d+)?)\s*%?\s*", text)
                colour = _glyph_colour(frame, box)
                key = dict(
                    t=t,
                    text=text,
                    box=box,
                    size_px=bh,
                    colour=colour,
                    confidence=confidence,
                )
                if number:
                    key["number"] = float(number[1].replace(",", "."))
                track = max(
                    (
                        v
                        for v in tracks
                        if v["t1"] < t
                        and _line_present_between(
                            frames, times, v["value"]["keys"][-1], key
                        )
                        and (
                            t - v["t1"] <= 1
                            or SequenceMatcher(
                                None,
                                v["value"]["keys"][-1]["text"].casefold(),
                                text.casefold(),
                            ).ratio()
                            >= 0.6
                            or _same_ink(
                                frames[times.index(v["t1"])],
                                frame,
                                v["value"]["keys"][-1]["box"],
                            )
                        )
                        and (
                            _overlap(v["value"]["box"], box) > 0.35
                            or _line_neighbour(v["value"]["box"], box)
                            or (
                                number is not None
                                and "number" in v["value"]["keys"][-1]
                                and t - v["t1"] <= 0.55
                                and _overlap(v["value"]["keys"][-1]["box"], box) > 0.35
                            )
                        )
                    ),
                    key=lambda v: (
                        max(
                            SequenceMatcher(
                                None, k["text"].casefold(), text.casefold()
                            ).ratio()
                            for k in v["value"]["keys"]
                        ),
                        _overlap(v["value"]["box"], box),
                    ),
                    default=None,
                )
                if track is None:
                    track = _finding(
                        "text",
                        t,
                        t,
                        dict(box=box, type="text", keys=[]),
                        "tesseract TSV; overlap tracks",
                        [],
                        {},
                        0.75,
                        [
                            "OCR sampled at 2 fps; font identity and exact glyph size are not recovered.",
                            "Colour uses two RGB clusters and excludes the padded box border's surround cluster; multicolour glyphs or textured surrounds can be ambiguous.",
                        ],
                    )
                    tracks.append(track)
                track["t1"] = t
                track["evidence"]["frames"].append(t)
                track["value"]["keys"].append(key)
    for letter in deferred:
        if letter["confidence"] < 0.75:
            continue
        candidate = next(
            (
                track
                for track in tracks
                if all(k["t"] != letter["t"] for k in track["value"]["keys"])
                and any(
                    0 < key["t"] - letter["t"] <= 1
                    and key["text"].casefold().startswith(letter["text"].casefold())
                    and _overlap(key["box"], letter["box"]) > 0.5
                    and 0.65 <= key["box"][3] / letter["box"][3] <= 1.6
                    and _line_present_between(frames, times, letter, key)
                    for key in track["value"]["keys"]
                )
            ),
            None,
        )
        if candidate is not None:
            candidate["value"]["keys"].append(letter)
            candidate["value"]["keys"].sort(key=lambda k: k["t"])
            candidate["t0"], candidate["t1"] = (
                candidate["value"]["keys"][0]["t"],
                candidate["value"]["keys"][-1]["t"],
            )
            candidate["evidence"]["frames"] = [
                k["t"] for k in candidate["value"]["keys"]
            ]
    _line_consensus(tracks, frames, times)
    filter_limit = f"Dropped {dropped} OCR tokens in this shot: protocol errors (control characters / extra TSV fields), line confidence <75%, token confidence <45%, lexical noise or missing single-line glyph support. Low-confidence words are retained when supported by a confident line; numeric tokens, A/I and percent signs are eligible. Glyph shape checks are heuristic, not semantic recognition."
    for track in tracks:
        track["limitations"].append(filter_limit)
        if all("number" in k for k in track["value"]["keys"]):
            track["value"]["type"] = "counter"
        track["evidence"]["metric"]["samples"] = len(track["value"]["keys"])
    return tracks, dict(
        status="ok",
        samples_per_second=2,
        dropped_tokens=dropped,
        limitations=[filter_limit],
    )


def _same_ink(a: np.ndarray, b: np.ndarray, box: list[int]) -> bool:
    """Screen-space core ink can persist over a changing photographic surround."""
    x, y, w, h = box
    first = a[y : y + h, x : x + w]
    second = b[y : y + h, x : x + w]
    if not first.size or first.shape != second.shape:
        return False
    masks = []
    for crop in (first, second):
        gray = cv2.cvtColor(crop, cv2.COLOR_RGB2GRAY)
        _, ink = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        if np.mean(ink > 0) > 0.5:
            ink = 255 - ink
        masks.append(ink > 0)
    ink, other = masks
    return (
        int(np.count_nonzero(ink & other)) / max(1, int(np.count_nonzero(ink | other)))
        >= 0.90
    )


def _line_crop(
    frame: np.ndarray, box: list[int], expand_only: bool = False
) -> list[int]:
    """Expand a word envelope to its ink line, stopping at a two-height gap."""
    x, y, w, h = box
    colour = np.array(_glyph_colour(frame, box))
    band = frame[y : y + h]
    # Integer channel bounds are equivalent to abs(pixel - colour) < 20,
    # including half-integer median colours, without a float RGB temporary.
    lower = tuple(np.maximum(0, np.floor(colour - 20) + 1))
    upper = tuple(np.minimum(255, np.ceil(colour + 20) - 1))
    ink = cv2.inRange(band, lower, upper)
    columns = (np.count_nonzero(ink, axis=0) >= max(2, h * 0.1)).astype(np.uint8)[
        None, :
    ]
    joined = cv2.morphologyEx(
        columns, cv2.MORPH_CLOSE, np.ones((1, max(3, 2 * h)), np.uint8)
    )
    spans = [b for b, _ in _components(joined, 1)]
    neighbours = [v for v in spans if v[0] <= x + w and v[0] + v[2] >= x]
    if neighbours:
        left = min(v[0] for v in neighbours)
        right = max(v[0] + v[2] for v in neighbours)
    else:
        left, right = x, x + w
    if expand_only:
        left, right = min(left, x), max(right, x + w)
    left = max(0, left - 8)
    top = max(0, y - 3)
    return [
        left,
        top,
        min(frame.shape[1], right + 8) - left,
        min(frame.shape[0], y + h + 3) - top,
    ]


SOURCE_OCR_CALL_CAP = 10
_BASE_SOURCE_OCR_CALL_CAP = 8
_SOURCE_PAGE_PIXELS = 2_000_000


def _screen_content_region(
    frame: np.ndarray, max_slope: float = 0.20
) -> list[int] | None:
    """Locate dense parallel panel rules typical of a captured application.

    Eight distinct horizontal rules spanning >=30% of the image height and
    >=35% of its width identify a screen-content envelope. This geometric
    classifier cannot identify a borderless screen without panel rules.
    """
    factor = min(1.0, 480 / frame.shape[1])
    small = cv2.resize(frame, None, fx=factor, fy=factor)
    gray = cv2.cvtColor(small, cv2.COLOR_RGB2GRAY)
    edges = cv2.Canny(gray, 40, 100)
    lines = cv2.HoughLinesP(
        edges,
        1,
        np.pi / 180,
        30,
        minLineLength=small.shape[1] * 0.35,
        maxLineGap=12,
    )
    if lines is None:
        return None
    rules = [
        v
        for v in lines.reshape(-1, 4)
        if abs(v[3] - v[1]) <= max_slope * abs(v[2] - v[0])
    ]
    # Repeated feet or tile edges can be bridged by Hough's gap allowance.
    # A UI rule has actual edge support across its span, not just aligned marks.
    continuous = []
    supported = cv2.dilate(edges, np.ones((3, 1), np.uint8))
    for x1, y1, x2, y2 in rules:
        xx = np.linspace(x1, x2, abs(int(x2 - x1)) + 1).astype(int)
        yy = np.rint(np.linspace(y1, y2, len(xx))).astype(int)
        if np.mean(supported[yy, xx] > 0) >= 0.72:
            continuous.append([x1, y1, x2, y2])
    if np.mean(np.ptp(small.astype(np.int16), axis=2) > 12) > 0.55:
        rules = continuous
    rows = sorted({round(float(v[1] + v[3]) / 8) * 4 for v in rules})
    if len(rows) < 8 or rows[-1] - rows[0] < small.shape[0] * 0.3:
        return None
    pad = max(12.0, float(np.median(np.diff(rows))))
    left = max(0.0, min(min(v[0], v[2]) for v in rules) - pad)
    right = min(float(small.shape[1]), max(max(v[0], v[2]) for v in rules) + pad)
    top, bottom = max(0.0, rows[0] - pad), min(float(small.shape[0]), rows[-1] + pad)
    if (
        left <= small.shape[1] * 0.1
        and right >= small.shape[1] * 0.9
        and top <= small.shape[0] * 0.15
        and bottom >= small.shape[0] * 0.7
    ):
        # A nearly full-frame recorded application includes its peripheral
        # controls/keyboard; caption furniture is still checked independently.
        return [0, 0, frame.shape[1], frame.shape[0]]
    return [round(v / factor) for v in (left, top, right - left, bottom - top)]


def _caption_furniture(frame: np.ndarray, box: list[int]) -> bool:
    """Large caption glyphs sit inside a broad saturated fill, unlike UI ink."""
    x, y, w, h = box
    if h < frame.shape[0] * 0.02:
        return False
    crop = frame[
        max(0, y - h // 2) : y + h + h // 2, max(0, x - h // 2) : x + w + h // 2
    ]
    return bool(
        crop.size
        and np.mean(
            (
                np.maximum(np.maximum(crop[:, :, 0], crop[:, :, 1]), crop[:, :, 2])
                - np.minimum(np.minimum(crop[:, :, 0], crop[:, :, 1]), crop[:, :, 2])
            )
            > 60
        )
        > 0.25
    )


def _inside_screen(frame: np.ndarray, box: list[int], region: list[int] | None) -> bool:
    """Keep opaque caption furniture above a captured screen."""
    return bool(
        region is not None
        and _overlap(box, region) >= 0.8
        and not _caption_furniture(frame, box)
    )


def _small_word_labels(tracks: list[JSON], height: int) -> list[JSON]:
    """Join three or more adjacent, left-aligned small word rows as one label.

    Two-row headings remain independent: a caption and its credit are often
    adjacent. Large title lines and multi-word lines never enter this grouping.
    """
    result = []
    used: set[int] = set()
    eligible = [
        tr
        for tr in tracks
        if tr["value"]["box"][3] <= height * 0.04
        and all(
            len(k["text"].split()) == 1 and "number" not in k
            for k in tr["value"]["keys"]
        )
    ]
    for root in sorted(tracks, key=lambda tr: tr["value"]["box"][1]):
        if id(root) in used:
            continue
        chain = [root]
        if root in eligible:
            while True:
                x, y, w, h = chain[-1]["value"]["box"]
                candidates = [
                    tr
                    for tr in eligible
                    if id(tr) not in used
                    and tr not in chain
                    and abs(tr["value"]["box"][0] - x) <= h
                    and 0 <= tr["value"]["box"][1] - y - h <= h * 0.9
                    and 0.6 <= tr["value"]["box"][3] / h <= 1.7
                    and max(root["t0"], tr["t0"]) <= min(root["t1"], tr["t1"])
                ]
                if not candidates:
                    break
                chain.append(min(candidates, key=lambda tr: tr["value"]["box"][1]))
        if len(chain) < 3:
            result.append(root)
            continue
        samples: dict[float, list[JSON]] = {}
        for tr in chain:
            used.add(id(tr))
            for key in tr["value"]["keys"]:
                samples.setdefault(key["t"], []).append(key)
        keys = []
        for t, rows in sorted(samples.items()):
            rows.sort(key=lambda k: k["box"][1])
            left = min(k["box"][0] for k in rows)
            top = min(k["box"][1] for k in rows)
            box = [
                left,
                top,
                max(k["box"][0] + k["box"][2] for k in rows) - left,
                max(k["box"][1] + k["box"][3] for k in rows) - top,
            ]
            keys.append(
                dict(
                    rows[0],
                    t=t,
                    text=" ".join(k["text"] for k in rows),
                    box=box,
                    confidence=min(k["confidence"] for k in rows),
                )
            )
        root["value"]["keys"] = keys
        root["value"]["box"] = max(
            (k["box"] for k in keys), key=lambda b: b[2] * b[3]
        ).copy()
        root["t0"], root["t1"] = keys[0]["t"], keys[-1]["t"]
        root["evidence"]["frames"] = [k["t"] for k in keys]
        root["evidence"]["metric"]["samples"] = len(keys)
        root["limitations"].append(
            "Three or more adjacent small single-word rows are grouped geometrically; independent stacked single-word labels can be ambiguous."
        )
        result.append(root)
    return result


def _graphic_ink_pose(
    a: np.ndarray,
    b: np.ndarray,
    box: list[int],
    minimum_iou: float = 0.9,
    radius: int | None = None,
) -> list[int] | None:
    """Register graphic glyph ink within 24px and 2% scale; require IoU >=.90.

    This registration is never used for photographic content: moving printed
    words must not gain overlay identity by following the background camera.
    """
    x, y, w, h = box
    pad = radius if radius is not None else min(24, max(6, round(h * 0.8)))
    left, top = max(0, x - pad), max(0, y - pad)
    first = a[y : y + h, x : x + w]
    second = b[top : min(b.shape[0], y + h + pad), left : min(b.shape[1], x + w + pad)]
    if not first.size or not second.size:
        return None
    masks = []
    for crop in (first, second):
        gray = cv2.cvtColor(crop, cv2.COLOR_RGB2GRAY)
        _, ink = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        if np.mean(ink > 0) > 0.5:
            ink = 255 - ink
        masks.append((ink > 0).astype(np.float32))
    reference, search = masks
    best_score, best_box = minimum_iou, None
    for scale in (1.0, 0.98, 1.02):
        tw, th = round(w * scale), round(h * scale)
        if min(tw, th) < 1 or tw > search.shape[1] or th > search.shape[0]:
            continue
        template = cv2.resize(reference, (tw, th), interpolation=cv2.INTER_NEAREST)
        overlap = cv2.matchTemplate(search, template, cv2.TM_CCORR)
        integral = cv2.integral(search)
        areas = (
            integral[th:, tw:]
            - integral[:-th, tw:]
            - integral[th:, :-tw]
            + integral[:-th, :-tw]
        )
        scores = overlap / np.maximum(1.0, float(template.sum()) + areas - overlap)
        row, column = np.unravel_index(np.argmax(scores), scores.shape)
        score = float(scores[row, column])
        if score >= best_score:
            best_score, best_box = score, [left + int(column), top + int(row), tw, th]
    return best_box


def _join_line_observations(tracks: list[JSON]) -> list[JSON]:
    """Merge equal readings only when their observed sample ranges overlap."""
    consolidated: list[JSON] = []
    for tr in tracks:
        own = {k["t"]: k for k in tr["value"]["keys"]}
        existing = next(
            (
                other
                for other in consolidated
                if max(
                    (
                        re.sub(r"\W", "", k["text"].casefold())
                        for k in other["value"]["keys"]
                    ),
                    key=len,
                )
                == max(
                    (
                        re.sub(r"\W", "", k["text"].casefold())
                        for k in tr["value"]["keys"]
                    ),
                    key=len,
                )
                and (
                    any(
                        k["t"] in own
                        and _overlap(k["box"], own[k["t"]]["box"]) > 0.7
                        and _area_ratio(k["box"], own[k["t"]]["box"]) > 0.6
                        for k in other["value"]["keys"]
                    )
                    or (
                        0 < max(tr["t0"] - other["t1"], other["t0"] - tr["t1"]) <= 0.55
                        and _overlap(tr["value"]["box"], other["value"]["box"]) > 0.7
                        and _area_ratio(tr["value"]["box"], other["value"]["box"]) > 0.6
                    )
                )
            ),
            None,
        )
        if existing is None:
            consolidated.append(tr)
            continue
        merged = {k["t"]: k for k in existing["value"]["keys"]}
        for t, key in own.items():
            if t not in merged or key["confidence"] > merged[t]["confidence"]:
                merged[t] = key
        existing["value"]["keys"] = [merged[t] for t in sorted(merged)]
        existing["t0"], existing["t1"] = min(merged), max(merged)
        existing["evidence"]["frames"] = sorted(merged)
        existing["evidence"]["metric"]["samples"] = len(merged)
    return consolidated


def _merge_concurrent_text(tracks: list[JSON]) -> list[JSON]:
    """Unify overlapping observations of one line and retain dropout readings."""

    def norm(text: str) -> str:
        return "".join(text.casefold().split())

    def iou(a: list[int], b: list[int]) -> float:
        intersection = _overlap(a, b) * min(a[2] * a[3], b[2] * b[3])
        return intersection / max(1, a[2] * a[3] + b[2] * b[3] - intersection)

    def same_line(a: JSON, b: JSON) -> bool:
        if max(a["t0"], b["t0"]) > min(a["t1"], b["t1"]):
            return False
        return any(
            (iou(x["box"], y["box"]) >= 0.3 or _overlap(x["box"], y["box"]) >= 0.99)
            and (
                norm(x["text"]) in norm(y["text"]) or norm(y["text"]) in norm(x["text"])
            )
            for x in a["value"]["keys"]
            for y in b["value"]["keys"]
        )

    pending = list(tracks)
    result = []
    while pending:
        group = [pending.pop(0)]
        changed = True
        while changed:
            changed = False
            for tr in list(pending):
                if any(same_line(tr, other) for other in group):
                    group.append(tr)
                    pending.remove(tr)
                    changed = True
        root = group[0]
        observations = [k for tr in group for k in tr["value"]["keys"]]
        merged: dict[float, JSON] = {}
        for key in observations:
            # A contained reading from another concurrent observation does not
            # become a new glyph pose. Keep the complete line at this instant.
            fuller = (
                [
                    other
                    for tr in group
                    if tr["t0"] <= key["t"] <= tr["t1"]
                    for other in tr["value"]["keys"]
                    if norm(key["text"]) in norm(other["text"])
                    and len(norm(key["text"])) < len(norm(other["text"]))
                    and _overlap(key["box"], other["box"]) >= 0.99
                ]
                if len(group) > 1
                else []
            )
            reading = max(
                fuller,
                key=lambda k: (len(norm(k["text"])), -abs(k["t"] - key["t"])),
                default=key,
            )
            chosen = dict(reading, t=key["t"], box=reading["box"].copy())
            old = merged.get(key["t"])
            if old is None or (len(norm(chosen["text"])), chosen["confidence"]) > (
                len(norm(old["text"])),
                old["confidence"],
            ):
                merged[key["t"]] = chosen
        keys = [merged[t] for t in sorted(merged)]
        for previous, key in zip(keys, keys[1:]):
            if (
                (
                    iou(previous["box"], key["box"]) >= 0.8
                    or (
                        # OCR can also return the fragment's crop rather than
                        # the line envelope. Require overlapping ink colour
                        # and falling confidence before accepting that drift.
                        _overlap(previous["box"], key["box"]) >= 0.5
                        and key["confidence"] < previous["confidence"]
                        and np.linalg.norm(np.array(key["colour"]) - previous["colour"])
                        < 32
                        and len(norm(key["text"])) >= 4
                    )
                )
                and norm(key["text"]) != norm(previous["text"])
                and norm(key["text"]) in norm(previous["text"])
            ):
                key["text"] = previous["text"]
        root["value"]["keys"] = keys
        root["t0"], root["t1"] = keys[0]["t"], keys[-1]["t"]
        left = min(k["box"][0] for k in keys)
        top = min(k["box"][1] for k in keys)
        root["value"]["box"] = [
            left,
            top,
            max(k["box"][0] + k["box"][2] for k in keys) - left,
            max(k["box"][1] + k["box"][3] for k in keys) - top,
        ]
        root["evidence"]["frames"] = [k["t"] for k in keys]
        root["evidence"]["metric"]["samples"] = len(keys)
        result.append(root)
    return result


def _text_colour_mask(tile: np.ndarray, colour: list[float]) -> np.ndarray:
    """Separate observed glyph colour from coloured echoes and tile faces."""
    rgb = np.array(colour)
    mask = cv2.inRange(
        tile,
        np.clip(rgb - 40, 0, 255).astype(np.uint8),
        np.clip(rgb + 40, 0, 255).astype(np.uint8),
    )
    return cv2.cvtColor(mask, cv2.COLOR_GRAY2RGB)


def _illustration_grid(frame: np.ndarray) -> bool:
    """Recognise many similar closed tiles distributed in both dimensions."""
    small = cv2.resize(
        frame, (480, max(1, round(480 * frame.shape[0] / frame.shape[1])))
    )
    edges = cv2.Canny(cv2.cvtColor(small, cv2.COLOR_RGB2GRAY), 40, 100)
    contours, _ = cv2.findContours(edges, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    tiles = set()
    for contour in contours:
        x, y, w, h = cv2.boundingRect(contour)
        if (
            8 <= w <= small.shape[1] * 0.15
            and 8 <= h <= small.shape[0] * 0.15
            and cv2.contourArea(contour) >= w * h * 0.65
        ):
            tiles.add((x, y, w, h))
    if len(tiles) < 32:
        return False
    typical = np.median(np.array(list(tiles))[:, 2:], axis=0)
    repeated = [
        v for v in tiles if all(0.8 <= v[n + 2] / typical[n] <= 1.2 for n in (0, 1))
    ]
    return (
        len(repeated) >= 32
        and len({round(v[0] / typical[0]) for v in repeated}) >= 5
        and len({round(v[1] / typical[1]) for v in repeated}) >= 5
    )


def _supplement_large_texts(frames, times, seeds, tracks, scratch, budget, flat):
    """Reread short large proposals without displacing existing OCR pages.

    Two independent source samples must agree. A tile-grid override applies
    only to these large proposals; recorded UI and established tracks keep
    their original classification and readings.
    """
    tiles = []
    grid = {}
    for seed in seeds:
        box = seed["box"]
        existing = [
            tr
            for tr in tracks
            if any(
                k["text"].casefold() == seed["text"].casefold()
                and _overlap(k["box"], box) > 0.5
                for k in tr["value"]["keys"]
            )
        ]
        indices = [i for i, t in enumerate(times) if -0.6 <= t - seed["t"] <= 2.1]
        for i in indices:
            if i not in grid:
                grid[i] = _illustration_grid(frames[i])
        tiled = any(grid[i] for i in indices)
        opening = flat and seed["t"] - times[0] <= 1 and not existing
        if not tiled and not opening:
            continue
        for i in indices:
            if opening and abs(times[i] - seed["t"]) > 0.3:
                continue
            # An expanded fragment (e.g. two glyphs) can expose its whole line.
            x, y, w, h = _line_crop(frames[i], box, expand_only=True)
            pad = max(8, round(box[3] * 0.15))
            top, bottom = max(0, y - pad), min(frames[i].shape[0], y + h + pad)
            tile = _text_colour_mask(frames[i][top:bottom, x : x + w], seed["colour"])
            mask = tile[:, :, 0]
            count, labels, stats, _ = cv2.connectedComponentsWithStats(mask)
            minimum = min(box[3] * 0.4, frames[i].shape[0] * 0.08)
            keep = [
                n for n in range(1, count) if stats[n, cv2.CC_STAT_HEIGHT] >= minimum
            ]
            if not keep:
                continue
            binary = np.where(np.isin(labels, keep), 0, 255).astype(np.uint8)
            tiles.append((i, x, top, binary))
            if grid[i]:
                # A saturated caption below cream title ink is independent of
                # the low-saturation tiles. Read it in the same bounded atlas.
                below_top = min(frames[i].shape[0], y + h)
                below = frames[i][
                    below_top : min(frames[i].shape[0], below_top + box[3]), x : x + w
                ]
                if below.size:
                    high, low = below.max(axis=2), below.min(axis=2)
                    saturated = ((high.astype(int) - low > 150) & (high > 180)).astype(
                        np.uint8
                    )
                    bands = cv2.morphologyEx(
                        saturated, cv2.MORPH_CLOSE, np.ones((3, 21), np.uint8)
                    )
                    _, _, rows, _ = cv2.connectedComponentsWithStats(bands)
                    for bx, by, bw, bh, _ in rows[1:]:
                        if (
                            frames[i].shape[0] * 0.02 <= bh <= frames[i].shape[0] * 0.08
                            and bw > frames[i].shape[1] * 0.25
                            and bw > bh * 4
                        ):
                            left, right = max(0, bx - 4), min(w, bx + bw + 4)
                            upper, lower = (
                                max(0, by - 4),
                                min(below.shape[0], by + bh + 4),
                            )
                            ink = saturated[upper:lower, left:right]
                            tiles.append(
                                (
                                    i,
                                    x + left,
                                    below_top + upper,
                                    (255 - 255 * ink).astype(np.uint8),
                                )
                            )
    # Identical envelopes from two imperfect analysis readings share a crop.
    tiles = list({(i, x, y, a.shape): (i, x, y, a) for i, x, y, a in tiles}.values())
    scales = {
        (i, x, y): 0.5 if flat and tile.shape[0] > 80 else 1 for i, x, y, tile in tiles
    }
    tiles = [
        (
            i,
            x,
            y,
            cv2.resize(tile, None, fx=scales[i, x, y], fy=scales[i, x, y])
            if scales[i, x, y] != 1
            else tile,
        )
        for i, x, y, tile in tiles
    ]
    readings = []
    cursor, used = 0, 0
    for _ in range(budget):
        batch = []
        height, width = 24, 0
        while cursor < len(tiles):
            i, x, y, tile = tiles[cursor]
            nh, nw = height + tile.shape[0] + 48, max(width, tile.shape[1] + 48)
            if nh * nw > _SOURCE_PAGE_PIXELS:
                if batch:
                    break
                cursor += 1
                continue
            batch.append((i, x, y, tile))
            cursor += 1
            height, width = nh, nw
        if not batch:
            break
        atlas = np.full((height, width, 3), 255, np.uint8)
        row, offsets = 24, []
        for i, x, y, tile in batch:
            h, w = tile.shape
            atlas[row : row + h, 24 : 24 + w] = tile[:, :, None]
            offsets.append((row, row + h, i, x, y))
            row += h + 48
        read, _ = _line_ocr_tracks([atlas], [0], [], scratch, psm=11)
        used += 1
        for tr in read:
            for key in tr["value"]["keys"]:
                x, y, w, h = key["box"]
                offset = next((o for o in offsets if o[0] <= y and y + h <= o[1]), None)
                if offset is None:
                    continue
                row, _, i, left, top = offset
                scale = scales[i, left, top]
                box = [
                    round((x - 24) / scale) + left,
                    round((y - row) / scale) + top,
                    round(w / scale),
                    round(h / scale),
                ]
                if _glyph_line(frames[i], box, key["text"]):
                    readings.append(
                        dict(
                            key,
                            t=times[i],
                            box=box,
                            colour=_glyph_colour(frames[i], box),
                        )
                    )
    proposals = [
        _finding(
            "text",
            k["t"],
            k["t"],
            dict(type="text", box=k["box"].copy(), keys=[k]),
            "independent source colour-isolated title reads",
            [k["t"]],
            dict(samples=1),
            k["confidence"],
            [],
        )
        for k in readings
    ]
    grouped = []
    for tr in sorted(proposals, key=lambda t: t["t0"]):
        key = tr["value"]["keys"][0]
        target = next(
            (
                old
                for old in grouped
                if 0 <= key["t"] - old["t1"] <= 0.55
                and old["value"]["keys"][-1]["text"].casefold()
                == key["text"].casefold()
                and _overlap(old["value"]["keys"][-1]["box"], key["box"]) > 0.5
                and 0.4 <= old["value"]["keys"][-1]["box"][3] / key["box"][3] <= 2.5
            ),
            None,
        )
        if target is None:
            grouped.append(tr)
        elif key["t"] != target["t1"]:
            target["value"]["keys"].append(key)
            target["t1"] = key["t"]
            target["evidence"]["frames"].append(key["t"])
            target["evidence"]["metric"]["samples"] += 1
    for tr in grouped:
        keys = tr["value"]["keys"]
        if len(keys) < 2:
            continue
        target = next(
            (
                old
                for old in tracks
                if any(
                    k["text"].casefold() == q["text"].casefold()
                    and _overlap(k["box"], q["box"]) > 0.5
                    for k in keys
                    for q in old["value"]["keys"]
                )
            ),
            None,
        )
        if target is None:
            tracks.append(tr)
        else:
            merged = {k["t"]: k for k in target["value"]["keys"]}
            # A new full source read replaces a clipped analysis envelope.
            merged.update({k["t"]: k for k in keys})
            target["value"]["keys"] = [merged[t] for t in sorted(merged)]
            boxes = [k["box"] for k in merged.values()]
            left, top = min(b[0] for b in boxes), min(b[1] for b in boxes)
            target["value"]["box"] = [
                left,
                top,
                max(b[0] + b[2] for b in boxes) - left,
                max(b[1] + b[3] for b in boxes) - top,
            ]
            target["t0"], target["t1"] = min(merged), max(merged)
            target["evidence"]["frames"] = sorted(merged)
            target["evidence"]["metric"]["samples"] = len(merged)
    return tracks, used


def _continue_text_tracks(frames, times, tracks, read, budget, scheduled_times=None):
    """Independently read neighbouring poses, stopping at a failed sample.

    Discovery deduplicates persistent ink. Continuation must therefore revisit
    its envelope even when no new discovery crop exists. Colour separation
    keeps a changing saturated background out of a pale label's threshold.
    """
    tiles, paths = [], []
    masks = {}
    known = [key for tr in tracks for key in tr["value"]["keys"]]
    for track in tracks:
        keys = track["value"]["keys"]
        canonical = max(keys, key=lambda k: (_reading_size(k["text"]), k["confidence"]))
        for direction, endpoint in ((-1, keys[0]), (1, keys[-1])):
            seed = dict(
                endpoint,
                text=canonical["text"],
                box=endpoint["box"][:2] + canonical["box"][2:],
            )
            i = min(range(len(times)), key=lambda j: abs(times[j] - seed["t"]))
            box = seed["box"].copy()
            colour = seed["colour"]
            numeric = seed["text"].strip().isdigit() and len(seed["text"].strip()) == 1
            pale = min(colour) > 80 and max(colour) - min(colour) < 65
            dark = max(colour) < 80

            def mask(j):
                token = (
                    j,
                    pale,
                    dark,
                    () if pale or dark else tuple(round(c / 40) for c in colour),
                )
                if token not in masks:
                    frame = frames[j]
                    if pale:
                        ink = cv2.inRange(frame, (81, 81, 81), (255, 255, 255))
                    elif dark:
                        ink = cv2.inRange(frame, (0, 0, 0), (127, 127, 127))
                    else:
                        ink = _text_colour_mask(frame, colour)[:, :, 0]
                    masks[token] = cv2.cvtColor(ink, cv2.COLOR_GRAY2RGB)
                return masks[token]

            path = []
            for j in range(
                i + direction, len(times) if direction > 0 else -1, direction
            ):
                if scheduled_times is not None and times[j] not in scheduled_times:
                    continue
                observed = _graphic_ink_pose(
                    mask(i),
                    mask(j),
                    box,
                    0.45,
                    radius=max(32, round(frames[j].shape[0] * 0.15)),
                )
                if numeric:
                    x, y, w, h = box
                    pad = 2 * h
                    left, top = max(0, x - pad), max(0, y - pad)
                    local = mask(j)[top : y + h + pad, left : x + w + pad, 0]
                    _, _, components, _ = cv2.connectedComponentsWithStats(local)
                    digits = [
                        [left + int(a), top + int(b), int(c), int(d)]
                        for a, b, c, d, area in components[1:]
                        if 0.65 * h <= d <= 1.35 * h
                        and 0.3 * w <= c <= 1.5 * w
                        and area >= 5
                    ]
                    if not digits:
                        break
                    if digits:
                        observed = min(
                            digits, key=lambda b: (b[0] - x) ** 2 + (b[1] - y) ** 2
                        )
                unregistered = observed is None
                if observed is None:
                    # A changing background can defeat ink registration even
                    # for a stationary HUD. The crop still requires an OCR read.
                    observed = box.copy()
                # Position follows measured motion; size stays with the seed.
                observed[2:] = seed["box"][2:]
                x, y, w, h = observed
                pad = max(8 if numeric else 4, round(h * 0.25))
                left, top = max(0, x - pad), max(0, y - pad)
                tile = 255 - mask(j)[top : y + h + pad, left : x + w + pad]
                if pale and not numeric:
                    # The blue channel separates pale ink from warm artwork
                    # without discarding its antialiased translucent strokes.
                    blue = frames[j][top : y + h + pad, left : x + w + pad, 2]
                    tile = cv2.cvtColor(255 - blue, cv2.COLOR_GRAY2RGB)
                if not any(
                    key["t"] == times[j]
                    and _overlap(key["box"], observed) > 0.7
                    and (
                        key["text"].strip().isdigit()
                        if numeric
                        else SequenceMatcher(
                            None, seed["text"].casefold(), key["text"].casefold()
                        ).ratio()
                        >= 0.85
                    )
                    for key in known
                ):
                    tiles.append((j, left, top, tile))
                path.append((j, observed))
                i, box = j, observed
                if unregistered:
                    break
            paths.append((track, seed, path))
    unique = []
    for item in sorted(tiles, key=lambda item: -item[3].shape[1]):
        i, x, y, tile = item
        box = [x, y, tile.shape[1], tile.shape[0]]
        if not any(
            j == i
            and _overlap(box, [left, top, a.shape[1], a.shape[0]]) > 0.8
            and _area_ratio(box, [left, top, a.shape[1], a.shape[0]]) > 0.65
            for j, left, top, a in unique
        ):
            unique.append(item)
    tiles = sorted(unique, key=lambda tile: (tile[3].shape[1], times[tile[0]]))
    readings = known + (read(tiles, budget, psm=6) if tiles and budget > 0 else [])
    for track, seed, path in paths:
        numeric = seed["text"].strip().isdigit() and len(seed["text"].strip()) == 1
        added = []
        for j, box in path:
            candidates = [
                key
                for key in readings
                if key["t"] == times[j]
                and _overlap(key["box"], box) > 0.5
                and (
                    key["text"].strip().isdigit()
                    if numeric
                    else SequenceMatcher(
                        None, seed["text"].casefold(), key["text"].casefold()
                    ).ratio()
                    >= 0.85
                )
            ]
            if not candidates:
                break
            key = max(candidates, key=lambda k: k["confidence"])
            added.append(
                dict(
                    key,
                    box=key["box"][:2] + box[2:],
                    colour=seed["colour"],
                    size_px=seed["size_px"],
                )
            )
        if added:
            merged = {k["t"]: k for k in added}
            merged.update({k["t"]: k for k in track["value"]["keys"]})
            track["value"]["keys"] = [merged[t] for t in sorted(merged)]
            track["t0"], track["t1"] = min(merged), max(merged)
            track["evidence"]["frames"] = sorted(merged)
            track["evidence"]["metric"]["samples"] = len(merged)
    joined = []
    for track in sorted(tracks, key=lambda tr: tr["t0"]):
        keys = track["value"]["keys"]
        target = next(
            (
                old
                for old in joined
                if 0 <= track["t0"] - old["t1"] <= 0.55
                and _overlap(old["value"]["keys"][-1]["box"], keys[0]["box"]) > 0.5
                and (
                    SequenceMatcher(
                        None,
                        old["value"]["keys"][-1]["text"].casefold(),
                        keys[0]["text"].casefold(),
                    ).ratio()
                    >= 0.85
                    or (old["value"]["type"] == track["value"]["type"] == "counter")
                )
            ),
            None,
        )
        if target is None:
            joined.append(track)
        else:
            merged = {k["t"]: k for k in target["value"]["keys"] + keys}
            target["value"]["keys"] = [merged[t] for t in sorted(merged)]
            target["t1"] = max(merged)
            target["evidence"]["frames"] = sorted(merged)
            target["evidence"]["metric"]["samples"] = len(merged)
    for track in joined:
        if all(k["text"].strip().isdigit() for k in track["value"]["keys"]):
            track["value"]["type"] = "counter"
    return _join_line_observations(joined)


def _panel_text_consensus(frames, times, tracks, scratch, budget, prior):
    """Reread full registered lines, independently of a photographic camera.

    High-pass blue ink separates pale type from warm, slowly zooming artwork.
    A page contains independent full-line observations; their consensus is used
    only at registered poses, never to extend through a failed ink match.
    """
    masks = []
    for frame in frames:
        blue = frame[:, :, 2].astype(np.float32)
        detail = blue - cv2.GaussianBlur(blue, (0, 0), 3)
        masks.append(
            cv2.cvtColor((255 * (detail > 10)).astype(np.uint8), cv2.COLOR_GRAY2RGB)
        )
    tiles = []
    for n, track in enumerate(tracks):
        keys = track["value"]["keys"]
        if len(keys) < 2:
            continue
        seed = max(keys, key=lambda k: (_reading_size(k["text"]), k["confidence"]))
        i = times.index(seed["t"])
        for j, t in enumerate(times):
            if t < track["t0"] - 0.55 or t > track["t1"] + 0.55:
                continue
            pose = _graphic_ink_pose(masks[i], masks[j], seed["box"], 0.4, 24)
            if pose is None:
                continue
            x, y, w, h = pose
            left, top = max(0, x - 8), max(0, y - 2)
            crop = frames[j][top : y + h + 2, left : x + w + 8, 2]
            _, ink = cv2.threshold(crop, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
            tile = cv2.copyMakeBorder(
                255 - ink, 12, 12, 12, 12, cv2.BORDER_CONSTANT, value=255
            )
            scale = min(2.0, 1600 / tile.shape[1])
            tile = cv2.cvtColor(
                cv2.resize(tile, None, fx=scale, fy=scale), cv2.COLOR_GRAY2RGB
            )
            tiles.append((n, t, left, top, scale, tile))
    readings = {}
    cursor = 0
    used = 0
    for _ in range(budget):
        batch = []
        height, width = 24, 0
        while cursor < len(tiles):
            item = tiles[cursor]
            tile = item[-1]
            nh, nw = height + tile.shape[0] + 48, max(width, tile.shape[1] + 48)
            if nh * nw > _SOURCE_PAGE_PIXELS:
                if batch:
                    break
                cursor += 1
                continue
            batch.append(item)
            height, width = nh, nw
            cursor += 1
        if not batch:
            break
        atlas = np.full((height, width, 3), 255, np.uint8)
        offsets = []
        row = 24
        for n, t, left, top, scale, tile in batch:
            h, w = tile.shape[:2]
            atlas[row : row + h, 24 : 24 + w] = tile
            offsets.append((row, row + h, n, t, left, top, scale))
            row += h + 48
        observed, _ = _line_ocr_tracks([atlas], [0], [], scratch, psm=11)
        used += 1
        for tr in observed:
            for key in tr["value"]["keys"]:
                x, y, w, h = key["box"]
                offset = next((o for o in offsets if o[0] <= y and y + h <= o[1]), None)
                if offset is None:
                    continue
                row, _, n, t, left, top, scale = offset
                box = [
                    round((x - 24) / scale + left - 12),
                    round((y - row) / scale + top - 12),
                    round(w / scale),
                    round(h / scale),
                ]
                readings.setdefault((n, t), []).append(dict(key, box=box, t=t))
    for n, track in enumerate(tracks):
        observed = []
        for (index, t), words in readings.items():
            if index != n:
                continue
            words.sort(key=lambda k: k["box"][0])
            text = " ".join(w["text"] for w in words)
            text = " ".join(re.sub(r"[^\w/ ]", "", text).replace("/", " / ").split())
            boxes = [w["box"] for w in words]
            left, top = min(b[0] for b in boxes), min(b[1] for b in boxes)
            box = [
                left,
                top,
                max(b[0] + b[2] for b in boxes) - left,
                max(b[1] + b[3] for b in boxes) - top,
            ]
            observed.append(dict(words[0], text=text, box=box, t=t))
        if len(observed) < 2:
            continue
        previous = [
            dict(
                k,
                text=" ".join(
                    re.sub(r"[^\w/ ]", "", k["text"]).replace("/", " / ").split()
                ),
            )
            for k in prior
            if any(
                _overlap(k["box"], q["box"]) > 0.7
                and _area_ratio(k["box"], q["box"]) > 0.6
                for q in observed
            )
        ]
        candidates = observed + previous
        canonical = max(
            candidates,
            key=lambda k: (
                sum(
                    sum(c.isalnum() for c in word)
                    for word in k["text"].split()
                    if len(word) > 1
                ),
                "/" in k["text"],
                sum(q["text"] == k["text"] for q in candidates),
                k["confidence"],
            ),
        )
        if sum(c.isalnum() for c in canonical["text"]) < max(
            sum(c.isalnum() for c in k["text"]) for k in track["value"]["keys"]
        ):
            continue
        agreeing = [
            k
            for k in observed
            if SequenceMatcher(None, k["text"], canonical["text"]).ratio() >= 0.85
        ]
        if len(agreeing) < 2:
            continue
        keys = []
        original_keys = {k["t"]: k for k in track["value"]["keys"]}
        for key in agreeing:
            j = times.index(key["t"])
            original = original_keys.get(key["t"])
            if original is not None and (
                SequenceMatcher(None, original["text"], canonical["text"]).ratio()
                >= 0.9
                and original["box"][2] >= 0.95 * key["box"][2]
                and (
                    original["text"].casefold() == canonical["text"].casefold()
                    or (
                        original["box"][0] <= key["box"][0] + 2
                        and original["box"][0] + original["box"][2]
                        >= key["box"][0] + key["box"][2] - 2
                    )
                )
            ):
                # A full native line envelope includes translucent/antialiased
                # fringes that the contrast-only confirmation intentionally omits.
                # A changed reading can mean a clipped low-contrast end glyph.
                # Preserve its envelope only if it covers the confirmed ink;
                # two native pixels allow crop/upscale rounding and fringes.
                key = dict(key, box=original["box"].copy())
            keys.append(
                dict(
                    key,
                    text=canonical["text"],
                    size_px=key["box"][3],
                    colour=_glyph_colour(frames[j], key["box"]),
                )
            )
        keys.sort(key=lambda k: k["t"])
        track["value"]["keys"] = keys
        track["value"]["box"] = max(keys, key=lambda k: k["box"][2])["box"].copy()
        track["t0"], track["t1"] = keys[0]["t"], keys[-1]["t"]
        track["evidence"]["frames"] = [k["t"] for k in keys]
        track["evidence"]["metric"].update(samples=len(keys), panel_consensus=True)
    # Concurrent fragments inside a separately confirmed whole line are the
    # same ink, including fragments whose OCR letters disagree with the line.
    tracks[:] = [
        tr
        for tr in tracks
        if not any(
            other is not tr
            and all(
                any(
                    abs(k["t"] - q["t"]) < 0.1
                    and q["box"][2] > 2 * k["box"][2]
                    and _overlap(k["box"], q["box"]) > 0.95
                    for q in other["value"]["keys"]
                )
                for k in tr["value"]["keys"]
            )
            for other in tracks
        )
    ]
    return used


def _source_texts(
    frames: list[np.ndarray],
    times: list[float],
    coarse: list[JSON],
    factor: float,
    scratch: Path,
    photographic: bool | None = None,
    overlay_regions: list[list[int]] | None = None,
    extra_samples: dict[float, np.ndarray] | None = None,
    graphic_panels: bool = False,
) -> list[JSON]:
    """Discover bounded native pages; independently reread before emitting a line.

    A matching ink mask is evidence of lifetime, not a second OCR observation.
    Confirmation uses another sample and a consistent reading and envelope.
    Separate connected runs of ink produce separate appearances.
    """
    sample = cv2.resize(frames[0], (160, 90)).astype(np.int16) // 16
    _, frequencies = np.unique(sample.reshape(-1, 3), axis=0, return_counts=True)
    flat_graphic = (
        photographic is False
        and frames[0].shape[1] / frames[0].shape[0] > 1.4
        and frequencies.max() / frequencies.sum() > 0.8
    )
    supplement_seeds = []
    for tr in coarse:
        if len(tr["value"]["keys"]) > 2:
            continue
        key = max(
            tr["value"]["keys"],
            key=lambda k: (_reading_size(k["text"]), k["confidence"]),
        )
        if key["box"][3] / factor > frames[0].shape[0] * 0.12:
            supplement_seeds.append(
                dict(key, box=[round(v / factor) for v in key["box"]])
            )
    glyph_cache: dict[tuple[int, tuple[int, ...], str | None], bool] = {}

    def glyph_line(frame: np.ndarray, box: list[int], text: str | None = None) -> bool:
        token = (id(frame), tuple(box), text)
        if token not in glyph_cache:
            glyph_cache[token] = _glyph_line(frame, box, text)
        return glyph_cache[token]

    crop_cache: dict[tuple[int, tuple[int, ...], bool], list[int]] = {}

    def line_crop(
        frame: np.ndarray, box: list[int], expand_only: bool = False
    ) -> list[int]:
        token = (id(frame), tuple(box), expand_only)
        if token not in crop_cache:
            crop_cache[token] = _line_crop(frame, box, expand_only)
        return crop_cache[token]

    scheduled_times = set(times)
    if extra_samples:
        samples = dict(zip(times, frames))
        samples.update(extra_samples)
        times = sorted(samples)
        frames = [samples[t] for t in times]
    contexts: dict[int, tuple[bool, np.ndarray, bool]] = {}

    def context(i: int) -> tuple[bool, np.ndarray, bool]:
        if i in contexts:
            return contexts[i]
        frame = frames[i]
        sample = cv2.resize(
            frame,
            (
                min(480, frame.shape[1]),
                max(1, round(frame.shape[0] * min(1.0, 480 / frame.shape[1]))),
            ),
            interpolation=cv2.INTER_NEAREST,
        )
        # Flat tiled artwork can have many edges, but most source pixels sit
        # on uniform paint. Noise in photographed/recorded material does not.
        centre: np.ndarray = frame[1:-1:4, 1:-1:4].astype(np.int16)
        local_range = np.maximum.reduce(
            [
                np.abs(
                    centre
                    - frame[
                        dy : frame.shape[0] - 2 + dy : 4,
                        dx : frame.shape[1] - 2 + dx : 4,
                    ].astype(np.int16)
                ).max(axis=2)
                for dy, dx in ((0, 1), (2, 1), (1, 0), (1, 2))
            ]
        )
        illustrated = float(np.mean(local_range <= 6)) > 0.72
        field = _registration_texture(sample)
        contexts[i] = (
            illustrated,
            field,
            bool(
                photographic is True
                or (photographic is None and not illustrated and np.mean(field) > 0.12)
            ),
        )
        return contexts[i]

    furniture_cache: dict[tuple[int, tuple[int, ...]], bool] = {}

    def furniture(i: int, box: list[int]) -> bool:
        token = (i, tuple(box))
        if token not in furniture_cache:
            furniture_cache[token] = _caption_furniture(frames[i], box)
        return furniture_cache[token]

    def inside_screen(i: int, box: list[int]) -> bool:
        region = screen_region(i)
        return bool(
            region is not None
            and _overlap(box, region) >= 0.8
            and not furniture(i, box)
        )

    photo_cache: dict[tuple[int, tuple[int, ...]], bool] = {}

    def in_photo(i: int, box: list[int]) -> bool:
        token = (i, tuple(box))
        if token not in photo_cache:
            photo_cache[token] = classify_photo(i, box)
        return photo_cache[token]

    def classify_photo(i: int, box: list[int]) -> bool:
        if context(i)[0] and photographic is not True:
            return False
        if any(_overlap(box, region) > 0.8 for region in overlay_regions or []):
            return False
        if furniture(i, box):
            return False
        x, y, w, h = box
        field = context(i)[1]
        f = field.shape[1] / frames[i].shape[1]
        left, top = max(0, x - 2 * h), max(0, y - 2 * h)
        right, bottom = (
            min(frames[i].shape[1], x + w + 2 * h),
            min(frames[i].shape[0], y + h + 2 * h),
        )
        # Distributed texture on at least three sides identifies an embedded
        # photo patch. Isolated glyphs or stacked text rows can texture one or
        # two sides of a line but do not make its flat surround photographic.
        rings = [
            (left, top, right, y - h // 2),
            (left, y + h + h // 2, right, bottom),
            (
                left,
                max(0, y - h // 2),
                x - h // 2,
                min(frames[i].shape[0], y + h + h // 2),
            ),
            (
                x + w + h // 2,
                max(0, y - h // 2),
                right,
                min(frames[i].shape[0], y + h + h // 2),
            ),
        ]
        dense = 0
        for rx, ry, rr, rb in rings:
            region = field[
                max(0, round(ry * f)) : max(0, round(rb * f)),
                max(0, round(rx * f)) : max(0, round(rr * f)),
            ]
            dense += bool(region.size and np.mean(region) > 0.12)
        if dense < 3:
            return False
        # An overlay's stable core can be independent of a moving photo. Static
        # ink embedded in an otherwise static photographic patch remains content.
        # A slow pan can change less than two levels between adjacent samples.
        # Also inspect the next sample before declaring stable overlay ink to
        # be printed content. Static photographed lettering still has no
        # independent changing surround at either distance.
        for j in (i - 1, i + 1, i - 2, i + 2):
            if 0 <= j < len(frames) and _same_ink(frames[i], frames[j], box):
                a: np.ndarray = frames[i][top:bottom, left:right].astype(np.int16)
                b: np.ndarray = frames[j][top:bottom, left:right].astype(np.int16)
                # Sub-level mean changes still reveal a moving surround:
                # unchanged core ink must not inherit its photo classification.
                if np.mean(np.abs(a - b)) > 0.5:
                    return False
        return True

    pose_cache: dict[tuple[int, int, tuple[int, ...]], list[int] | None] = {}

    def pose(i: int, j: int, box: list[int]) -> list[int] | None:
        token = (i, j, tuple(box))
        if token not in pose_cache:
            if _same_ink(frames[i], frames[j], box):
                pose_cache[token] = box.copy()
            elif (
                photographic is True
                or (photographic is None and (context(i)[2] or context(j)[2]))
                or in_photo(i, box)
                or in_photo(j, box)
                or (
                    box[3] > frames[i].shape[0] * 0.07
                    and abs(times[i] - times[j]) > 0.3
                )
            ):
                pose_cache[token] = None
            else:
                pose_cache[token] = _graphic_ink_pose(frames[i], frames[j], box)
        return pose_cache[token]

    weak_cache: dict[tuple[int, int, tuple[int, ...]], list[int] | None] = {}

    def proposal(i: int, j: int, box: list[int]) -> list[int] | None:
        if (
            photographic is True
            or (photographic is None and (context(i)[2] or context(j)[2]))
            or in_photo(i, box)
            or in_photo(j, box)
            or (box[3] > frames[i].shape[0] * 0.07 and abs(times[i] - times[j]) > 0.3)
        ):
            return None
        token = (i, j, tuple(box))
        if token not in weak_cache and len(weak_cache) < 96:
            weak_cache[token] = _graphic_ink_pose(
                frames[i],
                frames[j],
                box,
                0.5,
                radius=max(32, round(frames[i].shape[0] * 0.1))
                if flat_graphic
                else None,
            )
        return weak_cache.get(token)

    content_regions: dict[int, list[int] | None] = {}

    def screen_region(i: int) -> list[int] | None:
        if i not in content_regions:
            content_regions[i] = _screen_content_region(frames[i], 0.08)
        return content_regions[i]

    found: list[JSON] = []
    calls = 0
    source_observations: list[JSON] = []
    call_lock = Lock()
    for i in (
        [0]
        if photographic is True
        or (photographic is None and all(context(i)[2] for i in range(len(frames))))
        else []
    ):
        tracks, _ = _line_ocr_tracks([frames[i]], [times[i]], [], scratch)
        calls += 1
        found.extend(
            k
            for tr in tracks
            for k in tr["value"]["keys"]
            if not inside_screen(i, k["box"]) and not in_photo(i, k["box"])
        )

    def pages(
        tiles: list[tuple[int, int, int, np.ndarray]],
        budget: int,
        psm: int = 11,
        isolated: bool = False,
    ) -> list[JSON]:
        nonlocal calls
        prepared = [
            (
                i,
                x,
                y,
                cv2.resize(
                    tile,
                    None,
                    fx=1.5 if isolated else 2,
                    fy=1.5 if isolated else 2,
                    interpolation=cv2.INTER_CUBIC,
                ),
                1.5 if isolated else 2,
            )
            if tile.shape[0] < 32
            else (i, x, y, tile, 1)
            for i, x, y, tile in tiles
        ]
        result: list[JSON] = []
        jobs = []
        cursor = 0
        for _ in range(budget):
            batch: list[tuple[int, int, int, np.ndarray, float]] = []
            height, width = 0, 0
            while cursor < len(prepared):
                item = prepared[cursor]
                tile = item[3]
                nh, nw = (
                    height
                    + tile.shape[0]
                    + (
                        max(40, tile.shape[0])
                        if tile.shape[0] > frames[0].shape[0] * 0.065
                        else 40
                    ),
                    max(width, tile.shape[1] + 24),
                )
                if nh * nw > _SOURCE_PAGE_PIXELS:
                    if batch:
                        break
                    cursor += 1
                    continue
                batch.append(item)
                cursor += 1
                height, width = nh, nw
            if not batch:
                break
            atlas: np.ndarray = np.full((height, width, 3), 255, np.uint8)
            offsets = []
            row = 12
            for i, left, top, tile, scale in batch:
                h, w = tile.shape[:2]
                gray = cv2.cvtColor(tile, cv2.COLOR_RGB2GRAY)
                _, binary = cv2.threshold(
                    gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU
                )
                # Pure white surrounds avoid Tesseract classifying rectangular
                # photo/grey crop backgrounds as figures instead of text.
                light_text = np.mean(binary > 0) < 0.5
                if light_text:
                    binary = 255 - binary
                border_gray = np.concatenate(
                    (gray[0], gray[-1], gray[:, 0], gray[:, -1])
                )
                if (
                    photographic is False
                    and light_text
                    and h < frames[0].shape[0] * 0.09
                    and np.std(border_gray) > 10
                ):
                    # Local contrast preserves cream serif strokes over a
                    # shaded poster; one global threshold clips its light end.
                    binary = 255 - cv2.adaptiveThreshold(
                        gray,
                        255,
                        cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
                        cv2.THRESH_BINARY,
                        max(3, min(255, 2 * h + 1)),
                        -5,
                    )
                atlas[row : row + h, 12 : 12 + w] = binary[:, :, None]
                offsets.append((row, row + h, i, left, top, scale))
                row += h + (max(40, h) if h > frames[0].shape[0] * 0.065 else 40)
            jobs.append((atlas, offsets))

        def read_page(job: tuple) -> list[JSON]:
            # Each worker owns its OCR input; results are consumed in page order.
            with tempfile.TemporaryDirectory(dir=scratch) as directory:
                return _line_ocr_tracks([job[0]], [0], [], Path(directory), psm=psm)[0]

        with ThreadPoolExecutor(max_workers=min(4, max(1, len(jobs)))) as pool:
            readings = list(pool.map(read_page, jobs))
        with call_lock:
            calls += len(jobs)
        for (_, offsets), tracks in zip(jobs, readings):
            for tr in tracks:
                for key in tr["value"]["keys"]:
                    x, y, w, h = key["box"]
                    offset = next(
                        (v for v in offsets if v[0] <= y and y + h <= v[1]), None
                    )
                    if offset is not None:
                        row, _, i, left, top, scale = offset
                        box = [
                            round((x - 12) / scale) + left,
                            round((y - row) / scale) + top,
                            round(w / scale),
                            round(h / scale),
                        ]
                        if (
                            (
                                not isolated
                                and not glyph_line(frames[i], box, key["text"])
                            )
                            or inside_screen(i, box)
                            or in_photo(i, box)
                        ):
                            continue
                        result.append(
                            dict(
                                key,
                                t=times[i],
                                box=box,
                                colour=_glyph_colour(frames[i], box),
                                size_px=h / scale,
                            )
                        )
        source_observations.extend(result)
        return result

    seen = [(times.index(k["t"]), k["box"]) for k in found]
    tiles = []
    large_tiles = []
    revealing_tiles = set()
    # Native crops can join an existing analysis track without creating a new
    # unconfirmed track. Read its first and last large-line poses, not every key.
    for tr in coarse:
        dynamic = (
            tr["value"]["type"] == "counter"
            and len({k.get("number") for k in tr["value"]["keys"]}) > 2
        )
        if dynamic or any("%" in key["text"] for key in tr["value"]["keys"]):
            continue
        keys = tr["value"]["keys"]
        first = min(range(len(times)), key=lambda j: abs(times[j] - keys[0]["t"]))
        indices = sorted(
            set(
                [
                    max(
                        (
                            j
                            for j in range(first)
                            if times[j] in scheduled_times
                            and times[j] <= times[first] - 0.9
                        ),
                        default=0,
                    ),
                    max(
                        (
                            j
                            for j in range(first)
                            if times[j] in scheduled_times
                            and times[j] <= times[first] - 0.4
                        ),
                        default=0,
                    ),
                    first,
                    min(range(len(times)), key=lambda j: abs(times[j] - keys[-1]["t"])),
                ]
            )
        )
        indices = sorted(
            set(
                indices
                + [len(frames) - 1]
                + [
                    min(range(len(times)), key=lambda j: abs(times[j] - key["t"]))
                    for key in keys
                    if len(key["text"]) < max(len(k["text"]) for k in keys)
                ]
            )
        )
        for i in indices:
            key = min(keys, key=lambda k: abs(k["t"] - times[i]))
            box = [round(v / factor) for v in key["box"]]
            x, y, w, h = line_crop(frames[i], box, expand_only=photographic is False)
            revealing = (
                flat_graphic
                and box[3] > frames[i].shape[0] * 0.07
                and any(
                    other["value"]["type"] == "counter"
                    and max(k["box"][3] / factor for k in other["value"]["keys"])
                    > frames[i].shape[0] * 0.12
                    and max(other["t0"], tr["t0"]) <= min(other["t1"], tr["t1"])
                    for other in coarse
                )
            )
            if revealing:
                pad = box[3] * (1 if key["text"].isdigit() else 5)
                vertical = round(box[3] * 0.4) if key["text"].isdigit() else 3
                x, y = max(0, box[0] - pad), max(0, box[1] - vertical)
                right = min(frames[i].shape[1], box[0] + box[2] + pad)
                bottom = min(frames[i].shape[0], box[1] + box[3] + vertical)
                tile = _text_colour_mask(frames[i][y:bottom, x:right], key["colour"])
                revealing_tiles.add(id(tile))
            else:
                tile = frames[i][y : y + h, x : x + w]
            large_tiles.append((i, x, y, tile))
    for i, frame in enumerate(frames):
        if times[i] not in scheduled_times:
            continue
        if flat_graphic:
            pale = cv2.inRange(frame, (81, 81, 81), (255, 255, 255))
            contours, _ = cv2.findContours(pale, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
            for contour in contours:
                x, y, w, h = cv2.boundingRect(contour)
                if (
                    0.06 * frame.shape[0] < h < 0.16 * frame.shape[0]
                    and 0.6 * h < w < 1.2 * h
                    and cv2.contourArea(contour) > 0.8 * w * h
                ):
                    inset = max(4, round(h * 0.22))
                    left, top = x + inset, y + inset
                    tiles.append(
                        (i, left, top, frame[top : y + h - inset, left : x + w - inset])
                    )
        gray = cv2.cvtColor(frame, cv2.COLOR_RGB2GRAY)
        detail = cv2.absdiff(gray, cv2.GaussianBlur(gray, (0, 0), 3)) > 20
        bands = cv2.morphologyEx(
            detail.astype(np.uint8), cv2.MORPH_CLOSE, np.ones((3, 21), np.uint8)
        )
        bright = cv2.morphologyEx(
            cv2.inRange(frame, (200, 200, 200), (255, 255, 255)),
            cv2.MORPH_CLOSE,
            np.ones((1, 41), np.uint8),
        )
        band_boxes = []
        for band_mask in (bands, bright):
            _, _, stats, _ = cv2.connectedComponentsWithStats(band_mask)
            band_boxes.extend(
                [list(map(int, row[:4])) for row in stats[1:] if row[4] >= 40]
            )
        # Only boxes are needed here. Building labels==i for every component
        # allocates and scans an entire source frame once for every small band.
        for box in band_boxes:
            x, y, w, h = box
            if not (
                9 <= h <= frame.shape[0] * (0.065 if photographic is True else 0.35)
                and w >= 0.4 * h
            ):
                continue
            if h > frame.shape[0] * 0.065 and (w < 2 * h or not glyph_line(frame, box)):
                continue
            if (
                photographic is not True
                and w < 1.15 * h
                and not glyph_line(frame, box, "88")
            ):
                continue
            if inside_screen(i, box) or in_photo(i, box):
                continue
            # A moving photo or filmed UI can contain perfectly legible words.
            # Discovery is for screen-space ink: demand a stable neighbouring
            # sample before spending OCR budget on the band.
            if not (extra_samples and photographic is False) and not any(
                0 <= j < len(frames)
                and (pose(i, j, box) is not None or proposal(i, j, box) is not None)
                for j in (
                    max(
                        (j for j in range(i) if times[j] in scheduled_times), default=-1
                    ),
                    min(
                        (
                            j
                            for j in range(i + 1, len(frames))
                            if times[j] in scheduled_times
                        ),
                        default=len(frames),
                    ),
                    i - 1,
                    i + 1,
                )
            ):
                continue
            if any(
                box[0] < old[0] + old[2]
                and old[0] < box[0] + box[2]
                and box[1] < old[1] + old[3]
                and old[1] < box[1] + box[3]
                and _overlap(box, old) > 0.8
                and _area_ratio(box, old) > 0.8
                and pose(j, i, old) is not None
                for j, old in seen
            ):
                continue
            crop_box = (
                [
                    max(0, x - 12),
                    max(0, y - 3),
                    min(frame.shape[1], x + w + 12) - max(0, x - 12),
                    min(frame.shape[0], y + h + 3) - max(0, y - 3),
                ]
                if photographic is True or h <= frame.shape[0] * 0.065
                else line_crop(frame, box, expand_only=True)
            )
            left, top, cw, ch = crop_box
            seen.append((i, box if photographic is True else crop_box))
            tiles.append((i, left, top, frame[top : top + ch, left : left + cw]))
    singleton_times = {
        tr["value"]["keys"][0]["t"] for tr in coarse if len(tr["value"]["keys"]) == 1
    }
    large_tiles.sort(
        key=lambda tile: (
            id(tile[3]) not in revealing_tiles,
            not (photographic is False and times[tile[0]] in singleton_times),
            tile[3].shape[0] * tile[3].shape[1],
        )
    )
    tall = [tile for tile in tiles if tile[3].shape[0] > frames[0].shape[0] * 0.065]
    small = [tile for tile in tiles if tile[3].shape[0] <= frames[0].shape[0] * 0.065]
    tall.sort(key=lambda tile: tile[3].shape[0] * tile[3].shape[1])
    if tall:
        small.sort(key=lambda tile: tile[3].shape[0] * tile[3].shape[1])
    with ThreadPoolExecutor(max_workers=3) as pool:
        batches = [
            pool.submit(pages, large_tiles, 2),
            pool.submit(pages, tall, 1),
            pool.submit(pages, small, 2 if tall else 3),
        ]
        discovered = [key for batch in batches for key in batch.result()]
    # Source readings correct the matching existing key before consensus. Their
    # observed envelopes remain bounded by the actual line crop.
    _rescale(coarse, factor)
    retained = []
    for tr in coarse:
        keys = []
        for key in tr["value"]["keys"]:
            i = min(range(len(times)), key=lambda j: abs(times[j] - key["t"]))
            if not inside_screen(i, key["box"]) and not in_photo(i, key["box"]):
                keys.append(key)
        if keys:
            tr["value"]["keys"] = keys
            tr["t0"], tr["t1"] = keys[0]["t"], keys[-1]["t"]
            tr["evidence"]["frames"] = [k["t"] for k in keys]
            tr["evidence"]["metric"]["samples"] = len(keys)
            retained.append(tr)
    coarse = retained
    found.extend(discovered)
    # Legacy singletons need the same independent confirmation as discoveries.
    found.extend(
        dict(k)
        for tr in coarse
        if len(tr["value"]["keys"]) == 1
        for k in tr["value"]["keys"]
    )
    for key in found:
        norm = re.sub(r"\W", "", key["text"].casefold())
        track_candidates = []
        for tr in coarse:
            if tr["value"]["type"] == "counter" and (
                len({k.get("number") for k in tr["value"]["keys"]}) > 2
                or any("%" in k["text"] for k in tr["value"]["keys"])
            ):
                continue
            previous = min(tr["value"]["keys"], key=lambda k: abs(k["t"] - key["t"]))
            old = re.sub(r"\W", "", previous["text"].casefold())
            revealing_line = (
                flat_graphic
                and key["box"][3] > frames[0].shape[0] * 0.07
                and previous["box"][3] > frames[0].shape[0] * 0.07
                and np.linalg.norm(np.array(previous["colour"]) - key["colour"]) < 45
                and any(
                    other["value"]["type"] == "counter"
                    and max(k["box"][3] for k in other["value"]["keys"])
                    > frames[0].shape[0] * 0.12
                    and max(other["t0"], tr["t0"]) <= min(other["t1"], tr["t1"])
                    for other in coarse
                )
            )
            if (
                abs(previous["t"] - key["t"]) <= (1.05 if revealing_line else 0.55)
                and _overlap(previous["box"], key["box"]) > 0.5
                and 0.6 <= previous["box"][3] / max(1, key["box"][3]) <= 1.7
                and (
                    max(
                        SequenceMatcher(
                            None, re.sub(r"\W", "", k["text"].casefold()), norm
                        ).ratio()
                        for k in tr["value"]["keys"]
                    )
                    >= 0.6
                    or (len(old) >= 4 and old in norm)
                    or revealing_line
                )
            ):
                track_candidates.append((tr, previous))
        if not track_candidates:
            continue
        tr, previous = max(
            track_candidates,
            key=lambda v: (
                len(v[0]["value"]["keys"])
                if flat_graphic and key["box"][3] > frames[0].shape[0] * 0.07
                else 0,
                _overlap(v[1]["box"], key["box"]),
            ),
        )
        if previous["t"] == key["t"]:
            if _reading_size(key["text"]) >= _reading_size(previous["text"]):
                previous.update(key)
        else:
            tr["value"]["keys"].append(dict(key, box=key["box"].copy()))
            tr["value"]["keys"].sort(key=lambda k: k["t"])
            tr["t0"], tr["t1"] = (
                tr["value"]["keys"][0]["t"],
                tr["value"]["keys"][-1]["t"],
            )
            tr["evidence"]["frames"] = [k["t"] for k in tr["value"]["keys"]]
            tr["evidence"]["metric"]["samples"] = len(tr["value"]["keys"])
    _line_consensus(coarse, frames, times)

    # Refine each distinct line once, at a DIFFERENT sample. This both restores
    # sparse-page omissions and independently verifies the reading. Repeated
    # discoveries share that work rather than starting another OCR process.
    seeds: list[tuple[JSON, list[int]]] = []
    confirmation_tiles = []
    for key in sorted(found, key=lambda k: len(k["text"]), reverse=True):
        box = key["box"]
        i = times.index(key["t"])
        if box[2] > frames[i].shape[1] * 0.9 or (
            "number" in key
            and any(
                tr["value"]["type"] == "counter"
                and _overlap(box, tr["value"]["box"]) > 0.5
                for tr in coarse
            )
        ):
            continue
        if any(
            _overlap(box, old["box"]) > 0.7
            and _area_ratio(box, old["box"]) > 0.7
            and pose(times.index(old["t"]), i, old["box"]) is not None
            for old, j in seeds
        ):
            continue
        matched = [
            j
            for j in range(len(frames))
            if times[j] in scheduled_times and pose(i, j, box) is not None
        ]
        if len(matched) < 2:
            matched += [
                j
                for j in range(len(frames))
                if times[j] not in scheduled_times
                and abs(times[j] - times[i]) <= 0.3
                and pose(i, j, box) is not None
            ]
            matched.sort()
        scheduled = [j for j in matched if times[j] in scheduled_times]
        if len(scheduled) >= 2:
            matched = scheduled
        observed = None
        j = next((j for j in matched if j != i), -1)
        if j >= 0:
            observed = pose(i, j, box)
        else:
            for neighbour in (i + 1, i - 1):
                if 0 <= neighbour < len(frames):
                    observed = proposal(i, neighbour, box)
                    if observed is not None and not in_photo(neighbour, observed):
                        j = neighbour
                        matched = sorted(set(matched + [j]))
                        break
        if observed is None and extra_samples:
            # A short or kinetic line need not retain an identical ink mask.
            # Reread its envelope at a distinct in-shot instant; only matching
            # text and measured boxes below can turn this proposal into keys.
            j = min(
                (
                    j
                    for j in range(len(times))
                    if times[j] in extra_samples
                    and 0 < abs(times[j] - key["t"]) <= 0.3
                    and not inside_screen(j, box)
                    and not in_photo(j, box)
                ),
                key=lambda j: abs(times[j] - key["t"]),
                default=-1,
            )
            if j >= 0:
                observed = box.copy()
                matched = sorted(set(matched + [j]))
        if observed is None:
            continue
        crop = (
            line_crop(frames[j], observed, expand_only=photographic is False)
            if box[3] < frames[j].shape[0] * 0.07
            else [max(0, box[0] - 8), max(0, box[1] - 6), box[2] + 16, box[3] + 12]
        )
        x, y, w, h = crop
        confirmation_tiles.append((j, x, y, frames[j][y : y + h, x : x + w]))
        seeds.append((key, matched))
    confirmations = pages(confirmation_tiles, _BASE_SOURCE_OCR_CALL_CAP - calls, psm=6)
    full = []
    for key, matched in seeds:
        candidates = [
            k
            for k in confirmations
            if k["t"] != key["t"]
            and _overlap(
                pose(times.index(key["t"]), times.index(k["t"]), key["box"])
                or key["box"],
                k["box"],
            )
            > 0.5
            and (
                SequenceMatcher(
                    None, key["text"].casefold(), k["text"].casefold()
                ).ratio()
                >= 0.7
                or (
                    len(re.sub(r"\W", "", key["text"])) >= 4
                    and re.sub(r"\W", "", key["text"].casefold())
                    in re.sub(r"\W", "", k["text"].casefold())
                )
            )
        ]
        if not candidates:
            continue
        best = max(
            [key] + candidates,
            key=lambda k: (_reading_size(k["text"]), k["confidence"]),
        )
        if photographic is False and key["box"][3] > frames[0].shape[0] * 0.07:
            # A revealing title can settle into a different pose. Prefer the
            # independently read pose whose ink persists at scheduled samples.
            best = max(
                [key] + candidates,
                key=lambda k: (
                    _reading_size(k["text"]),
                    sum(
                        _same_ink(frames[times.index(k["t"])], frames[j], k["box"])
                        for j in range(len(times))
                        if times[j] in scheduled_times
                    ),
                    k["confidence"],
                ),
            )
            stable = [
                j
                for j in range(len(times))
                if times[j] in scheduled_times
                and pose(times.index(best["t"]), j, best["box"]) is not None
            ]
            matched = sorted(set(matched + stable))
        observations = {times.index(k["t"]): k for k in [key] + candidates}
        # A longer crop reading must also have persistent ink at both readings.
        complete = {j: pose(times.index(best["t"]), j, best["box"]) for j in matched}
        runs: list[list[int]] = []
        for j in matched:
            if not runs or times[j] - times[runs[-1][-1]] > 0.55:
                runs.append([])
            runs[-1].append(j)
        for run in runs:
            if len(run) < 2:
                continue
            keys = []
            for j in run:
                observed = complete[j]
                reading = best if observed is not None else observations.get(j, key)
                if observed is None:
                    observed = (
                        reading["box"].copy()
                        if reading["t"] == times[j]
                        else pose(times.index(reading["t"]), j, reading["box"])
                    )
                if observed is None:
                    continue
                keys.append(dict(reading, t=times[j], box=observed))
            if len(keys) < 2:
                continue
            full.append(
                _finding(
                    "text",
                    keys[0]["t"],
                    keys[-1]["t"],
                    dict(type="text", box=best["box"].copy(), keys=keys),
                    "source-resolution confirmed line discovery; independent second-sample OCR; contiguous core ink",
                    [k["t"] for k in keys],
                    dict(samples=len(keys)),
                    best["confidence"],
                    [
                        "Native OCR is bounded to eight page calls per shot, each changed-band page at most two million pixels; excess candidate bands can be missed.",
                        "Independent readings require similarity >=0.70 and box containment >=0.50; ink IoU >=0.90 measures contiguous lifetime at 2fps.",
                    ],
                )
            )
    full = _join_line_observations(full)
    for tr in coarse:
        replacements = [
            v
            for v in full
            if _overlap(tr["value"]["box"], v["value"]["box"]) > 0.5
            and tr["t0"] <= v["t1"]
            and v["t0"] <= tr["t1"]
            and 0.6 <= tr["value"]["box"][3] / max(1, v["value"]["box"][3]) <= 1.7
        ]
        if tr["value"]["type"] == "counter" or not replacements:
            continue
        target = replacements[0]
        merged: dict[float, JSON] = {}
        for key in tr["value"]["keys"] + target["value"]["keys"]:
            if key["t"] not in merged or (len(key["text"]), key["confidence"]) > (
                len(merged[key["t"]]["text"]),
                merged[key["t"]]["confidence"],
            ):
                merged[key["t"]] = key
        target["value"]["keys"] = [merged[t] for t in sorted(merged)]
        target["t0"], target["t1"] = min(merged), max(merged)
        target["evidence"]["frames"] = sorted(merged)
        target["evidence"]["metric"]["samples"] = len(merged)
        tr["value"]["keys"] = []
    coarse = [tr for tr in coarse if tr["value"]["keys"]]
    full = _join_line_observations(full)
    _line_consensus(full, frames, times)
    result = _join_line_observations(
        coarse + _small_word_labels(full, frames[0].shape[0])
    )
    continued_hud_rows: list[JSON] = []
    if flat_graphic and calls < SOURCE_OCR_CALL_CAP:
        small_tracks = [
            tr
            for tr in result
            if max(k["box"][3] for k in tr["value"]["keys"])
            <= frames[0].shape[0] * 0.065
        ]
        continuation_seeds = small_tracks + [
            _finding(
                "text",
                key["t"],
                key["t"],
                dict(
                    type="counter" if key["text"].isdigit() else "text",
                    box=key["box"].copy(),
                    keys=[key],
                ),
                "source discovery with independent continuation",
                [key["t"]],
                dict(samples=1),
                key["confidence"],
                [],
            )
            for key in found
            if key["box"][3] <= frames[0].shape[0] * 0.065
            and not any(
                abs(k["t"] - key["t"]) <= 0.55
                and _overlap(k["box"], key["box"]) > 0.5
                and key["text"].casefold() in k["text"].casefold()
                for tr in result
                for k in tr["value"]["keys"]
            )
        ]
        # A clipped token inside an independently read full line is not an
        # additional HUD label (notably a title year or a label's leading count).
        hud_observations = found + [k for tr in result for k in tr["value"]["keys"]]
        continuation_seeds = [
            tr
            for tr in continuation_seeds
            if not all(
                any(
                    q["t"] == k["t"]
                    and len(q["text"]) > len(k["text"])
                    and k["text"].casefold() in q["text"].casefold()
                    and _overlap(k["box"], q["box"]) > 0.8
                    and _area_ratio(k["box"], q["box"]) < 0.6
                    for q in hud_observations
                )
                for k in tr["value"]["keys"]
            )
        ]
        continuation_seeds = [
            tr
            for tr in continuation_seeds
            if len(tr["value"]["keys"]) > 1
            or tr["value"]["keys"][0]["text"].isdigit()
            or any(
                q["t"] != tr["t0"]
                and abs(q["box"][0] - tr["value"]["keys"][0]["box"][0])
                < 2 * q["box"][3]
                and SequenceMatcher(
                    None,
                    q["text"].casefold(),
                    tr["value"]["keys"][0]["text"].casefold(),
                ).ratio()
                >= 0.85
                for q in hud_observations
            )
        ]
        continuation_seeds = _join_line_observations(continuation_seeds)
        continued_hud_rows = found
        continued = _continue_text_tracks(
            frames,
            times,
            continuation_seeds,
            lambda tiles, budget, psm: pages(tiles, budget, psm, isolated=True),
            1,
            scheduled_times=scheduled_times,
        )
        result = [tr for tr in result if tr not in small_tracks] + continued
    for fragment in list(result):
        if (
            fragment["value"]["type"] == "counter"
            or len(fragment["value"]["keys"]) != 1
        ):
            continue
        key = fragment["value"]["keys"][0]
        candidate = next(
            (
                tr
                for tr in result
                if tr is not fragment
                and tr["value"]["type"] != "counter"
                and len(tr["value"]["keys"]) > 1
                and tr["t0"] < key["t"] < tr["t1"]
                and all(k["t"] != key["t"] for k in tr["value"]["keys"])
                and any(
                    _overlap(k["box"], key["box"]) > 0.7
                    and 0.65 <= k["box"][3] / key["box"][3] <= 1.6
                    and np.linalg.norm(np.array(k["colour"]) - key["colour"]) < 40
                    for k in tr["value"]["keys"]
                )
            ),
            None,
        )
        if candidate is not None:
            candidate["value"]["keys"].append(key)
            candidate["value"]["keys"].sort(key=lambda k: k["t"])
            fragment["value"]["keys"] = []
    bounded = []
    width = frames[0].shape[1]
    for tr in result:
        keys = [
            k
            for k in tr["value"]["keys"]
            if not (
                k["box"][2] > 0.75 * width
                and (k["box"][0] <= 1 or k["box"][0] + k["box"][2] >= width - 1)
            )
        ]
        if len(keys) < 2:
            continue
        tr["value"]["keys"] = keys
        tr["t0"], tr["t1"] = keys[0]["t"], keys[-1]["t"]
        tr["evidence"]["frames"] = [k["t"] for k in keys]
        tr["evidence"]["metric"]["samples"] = len(keys)
        left = min(k["box"][0] for k in keys)
        top = min(k["box"][1] for k in keys)
        tr["value"]["box"] = [
            left,
            top,
            max(k["box"][0] + k["box"][2] for k in keys) - left,
            max(k["box"][1] + k["box"][3] for k in keys) - top,
        ]
        bounded.append(tr)
    result = []
    for tr in bounded:
        box = tr["value"]["box"]
        norm = max(
            (re.sub(r"\W", "", k["text"].casefold()) for k in tr["value"]["keys"]),
            key=len,
        )
        cropped_copy = any(
            other is not tr
            and other["t0"] <= tr["t0"]
            and tr["t1"] <= other["t1"]
            and 0.65 < box[3] / max(1, other["value"]["box"][3]) < 0.9
            and abs(box[0] - other["value"]["box"][0]) < box[3] * 0.3
            and abs(box[2] - other["value"]["box"][2]) < box[2] * 0.12
            and box[3] < abs(box[1] - other["value"]["box"][1]) < box[3] * 2
            and max(
                SequenceMatcher(
                    None, norm, re.sub(r"\W", "", k["text"].casefold())
                ).ratio()
                for k in other["value"]["keys"]
            )
            >= 0.5
            for other in bounded
        )
        covered_fragment = any(
            other is not tr
            and other["t0"] <= tr["t0"]
            and tr["t1"] <= other["t1"]
            and _overlap(box, other["value"]["box"]) > 0.8
            and _area_ratio(box, other["value"]["box"]) < 0.75
            and 0.6 < box[3] / max(1, other["value"]["box"][3]) < 1.7
            and len(norm) >= 3
            and any(
                norm in re.sub(r"\W", "", k["text"].casefold())
                for k in other["value"]["keys"]
            )
            for other in bounded
        )
        if not cropped_copy and not covered_fragment:
            result.append(tr)
    # Reclassify perspective graph captures without changing the discovery
    # atlas or displacing existing lines from its bounded page budget.
    graph_regions: dict[int, list[int] | None] = {}

    def graph_region(i: int) -> list[int] | None:
        if i not in graph_regions:
            graph_regions[i] = screen_region(i) or _screen_content_region(frames[i])
        return graph_regions[i]

    retained = []
    obscured = set()
    for tr in result:
        rejected = [
            times.index(k["t"])
            for k in tr["value"]["keys"]
            if _inside_screen(
                frames[times.index(k["t"])], k["box"], graph_region(times.index(k["t"]))
            )
        ]
        if rejected:
            obscured.update(rejected)
        else:
            retained.append(tr)
    if obscured and calls < _BASE_SOURCE_OCR_CALL_CAP:
        caption_tiles = []
        for i in sorted(obscured):
            frame = frames[i]
            high = frame.max(axis=2)
            low = frame.min(axis=2)
            saturated = ((high - low) > 60).astype(np.uint8)
            # Thin graph curves can touch a pill and give their connected
            # component a full-height box. Remove those strokes first.
            edge = max(3, round(frame.shape[0] * 0.01))
            saturated = cv2.morphologyEx(
                saturated, cv2.MORPH_OPEN, np.ones((edge, edge), np.uint8)
            )
            _, _, components, _ = cv2.connectedComponentsWithStats(saturated)
            for component in components[1:]:
                x, y, w, h, area = map(int, component)
                box = [x, y, w, h]
                if h >= frame.shape[0] * 0.02 and w >= h * 1.5 and area >= w * h * 0.5:
                    # Stay inside the opaque fill: its rounded edge and the
                    # graph behind it must not enter the text threshold.
                    inset = max(2, h // 4)
                    x, y, w, h = x + inset, y + inset, w - 2 * inset, h - 2 * inset
                    caption_tiles.append((i, x, y, frame[y : y + h, x : x + w]))
        readings = pages(caption_tiles, _BASE_SOURCE_OCR_CALL_CAP - calls, psm=6)
        captions = []
        for key in readings:
            captions.append(
                _finding(
                    "text",
                    key["t"],
                    key["t"],
                    dict(type="text", box=key["box"].copy(), keys=[key]),
                    "independent caption reads above classified screen content",
                    [key["t"]],
                    dict(samples=1),
                    key["confidence"],
                    [],
                )
            )
        retained.extend(
            tr
            for tr in _join_line_observations(captions)
            if len(tr["value"]["keys"]) > 1
        )
    result = _merge_concurrent_text(retained)
    if supplement_seeds and photographic is False:
        result, used = _supplement_large_texts(
            frames,
            times,
            supplement_seeds,
            result,
            scratch,
            min(2, SOURCE_OCR_CALL_CAP - calls),
            flat_graphic,
        )
        calls += used
    if extra_samples and calls < SOURCE_OCR_CALL_CAP:
        caption_seeds: list[JSON] = []
        caption_tiles = []
        for key in found:
            i = times.index(key["t"])
            if (
                len(key["text"].split()) < 2
                or key["t"] - times[0] > 0.3
                or not furniture(i, key["box"])
                or any(
                    k["text"].casefold() == key["text"].casefold()
                    and _overlap(k["box"], key["box"]) > 0.5
                    for tr in result
                    for k in tr["value"]["keys"]
                )
            ):
                continue
            if any(_overlap(key["box"], k["box"]) > 0.8 for k in caption_seeds):
                continue
            j = min(
                (
                    n
                    for n in range(len(times))
                    if times[n] in extra_samples and 0 < abs(times[n] - key["t"]) <= 0.3
                ),
                key=lambda n: abs(times[n] - key["t"]),
                default=-1,
            )
            if j < 0:
                continue
            x, y, w, h = line_crop(frames[j], key["box"], expand_only=True)
            caption_seeds.append(key)
            caption_tiles.append((j, x, y, frames[j][y : y + h, x : x + w]))
            for n in range(i + 1, len(times)):
                if times[n] in scheduled_times and 0 < times[n] - key["t"] <= 0.55:
                    x, y, w, h = line_crop(frames[n], key["box"], expand_only=True)
                    caption_tiles.append((n, x, y, frames[n][y : y + h, x : x + w]))
        confirmations = pages(caption_tiles, min(1, SOURCE_OCR_CALL_CAP - calls), psm=6)
        for seed in caption_seeds:
            agreeing = [
                k
                for k in confirmations
                if k["t"] != seed["t"]
                and _overlap(k["box"], seed["box"]) > 0.5
                and k["text"].casefold() == seed["text"].casefold()
            ]
            if agreeing:
                keys = sorted([seed] + agreeing, key=lambda k: k["t"])
                result.append(
                    _finding(
                        "text",
                        keys[0]["t"],
                        keys[-1]["t"],
                        dict(type="text", box=seed["box"].copy(), keys=keys),
                        "independent in-shot caption confirmation",
                        [k["t"] for k in keys],
                        dict(samples=len(keys)),
                        seed["confidence"],
                        [],
                    )
                )
    if flat_graphic:
        result = _merge_concurrent_text(result)
        # A stacked HUD first read as separate words must use those words'
        # same-frame bounds, rather than a full block copied from another pose.
        for track in result if continued_hud_rows else []:
            for key in track["value"]["keys"]:
                words = set(key["text"].casefold().split())
                if len(words) < 3:
                    continue
                rows = [
                    row
                    for row in continued_hud_rows
                    if row["t"] == key["t"]
                    and row["text"].casefold() in words
                    and row["box"][3] < key["box"][3] * 0.6
                    and abs(row["box"][0] - key["box"][0]) < key["box"][2]
                ]
                if {row["text"].casefold() for row in rows} != words:
                    continue
                left = min(row["box"][0] for row in rows)
                top = min(row["box"][1] for row in rows)
                key["box"] = [
                    left,
                    top,
                    max(row["box"][0] + row["box"][2] for row in rows) - left,
                    max(row["box"][1] + row["box"][3] for row in rows) - top,
                ]

    if flat_graphic and extra_samples:
        for track in result:
            keys = track["value"]["keys"]
            height = max(k["box"][3] for k in keys)
            if not (frames[0].shape[0] * 0.065 < height <= frames[0].shape[0] * 0.08):
                continue
            # Confirmed medium-size lines share the existing in-between
            # samples. Measure their pale glyph bounds, including gentle scale
            # changes that invalidate a tight template's ink polarity.
            added = []
            for t, frame in sorted(extra_samples.items()):
                if not keys[0]["t"] < t < keys[-1]["t"] or any(
                    k["t"] == t for k in keys
                ):
                    continue
                key = min(keys, key=lambda k: abs(k["t"] - t))
                if min(key["colour"]) < 180 or key["box"][2] < 4 * height:
                    continue
                x, y, w, h = key["box"]
                left, top = max(0, x - 12), max(0, y - 12)
                ink = cv2.inRange(
                    frame[top : y + h + 12, left : x + w + 12],
                    (180, 180, 180),
                    (255, 255, 255),
                )
                bx, by, bw, bh = cv2.boundingRect(ink)
                if not (0.9 <= bw / w <= 1.1 and 0.9 <= bh / h <= 1.1):
                    continue
                reference = cv2.inRange(
                    frames[times.index(key["t"])][y : y + h, x : x + w],
                    (180, 180, 180),
                    (255, 255, 255),
                )
                rx, ry, rw, rh = cv2.boundingRect(reference)
                if not rw or not rh:
                    continue
                first = (
                    cv2.resize(
                        reference[ry : ry + rh, rx : rx + rw],
                        (bw, bh),
                        interpolation=cv2.INTER_NEAREST,
                    )
                    > 0
                )
                second = ink[by : by + bh, bx : bx + bw] > 0
                if (
                    float(np.count_nonzero(first & second))
                    / max(1, int(np.count_nonzero(first | second)))
                    < 0.8
                ):
                    continue
                added.append(dict(key, t=t, box=[left + bx, top + by, bw, bh]))
            if added:
                track["value"]["keys"] = sorted(keys + added, key=lambda k: k["t"])
                track["evidence"]["frames"] = [k["t"] for k in track["value"]["keys"]]
                track["evidence"]["metric"]["samples"] = len(track["value"]["keys"])
    if graphic_panels and calls < SOURCE_OCR_CALL_CAP:
        calls += _panel_text_consensus(
            frames,
            times,
            result,
            scratch,
            min(2, SOURCE_OCR_CALL_CAP - calls),
            found + source_observations,
        )
    result = [
        track
        for track in result
        if any(
            _line_has_endpoints(frames[times.index(key["t"])], key["box"])
            for key in track["value"]["keys"]
        )
    ]
    _rescale(result, 1 / factor)
    return result


def _size_segments(keys: list[JSON]) -> list[JSON]:
    """Fit stationary and changing size phases without averaging away onset."""
    if len(keys) < 2:
        return []
    times = np.array([k["t"] for k in keys])
    boxes = np.array([k["box"] for k in keys], dtype=float)
    changing = np.any(np.diff(boxes[:, 2:], axis=0) != 0, axis=1)
    boundaries = (
        [0]
        + [i for i in range(1, len(changing)) if changing[i] != changing[i - 1]]
        + [len(keys) - 1]
    )
    result = []
    for a, b in zip(boundaries, boundaries[1:]):
        t = times[a : b + 1] - times[a]
        design = np.column_stack([np.ones(len(t)), t])
        regression: Any = np.linalg.lstsq(design, boxes[a : b + 1], rcond=None)
        coeff = regression[0]
        result.append(
            dict(
                t0=float(times[a]),
                t1=float(times[b]),
                velocity_px_s=coeff[1].tolist(),
                residual_px=float(
                    np.sqrt(np.mean((design @ coeff - boxes[a : b + 1]) ** 2))
                ),
            )
        )
    return result


def _merge_strokes(tracks: list[JSON]) -> list[JSON]:
    """Join colour-consistent fragments whose reveal envelopes touch."""

    def envelope(track: JSON) -> list[int]:
        boxes = np.array([k["box"] for k in track["value"]["keys"]])
        lo = boxes[:, :2].min(axis=0)
        hi = (boxes[:, :2] + boxes[:, 2:]).max(axis=0)
        return [int(lo[0]), int(lo[1]), int(hi[0] - lo[0]), int(hi[1] - lo[1])]

    result: list[JSON] = []
    for track in tracks:
        if track["kind"] != "sprite":
            result.append(track)
            continue
        pending = track
        changed = True
        while changed:
            changed = False
            a = envelope(pending)
            for i, other in enumerate(result):
                if other["kind"] != "sprite":
                    continue
                if (
                    np.linalg.norm(
                        np.array(other["value"]["colour"]) - pending["value"]["colour"]
                    )
                    > 75
                ):
                    continue
                b = envelope(other)

                def touching(first: list[int], second: list[int]) -> bool:
                    return (
                        _overlap(
                            [first[0] - 4, first[1] - 4, first[2] + 8, first[3] + 8],
                            [
                                second[0] - 4,
                                second[1] - 4,
                                second[2] + 8,
                                second[3] + 8,
                            ],
                        )
                        > 0
                    )

                if not touching(a, b):
                    continue
                # Trajectories crossing at different times do not prove identity.
                # Adjacent frames may split an antialiased reveal into fragments.
                other_boxes = {k["t"]: k["box"] for k in other["value"]["keys"]}
                other_times = sorted(other_boxes)
                coexist = False
                for key in pending["value"]["keys"]:
                    j = int(np.searchsorted(other_times, key["t"]))
                    if any(
                        0 <= k < len(other_times)
                        and abs(other_times[k] - key["t"]) <= 0.1
                        and touching(key["box"], other_boxes[other_times[k]])
                        for k in (j - 1, j)
                    ):
                        coexist = True
                        break
                if not coexist:
                    continue
                merged: dict[float, list[int]] = {}
                for key in other["value"]["keys"] + pending["value"]["keys"]:
                    t, box = key["t"], key["box"]
                    if t in merged:
                        old = merged[t]
                        left, top = min(old[0], box[0]), min(old[1], box[1])
                        merged[t] = [
                            left,
                            top,
                            max(old[0] + old[2], box[0] + box[2]) - left,
                            max(old[1] + old[3], box[1] + box[3]) - top,
                        ]
                    else:
                        merged[t] = box
                pending["value"]["keys"] = [
                    dict(t=t, box=box) for t, box in sorted(merged.items())
                ]
                pending["t0"] = min(pending["t0"], other["t0"])
                pending["t1"] = max(pending["t1"], other["t1"])
                pending["evidence"]["frames"] = sorted(merged)
                result.pop(i)
                changed = True
                break
        result.append(pending)
    return result


def _rigid_sprite(
    track: JSON,
    frames: list[np.ndarray],
    times: list[float],
    *,
    all_poses: bool = False,
) -> bool:
    """A textured asset must preserve its pixels after box alignment.

    Check the near-complete reveal at native resolution up to 96px. An RMS
    Accept RMS <=8 display levels, or spatial correlation >=0.9 when
    antialiasing/exposure changes preserve the asset's structure.
    """
    keys = track["value"]["keys"]
    if all_poses:
        aspects = [k["box"][2] / max(1, k["box"][3]) for k in keys]
        if max(aspects) > 2 * min(aspects):
            # Low-contrast background fragments can pass pixel RMS despite
            # jumping between a tall sliver and an unrelated short patch.
            return False
    area = max(k["box"][2] * k["box"][3] for k in keys)
    complete = (
        keys
        if all_poses
        else [k for k in keys if k["box"][2] * k["box"][3] >= area * 0.8]
    )
    if len(complete) < 3 or complete[-1]["t"] - complete[0]["t"] < 0.2:
        return False
    selected = [
        complete[i]
        for i in np.unique(
            np.linspace(0, len(complete) - 1, min(12, len(complete)), dtype=int)
        )
    ]
    width, height = selected[-1]["box"][2:]
    patches = []
    by_time = {t: f for t, f in zip(times, frames)}
    for key in selected:
        x, y, w, h = key["box"]
        patch = by_time[key["t"]][y : y + h, x : x + w]
        patches.append(
            cv2.resize(patch, (min(96, width), min(96, height))).astype(float)
        )
    pixels = np.stack(patches)
    reference = np.median(pixels, axis=0)
    residual = float(np.sqrt(np.mean((pixels - reference) ** 2)))
    if residual <= 8:
        return True
    ref = reference - reference.mean(axis=(0, 1))
    correlations = []
    for patch in pixels:
        observed = patch - patch.mean(axis=(0, 1))
        denominator = float(np.linalg.norm(ref) * np.linalg.norm(observed))
        correlations.append(float(np.sum(ref * observed)) / max(denominator, 1e-9))
    return bool((min(correlations) if all_poses else np.median(correlations)) >= 0.9)


class _ColourIndex:
    """Index exact RGB values once; bound labelling work by selected pixels.

    For A pixels, construction costs O(A log A). A query examines at most
    eight RGB buckets (each with at most 4096 distinct integer colours) plus P matching pixels. Labelling costs
    O(P log P), independent of A.
    Occupied 16px tiles pack into at most 289P pixels with zero separators.
    Prefer a direct crop when its area is <= twice that packed buffer (578P
    maximum); otherwise label the packed buffer and join tile boundaries. Thus seeds never trigger O(seeds * A) colour
    comparisons or connected-component passes. Exact <8 tolerance is preserved,
    including half-integer medians and floating background-model colours.
    """

    def __init__(self, frame: np.ndarray, allowed: np.ndarray):
        self.h, self.w = frame.shape[:2]
        self.frame = frame
        pixels = frame.reshape(-1, 3)
        if frame.dtype == np.uint8:
            packed = pixels.astype(np.int32) @ np.array([65536, 256, 1], np.int32)
            values, inverse, counts = np.unique(
                packed, return_inverse=True, return_counts=True
            )
            colours = np.column_stack(
                (values // 65536, values // 256 % 256, values % 256)
            )
        else:
            colours, inverse, counts = np.unique(
                pixels, axis=0, return_inverse=True, return_counts=True
            )
        self.colours = colours
        self.counts = counts
        bins = (colours // 16).astype(np.int32)
        bucket = bins @ np.array([256, 16, 1], np.int32)
        self.bucket_order = np.argsort(bucket, kind="stable")
        self.bucket_ends = np.r_[0, np.cumsum(np.bincount(bucket, minlength=4096))]
        self.order = np.argsort(inverse, kind="stable")
        self.ends = np.r_[0, np.cumsum(counts)]
        self.allowed = allowed.ravel()
        self.cache: dict[bytes, np.ndarray] = {}
        self.cached_pixels = 0
        self.cached_region_pixels = 0
        self.region_cache: dict[bytes, tuple[np.ndarray, np.ndarray, np.ndarray]] = {}

    def _matches(self, colour: np.ndarray) -> np.ndarray:
        """Find matching unique RGB values without scanning frame pixels."""
        lower = np.maximum(0, np.floor((colour - 8) / 16).astype(int))
        upper = np.minimum(15, np.floor((colour + 8) / 16).astype(int))
        candidates = []
        for r in range(lower[0], upper[0] + 1):
            for g in range(lower[1], upper[1] + 1):
                for b in range(lower[2], upper[2] + 1):
                    bucket = r * 256 + g * 16 + b
                    candidates.append(
                        self.bucket_order[
                            self.bucket_ends[bucket] : self.bucket_ends[bucket + 1]
                        ]
                    )
        near = np.concatenate(candidates) if candidates else np.empty(0, np.int64)
        return near[np.max(np.abs(self.colours[near] - colour), axis=1) < 8]

    def count(self, colour: np.ndarray) -> int:
        """Count support from the histogram, without materialising background pixels."""
        return int(self.counts[self._matches(colour)].sum())

    def pixels(self, colour: np.ndarray) -> np.ndarray:
        """Return exact full-frame selection as sorted flat pixel indices."""
        matches = self._matches(colour)
        return self._pixels_for(matches, matches.tobytes())

    def _pixels_for(self, matches: np.ndarray, key: bytes) -> np.ndarray:
        """Share identical selections even when their seed medians differ."""
        if key not in self.cache:
            pieces = [self.order[self.ends[i] : self.ends[i + 1]] for i in matches]
            ids = np.sort(np.concatenate(pieces)) if pieces else np.empty(0, np.int64)
            # Each cache holds <=4 frame-equivalents of selected pixels and
            # <=256 entries, so storage never grows with the number of seeds.
            while self.cache and (
                len(self.cache) >= 256
                or self.cached_pixels + len(ids) > 4 * self.h * self.w
            ):
                self.cached_pixels -= len(self.cache.pop(next(iter(self.cache))))
            self.cache[key] = ids
            self.cached_pixels += len(ids)
        return self.cache[key]

    def regions(self, colour: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Return selected ids, their component labels, and OpenCV-shaped stats."""
        matches = self._matches(colour)
        key = matches.tobytes()
        if key in self.region_cache:
            return self.region_cache[key]
        ids = self._pixels_for(matches, key)
        ids = ids[self.allowed[ids]]
        if not len(ids):
            return ids, np.empty(0, np.int32), np.zeros((1, 5), np.int32)
        yy, xx = np.divmod(ids, self.w)
        x, y = int(xx.min()), int(yy.min())
        width, height = int(xx.max()) - x + 1, int(yy.max()) - y + 1
        direct = width * height <= 4 * len(ids)
        tiles: np.ndarray = np.empty(0, np.int64)
        slots: np.ndarray = np.empty(0, np.int64)
        if not direct:
            tile = (yy // 16) * ((self.w + 15) // 16) + xx // 16
            tiles, slots = np.unique(tile, return_inverse=True)
            direct = width * height <= 2 * 289 * len(tiles)
        if direct:
            crop: np.ndarray = np.zeros((height, width), np.uint8)
            crop[yy - y, xx - x] = 1
            _, dense, stats, _ = cv2.connectedComponentsWithStats(crop)
            labels = dense[yy - y, xx - x]
            stats[1:, 0] += x
            stats[1:, 1] += y
        else:
            # Pack occupied tiles, never their intervening empty frame area.
            packed_y, packed_x = slots * 17 + yy % 16, xx % 16
            canvas: np.ndarray = np.zeros((len(tiles) * 17, 17), np.uint8)
            canvas[packed_y, packed_x] = 1
            n, dense = cv2.connectedComponents(canvas)
            labels = dense[packed_y, packed_x]
            parent: np.ndarray = np.arange(n, dtype=np.int32)
            # Only real tile-boundary neighbours need union operations; all
            # within-tile connectivity was already labelled in compiled code.
            for dx, dy in ((1, 0), (-1, 1), (0, 1), (1, 1)):
                crosses = ((xx + dx) // 16 != xx // 16) | ((yy + dy) // 16 != yy // 16)
                positions = np.flatnonzero(
                    crosses & (xx + dx >= 0) & (xx + dx < self.w)
                )
                neighbours = ids[positions] + dy * self.w + dx
                at: np.ndarray = np.asarray(np.searchsorted(ids, neighbours))
                valid = at < len(ids)
                positions, at, neighbours = (
                    positions[valid],
                    at[valid],
                    neighbours[valid],
                )
                valid = ids[at] == neighbours
                pairs = np.unique(
                    np.column_stack((labels[positions[valid]], labels[at[valid]])),
                    axis=0,
                )
                for left, right in pairs:
                    while parent[left] != left:
                        parent[left] = parent[parent[left]]
                        left = parent[left]
                    while parent[right] != right:
                        parent[right] = parent[parent[right]]
                        right = parent[right]
                    parent[right] = left
            while np.any(parent != parent[parent]):
                parent = parent[parent]
            groups, labels = np.unique(parent[labels], return_inverse=True)
            labels += 1
            stats = np.zeros((len(groups) + 1, 5), np.int32)
            stats[:, :2] = [self.w, self.h]
            np.minimum.at(stats[:, 0], labels, xx)
            np.minimum.at(stats[:, 1], labels, yy)
            np.maximum.at(stats[:, 2], labels, xx)
            np.maximum.at(stats[:, 3], labels, yy)
            stats[1:, 2:4] -= stats[1:, :2] - 1
            stats[:, 4] = np.bincount(labels, minlength=len(stats))
        result = self._ordered(ids, labels, stats)
        while self.region_cache and (
            len(self.region_cache) >= 256
            or self.cached_region_pixels + len(ids) > 4 * self.h * self.w
        ):
            self.cached_region_pixels -= len(
                self.region_cache.pop(next(iter(self.region_cache)))[0]
            )
        self.region_cache[key] = result
        self.cached_region_pixels += len(ids)
        return result

    def _ordered(
        self, ids: np.ndarray, labels: np.ndarray, stats: np.ndarray
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Retain global OpenCV tie breaking after local labelling."""
        yy, xx = np.divmod(ids, self.w)
        blocks = (yy // 2) * ((self.w + 1) // 2) + xx // 2
        first_block: np.ndarray = np.full(len(stats), self.h * self.w, np.int64)
        np.minimum.at(first_block, labels, blocks)
        order = np.argsort(first_block[1:]) + 1
        remap: np.ndarray = np.zeros(len(stats), np.int32)
        remap[order] = np.arange(1, len(stats))
        return ids, remap[labels], stats[np.r_[0, order]]

    def overlapping(
        self, colour: np.ndarray, box: list[int]
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Recover every component whose bounding box can overlap a prior box.

        A connected component projects to an unbroken interval on each axis.
        Therefore any overlapping box has colour pixels in both the vertical
        and horizontal stripe through the prior box, even for a hollow ring.
        Query the smaller stripe and complete only its touched components.
        """
        bx, by, bw, bh = box
        # On small palettes, many tracks share exactly the same selection;
        # one globally cached result is cheaper than repeated local queries.
        # Rich photographic palettes use the prior-box stripe instead. These
        # are equivalent component queries, not different detection rules.
        if len(self.colours) <= 4096 or (
            bx == by == 0 and bw == self.w and bh == self.h
        ):
            return self.regions(colour)
        matches = self._matches(colour)
        key = matches.tobytes()
        if key in self.region_cache:
            return self.region_cache[key]
        ids = self._pixels_for(matches, key)
        ids = ids[self.allowed[ids]]
        yy, xx = np.divmod(ids, self.w)
        vertical = ids[(xx >= bx) & (xx < bx + bw)]
        horizontal = ids[(yy >= by) & (yy < by + bh)]
        if not len(vertical) or not len(horizontal):
            return (
                np.empty(0, np.int64),
                np.empty(0, np.int32),
                np.zeros((1, 5), np.int32),
            )

        def bounds(seed: np.ndarray) -> list[int]:
            y, x = np.divmod(seed, self.w)
            return [int(x.min()), int(y.min()), int(np.ptp(x)) + 1, int(np.ptp(y)) + 1]

        vertical_box, horizontal_box = bounds(vertical), bounds(horizontal)
        if vertical_box[2] * vertical_box[3] <= horizontal_box[2] * horizontal_box[3]:
            return self.touching(colour, vertical, vertical_box)
        return self.touching(colour, horizontal, horizontal_box)

    def touching(
        self, colour: np.ndarray, seed: np.ndarray, box: list[int]
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Label near a seed, expanding only to complete touched components.

        For final crop area R and frame extent D, work is O(R log D),
        rather than an unconditional frame pass per seed. Distant colour
        matches cannot win the seed-overlap vote and need not be labelled.
        """
        key = self._matches(colour).tobytes()
        if key in self.region_cache:
            return self.region_cache[key]
        bx, by, bw, bh = box
        sy, sx = np.divmod(seed, self.w)
        # Pixels are uint8: strict floating limits become inclusive integer
        # limits exactly, including half-integer medians and RGB endpoints.
        lower = tuple(int(math.floor(float(v) - 8)) + 1 for v in colour)
        upper = tuple(int(math.ceil(float(v) + 8)) - 1 for v in colour)
        margin = 8
        while True:
            x, y = max(0, bx - margin), max(0, by - margin)
            right, bottom = min(self.w, bx + bw + margin), min(self.h, by + bh + margin)
            selected = (
                cv2.inRange(self.frame[y:bottom, x:right], lower, upper) > 0
            ) & self.allowed.reshape(self.h, self.w)[y:bottom, x:right]
            _, dense, stats, _ = cv2.connectedComponentsWithStats(
                selected.astype(np.uint8)
            )
            touched = np.unique(dense[sy - y, sx - x])
            touched = touched[touched > 0]
            borders = []
            if x:
                borders.append(dense[:, 0])
            if y:
                borders.append(dense[0, :])
            if right < self.w:
                borders.append(dense[:, -1])
            if bottom < self.h:
                borders.append(dense[-1, :])
            if borders and np.intersect1d(touched, np.concatenate(borders)).size:
                margin *= 2
                continue
            # Preserve the original global no-eligible-component fallback.
            if not np.any(stats[touched, 4] >= 4):
                return self.regions(colour)
            local = np.flatnonzero(selected)
            yy, xx = np.divmod(local, right - x)
            ids = (yy + y) * self.w + xx + x
            labels = dense.ravel()[local]
            stats[1:, 0] += x
            stats[1:, 1] += y
            return self._ordered(ids, labels, stats)


def _area_ratio(a: list[int], b: list[int]) -> float:
    """Distinguish a nested fill from a similar-colour duplicate primitive."""
    first, second = a[2] * a[3], b[2] * b[3]
    return min(first, second) / max(1, first, second)


def _line_neighbour(a: list[int], b: list[int]) -> bool:
    """Fragments on the same baseline may have disjoint word boxes."""
    return (
        abs(a[1] + a[3] - b[1] - b[3]) <= max(3, min(a[3], b[3]) * 0.25)
        and 0.65 <= a[3] / max(1, b[3]) <= 1.6
        and max(a[0], b[0]) - min(a[0] + a[2], b[0] + b[2]) <= 2 * max(a[3], b[3])
    )


def _flat_geometry(
    frame: np.ndarray,
    box: list[int],
    colour: list[float],
    search_box: list[int] | None = None,
    shape_bounds: tuple[float, float, float, float] | None = None,
    box_only: bool = False,
) -> JSON:
    """Measure an external fill contour, its primitive and an optional dark stroke.

    RGB tolerance is 16/255 to include mild shading within an outlined fill. Geometry models must explain >=96% of silhouette
    pixels; other contours are polygons at 0.5% perimeter simplification.
    """
    x, y, w, h = box
    sx, sy, sw, sh = search_box or box
    pad = max(8, round(min(sw, sh) * 0.05))
    x0, y0 = max(0, sx - pad), max(0, sy - pad)
    tile = frame[
        y0 : min(frame.shape[0], sy + sh + pad), x0 : min(frame.shape[1], sx + sw + pad)
    ]
    lower = np.clip(np.floor(np.array(colour) - 16) + 1, 0, 255).astype(np.uint8)
    upper = np.clip(np.ceil(np.array(colour) + 16) - 1, 0, 255).astype(np.uint8)
    mask = cv2.inRange(tile, lower, upper)
    stats = None
    if search_box is None:
        _, labels = cv2.connectedComponents(mask)
    else:
        _, labels, stats, _ = cv2.connectedComponentsWithStats(mask)
    seed = labels[max(0, y - y0) : y - y0 + h, max(0, x - x0) : x - x0 + w]
    counts = np.bincount(seed.ravel())
    if len(counts) <= 1:
        counts = np.zeros(1, dtype=np.int64)
    counts[0] = 0
    if search_box is not None and stats is not None:
        counts = np.pad(counts, (0, max(0, len(stats) - len(counts))))
        border_labels = np.unique(
            np.concatenate((labels[0], labels[-1], labels[:, 0], labels[:, -1]))
        )
        eligible: np.ndarray = np.ones(len(stats), bool)
        eligible[border_labels] = False
        eligible &= (stats[:, 4] >= 32) & (np.min(stats[:, 2:4], axis=1) >= 4)
        if shape_bounds is not None:
            min_area, min_aspect, max_aspect, min_fill = shape_bounds
            areas: np.ndarray = stats[:, 2] * stats[:, 3]
            aspects: np.ndarray = stats[:, 2] / np.maximum(1, stats[:, 3])
            eligible &= (
                (areas >= min_area)
                & (aspects >= min_aspect)
                & (aspects <= max_aspect)
                & (stats[:, 4] / np.maximum(1, areas) >= min_fill)
            )
        candidates = np.flatnonzero(eligible)
        if not len(candidates):
            return dict(
                box=[] if search_box is not None else box,
                geometry=dict(type="rectangle"),
            )

        def affinity(label: int) -> tuple[float, float, float]:
            rx, ry, rw, rh = stats[label, :4]
            candidate = [int(rx + x0), int(ry + y0), int(rw), int(rh)]
            distance = math.hypot(
                candidate[0] + candidate[2] / 2 - x - w / 2,
                candidate[1] + candidate[3] / 2 - y - h / 2,
            )
            overlap = _overlap(box, candidate)
            ratio = _area_ratio(box, candidate)
            # Tiny glyphs inside the old box must not displace a shrinking fill.
            score = (
                overlap * ratio
                + 0.25 * ratio
                - 0.1 * distance / max(1, w, h, candidate[2], candidate[3])
            )
            return (score, overlap, -distance)

        chosen = max(map(int, candidates), key=affinity)
        counts[:] = 0
        counts[chosen] = 1
    if not np.any(counts):
        return dict(
            box=[] if search_box is not None else box, geometry=dict(type="rectangle")
        )
    label = int(np.argmax(counts))
    if box_only and stats is not None:
        bx, by, bw, bh = map(int, stats[label, :4])
        return dict(box=[x0 + bx, y0 + by, bw, bh])
    selected = (labels == label).astype(np.uint8)
    if box_only:
        bx, by, bw, bh = cv2.boundingRect(selected)
        return dict(box=[x0 + bx, y0 + by, bw, bh])
    contours, _ = cv2.findContours(selected, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not contours:
        return dict(
            box=[] if search_box is not None else box, geometry=dict(type="rectangle")
        )
    contour = max(contours, key=cv2.contourArea)
    bx, by, bw, bh = cv2.boundingRect(contour)
    silhouette = np.zeros(mask.shape, np.uint8)
    cv2.drawContours(silhouette, [contour], -1, 1, -1)
    # Sample four straight edge normals. A uniform dark run on at least three
    # sides is a stroke; one neighbouring shape must not become an outline.
    runs = []
    for px, py, dx, dy in (
        (bx + bw // 2, by, 0, -1),
        (bx + bw // 2, by + bh - 1, 0, 1),
        (bx, by + bh // 2, -1, 0),
        (bx + bw - 1, by + bh // 2, 1, 0),
    ):
        values = []
        for distance in range(1, pad):
            xx, yy = px + dx * distance, py + dy * distance
            if not (0 <= xx < tile.shape[1] and 0 <= yy < tile.shape[0]):
                break
            values.append(tile[yy, xx].astype(float))
        if len(values) >= 3:
            darkest = values[int(np.argmin(np.mean(values, axis=1)))]
            dark = np.flatnonzero(
                np.max(np.abs(np.array(values) - darkest), axis=1) <= 16
            )
            if (
                np.mean(darkest) < np.mean(colour) - 50
                and len(dark)
                and dark[0] <= 2
                and dark[-1] < len(values) - 1
                and np.all(np.diff(dark) == 1)
            ):
                # Include the inner antialias fringe in the measured width, but
                # use the dark plateau for colour rather than that blended edge.
                runs.append(
                    (int(dark[-1]) + 1, np.median(np.array(values)[dark], axis=0))
                )
    stroke = None
    if (
        len(runs) >= 3
        and np.ptp([v[0] for v in runs]) <= 1
        and np.max(np.ptp([v[1] for v in runs], axis=0)) <= 20
    ):
        width = int(round(float(np.median([v[0] for v in runs]))))
        stroke = dict(
            width_px=width, colour=np.median([v[1] for v in runs], axis=0).tolist()
        )
    else:
        width = 0
    expand = width
    if stroke:
        stroke_colour = np.array(stroke["colour"])
        dark_mask = cv2.inRange(
            tile,
            np.clip(stroke_colour - 16, 0, 255).astype(np.uint8),
            np.clip(stroke_colour + 16, 0, 255).astype(np.uint8),
        )
        outer, _ = cv2.findContours(
            dark_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE
        )
        expected = np.array([bx - width, by - width, bw + 2 * width, bh + 2 * width])
        enclosing = [
            candidate
            for candidate in outer
            if cv2.contourArea(candidate) >= 0.8 * cv2.contourArea(contour)
            and np.max(np.abs(np.array(cv2.boundingRect(candidate)) - expected))
            <= max(3, 2 * width)
        ]
        if enclosing:
            # The outline is independent of the fill's shading and holes.
            contour = max(enclosing, key=cv2.contourArea)
            bx, by, bw, bh = cv2.boundingRect(contour)
            silhouette.fill(0)
            cv2.drawContours(silhouette, [contour], -1, 1, -1)
            expand = 0
    filled = silhouette[by : by + bh, bx : bx + bw]
    # Fit the corner radius directly on the raster silhouette, keeping rounding
    # bias out of the area-deficit estimate for small radii.
    yy, xx = np.ogrid[:bh, :bw]
    points = contour.reshape(-1, 2).astype(float) - [bx, by]
    cx = np.minimum(points[:, 0], bw - 1 - points[:, 0])
    cy = np.minimum(points[:, 1], bh - 1 - points[:, 1])
    corner = (cx <= min(bw, bh) / 2) & (cy <= min(bw, bh) / 2)
    radii = cx[corner] + cy[corner] + np.sqrt(2 * cx[corner] * cy[corner])
    radius = min(min(bw, bh) // 2, round(float(np.median(radii)))) if len(radii) else 0
    dx = np.maximum(np.maximum(radius - xx - 0.5, xx + 0.5 - (bw - radius)), 0)
    dy = np.maximum(np.maximum(radius - yy - 0.5, yy + 0.5 - (bh - radius)), 0)
    model = (
        dx * dx + dy * dy <= radius * radius if radius else np.ones_like(filled, bool)
    )
    error = float(np.mean(model != (filled > 0)))
    if error > 0.04:
        # CHAIN_APPROX_SIMPLE retains steps anywhere along compressed edges.
        # Their median corner distance can invent a large radius even when all
        # four simplified vertices lie at box corners. Include the missing
        # zero-radius model in that case, before rejecting rectangular geometry.
        vertices = cv2.approxPolyDP(
            contour, 0.005 * cv2.arcLength(contour, True), True
        ).reshape(-1, 2) - [bx, by]
        corners = np.array([[0, 0], [bw - 1, 0], [bw - 1, bh - 1], [0, bh - 1]])
        if len(vertices) == 4:
            distances = np.linalg.norm(vertices[:, None] - corners[None, :], axis=2)
            if len(set(np.argmin(distances, axis=1))) == 4 and np.all(
                np.min(distances, axis=1) <= max(3, 0.02 * min(bw, bh))
            ):
                radius = 0
                error = float(np.mean(filled == 0))
    geometry: JSON
    if error <= 0.04:
        geometry = (
            dict(type="rounded_rectangle", radius_px=radius + expand)
            if radius >= 2
            else dict(type="rectangle")
        )
    else:
        ellipse = ((xx - (bw - 1) / 2) / max(1, bw / 2)) ** 2 + (
            (yy - (bh - 1) / 2) / max(1, bh / 2)
        ) ** 2 <= 1
        if np.mean(ellipse != (filled > 0)) <= 0.04:
            geometry = dict(type="ellipse")
        else:
            points = cv2.approxPolyDP(
                contour, 0.005 * cv2.arcLength(contour, True), True
            ).reshape(-1, 2)
            geometry = dict(
                type="polygon",
                points=[[int(px + x0), int(py + y0)] for px, py in points],
            )
    result = dict(
        box=[x0 + bx - expand, y0 + by - expand, bw + 2 * expand, bh + 2 * expand],
        geometry=geometry,
    )
    if stroke:
        result["stroke"] = stroke
    return result


def _text_shape(track: JSON, texts: list[JSON]) -> bool:
    """Glyph fills match their contemporaneous text key, including colour changes."""
    colour = np.array(track["value"]["colour"])
    for text in texts:
        for key in track["value"]["keys"]:
            if not text["t0"] - 0.5 <= key["t"] <= text["t1"] + 0.5:
                continue
            line = min(text["value"]["keys"], key=lambda k: abs(k["t"] - key["t"]))
            box = line["box"]
            if (
                _overlap(key["box"], box) > 0.8
                and key["box"][2] * key["box"][3] <= 1.5 * box[2] * box[3]
                and np.linalg.norm(colour - line["colour"]) < 40
            ):
                return True
    return False


def _border_background(
    track: JSON, frames: list[np.ndarray], times: list[float]
) -> bool:
    """An edge-connected fill matching the dominant border is background.

    Check its first, middle and last poses so an entering card is retained once
    it moves into the image. This also applies to motion-stage fill fragments.
    """
    keys = track["value"]["keys"]
    colour = np.array(track["value"]["colour"])
    for key in (keys[0], keys[len(keys) // 2], keys[-1]):
        frame = frames[min(range(len(times)), key=lambda j: abs(times[j] - key["t"]))]
        x, y, w, h = key["box"]
        if min(x, y, frame.shape[1] - x - w, frame.shape[0] - y - h) > 1.5:
            return False
        border = np.concatenate((frame[0], frame[-1], frame[:, 0], frame[:, -1]))
        if np.max(np.abs(np.median(border, axis=0) - colour)) > 16:
            return False
    return True


def _background_fill(frame: np.ndarray, box: list[int], colour: list[float]) -> bool:
    """Match a fill with three corners (3/255) or its exterior ring (16/255)."""
    corners = np.array(
        [
            np.median(frame[ys, xs].reshape(-1, 3), axis=0)
            for ys, xs in (
                (slice(0, 6), slice(0, 6)),
                (slice(0, 6), slice(-6, None)),
                (slice(-6, None), slice(0, 6)),
                (slice(-6, None), slice(-6, None)),
            )
        ]
    )
    if np.count_nonzero(np.max(np.abs(corners - colour), axis=1) <= 3) >= 3:
        return True
    x, y, w, h = map(round, box)
    left, top = max(0, x - 3), max(0, y - 3)
    right, bottom = min(frame.shape[1], x + w + 3), min(frame.shape[0], y + h + 3)
    ring = np.concatenate(
        [
            frame[top:y, left:right].reshape(-1, 3),
            frame[y + h : bottom, left:right].reshape(-1, 3),
            frame[y : y + h, left:x].reshape(-1, 3),
            frame[y : y + h, x + w : right].reshape(-1, 3),
        ]
    )
    return bool(len(ring) and np.max(np.abs(np.median(ring, axis=0) - colour)) <= 16)


def _surround_background(
    track: JSON, frames: list[np.ndarray], times: list[float]
) -> bool:
    """Reject fills matching background at any first/middle/last pose.

    A later wipe or entering photograph must not certify an earlier enclosed
    background region as a card. Native geometry repeats this test at every key.
    """
    keys = track["value"]["keys"]
    return any(
        _background_fill(
            frames[min(range(len(times)), key=lambda j: abs(times[j] - key["t"]))],
            key["box"],
            track["value"]["colour"],
        )
        for key in (keys[0], keys[len(keys) // 2], keys[-1])
    )


def _still_observations(
    frames: list[np.ndarray], times: list[float], track: JSON
) -> tuple[list[bool], list[list[int]]]:
    """Follow colour components at 2fps without repeating primitive fitting."""
    value = track["value"]
    extents = np.array([key["box"] for key in value["keys"]], dtype=float)
    mx = max(8, round(float(extents[:, 2].max()) * 0.5))
    my = max(8, round(float(extents[:, 3].max())))
    left = max(0, int(extents[:, 0].min()) - mx)
    top = max(0, int(extents[:, 1].min()) - my)
    right = min(frames[0].shape[1], int((extents[:, 0] + extents[:, 2]).max()) + mx)
    bottom = min(frames[0].shape[0], int((extents[:, 1] + extents[:, 3]).max()) + my)
    envelope = [left, top, right - left, bottom - top]
    pad = max(8, round(min(envelope[2:]) * 0.05))
    x, y, w, h = value["box"]
    reference = frames[times.index(track["evidence"]["frames"][0])][
        y : y + h, x : x + w
    ]
    lower = np.clip(np.array(value["colour"]) - 16, 0, 255).astype(np.uint8)
    upper = np.clip(np.array(value["colour"]) + 16, 0, 255).astype(np.uint8)
    reference_fill = (
        cv2.inRange(reference, lower, upper)
        if reference.size
        else np.zeros((0, 0), np.uint8)
    )
    fill_floor = (
        max(0.25, 0.6 * float(np.mean(reference_fill > 0)))
        if reference_fill.size
        else 0.25
    )
    ratios = extents[:, 2] / extents[:, 3]
    bounds = (
        float(np.min(extents[:, 2] * extents[:, 3])) * 0.01,
        float(ratios.min()) * 0.75,
        float(ratios.max()) * 1.33,
        fill_floor,
    )
    present: list[bool] = []
    observed: list[list[int]] = []
    prior = value["box"].copy()
    for frame in frames:
        measured = _flat_geometry(
            frame, prior, value["colour"], envelope, bounds, box_only=True
        )["box"]
        if not measured:
            present.append(False)
            observed.append(prior.copy())
            continue
        bx, by, bw, bh = measured
        closed = (
            bx > max(0, left - pad)
            and by > max(0, top - pad)
            and bx + bw < min(frame.shape[1], right + pad)
            and by + bh < min(frame.shape[0], bottom + pad)
        )
        tile = frame[max(0, by) : by + bh, max(0, bx) : bx + bw]
        pixels = (
            cv2.inRange(tile, lower, upper) if tile.size else np.zeros((0, 0), np.uint8)
        )
        visible = (
            closed
            and min(bw, bh) >= 4
            and int(np.count_nonzero(pixels)) >= 32
            and float(np.mean(pixels > 0)) >= 0.25
        )
        present.append(visible)
        observed.append(measured if visible else prior.copy())
        if visible:
            prior = measured
    return present, observed


def _unread_glyph_lines(frame: np.ndarray) -> list[list[int]]:
    """Find aligned multi-glyph ink independently of OCR recognition.

    Three separate components must share baseline/height, with gaps <= twice
    their height and occupancy below 85%; broad solid card faces are ineligible.
    This is geometric support, not a claim about the unread string.
    """
    surround = np.median(
        np.concatenate((frame[0], frame[-1], frame[:, 0], frame[:, -1])), axis=0
    )
    ink = (
        cv2.inRange(
            frame,
            np.maximum(0, surround - 30).astype(np.uint8),
            np.minimum(255, surround + 30).astype(np.uint8),
        )
        == 0
    )
    glyphs = [
        box
        for box, region in _component_pixels(ink, 6)
        if box[3] >= 6
        and 0.1 <= box[2] / box[3] <= 2
        and len(region) / (box[2] * box[3]) < 0.85
    ]
    lines = []
    for box in glyphs:
        neighbours = [other for other in glyphs if _line_neighbour(box, other)]
        if len(neighbours) < 3:
            continue
        x = min(v[0] for v in neighbours)
        y = min(v[1] for v in neighbours)
        lines.append(
            [
                x,
                y,
                max(v[0] + v[2] for v in neighbours) - x,
                max(v[1] + v[3] for v in neighbours) - y,
            ]
        )
    return lines


def _stage_regions(frame: np.ndarray, *, statistics: bool = True) -> list[JSON]:
    """Measure broad rectangular textured panels and their separate warm rims.

    A dark, consistent four-corner surround certifies the exterior boundary;
    interior colour connectivity is deliberately not required. Thin horizontal
    bands are segmented before the panel, so a rising band separates a reveal.
    This conservative path does not change the flat-colour decomposition.
    """
    h, w = frame.shape[:2]
    corners = np.array(
        [
            np.median(frame[y : y + 4, x : x + 4], axis=(0, 1))
            for y, x in ((0, 0), (0, w - 4), (h - 4, 0), (h - 4, w - 4))
        ]
    )
    if corners.max() > 35 or np.max(np.ptp(corners, axis=0)) > 20:
        return []
    background = np.median(corners, axis=0)
    rgb: np.ndarray = frame.astype(np.float32)
    warm = (
        (rgb[:, :, 0] > rgb[:, :, 2] * 1.5)
        & (rgb[:, :, 1] > rgb[:, :, 2] * 1.6)
        & (rgb[:, :, 1] > 80)
    )
    rows = np.flatnonzero(warm.sum(axis=1) > w * 0.5)
    bands = [
        run
        for run in np.split(rows, np.flatnonzero(np.diff(rows) > 1) + 1)
        if len(run) >= max(2, round(h / 240))
    ]
    # The full-width floor rule is separate from a bounded panel rim.
    bands = [run for run in bands if np.median(warm[run].sum(axis=1)) < w * 0.9]
    mask = (np.max(np.abs(rgb - background), axis=2) > 18).astype(np.uint8)
    if bands:
        mask[bands[0][0] :] = 0
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 5), np.uint8))
    candidates: list[JSON] = []
    # Only boxes and occupancy are needed here. Avoid sorting every native
    # pixel into component-id arrays at every reveal pose.
    _, _, stats, _ = cv2.connectedComponentsWithStats(mask)
    for row in stats[1:]:
        x, y, bw, bh, count = map(int, row)
        if (
            count < 32
            or bw < w * 0.5
            or bw > w * 0.9
            or bh < 3
            or bh > h * 0.85
            or x < 4
            or x + bw > w - 4
            or count < bw * bh * 0.85
        ):
            continue
        if statistics:
            tile = frame[y : y + bh, x : x + bw].reshape(-1, 3)
            if max(np.std(tile, axis=0)) <= 8:
                continue
        candidates.append(
            dict(box=[x, y, bw, bh], fill="textured", geometry=dict(type="rectangle"))
        )
    result = sorted(candidates, key=lambda v: v["box"][1])[:1]
    for value in result:
        x, y, bw, bh = value["box"]
        # The low-threshold component includes antialiased glow. Fit the
        # exterior step in a narrow edge neighbourhood, including the dark
        # vignette inside a photograph rather than tracking its bright face.
        horizontal = rgb[y + bh // 5 : y + bh * 4 // 5, :, 0].mean(axis=0)
        vertical = rgb[:, x + bw // 5 : x + bw * 4 // 5, 0].mean(axis=1)

        def edge(profile: np.ndarray, position: int, sign: int, radius: int) -> int:
            delta = np.diff(profile)
            left, right = max(0, position - radius), min(len(delta), position + radius)
            return left + int(np.argmax(sign * delta[left:right])) + 1

        left = edge(horizontal, x, 1, max(3, round(w * 0.015)))
        right = edge(horizontal, x + bw, -1, max(3, round(w * 0.015)))
        top = edge(vertical, y, 1, 2)
        # The rim defines the bottom directly; a reveal never moves the top
        # to an interior stripe or changes the bottom to a colour quantile.
        bottom = (
            int(bands[0][0])
            if bands
            else edge(vertical, y + bh, -1, max(2, round(h * 0.008)))
        )
        if right > left and bottom > top:
            value["box"] = [left, top, right - left, bottom - top]
        if statistics:
            left, top, bw, bh = value["box"]
            tile = frame[top : top + bh, left : left + bw].reshape(-1, 3)
            value["colour"] = np.median(tile, axis=0).tolist()
            value["texture_std"] = np.std(tile, axis=0).tolist()
    if bands and (result or bands[0][-1] < h * 0.2):
        run = bands[0]
        middle = int(run[len(run) // 2])
        xs = np.flatnonzero(warm[middle])
        x, right = int(xs[0]), int(xs[-1]) + 1
        y, bottom = int(run[0]), int(run[-1]) + 1
        # The lower quartile measures the band below its specular bevel,
        # keeping the brighter highlight from becoming its base colour.
        rim: JSON = dict(
            box=[x, y, right - x, bottom - y], geometry=dict(type="rectangle")
        )
        if statistics:
            tile = frame[y:bottom, x:right]
            pixels = tile[warm[y:bottom, x:right]]
            rim["colour"] = np.percentile(pixels, 25, axis=0).tolist()
        result.append(rim)
    return result


def _stage_shape_tracks(
    frames: list[np.ndarray], times: list[float], end: float
) -> list[JSON]:
    """Track certified textured panels, sampling fast edge motion densely.

    Bright corner washes are missing observations, never lifetime boundaries.
    Scheduled keys use the nearest supported non-wash frame. Abrupt scale and
    reveal edges additionally retain their immediately surrounding poses.
    """
    scheduled = [0] + [
        i
        for i in range(1, len(times))
        if int((times[i] - times[0]) * 2) > int((times[i - 1] - times[0]) * 2)
    ]
    if scheduled[-1] != len(times) - 1:
        scheduled.append(len(times) - 1)
    representatives = [
        scheduled[i]
        for i in np.unique(
            np.rint((len(scheduled) - 1) * np.array([0.25, 0.5, 0.75])).astype(int)
        )
    ]
    clean = [i for i, frame in enumerate(frames) if frame[:4, :4].max() <= 35]
    if not clean:
        return []
    representatives = [
        min(clean, key=lambda j: (abs(times[j] - times[i]), j)) for i in representatives
    ]
    if not any(
        any(
            v.get("fill") == "textured" and v["box"][3] > frames[i].shape[0] * 0.2
            for v in _stage_regions(frames[i])
        )
        for i in representatives
    ):
        return []
    observations: list[list[JSON]] = []
    for i, frame in enumerate(frames):
        observations.append(
            observations[-1]
            if i and np.array_equal(frame, frames[i - 1])
            else _stage_regions(frame)
        )
    tracks: list[JSON] = []
    poses: list[dict[int, JSON]] = []
    panel_track: int | None = None
    for i, regions in enumerate(observations):
        for value in regions:
            textured = value.get("fill") == "textured"
            candidates = [
                j
                for j, tr in enumerate(tracks)
                if (tr["value"].get("fill") == "textured") == textured
                and (
                    not textured
                    or np.linalg.norm(np.array(tr["value"]["colour"]) - value["colour"])
                    < 50
                )
                and (textured or tr["evidence"]["metric"]["panel"] == panel_track)
            ]
            if candidates:
                j = candidates[-1]
            else:
                j = len(tracks)
                tracks.append(
                    _finding(
                        "shape",
                        times[i],
                        end,
                        dict(**value, keys=[], appear_time=times[i]),
                        "textured-stage exterior boundary and horizontal rim",
                        [],
                        dict(panel=panel_track, substitutions=[]),
                        0.85,
                        [
                            "Panel median and standard deviation describe the interior; rim base colour uses the lower RGB quartile below the specular bevel. No source pixels are exported. Dark four-corner surround and broad rectangular support required. Reveal and scale steps retain dense measured poses; flashes are missing observations."
                        ],
                    )
                )
                poses.append({})
            poses[j][i] = value
            if textured:
                panel_track = j
    result = []
    for tr, observed in zip(tracks, poses):
        ids = sorted(observed)
        if len(ids) < 2:
            continue
        selected = {ids[0], ids[-1]}
        for i in scheduled:
            if ids[0] <= i <= ids[-1] or i == 0 and ids[0] < len(times) * 0.1:
                nearest = min(ids, key=lambda j: (abs(times[j] - times[i]), j))
                selected.add(nearest)
                if nearest != i:
                    tr["evidence"]["metric"]["substitutions"].append(
                        [times[i], times[nearest]]
                    )
        for previous, current in zip(ids, ids[1:]):
            a, b = (
                np.array(observed[previous]["box"]),
                np.array(observed[current]["box"]),
            )
            # Smooth zoom is represented by scheduled samples; sharp motion
            # needs both sides of the step and each changing reveal pose.
            if np.max(np.abs(b - a)) >= 3:
                selected.update((previous, current))
        tr["t0"] = times[ids[0]]
        tr["t1"] = end if ids[-1] >= clean[-1] else times[ids[-1]]
        tr["value"]["keys"] = [
            dict(t=times[j], box=observed[j]["box"].copy()) for j in sorted(selected)
        ]
        tr["value"]["growth_keys"] = tr["value"]["keys"]
        tr["evidence"]["frames"] = [times[j] for j in sorted(selected)]
        result.append(tr)
    return result


def _stage_camera(
    stages: list[JSON], times: list[float]
) -> tuple[list[JSON], JSON, list[str]] | None:
    """Use certified panel exteriors across texture changes and reveal motion.

    Width measures scale independently of the rising curtain's bottom edge.
    Both sides of abrupt edge motion are already retained by the region pass.
    No extra decoding or similarity solves are needed for these observations.
    """
    panels = [tr for tr in stages if tr["value"].get("fill") == "textured"]
    if not panels:
        return None
    poses = {k["t"]: k["box"] for tr in panels for k in tr["value"]["keys"]}
    if min(poses) > times[0] + 0.1 or max(poses) < times[-1] - 0.1:
        return None
    intact = {
        k["t"]: k["box"][3] >= 0.9 * max(q["box"][3] for q in tr["value"]["keys"])
        for tr in panels
        for k in tr["value"]["keys"]
    }
    x, y, width, height = poses[min(poses)]
    keys = []
    vertical_offset = 0.0
    for t, (left, top, bw, bh) in sorted(poses.items()):
        scale = bw / width
        if intact[t]:
            vertical_offset = (bh - scale * height) / 2
        keys.append(
            dict(
                t=t,
                scale=scale,
                rotation=0.0,
                tx=left - scale * x,
                ty=top - scale * y + vertical_offset,
                correlation=1.0,
            )
        )
    return (
        keys,
        dict(
            keyframes=[
                {n: v for n, v in k.items() if n != "correlation"} for k in keys
            ],
            interpolation="linear",
            fit_residual_px=0.0,
            scale_residual=0.0,
            estimated_frames=len(keys),
            requested_frames=len(keys),
            rotation_dropped=True,
            rotation_threshold_degrees=0.05,
            identifiable=True,
            reason="Certified textured panel exterior: width and intact centre constrain similarity; top edge preserves translation through curtain rise.",
            registration_method="panel exterior",
        ),
        [],
    )


def still_layout(
    frames: list[np.ndarray],
    times: list[float],
    texts: list[JSON],
    end: float,
    excluded_regions: list[list[int]] | None = None,
) -> tuple[list[JSON], JSON]:
    """Decompose representative stills independently of motion/background status.

    Three representative quartile stills seed at most 24 smooth regions/palette colours.
    Local RGB range <=8 and standard deviation <=8 permit mild shading; holes
    can contain nested fills or photos. Dominant border-connected background,
    textured interiors, translucent overlays and OCR envelopes are excluded.
    Every 2fps sample checks each primitive's fill persistence and lifetime.
    """
    tracks: list[JSON] = []
    representatives = np.unique(
        np.rint((len(frames) - 1) * np.array([0.25, 0.5, 0.75])).astype(int)
    )
    gap = max(0.6, max(np.diff([times[i] for i in representatives]), default=0) + 0.1)
    for index in representatives:
        frame, t = frames[index], times[index]
        h, w = frame.shape[:2]
        unread_lines = _unread_glyph_lines(frame)
        corner_colours = np.array(
            [
                np.median(frame[ys, xs].reshape(-1, 3), axis=0)
                for ys, xs in (
                    (slice(0, 6), slice(0, 6)),
                    (slice(0, 6), slice(-6, None)),
                    (slice(-6, None), slice(0, 6)),
                    (slice(-6, None), slice(-6, None)),
                )
            ]
        )
        flat = (
            np.max(
                cv2.dilate(frame, np.ones((3, 3), np.uint8)).astype(int)
                - cv2.erode(frame, np.ones((3, 3), np.uint8)).astype(int),
                axis=2,
            )
            <= 8
        )
        if np.mean(flat) < 0.2:
            continue
        texture_fraction = float(np.mean(_texture(frame)))
        photographic = texture_fraction > 0.12
        minimum = max(32, round(h * w * 0.01)) if photographic else 32
        seeds = []
        background = np.zeros((h, w), bool)
        for box, region in _component_pixels(flat.astype(np.uint8), minimum):
            x, y, bw, bh = box
            if sum((x == 0, y == 0, x + bw == w, y + bh == h)) >= 3:
                background.ravel()[region] = True
                continue
            pixels = frame.reshape(-1, 3)[region]
            if np.max(np.std(pixels.astype(float), axis=0)) <= 8:
                seeds.append((len(region), np.median(pixels, axis=0)))
        # Smooth low-contrast boundaries can bridge the local-flat mask (e.g.
        # a beige pill on a white card). Palette seeds split those fills again.
        quant = (frame // 16).astype(np.int32)
        bins = quant[:, :, 0] * 256 + quant[:, :, 1] * 16 + quant[:, :, 2]
        counts = np.bincount(bins[flat], minlength=4096)
        for code in np.argsort(counts)[-12:]:
            if counts[code] >= minimum:
                seeds.append(
                    (int(counts[code]), np.median(frame[flat & (bins == code)], axis=0))
                )
        detections: list[JSON] = []
        detection_support: dict[int, int] = {}
        for _, colour in sorted(seeds, key=lambda v: -v[0])[:24]:
            selected = cv2.inRange(
                frame,
                np.maximum(0, colour - 16).astype(np.uint8),
                np.minimum(255, colour + 16).astype(np.uint8),
            )
            for (x, y, bw, bh), region in _component_pixels(selected, minimum):
                if min(bw, bh) < 4 or bw * bh < 64:
                    continue
                sides = sum((x <= 3, y <= 3, x + bw >= w - 3, y + bh >= h - 3))
                if (
                    sides >= 3
                    or (
                        sides >= 1
                        and np.count_nonzero(
                            np.max(np.abs(corner_colours - colour), axis=1) <= 16
                        )
                        >= 3
                    )
                    or (
                        photographic
                        and (x <= 1 or y <= 1 or x + bw >= w - 1 or y + bh >= h - 1)
                    )
                    or np.mean(background.ravel()[region]) > 0.7
                ):
                    continue
                box = [x, y, bw, bh]
                if any(
                    _overlap(box, region) > 0.8 for region in excluded_regions or []
                ):
                    continue
                if any(
                    _overlap(box, text["value"].get("box", k["box"])) > 0.8
                    and bw * bh <= 1.5 * k["box"][2] * k["box"][3]
                    for text in texts
                    for k in text["value"]["keys"]
                    if text.get("t0", k["t"] - 0.5) - 0.5
                    <= t
                    <= text.get("t1", k["t"] + 0.5) + 0.5
                ):
                    continue
                if any(
                    _overlap(box, line) > 0.8 and bw * bh < 0.5 * line[2] * line[3]
                    for line in unread_lines
                ):
                    continue
                # Sparse connected line art is intentionally not a solid fill.
                pixels = frame.reshape(-1, 3)[region]
                if (
                    len(region) / (bw * bh) < 0.25
                    or np.max(np.std(pixels.astype(float), axis=0)) > 8
                    or np.mean(flat.ravel()[region]) < 0.55
                ):
                    continue
                # The palette only seeds segmentation; report the measured
                # component's own median, including nested fills of similar hue.
                colour = np.median(pixels, axis=0)
                duplicates = [
                    d
                    for d in detections
                    if _overlap(box, d["box"]) > 0.8
                    and np.linalg.norm(colour - d["colour"]) < 32
                ]
                if duplicates and len(region) <= max(
                    detection_support[id(d)] for d in duplicates
                ):
                    continue
                value = dict(box=box, colour=colour.tolist())
                value.update(_flat_geometry(frame, box, colour.tolist()))
                if value["geometry"]["type"] not in ("rectangle", "rounded_rectangle"):
                    continue
                for duplicate in duplicates:
                    detections.remove(duplicate)
                detections.append(value)
                detection_support[id(value)] = len(region)
        used: set[int] = set()
        for value in detections:
            candidates = [
                (i, tr)
                for i, tr in enumerate(tracks)
                if i not in used
                and t - tr["t1"] <= gap
                and _overlap(tr["value"]["keys"][-1]["box"], value["box"]) > 0.15
                and np.linalg.norm(np.array(tr["value"]["colour"]) - value["colour"])
                < 32
            ]
            if candidates:
                i, tr = max(
                    candidates,
                    key=lambda pair: (
                        _overlap(pair[1]["value"]["keys"][-1]["box"], value["box"]),
                        _area_ratio(pair[1]["value"]["keys"][-1]["box"], value["box"]),
                    ),
                )
            else:
                i = len(tracks)
                tr = _finding(
                    "shape",
                    t,
                    t,
                    dict(**value, keys=[], appear_time=t),
                    "still-layout flat-colour external contours",
                    [],
                    dict(background_texture_fraction=texture_fraction),
                    0.8,
                    [
                        "Median fill approximates shading up to RGB standard deviation 8; sparse line art, glyphs, texture, stronger gradients and translucent blends are not decomposed.",
                        "Occlusion holes are not represented; same-colour connected regions can merge or swap at crossings. Changing fills are tracked inside a bounded padded sampling envelope; motion beyond that envelope can be missed. Lifetimes are bounded by 2 fps samples.",
                    ],
                )
                tracks.append(tr)
            used.add(i)
            tr["value"]["keys"].append(dict(t=t, box=value["box"]))
            tr["t1"] = t
            tr["evidence"]["frames"].append(t)
    measured: list[JSON] = []
    for tr in tracks:
        value = tr["value"]
        present, observed = _still_observations(frames, times, tr)
        # The same primitive can disappear and later return; each contiguous
        # observed lifetime is independent, without bridging an absent sample.
        start = None
        for i, visible in enumerate(present + [False]):
            if visible and start is None:
                start = i
            if not visible and start is not None:
                item = {**tr, "value": dict(value), "evidence": dict(tr["evidence"])}
                item["t0"] = times[start]
                item["t1"] = end if i == len(frames) else times[i - 1]
                item["value"]["appear_time"] = times[start]
                item["value"]["keys"] = [
                    dict(t=times[j], box=observed[j].copy()) for j in range(start, i)
                ]
                item["evidence"]["frames"] = times[start:i]
                if not any(
                    _overlap(item["value"]["box"], v["value"]["box"]) > 0.95
                    and abs(item["t0"] - v["t0"]) < 0.01
                    and np.linalg.norm(
                        np.array(item["value"]["colour"]) - v["value"]["colour"]
                    )
                    < 32
                    for v in measured
                ):
                    measured.append(item)
                start = None
    tracks = [
        v
        for v in measured
        if not _border_background(v, frames, times)
        and not _surround_background(v, frames, times)
        and not _text_shape(v, texts)
        and v["value"]["geometry"]["type"] in ("rectangle", "rounded_rectangle")
    ]
    return tracks, dict(
        status="ok",
        limitations=[
            "Three representative quartile stills per shot; local 3x3 RGB range <=8 seeds the top 24 flat components. Grow within 16/255 of the median colour; require >=32 connected pixels (>=1% image area on textured shots), RGB standard deviation <=8, >=55% locally flat pixels (resampled glyphs/borders can interrupt the fill) and >=25% box occupancy (holes can contain nested elements). Low-amplitude shading is approximated by its median fill colour. Background touching >=3 image sides and measured translucent overlays excluded. Connected colour components are tracked at every 2fps sample inside a bounded padded representative envelope; geometry is fitted only on representative stills and distinct native poses.",
            "New shapes matching three image corners within 3/255 or the median three-pixel exterior ring within 16/255 at any first, middle or last pose are excluded as surrounding background. Native geometry repeats the background test at every key; a later background change cannot certify an earlier background-coloured fill. Only rectangular cards and rounded pills are added (near-circular rounded boxes with aspect <1.25 and radius >=45% of their shorter side are excluded); existing event shapes retain their measurements.",
            "Sparse line art (including stick figures), gradients, texture, alpha and occlusion holes cannot be represented as solid-fill primitives; covered OCR glyphs are excluded.",
            "In photographic context (dense texture >12%), fills touching the image border and polygons with >12 vertices are excluded. Cropped or complex graphics over photographs can be missed.",
            "Tracking requires a closed component; clipped or edge-connected fills can be missed. Components require >=1% of the minimum sampled box area, aspect in [0.75 * minimum sampled aspect, 1.33 * maximum sampled aspect], and >=60% of the reference fill occupancy (floor 25%). More extreme unobserved scale/aspect changes can be missed.",
            "Geometry raster mismatch <=4%; otherwise polygon at 0.5% perimeter. Strokes require a dark plateau >=50 display levels below the fill on >=3 edge normals, RGB tolerance 16, width range <=1px and colour range <=20. An enclosing stroke contour defines geometry when its area is >=80% of the fill silhouette and its box is within max(3px, twice stroke width) of the inferred box. Lifetimes have 0.5s sampling uncertainty; fills visible only between the three representative quartile stills can be missed.",
        ],
    )


def _scale_geometry(value: JSON, scale: float) -> None:
    """Scale optional still-geometry lengths and polygon points in place."""
    geometry = value.get("geometry", {})
    if "radius_px" in geometry:
        geometry["radius_px"] *= scale
    if "points" in geometry:
        geometry["points"] = [[x * scale, y * scale] for x, y in geometry["points"]]
    if "stroke" in value:
        value["stroke"]["width_px"] *= scale


def _sparse_contact_box(
    frame: np.ndarray, reference: list[int], static: np.ndarray | None = None
) -> list[int] | None:
    """Separate a bounded moving ink pose from touching rules and window marks.

    The head/body and chromatic carried part anchor the pose. Long straight
    background rules are removed before component selection; sparse lower
    fragments retain legs cut by the wipe. The reference bounds a search only.
    """
    px, py, pw, ph = reference
    h, w = frame.shape[:2]
    x, y = max(0, px - round(ph * 0.25)), max(0, py - round(ph * 0.12))
    right, bottom = min(w, px + pw + round(ph * 0.25)), min(h, py + ph + 3)
    # Sample columns to distinguish a broad band from the thin ground rule.
    dark_rows = np.mean(frame[:, :: max(1, w // 240)].max(axis=2) < 90, axis=1)
    band = h
    run = 0
    for row, covered in enumerate(dark_rows > 0.65):
        run = run + 1 if covered else 0
        if run >= max(4, round(h * 0.008)):
            band = row - run + 1
            break
    bottom = min(bottom, band)
    if bottom <= y:
        return None
    tile = frame[y:bottom, x:right]
    dark = (tile.max(axis=2) < 150).astype(np.uint8)
    colour = (np.ptp(tile, axis=2) > 80) & (tile[:, :, 0] > 100) & (tile[:, :, 1] > 70)
    if static is not None:
        ink = dark & ~static[: bottom - y]
    else:
        horizontal = cv2.morphologyEx(
            dark, cv2.MORPH_OPEN, np.ones((1, max(10, round(ph * 0.3))), np.uint8)
        )
        vertical = cv2.morphologyEx(
            dark,
            cv2.MORPH_OPEN,
            np.ones((max(10, round(min(ph, bottom - y) * 0.35)), 1), np.uint8),
        )
        ink = dark & ~(horizontal | vertical)
        cy, cx = np.nonzero(colour)
        if len(cx):
            # A roof approaching the pencil from the side is not an arm.
            ink[
                round(py - y + ph * 0.25) : int(cy.min()), : max(0, int(cx.min()) - 1)
            ] = 0
    ink |= colour.astype(np.uint8)
    _, labels, stats, _ = cv2.connectedComponentsWithStats(ink)
    kept = np.zeros_like(ink)
    cy, cx = np.nonzero(colour)
    for label, (a, b, c, d, area) in enumerate(stats[1:], 1):
        chromatic = bool(np.any(colour[labels == label]))
        head = b + y < py + ph * 0.22
        if (
            len(cx)
            and not (head or chromatic)
            and (a < int(cx.min()) - ph * 0.15 or a + c > int(cx.max()) + ph * 0.16)
        ):
            continue
        if (
            len(cx)
            and not (head or chromatic)
            and b + y + d < py + ph * 0.78
            and a < int(cx.min()) - ph * 0.04
        ):
            continue
        lower_fragment = (
            b > ph * 0.65 and d > ph * 0.025 and c < ph * 0.15 and area / (c * d) < 0.65
        )
        foot_fragment = (
            b + y + d >= py + ph * 0.95
            and c > ph * 0.02
            and 2 <= d < ph * 0.04
            and c > d * 1.8
        )
        if (
            (
                static is not None
                or d >= ph * 0.14
                or lower_fragment
                or foot_fragment
                or np.any(colour[labels == label])
            )
            and (
                static is not None or c >= ph * 0.012 or np.any(colour[labels == label])
            )
            and (
                band == h
                or c < ph * 0.07
                or b + y < py + ph * 0.3
                or np.any(colour[labels == label])
            )
            and a + x >= px - ph * 0.2
            and a + c + x <= px + pw + ph * 0.2
        ):
            kept[labels == label] = 1
    by, bx = np.nonzero(kept)
    if not len(bx):
        return None
    return [
        int(bx.min() + x),
        int(by.min() + y),
        int(np.ptp(bx) + 1),
        int(np.ptp(by) + 1),
    ]


def _sparse_ink_sprites(frames: list[np.ndarray], times: list[float]) -> list[JSON]:
    """Measure moving sparse ink independently of its changing fill colour.

    A bright field and an initially tall, sparse dark component
    certify this path. Compact dots, shadow tones and horizontal rules do not
    seed it. Keys measure the current ink, including detached nearby chromatic
    parts. At drawing contact, local stroke segmentation measures every pose
    and clips it above a broad wipe; no image data is retained in the finding.
    """
    # Recover an asset already present at the interval origin. Later shot
    # appearances keep the existing event detector and its validation gates.
    if times[0] != 0:
        return []
    h, w = frames[0].shape[:2]
    rule = np.ones((1, max(20, round(w * 0.2))), np.uint8)

    def parts(frame: np.ndarray) -> list[tuple[list[int], np.ndarray]]:
        dark = (frame.max(axis=2) < 150).astype(np.uint8)
        horizontal = cv2.morphologyEx(dark, cv2.MORPH_OPEN, rule)
        colour = (
            (np.ptp(frame, axis=2) > 80)
            & (frame[:, :, 0] > 100)
            & (frame[:, :, 1] > 70)
        )
        ink = ((dark > horizontal) | colour).astype(np.uint8)
        components = _component_pixels(ink, 4)
        for box, _ in components:
            x, y, bw, bh = box
            bottom = y + bh
            for row in range(bottom, min(h, bottom + 3)):
                if np.mean(horizontal[row, x : x + bw]) > 0.8:
                    box[3] = row + 1 - y
        return components

    if float(np.mean(frames[0].min(axis=2) > 160)) < 0.75:
        return []
    seeds = [
        (box, ids)
        for box, ids in parts(frames[0])
        if box[3] >= h * 0.3
        and box[3] > box[2] * 1.5
        and 0.02 < len(ids) / (box[2] * box[3]) < 0.45
    ]
    result = []
    for seed, seed_ids in seeds:
        prior = seed
        keys: list[JSON] = []
        contact = False
        contact_from = None
        contact_reference = None
        static = None
        for frame, t in zip(frames, times):
            if float(np.mean(frame.min(axis=2) > 160)) < 0.65:
                break
            px, py, pw, ph = prior
            measured_parts = parts(frame)
            new_contact = py > 0 and any(
                bw > pw * 1.5
                and bh > ph * 0.2
                and x < px + pw
                and x + bw > px
                and y < py + ph
                and y + bh > py
                for (x, y, bw, bh), _ in measured_parts
            )
            if new_contact and not contact and keys:
                contact_from = t
                contact_reference = prior.copy()
                x = max(0, px - round(ph * 0.25))
                y = max(0, py - round(ph * 0.12))
                right = min(w, px + pw + round(ph * 0.25))
                bottom = min(h, py + ph + 3)
                tile = frame[y:bottom, x:right]
                if not np.any(
                    (np.ptp(tile, axis=2) > 80)
                    & (tile[:, :, 0] > 100)
                    & (tile[:, :, 1] > 70)
                ):
                    # For monochrome art, exact persistent support separates the
                    # static drawing without erasing a moving upright body.
                    samples = [
                        f[y:bottom, x:right].max(axis=2) < 150
                        for f, tt in zip(frames, times)
                        if tt >= t
                    ]
                    static = np.logical_and.reduce(samples).astype(np.uint8)
                # Revisit the short contact approach, where ground-connected
                # feet can already lose detached ink at analysis resolution.
                for key in keys:
                    if key["t"] > t - 0.5:
                        index = min(
                            range(len(times)), key=lambda i: abs(times[i] - key["t"])
                        )
                        observed = _sparse_contact_box(
                            frames[index], contact_reference, static
                        )
                        if observed is not None:
                            key["box"] = observed
            contact |= new_contact
            if contact:
                observed = _sparse_contact_box(
                    frame, contact_reference or prior, static
                )
                if observed is None:
                    break
                keys.append(dict(t=t, box=observed))
                continue
            candidates = []
            for box, ids in measured_parts:
                x, y, bw, bh = box
                gap_x = max(0, px - x - bw, x - px - pw)
                gap_y = max(0, py - y - bh, y - py - ph)
                chromatic = (
                    float(np.mean(np.ptp(frame.reshape(-1, 3)[ids], axis=1) > 80)) > 0.2
                )
                entering = py == 0 and y == 0 and gap_x < ph * 0.6
                if (
                    (bh >= ph * 0.18 or (gap_x < 3 and gap_y < 3) or entering)
                    and (bw < bh * 3 or entering)
                    and (
                        len(ids) / (bw * bh) < 0.65
                        or chromatic
                        or entering
                        or (gap_x < 3 and gap_y < 3 and bh < ph * 0.25)
                    )
                    and gap_x < ph * 0.6
                    and gap_y < ph * 0.3
                    and bh <= ph * 1.4
                    and (py == 0 or gap_x < 3 or chromatic)
                ):
                    candidates.append(box)
            if not candidates:
                break
            left = min(b[0] for b in candidates)
            top = min(b[1] for b in candidates)
            right = max(b[0] + b[2] for b in candidates)
            bottom = max(b[1] + b[3] for b in candidates)
            prior = [left, top, right - left, bottom - top]
            keys.append(dict(t=t, box=prior))
        if len(keys) < 3 or keys[-1]["t"] - keys[0]["t"] < 0.2:
            continue
        if np.max(np.ptp([k["box"] for k in keys], axis=0)) <= 2:
            continue
        colour = np.median(frames[0].reshape(-1, 3)[seed_ids], axis=0).tolist()
        result.append(
            _finding(
                "sprite",
                keys[0]["t"],
                keys[-1]["t"],
                dict(keys=keys, colour=colour, appear_time=keys[0]["t"]),
                "sparse dark ink and nearby elongated parts on a pale field",
                [k["t"] for k in keys],
                dict(
                    ink_threshold=150,
                    horizontal_rule_length=rule.shape[1],
                    occupancy=len(seed_ids) / (seed[2] * seed[3]),
                    contact_from=contact_from,
                    contact_chromatic=contact_from is not None and static is None,
                ),
                0.65,
                [
                    "At contact, long straight rules and compact windows are excluded inside a bounded search. Monochrome drawings use persistent ink subtraction. Keys clip above a broad dark band. Source-resolution contact poses refine analysis keys when available; strokes indistinguishable from a touching drawing can be missed."
                ],
            )
        )
    return result


def _sparse_native_keys(
    sprites: list[JSON], rows: list[JSON]
) -> dict[int, list[tuple[JSON, list[int]]]]:
    """Request native contact poses through the existing shared source stream."""
    result: dict[int, list[tuple[JSON, list[int]]]] = {}
    for sprite in sprites:
        contact = sprite["evidence"]["metric"].get("contact_from")
        if contact is None or not sprite["evidence"]["metric"].get(
            "contact_chromatic", False
        ):
            continue
        keys = sprite["value"]["keys"]
        approach = [k["box"] for k in keys if contact - 0.5 <= k["t"] <= contact]
        left = min(b[0] for b in approach)
        top = min(b[1] for b in approach)
        reference = [
            left,
            top,
            max(b[0] + b[2] for b in approach) - left,
            max(b[1] + b[3] for b in approach) - top,
        ]
        for key in keys:
            if key["t"] > contact - 0.5:
                index = min(
                    range(len(rows)), key=lambda i: abs(rows[i]["t"] - key["t"])
                )
                result.setdefault(index, []).append((key, reference))
    return result


def _sparse_source_frames(
    source: Iterator[tuple[int, np.ndarray]],
    rows: list[JSON],
    wanted: list[int],
    poses: dict[int, list[tuple[JSON, list[int]]]],
    factor: float,
) -> Iterator[tuple[int, np.ndarray]]:
    """Refine sprite keys, forwarding the original geometry/OCR frames exactly."""
    by_number = {row["frame"]: i for i, row in enumerate(rows)}
    geometry = set(wanted)
    for number, frame in source:
        index = by_number[number]
        for key, reference in poses.get(index, []):
            box = _sparse_contact_box(frame, [round(v / factor) for v in reference])
            if box is not None:
                key["box"] = [v * factor for v in box]
        if index in geometry:
            yield number, frame


def events(
    frames: list[np.ndarray],
    times: list[float],
    mask: np.ndarray,
    camera_keys: list[JSON] | None = None,
    texts: list[JSON] | None = None,
    excluded_regions: list[list[int]] | None = None,
    stage_shapes: list[JSON] | None = None,
) -> tuple[list[JSON], list[JSON]]:
    """Track connected foreground regions, retaining identity through size/drift.

    OCR envelopes are excluded before segmentation. Uniform fills are recovered
    from the current image, so a disappearing strip never becomes the bar box.
    """
    reference: np.ndarray = frames[0].astype(np.float32)
    h, w = reference.shape[:2]

    def transform(t: float) -> np.ndarray:
        vals = (
            {
                name: float(
                    np.interp(
                        t, [k["t"] for k in camera_keys], [k[name] for k in camera_keys]
                    )
                )
                for name in ("scale", "rotation", "tx", "ty")
            }
            if camera_keys
            else dict(scale=1.0, rotation=0.0, tx=0.0, ty=0.0)
        )
        angle = math.radians(vals["rotation"])
        aa, bb = vals["scale"] * math.cos(angle), vals["scale"] * math.sin(angle)
        return np.array([[aa, -bb, vals["tx"]], [bb, aa, vals["ty"]]], dtype=np.float32)

    # Odd, bounded sampling limits memory and avoids averaging two appearances.
    sample = np.unique(np.linspace(0, len(frames) - 1, min(25, len(frames)), dtype=int))
    registered = [
        cv2.warpAffine(
            frames[i].astype(np.float32),
            cv2.invertAffineTransform(transform(times[i])),
            (w, h),
            borderMode=cv2.BORDER_REFLECT,
        )
        for i in sample
    ]
    # Reflected warp borders are synthetic pixels, not background evidence.
    # Only the common observed footprint supports median-based segmentation.
    common = np.ones((h, w), np.uint8)
    for i in sample:
        common &= cv2.warpAffine(
            np.ones((h, w), np.uint8),
            cv2.invertAffineTransform(transform(times[i])),
            (w, h),
            flags=cv2.INTER_NEAREST,
        )
        # A fixed translucent overlay can be registered as a composite only
        # where every sample has the same covered/uncovered status.
        registered_mask = cv2.warpAffine(
            mask,
            cv2.invertAffineTransform(transform(times[i])),
            (w, h),
            flags=cv2.INTER_NEAREST,
        )
        common &= (registered_mask == mask).astype(np.uint8)
    common = cv2.erode(common, np.ones((3, 3), np.uint8))
    samples = np.stack(registered)
    baseline = np.median(samples, axis=0).astype(np.float32)
    # Registration/interpolation spread is background uncertainty, not motion
    # evidence. A robust MAD keeps minority foreground out of this tolerance.
    tolerance = np.maximum(
        25, 4 * np.median(np.abs(samples - baseline), axis=0).max(axis=2)
    )
    # The first observation complements the median for long-lived late reveals.
    # Their pixels can occupy the temporal majority, unlike a travelling asset.
    palette: np.ndarray = np.zeros((16, 16, 16), np.uint8)
    bins: np.ndarray = (frames[0] // 16).reshape(-1, 3)
    palette[bins[:, 0], bins[:, 1], bins[:, 2]] = 1
    padded = np.pad(palette, 1)
    palette = np.maximum.reduce(
        [
            padded[i : i + 16, j : j + 16, k : k + 16]
            for i in range(3)
            for j in range(3)
            for k in range(3)
        ]
    )
    model_bins = np.clip(baseline, 0, 255).astype(np.uint8) // 16
    late_fill = (
        palette[model_bins[:, :, 0], model_bins[:, :, 1], model_bins[:, :, 2]] == 0
    )
    baseline = np.where(late_fill[:, :, None], reference, baseline)
    # A one-analysis-pixel registration error can expose either side of a
    # background edge. Require foreground to exceed that local colour range.
    lower = cv2.erode(baseline, np.ones((3, 3), np.uint8))
    upper = cv2.dilate(baseline, np.ones((3, 3), np.uint8))
    h, w = baseline.shape[:2]
    excluded = np.zeros((h, w), np.uint8)
    overlay_excluded = np.zeros((h, w), np.uint8)
    for x, y, bw, bh in excluded_regions or []:
        overlay_excluded[max(0, y - 1) : y + bh + 1, max(0, x - 1) : x + bw + 1] = 1
    # OCR can be unavailable. Stable, bright glyphs still have a measurable
    # screen-space envelope; suppress that envelope without inventing text.
    sample_frames = np.stack(frames[:: max(1, len(frames) // 12)]).astype(np.float32)
    gray = sample_frames.mean(axis=3)
    bright = (gray[0] > 130) & (np.ptp(sample_frames[0], axis=2) < 40)
    detail = gray[0] - cv2.GaussianBlur(gray[0], (9, 9), 0)
    glyph = (np.ptp(gray, axis=0) < 5) & bright & (detail > 10)
    lines = cv2.dilate(glyph.astype(np.uint8), np.ones((3, 13), np.uint8))
    for (x, y, bw, bh), region in _components(lines, 20):
        if bw > 30 and 2 < bh < 20:
            excluded[max(0, y - 3) : y + bh + 3, max(0, x - 3) : x + bw + 3] = 1
    for text in texts or []:
        for key in text["value"]["keys"]:
            x, y, bw, bh = key["box"]
            excluded[
                max(0, y - 3) : min(h, y + bh + 3), max(0, x - 3) : min(w, x + bw + 3)
            ] = 1
    # A certified panel's full swept envelope is background, including the
    # newly exposed poster before it is completely uncovered. As with OCR
    # envelopes above, classify that region before generating residual seeds.
    stage_excluded = np.zeros((h, w), np.uint8)
    for panel in stage_shapes or []:
        for key in panel["value"]["keys"]:
            x, y, bw, bh = key["box"]
            stage_excluded[
                max(0, y - 3) : min(h, y + bh + 3), max(0, x - 3) : min(w, x + bw + 3)
            ] = 1
    tracks: list[JSON] = []
    for index, (frame, t) in enumerate(zip(frames, times)):
        if stage_shapes and frame[:4, :4].max() > 35:
            continue
        f: np.ndarray = frame.astype(np.float32)
        matrix = transform(t)
        first = cv2.warpAffine(reference, matrix, (w, h), borderMode=cv2.BORDER_REFLECT)
        first = np.where(mask[:, :, None] > 0, reference, first)
        valid_warp = cv2.warpAffine(np.ones((h, w), np.uint8), matrix, (w, h))
        allowed = (excluded == 0) & ((overlay_excluded == 0) | (np.ptp(f, axis=2) > 50))
        allowed &= stage_excluded == 0
        observed = cv2.warpAffine(common, matrix, (w, h), flags=cv2.INTER_NEAREST)
        uncertainty = cv2.warpAffine(
            tolerance, matrix, (w, h), borderMode=cv2.BORDER_REFLECT
        )
        low = cv2.warpAffine(lower, matrix, (w, h), borderMode=cv2.BORDER_REFLECT)
        high = cv2.warpAffine(upper, matrix, (w, h), borderMode=cv2.BORDER_REFLECT)
        residual = np.maximum(low - f, f - high).max(axis=2)
        median_changed = (residual > uncertainty) & (observed > 0)
        first_changed = np.max(np.abs(f - first), axis=2) > 25
        # Preserve the late-reveal detector when a new fill occupies the
        # temporal majority. Novelty only supplements the background residual;
        # it never gates a foreground region measured against the median.
        bins = frame // 16
        novel = palette[bins[:, :, 0], bins[:, :, 1], bins[:, :, 2]] == 0
        changed = (
            (median_changed | (first_changed & novel)) & allowed & (valid_warp > 0)
        )
        seeds = _component_pixels(
            cv2.morphologyEx(
                changed.astype(np.uint8), cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8)
            ),
            4,
        )
        # Carry each observed colour forward to measure shrink as well as growth.
        colours = [
            (np.array(tr["value"]["colour"]), tr["value"]["keys"][-1]["box"])
            for tr in tracks
            if t - tr["t1"] < 0.6 and tr["evidence"]["metric"].get("uniform", 0) > 0.7
        ]
        if index and not seeds and not colours:
            continue
        colour_index = _ColourIndex(frame, allowed)
        if index == 0:
            mean = cv2.blur(f, (3, 3))
            variance = np.maximum(0, cv2.blur(f * f, (3, 3)) - mean * mean).mean(axis=2)
            baseline_index = _ColourIndex(baseline, allowed)
            for _, region in _component_pixels((variance < 1) & allowed, 64):
                region_pixels = f.reshape(-1, 3)[region]
                colour = np.median(region_pixels, axis=0)
                # OCR masks can fragment a flat background into rectangles;
                # the reference field itself is not a foreground shape.
                support = baseline_index.count(colour) / (h * w)
                if float(np.max(np.std(region_pixels, axis=0))) < 1 and support < 0.2:
                    colours.append((colour, [0, 0, w, h]))
        for colour, prior_box in colours:
            ids, labels, stats = colour_index.overlapping(colour, prior_box)
            for label_value in np.flatnonzero(stats[1:, 4] >= 4).tolist():
                label = int(label_value) + 1
                box = list(map(int, stats[label, :4]))
                if box[2] * box[3] < h * w * 0.65 and _overlap(prior_box, box) > 0.1:
                    seeds.append((box, ids[labels == label]))
        detections: list[JSON] = []
        seen: dict[tuple[int, ...], list[np.ndarray]] = {}
        for box, component in seeds:
            signature = tuple(box)
            if any(
                np.array_equal(component, prior) for prior in seen.get(signature, [])
            ):
                continue
            seen.setdefault(signature, []).append(component)
            x, y, bw, bh = box
            if bw * bh > h * w * 0.65:
                continue
            changed_ids = component[changed.ravel()[component]]
            pixels = f.reshape(-1, 3)[changed_ids if len(changed_ids) else component]
            colour = np.median(pixels, axis=0)
            uniform = float(np.mean(np.max(np.abs(pixels - colour), axis=1) < 8))
            if uniform > 0.85:
                if colour_index.count(colour) > h * w * 0.2:
                    continue
                ids, labels, stats = colour_index.touching(colour, component, box)
                eligible: np.ndarray = np.flatnonzero(stats[1:, 4] >= 4) + 1
                if len(eligible):
                    positions = np.asarray(np.searchsorted(ids, component))
                    valid = positions < len(ids)
                    positions, selected = positions[valid], component[valid]
                    positions = positions[ids[positions] == selected]
                    counts = np.bincount(labels[positions], minlength=len(stats))
                    label = int(eligible[np.argmax(counts[eligible])])
                    if not counts[label]:
                        continue
                    box = list(map(int, stats[label, :4]))
                    component = ids[labels == label]
            x, y, bw, bh = box
            if bw * bh > h * w * 0.65:
                continue
            fill = float(len(component) / (bw * bh))
            kind = "shape" if uniform > 0.85 and fill > 0.85 else "sprite"
            if kind == "shape" and (
                min(bw, bh) < 3 or bw * bh < 20 or max(bw, bh) > 30 * min(bw, bh)
            ):
                continue
            if (
                index == 0
                and kind == "sprite"
                and np.mean(changed.ravel()[component]) < 0.5
            ):
                continue
            if any(
                _overlap(d["box"], box) > 0.8
                and np.linalg.norm(d["colour"] - colour) < 30
                for d in detections
            ):
                continue
            detections.append(
                dict(box=box, colour=colour, kind=kind, fill=fill, uniform=uniform)
            )
        # A changing bar edge belongs to its already observed solid rectangle.
        detections.sort(
            key=lambda d: (d["kind"] != "shape", -d["box"][2] * d["box"][3])
        )
        accepted: list[JSON] = []
        for detection in detections:
            if any(
                _overlap(
                    [
                        d["box"][0] - 3,
                        d["box"][1] - 3,
                        d["box"][2] + 6,
                        d["box"][3] + 6,
                    ],
                    detection["box"],
                )
                > (0.15 if d["kind"] == "shape" else 0.9)
                for d in accepted
            ):
                continue
            accepted.append(detection)
        used: set[int] = set()
        for detection in accepted:
            box, colour = detection["box"], detection["colour"]
            candidates = [
                (_overlap(tr["value"]["keys"][-1]["box"], box), i, tr)
                for i, tr in enumerate(tracks)
                if i not in used
                and t - tr["t1"] < 0.6
                and np.linalg.norm(np.array(tr["value"]["colour"]) - colour) < 35
            ]
            match = max(candidates, key=lambda item: item[0]) if candidates else None
            if match and match[0] > 0.15:
                _, track_index, track = match
                # Identity and kind survive a partial residual at a changing edge.
            else:
                track_index = len(tracks)
                track = _finding(
                    detection["kind"],
                    t,
                    t,
                    dict(keys=[], colour=colour.tolist(), appear_time=t),
                    "connected foreground colour tracks; OCR excluded; motion compensated",
                    [],
                    {},
                    0.65,
                    [
                        "Overlapping or occluded regions can merge; colour and connectivity determine identity.",
                        "Appearance and reveal are bounded by decoded frame timestamps.",
                        "Temporal-majority foreground can contaminate the median; nearby same-colour strokes can merge.",
                    ],
                )
                tracks.append(track)
            used.add(track_index)
            track["value"]["keys"].append(dict(t=t, box=box))
            track["t1"] = t
            track["evidence"]["frames"].append(t)
            track["evidence"]["metric"]["occupancy"] = detection["fill"]
            track["evidence"]["metric"]["uniform"] = detection["uniform"]
    tracks = [
        tr
        for tr in _merge_strokes(tracks)
        if len(tr["value"]["keys"]) >= 3
        and (tr["kind"] != "sprite" or tr["t1"] - tr["t0"] >= 0.2)
        and (
            tr["kind"] != "sprite"
            or _rigid_sprite(tr, frames, times, all_poses=bool(stage_shapes))
        )
        and (
            tr["t0"] > times[0]
            # A later shot boundary is also an interval-relative appearance;
            # retain its solid primitives (e.g. bars introduced by a cut).
            or (tr["kind"] == "shape" and times[0] > 0)
            or np.max(np.ptp([k["box"] for k in tr["value"]["keys"]], axis=0)) > 2
        )
    ]
    for track in tracks:
        keys = track["value"]["keys"]
        areas = np.array([k["box"][2] * k["box"][3] for k in keys])
        reveal = next(
            k["t"] for k, area in zip(keys, areas) if area >= areas.max() * 0.95
        )
        if track["kind"] == "sprite":
            # Completion is the first sustained size plateau. A later one-pixel
            # drift or zoom must not move a completed reveal several seconds.
            for i, key in enumerate(keys):
                window = [k for k in keys[i:] if k["t"] - key["t"] <= 0.35]
                if len(window) >= 3 and window[-1]["t"] - key["t"] >= 0.28:
                    sizes = np.array([k["box"][2:] for k in window])
                    if np.max(np.ptp(sizes, axis=0)) <= 2:
                        reveal = key["t"]
                        break
            track["evidence"]["metric"]["reveal_method"] = (
                "first size plateau >=0.28s within 2 analysis pixels"
            )

        track["value"].update(
            appear_time=track["t0"],
            reveal_interval=[track["t0"], reveal],
            growth_keys=keys,
            size_segments=_size_segments(keys),
        )
        if len(keys) > 1:
            ts = np.array([k["t"] for k in keys])
            sizes = np.array([k["box"] for k in keys])
            design = np.column_stack([np.ones(len(ts)), ts - ts[0]])
            regression: Any = np.linalg.lstsq(design, sizes, rcond=None)
            coeff = regression[0]
            track["value"]["growth_keys"] = [
                dict(t=float(ts[0]), box=coeff[0].tolist()),
                dict(
                    t=float(ts[-1]),
                    box=(coeff[0] + coeff[1] * (ts[-1] - ts[0])).tolist(),
                ),
            ]
            track["evidence"]["metric"].update(
                growth_fit_residual_px=float(
                    np.sqrt(np.mean((design @ coeff - sizes) ** 2))
                ),
                growth_interpolation="linear",
            )
    sparse = _sparse_ink_sprites(frames, times)
    sprites = [tr for tr in tracks if tr["kind"] == "sprite"]
    for ink in sparse:

        def contained(track: JSON) -> bool:
            if track["t0"] < ink["t0"] or track["t1"] > ink["t1"]:
                return False
            keys = ink["value"]["keys"]
            for key in track["value"]["keys"]:
                box = [
                    float(
                        np.interp(
                            key["t"],
                            [k["t"] for k in keys],
                            [k["box"][i] for k in keys],
                        )
                    )
                    for i in range(4)
                ]
                x, y, bw, bh = key["box"]
                intersection = max(
                    0, min(x + bw, box[0] + box[2]) - max(x, box[0])
                ) * max(0, min(y + bh, box[1] + box[3]) - max(y, box[1]))
                if intersection / (bw * bh) < 0.8:
                    return False
            return True

        sprites = [tr for tr in sprites if not contained(tr)]
    return [tr for tr in tracks if tr["kind"] == "shape"], sprites + sparse


def audio(
    path: Path,
    start: float,
    duration: float,
    streams: list[JSON],
    model_path: Path | None,
) -> JSON:
    """Measure mono PCM RMS/peak and silence; transcribe with a local model only."""
    transcript: JSON = dict(
        status="skipped",
        reason="No local faster-whisper model supplied; downloads are disabled",
    )
    if not streams:
        return _finding(
            "audio",
            start,
            start + duration,
            dict(
                streams=[], transcript=dict(status="skipped", reason="No audio stream")
            ),
            "ffprobe",
            [],
            {},
            1.0,
            ["No audio stream to measure."],
        )
    raw = _run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-threads",
            "1",
            "-ss",
            str(start),
            "-i",
            str(path),
            "-t",
            str(duration),
            "-map",
            "0:a:0",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-f",
            "f32le",
            "-",
        ]
    )
    samples: Any = np.frombuffer(raw, "<f4")
    if not len(samples):
        raise MeasureError("empty_audio", "Audio stream yielded no PCM samples")
    rms = float(np.sqrt(np.mean(samples.astype(float) ** 2)))

    def db(v: float) -> float:
        return float(20 * math.log10(max(float(v), 1e-10)))

    windows = [samples[i : i + 320] for i in range(0, len(samples), 320)]
    levels = [db(np.sqrt(np.mean(v * v))) for v in windows]
    silences = []
    begin = None
    for i, level in enumerate(levels + [0.0]):
        if level < -45 and begin is None:
            begin = i * 0.02
        elif level >= -45 and begin is not None:
            if i * 0.02 - begin >= 0.1:
                silences.append(
                    dict(t0=start + begin, t1=min(start + i * 0.02, start + duration))
                )
            begin = None
    if model_path is not None:
        if not model_path.is_dir():
            raise MeasureError(
                "asr_model_missing",
                f"Local model directory does not exist: {model_path}",
            )
        try:
            from faster_whisper import WhisperModel
        except ImportError:
            transcript = dict(
                status="skipped", reason="faster-whisper is not installed"
            )
        else:
            try:
                model = WhisperModel(
                    str(model_path),
                    device="cpu",
                    compute_type="int8",
                    local_files_only=True,
                )
                segments, _ = model.transcribe(samples, beam_size=1)
                transcript = dict(
                    status="ok",
                    segments=[
                        dict(t0=start + s.start, t1=start + s.end, text=s.text)
                        for s in segments
                    ],
                )
            except Exception as exc:
                transcript = dict(
                    status="failed", reason=f"{type(exc).__name__}: {exc}"
                )
    return _finding(
        "audio",
        start,
        start + duration,
        dict(
            streams=streams,
            rms_dbfs=db(rms),
            peak_dbfs=db(np.max(np.abs(samples))),
            silences=silences,
            transcript=transcript,
        ),
        "ffmpeg PCM; 20ms RMS; silence below -45 dBFS for >=100ms",
        [],
        dict(sample_rate=16000, samples=len(samples), window_seconds=0.02),
        0.95,
        [
            "RMS dBFS is not EBU R128 LUFS; measurements downmix the first audio stream to mono."
        ],
    )


def _rescale(findings: list[JSON], factor: float) -> None:
    for f in findings:
        v = f["value"]
        _scale_geometry(v, 1 / factor)
        withheld = f["evidence"]["metric"].get("withheld_polygon")
        if withheld is not None:
            _scale_geometry({"geometry": withheld}, 1 / factor)
            withheld["key_box"] = [round(x / factor) for x in withheld["key_box"]]
        if "box" in v:
            v["box"] = [round(x / factor) for x in v["box"]]
        for key in v.get("keys", []):
            if "box" in key:
                key["box"] = [round(x / factor) for x in key["box"]]
            if "size_px" in key:
                key["size_px"] /= factor
        for segment in v.get("size_segments", []):
            segment["velocity_px_s"] = [x / factor for x in segment["velocity_px_s"]]
            segment["residual_px"] /= factor
        if v.get("growth_keys") is not v.get("keys"):
            for key in v.get("growth_keys", []):
                key["box"] = [x / factor for x in key["box"]]


def _full_width_ink(ink: np.ndarray, matched: np.ndarray, height: int) -> bool:
    """Require surviving ink in each glyph-height-wide horizontal segment.

    A cap-height spans roughly one wide glyph or two narrow ones. It preserves
    top/bottom wipes across letter shapes while detecting a missing final glyph
    or word. Empty spaces carry no claim and require no matching pixels.
    """
    columns = np.flatnonzero(ink.sum(axis=0))
    if not len(columns):
        return False
    left, right = int(columns[0]), int(columns[-1]) + 1
    count = max(1, math.ceil((right - left) / max(1, height)))
    for segment in np.array_split(np.arange(left, right), count):
        total = int(ink[:, segment].sum())
        if total and int(matched[:, segment].sum()) < max(1, total * 0.10):
            return False
    return True


def _refine_text_lifetimes(
    frames: list[np.ndarray],
    times: list[float],
    tracks: list[JSON],
    scheduled: set[float],
    camera_keys: list[JSON],
    identifiable: bool,
) -> int:
    """Extend contiguous, polarity-aware line ink on already decoded normal frames.

    Ten percent of reference ink must survive in rows/columns with >=65%
    agreement, with matched ink in every glyph-height-wide segment. This
    admits vertical wipes and dissolves but waits for horizontal reveals.
    Uncertified endpoints retain their OCR lifetime.
    Full envelopes come from the unobscured reference, never the crossing edge.
    Camera motion is used only when it also explains the observed text poses.
    """
    comparisons = 0
    clock = np.array(times)

    def matrix(t: float) -> np.ndarray:
        pose = {
            n: float(
                np.interp(t, [k["t"] for k in camera_keys], [k[n] for k in camera_keys])
            )
            for n in ("scale", "rotation", "tx", "ty")
        }
        angle = math.radians(pose["rotation"])
        a, b = pose["scale"] * math.cos(angle), pose["scale"] * math.sin(angle)
        return np.array([[a, -b, pose["tx"]], [b, a, pose["ty"]], [0, 0, 1]])

    for track in tracks:
        keys = track["value"]["keys"]
        if len(keys) < 2:
            continue
        moving = identifiable and bool(camera_keys)
        if moving:
            first, last = keys[0], keys[-1]
            x, y, w, h = first["box"]
            points = np.array([[x, y, 1], [x + w, y + h, 1]]).T
            mapped = matrix(last["t"]) @ np.linalg.inv(matrix(first["t"])) @ points
            actual = np.array(
                [last["box"][:2], np.add(last["box"][:2], last["box"][2:])]
            ).T
            moving = float(np.max(np.abs(mapped[:2] - actual))) <= 3
        # Similar lines in the same place (typing, replacement captions) cannot
        # be separated by a partial-ink test; retain independently read bounds.
        ambiguous = len({k["text"] for k in keys}) > 1 or any(
            other is not track
            and any(
                _overlap(k["box"], q["box"]) > 0.5
                for k in (keys[0], keys[-1])
                for q in (other["value"]["keys"][0], other["value"]["keys"][-1])
            )
            for other in tracks
        )
        if ambiguous or (
            not moving
            and max(abs(a - b) for a, b in zip(keys[0]["box"], keys[-1]["box"])) > 2
        ):
            continue
        width_rate = float(
            np.median(
                [
                    (q["box"][2] - k["box"][2]) / (q["t"] - k["t"])
                    for i, k in enumerate(keys)
                    for q in keys[i + 1 :]
                    if q["t"] > k["t"]
                ]
            )
        )
        additions = []
        uncertain = False
        for direction, seed in ((-1, keys[0]), (1, keys[-1])):
            index = int(np.argmin(np.abs(clock - seed["t"])))
            if abs(times[index] - seed["t"]) > 1e-5:
                continue
            x, y, w, h = seed["box"]
            pad = max(3, round(h * 0.3))
            left, top = max(0, x - pad), max(0, y - pad)
            right, bottom = (
                min(frames[0].shape[1], x + w + pad),
                min(frames[0].shape[0], y + h + pad),
            )
            reference: np.ndarray = frames[index][top:bottom, left:right].astype(
                np.float32
            )
            if min(reference.shape[:2]) < 3:
                continue
            surround = np.median(
                np.concatenate(
                    (reference[0], reference[-1], reference[:, 0], reference[:, -1])
                ),
                axis=0,
            )
            contrast = np.array(seed["colour"]) - surround
            channel = int(np.argmax(np.abs(contrast)))
            polarity = 1 if contrast[channel] >= 0 else -1
            gray = reference[:, :, channel]
            high = polarity * (gray - cv2.GaussianBlur(gray, (0, 0), 1.5))
            threshold = max(2.0, float(np.percentile(high, 95)) * 0.20)
            ink = (high > threshold).astype(np.uint8)
            # Only components meeting the original envelope belong to the line.
            count, labels, stats, _ = cv2.connectedComponentsWithStats(ink)
            selected = np.zeros_like(ink)
            clipped = 0
            for label in range(1, count):
                bx, by, bw, bh, area = stats[label]
                inside = int(
                    np.count_nonzero(
                        labels[
                            max(0, y - top) : min(labels.shape[0], y + h - top),
                            max(0, x - left) : min(labels.shape[1], x + w - left),
                        ]
                        == label
                    )
                )
                if area >= 2 and inside >= area * 0.5:
                    selected[labels == label] = 1
                    if (
                        bx == 0
                        or by == 0
                        or bx + bw == ink.shape[1]
                        or by + bh == ink.shape[0]
                    ):
                        clipped += int(area)
            ink = selected
            if int(ink.sum()) < 12:
                continue
            _, _, iw, ih = cv2.boundingRect(ink)
            glyph_heights = [
                int(bh)
                for bx, by, bw, bh, area in stats[1:]
                if bh >= h * 0.55 and area >= 2
            ]
            glyph_height = (
                max(h, round(float(np.median(glyph_heights)))) if glyph_heights else h
            )
            if (
                iw < w * 0.6
                or ih < h * 0.6
                or (not moving and clipped > ink.sum() * 0.25)
            ):
                uncertain = True
                break
            # The confirmed native line envelope survives downsampling better
            # than thresholded antialiasing fringes or neighbouring artwork.
            full_box = seed["box"].copy()
            origin = matrix(seed["t"]) if moving else np.eye(3)

            def observe(j: int) -> tuple[bool, list[int]]:
                nonlocal comparisons, uncertain
                comparisons += 1
                transform = (
                    matrix(times[j]) @ np.linalg.inv(origin) if moving else np.eye(3)
                )
                if moving:
                    # Measured line widths calibrate the camera's scale across
                    # foreground/background registration support changes.
                    # Median pair slopes reject a single clipped OCR envelope.
                    width = w + width_rate * (times[j] - seed["t"])
                    if times[j] < keys[0]["t"] or times[j] > keys[-1]["t"]:
                        # Extrapolated OCR widths cannot certify subpixel growth;
                        # cap that correction to one analysis pixel.
                        width = float(np.clip(width, w - 1, w + 1))
                    ratio = (
                        width
                        / w
                        / max(1e-6, math.hypot(transform[0, 0], transform[1, 0]))
                    )
                    if 0.95 <= ratio <= 1.05:
                        centre = np.array([x + w / 2, y + h / 2])
                        transform[:2, 2] += transform[:2, :2] @ centre * (1 - ratio)
                        transform[:2, :2] *= ratio
                corners = np.array(
                    [
                        [full_box[0], full_box[1], 1],
                        [full_box[0] + full_box[2], full_box[1] + full_box[3], 1],
                    ]
                ).T
                mapped = transform @ corners
                measured = [
                    round(mapped[0, 0]),
                    round(mapped[1, 0]),
                    round(mapped[0, 1] - mapped[0, 0]),
                    round(mapped[1, 1] - mapped[1, 0]),
                ]
                # A camera can follow the surround while a revealed line has
                # independent translation. Register its ink in a bounded local
                # neighbourhood, preserving the complete reference envelope.
                local = transform @ np.array([[1, 0, left], [0, 1, top], [0, 0, 1]])
                margin = max(6, round(h * 0.5))
                local[:2, 2] -= local[:2, :2] @ np.array([margin, margin])
                tile = cv2.warpAffine(
                    frames[j][:, :, channel],
                    local[:2].astype(np.float32),
                    (right - left + 2 * margin, bottom - top + 2 * margin),
                    flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP,
                ).astype(np.float32)
                high = polarity * (tile - cv2.GaussianBlur(tile, (0, 0), 1.5))
                cutoff = max(1.5, min(threshold, float(np.percentile(high, 95)) * 0.25))
                other = (high > cutoff).astype(np.uint8)
                # Normalised ink correlation chooses translation without a new
                # camera solve, decode, or reading. The original camera remains
                # unchanged and still supplies scale and rotation.
                score = cv2.matchTemplate(
                    other.astype(np.float32),
                    ink.astype(np.float32),
                    cv2.TM_CCORR_NORMED,
                )
                _, peak, _, position = cv2.minMaxLoc(score)
                dx, dy = position
                region = other[dy : dy + ink.shape[0], dx : dx + ink.shape[1]]
                match = ink & region
                support = 0
                for axis in (0, 1):
                    total = ink.sum(axis=axis)
                    shared = match.sum(axis=axis)
                    valid = (total >= 2) & (shared >= total * 0.65)
                    support = max(support, int(shared[valid].sum()))
                precision = float(
                    (region & cv2.dilate(ink, np.ones((3, 3), np.uint8))).sum()
                ) / max(1, int(region.sum()))
                offset = transform[:2, :2] @ np.array([dx - margin, dy - margin])
                present = (
                    support >= max(4, int(ink.sum()) * 0.10)
                    and precision >= 0.55
                    and peak >= 0.35
                    and _full_width_ink(
                        ink,
                        ink & cv2.dilate(region, np.ones((3, 3), np.uint8)),
                        glyph_height,
                    )
                )
                if (
                    present
                    and not moving
                    and region.sum() >= ink.sum() * 0.7
                    and peak < 0.65
                ):
                    # Dense mismatching ink is deformation/scale ambiguity,
                    # whereas a wipe leaves a matching subset of the template.
                    uncertain = True
                    return False, measured
                if present and not moving and float(np.max(np.abs(offset))) > 1:
                    uncertain = True
                    return False, measured
                measured[0] += round(offset[0])
                measured[1] += round(offset[1])
                return present, measured

            present, _ = observe(index)
            if not present:
                continue
            endpoint, endpoint_box = index, full_box
            j = index + direction
            # A scheduled sample with absent ink terminates the search. Walking
            # every intervening normal frame establishes continuity independently
            # of whether OCR happened to read the line at that scheduled sample.
            while 0 <= j < len(times):
                present, box = observe(j)
                if not present:
                    break
                endpoint, endpoint_box = j, box
                j += direction
            if endpoint != index:
                additions.append(dict(seed, t=times[endpoint], box=endpoint_box))
        if additions and not uncertain:
            keys = sorted(keys + additions, key=lambda k: k["t"])
            track["value"]["keys"] = keys
            track["t0"], track["t1"] = keys[0]["t"], keys[-1]["t"]
            track["evidence"]["frames"] = [k["t"] for k in keys]
            track["evidence"]["metric"]["samples"] = len(keys)
    return comparisons


def _cover_inversions(
    tracks: list[JSON],
    frames: list[np.ndarray],
    times: list[float],
    a: int,
    b: int,
    inversions: dict[int, tuple[int, float]],
    factor: float,
) -> None:
    """Continue a visible track using its matched normal neighbour's pose.

    Only normal frames supply geometry/colour evidence. A locally unchanged
    crop certifies the existing box; no inverted image enters a measurement.
    Inferred lifetime extensions do not add an OCR or geometry observation.
    """
    for i in range(a, b):
        if i not in inversions:
            continue
        j = inversions[i][0]
        if not a <= j < b:
            continue
        for track in tracks:
            keys = track["value"].get("keys", [])
            if not keys or track["t0"] <= times[i] <= track["t1"]:
                continue
            key = min(keys, key=lambda key: abs(key["t"] - times[j]))
            if abs(key["t"] - times[j]) > 0.6:
                continue
            reference = min(range(a, b), key=lambda k: abs(times[k] - key["t"]))
            if reference in inversions:
                continue
            x, y, w, h = [round(v * factor) for v in key["box"]]
            first = frames[reference][y : y + h, x : x + w]
            last = frames[j][y : y + h, x : x + w]
            if not first.size or float(cv2.absdiff(first, last).mean()) > 8:
                continue
            if track["kind"] == "text":
                a_gray = cv2.cvtColor(first, cv2.COLOR_RGB2GRAY).astype(np.float32)
                b_gray = cv2.cvtColor(last, cv2.COLOR_RGB2GRAY).astype(np.float32)
                sign = (
                    1
                    if float(np.mean(key["colour"])) >= float(np.median(a_gray))
                    else -1
                )
                ink = (
                    sign * (a_gray - cv2.GaussianBlur(a_gray, (0, 0), 1.5)) > 2
                ).astype(np.uint8)
                match = ink & (
                    sign * (b_gray - cv2.GaussianBlur(b_gray, (0, 0), 1.5)) > 1.5
                )
                if not _full_width_ink(ink, match, h):
                    continue
            if times[i] < track["t0"]:
                track["t0"] = times[i]
                if "appear_time" in track["value"]:
                    track["value"]["appear_time"] = times[i]
            else:
                track["t1"] = times[i]


def measure(
    path: Path,
    start: float,
    duration: float,
    rights: str,
    output: Path | None = None,
    asr_model: Path | None = None,
) -> JSON:
    """Measure an interval and write evidence/contact sheet with private modes."""
    if rights not in ("own", "licensed", "third-party"):
        raise MeasureError(
            "invalid_rights", "Declare rights as own, licensed or third-party"
        )
    if (
        not math.isfinite(start)
        or not math.isfinite(duration)
        or start < 0
        or duration <= 0
    ):
        raise MeasureError(
            "invalid_interval", "start must be finite and >=0; duration finite and >0"
        )
    meta, stream = _probe(Path(path))
    try:
        total = float(stream.get("duration") or meta["format"]["duration"])
        rate = Fraction(stream.get("avg_frame_rate", "0/1")) or Fraction(
            stream["r_frame_rate"]
        )
        fps = f"{rate.numerator}/{rate.denominator}"
    except (ValueError, KeyError, ZeroDivisionError) as exc:
        raise MeasureError(
            "invalid_metadata", f"Cannot determine duration/fps: {exc}"
        ) from exc
    if start >= total:
        raise MeasureError(
            "start_past_end", f"start {start} is past video duration {total}"
        )
    end = min(total, start + duration)
    rows = scene_scores(Path(path), stream["index"], start, end)
    frames, factor = _decode(Path(path), stream, rows)
    pts_offset = rows[0]["t"] - rows[0]["frame"] / float(rate)
    for i, row in enumerate(rows):
        row["pts"] = row["t"]
        row["t"] = i / float(rate)
    times = [v["t"] for v in rows]
    out = (
        Path(output)
        if output is not None
        else Path(__file__).resolve().parents[2]
        / "generated/video-rea"
        / uuid.uuid4().hex
    )
    out.mkdir(parents=True, exist_ok=True, mode=0o700)
    out.chmod(0o700)
    audio_streams = [s for s in meta["streams"] if s["codec_type"] == "audio"]
    findings = [
        _finding(
            "project",
            0,
            end - start,
            dict(
                pts_offset=pts_offset,
                source_start_frame=rows[0]["frame"],
                width=stream["width"],
                height=stream["height"],
                fps=fps,
                duration=total,
                interval_duration=end - start,
                audio_streams=audio_streams,
            ),
            "ffprobe stream and format JSON; ffmpeg raw RGB frame decoding",
            [],
            dict(decoded_frames=len(frames), decoder="ffmpeg"),
            1.0,
            ["Container duration may include audio padding."],
        )
    ]
    negative_candidates: set[int] = set()
    raw_breaks = _raw_cut_breaks(frames, rows, negative_candidates)
    inversions = negative_frames(frames, negative_candidates)
    breaks = cut_breaks(frames, rows, inversions, raw_breaks)
    lighting = lighting_changes(frames, rows, inversions)
    spans = gradual_spans(frames, rows, breaks)
    breaks = {
        i: value
        for i, value in breaks.items()
        if not any(a <= i <= b for a, b in spans)
    }
    boundaries = [0] + sorted(breaks) + [len(rows)]
    statuses = []
    scratch_root = Path(__file__).resolve().parents[2] / "_tmp"
    scratch_root.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=scratch_root) as tmp:
        prepared: list[JSON] = []
        native_numbers: list[int] = []
        for a, b in zip(boundaries, boundaries[1:]):
            normal = [i for i in range(a, b) if i not in inversions]
            shot_rows = [rows[i] for i in normal]
            shot_frames = [frames[i] for i in normal]
            shot_times = [times[i] for i in normal]
            t0 = times[a]
            t1 = times[b] if b < len(times) else end - start
            gradual = [
                dict(t0=times[first], t1=times[last], type="possible wipe / dissolve")
                for first, last in spans
                if a <= first and last < b
            ]
            # Scene-score differences cancel during constant-rate fades. A sustained
            # monotonic luminance ramp supplies a separate, explicitly heuristic flag.
            luma = np.array([float(np.mean(f)) for f in shot_frames])
            if not gradual and len(luma) >= 4 and abs(luma[-1] - luma[0]) > 20:
                delta = np.diff(luma)
                sign = np.sign(luma[-1] - luma[0])
                if float(np.mean(delta * sign > 0.1)) > 0.8:
                    gradual.append(
                        dict(
                            t0=shot_times[0],
                            t1=shot_times[-1],
                            type="possible fade / sustained luminance ramp",
                        )
                    )
            shot_finding = _finding(
                "shot",
                t0,
                t1,
                dict(
                    start_frame=rows[a]["frame"],
                    gradual_transitions=gradual,
                    element_changes=[
                        change for change in lighting if t0 < change["t"] < t1
                    ],
                ),
                "ffmpeg scene score >=0.30 or difference impulse with similarity break; normalised edge veto; <3-frame separate-view test; sustained luminance ramps",
                shot_times,
                dict(
                    scores=rows[a:b],
                    cut_threshold=0.3,
                    cut_evidence=breaks.get(a, {}),
                ),
                0.95,
                [
                    "Normalised edge cosine >=0.82 and bidirectional support >=0.75 identify lighting changes; rapid motion and gradual flags remain heuristic.",
                    *(
                        [
                            f"Boundary at frame {rows[a]['frame']} ({t0:.6f}s) is ambiguous: low-texture graphics can represent an element change or a different view; retained as a cut from the available evidence."
                        ]
                        if a in breaks
                        and min(
                            float(_texture(frames[a - 1]).mean()),
                            float(_texture(frames[a]).mean()),
                        )
                        < 0.15
                        else []
                    ),
                    *[
                        f"Ambiguous scene-score flag at frame {rows[i]['frame']} ({times[i]:.6f}s): persistent background supports a foreground element change rather than a cut."
                        for i in range(max(1, a), b)
                        if rows[i]["score"] >= 0.3
                        and i not in breaks
                        and not any(first <= i <= last for first, last in spans)
                    ],
                ],
            )
            if any(i in inversions for i in range(a, b)):
                shot_finding["value"]["inversions"] = [
                    dict(
                        t0=times[i],
                        t1=times[i + 1] if i + 1 < len(times) else end - start,
                        mae=inversions[i][1],
                    )
                    for i in range(a, b)
                    if i in inversions
                ]
            # Dense frames retain onset precision; camera/overlay analysis is sampled at 2 fps plus shot end.
            scheduled_times = times[a:b]
            sample = [0] + [
                i
                for i in range(1, len(scheduled_times))
                if scheduled_times[i] - scheduled_times[0] >= 0.5
                and int((scheduled_times[i] - scheduled_times[0]) * 2)
                > int((scheduled_times[i - 1] - scheduled_times[0]) * 2)
            ]
            if sample[-1] != len(scheduled_times) - 1:
                sample.append(len(scheduled_times) - 1)
            scheduled = [a + i for i in sample]

            def normal_index(i: int) -> int:
                return min(
                    range(len(normal)), key=lambda j: (abs(normal[j] - i), normal[j])
                )

            sample = sorted({normal_index(i) for i in scheduled})
            stage_shapes = _stage_shape_tracks(shot_frames, shot_times, t1)
            if stage_shapes:
                clean = [
                    i
                    for i, frame in enumerate(shot_frames)
                    if frame[:4, :4].max() <= 35
                ]
                sample = sorted(
                    {
                        min(
                            clean, key=lambda j: (abs(shot_times[j] - shot_times[i]), j)
                        )
                        for i in sample
                    }
                )
            sf = [shot_frames[i] for i in sample]
            st = [shot_times[i] for i in sample]
            mask, boxes = overlays(sf, 2 * factor)
            boxes = [
                box
                for box in boxes
                if _stable_panel(shot_frames, box["box"], 2 * factor)
            ]
            mask[:] = 0
            for box in boxes:
                x, y, bw, bh = box["box"]
                mask[y : y + bh, x : x + bw] = 1
            camera_mask = camera_exclusions(sf, mask)
            panel_camera = _stage_camera(stage_shapes, shot_times)
            keys, metric, limits = panel_camera or camera(sf, st, camera_mask)
            _refine_alpha(sf, keys, boxes)
            readings: dict[tuple, str] = {}
            ocr_boxes = [v["box"].copy() for v in boxes]
            texts, status = ocr_tracks(sf, st, ocr_boxes, Path(tmp), readings)
            shapes, sprites = events(
                shot_frames,
                shot_times,
                mask,
                keys,
                texts,
                [box["box"] for box in boxes],
                stage_shapes,
            )
            layout, layout_status = still_layout(
                sf,
                st,
                texts,
                t1,
                [box["box"] for box in boxes if box["alpha"] < 0.95]
                + [key["box"] for tr in stage_shapes for key in tr["value"]["keys"]],
            )
            layout = [
                item
                for item in layout
                if not any(
                    _overlap(item["value"]["box"], key["box"]) > 0.8
                    and _area_ratio(item["value"]["box"], key["box"]) > 0.8
                    and np.linalg.norm(
                        np.array(item["value"]["colour"]) - old["value"]["colour"]
                    )
                    < 25
                    for old in shapes
                    for key in old["value"]["keys"]
                )
            ]
            for item in layout:
                item["limitations"] += layout_status["limitations"]
            shapes += layout
            shapes += stage_shapes
            needs_source = bool(shutil.which("tesseract")) and factor < 0.5
            confirmation_samples = (
                sorted(
                    {
                        normal_index(
                            min(
                                range(a, b),
                                key=lambda j: abs(times[j] - (times[i] + 0.25)),
                            )
                        )
                        for i in scheduled
                        if times[i] + 0.25 < t1
                    }
                    - set(sample)
                )
                if needs_source
                else []
            )
            text_samples = (
                sorted(set(sample + confirmation_samples)) if needs_source else []
            )
            wanted = _source_frame_indices(
                shot_rows, boxes, shapes, texts, text_samples
            )
            sprite_poses = _sparse_native_keys(sprites, shot_rows)
            selected = sorted(set(wanted) | set(sprite_poses))
            native_numbers.extend(shot_rows[i]["frame"] for i in selected)
            prepared.append(
                dict(
                    a=a,
                    b=b,
                    normal=normal,
                    rows=shot_rows,
                    shot=shot_finding,
                    sample=sample,
                    confirmation_samples=confirmation_samples,
                    scheduled_text_times={
                        shot_times[normal_index(i)] for i in scheduled
                    },
                    wanted=wanted,
                    selected=selected,
                    sprite_poses=sprite_poses,
                    text_samples=text_samples,
                    boxes=boxes,
                    shapes=shapes,
                    sprites=sprites,
                    keys=keys,
                    metric=metric,
                    limits=limits,
                    texts=texts,
                    status=status,
                    readings=readings,
                    ocr_boxes=ocr_boxes,
                )
            )
        # A single ordered stream serves every shot. Only the current shot's OCR
        # pages are retained; parser-limited selections still split in decode_selected.
        native_frames = (
            decode_selected(Path(path), stream, native_numbers)
            if native_numbers
            else iter(())
        )
        for shot in prepared:
            a, b = shot["a"], shot["b"]
            normal, shot_rows = shot["normal"], shot["rows"]
            shot_times = [times[i] for i in normal]
            t0, t1 = shot["shot"]["t0"], shot["shot"]["t1"]
            findings.append(shot["shot"])
            sample, confirmation_samples = shot["sample"], shot["confirmation_samples"]
            sf, st = (
                [frames[normal[i]] for i in sample],
                [times[normal[i]] for i in sample],
            )
            boxes, shapes, sprites = shot["boxes"], shot["shapes"], shot["sprites"]
            keys, metric, limits = shot["keys"], shot["metric"], shot["limits"]
            texts, status = shot["texts"], shot["status"]
            readings, ocr_boxes = shot["readings"], shot["ocr_boxes"]
            full_samples: dict[int, np.ndarray] = {}
            geometry_frames = _sparse_source_frames(
                islice(native_frames, len(shot["selected"])),
                shot_rows,
                shot["wanted"],
                shot["sprite_poses"],
                factor,
            )
            source_geometry(
                Path(path),
                stream,
                shot_rows,
                factor,
                boxes,
                shapes,
                keys,
                texts,
                shot["text_samples"],
                full_samples,
                geometry_frames,
            )
            # source_geometry can return early for a sprite-only shot.
            for _ in geometry_frames:
                pass
            shapes = [
                shape
                for shape in shapes
                if not shape["method"].startswith("still-layout")
                or (
                    shape["value"].get("geometry", {}).get("type")
                    in ("rectangle", "rounded_rectangle")
                    and (
                        shape["value"]["geometry"].get("radius_px", 0)
                        < 0.45 * min(shape["value"]["box"][2:])
                        or max(shape["value"]["box"][2:])
                        >= 1.25 * min(shape["value"]["box"][2:])
                    )
                    and not _surround_background(shape, sf, st)
                    and not _text_shape(shape, texts)
                )
            ]
            for k in keys:
                k["tx"] /= factor
                k["ty"] /= factor
            for k in metric["keyframes"]:
                k["tx"] /= factor
                k["ty"] /= factor
            metric["fit_residual_px"] /= factor
            findings.append(
                _finding(
                    "camera",
                    t0,
                    t1,
                    dict(
                        samples=keys,
                        keyframes=metric.pop("keyframes"),
                        identifiable=metric["identifiable"],
                        reason=metric["reason"],
                    ),
                    "certified panel exterior similarity; width and intact centre; retained step poses"
                    if metric.get("registration_method") == "panel exterior"
                    else "normalized-correlation similarity with free rotation; static-overlay mask excluded",
                    st,
                    metric,
                    0.85 if not limits else 0.2,
                    limits
                    + [
                        "Transforms are relative to shot first frame; parallax, independently moving backgrounds and non-similarity motion can invalidate the fit."
                    ],
                )
            )
            regions = []
            for box in boxes:
                value = {k: v for k, v in box.items() if k != "limitations"}
                regions.append(
                    _finding(
                        "overlay",
                        t0,
                        t1,
                        value,
                        "static edges and temporal attenuation; " + box["alpha_method"],
                        st,
                        dict(residual=box["residual"]),
                        0.65,
                        box["limitations"]
                        + [
                            "Every decoded source frame retains its box edges within 2 px and its interior mean RGB within an 8/255 per-channel range."
                        ],
                    )
                )
            if full_samples:
                refined, _ = _line_ocr_tracks(
                    sf, st, ocr_boxes, Path(tmp), whole_frame=False, readings=readings
                )
                texts = _source_texts(
                    [full_samples[i] for i in sample],
                    st,
                    refined,
                    factor,
                    Path(tmp),
                    photographic=False
                    if metric.get("registration_method") == "panel exterior"
                    else bool(metric["identifiable"]),
                    graphic_panels=metric.get("registration_method")
                    == "panel exterior",
                    overlay_regions=[
                        [round(v / factor) for v in box["box"]] for box in boxes
                    ],
                    extra_samples={
                        shot_times[i]: full_samples[i] for i in confirmation_samples
                    },
                )
                if metric.get("registration_method") == "panel exterior":
                    # Exposure substitutions support consensus, while published
                    # text poses retain the shot-bound OCR/confirmation cadence.
                    text_key_times = shot["scheduled_text_times"] | {
                        shot_times[i] for i in confirmation_samples
                    }
                    for tr in texts:
                        tr["value"]["keys"] = [
                            k for k in tr["value"]["keys"] if k["t"] in text_key_times
                        ]
                        if tr["value"]["keys"]:
                            tr["t0"], tr["t1"] = (
                                tr["value"]["keys"][0]["t"],
                                tr["value"]["keys"][-1]["t"],
                            )
                            tr["evidence"]["frames"] = [
                                k["t"] for k in tr["value"]["keys"]
                            ]
                            tr["evidence"]["metric"]["samples"] = len(
                                tr["value"]["keys"]
                            )
                status["source_ocr_call_cap"] = SOURCE_OCR_CALL_CAP
            statuses.append(dict(t0=t0, t1=t1, **status))
            texts = [tr for tr in texts if len(tr["value"]["keys"]) > 1]
            _refine_text_lifetimes(
                [frames[i] for i in normal],
                shot_times,
                texts,
                shot["scheduled_text_times"],
                [
                    dict(k, tx=k["tx"] * factor, ty=k["ty"] * factor)
                    for k in findings[-1]["value"]["keyframes"]
                ],
                bool(metric["identifiable"]),
            )
            regions += texts + shapes + sprites
            _rescale(regions, factor)
            _cover_inversions(regions, frames, times, a, b, inversions, factor)
            findings += regions
            # Do not carry native OCR frames into the next shot's segmentation.
            full_samples.clear()
        # Exhaust the stream so ffmpeg exit status is checked after its last yield.
        next(native_frames, None)
    # Audio decoding uses source time; all evidence times use the interval clock.
    sound = audio(Path(path), start, end - start, audio_streams, asr_model)
    sound["t0"], sound["t1"] = 0, end - start
    for silence in sound["value"].get("silences", []):
        silence["t0"] -= start
        silence["t1"] -= start
    for segment in sound["value"]["transcript"].get("segments", []):
        segment["t0"] -= start
        segment["t1"] -= start
    findings.append(sound)
    for i, f in enumerate(findings):
        f["id"] = f"{f['kind']}-{i + 1:04d}"
    document = dict(
        schema="video-rea-evidence/1",
        schema_version="1.0.0",
        rights=rights,
        source=str(Path(path).resolve()),
        interval=dict(start=start, end=end),
        policy=dict(
            mode="study" if rights == "third-party" else "recreation",
            source_assets_allowed=rights != "third-party",
            scene_emitted=False,
            contact_sheet="analysis evidence only; never a scene asset",
        ),
        stages=dict(text=statuses),
        findings=findings,
    )
    # Contact sheet is evidence, including in study mode. No source asset is emitted.
    chosen = np.unique(np.linspace(0, len(frames) - 1, min(12, len(frames)), dtype=int))
    tw = 240
    th = round(frames[0].shape[0] * tw / frames[0].shape[1])
    sheet = Image.new(
        "RGB",
        (tw * min(4, len(chosen)), (th + 24) * math.ceil(len(chosen) / 4)),
        (32, 32, 32),
    )
    draw = ImageDraw.Draw(sheet)
    for n, i in enumerate(chosen):
        x = (n % 4) * tw
        y = (n // 4) * (th + 24)
        sheet.paste(Image.fromarray(frames[i]).resize((tw, th)), (x, y))
        draw.text((x + 4, y + th + 3), f"{times[i]:.3f}s", fill="white")
    old = os.umask(0o077)
    try:
        (out / "evidence.json").write_text(
            json.dumps(document, indent=2, allow_nan=False) + "\n"
        )
        (out / "evidence.json").chmod(0o600)
        sheet.save(out / "contact-sheet.png")
        (out / "contact-sheet.png").chmod(0o600)
    finally:
        os.umask(old)
    return document
