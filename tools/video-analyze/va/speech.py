"""Transcript acquisition (local ASR or a supplied file) and speech metrics."""
from __future__ import annotations

import json
import logging
import re
import statistics
from pathlib import Path

LOG = logging.getLogger("video-analyze")


def transcribe(samples, model: str, language: str | None) -> dict | None:
    """Local faster-whisper transcript with word timestamps.

    `samples` is mono 16 kHz float32 audio. Returns None when the package is
    missing or recognition fails, so the rest of the analysis still runs.
    """
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        LOG.warning("faster-whisper not installed — skipping transcription (pass --transcript FILE)")
        return None
    LOG.info("transcribing locally (faster-whisper %s)…", model)
    try:
        wm = WhisperModel(model, device="cpu", compute_type="int8", cpu_threads=4)
        segs, info = wm.transcribe(samples, language=language, word_timestamps=True, vad_filter=True)
        segments = []
        for s in segs:
            segments.append({
                "start": round(s.start, 3), "end": round(s.end, 3), "text": s.text.strip(),
                "words": [{"start": round(w.start, 3), "end": round(w.end, 3), "word": w.word.strip(),
                           "p": round(w.probability, 3)} for w in (s.words or [])],
            })
    except Exception as e:  # model download, decoding and runtime errors differ by backend
        LOG.warning("transcription failed (%s) — continuing without a transcript", e)
        return None
    return {"source": f"faster-whisper:{model}", "language": info.language,
            "language_probability": round(info.language_probability, 3), "segments": segments}


_CUE = re.compile(r"(\d+):(\d\d):(\d\d)[.,](\d{1,3})\s*-->\s*(\d+):(\d\d):(\d\d)[.,](\d{1,3})")
_CUE_SHORT = re.compile(r"(\d\d):(\d\d)[.,](\d{1,3})\s*-->\s*(\d\d):(\d\d)[.,](\d{1,3})")


def load_transcript(path: Path) -> dict:
    """Read an .srt/.vtt cue file or a JSON transcript ({"segments": [{start, end, text}]})."""
    text = path.read_text(encoding="utf-8", errors="replace")
    if path.suffix.lower() == ".json":
        data = json.loads(text)
        segments = data["segments"] if isinstance(data, dict) else data
        return {"source": f"file:{path.name}", "language": (data.get("language") if isinstance(data, dict) else None),
                "segments": [{"start": float(s["start"]), "end": float(s["end"]),
                              "text": str(s["text"]).strip(), "words": s.get("words", [])}
                             for s in segments]}
    segments, current = [], None
    for line in text.splitlines():
        m = _CUE.search(line)
        short = None if m else _CUE_SHORT.search(line)
        if m or short:
            g = [int(x) for x in (m.groups() if m else ("0",) + short.groups()[:3] + ("0",) + short.groups()[3:])]
            start = g[0] * 3600 + g[1] * 60 + g[2] + g[3] / 1000
            end = g[4] * 3600 + g[5] * 60 + g[6] + g[7] / 1000
            current = {"start": start, "end": end, "text": "", "words": []}
            segments.append(current)
        elif current is not None:
            clean = re.sub(r"<[^>]+>", "", line).strip()
            if not clean:
                current = None
            elif not clean.isdigit():
                current["text"] = (current["text"] + " " + clean).strip()
    if not segments:
        raise ValueError(f"no cues found in {path.name} (expected .srt, .vtt or JSON segments)")
    return {"source": f"file:{path.name}", "language": None,
            "segments": [s for s in segments if s["text"]]}


