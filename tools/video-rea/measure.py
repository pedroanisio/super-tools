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
from fractions import Fraction
from pathlib import Path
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


def _run(args: list[str], data: bytes | None = None) -> bytes:
    try:
        p = subprocess.run(args, input=data, capture_output=True, check=False)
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


SELECT_TERMS_PER_PASS = 40
"""ffmpeg's expression parser rejects sums of roughly a hundred terms."""


def _select_expression(frames: list[int]) -> str:
    """Build a select expression from sorted frame numbers, one term per run."""
    terms: list[list[int]] = []
    for n in frames:
        if terms and n == terms[-1][1] + 1:
            terms[-1][1] = n
        else:
            terms.append([n, n])
    return "+".join(f"eq(n,{a})" if a == b else f"between(n,{a},{b})" for a, b in terms)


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


def source_geometry(
    path: Path,
    stream: JSON,
    rows: list[JSON],
    factor: float,
    boxes: list[JSON],
    shapes: list[JSON],
    keys: list[JSON],
    texts: list[JSON] | None = None,
) -> None:
    """Stream source-resolution edges, glyph colours and motion-exposed plates."""
    if not boxes and not shapes and not texts:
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
    wanted = sorted(
        set(range(len(rows)) if boxes else []) | set(shape_keys) | set(text_keys)
    )
    still_poses: dict[tuple[int, tuple[int, ...]], list[int]] = {}
    background_shapes: set[int] = set()
    full_frames: list[np.ndarray] = []
    full_keys: list[JSON] = []
    full_boxes = [dict(b, box=[round(v / factor) for v in b["box"]]) for b in boxes]
    panel_colours: list[list[np.ndarray]] = [[] for _ in boxes]
    panel_valid = [True for _ in boxes]
    by_frame = {rows[i]["frame"]: i for i in wanted}
    for number, frame in decode_selected(
        path, stream, [rows[i]["frame"] for i in wanted]
    ):
        i = by_frame[number]
        for key in text_keys.get(i, []):
            key["colour"] = _glyph_colour(
                frame, [round(v / factor) for v in key["box"]]
            )
        for key, shape in shape_keys.get(i, []):
            coarse = [round(v / factor) for v in key["box"]]
            if shape["method"].startswith("still-layout"):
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


def lighting_changes(frames: list[np.ndarray], rows: list[JSON]) -> list[JSON]:
    """Report >=8/255 RGB impulses over >=70% of pixels with unchanged edges."""
    changes = []
    for i in range(1, len(frames)):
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


def cut_breaks(frames: list[np.ndarray], rows: list[JSON]) -> dict[int, JSON]:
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
        labels = np.argmin(np.sum((pixels[:, None] - centres) ** 2, axis=2), axis=1)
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
    frames: list[np.ndarray], times: list[float], boxes: list[list[int]], scratch: Path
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


def _rigid_sprite(track: JSON, frames: list[np.ndarray], times: list[float]) -> bool:
    """A textured asset must preserve its pixels after box alignment.

    Check the near-complete reveal at native resolution up to 96px. An RMS
    Accept RMS <=8 display levels, or spatial correlation >=0.9 when
    antialiasing/exposure changes preserve the asset's structure.
    """
    keys = track["value"]["keys"]
    area = max(k["box"][2] * k["box"][3] for k in keys)
    complete = [k for k in keys if k["box"][2] * k["box"][3] >= area * 0.8]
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
    return bool(np.median(correlations) >= 0.9)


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


def events(
    frames: list[np.ndarray],
    times: list[float],
    mask: np.ndarray,
    camera_keys: list[JSON] | None = None,
    texts: list[JSON] | None = None,
    excluded_regions: list[list[int]] | None = None,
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
    tracks: list[JSON] = []
    for index, (frame, t) in enumerate(zip(frames, times)):
        f: np.ndarray = frame.astype(np.float32)
        matrix = transform(t)
        first = cv2.warpAffine(reference, matrix, (w, h), borderMode=cv2.BORDER_REFLECT)
        first = np.where(mask[:, :, None] > 0, reference, first)
        valid_warp = cv2.warpAffine(np.ones((h, w), np.uint8), matrix, (w, h))
        allowed = (excluded == 0) & ((overlay_excluded == 0) | (np.ptp(f, axis=2) > 50))
        observed = cv2.warpAffine(common, matrix, (w, h), flags=cv2.INTER_NEAREST)
        uncertainty = cv2.warpAffine(
            tolerance, matrix, (w, h), borderMode=cv2.BORDER_REFLECT
        )
        low = cv2.warpAffine(lower, matrix, (w, h), borderMode=cv2.BORDER_REFLECT)
        high = cv2.warpAffine(upper, matrix, (w, h), borderMode=cv2.BORDER_REFLECT)
        residual = np.maximum(low - f, f - high).max(axis=2)
        colour_index = _ColourIndex(frame, allowed)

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
        and (tr["kind"] != "sprite" or _rigid_sprite(tr, frames, times))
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
    return [tr for tr in tracks if tr["kind"] == "shape"], [
        tr for tr in tracks if tr["kind"] == "sprite"
    ]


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
    breaks = cut_breaks(frames, rows)
    lighting = lighting_changes(frames, rows)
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
        for a, b in zip(boundaries, boundaries[1:]):
            shot_frames = frames[a:b]
            shot_times = times[a:b]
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
            findings.append(
                _finding(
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
            )
            # Dense frames retain onset precision; camera/overlay analysis is sampled at 2 fps plus shot end.
            sample = [0] + [
                i
                for i in range(1, len(shot_times))
                if shot_times[i] - shot_times[0] >= 0.5
                and int((shot_times[i] - shot_times[0]) * 2)
                > int((shot_times[i - 1] - shot_times[0]) * 2)
            ]
            if sample[-1] != len(shot_times) - 1:
                sample.append(len(shot_times) - 1)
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
            keys, metric, limits = camera(sf, st, camera_mask)
            _refine_alpha(sf, keys, boxes)
            texts, status = ocr_tracks(sf, st, [v["box"] for v in boxes], Path(tmp))
            shapes, sprites = events(
                shot_frames,
                shot_times,
                mask,
                keys,
                texts,
                [box["box"] for box in boxes],
            )
            layout, layout_status = still_layout(
                sf, st, texts, t1, [box["box"] for box in boxes if box["alpha"] < 0.95]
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
            source_geometry(
                Path(path), stream, rows[a:b], factor, boxes, shapes, keys, texts
            )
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
                    "normalized-correlation similarity with free rotation; static-overlay mask excluded",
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
            statuses.append(dict(t0=t0, t1=t1, **status))
            regions += texts + shapes + sprites
            _rescale(regions, factor)
            findings += regions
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
