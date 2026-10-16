"""Local video measurements with explicit uncertainty and source-time evidence.

Camera transforms map the first frame of each shot into the current frame.
No scene, plate, sprite or audio assets are exported by this V1 module.
"""

from __future__ import annotations

import csv
from fractions import Fraction
import io
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from typing import Any
import uuid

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


def overlays(frames: list[np.ndarray]) -> tuple[np.ndarray, list[JSON]]:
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
    edges = cv2.Canny(med, 25, 65)
    edges = cv2.morphologyEx(edges, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    contours, _ = cv2.findContours(edges, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    candidates = []
    for c in contours:
        x, y, bw, bh = cv2.boundingRect(c)
        area = cv2.contourArea(c)
        if bw >= 20 and bh >= 15 and bw * bh < h * w * 0.7 and area > bw * bh * 0.65:
            candidates.append([x, y, bw, bh])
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
        x, y, bw, bh = box
        if np.mean(mask[y : y + bh, x : x + bw]) > 0.5:
            continue
        # Compare interior texture to a surrounding ring, removing boundaries.
        inside = np.zeros((h, w), bool)
        inside[y + 3 : y + bh - 3, x + 3 : x + bw - 3] = True
        ring = np.zeros_like(inside)
        ring[
            max(0, y - 15) : min(h, y + bh + 15), max(0, x - 15) : min(w, x + bw + 15)
        ] = True
        ring[y : y + bh, x : x + bw] = False
        if inside.sum() < 20 or ring.sum() < 20:
            continue
        lap = np.stack([cv2.Laplacian(g, cv2.CV_32F) for g in gray])
        energy_in = float(np.std(lap[:, inside]))
        energy_out = float(np.std(lap[:, ring]))
        alpha = float(np.clip(1 - energy_in / max(energy_out, 0.01), 0, 1))
        if alpha < 0.12:
            continue
        colour = np.median(a[:, inside], axis=(0, 1))
        outside = np.median(a[:, ring], axis=(0, 1))
        colour = np.clip((colour - (1 - alpha) * outside) / max(alpha, 0.01), 0, 255)
        result.append(
            dict(
                box=box,
                fill="solid" if alpha > 0.97 else "translucent",
                alpha=alpha,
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
        regression: Any = np.linalg.lstsq(
            np.column_stack([np.ones(len(t)), x]), values, rcond=None
        )
        coeff = regression[0]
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


def camera(
    frames: list[np.ndarray], times: list[float], mask: np.ndarray
) -> tuple[list[JSON], JSON, list[str]]:
    """Estimate an ECC similarity transform, excluding static overlay pixels."""
    reference = cv2.cvtColor(frames[0], cv2.COLOR_RGB2GRAY).astype(np.float32) / 255
    valid = ((1 - mask) * 255).astype(np.uint8)
    valid = cv2.erode(valid, np.ones((9, 9), np.uint8))
    keys = [dict(t=times[0], scale=1.0, rotation=0.0, tx=0.0, ty=0.0, correlation=1.0)]
    limits = []
    last: Any = np.eye(2, 3, dtype=np.float32)
    for f, t in zip(frames[1:], times[1:]):
        target = cv2.cvtColor(f, cv2.COLOR_RGB2GRAY).astype(np.float32) / 255
        try:
            corr, affine = cv2.findTransformECC(
                reference,
                target,
                last.copy(),
                cv2.MOTION_AFFINE,
                (cv2.TERM_CRITERIA_COUNT | cv2.TERM_CRITERIA_EPS, 100, 1e-6),
                valid,
                5,
            )
            # Project the affine result to the closest orientation-preserving similarity.
            aa = (affine[0, 0] + affine[1, 1]) / 2
            bb = (affine[1, 0] - affine[0, 1]) / 2
            similarity = np.float32([[aa, -bb, affine[0, 2]], [bb, aa, affine[1, 2]]])
            last = similarity
            scale = float(math.hypot(aa, bb))
            keys.append(
                dict(
                    t=t,
                    scale=scale,
                    rotation=float(math.degrees(math.atan2(bb, aa))),
                    tx=float(last[0, 2]),
                    ty=float(last[1, 2]),
                    correlation=float(corr),
                )
            )
        except cv2.error:
            # An unobservable frame must not acquire fabricated motion keys.
            limits.append(
                f"ECC did not converge at {t:.6f}s; no transform estimated for this frame."
            )
    fitted, metric = _fit(keys)
    metric.update(
        keyframes=fitted, estimated_frames=len(keys), requested_frames=len(frames)
    )
    return keys, metric, limits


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
        yy, xx = np.mgrid[y + 3 : y + bh - 3, x + 3 : x + bw - 3]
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
                    & (
                        (mx < x - 2)
                        | (mx > x + bw + 2)
                        | (my < y - 2)
                        | (my > y + bh + 2)
                    )
                )
                # Exclude all other detected overlay boxes too.
                for other in boxes:
                    ox, oy, ow, oh = other["box"]
                    valid &= ~(
                        (mx >= ox - 2)
                        & (mx <= ox + ow + 2)
                        & (my >= oy - 2)
                        & (my <= oy + oh + 2)
                    )
                if valid.sum() < 10:
                    continue
                plate = cv2.remap(
                    frames[j].astype(np.float32),
                    mx.reshape(-1, 1),
                    my.reshape(-1, 1),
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
        centered = plate - plate.mean(axis=0)
        beta = float(
            np.sum(centered * (obs - obs.mean(axis=0))) / max(np.sum(centered**2), 1)
        )
        if 0 <= beta <= 1 and np.std(plate) > 3:
            intercept = obs.mean(axis=0) - beta * plate.mean(axis=0)
            alpha = 1 - beta
            box.update(
                alpha=alpha,
                colour=np.clip(intercept / max(alpha, 0.001), 0, 255).tolist(),
                residual=float(
                    np.sqrt(np.mean((obs - (beta * plate + intercept)) ** 2))
                ),
                alpha_method="least squares against motion-exposed plate",
                limitations=[
                    "Plate regression uses only pixels exposed outside every overlay in another frame; interpolation and registration affect alpha."
                ],
            )


def _overlap(a: list[int], b: list[int]) -> float:
    x = max(0, min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0]))
    y = max(0, min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1]))
    return x * y / max(1, min(a[2] * a[3], b[2] * b[3]))


