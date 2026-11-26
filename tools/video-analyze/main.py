#!/usr/bin/env python3
"""video-analyze — evidence-based analysis of a video's creative construction and technical execution."""
# MANPAGE >>>
# NAME
#     video-analyze — analyse a video's construction and execution: shots, sound, text, scores
# NEEDS
#     binary: python3, ffmpeg, ffprobe, tesseract; requirements.txt; credential: configured API key for model stage; service: Anthropic API for model stage.
# SYNOPSIS
#     video-analyze VIDEO [-o DIR] [--screenplay FILE] [--transcript FILE | --no-asr]
#                   [--llm auto|on|off] [--model ID] [--effort LEVEL] [--max-usd N]
#                   [--max-frames N] [--frame-max-edge PX] [--batch] [--reuse]
#                   [--dry-run-llm] [--json]
# DESCRIPTION
#     Measures a video locally, then (optionally) asks an Anthropic model to
#     interpret the measurements, and writes a timestamped report.
#
#     Local stage — always runs, needs no key, sends nothing anywhere:
#       - ffprobe container/stream facts and a platform-fit check;
#       - cut detection over every frame, shot table, pacing statistics, black
#         and frozen intervals, possible gradual transitions;
#       - colour/tone series (2 fps), palette, blockiness and blur (1 fps);
#       - EBU R128 loudness, true peak, silences, onsets, cut-to-onset
#         alignment, pitch spread, speech level against the bed between speech;
#       - transcript (local faster-whisper, or --transcript) with pace, pauses
#         and recognition confidence;
#       - representative frames (one per shot, more for long shots), OCR of
#         on-screen text with size, safe-area, contrast and reading-load checks;
#       - annotated frames, a contact sheet and a timeline plot;
#       - rule-based findings and scores for the measurable criteria only.
#
#     Optional checks, off by default (each adds a section to the report and
#     analysis.json; a skipped check says why):
#       --pts     per-frame timestamps from ffprobe (a full decode);
#       --motion  dense optical-flow motion on sampled frame pairs (needs
#                 opencv-python-headless, see requirements-motion.txt);
#       --grid P  gradient ratio on/off the P-pixel grid, for pixel art.
#
#     Model stage — runs when the API key variable is set (see ENVIRONMENT).
#     Claude accepts text and still images, not audio or video, so the model
#     is sent: downscaled JPEG stills of the sampled frames, the transcript
#     text, the measurements as JSON, and the screenplay text if given. It
#     returns the scene breakdown, per-dimension findings with basis and
#     confidence, rubric scores, references (verified vs inferred), retention
#     hypotheses, the screenplay comparison, and strengths / weaknesses /
#     reusable techniques / prioritised improvements. The model is checked
#     through the Models API for image and structured-output support before
#     anything is sent. transmission.json lists exactly what left the machine.
#
#     The report states what was inspected in full, what was sampled and what
#     could not be assessed. Retention statements are hypotheses: no audience
#     analytics are involved.
# OPTIONS
#     -o, --output DIR        output directory (default: var/out/video-analyze/<run-id>)
#     --screenplay FILE       screenplay/storyboard (txt, md, fountain, xml, json…) to compare
#     --transcript FILE       use this .srt/.vtt/.json transcript instead of local ASR
#     --no-asr                do not transcribe
#     --asr-model NAME        faster-whisper model (default base)
#     --language CODE         spoken language for ASR (default: auto-detect)
#     --ocr-lang LANG         tesseract language(s), e.g. eng or por+eng (default eng)
#     --no-ocr                skip on-screen text recognition
#     --cut-threshold X       scene-score threshold for a hard cut (default 0.30)
#     --sample-every S        extra frame every S seconds inside long shots (default 5)
#     --max-local-frames N    cap on representative frames (default 120)
#     --llm MODE              auto (use the model if the key is set), on, off (default auto)
#     --model ID              Anthropic model (default claude-opus-5-5)
#     --effort LEVEL          low|medium|high|xhigh|max (default medium)
#     --max-usd N             spending limit for this run in USD (default 2.00)
#     --max-frames N          most frames sent to the model (default 40)
#     --frame-max-edge PX     long edge of frames sent to the model (default 1024)
#     --retries N             API retries on rate limits / server errors (default 4)
#     --corrections N         when a reply fails validation, show the model the problems and
#                             ask for a corrected reply up to N times (0-2, default 1; each
#                             turn is billed and checked against --max-usd; off with --batch)
#     --no-cache              ignore and do not write the local response cache
#     --no-fallback           do not request server-side refusal fallback
#     --no-send-frames        send no images (text-only model analysis)
#     --no-send-transcript    do not send the transcript
#     --api-key-env NAME      variable holding the API key (default ANTROPIC_API_KEY)
#     --price-in N            USD per million input tokens (for models not in the table)
#     --price-out N           USD per million output tokens
#     --batch                 use the Message Batches API: half price, asynchronous (waits
#                             up to an hour; an interrupted run collects the same batch later)
#     --reuse                 reuse the local measurements already in the output directory
#     --dry-run-llm           show what would be sent and the cost ceiling; send nothing
#     --no-pdf                do not render report.pdf
#     --pts                   add PTS diagnostics: frame count, nominal/median interval,
#                             duplicate, decreasing and irregular timestamps, longest gaps;
#                             events at a keyframe go to notes (possible joins), not defects
#     --motion                add global/residual motion (percent of width per second) and the
#                             active-area fraction; needs opencv-python-headless, else skipped
#     --motion-pairs N        frame pairs sampled for --motion (default 12)
#     --motion-gap S          seconds between the two frames of a pair (default 0.1)
#     --grid P                add the pixel-grid alignment ratio for logical pixel size P
#                             (pixel art; P=4 means 4x4 screen pixels per art pixel); off by default
#     --grid-samples N        frames sampled for --grid (default 12)
#     --json                  print analysis.json to stdout instead of the report path
#     -h, --help              show this manpage
# EXIT STATUS
#     0  report written
#     1  the video could not be read or measured
#     2  usage error (bad option, missing argument, invalid value)
#     3  missing ffmpeg/ffprobe or unusable model-stage key/model
# ENVIRONMENT
#     ANTROPIC_API_KEY  API key for the model stage (the name is intentional;
#                       change it with --api-key-env). Read at run time only;
#                       never written to logs, reports or the cache.
#     ST_VAR, ST_RUN_ID, ST_LOG_LEVEL — set by the launcher (see README).
#     Needs ffmpeg and ffprobe on PATH; tesseract for OCR; the tool venv
#     (tools/video-analyze/.venv) for numpy, Pillow, faster-whisper, anthropic.
#     --motion also needs opencv-python-headless (requirements-motion.txt).
# FILES
#     report.md, report.pdf, analysis.json, shots.csv, frames/, annotated/, contact_sheet.jpg,
#     timeline.png, rubric.json, and (model stage) usage.json, transmission.json.
#     Model responses are cached under var/cache/video-analyze/llm/.
# EXAMPLES
#     video-analyze film.mp4
#     video-analyze film.mp4 --screenplay film.scene.xml --ocr-lang por+eng
#     video-analyze film.mp4 --llm off -o review/
#     video-analyze film.mp4 --dry-run-llm --max-frames 24
#     video-analyze film.mp4 --llm off --pts --motion --grid 4
# KEYWORDS
#     video analysis review critique screenplay narrative shots scenes pacing
#     editing loudness lufs ocr captions rubric score storyboard claude anthropic
#     pts timestamps optical-flow motion pixel-art grid
# SEE ALSO
#     transcribe - media-dl - make-video - st-man
# MANPAGE <<<

