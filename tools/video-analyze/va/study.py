"""Channel study: compare several video-analyze runs and render one consolidated report.

ARCHITECTURAL REQUIREMENT: LLMs will always produce some form of error.
Absence of output verification is a design defect, not a runtime bug.
All LLM output must be treated as untrusted and validated explicitly.

Inputs are run directories that video-analyze wrote (each holds analysis.json
and frames/). Everything in the comparison table, the consistency labels and
the per-video pages comes from those files. The optional model stage sends
each video's measurements, its own validated model synthesis when there is
one, the opening and closing of its transcript and a few stills, and asks for
a cross-video reading; the reply goes through `study_synthesis.parse_study`
(via `llm.Analyst.call`) and is shown only if it passes.
"""
from __future__ import annotations

import base64
import html
import json
import logging
import math
import re
import statistics
from dataclasses import dataclass
from pathlib import Path

from .speech import clock
from .study_synthesis import STUDY_SCHEMA, StudyContext, parse_study

LOG = logging.getLogger("video-analyze")

MAX_VIDEOS = 12
STRIP_FRAMES = 8           # stills shown per video in the report
MODEL_FRAMES = 8           # stills sent per video to the model
MODEL_FRAME_EDGE = 768
HOOK_WORDS = 160           # transcript words sent from the opening
CLOSE_WORDS = 80           # ... and from the end
STUDY_MAX_TOKENS = 12000
CONSISTENT_CV = 0.15       # coefficient of variation at or below this reads as "consistent"
VARIES_CV = 0.35           # above this reads as "varies"

_YT_ID = re.compile(r"\[([A-Za-z0-9_-]{11})\]\.[A-Za-z0-9]+$")


class StudyInputError(ValueError):
    """A run directory cannot be used. The message is safe to print."""


@dataclass
class Run:
    """One video-analyze run directory and its analysis.json, under its key in the study."""

    key: str                # V1, V2, ...
    dir: Path
    a: dict

    @property
    def name(self) -> str:
        """The input file's name as video-analyze recorded it."""
        return self.a["input"]["name"]

    @property
    def title(self) -> str:
        """The file name without its extension and without a trailing `[YouTube id]`."""
        t = re.sub(r"\s*\[[A-Za-z0-9_-]{11}\]\.[A-Za-z0-9]+$", "", self.name)
        return re.sub(r"\.[A-Za-z0-9]{2,4}$", "", t)

    @property
    def youtube_id(self) -> str | None:
        """The 11-character YouTube id when the file name ends in `[id].ext`, else None."""
        m = _YT_ID.search(self.name)
        return m.group(1) if m else None

    @property
    def synthesis(self) -> dict | None:
        """This run's own validated model analysis, or None when it had none."""
        return (self.a.get("llm") or {}).get("synthesis")

    def frame_path(self, f: dict) -> Path:
        """Absolute path of one of the run's frame entries."""
        return (self.dir / f["path"]).resolve()


REQUIRED = ("input", "probe", "pacing", "speech", "audio", "visual", "frames", "coverage")


def load_runs(dirs: list[Path]) -> list[Run]:
    """Read each directory's analysis.json into a Run keyed V1, V2, ... in the order given.

    Raises StudyInputError when there are fewer than 2 or more than MAX_VIDEOS
    directories, when one has no readable video-analyze analysis with the
    REQUIRED sections, or when two hold the same video (by input SHA-256).
    """
    if not 2 <= len(dirs) <= MAX_VIDEOS:
        raise StudyInputError(f"a channel study needs 2 to {MAX_VIDEOS} run directories, got {len(dirs)}")
    runs, seen = [], set()
    for i, d in enumerate(dirs, 1):
        f = d / "analysis.json"
        if not f.is_file():
            raise StudyInputError(f"{d}: no analysis.json (run video-analyze on the video first)")
        try:
            a = json.loads(f.read_text(encoding="utf-8"))
        except (ValueError, UnicodeDecodeError) as e:
            raise StudyInputError(f"{f}: not readable JSON ({e})") from None
        if not isinstance(a, dict) or a.get("tool") != "video-analyze":
            raise StudyInputError(f"{f}: not a video-analyze analysis")
        missing = [k for k in REQUIRED if k not in a]
        if missing:
            raise StudyInputError(f"{f}: missing {', '.join(missing)}")
        sha = a["input"].get("sha256")
        if sha in seen:
            raise StudyInputError(f"{d}: the same video as an earlier run directory")
        seen.add(sha)
        runs.append(Run(f"V{i}", d, a))
    return runs


