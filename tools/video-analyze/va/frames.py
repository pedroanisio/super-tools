"""Still-frame measures, annotated frames, contact sheet and timeline plot."""
from __future__ import annotations

from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from .speech import clock
from .text import SAFE_MARGIN, SMALL_TEXT


def _font(size: int):
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # Pillow < 10.1 has only the fixed-size bitmap font
        return ImageFont.load_default()


def measure(image: Path) -> dict:
    """Composition and tone proxies for one frame (computed at 320 px width)."""
    with Image.open(image) as img:
        small = img.convert("RGB").resize((320, max(2, round(320 * img.height / img.width))))
    rgb = np.asarray(small, dtype=np.float32)
    luma = 0.2126 * rgb[..., 0] + 0.7152 * rgb[..., 1] + 0.0722 * rgb[..., 2]
    gy, gx = np.gradient(luma)
    grad = np.hypot(gx, gy)
    total = float(grad.sum()) + 1e-9
    h, w = luma.shape
    ys, xs = np.mgrid[0:h, 0:w]
    lap = (np.roll(luma, 1, 0) + np.roll(luma, -1, 0) + np.roll(luma, 1, 1) + np.roll(luma, -1, 1)
           - 4 * luma)[1:-1, 1:-1]
    # Negative space: share of 16x16 px cells with almost no detail.
    cells = grad[: h // 16 * 16, : w // 16 * 16].reshape(h // 16, 16, w // 16, 16).mean(axis=(1, 3))
    half = w // 2
    left, right = luma[:, :half], luma[:, w - half:][:, ::-1]
    sym = float(np.corrcoef(left.ravel(), right.ravel())[0, 1]) if left.std() and right.std() else 1.0
    return {
        "brightness": round(float(luma.mean() / 255), 3),
        "contrast": round(float(luma.std() / 255), 3),
        "sharpness": round(float(lap.var()), 1),
        "edge_density": round(float((grad > 20).mean()), 3),
        "negative_space": round(float((cells < 2).mean()), 3),
        "weight_centre": [round(float((grad * xs).sum() / total / w), 3),
                          round(float((grad * ys).sum() / total / h), 3)],
        "symmetry": round(sym, 3),
    }


def annotate(src: Path, dest: Path, frame: dict, shot: dict | None) -> None:
    """Copy of a frame with thirds grid, title-safe box, OCR boxes and a caption bar."""
    with Image.open(src) as img:
        img = img.convert("RGB")
    W, H = img.size
    d = ImageDraw.Draw(img, "RGBA")
    grid = (255, 255, 255, 70)
    for k in (1, 2):
        d.line([(W * k / 3, 0), (W * k / 3, H)], fill=grid, width=1)
        d.line([(0, H * k / 3), (W, H * k / 3)], fill=grid, width=1)
    d.rectangle([W * SAFE_MARGIN, H * SAFE_MARGIN, W * (1 - SAFE_MARGIN), H * (1 - SAFE_MARGIN)],
                outline=(255, 210, 0, 150), width=2)
    flags = []
    for l in (frame.get("text") or {}).get("lines", []):
        x, y, w, h = l["box"]
        bad = l["outside_safe"] or l["height_pct"] < SMALL_TEXT * 100 or (l["contrast"] or 9) < 4.5
        d.rectangle([x, y, x + w, y + h], outline=(255, 60, 60, 230) if bad else (60, 220, 120, 230),
                    width=2)
    text = frame.get("text") or {}
    if any(l["outside_safe"] for l in text.get("lines", [])):
        flags.append("text outside safe area")
    if any(l["height_pct"] < SMALL_TEXT * 100 for l in text.get("lines", [])):
        flags.append("small text")
    if any((l["contrast"] or 9) < 4.5 for l in text.get("lines", [])):
        flags.append("low-contrast text")
    if (text.get("words_per_second") or 0) > 3:
        flags.append("dense text for dwell time")
    bar = max(26, H // 22)
    out = Image.new("RGB", (W, H + bar), (18, 18, 18))
    out.paste(img, (0, 0))
    caption = f"{frame['id']}  {clock(frame['t'])}"
    if shot:
        caption += f"  shot {shot['id']} ({shot['duration']:.1f}s)"
    if flags:
        caption += "  |  " + ", ".join(flags)
    ImageDraw.Draw(out).text((8, H + bar * 0.18), caption, fill=(235, 235, 235), font=_font(int(bar * 0.6)))
    out.save(dest, quality=88)


def contact_sheet(frames: list[dict], dest: Path, columns: int = 5, cell: int = 320) -> None:
    """Grid of the sampled frames with id and timestamp under each."""
    items = [f for f in frames if f.get("path")]
    if not items:
        return
    with Image.open(items[0]["path"]) as first:
        ch = round(cell * first.height / first.width)
    label = 20
    rows = (len(items) + columns - 1) // columns
    sheet = Image.new("RGB", (columns * cell, rows * (ch + label)), (18, 18, 18))
    d = ImageDraw.Draw(sheet)
    font = _font(13)
    for i, f in enumerate(items):
        with Image.open(f["path"]) as img:
            thumb = img.convert("RGB").resize((cell, ch))
        x, y = (i % columns) * cell, (i // columns) * (ch + label)
        sheet.paste(thumb, (x, y))
        d.text((x + 4, y + ch + 3), f"{f['id']}  {clock(f['t'])}", fill=(230, 230, 230), font=font)
    sheet.save(dest, quality=85)


def timeline(dest: Path, duration: float, cuts: list[float], rows: list[dict]) -> None:
    """Stacked strip charts over time with cut markers.

    Each row: {"label", "t" (array), "v" (array), "unit"}. Rows with no data are skipped.
    """
    rows = [r for r in rows if len(r["t"]) > 1]
    if not rows or duration <= 0:
        return
    W, row_h, left, pad = 1600, 110, 150, 14
    H = len(rows) * row_h + 40
    img = Image.new("RGB", (W, H), (250, 250, 248))
    d = ImageDraw.Draw(img)
    font = _font(13)
    x_of = lambda t: left + (W - left - pad) * min(max(t / duration, 0), 1)  # noqa: E731
    for i, r in enumerate(rows):
        top, bottom = i * row_h + pad, (i + 1) * row_h - pad
        v = np.asarray(r["v"], dtype=np.float64)
        finite = v[np.isfinite(v)]
        if not finite.size:
            continue
        lo, hi = np.percentile(finite, 1), np.percentile(finite, 99)
        if hi - lo < 1e-9:
            hi = lo + 1
        d.rectangle([left, top, W - pad, bottom], outline=(205, 205, 200))
        for c in cuts:
            d.line([(x_of(c), top), (x_of(c), bottom)], fill=(225, 190, 190), width=1)
        pts = [(x_of(t), bottom - (bottom - top) * min(max((val - lo) / (hi - lo), 0), 1))
               for t, val in zip(r["t"], v) if np.isfinite(val)]
        if len(pts) > 1:
            d.line(pts, fill=(40, 90, 160), width=2)
        d.text((8, top + 4), r["label"], fill=(30, 30, 30), font=font)
        d.text((8, top + 24), f"{lo:.3g} to {hi:.3g} {r['unit']}", fill=(110, 110, 110), font=font)
    step = max(1, round(duration / 12))
    for t in range(0, int(duration) + 1, step):
        d.text((x_of(t) - 14, H - 26), clock(t)[3:8], fill=(90, 90, 90), font=font)
    d.text((8, H - 26), "pink lines = cuts", fill=(170, 110, 110), font=font)
    img.save(dest)