from __future__ import annotations

import argparse
import csv
import datetime as _dt
import hashlib
import json
import logging
import os
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import numpy as np  # noqa: E402

from va import (audio, frames as framelib, grid, llm, media, motion, pdf, report, rubric,  # noqa: E402
                speech, text as textlib, timing)

TOOL = "video-analyze"

# ── super-tools runtime: var/ output, per-run id, stderr logging ──────
# ST_VAR / ST_RUN_ID are set by the launcher; fall back for direct invocation.
VAR = Path(os.environ.get("ST_VAR") or Path(__file__).resolve().parents[2] / "var")
RUN_ID = os.environ.get("ST_RUN_ID") or (
    _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + os.urandom(3).hex()
)
os.environ["ST_RUN_ID"] = RUN_ID

LOG = logging.getLogger(TOOL)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog=TOOL, description="Analyse a video's construction and execution.")
    p.add_argument("video", type=Path)
    p.add_argument("-o", "--output", type=Path, default=None)
    p.add_argument("--screenplay", type=Path, default=None)
    p.add_argument("--transcript", type=Path, default=None)
    p.add_argument("--no-asr", action="store_true")
    p.add_argument("--asr-model", default="base")
    p.add_argument("--language", default=None)
    p.add_argument("--ocr-lang", default="eng")
    p.add_argument("--no-ocr", action="store_true")
    p.add_argument("--cut-threshold", type=float, default=0.30)
    p.add_argument("--sample-every", type=float, default=5.0)
    p.add_argument("--max-local-frames", type=int, default=120)
    p.add_argument("--llm", choices=("auto", "on", "off"), default="auto")
    p.add_argument("--model", default="claude-opus-5-5")
    p.add_argument("--effort", choices=("low", "medium", "high", "xhigh", "max"), default="medium")
    p.add_argument("--max-usd", type=float, default=2.0)
    p.add_argument("--max-frames", type=int, default=40)
    p.add_argument("--frame-max-edge", type=int, default=1024)
    p.add_argument("--retries", type=int, default=4)
    p.add_argument("--corrections", type=int, choices=range(llm.MAX_CORRECTIONS + 1), default=1)
    p.add_argument("--no-cache", action="store_true")
    p.add_argument("--no-fallback", action="store_true")
    p.add_argument("--no-send-frames", action="store_true")
    p.add_argument("--no-send-transcript", action="store_true")
    p.add_argument("--api-key-env", default="ANTROPIC_API_KEY")
    p.add_argument("--price-in", type=float, default=None)
    p.add_argument("--price-out", type=float, default=None)
    p.add_argument("--batch", action="store_true")
    p.add_argument("--reuse", action="store_true")
    p.add_argument("--dry-run-llm", action="store_true")
    p.add_argument("--no-pdf", action="store_true")
    p.add_argument("--pts", action="store_true")
    p.add_argument("--motion", action="store_true")
    p.add_argument("--motion-pairs", type=int, default=12)
    p.add_argument("--motion-gap", type=float, default=0.1)
    p.add_argument("--grid", type=int, default=None, metavar="P")
    p.add_argument("--grid-samples", type=int, default=12)
    p.add_argument("--json", action="store_true")
    ns = p.parse_args(argv)
    if ns.grid is not None and ns.grid < 2:
        p.error("--grid P must be at least 2")
    return ns


