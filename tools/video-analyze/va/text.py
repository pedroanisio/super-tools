"""On-screen text (OCR) metrics and screenplay-to-video text coverage."""
from __future__ import annotations

import logging
import re
import shutil
import statistics
import tempfile
from pathlib import Path

import numpy as np
from PIL import Image, ImageOps

from .media import run

LOG = logging.getLogger("video-analyze")

SAFE_MARGIN = 0.05           # title-safe area: inner 90% of the frame
SMALL_TEXT = 0.025           # text shorter than 2.5% of frame height is hard to read on a phone
FAST_READING_WPS = 3.0       # more on-screen words per second of dwell than most viewers read


def ocr_available() -> bool:
    return shutil.which("tesseract") is not None


def ocr(image: Path, lang: str = "eng") -> list[dict]:
    """Text lines on a frame: text, mean confidence and pixel box.

    Tesseract reads dark-on-light text best, so the frame is read twice — as is
    and inverted — and lines found only in the inverted pass (light text on a
    darker ground) are added.
    """
    lines = _tesseract(image, lang)
    with tempfile.TemporaryDirectory() as tmp:
        inverted = Path(tmp) / "inverted.png"
        with Image.open(image) as img:
            ImageOps.autocontrast(ImageOps.invert(img.convert("L"))).save(inverted)
        for extra in _tesseract(inverted, lang):
            if not any(_overlap(extra["box"], l["box"]) > 0.3 for l in lines):
                lines.append(extra)
    return sorted(lines, key=lambda l: (l["box"][1], l["box"][0]))


def _overlap(a: list[int], b: list[int]) -> float:
    """Intersection area as a share of the smaller box."""
    w = min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0])
    h = min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1])
    if w <= 0 or h <= 0:
        return 0.0
    return w * h / max(1, min(a[2] * a[3], b[2] * b[3]))


def _tesseract(image: Path, lang: str) -> list[dict]:
    """One sparse-text tesseract pass, grouped into lines."""
    p = run(["tesseract", str(image), "-", "-l", lang, "--psm", "11", "tsv"], timeout=120)
    if p.returncode != 0:
        LOG.debug("tesseract failed on %s: %s", image.name, p.stderr.strip()[:200])
        return []
    lines: dict[tuple, list] = {}
    for row in p.stdout.splitlines()[1:]:
        c = row.split("\t")
        if len(c) < 12 or c[0] != "5":
            continue
        try:
            conf = float(c[10])
        except ValueError:
            continue
        word = c[11].strip()
        if conf < 60 or len(re.sub(r"\W", "", word)) < 2:
            continue
        lines.setdefault((c[2], c[3], c[4]), []).append(
            (word, conf, int(c[6]), int(c[7]), int(c[8]), int(c[9])))
    out = []
    for words in lines.values():
        x0 = min(w[2] for w in words)
        y0 = min(w[3] for w in words)
        x1 = max(w[2] + w[4] for w in words)
        y1 = max(w[3] + w[5] for w in words)
        out.append({"text": " ".join(w[0] for w in words), "words": len(words),
                    "conf": round(statistics.mean(w[1] for w in words), 1),
                    "box": [x0, y0, x1 - x0, y1 - y0],
                    "height": statistics.median(w[5] for w in words)})
    return out


def _contrast_ratio(img: Image.Image, box: list[int]) -> float | None:
    """WCAG-style contrast between the light and dark ends of a text region."""
    x, y, w, h = box
    if w < 4 or h < 4:
        return None
    region = np.asarray(img.crop((x, y, x + w, y + h)).convert("RGB"), dtype=np.float32) / 255
    lin = np.where(region <= 0.03928, region / 12.92, ((region + 0.055) / 1.055) ** 2.4)
    lum = 0.2126 * lin[..., 0] + 0.7152 * lin[..., 1] + 0.0722 * lin[..., 2]
    hi, lo = np.percentile(lum, 95), np.percentile(lum, 5)
    return round(float((hi + 0.05) / (lo + 0.05)), 2)