# ════════════════════════════════════════════════════════════════════════ #
# Deterministic comparison
# ════════════════════════════════════════════════════════════════════════ #

def _get(a: dict, *path):
    for p in path:
        if not isinstance(a, dict) or p not in a:
            return None
        a = a[p]
    return a


def _num(v) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        return None
    return float(v)


def _text_share(a: dict) -> float | None:
    t = a.get("text") or {}
    n, w = t.get("frames_sampled"), t.get("frames_with_text")
    return w / n if n and w is not None else None


# (label, unit/format, getter). The getter returns a number or None.
def _pct(v: float | None) -> float | None:
    return v * 100 if v is not None else None


def _count(v: object) -> float | None:
    """A list counts its entries; anything else is read as a number."""
    return float(len(v)) if isinstance(v, list) else _num(v)


METRICS: list[tuple[str, str, object]] = [
    ("Duration", "min", lambda a: (_num(_get(a, "probe", "duration_s")) or 0) / 60 or None),
    ("Shots", "", lambda a: _num(_get(a, "pacing", "shots"))),
    ("Cuts per minute", "", lambda a: _num(_get(a, "pacing", "cuts_per_minute"))),
    ("Median shot", "s", lambda a: _num(_get(a, "pacing", "median_shot_s"))),
    ("Longest shot", "s", lambda a: _num(_get(a, "pacing", "longest_shot_s"))),
    ("Speech share", "%", lambda a: _pct(_num(_get(a, "speech", "speech_share")))),
    ("Words per minute", "", lambda a: _num(_get(a, "speech", "words_per_minute"))),
    ("Words per sentence", "", lambda a: _num(_get(a, "speech", "mean_words_per_sentence"))),
    ("Pauses over 1.5 s", "", lambda a: _count(_get(a, "speech", "pauses_over_1_5s"))),
    ("Integrated loudness", "LUFS", lambda a: _num(_get(a, "audio", "integrated_lufs"))),
    ("Loudness range", "LU", lambda a: _num(_get(a, "audio", "loudness_range_lu"))),
    ("Voice median pitch", "Hz", lambda a: _num(_get(a, "audio", "voice", "median_f0_hz"))),
    ("Mean brightness", "", lambda a: _num(_get(a, "visual", "mean_brightness"))),
    ("Mean saturation", "", lambda a: _num(_get(a, "visual", "mean_saturation"))),
    ("Colourfulness", "", lambda a: _num(_get(a, "visual", "mean_colourfulness"))),
    ("Stills with on-screen text", "%", lambda a: _pct(_text_share(a))),
    ("Frozen intervals", "", lambda a: float(len(a.get("freezes") or []))),
]


def _fmt(v: float | None, unit: str) -> str:
    if v is None:
        return "—"
    if unit == "%":
        return f"{v:.0f}%"
    if abs(v) >= 100:
        s = f"{v:,.0f}"
    elif abs(v) >= 10:
        s = f"{v:.0f}" if v == int(v) else f"{v:.1f}"     # counts read as counts: "50", not "50.0"
    else:
        s = f"{v:.2f}".rstrip("0").rstrip(".") if v != int(v) else f"{v:.0f}"
    return f"{s} {unit}".strip() if unit not in ("",) else s


def consistency(values: list[float | None], unit: str) -> tuple[str, str]:
    """('consistent' | 'moderate' | 'varies' | 'n/a', range text) for one metric across videos."""
    vs = [v for v in values if v is not None]
    if len(vs) < 2:
        return "n/a", "—"
    lo, hi = min(vs), max(vs)
    rng = f"{_fmt(lo, unit)} – {_fmt(hi, unit)}"
    if unit in ("LUFS",):                 # a level in dB: compare the spread directly
        spread = hi - lo
        return ("consistent" if spread <= 1.5 else "moderate" if spread <= 4 else "varies"), rng
    mean = statistics.fmean(vs)
    if mean == 0:
        return ("consistent" if hi == lo else "varies"), rng
    cv = statistics.pstdev(vs) / abs(mean)
    return ("consistent" if cv <= CONSISTENT_CV else "moderate" if cv <= VARIES_CV else "varies"), rng


