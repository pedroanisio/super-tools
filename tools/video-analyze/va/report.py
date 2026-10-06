"""Markdown report from the analysis dictionary."""
from __future__ import annotations

from .rubric import DIMENSIONS, SCALE
from .speech import clock

BASIS = {"direct_frames": "sampled stills", "transcript": "transcript", "local_measurement": "measurement",
         "screenplay": "screenplay", "inference": "inference"}
KINDS = {"content": "content", "sponsor_or_ad": "sponsor / ad", "title_or_ident": "title / ident",
         "call_to_action": "call to action", "credits_or_end_card": "credits / end card"}
MAX_SHOT_ROWS = 80
MAX_INLINE_FRAMES = 12


def _table(header: list[str], rows: list[list]) -> list[str]:
    def cell(v) -> str:
        return ("—" if v is None or v == "" else str(v)).replace("|", "/").replace("\n", " ")
    return (["| " + " | ".join(header) + " |", "|" + "|".join(" --- " for _ in header) + "|"]
            + ["| " + " | ".join(cell(c) for c in r) + " |" for r in rows])


def _kv(pairs: list[tuple[str, object]]) -> list[str]:
    return _table(["Measure", "Value"], [[k, v] for k, v in pairs if v not in (None, "", [], {})])


def _times(ts) -> str:
    return ", ".join(clock(t) for t in (ts or [])[:6])


def checks_section(a: dict) -> list[str]:
    """The optional checks (--pts, --motion, --grid) that were requested; nothing when none was."""
    if not any(k in a for k in ("pts", "motion", "grid")):
        return []
    L = ["", "## Optional checks", ""]
    if "pts" in a:
        p = a["pts"]
        L += ["### PTS diagnostics", ""]
        if p.get("skipped"):
            L += [f"pts: skipped ({p['skipped']})"]
        else:
            L += _kv([
                ("Frames", f"{p['frames']:,}"),
                ("Nominal / median interval", f"{p['nominal_interval_s']} s / {p['median_interval_s']} s"
                 if p.get("nominal_interval_s") else f"— / {p['median_interval_s']} s"),
                ("Duplicate timestamps", p["duplicate_timestamps"]),
                ("Decreasing timestamps", p["decreasing_timestamps"]),
                (f"Irregular intervals (more than {p['tolerance']:.0%} from the median)",
                 f"{p['irregular_intervals']} ({p['irregular_share']:.1%})"),
                ("Variable frame timing", "yes" if p["variable_frame_timing"] else "no"),
                ("Longest gaps (beyond the tolerance)", "none" if not p["longest_gaps"] else "; ".join(f"{g['interval_s']}s at {clock(g['t'])}"
                                           + (" (keyframe)" if g["at_keyframe"] else "")
                                           for g in p["longest_gaps"][:5])),
            ])
            if p["events"]:
                L += ["", "Defect events (not at a keyframe):", ""]
                L += [f"- {clock(e['t'])} — {e['kind']}, interval {e['interval_s']} s" for e in p["events"][:10]]
            if p["notes"]:
                L += ["", "Notes (not defects):", ""]
                L += [f"- {clock(n['t'])} — {n['kind']} ({n['event']}, interval {n['interval_s']} s); "
                      f"confidence {n['confidence']}; {n['recognised_by']}" for n in p["notes"][:10]]
            L += ["", p["join_detection"]]
    if "motion" in a:
        m = a["motion"]
        L += ["", "### Motion", ""]
        if m.get("skipped"):
            L += [f"motion: skipped ({m['skipped']})"]
        else:
            def mm(k: str, unit: str = "") -> str:
                v = m[k]
                return f"{v['median']}{unit} ({v['min']}–{v['max']})"
            L += _kv([
                ("Pairs sampled", f"{m['pairs']} ({m['pair_gap_s']} s apart, {m['analysis_width_px']} px wide)"),
                ("Global motion, median (min–max), % of width per second", mm("global_pct_per_s")),
                ("Residual motion over the frame, % of width per second", mm("residual_pct_per_s")),
                (f"Active area (residual above {m['active_threshold_pct_per_s']} %/s)",
                 f"{m['active_fraction']['median']:.1%} ({m['active_fraction']['min']:.1%}–{m['active_fraction']['max']:.1%})"),
                ("Residual speed inside the active area, % of width per second", mm("residual_active_pct_per_s")),
            ])
            L += ["", "Global motion is the median optical-flow vector (camera or whole-scene translation); "
                      "residual is what remains after subtracting it. Flat-coloured shapes have no texture to "
                      "track and are under-counted; this is sampled, not every frame."]
    if "grid" in a:
        g = a["grid"]
        L += ["", "### Pixel-grid alignment", ""]
        if g.get("skipped"):
            L += [f"grid: skipped ({g['skipped']})"]
        else:
            rows = [("Logical pixel size", f"P = {g['p']}"), ("Frames sampled", g["samples"]),
                    (f"Ratio at P = {g['p']}, median (min–max)", f"{g['median']} ({g['min']}–{g['max']})")]
            if g.get("ratio_2p"):
                r2 = g["ratio_2p"]
                rows.append((f"Ratio at 2P = {2 * g['p']}, median (min–max)", f"{r2['median']} ({r2['min']}–{r2['max']})"))
            L += _kv(rows)
            L += ["", "Ratio = mean gradient on the boundaries between logical pixels / mean gradient elsewhere. "
                      "About 1 means edges have no preferred grid position (smooth footage); well above 1 means "
                      "edges sit on the P grid. It does not detect codec blocking, and the grid origin is assumed "
                      "to be the top-left pixel."]
    return L