def ocr_tracks(
    frames: list[np.ndarray], times: list[float], boxes: list[list[int]], scratch: Path
) -> tuple[list[JSON], JSON]:
    """Run system tesseract at 2 fps and group overlapping text into tracks."""
    if not shutil.which("tesseract"):
        return [], dict(status="skipped", reason="tesseract system binary is absent")
    tracks: list[JSON] = []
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
            for row in csv.DictReader(io.StringIO(raw), delimiter="\t"):
                if row.get("level") != "5" or not row.get("text", "").strip():
                    continue
                try:
                    if float(row["conf"]) < 40:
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
                region = frame[by : by + bh, bx : bx + bw]
                colour = (
                    np.percentile(region.reshape(-1, 3), 90, axis=0).tolist()
                    if region.size
                    else [0, 0, 0]
                )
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
                            "Colour is the upper brightness percentile of the text box; dark text may be inaccurate.",
                        ],
                    )
                    tracks.append(track)
                track["t1"] = t
                track["evidence"]["frames"].append(t)
                track["value"]["keys"].append(key)
    for track in tracks:
        if all("number" in k for k in track["value"]["keys"]):
            track["value"]["type"] = "counter"
        track["evidence"]["metric"]["samples"] = len(track["value"]["keys"])
    return tracks, dict(status="ok", samples_per_second=2)