def comparison(runs: list[Run]) -> list[dict]:
    """One row per metric: each video's value, how it is shown, and the consistency verdict across videos."""
    rows = []
    for label, unit, get in METRICS:
        vals = [get(r.a) for r in runs]
        verdict, rng = consistency(vals, unit)
        rows.append({"metric": label, "unit": unit, "values": vals,
                     "shown": [_fmt(v, unit) for v in vals], "verdict": verdict, "range": rng})
    return rows


def shared_hues(runs: list[Run]) -> list[str]:
    """Dominant hues (share >= 10%) present in every video."""
    sets = []
    for r in runs:
        hs = {h["hue"] for h in _get(r.a, "visual", "dominant_hues") or [] if h.get("share", 0) >= 0.10}
        sets.append(hs)
    return sorted(set.intersection(*sets)) if sets else []


def model_scores(runs: list[Run]) -> tuple[list[str], dict[str, list[int | None]]]:
    """Dimension names in rubric order and each video's model score (None when absent)."""
    names: dict[str, str] = {}
    for r in runs:
        for s in r.a.get("scores") or []:
            names.setdefault(s["id"], s["name"])
    table = {}
    for dim in names:
        row = []
        for r in runs:
            sc = {d["dimension"]: d["score"] for d in (r.synthesis or {}).get("scores", [])}
            v = sc.get(dim)
            row.append(v if isinstance(v, int) and 1 <= v <= 5 else None)
        table[dim] = row
    return [names[d] for d in names], table


def pick_frames(run: Run, n: int) -> list[dict]:
    """At most `n` of the run's frames whose files exist, spread evenly over the video."""
    frames = [f for f in run.a.get("frames") or [] if f.get("path") and run.frame_path(f).is_file()]
    if len(frames) <= n:
        return frames
    step = len(frames) / n
    return [frames[int(i * step + step / 2)] for i in range(n)]


def words(transcript: dict | None) -> list[str]:
    """The transcript's words in order; empty when there is no transcript."""
    return " ".join(s.get("text", "") for s in (transcript or {}).get("segments", [])).split()


# ════════════════════════════════════════════════════════════════════════ #
# Model stage
# ════════════════════════════════════════════════════════════════════════ #

STUDY_INSTRUCTIONS = """\
CHANNEL STUDY. The videos above (V1, V2, ...) come from one channel. For each you have a few stills labelled `Vn/Fnnn`, the local measurements, the opening and closing of its transcript, and, when available, an earlier per-video model analysis (summary, scenes, techniques, strengths, weaknesses), which is itself a model reading, not ground truth.

Find what the channel does again and again — its house style and its formula — and where the videos depart from it, so a maker can reuse the formula. You cannot watch or hear the videos: base claims on the stills, the transcript excerpts and the numbers, and say which in each evidence string. When you cite a still, write it as `V2/F013`, using only the stills shown.

Return:
- channel_signature: 2–4 sentences on the channel's recognisable style and approach.
- formula: the recurring structure as ordered steps (at most 10), e.g. how a video opens, builds and closes.
- recurring_techniques: at most 12, each seen in at least two videos (list their keys in `videos`), with one sentence of evidence and how to reuse it; confidence high only when the stills or transcript show it directly.
- differences: at most 8 aspects where the videos clearly differ, each with one observation naming the videos.
- per_video: exactly one entry per video, in order V1, V2, ..., with its angle (how it frames its topic) and its standout choice.
- recommendations: at most 8 concrete steps for someone making a video in this style.
- not_assessable: at most 8 things this material cannot show (motion, music, voice delivery, retention, ...).
Keep every entry short; the reader wants the points.
"""


def _video_block(r: Run) -> str:
    a = r.a
    syn = r.synthesis or {}
    w = words(a.get("transcript"))
    per = {
        "key": r.key, "title": r.title, "duration": clock(_num(_get(a, "probe", "duration_s")) or 0),
        "measurements": {label + (f" ({unit})" if unit else ""): (round(v, 3) if v is not None else None)
                         for (label, unit, get) in METRICS for v in [get(a)]},
        "dominant_hues": _get(a, "visual", "dominant_hues"),
        "palette": [p.get("hex") for p in _get(a, "visual", "palette") or []],
        "transcript_opening": " ".join(w[:HOOK_WORDS]),
        "transcript_closing": " ".join(w[-CLOSE_WORDS:]) if len(w) > HOOK_WORDS else "",
    }
    if syn:
        per["earlier_model_analysis"] = {
            "summary": syn.get("summary"), "premise": syn.get("premise"),
            "scenes": [f"{clock(s['start_s'])}–{clock(s['end_s'])} [{s['kind']}] {s['title']}: {s['purpose']}"
                       for s in syn.get("scenes", [])],
            "reusable_techniques": [t.get("technique") for t in syn.get("reusable_techniques", [])],
            "strengths": syn.get("strengths"), "weaknesses": syn.get("weaknesses")}
    return json.dumps(per, ensure_ascii=False, separators=(",", ":"))