def _json_default(o):
    if isinstance(o, np.generic):
        return o.item()
    if isinstance(o, np.ndarray):
        return o.tolist()
    if isinstance(o, Path):
        return str(o)
    raise TypeError(type(o).__name__)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def pacing_stats(shots: list[dict], duration: float) -> dict:
    d = [s["duration"] for s in shots]
    out = {
        "shots": len(shots), "cuts": len(shots) - 1,
        "cuts_per_minute": round((len(shots) - 1) / duration * 60, 2) if duration else None,
        "mean_shot_s": round(statistics.mean(d), 2), "median_shot_s": round(statistics.median(d), 2),
        "shortest_shot_s": min(d), "longest_shot_s": max(d),
        "first_cut_s": shots[1]["start"] if len(shots) > 1 else None,
    }
    if len(d) > 2:
        out["shot_length_variation"] = round(statistics.pstdev(d) / statistics.mean(d), 2)
    # Cut rate per 30 s shows where the edit speeds up or settles.
    out["cuts_by_30s"] = [
        {"start": a, "cuts": sum(1 for s in shots[1:] if a <= s["start"] < a + 30)}
        for a in range(0, int(duration) + 1, 30) if duration - a >= 5]
    return out


def visual_stats(vs: dict) -> dict:
    if not vs.get("samples"):
        return {}
    hues = ["red", "orange", "yellow", "chartreuse", "green", "spring", "cyan", "azure", "blue",
            "violet", "magenta", "rose"]
    top = sorted(zip(hues, vs["hue_histogram"]), key=lambda x: -x[1])[:3]
    return {
        "mean_brightness": round(float(vs["luma"].mean()), 3),
        "brightness_variation_over_time": round(float(vs["luma"].std()), 3),
        "mean_contrast": round(float(vs["contrast"].mean()), 3),
        "crushed_black_share": round(float(vs["crushed"].mean()), 4),
        "clipped_white_share": round(float(vs["clipped"].mean()), 4),
        "mean_saturation": round(float(vs["saturation"].mean()), 3),
        "mean_colourfulness": round(float(vs["colourfulness"].mean()), 1),
        "dominant_hues": [{"hue": h, "share": round(s, 3)} for h, s in top if s > 0.02],
        "palette": vs["palette"],
    }