def events(
    frames: list[np.ndarray],
    times: list[float],
    mask: np.ndarray,
    camera_keys: list[JSON] | None = None,
) -> tuple[list[JSON], list[JSON]]:
    """Track new uniform regions at frame rate; distinguish filled shapes/strokes.

    Compensate background motion and preserve static-overlay coordinates.
    Colour variance and occupancy separate filled shapes from textured sprites.
    Tracks use overlap, retaining the first decoded appearance timestamp.
    """
    baseline = frames[0].astype(np.float32)
    tracks: list[JSON] = []
    for frame, t in zip(frames[1:], times[1:]):
        f = frame.astype(np.float32)
        mean = cv2.blur(f, (3, 3))
        var = np.maximum(0, cv2.blur(f * f, (3, 3)) - mean * mean).mean(axis=2)
        expected = baseline
        if camera_keys and len(camera_keys) > 1:
            vals = {
                name: float(
                    np.interp(
                        t, [k["t"] for k in camera_keys], [k[name] for k in camera_keys]
                    )
                )
                for name in ("scale", "rotation", "tx", "ty")
            }
            angle = math.radians(vals["rotation"])
            scale = vals["scale"]
            matrix = np.float32(
                [
                    [scale * math.cos(angle), -scale * math.sin(angle), vals["tx"]],
                    [scale * math.sin(angle), scale * math.cos(angle), vals["ty"]],
                ]
            )
            warped = cv2.warpAffine(
                baseline,
                matrix,
                (frame.shape[1], frame.shape[0]),
                borderMode=cv2.BORDER_REFLECT,
            )
            expected = np.where(mask[:, :, None] > 0, baseline, warped)
        diff = np.max(np.abs(f - expected), axis=2) > 25
        changed = diff.astype(np.uint8)
        changed = cv2.dilate(changed, np.ones((3, 3), np.uint8))
        for box, component in _components(changed, 8):
            x, y, w, h = box
            if w * h > frame.shape[0] * frame.shape[1] * 0.65:
                continue
            pixels = frame[component]
            colour = np.median(pixels, axis=0)
            # Filled occupancy distinguishes rectangles/bars from irregular strokes.
            fill = float(component.sum() / (w * h))
            uniform = float(np.mean(var[component] < 6))
            kind = "shape" if fill > 0.78 and uniform > 0.35 else "sprite"
            initial_box = None
            if kind == "shape":
                # A growth residual contains only the added strip. Recover the
                # entire connected same-colour fill in the observed frame.
                coloured = np.max(np.abs(f - colour), axis=2) < 8
                candidates = [
                    (int(np.sum(region & component)), candidate)
                    for candidate, region in _components(coloured, 8)
                ]
                if candidates:
                    count, full_box = max(candidates, key=lambda item: item[0])
                    if count:
                        box = full_box
                if box[2] * box[3] > frame.shape[0] * frame.shape[1] * 0.65:
                    continue
                original = np.max(np.abs(baseline - colour), axis=2) < 8
                prior = [
                    candidate
                    for candidate, _ in _components(original, 8)
                    if _overlap(candidate, box) > 0.5
                ]
                if prior:
                    initial_box = max(
                        prior, key=lambda candidate: _overlap(candidate, box)
                    )
            track = next(
                (
                    v
                    for v in tracks
                    if _overlap(v["value"]["keys"][-1]["box"], box) > 0.2
                    and np.linalg.norm(np.array(v["value"]["colour"]) - colour) < 30
                ),
                None,
            )
            if track is None:
                track = _finding(
                    kind,
                    t,
                    t,
                    dict(keys=[], colour=colour.tolist(), appear_time=t),
                    "frame-rate foreground colour/occupancy components",
                    [],
                    {},
                    0.65,
                    [
                        "New regions must contrast with the shot reference; textured or overlapping events can be missed.",
                        "Appearance is bounded by decoded frame timestamps; reveal interval follows bounding-box growth.",
                    ],
                )
                tracks.append(track)
                if initial_box is not None:
                    track["t0"] = times[0]
                    track["value"]["appear_time"] = times[0]
                    track["value"]["keys"].append(dict(t=times[0], box=initial_box))
                    track["evidence"]["frames"].append(times[0])
            if track["value"]["keys"] and track["value"]["keys"][-1] == dict(
                t=t, box=box
            ):
                continue
            key = dict(t=t, box=box)
            track["value"]["keys"].append(key)
            track["t1"] = t
            track["evidence"]["frames"].append(t)
            track["evidence"]["metric"]["occupancy"] = fill
    for tr in tracks:
        keys = tr["value"]["keys"]
        final = keys[-1]["box"][2:]
        reveal = next(k["t"] for k in keys if k["box"][2:] == final)
        tr["value"]["reveal_interval"] = [tr["t0"], reveal]
        tr["value"]["growth_keys"] = keys
        if len(keys) > 1:
            grow_times = np.array([k["t"] for k in keys])
            u = (grow_times - grow_times[0]) / max(grow_times[-1] - grow_times[0], 1e-9)
            sizes = np.array([k["box"] for k in keys])
            regression: Any = np.linalg.lstsq(
                np.column_stack([np.ones(len(u)), u]), sizes, rcond=None
            )
            coeff = regression[0]
            predictions = np.column_stack([np.ones(len(u)), u]) @ coeff
            tr["value"]["growth_keys"] = [
                dict(t=float(grow_times[0]), box=coeff[0].tolist()),
                dict(t=float(grow_times[-1]), box=(coeff[0] + coeff[1]).tolist()),
            ]
            tr["evidence"]["metric"]["growth_fit_residual_px"] = float(
                np.sqrt(np.mean((predictions - sizes) ** 2))
            )
            tr["evidence"]["metric"]["growth_interpolation"] = "linear"
    return [v for v in tracks if v["kind"] == "shape"], [
        v for v in tracks if v["kind"] == "sprite"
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
        if "box" in v:
            v["box"] = [round(x / factor) for x in v["box"]]
        for key in v.get("keys", []):
            if "box" in key:
                key["box"] = [round(x / factor) for x in key["box"]]
            if "size_px" in key:
                key["size_px"] /= factor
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
            start,
            end,
            dict(
                width=stream["width"],
                height=stream["height"],
                fps=fps,
                duration=total,
                interval_duration=end - start,
                audio_streams=audio_streams,
            ),
            "ffprobe stream and format JSON",
            [],
            {},
            1.0,
            ["Container duration may include audio padding."],
        )
    ]
    boundaries = (
        [0]
        + [i for i, v in enumerate(rows) if i > 0 and v["score"] >= 0.3]
        + [len(rows)]
    )
    statuses = []
    scratch_root = Path(__file__).resolve().parents[2] / "_tmp"
    scratch_root.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=scratch_root) as tmp:
        for a, b in zip(boundaries, boundaries[1:]):
            shot_frames = frames[a:b]
            shot_times = times[a:b]
            t0 = start if a == 0 else times[a]
            t1 = times[b] if b < len(times) else end
            gradual = []
            begin = None
            for i in range(a, b + 1):
                moderate = i < b and 0.005 < rows[i]["score"] < 0.3
                if moderate and begin is None:
                    begin = i
                if not moderate and begin is not None:
                    if i - begin >= 3 and sum(v["score"] for v in rows[begin:i]) > 0.12:
                        gradual.append(
                            dict(
                                t0=times[begin],
                                t1=times[i - 1],
                                type="possible gradual transition",
                            )
                        )
                    begin = None
            # Scene-score differences cancel during constant-rate fades. A sustained
            # monotonic luminance ramp supplies a separate, explicitly heuristic flag.
            luma = np.array([float(np.mean(f)) for f in shot_frames])
            if len(luma) >= 4 and abs(luma[-1] - luma[0]) > 20:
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
                    dict(start_frame=rows[a]["frame"], gradual_transitions=gradual),
                    "ffmpeg lavfi.scene_score every frame; hard cut >=0.30; sustained luminance ramps",
                    shot_times,
                    dict(scores=rows[a:b], cut_threshold=0.3),
                    0.95,
                    [
                        "Scene score can confuse flashes or rapid camera motion with cuts; gradual flags are heuristic."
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
            mask, boxes = overlays(sf)
            keys, metric, limits = camera(sf, st, mask)
            _refine_alpha(sf, keys, boxes)
            shapes, sprites = events(shot_frames, shot_times, mask, keys)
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
                    dict(samples=keys, keyframes=metric.pop("keyframes")),
                    "OpenCV ECC affine projected to similarity; static-overlay mask excluded",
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
                        box["limitations"],
                    )
                )
            texts, status = ocr_tracks(sf, st, [v["box"] for v in boxes], Path(tmp))
            statuses.append(dict(t0=t0, t1=t1, **status))
            regions += texts + shapes + sprites
            _rescale(regions, factor)
            findings += regions
    findings.append(audio(Path(path), start, end - start, audio_streams, asr_model))
    for i, f in enumerate(findings):
        f["id"] = f"{f['kind']}-{i+1:04d}"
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