def build_request(runs: list[Run]) -> tuple[list[dict], StudyContext, list[dict]]:
    """Content blocks for one request, the validation context, and the manifest of stills sent."""
    from .llm import prepare_image  # numpy/PIL only when the model stage runs
    blocks: list[dict] = []
    sent: dict[str, set[str]] = {}
    manifest: list[dict] = []
    for r in runs:
        sent[r.key] = set()
        for f in pick_frames(r, MODEL_FRAMES):
            img = prepare_image(r.frame_path(f), MODEL_FRAME_EDGE)
            blocks.append({"type": "text", "text": f"{r.key}/{f['id']} | t={clock(f['t'])}"})
            blocks.append({"type": "image", "_tokens": img["tokens"], "_sha": img["sha256"],
                           "source": {"type": "base64", "media_type": "image/jpeg",
                                      "data": base64.standard_b64encode(img["data"]).decode()}})
            sent[r.key].add(f["id"])
            manifest.append({"video": r.key, "id": f["id"], "t": f["t"], "bytes": img["bytes"],
                             "sha256": img["sha256"]})
    text = "\n\n".join(f"VIDEO {r.key}\n{_video_block(r)}" for r in runs) + "\n\n" + STUDY_INSTRUCTIONS
    blocks.append({"type": "text", "text": text})
    ctx = StudyContext(videos=tuple(r.key for r in runs),
                       frames_sent={k: frozenset(v) for k, v in sent.items()})
    return blocks, ctx, manifest


def run_model(analyst, runs: list[Run]) -> dict:
    """One request for the cross-video reading; returns the model block for study.json.

    ARCHITECTURAL REQUIREMENT: LLMs will always produce some form of error.
    Absence of output verification is a design defect, not a runtime bug.
    All LLM output must be treated as untrusted and validated explicitly.
    """
    from .llm import BudgetExceeded
    content, ctx, manifest = build_request(runs)
    analyst.manifest["frames"] = manifest
    analyst.manifest["text_chars"]["study"] = len(content[-1]["text"])
    out: dict = {"model": analyst.cfg.model, "study": None, "stopped": None,
                 "frames_sent": len(manifest)}
    try:
        st = analyst.call("channel study", content, STUDY_SCHEMA, STUDY_MAX_TOKENS,
                          parse=lambda text: parse_study(text, ctx))
        if st is not None:
            out["study"] = st.to_dict()
    except BudgetExceeded as e:
        out["stopped"] = str(e)
        analyst.notes.append(f"Nothing was sent: {e}.")
    out["notes"] = analyst.notes
    out["usage"] = analyst.ledger.to_dict()
    out["transmission"] = analyst.manifest
    return out


# ════════════════════════════════════════════════════════════════════════ #
# Report (HTML -> PDF)
# ════════════════════════════════════════════════════════════════════════ #