def frame_text(image: Path, dwell: float, lang: str) -> dict:
    """OCR one frame and derive legibility measures relative to the frame size."""
    with Image.open(image) as img:
        W, H = img.size
        lines = ocr(image, lang)
        for l in lines:
            x, y, w, h = l["box"]
            l["height_pct"] = round(l["height"] / H * 100, 2)
            l["contrast"] = _contrast_ratio(img, l["box"])
            l["outside_safe"] = bool(x < W * SAFE_MARGIN or y < H * SAFE_MARGIN
                                     or x + w > W * (1 - SAFE_MARGIN) or y + h > H * (1 - SAFE_MARGIN))
            l["lower_third"] = bool(y + h / 2 > H * 0.75)
            del l["height"]
    words = sum(l["words"] for l in lines)
    return {
        "lines": lines, "words": words,
        "coverage_pct": round(sum(l["box"][2] * l["box"][3] for l in lines) / (W * H) * 100, 2),
        "words_per_second": round(words / dwell, 2) if dwell > 0 else None,
    }


def summarize(frames: list[dict]) -> dict:
    """Aggregate text measures over the OCR-sampled frames."""
    with_text = [f for f in frames if f.get("text") and f["text"]["lines"]]
    lines = [l for f in with_text for l in f["text"]["lines"]]
    out: dict = {"frames_sampled": sum(1 for f in frames if "text" in f),
                 "frames_with_text": len(with_text), "lines": len(lines)}
    if not lines:
        return out
    heights = [l["height_pct"] for l in lines]
    contrasts = [l["contrast"] for l in lines if l["contrast"]]
    out.update(
        median_text_height_pct=round(statistics.median(heights), 2),
        small_text_lines=sum(h < SMALL_TEXT * 100 for h in heights),
        lines_outside_safe_area=sum(l["outside_safe"] for l in lines),
        low_contrast_lines=sum(c < 4.5 for c in contrasts),
        median_contrast=round(statistics.median(contrasts), 2) if contrasts else None,
        median_words_per_text_frame=statistics.median(f["text"]["words"] for f in with_text),
        max_words_on_frame=max(f["text"]["words"] for f in with_text),
        fast_reading_frames=[f["id"] for f in with_text
                             if (f["text"]["words_per_second"] or 0) > FAST_READING_WPS],
        lower_third_text_share=round(
            sum(any(l["lower_third"] for l in f["text"]["lines"]) for f in with_text) / len(frames), 3),
    )
    return out


# ── screenplay comparison (text level) ───────────────────────────────
def _tokens(text: str) -> list[str]:
    return re.findall(r"[a-z0-9à-ÿ']+", text.lower())


def script_lines(path: Path) -> list[str]:
    """Spoken or on-screen text candidates from a screenplay/storyboard file.

    XML/HTML: text nodes and attribute values. Other formats: non-empty lines.
    Only lines with at least four words are kept — shorter ones match by chance.
    """
    raw = path.read_text(encoding="utf-8", errors="replace")
    if path.suffix.lower() in (".xml", ".html", ".htm", ".svg") or raw.lstrip().startswith("<"):
        parts = re.findall(r">([^<>]+)<", raw) + re.findall(r'="([^"]{12,})"', raw)
    else:
        parts = raw.splitlines()
    seen, out = set(), []
    for part in parts:
        line = re.sub(r"\s+", " ", re.sub(r"&\w+;", " ", part)).strip(" -*#>\t")
        if len(_tokens(line)) >= 4 and re.search(r"[a-zà-ÿ]{3,}\s+[a-zà-ÿ]{2,}", line.lower()) \
                and line not in seen:
            seen.add(line)
            out.append(line)
    return out


def script_coverage(lines: list[str], transcript_text: str, ocr_text: str) -> dict:
    """How much of each script line appears, in order, in the transcript or on-screen text.

    A line's score is the share of its word pairs found in the heard or seen
    text. This checks wording only; staging, visuals and timing directions
    cannot be verified this way.
    """
    def bigrams(text: str) -> set:
        tok = _tokens(text)
        return set(zip(tok, tok[1:]))

    heard, seen = bigrams(transcript_text), bigrams(ocr_text)
    rows = []
    for line in lines:
        bg = bigrams(line)
        if not bg:
            continue
        in_speech = len(bg & heard) / len(bg)
        on_screen = len(bg & seen) / len(bg)
        score = max(in_speech, on_screen)
        rows.append({"line": line, "score": round(score, 2),
                     "where": "speech" if in_speech >= on_screen else "on-screen",
                     "status": "matched" if score >= 0.6 else "partial" if score >= 0.3 else "missing"})
    counts = {k: sum(r["status"] == k for r in rows) for k in ("matched", "partial", "missing")}
    return {"lines_checked": len(rows), **counts, "rows": rows}
