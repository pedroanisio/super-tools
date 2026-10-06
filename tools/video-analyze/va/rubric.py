"""Scoring rubric, and the findings and scores derivable from local measurements alone."""
from __future__ import annotations

import statistics

from .speech import clock

SCALE = {
    5: "Exemplary — consistently strong across the criteria; no material issue found.",
    4: "Strong — works well; minor issues that most viewers would not notice.",
    3: "Competent — does its job; noticeable issues that weaken the result.",
    2: "Weak — frequent or significant issues that get in the viewer's way.",
    1: "Failing — the issues prevent this dimension from doing its job.",
}

# `local`: what the measurements can support without a model or a human viewer.
DIMENSIONS = [
    {"id": "narrative", "name": "Screenplay and narrative", "local": "none",
     "criteria": ["premise is clear early", "hook earns attention", "structure and progression",
                  "exposition is paced", "stakes and turning points", "payoff", "emotional arc"]},
    {"id": "scenes_pacing", "name": "Scenes, shots and beats", "local": "metrics",
     "criteria": ["shot and scene boundaries are purposeful", "durations fit the content",
                  "pauses and reveals land", "transitions support meaning", "audio and visual cues agree"]},
    {"id": "visual_style", "name": "Visual style", "local": "metrics",
     "criteria": ["composition and framing", "camera angle and movement", "colour palette",
                  "lighting and contrast", "depth", "visual hierarchy", "consistency"]},
    {"id": "animation_editing", "name": "Animation and editing", "local": "metrics",
     "criteria": ["motion design", "timing and easing", "continuity", "cut rhythm", "effects",
                  "synchronisation with audio"]},
    {"id": "voice_performance", "name": "Voice and performance", "local": "metrics",
     "criteria": ["tone", "pitch variation", "pace", "emphasis", "pronunciation and intelligibility",
                  "emotional delivery", "use of silence"]},
    {"id": "sound", "name": "Sound", "local": "partial",
     "criteria": ["music and ambience fit", "sound-effect cue placement", "mix balance",
                  "loudness", "absence of clipping", "narrative contribution"]},
    {"id": "text_graphics", "name": "Text and graphics", "local": "partial",
     "criteria": ["typography", "captions and labels", "diagrams", "readability", "safe areas",
                  "information density"]},
    {"id": "audience_experience", "name": "Audience experience", "local": "none",
     "criteria": ["comprehension", "cognitive load", "accessibility", "engagement",
                  "attention drop-off risk (hypotheses unless analytics are supplied)"]},
    {"id": "references", "name": "References and influences", "local": "none",
     "criteria": ["identifiable sources", "stylistic similarities", "genre conventions",
                  "verified references kept separate from inferred influences"]},
    {"id": "technical_quality", "name": "Technical quality", "local": "partial",
     "criteria": ["resolution", "frame rate", "compression artefacts", "visual defects",
                  "audio/video synchronisation", "platform suitability"]},
]
DIMENSION_IDS = [d["id"] for d in DIMENSIONS]

# Local score = 5 minus these deductions, floored at 1. It covers only the
# measurable criteria of a dimension and is labelled as such in the report.
DEDUCTION = {"major": 1.0, "minor": 0.5, "info": 0.0}
LOCALLY_SCORED = ("technical_quality", "sound", "text_graphics")


def _f(dimension, severity, claim, evidence, confidence="high", basis="local_measurement", t=None):
    return {"dimension": dimension, "severity": severity, "claim": claim, "evidence": evidence,
            "basis": basis, "confidence": confidence, "timestamps_s": t or []}


def platform_fit(probe: dict) -> dict:
    v = probe.get("video") or {}
    ar, dur = v.get("aspect_ratio"), probe.get("duration_s") or 0
    if not ar:
        return {}
    if abs(ar - 16 / 9) < 0.03:
        shape, fits = "16:9 landscape", ["YouTube long-form", "desktop and TV players"]
    elif abs(ar - 9 / 16) < 0.03:
        shape, fits = "9:16 vertical", ["YouTube Shorts", "Instagram Reels", "TikTok"]
    elif abs(ar - 1) < 0.03:
        shape, fits = "1:1 square", ["feed posts"]
    elif abs(ar - 4 / 5) < 0.03:
        shape, fits = "4:5 portrait", ["feed posts"]
    else:
        shape, fits = f"{ar:.2f}:1", []
    return {"shape": shape, "suits": fits, "duration_s": round(dur, 1)}