CSS = """
@page { size: A4; margin: 16mm 15mm 18mm;
        @bottom-left { content: string(doctitle); font-size: 7.5pt; color: #8a8a8a; }
        @bottom-right { content: counter(page) " / " counter(pages); font-size: 7.5pt; color: #8a8a8a; } }
@page cover { margin: 0; @bottom-left { content: none; } @bottom-right { content: none; } }
:root { --ink: #1d1f24; --muted: #6b6f78; --rule: #d9dbe0; --accent: #2f5fd0; --soft: #f3f4f7;
        --ok: #2e7d4f; --mid: #a26b00; --var: #b0413e; }
body { font-family: "Inter", "DejaVu Sans", "Liberation Sans", Arial, sans-serif; font-size: 9.4pt;
       line-height: 1.5; color: var(--ink); }
h1 { string-set: doctitle content(); }
h2 { font-size: 15pt; margin: 0 0 8pt; padding-bottom: 4pt; border-bottom: 2px solid var(--ink);
     break-after: avoid; }
h3 { font-size: 11pt; margin: 14pt 0 5pt; break-after: avoid; color: var(--ink); }
h4 { font-size: 9.5pt; margin: 10pt 0 3pt; text-transform: uppercase; letter-spacing: .06em;
     color: var(--muted); break-after: avoid; }
p { margin: 0 0 6pt; orphans: 3; widows: 3; }
ul, ol { margin: 2pt 0 8pt; padding-left: 15pt; } li { margin: 0 0 2.5pt; }
section { break-before: page; }
.cover { page: cover; height: 297mm; box-sizing: border-box; padding: 38mm 22mm 20mm;
         background: #14161b; color: #f2f3f5; display: flex; flex-direction: column; }
.cover .kicker { font-size: 9pt; letter-spacing: .18em; text-transform: uppercase; color: #8fa8ff; }
.cover h1 { font-size: 34pt; line-height: 1.1; margin: 10pt 0 8pt; color: #fff; }
.cover .sub { font-size: 12pt; color: #c3c6cf; margin-bottom: 18pt; }
.cover .strip { display: flex; gap: 3mm; margin: 6mm 0 8mm; }
.cover .strip img { width: 54mm; height: 30.4mm; object-fit: cover; border-radius: 2mm; }
.cover .meta { margin-top: auto; font-size: 8.5pt; color: #9a9ea8; line-height: 1.7; }
.cover ol { color: #e6e8ec; font-size: 10.5pt; padding-left: 14pt; } .cover li { margin-bottom: 4pt; }
table { border-collapse: collapse; width: 100%; margin: 4pt 0 10pt; font-size: 8.2pt; }
th, td { border-bottom: 0.6px solid var(--rule); padding: 3.5pt 5pt; text-align: left; vertical-align: top; }
th { background: var(--soft); font-weight: 600; border-bottom: 1px solid #b9bcc4; }
td.num, th.num { text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }
tr { break-inside: avoid; }
.tag { display: inline-block; padding: 0 5pt; border-radius: 6pt; font-size: 7.4pt; font-weight: 600; }
.tag.consistent { background: #e3f3e9; color: var(--ok); } .tag.moderate { background: #fbf1dc; color: var(--mid); }
.tag.varies { background: #f9e3e2; color: var(--var); } .tag.na { background: var(--soft); color: var(--muted); }
.callout { background: var(--soft); border-left: 3px solid var(--accent); padding: 7pt 10pt; margin: 6pt 0 10pt;
           font-size: 10pt; }
.note { color: var(--muted); font-size: 8pt; }
.grid { display: flex; flex-wrap: wrap; gap: 2.5mm; margin: 4pt 0 8pt; }
.grid figure { margin: 0; width: 43mm; break-inside: avoid; }
.grid img { width: 43mm; height: 24.2mm; object-fit: cover; border-radius: 1mm; display: block; }
.grid figcaption { font-size: 6.8pt; color: var(--muted); margin-top: 1pt; }
.sw { display: inline-block; width: 11mm; height: 6mm; border-radius: 1mm; margin-right: 1.5mm;
      vertical-align: middle; border: 0.5px solid rgba(0,0,0,.15); }
.swl { font-size: 6.8pt; color: var(--muted); display: inline-block; width: 11mm; margin-right: 1.5mm; text-align: center; }
.tech { break-inside: avoid; border: 0.6px solid var(--rule); border-radius: 2mm; padding: 6pt 9pt; margin: 0 0 6pt; }
.tech b { font-size: 9.8pt; } .tech .vids { float: right; font-size: 7.6pt; color: var(--muted); }
.cols { display: flex; gap: 6mm; } .cols > div { flex: 1; }
.hook { font-style: italic; color: #33363d; border-left: 2px solid var(--rule); padding-left: 8pt; }
svg { display: block; }
"""


def _e(s) -> str:
    return html.escape("" if s is None else str(s))


def _img(path: Path) -> str:
    return path.as_uri()


def series(items, field: str) -> list[float | None]:
    """[{start, <field>}, ...] (or plain numbers) -> list of numbers, None where unusable."""
    out = []
    for it in items or []:
        v = it.get(field) if isinstance(it, dict) else it
        out.append(_num(v))
    return out