def quality_stats(q: dict) -> dict:
    out: dict = {"samples": q["samples"]}
    for key in ("block", "blur"):
        v = q[key]
        if len(v):
            med = float(np.median(v))
            out[f"{key}_median"] = round(med, 3)
            out[f"{key}_p95"] = round(float(np.percentile(v, 95)), 3)
            out[f"{key}_spikes"] = [{"t": float(t), "value": round(float(x), 3)}
                                    for t, x in zip(q["t"], v) if med > 0 and x > 2 * med]
    return out


def analyse(ns: argparse.Namespace, out: Path) -> dict:
    video = ns.video
    LOG.info("probing %s", video.name)
    probe = media.probe(video)
    if not probe["video"]:
        raise ValueError("no video stream found")
    duration = probe["duration_s"] or 0.0
    v = probe["video"]
    a: dict = {
        "tool": TOOL, "run_id": RUN_ID,
        "input": {"name": video.name, "sha256": _sha256(video), "size_bytes": video.stat().st_size},
        "probe": probe, "platform": rubric.platform_fit(probe),
    }

    LOG.info("detecting cuts over every frame; sampling blockiness and blur…")
    sp = media.scene_pass(video)
    shots, gradual = media.shots_from_scores(sp["times"], sp["scores"], duration, ns.cut_threshold)
    a.update(shots=shots, gradual_transitions=gradual, black=sp["black"], freezes=sp["freezes"],
             pacing=pacing_stats(shots, duration))

    qs = sp["quality"]
    a["quality"] = quality_stats(qs)
    LOG.info("measuring colour and tone…")
    vs = media.visual_series(video, v["width"], v["height"])
    a["visual"] = visual_stats(vs)

    if ns.pts:
        LOG.info("reading per-frame timestamps…")
        a["pts"] = timing.pts_diagnostics(video, v.get("nominal_fps") or v.get("fps"))
    if ns.motion:
        LOG.info("measuring global and residual motion…")
        fps = v.get("fps") or v.get("nominal_fps") or 0
        a["motion"] = motion.measure(video, fps, ns.motion_pairs, max(1, round(ns.motion_gap * fps)) if fps else None,
                                     duration, v["width"], v["height"])
        if a["motion"].get("skipped"):
            LOG.warning("motion: skipped (%s)", a["motion"]["skipped"])
    if ns.grid:
        LOG.info("measuring pixel-grid alignment at P=%d…", ns.grid)
        a["grid"] = grid.measure(video, v["width"], v["height"], duration, ns.grid, ns.grid_samples)

    pcm = audio.decode_mono(video) if probe["audio"] else None
    transcript = None
    if ns.transcript:
        transcript = speech.load_transcript(ns.transcript)
    elif pcm is not None and not ns.no_asr:
        transcript = speech.transcribe(pcm, ns.asr_model, ns.language)
    if transcript and not transcript["segments"]:
        transcript = None
    a["transcript"] = transcript
    a["speech"] = speech.metrics(transcript, duration) if transcript else {}

    if probe["audio"]:
        LOG.info("measuring loudness, silences, onsets and pitch…")
        lv = audio.levels(video)
        if pcm is not None:
            feat = audio.features(pcm)
            lv["onsets_per_minute"] = round(len(feat["onsets"]) / duration * 60, 1) if duration else None
            lv["voice"] = audio.voice_and_bed(feat, transcript["segments"] if transcript else None)
            lv["cut_onset_alignment"] = audio.cut_onset_alignment([s["start"] for s in shots[1:]],
                                                                  feat["onsets"])
        a["audio"] = lv
    else:
        a["audio"] = {}

    LOG.info("extracting representative frames…")
    plan = media.plan_frames(shots, ns.sample_every, ns.max_local_frames)
    (out / "frames").mkdir(parents=True, exist_ok=True)
    (out / "annotated").mkdir(exist_ok=True)
    shot_by_id = {s["id"]: s for s in shots}
    do_ocr = not ns.no_ocr and textlib.ocr_available()
    if not ns.no_ocr and not do_ocr:
        LOG.warning("tesseract not found — skipping on-screen text recognition")
    frames = []
    for f in plan:
        dest = out / "frames" / f"{f['id']}.jpg"
        if not media.extract_frame(video, f["t"], dest):
            continue
        f["path"] = str(dest)
        f["measure"] = framelib.measure(dest)
        shot = shot_by_id[f["shot"]]
        if do_ocr:
            # Dwell: how long this shot's share of screen time gives the viewer to read.
            n_in_shot = sum(1 for p in plan if p["shot"] == f["shot"])
            f["text"] = textlib.frame_text(dest, shot["duration"] / n_in_shot, ns.ocr_lang)
        ann = out / "annotated" / f"{f['id']}.jpg"
        framelib.annotate(dest, ann, f, shot)
        f["annotated"] = str(ann)
        frames.append(f)
    a["frames"] = frames
    a["text"] = textlib.summarize(frames) if do_ocr else {}
    framelib.contact_sheet(frames, out / "contact_sheet.jpg")

    if ns.screenplay:
        lines = textlib.script_lines(ns.screenplay)
        ocr_text = " ".join(l["text"] for f in frames for l in (f.get("text") or {}).get("lines", []))
        heard = " ".join(s["text"] for s in transcript["segments"]) if transcript else ""
        a["screenplay"] = {"file": ns.screenplay.name, **textlib.script_coverage(lines, heard, ocr_text)}

    rows = [{"label": "Motion (scene score)", "t": sp["times"], "v": sp["scores"], "unit": ""}]
    if vs.get("samples"):
        rows.append({"label": "Brightness", "t": vs["t"], "v": vs["luma"], "unit": ""})
    mom = [(t, m) for t, m in a["audio"].get("momentary", []) if m > -70]
    if mom:
        rows.append({"label": "Loudness (momentary)", "t": [m[0] for m in mom],
                     "v": [m[1] for m in mom], "unit": "LUFS"})
    if a["speech"].get("wpm_by_30s"):
        w = a["speech"]["wpm_by_30s"]
        rows.append({"label": "Speech rate", "t": [x["start"] + 15 for x in w],
                     "v": [x["wpm"] for x in w], "unit": "wpm"})
    framelib.timeline(out / "timeline.png", duration, [s["start"] for s in shots[1:]], rows)
    a["audio"].pop("momentary", None)

    total = len(sp["times"])
    a["coverage"] = {
        "inspected_in_full": [
            f"Cut detection and motion: all {total:,} video frames, at 320 px width.",
            "Audio levels, silences, onsets and pitch: the entire audio stream." if probe["audio"]
            else "Audio: the file has no audio stream.",
            (f"Speech: transcript of the whole audio ({transcript['source']})." if transcript
             else "Speech: no transcript was produced."),
        ],
        "sampled": [
            f"Colour and tone: {vs.get('samples', 0):,} frames (2 per second) at 160 px width.",
            f"Blockiness and blur: {qs['samples']:,} frames (1 per second) at native resolution.",
            f"Representative stills: {len(frames)} of {total:,} frames "
            f"({len(frames) / max(total, 1):.2%}) — one per shot, plus one per "
            f"{ns.sample_every:g}s inside long shots" + (f", capped at {ns.max_local_frames}" if len(plan) >= ns.max_local_frames else "") + ".",
            *( [f"PTS diagnostics: the timestamps of all {a['pts']['frames']:,} decoded video frames."]
               if a.get("pts") and not a["pts"].get("skipped") else []),
            *( [f"Motion: {a['motion']['pairs']} frame pairs ({a['motion']['pair_gap_s']}s apart) at "
                f"{a['motion']['analysis_width_px']} px width."]
               if a.get("motion") and not a["motion"].get("skipped") else
               [f"Motion: skipped ({a['motion']['skipped']})."] if a.get("motion") else []),
            *( [f"Pixel-grid ratio at P={a['grid']['p']}: {a['grid']['samples']} frames at native size."]
               if a.get("grid") and not a["grid"].get("skipped") else
               [f"Pixel-grid ratio: skipped ({a['grid']['skipped']})."] if a.get("grid") else []),
            (f"On-screen text (OCR, {ns.ocr_lang}): the same {len(frames)} stills; text that appears "
             "only between them is missed." if do_ocr else "On-screen text: OCR was not run."),
        ],
        "not_assessed": [
            "Music, ambience and sound-effect identity and fit: nothing here listens to the audio "
            "for meaning; only levels, onsets and silences are measured.",
            "Lip sync and true audio/video sync: only the container's stream offset and "
            "cut-to-onset alignment are measured.",
            "Motion quality, easing and continuity: only the amount of change between frames is measured.",
            "Emotional delivery and emphasis in the voice: only pace, pauses and pitch spread are measured.",
            "Audience retention: no analytics were supplied, so drop-off statements are hypotheses.",
        ],
    }
    a["findings"] = rubric.local_findings(a)
    a["hypotheses"] = rubric.drop_off_hypotheses(a)
    a["scores"] = rubric.local_scores(a, a["findings"])
    return a