def local_findings(a: dict) -> list[dict]:
    """Rule-based findings from the measurements. Each rule states its own threshold."""
    out: list[dict] = []
    probe, v, au = a["probe"], a["probe"].get("video") or {}, a["probe"].get("audio")

    # ── technical quality ──
    if v:
        h = min(v["width"], v["height"])
        if h < 720:
            out.append(_f("technical_quality", "major", f"Resolution {v['width']}x{v['height']} is below HD (720p).",
                          {"width": v["width"], "height": v["height"]}))
        if v.get("fps") and v["fps"] < 23.5:
            out.append(_f("technical_quality", "minor", f"Frame rate {v['fps']} fps is below the 24 fps film standard; motion may look choppy.",
                          {"fps": v["fps"]}))
        if v.get("variable_frame_rate"):
            out.append(_f("technical_quality", "minor", "Variable frame rate: average and nominal rates differ, which can cause editing and sync drift.",
                          {"fps": v["fps"], "nominal_fps": v["nominal_fps"]}))
        bpp = v.get("bits_per_pixel")
        if bpp is not None and bpp < 0.03 and v.get("codec") == "h264":
            out.append(_f("technical_quality", "minor", f"Low video bitrate for H.264 ({bpp} bits per pixel); compression artefacts are likely in motion or gradients.",
                          {"bits_per_pixel": bpp, "bitrate_bps": v.get("bitrate_bps")}, "medium"))
        if v.get("field_order") not in (None, "progressive", "unknown"):
            out.append(_f("technical_quality", "minor", f"Interlaced video ({v['field_order']}); combing artefacts on progressive displays.",
                          {"field_order": v["field_order"]}))
    off = probe.get("av_start_offset_ms")
    if off is not None and abs(off) > 40:
        out.append(_f("technical_quality", "minor", f"Audio and video streams start {off:+.0f} ms apart in the container; players may show a sync offset.",
                      {"av_start_offset_ms": off}, "medium"))
    dur = probe.get("duration_s") or 0
    for b in a.get("black", []):
        if b["start"] > 1 and b["end"] < dur - 1 and b["duration"] >= 0.5:
            out.append(_f("technical_quality", "info", f"Black frames for {b['duration']:.1f}s mid-video at {clock(b['start'])} (intentional fade, or a gap).",
                          b, "medium", t=[b["start"]]))
    for fz in a.get("freezes", []):
        end = fz["end"] if fz["end"] is not None else dur
        if end - fz["start"] >= 3:
            out.append(_f("technical_quality", "info", f"Picture is frozen for {end - fz['start']:.1f}s from {clock(fz['start'])} (a hold, or a render stall).",
                          fz, "medium", t=[fz["start"]]))
    pts = a.get("pts") or {}
    if pts and not pts.get("skipped"):
        bad = pts["duplicate_timestamps"] + pts["decreasing_timestamps"] + pts["irregular_intervals"]
        if bad:
            first = (pts["events"] or [{"t": 0.0}])[0]["t"]
            out.append(_f("technical_quality", "minor",
                          f"Frame timestamps are irregular: {pts['duplicate_timestamps']} duplicate, "
                          f"{pts['decreasing_timestamps']} decreasing, {pts['irregular_intervals']} irregular interval(s), "
                          f"first at {clock(first)}; this means dropped, repeated or re-timed frames.",
                          {"pts": {k: pts[k] for k in ("duplicate_timestamps", "decreasing_timestamps",
                                                       "irregular_intervals", "median_interval_s")}},
                          "medium", t=[first]))
    q = a.get("quality") or {}
    for key, label in (("block_spikes", "blockiness"), ("blur_spikes", "blur")):
        if q.get(key):
            ts = [s["t"] for s in q[key]]
            out.append(_f("technical_quality", "info", f"{label.capitalize()} is more than double the video's own median at {len(ts)} sampled second(s), e.g. {clock(ts[0])}.",
                          {"spikes": q[key][:8], "median": q.get(label[:5] + "_median")}, "low", t=ts[:8]))

    # ── sound ──
    lv = a.get("audio") or {}
    if not au:
        out.append(_f("sound", "major", "The file has no audio stream.", {}))
    elif lv:
        i, tp, lra = lv.get("integrated_lufs"), lv.get("true_peak_dbtp"), lv.get("loudness_range_lu")
        if i is not None:
            if i < -20:
                out.append(_f("sound", "major", f"Integrated loudness {i} LUFS is far below the −14 LUFS that streaming platforms normalise to; it will sound quiet (platforms turn loud audio down but do not turn quiet audio up).", {"integrated_lufs": i}))
            elif i < -16:
                out.append(_f("sound", "minor", f"Integrated loudness {i} LUFS is below the −14 LUFS streaming reference; it will play quieter than neighbouring videos.", {"integrated_lufs": i}))
            elif i > -12:
                out.append(_f("sound", "info", f"Integrated loudness {i} LUFS is above −14 LUFS; platforms will turn it down, so the extra level buys nothing.", {"integrated_lufs": i}))
        if tp is not None:
            if tp >= 0:
                out.append(_f("sound", "major", f"True peak {tp} dBTP reaches full scale: clipping.", {"true_peak_dbtp": tp}))
            elif tp > -1:
                out.append(_f("sound", "minor", f"True peak {tp} dBTP leaves under 1 dB of headroom; lossy re-encoding can push peaks into clipping.", {"true_peak_dbtp": tp}))
        if lra is not None and lra > 15:
            out.append(_f("sound", "minor", f"Loudness range {lra} LU is wide; quiet passages may be lost on phones and in noisy rooms.", {"loudness_range_lu": lra}, "medium"))
        if au.get("sample_rate") and au["sample_rate"] < 44100:
            out.append(_f("sound", "minor", f"Audio sample rate {au['sample_rate']} Hz is below 44.1 kHz.", {"sample_rate": au["sample_rate"]}))
        sob = (lv.get("voice") or {}).get("speech_over_bed_db")
        if sob is not None and sob < 10:
            out.append(_f("sound", "minor", f"Speech sits only {sob} dB above what plays between speech segments (music or ambience); intelligibility is at risk.",
                          {"speech_over_bed_db": sob, "bed_level_db": lv["voice"].get("bed_level_db")}, "medium"))

    # ── voice (metrics only) ──
    sp = a.get("speech") or {}
    wpm = sp.get("words_per_minute")
    if wpm:
        if wpm > 190:
            out.append(_f("voice_performance", "minor", f"Speech pace {wpm} words per minute is fast (typical narration is 130–170).", {"words_per_minute": wpm}, "medium", "transcript"))
        elif wpm < 110:
            out.append(_f("voice_performance", "minor", f"Speech pace {wpm} words per minute is slow (typical narration is 130–170).", {"words_per_minute": wpm}, "medium", "transcript"))
    if (sp.get("low_confidence_share") or 0) > 0.15:
        out.append(_f("voice_performance", "minor", f"Speech recognition was unsure of {sp['low_confidence_share']:.0%} of words; that can mean unclear pronunciation, a loud music bed, or unusual names.",
                      {"low_confidence_words": sp.get("low_confidence_words", [])[:8]}, "low", "transcript"))
    spread = (lv.get("voice") or {}).get("f0_spread_semitones")
    if spread is not None and spread < 2 and a.get("transcript"):
        out.append(_f("voice_performance", "info", f"Pitch varies little ({spread} semitones spread); delivery may sound flat.", {"f0_spread_semitones": spread}, "low"))

    # ── text and graphics ──
    tx = a.get("text") or {}
    if tx.get("lines"):
        if tx["small_text_lines"]:
            out.append(_f("text_graphics", "minor", f"{tx['small_text_lines']} of {tx['lines']} detected text lines are under 2.5% of frame height — hard to read on a phone.",
                          {"frames": _frames_with(a, lambda l: l["height_pct"] < 2.5)}, "medium"))
        if tx["lines_outside_safe_area"]:
            out.append(_f("text_graphics", "minor", f"{tx['lines_outside_safe_area']} text line(s) sit outside the title-safe area (the inner 90% of the frame).",
                          {"frames": _frames_with(a, lambda l: l["outside_safe"])}, "medium"))
        if tx["low_contrast_lines"]:
            out.append(_f("text_graphics", "minor", f"{tx['low_contrast_lines']} text line(s) have a contrast ratio under 4.5:1 against their background.",
                          {"frames": _frames_with(a, lambda l: (l["contrast"] or 9) < 4.5)}, "low"))
        if tx["fast_reading_frames"]:
            out.append(_f("text_graphics", "minor", f"{len(tx['fast_reading_frames'])} sampled frame(s) show more than 3 words per second of the shot's duration — more than most viewers can read.",
                          {"frames": tx["fast_reading_frames"][:12]}, "low"))
    return out