def metrics(transcript: dict, duration: float) -> dict:
    """Pace, pauses, coverage and ASR confidence from a transcript."""
    segs = transcript["segments"]
    words = [w for s in segs for w in s.get("words") or []]
    n_words = len(words) or sum(len(s["text"].split()) for s in segs)
    speech_time = sum(s["end"] - s["start"] for s in segs)
    out: dict = {
        "segments": len(segs), "words": n_words,
        "speech_time_s": round(speech_time, 1),
        "speech_share": round(speech_time / duration, 3) if duration else None,
        "first_word_s": round(segs[0]["start"], 2) if segs else None,
        "words_per_minute": round(n_words / speech_time * 60, 1) if speech_time > 0 else None,
        "word_timing": bool(words),
    }
    sentences = [s for s in re.split(r"(?<=[.!?…])\s+", " ".join(s["text"] for s in segs)) if s.strip()]
    if sentences:
        out["sentences"] = len(sentences)
        out["mean_words_per_sentence"] = round(statistics.mean(len(s.split()) for s in sentences), 1)

    # Speech rate in 30 s windows shows where delivery speeds up or slows down.
    units = words or [{"start": s["start"], "n": len(s["text"].split())} for s in segs]
    windows = []
    for a in range(0, int(duration) + 1, 30):
        n = sum(u.get("n", 1) for u in units if a <= u["start"] < a + 30)
        span = min(30, max(duration - a, 1e-9))
        if span >= 5:
            windows.append({"start": a, "wpm": round(n / span * 60)})
    out["wpm_by_30s"] = windows

    if words:
        gaps = [{"start": a["end"], "end": b["start"], "duration": round(b["start"] - a["end"], 2)}
                for a, b in zip(words, words[1:]) if b["start"] - a["end"] >= 0.5]
        out["pauses_over_0_5s"] = len(gaps)
        out["pauses_over_1_5s"] = [g for g in gaps if g["duration"] >= 1.5]
        probs = [w["p"] for w in words if "p" in w]
        if probs:
            out["mean_word_confidence"] = round(statistics.mean(probs), 3)
            out["low_confidence_share"] = round(sum(p < 0.5 for p in probs) / len(probs), 3)
            low = sorted((w for w in words if w.get("p", 1) < 0.5), key=lambda w: w["p"])[:15]
            out["low_confidence_words"] = [{"t": w["start"], "word": w["word"], "p": w["p"]} for w in low]
    return out


_SPONSOR = re.compile(
    r"sponsor|made possible by|brought to you by|supported by|partner of|"
    r"thanks? to [\w&' .-]{2,40} for (?:supporting|sponsoring|making)|"
    r"use (?:the |my )?code|promo code|discount|free trial|\d+ ?% off|"
    r"link (?:is )?in the description|patreon|\b[\w-]+\.(?:com|org|io)/\w+", re.I)
_CTA = re.compile(r"subscribe|hit the bell|like (?:this|the) video|join (?:the|our) (?:channel|membership)|"
                  r"newsletter|next video|see you (?:next|in the next)", re.I)


def promo_candidates(transcript: dict | None, merge_gap: float = 8.0) -> list[dict]:
    """Transcript segments that sound like a sponsor read, an ad or a call to action.

    Keyword matching on the recognised speech only — candidates for the model
    (or a reader) to confirm, so that promotional passages are not judged as
    part of the content. Visual-only sponsor cards are not found this way.
    """
    out: list[dict] = []
    for seg in (transcript or {}).get("segments", []):
        m = _SPONSOR.search(seg["text"])
        kind = "sponsor_or_ad" if m else None
        if not m:
            m = _CTA.search(seg["text"])
            kind = "call_to_action" if m else None
        if not kind:
            continue
        if out and out[-1]["kind"] == kind and seg["start"] - out[-1]["end"] <= merge_gap:
            out[-1]["end"] = seg["end"]
            out[-1]["matched"].append(m.group(0).lower())
        else:
            out.append({"start": seg["start"], "end": seg["end"], "kind": kind,
                        "matched": [m.group(0).lower()]})
    for o in out:
        o["matched"] = sorted(set(o["matched"]))[:5]
    return out


def as_text(transcript: dict, limit: int | None = None) -> str:
    """Timestamped transcript lines, e.g. `[00:01:02.5] text`."""
    lines = [f"[{clock(s['start'])}–{clock(s['end'])}] {s['text']}" for s in transcript["segments"]]
    text = "\n".join(lines)
    return text if limit is None else text[:limit]


def clock(t: float) -> str:
    t = max(float(t), 0.0)
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h):02d}:{int(m):02d}:{s:04.1f}"