def _spark(values: list, w: int = 230, h: int = 34, color: str = "#2f5fd0") -> str:
    vs = [v for v in values if isinstance(v, (int, float)) and math.isfinite(v)]
    if len(vs) < 2:
        return "<span class='note'>—</span>"
    hi = max(vs) or 1
    step = w / (len(values) - 1)
    pts = " ".join(f"{i * step:.1f},{h - 2 - (v / hi) * (h - 4):.1f}"
                   for i, v in enumerate(values) if isinstance(v, (int, float)) and math.isfinite(v))
    return (f'<svg width="{w}" height="{h}" viewBox="0 0 {w} {h}"><polyline fill="none" stroke="{color}" '
            f'stroke-width="1.4" points="{pts}"/></svg><span class="note">peak {hi:.0f}</span>')


def _swatches(a: dict) -> str:
    pal = _get(a, "visual", "palette") or []
    if not pal:
        return ""
    top = "".join(f'<span class="sw" style="background:{_e(p["hex"])}"></span>' for p in pal[:6])
    lab = "".join(f'<span class="swl">{_e(p["hex"])}</span>' for p in pal[:6])
    return f"<div>{top}</div><div>{lab}</div>"


def _li(items) -> str:
    return "<ul>" + "".join(f"<li>{_e(x)}</li>" for x in items) + "</ul>" if items else ""