def load_previous(ns: argparse.Namespace, out: Path) -> dict | None:
    """The local stage's saved result for this same file, so --reuse can skip re-measuring."""
    saved = out / "analysis.json"
    if not saved.is_file():
        return None
    a = json.loads(saved.read_text(encoding="utf-8"))
    if a.get("input", {}).get("sha256") != _sha256(ns.video):
        LOG.warning("--reuse: %s describes a different file; measuring again", saved)
        return None
    for f in a.get("frames", []):
        for key in ("path", "annotated"):
            if f.get(key):
                f[key] = str(out / f[key])
    a.pop("llm", None)
    LOG.info("reusing the local measurements in %s", saved)
    return a


def screenplay_for_model(path: Path, cap: int) -> tuple[str, str | None]:
    """Text to send, and a note if it is less than the whole file."""
    raw = path.read_text(encoding="utf-8", errors="replace")
    note = None
    if raw.lstrip().startswith("<") and len(raw) > cap:
        raw = "\n".join(textlib.script_lines(path))
        note = "The screenplay is markup; only its text lines (text nodes and attribute values) are used."
    if len(raw) > cap:
        note = (note + " " if note else "") + \
            f"It was still {len(raw):,} characters, so only the first {cap:,} are used."
        raw = raw[:cap]
    return raw, note