def _frames_with(a: dict, pred) -> list[str]:
    return [f["id"] for f in a.get("frames", [])
            if any(pred(l) for l in (f.get("text") or {}).get("lines", []))][:12]


def drop_off_hypotheses(a: dict) -> list[dict]:
    """Moments where attention may fall. These are hypotheses: no audience data is involved."""
    out = []
    dur = a["probe"].get("duration_s") or 0
    sp, lv = a.get("speech") or {}, a.get("audio") or {}
    first = sp.get("first_word_s")
    if first is not None and first > 5:
        out.append({"t_s": 0.0, "hypothesis": f"Slow open: the first spoken word comes at {first:.1f}s.",
                    "evidence": {"first_word_s": first}, "confidence": "low"})
    for s in lv.get("silences", []):
        if s["duration"] >= 3 and s["start"] > 1 and s["end"] < dur - 1:
            out.append({"t_s": s["start"], "hypothesis": f"{s['duration']:.1f}s of near-silence from {clock(s['start'])}.",
                        "evidence": s, "confidence": "low"})
    shots = a.get("shots") or []
    if len(shots) >= 4:
        motions = [s["motion"] for s in shots]
        quiet = statistics.quantiles(motions, n=4)[0]
        for s in shots:
            if s["duration"] >= 15 and s["motion"] <= quiet:
                out.append({"t_s": s["start"], "hypothesis": f"Shot {s['id']} holds for {s['duration']:.0f}s with little on-screen movement.",
                            "evidence": {"shot": s["id"], "duration": s["duration"], "motion": s["motion"]},
                            "confidence": "low"})
    for w in sp.get("wpm_by_30s", []):
        if w["wpm"] > 200:
            out.append({"t_s": float(w["start"]), "hypothesis": f"Speech runs at {w['wpm']} words per minute in the 30s from {clock(w['start'])}; viewers may fall behind.",
                        "evidence": w, "confidence": "low"})
    return sorted(out, key=lambda h: h["t_s"])