def render(a: dict) -> str:
    probe, v, au = a["probe"], a["probe"]["video"], a["probe"].get("audio")
    model = a.get("llm") or {}
    synth = model.get("synthesis")
    L: list[str] = [f"# Video analysis — {a['input']['name']}", ""]
    mode = ("local measurements + model analysis (" + model.get("model", "") + ")" if synth
            else "local measurements only")
    L.append(f"{clock(probe['duration_s'] or 0)} · {v['width']}x{v['height']} · {v['fps']} fps · "
             f"run {a['run_id']} · {mode}")
    if model.get("skipped"):
        L += ["", f"The model stage did not run: {model['skipped']}. Creative dimensions are therefore "
                  "unscored; everything below comes from local measurement."]
    if model.get("dry_run"):
        w = model["would_send"]
        L += ["", f"Model dry run: would send {w['frames']} stills (long edge {w['frame_max_edge']} px; "
                  f"{w['near_duplicates_skipped']} near-duplicates skipped), {w['transcript_chars']:,} transcript "
                  f"characters and {w['screenplay_chars']:,} screenplay characters in one request of about "
                  f"{w['input_tokens_estimate']:,} input tokens; cost ceiling ${w['cost_ceiling_usd']:.2f} "
                  f"against a ${w['limit_usd']:.2f} limit. Nothing was sent."]
    if model.get("stopped"):
        L += ["", f"The model stage stopped early: {model['stopped']}."]
    if synth:
        L += ["", "## Summary", "", synth["summary"], "", f"Premise: {synth['premise']}"]

    # ── coverage ──
    cov = a["coverage"]
    L += ["", "## What was inspected", "", "Inspected in full:", ""]
    L += [f"- {x}" for x in cov["inspected_in_full"]]
    L += ["", "Sampled:", ""] + [f"- {x}" for x in cov["sampled"]]
    if synth:
        L.append(f"- Model: {model.get('frames_sent', 0)} downscaled stills ({model.get('near_duplicate_stills_skipped', 0)} "
                 "near-duplicates left out), the transcript and the measurements. It saw no motion and heard no audio.")
    L += ["", "Not assessed:", ""] + [f"- {x}" for x in cov["not_assessed"]]
    for item in (synth or {}).get("not_assessable", []):
        L.append(f"- {item} (reported by the model)")

    # ── scores ──
    if synth and any(sc["kind"] != "content" for sc in synth.get("scenes", [])):
        L += ["", "The local measurements (pacing, speech rate, loudness, text counts) cover the whole file, "
                  "including the sponsor and packaging segments listed in the scene breakdown."]
    L += ["", "## Scores", "",
          "Scale: " + " ".join(f"**{k}** {v_.split(' — ')[0].lower()};" for k, v_ in sorted(SCALE.items(), reverse=True))
          + " full anchors in the rubric at the end.", ""]
    by_id = {d["dimension"]: d for d in (synth or {}).get("scores", [])}
    rows = []
    for s in a["scores"]:
        m = by_id.get(s["id"])
        local = f"{s['score']:g}" if s["score"] is not None else "—"
        if m:
            rows.append([s["name"], f"{m['score']}" if 1 <= m["score"] <= 5 else "not assessable", m["confidence"],
                         local, m["rationale"]])
        else:
            rows.append([s["name"], "—", "—", local, s["rationale"]])
    L += _table(["Dimension", "Model score", "Confidence", "Local score", "Rationale"], rows)
    L += ["", "The local score covers measurable criteria only (technical quality: resolution, frame "
              "rate, bitrate, stream offset; sound: loudness, peaks, range, speech-over-bed margin; text: "
              "size, safe area, contrast, reading load). It starts at 5 and loses 1 per major and 0.5 per "
              "minor finding."]

    # ── technical ──
    L += ["", "## Technical facts", ""]
    plat = a.get("platform") or {}
    L += _kv([
        ("Container", probe["container"]), ("Duration", clock(probe["duration_s"] or 0)),
        ("Video", f"{v['codec']} {v.get('profile') or ''}, {v['width']}x{v['height']}, {v['fps']} fps"
                  + (" (variable)" if v["variable_frame_rate"] else "") + f", {v['pix_fmt']}"),
        ("Video bitrate", f"{v['bitrate_bps'] / 1e6:.2f} Mbit/s ({v['bits_per_pixel']} bits per pixel)"
         if v.get("bitrate_bps") else None),
        ("Colour", " / ".join(x for x in (v.get("color_space"), v.get("color_transfer"), v.get("color_primaries")) if x)),
        ("Audio", f"{au['codec']}, {au['sample_rate']} Hz, {au.get('channel_layout') or au.get('channels')}"
         + (f", {au['bitrate_bps'] / 1000:.0f} kbit/s" if au.get("bitrate_bps") else "") if au else "none"),
        ("Audio/video start offset", f"{probe['av_start_offset_ms']:+.0f} ms" if probe.get("av_start_offset_ms") is not None else None),
        ("Shape", f"{plat.get('shape')} — suits {', '.join(plat['suits'])}" if plat.get("suits") else plat.get("shape")),
        ("Blockiness (median / p95)", f"{a['quality'].get('block_median')} / {a['quality'].get('block_p95')}"
         if a.get("quality", {}).get("block_median") is not None else None),
        ("Blur (median / p95)", f"{a['quality'].get('blur_median')} / {a['quality'].get('blur_p95')}"
         if a.get("quality", {}).get("blur_median") is not None else None),
        ("Black intervals", len(a.get("black") or []) or None),
        ("Frozen intervals", len(a.get("freezes") or []) or None),
    ])
    L += ["", "Blockiness and blur are ffmpeg's `blockdetect` and `blurdetect` values; they are "
              "comparable within this video and across your own renders, not against an absolute standard."]

    # ── scenes and shots ──
    L += ["", "## Scene and shot breakdown", ""]
    p = a["pacing"]
    L += _kv([
        ("Shots / cuts", f"{p['shots']} / {p['cuts']}"), ("Cuts per minute", p["cuts_per_minute"]),
        ("Shot length (median / mean)", f"{p['median_shot_s']}s / {p['mean_shot_s']}s"),
        ("Shortest / longest shot", f"{p['shortest_shot_s']}s / {p['longest_shot_s']}s"),
        ("First cut", clock(p["first_cut_s"]) if p.get("first_cut_s") is not None else "no cut"),
        ("Shot-length variation (std ÷ mean)", p.get("shot_length_variation")),
        ("Possible gradual transitions", len(a.get("gradual_transitions") or []) or None),
        ("Cuts with an audio onset within 0.1s",
         (lambda c: f"{c['aligned']} of {c['cuts']} ({c['aligned_share']:.0%}; {c['chance_share']:.0%} expected by chance)"
          if c.get("aligned") is not None else None)((a.get("audio") or {}).get("cut_onset_alignment") or {})),
    ])
    L += ["", "![Timeline](timeline.png)", ""]
    if synth and synth.get("scenes"):
        L += ["### Scenes", "",
              "Scene boundaries, purposes and beats are the model's reading of the shot table, the sampled "
              "stills and the transcript.", ""]
        other = [sc for sc in synth["scenes"] if sc["kind"] != "content"]
        other_s = sum(sc["end_s"] - sc["start_s"] for sc in other)
        total = probe["duration_s"] or 1
        L += [f"Content runs {clock(total - other_s)} of {clock(total)}; {clock(other_s)} ({other_s / total:.0%}) is "
              "sponsor, ad, ident, call-to-action or credits material. Scores and findings cover the content "
              "scenes only; the other scenes are marked and listed separately below.", ""]
        for i, sc in enumerate(synth["scenes"], 1):
            tag = "" if sc["kind"] == "content" else f" [{KINDS.get(sc['kind'], sc['kind'])} — not scored]"
            L.append(f"**{i}. {sc['title']}**{tag} — {clock(sc['start_s'])}–{clock(sc['end_s'])} "
                     f"({sc['end_s'] - sc['start_s']:.0f}s)")
            L.append("")
            L.append(sc["purpose"])
            L += [f"- {b}" for b in sc["beats"]] + [""]
        if other:
            L += ["### Sponsor, ad and packaging segments", ""]
            L += _table(["Kind", "Start", "End", "Length", "What"],
                        [[KINDS.get(sc["kind"], sc["kind"]), clock(sc["start_s"]), clock(sc["end_s"]),
                          f"{sc['end_s'] - sc['start_s']:.0f}s", sc["title"]] for sc in other]) + [""]
    else:
        L += ["Scene grouping needs a reading of the content, so only shots are listed here.", ""]
    promo = a.get("promo_candidates") or []
    if promo and not (synth and synth.get("scenes")):
        L += ["### Possible sponsor or call-to-action passages", "",
              "Found by keyword in the transcript; candidates only. The measurements above still include them.", ""]
        L += _table(["Kind", "Start", "End", "Matched"],
                    [[KINDS.get(c["kind"], c["kind"]), clock(c["start"]), clock(c["end"]), ", ".join(c["matched"])]
                     for c in promo]) + [""]
    L += ["### Shots", ""]
    frames_by_shot: dict = {}
    for f in a["frames"]:
        frames_by_shot.setdefault(f["shot"], []).append(f["id"])
    L += _table(["Shot", "Start", "End", "Length", "Cut score", "Motion", "Stills"],
                [[s["id"], clock(s["start"]), clock(s["end"]), f"{s['duration']:.2f}s", s["cut_score"],
                  s["motion"], " ".join(frames_by_shot.get(s["id"], []))] for s in a["shots"][:MAX_SHOT_ROWS]])
    if len(a["shots"]) > MAX_SHOT_ROWS:
        L += ["", f"First {MAX_SHOT_ROWS} of {len(a['shots'])} shots; the full table is in `shots.csv`."]
    L += ["", "Cut score is ffmpeg's scene-change score at the cut (a hard cut is ≥ the threshold). "
              "Motion is the mean frame-to-frame change inside the shot."]

    # ── frames ──
    L += ["", "## Representative frames", "",
          "Overlays: thirds grid, title-safe box (yellow), detected text (green = fine, red = small, "
          "low-contrast or outside the safe area).", ""]
    shown = a["frames"]
    if len(shown) > MAX_INLINE_FRAMES:
        step = len(shown) / MAX_INLINE_FRAMES
        shown = [shown[int(i * step)] for i in range(MAX_INLINE_FRAMES)]
    notes = {n["frame_id"]: n["note"] for n in (synth or {}).get("frame_notes", [])}
    for f in shown:
        L.append(f"![{f['id']} at {clock(f['t'])}]({f['annotated']})")
        m = f.get("measure") or {}
        note = (f"{f['id']} · {clock(f['t'])} · shot {f['shot']} · brightness {m.get('brightness')} · "
                f"contrast {m.get('contrast')} · sharpness {m.get('sharpness')} · "
                f"negative space {m.get('negative_space')}")
        if f.get("text"):
            note += f" · {f['text']['words']} words on screen"
        L += ["", note]
        if f["id"] in notes:
            L.append(f"Model, from this still: {notes[f['id']]}")
        L.append("")
    if len(a["frames"]) > len(shown):
        L += [f"{len(shown)} of {len(a['frames'])} stills shown; all are in `annotated/`, and "
              "`contact_sheet.jpg` shows them together.", ""]
    L.append("![Contact sheet](contact_sheet.jpg)")

    # ── per-dimension measurements ──
    vis = a.get("visual") or {}
    if vis:
        L += ["", "## Visual measurements", ""]
        L += _kv([
            ("Mean brightness (0–1)", vis["mean_brightness"]),
            ("Brightness variation over time", vis["brightness_variation_over_time"]),
            ("Mean contrast (luma std, 0–1)", vis["mean_contrast"]),
            ("Crushed blacks / clipped whites (share of pixels)",
             f"{vis['crushed_black_share']:.2%} / {vis['clipped_white_share']:.2%}"),
            ("Mean saturation (0–1)", vis["mean_saturation"]),
            ("Colourfulness (Hasler–Süsstrunk)", vis["mean_colourfulness"]),
            ("Dominant hues", ", ".join(f"{h['hue']} {h['share']:.0%}" for h in vis["dominant_hues"])),
            ("Palette", ", ".join(f"`{c['hex']}` {c['share']:.0%}" for c in vis["palette"])),
        ])
    L += checks_section(a)
    lv = a.get("audio") or {}
    if lv:
        voice = lv.get("voice") or {}
        L += ["", "## Sound and voice measurements", ""]
        L += _kv([
            ("Integrated loudness", f"{lv.get('integrated_lufs')} LUFS" if lv.get("integrated_lufs") is not None else None),
            ("Loudness range", f"{lv.get('loudness_range_lu')} LU" if lv.get("loudness_range_lu") is not None else None),
            ("True peak", f"{lv.get('true_peak_dbtp')} dBTP" if lv.get("true_peak_dbtp") is not None else None),
            ("RMS / noise floor", f"{lv.get('rms_db'):.1f} dB / {lv.get('noise_floor_db'):.1f} dB"
             if lv.get("rms_db") is not None and lv.get("noise_floor_db") is not None else None),
            ("Silences ≥ 0.35s (below −40 dB)", len(lv.get("silences") or [])),
            ("Audio onsets per minute", lv.get("onsets_per_minute")),
            (f"Median pitch ({voice.get('pitch_scope')})", f"{voice['median_f0_hz']} Hz "
             f"(10th–90th percentile {voice['f0_p10_hz']}–{voice['f0_p90_hz']} Hz; spread "
             f"{voice['f0_spread_semitones']} semitones)" if voice.get("median_f0_hz") else None),
            ("Speech level over the bed between speech", f"{voice['speech_over_bed_db']} dB"
             if voice.get("speech_over_bed_db") is not None else None),
        ])
    sp = a.get("speech") or {}
    if sp:
        L += ["", "### Speech", ""]
        L += _kv([
            ("Transcript source", (a.get("transcript") or {}).get("source")),
            ("Language", (a.get("transcript") or {}).get("language")),
            ("Words / segments", f"{sp['words']} / {sp['segments']}"),
            ("Pace", f"{sp['words_per_minute']} words per minute" if sp.get("words_per_minute") else None),
            ("Share of runtime with speech", f"{sp['speech_share']:.0%}" if sp.get("speech_share") is not None else None),
            ("First word", clock(sp["first_word_s"]) if sp.get("first_word_s") is not None else None),
            ("Mean words per sentence", sp.get("mean_words_per_sentence")),
            ("Pauses ≥ 0.5s / ≥ 1.5s", f"{sp.get('pauses_over_0_5s')} / {len(sp.get('pauses_over_1_5s') or [])}"
             if sp.get("word_timing") else None),
            ("Mean recognition confidence", sp.get("mean_word_confidence")),
            ("Words recognised with < 50% confidence", f"{sp['low_confidence_share']:.0%}"
             if sp.get("low_confidence_share") is not None else None),
        ])
        L += ["", "Recognition confidence is a proxy for intelligibility: it also drops for names, "
                  "jargon and speech under music."]
    tx = a.get("text") or {}
    if tx.get("frames_sampled"):
        L += ["", "## Text and graphics measurements", ""]
        L += _kv([
            ("Stills with detected text", f"{tx['frames_with_text']} of {tx['frames_sampled']}"),
            ("Text lines detected", tx.get("lines")),
            ("Median text height", f"{tx['median_text_height_pct']}% of frame height" if tx.get("median_text_height_pct") else None),
            ("Lines under 2.5% of frame height", tx.get("small_text_lines")),
            ("Lines outside the title-safe area", tx.get("lines_outside_safe_area")),
            ("Lines under 4.5:1 contrast", tx.get("low_contrast_lines")),
            ("Most words on one still", tx.get("max_words_on_frame")),
            ("Stills with text in the lower quarter", f"{tx['lower_third_text_share']:.0%}"
             if tx.get("lower_third_text_share") is not None else None),
        ])
        L += ["", "OCR misses stylised, animated or very small text and can misread graphics as text; "
                  "treat counts as approximate."]

    # ── findings ──
    L += ["", "## Findings", ""]
    for d in DIMENSIONS:
        local = [f for f in a["findings"] if f["dimension"] == d["id"]]
        remote = [f for f in (synth or {}).get("findings", []) if f["dimension"] == d["id"]]
        if not local and not remote:
            continue
        L += [f"### {d['name']}", ""]
        rows = [[f["severity"], f["claim"], _evidence(f["evidence"]), _times(f["timestamps_s"]),
                 "measurement" if f["basis"] == "local_measurement" else f["basis"], f["confidence"]]
                for f in local]
        rows += [[f["severity"], f["claim"], f["evidence"], f["when"],
                  BASIS.get(f["basis"], f["basis"]) + " (model)", f["confidence"]] for f in remote]
        L += _table(["Severity", "Finding", "Evidence", "When", "Basis", "Confidence"], rows) + [""]
    if not a["findings"] and not (synth or {}).get("findings"):
        L += ["No local rule was triggered.", ""]

    # ── audience ──
    hyp = list(a.get("hypotheses") or [])
    L += ["## Attention drop-off hypotheses", "",
          "No audience analytics were supplied; these are hypotheses to test, not measurements of retention.", ""]
    rows = [[clock(h["t_s"]), h["hypothesis"], "heuristic", h["confidence"]] for h in hyp]
    rows += [[clock(h["t_s"]), h["hypothesis"], "model", "hypothesis"]
             for h in (synth or {}).get("retention_hypotheses", [])]
    L += _table(["When", "Hypothesis", "Source", "Confidence"], rows) if rows else ["None raised."]

    # ── screenplay ──
    scr = a.get("screenplay")
    cmp_ = (synth or {}).get("screenplay_comparison") or {}
    if scr or cmp_.get("available"):
        L += ["", "## Screenplay comparison", ""]
    if scr:
        L += [f"Text-level check of `{scr['file']}`: {scr['lines_checked']} lines with four or more words; "
              f"{scr['matched']} found in the speech or on-screen text, {scr['partial']} partly found, "
              f"{scr['missing']} not found. This compares wording only; staging and timing directions "
              "cannot be checked this way.", ""]
        missing = [r for r in scr["rows"] if r["status"] == "missing"][:25]
        if missing:
            L += ["Lines not found (candidate omissions, or direction/metadata that was never meant to appear):", ""]
            L += [f"- {r['line'][:160]}" for r in missing]
            if scr["missing"] > len(missing):
                L.append(f"- … and {scr['missing'] - len(missing)} more in `analysis.json`.")
            L.append("")
    if cmp_.get("available"):
        for key, title in (("omissions", "Omissions"), ("inconsistencies", "Inconsistencies"),
                           ("execution_gaps", "Execution gaps")):
            if cmp_[key]:
                L += [f"{title} (model):", ""] + [f"- {x}" for x in cmp_[key]] + [""]

    # ── model conclusions ──
    if synth:
        if synth["references"]:
            L += ["", "## References and influences", ""]
            L += _table(["Reference", "Status", "Evidence"],
                        [[x["reference"], x["kind"], x["evidence"]] for x in synth["references"]])
        L += ["", "## Strengths", ""] + [f"- {x}" for x in synth["strengths"]]
        L += ["", "## Weaknesses", ""] + [f"- {x}" for x in synth["weaknesses"]]
        if synth["reusable_techniques"]:
            L += ["", "## Reusable techniques", ""]
            L += _table(["Technique", "Where", "How to reuse"],
                        [[t["technique"], t["where"], t["how_to_reuse"]] for t in synth["reusable_techniques"]])
        if synth["improvements"]:
            L += ["", "## Prioritised improvements", ""]
            L += _table(["Priority", "Change", "Why"],
                        [[i["priority"], i["change"], i["why"]]
                         for i in sorted(synth["improvements"], key=lambda i: i["priority"])])
    else:
        issues = [f for f in a["findings"] if f["severity"] in ("major", "minor")]
        L += ["", "## Weaknesses and improvements (measurable aspects only)", ""]
        L += ([f"- **{f['severity']}** — {f['claim']}" for f in sorted(issues, key=lambda f: f["severity"])]
              or ["- None found by the local rule set."])
        L += ["", "Strengths, reusable techniques and creative improvements need the model stage or a "
                  "human reviewer; measurements alone cannot support them."]

    # ── transmission ──
    L += ["", "## External transmission and usage", ""]
    tr, usage = model.get("transmission"), model.get("usage")
    if tr:
        chars = tr["text_chars"]
        L.append(f"Sent to the {tr['destination']}, model `{tr['model']}`, in {tr['requests']} request(s): "
                 f"{len(tr['frames'])} JPEG stills ({sum(f['bytes'] for f in tr['frames']) / 1024:.0f} KB in total), "
                 f"{chars.get('transcript', 0):,} transcript characters, {chars.get('measurements', 0):,} characters "
                 f"of measurements, {chars.get('screenplay', 0):,} screenplay characters. "
                 "The video file, its audio and its path were not sent. `transmission.json` lists every still.")
        L.append("")
        L.append(f"Usage: {usage['input_tokens']:,} input and {usage['output_tokens']:,} output tokens, "
                 f"${usage['spent_usd']:.2f} of the ${usage['limit_usd']:.2f} limit; "
                 f"{sum(1 for c in usage['calls'] if c['cached'])} of {len(usage['calls'])} calls came from the "
                 "local cache. Details in `usage.json`.")
        for n in model.get("notes", []):
            L.append(f"- {n}")
    else:
        L.append("Nothing was sent anywhere; all processing ran on this machine.")

    # ── rubric ──
    L += ["", "## Rubric", ""]
    L += [f"- **{k}** — {v_}" for k, v_ in sorted(SCALE.items(), reverse=True)]
    L += ["- **0 / not assessable** — the material available cannot support a score.", ""]
    L += _table(["Dimension", "Criteria"], [[d["name"], "; ".join(d["criteria"])] for d in DIMENSIONS])
    return "\n".join(L) + "\n"


def _evidence(e) -> str:
    if not isinstance(e, dict):
        return str(e)
    parts = []
    for k, val in e.items():
        if isinstance(val, list):
            val = ", ".join(str(x.get("t", x)) if isinstance(x, dict) else str(x) for x in val[:8])
        parts.append(f"{k}: {val}")
    return "; ".join(parts)[:300]