def model_stage(ns: argparse.Namespace, a: dict, out: Path) -> int:
    """Run (or dry-run) the model stage. Returns an exit code contribution."""
    cfg = llm.Config(
        model=ns.model, effort=ns.effort, api_key_env=ns.api_key_env, max_usd=ns.max_usd,
        max_frames=ns.max_frames, frame_max_edge=ns.frame_max_edge, retries=ns.retries,
        use_cache=not ns.no_cache, fallback=not ns.no_fallback, send_frames=not ns.no_send_frames,
        send_transcript=not ns.no_send_transcript, price_in=ns.price_in, price_out=ns.price_out,
        batch=ns.batch, corrections=ns.corrections, cache_dir=VAR / "cache" / TOOL / "llm")
    transcript_text = speech.as_text(a["transcript"]) if a.get("transcript") else None
    screenplay_text = None
    if ns.screenplay:
        screenplay_text, note = screenplay_for_model(ns.screenplay, cfg.screenplay_max_chars)
        if note:
            LOG.warning("screenplay: %s", note)
            a["coverage"]["sampled"].append("Screenplay for the model stage: " + note)

    if ns.dry_run_llm:
        try:
            dry = llm.Analyst(cfg, client=object())
            dry.caps = {"image_input": True, "max_images_per_request": 600}
            plan = dry.build(a, transcript_text, screenplay_text)
        except llm.LLMUnavailable as e:
            LOG.error("%s", e)
            return 3
        a["llm"] = {"dry_run": True, "model": cfg.model, "would_send": {
            "frames": plan["frames"], "near_duplicates_skipped": plan["near_duplicates_skipped"],
            "frame_max_edge": ns.frame_max_edge, "requests": 1, "batch": cfg.batch,
            "input_tokens_estimate": plan["input_tokens_estimate"],
            "transcript_chars": len(transcript_text or "") if cfg.send_transcript else 0,
            "screenplay_chars": len(screenplay_text or ""),
            "cost_ceiling_usd": plan["cost_ceiling_usd"], "limit_usd": cfg.max_usd}}
        LOG.info("dry run: would send %d stills (%d near-duplicates skipped), about %s input tokens, in 1 "
                 "request; cost ceiling $%.2f (limit $%.2f)", plan["frames"], plan["near_duplicates_skipped"],
                 f"{plan['input_tokens_estimate']:,}", plan["cost_ceiling_usd"], cfg.max_usd)
        return 0

    try:
        analyst = llm.Analyst(cfg)
        caps = analyst.verify_model()
        LOG.info("model %s: images %s, structured outputs %s, context %s tokens", caps["model"],
                 caps["image_input"], caps["structured_outputs"], f"{caps['max_input_tokens']:,}"
                 if caps["max_input_tokens"] else "?")
        a["llm"] = analyst.run(a, transcript_text, screenplay_text)
    except llm.LLMUnavailable as e:
        if ns.llm == "on":
            LOG.error("model stage: %s", e)
            return 3
        LOG.info("model stage skipped: %s", e)
        a["llm"] = {"skipped": str(e)}
        return 0
    a["llm"]["usage"] = analyst.ledger.to_dict()
    a["llm"]["transmission"] = analyst.manifest
    (out / "usage.json").write_text(json.dumps(a["llm"]["usage"], indent=2), encoding="utf-8")
    (out / "transmission.json").write_text(json.dumps(analyst.manifest, indent=2), encoding="utf-8")
    return 0