def local_scores(a: dict, findings: list[dict]) -> list[dict]:
    """A score per dimension where measurements suffice; otherwise an explicit 'not scored'."""
    have = {"technical_quality": bool(a["probe"].get("video")),
            "sound": bool(a.get("audio")) or not a["probe"].get("audio"),
            "text_graphics": bool((a.get("text") or {}).get("frames_sampled"))}
    rows = []
    for d in DIMENSIONS:
        mine = [f for f in findings if f["dimension"] == d["id"]]
        if d["id"] in LOCALLY_SCORED and have[d["id"]]:
            score = max(1.0, 5.0 - sum(DEDUCTION[f["severity"]] for f in mine))
            rows.append({"id": d["id"], "name": d["name"], "score": score,
                         "source": "local rule set",
                         "scope": "measurable criteria only: " + _measurable(d["id"]),
                         "confidence": "medium",
                         "rationale": "; ".join(f["claim"] for f in mine if f["severity"] != "info")
                                      or "No rule in the local rule set was triggered."})
        else:
            reason = ("needs a viewer's or a model's judgement; local measurements are reported as metrics only"
                      if d["local"] != "partial" else "the required measurements were not available")
            rows.append({"id": d["id"], "name": d["name"], "score": None, "source": None,
                         "scope": None, "confidence": None, "rationale": "Not scored: " + reason + "."})
    return rows


def _measurable(dim: str) -> str:
    return {"technical_quality": "resolution, frame rate, bitrate, stream offset, black/frozen frames",
            "sound": "loudness, true peak, loudness range, speech-over-bed margin",
            "text_graphics": "text size, safe area, contrast, words per second on sampled frames"}[dim]