def render_html(runs: list[Run], study: dict, title: str) -> str:
    """The whole report as one HTML page; every string taken from a run or a model reply is escaped."""
    rows = study["comparison"]
    model = study.get("model") or {}
    syn = model.get("study")
    total = sum((_num(_get(r.a, "probe", "duration_s")) or 0) for r in runs)
    P: list[str] = ["<!doctype html><html><head><meta charset='utf-8'><title>", _e(title), "</title></head><body>"]

    # ── cover ──
    cover_frames = [pick_frames(r, 1) for r in runs]
    strip = "".join(f'<img src="{_img(r.frame_path(f[0]))}">' for r, f in zip(runs, cover_frames) if f)
    P += ['<div class="cover"><div class="kicker">Channel study · video-analyze</div>',
          f"<h1>{_e(title)}</h1>",
          f'<div class="sub">{len(runs)} videos · {clock(total)[:-2]} of footage studied</div>',
          f'<div class="strip">{strip}</div><ol>']
    P += [f"<li>{_e(r.title)} <span style='color:#8a8f99'>({clock(_num(_get(r.a, 'probe', 'duration_s')) or 0)[3:-2]})</span></li>"
          for r in runs]
    mode = (f"local measurements + cross-video model reading ({_e(model.get('model'))})" if syn
            else "local measurements" + (" + per-video model analyses" if any(r.synthesis for r in runs) else ""))
    P += ["</ol>", (f'<div class="meta">Generated {_e(study["generated"])} · {mode}<br>'
          f"Runs: {', '.join(_e(r.a.get('run_id', r.dir.name)) for r in runs)}</div></div>")]

    # ── summary ──
    P += ["<section><h2>Summary</h2>"]
    if syn:
        P += [f'<div class="callout">{_e(syn["channel_signature"])}</div>']
    consistent = [r for r in rows if r["verdict"] == "consistent"]
    varies = [r for r in rows if r["verdict"] == "varies"]
    P += ["<h4>Held constant across the channel (measured)</h4>",
          _li(f"{r['metric']}: {r['range']}" for r in consistent) or "<p class='note'>No metric is consistent across all videos.</p>",
          "<h4>Changes from video to video (measured)</h4>",
          _li(f"{r['metric']}: {r['range']}" for r in varies) or "<p class='note'>No metric varies strongly.</p>"]
    hues = shared_hues(runs)
    if hues:
        P += [f"<p>Dominant hues present in every video: <b>{_e(', '.join(hues))}</b>.</p>"]
    if syn and syn["formula"]:
        P += ["<h3>The formula</h3><ol>" + "".join(f"<li>{_e(s)}</li>" for s in syn["formula"]) + "</ol>"]
    if not syn:
        reason = model.get("skipped") or model.get("stopped") or ("; ".join(model.get("notes") or []) or None)
        P += [(f"<p class='note'>No cross-video model reading{': ' + _e(reason) if reason else ''}. "
              "Everything in this report is measured or quoted from the per-video runs.</p>")]
    P += ["</section>"]

    # ── comparison ──
    P += ["<section><h2>Side-by-side measurements</h2>",
          "<table><tr><th>Measure</th>" + "".join(f'<th class="num">{r.key}</th>' for r in runs) + "<th>Across videos</th></tr>"]
    for row in rows:
        tag = row["verdict"] if row["verdict"] != "n/a" else "na"
        P += ["<tr><td>" + _e(row["metric"]) + "</td>" + "".join(f'<td class="num">{_e(s)}</td>' for s in row["shown"])
              + f'<td><span class="tag {tag}">{_e(row["verdict"])}</span></td></tr>']
    P += ["</table>",
          f"<p class='note'>Consistent: coefficient of variation ≤ {CONSISTENT_CV:.0%} (loudness: spread ≤ 1.5 LU); "
          f"varies: above {VARIES_CV:.0%} (loudness: above 4 LU). "
          + " · ".join(f"{r.key} = {_e(r.title)}" for r in runs) + "</p>"]
    names, table = model_scores(runs)
    if any(v is not None for row in table.values() for v in row):
        P += ["<h3>Per-video model scores (1–5)</h3><table><tr><th>Dimension</th>"
              + "".join(f'<th class="num">{r.key}</th>' for r in runs) + "</tr>"]
        for name, row in zip(names, table.values()):
            P += ["<tr><td>" + _e(name) + "</td>" + "".join(f'<td class="num">{"—" if v is None else v}</td>' for v in row) + "</tr>"]
        P += ["</table><p class='note'>From each video's own model analysis; a dash means no validated model score.</p>"]
    P += ["<h3>Pacing over time</h3><table><tr><th>Video</th><th>Cuts per 30 s</th><th>Words per minute, per 30 s</th></tr>"]
    for r in runs:
        P += [(f"<tr><td>{r.key}</td><td>{_spark(series(_get(r.a, 'pacing', 'cuts_by_30s'), 'cuts'))}</td>"
              f"<td>{_spark(series(_get(r.a, 'speech', 'wpm_by_30s'), 'wpm'), color='#b0413e')}</td></tr>")]
    P += ["</table><p class='note'>Each line is scaled to its own maximum.</p></section>"]

    # ── cross-video reading ──
    if syn:
        P += ["<section><h2>Recurring techniques</h2>"]
        for t in syn["recurring_techniques"]:
            P += [(f'<div class="tech"><span class="vids">{_e(", ".join(t["videos"]))} · {_e(t["confidence"])}</span>'
                  f'<b>{_e(t["technique"])}</b><p>{_e(t["evidence"])}</p>'
                  f'<p><i>Reuse:</i> {_e(t["how_to_reuse"])}</p></div>')]
        if syn["differences"]:
            P += ["<h3>Where the videos differ</h3><table><tr><th>Aspect</th><th>Observation</th></tr>"]
            P += [f"<tr><td>{_e(d['aspect'])}</td><td>{_e(d['observation'])}</td></tr>" for d in syn["differences"]]
            P += ["</table>"]
        if syn["recommendations"]:
            P += ["<h3>Making a video in this style</h3><ol>"
                  + "".join(f"<li>{_e(x)}</li>" for x in syn["recommendations"]) + "</ol>"]
        P += [("<p class='note'>A model reading of stills, transcript excerpts and measurements; it saw no motion "
              "and heard no audio. Validated against the request before it was shown.</p></section>")]

    # ── per video ──
    notes = {n["video"]: n for n in (syn or {}).get("per_video", [])}
    for r in runs:
        a, s = r.a, r.synthesis or {}
        link = f" · youtu.be/{_e(r.youtube_id)}" if r.youtube_id else ""
        P += [f"<section><h2>{r.key} · {_e(r.title)}</h2>",
              (f"<p class='note'>{clock(_num(_get(a, 'probe', 'duration_s')) or 0)} · "
              f"{_e(_get(a, 'probe', 'video', 'width'))}×{_e(_get(a, 'probe', 'video', 'height'))} · "
              f"{_e(_get(a, 'probe', 'video', 'fps'))} fps{link} · run {_e(a.get('run_id'))}</p>")]
        n = notes.get(r.key)
        if n:
            P += [f"<div class='callout'><b>Angle.</b> {_e(n['angle'])}<br><b>Standout.</b> {_e(n['standout'])}</div>"]
        if s.get("summary"):
            P += [f"<p>{_e(s['summary'])}</p>"]
        P += ['<div class="grid">']
        for f in pick_frames(r, STRIP_FRAMES):
            P += [f'<figure><img src="{_img(r.frame_path(f))}"><figcaption>{_e(f["id"])} · {clock(f["t"])[3:]}</figcaption></figure>']
        P += ["</div>"]
        w = words(a.get("transcript"))
        if w:
            P += ["<h4>Opening words (the hook)</h4>", f"<p class='hook'>{_e(' '.join(w[:70]))}{' …' if len(w) > 70 else ''}</p>"]
        P += ['<div class="cols"><div><h4>Key measurements</h4><table>']
        for row in rows[:12]:
            P += [f"<tr><td>{_e(row['metric'])}</td><td class='num'>{_e(row['shown'][runs.index(r)])}</td></tr>"]
        P += ["</table></div><div><h4>Palette</h4>", _swatches(a)]
        hues = ", ".join(f"{h['hue']} {h['share']:.0%}" for h in _get(a, "visual", "dominant_hues") or [])
        if hues:
            P += [f"<p class='note'>Dominant hues: {_e(hues)}</p>"]
        if s.get("strengths"):
            P += ["<h4>Strengths (per-video model)</h4>", _li(s["strengths"][:4])]
        P += ["</div></div>"]
        if s.get("scenes"):
            P += ["<h4>Scene structure (per-video model)</h4><table><tr><th>Time</th><th>Kind</th><th>Scene</th></tr>"]
            P += [f"<tr><td class='num'>{clock(sc['start_s'])[3:-2]}–{clock(sc['end_s'])[3:-2]}</td>"
                  f"<td>{_e(sc['kind'].replace('_', ' '))}</td><td><b>{_e(sc['title'])}</b> — {_e(sc['purpose'])}</td></tr>"
                  for sc in s["scenes"]]
            P += ["</table>"]
        if s.get("reusable_techniques"):
            P += ["<h4>Reusable techniques (per-video model)</h4><ul>"
                  + "".join(f"<li><b>{_e(t['technique'])}</b> ({_e(t['where'])}) — {_e(t['how_to_reuse'])}</li>"
                            for t in s["reusable_techniques"][:6]) + "</ul>"]
        elif not s:
            why = (a.get("llm") or {}).get("skipped") or "; ".join((a.get("llm") or {}).get("notes") or []) or "not run"
            P += [f"<p class='note'>No per-video model analysis for this video ({_e(why[:300])}).</p>"]
        P += ["</section>"]

    # ── method ──
    P += ["<section><h2>Method and limits</h2>",
          ("<p>Each video was analysed by <code>video-analyze</code>. Cuts, motion, loudness, pitch and the "
          "transcript cover the whole file; colour, blur and on-screen text are sampled. The per-video model "
          "analysis and the cross-video reading see downscaled stills, transcript text and the numbers — never "
          "motion or sound — and every model reply was validated against what was sent before being shown.</p>")]
    for r in runs:
        P += [f"<h4>{r.key} coverage</h4>", _li(r.a["coverage"].get("sampled", [])[:6])]
    if syn and syn["not_assessable"]:
        P += ["<h4>Not assessable from this material (model)</h4>", _li(syn["not_assessable"])]
    usage = model.get("usage")
    if usage:
        P += [(f"<p class='note'>Cross-video model stage: {usage.get('input_tokens', 0):,} input and "
              f"{usage.get('output_tokens', 0):,} output tokens, ${usage.get('spent_usd', 0):.2f} of a "
              f"${usage.get('limit_usd', 0):.2f} limit; {model.get('frames_sent', 0)} stills sent.</p>")]
    if model.get("notes"):
        P += ["<h4>Model notes</h4>", _li(model["notes"])]
    P += ["<h4>Inputs</h4><table><tr><th>Key</th><th>File</th><th>SHA-256</th></tr>"]
    P += [f"<tr><td>{r.key}</td><td>{_e(r.name)}</td><td><code>{_e((r.a['input'].get('sha256') or '')[:16])}…</code></td></tr>"
          for r in runs]
    P += ["</table></section></body></html>"]
    return "".join(P)


def write_pdf(html_text: str, dest: Path) -> Path | None:
    """Write the page as a PDF at `dest`; returns None, with a warning, when weasyprint is not installed."""
    try:
        from weasyprint import CSS as Stylesheet
        from weasyprint import HTML
    except (ImportError, OSError) as e:
        LOG.warning("PDF skipped: %s (install weasyprint into the tool venv)", e)
        return None
    logging.getLogger("weasyprint").setLevel(logging.ERROR)
    logging.getLogger("fontTools").setLevel(logging.ERROR)
    HTML(string=html_text, base_url=str(dest.parent.resolve()) + "/").write_pdf(
        dest, stylesheets=[Stylesheet(string=CSS)])
    return dest