def write_outputs(a: dict, out: Path, make_pdf: bool = True) -> Path:
    with (out / "shots.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=["id", "start", "end", "duration", "cut_score", "motion"])
        w.writeheader()
        w.writerows(a["shots"])
    (out / "rubric.json").write_text(json.dumps(
        {"scale": rubric.SCALE, "dimensions": rubric.DIMENSIONS,
         "local_deductions": rubric.DEDUCTION, "locally_scored": rubric.LOCALLY_SCORED}, indent=2),
        encoding="utf-8")
    portable = json.loads(json.dumps(a, default=_json_default))
    for f in portable.get("frames", []):
        for key in ("path", "annotated"):
            if f.get(key):
                f[key] = str(Path(f[key]).relative_to(out))
    (out / "analysis.json").write_text(json.dumps(portable, indent=2, ensure_ascii=False), encoding="utf-8")
    path = out / "report.md"
    text = report.render(portable)
    path.write_text(text, encoding="utf-8")
    if make_pdf and pdf.write_pdf(text, out):
        LOG.info("wrote %s", out / "report.pdf")
    return path


def main(argv: list[str] | None = None) -> int:
    ns = parse_args(argv)
    level = os.environ.get("ST_LOG_LEVEL", "info").upper()
    # Third-party libraries (HTTP clients, model hubs) stay at WARNING so their
    # request logs never reach the terminal; only this tool logs at the chosen level.
    logging.basicConfig(level=logging.WARNING, format=f"%(levelname)s {TOOL}: %(message)s",
                        stream=sys.stderr)
    LOG.setLevel({"WARN": "WARNING"}.get(level, level))
    for path, what in ((ns.video, "video"), (ns.screenplay, "screenplay"), (ns.transcript, "transcript")):
        if path is not None and not path.is_file():
            LOG.error("%s not found: %s", what, path)
            return 2
    try:
        media.require("ffmpeg", "ffprobe")
    except media.ToolMissing as e:
        LOG.error("%s", e)
        return 3
    if ns.llm == "on" and not os.environ.get(ns.api_key_env, "").strip() and not ns.dry_run_llm:
        LOG.error("--llm on needs the API key in the environment variable %s", ns.api_key_env)
        return 3

    out = ns.output or VAR / "out" / TOOL / RUN_ID
    out.mkdir(parents=True, exist_ok=True)
    a = load_previous(ns, out) if ns.reuse else None
    if a is None:
        try:
            a = analyse(ns, out)
        except (ValueError, OSError) as e:
            LOG.error("%s", e)
            return 1

    a["promo_candidates"] = speech.promo_candidates(a.get("transcript"))

    code = 0
    if ns.llm == "off":
        a["llm"] = {"skipped": "--llm off"}
    else:
        code = model_stage(ns, a, out)
    path = write_outputs(a, out, make_pdf=not ns.no_pdf)
    LOG.info("wrote %s", out)
    if ns.json:
        print((out / "analysis.json").read_text(encoding="utf-8"))
    else:
        print(path)
    return code


if __name__ == "__main__":
    sys.exit(main())
