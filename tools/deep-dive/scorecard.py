#!/usr/bin/env python3
"""scorecard.py — measure a deep-dive transcript's *conversational dynamics* and
compare them against the NotebookLM "Audio Overview" golden target profile.

Measurement only — no generation, no engine changes. Reads either:
  * an A:/B:-labelled transcript (our engine's script.txt / performed.txt), or
  * an .srt (a NotebookLM audio transcription, used to derive the target).

Metric definitions mirror the engine's lint_script() so numbers line up with
lint.json. Because an .srt is segmented by subtitle *cue* (~6 words) while our
script is segmented by speaker *turn* (~31 words), a raw ratio is partly
confounded by segmentation; REACTIONS PER MINUTE is reported as the robust,
segmentation-independent primary signal.

Usage:
  scorecard.py OURS.script.txt [--performed OURS.performed.txt] [--minutes N]
  scorecard.py --srt REFERENCE.srt
  scorecard.py OURS.script.txt --srt REFERENCE.srt        # side-by-side
"""
from __future__ import annotations
import argparse, re, sys
from pathlib import Path

WPM = 150
WORD = r"[\w'À-ÿ]+"          # same token class lint_script uses

# Golden target: engine corpus bands + this NotebookLM episode's observed values.
TARGET = {
    "reaction_ratio":    dict(lo=0.12, hi=0.31, aim=0.29, kind="band"),
    "reactions_per_min": dict(lo=5.0,  hi=12.0, aim=8.6,  kind="band"),
    "mean_words_seg":    dict(lo=6.0,  hi=35.0, aim=None, kind="info"),
    "question_rate":     dict(lo=0.05, hi=0.30, aim=None, kind="info"),  # turn-only; context
    "asymmetry_ratio":   dict(lo=1.5,  hi=99.0, aim=None, kind="min"),   # opener/other
    "perform_retention": dict(lo=0.95, hi=1.01, aim=1.0,  kind="band"),
}


def _words(s: str) -> int:
    return len(re.findall(WORD, s))


def parse_ab(text: str):
    """A:/B: transcript -> [(speaker, utterance)]; duration estimated from words."""
    turns = [(l[0], l.split(":", 1)[1].strip())
             for l in text.splitlines() if re.match(r"^[AB]: ", l)]
    return turns


def parse_srt(text: str):
    """.srt -> ([cue_text], duration_minutes). Cues are sub-turn fragments."""
    cues, end = [], 0.0
    block = []
    for line in text.splitlines() + [""]:
        if line.strip() == "":
            if block:
                # block[0] = index, block[1] = timestamp, rest = text
                ts = next((b for b in block if "-->" in b), "")
                txt = " ".join(b for b in block
                               if "-->" not in b and not b.strip().isdigit())
                if txt.strip():
                    cues.append(txt.strip())
                m = re.search(r"(\d\d):(\d\d):(\d\d)[,.](\d+)\s*$", ts)
                if m:
                    h, mi, s, ms = map(int, m.groups())
                    end = max(end, h*3600 + mi*60 + s + ms/1000)
            block = []
        else:
            block.append(line)
    return cues, (end / 60 if end else 0.0)


def measure_segments(segs, minutes, speakers=None, retention=None):
    """segs: list of text segments (turns or cues). speakers: parallel list or None."""
    n = max(len(segs), 1)
    wc = [_words(s) for s in segs]
    reactions = sum(1 for w in wc if 1 <= w <= 4)
    questions = sum(1 for s in segs if s.rstrip().endswith("?"))
    r = {
        "segments": n,
        "minutes": round(minutes, 1),
        "reaction_ratio": reactions / n,
        "reactions_per_min": reactions / max(minutes, 1e-9),
        "mean_words_seg": round(sum(wc) / n, 1),
        "question_rate": questions / n,
    }
    if speakers:
        opener = speakers[0]
        other = "B" if opener == "A" else "A"
        q = {"A": [0, 0], "B": [0, 0]}
        for sp, s in zip(speakers, segs):
            q[sp][0] += s.rstrip().endswith("?")
            q[sp][1] += 1
        ro = q[opener][0] / max(q[opener][1], 1)
        rx = q[other][0] / max(q[other][1], 1)
        r["opener_q"], r["other_q"] = ro, rx
        r["asymmetry_ratio"] = (ro / rx) if rx else (99.0 if ro else 0.0)
    if retention is not None:
        r["perform_retention"] = retention
    return r


def verdict(metric, val):
    t = TARGET.get(metric)
    if not t or val is None:
        return ""
    if t["kind"] == "info":
        return ""
    if t["kind"] == "min":
        return "PASS" if val >= t["lo"] else "GAP"
    return "PASS" if t["lo"] <= val <= t["hi"] else "GAP"


def fmt(metric, val):
    if val is None:
        return "  n/a "
    if metric in ("reaction_ratio", "question_rate", "perform_retention"):
        return f"{val*100:5.1f}%"
    return f"{val:6.2f}"


ROWS = [
    ("reactions_per_min", "reactions / min  (ROBUST)"),
    ("reaction_ratio",    "reaction turns (<=4 wds)"),
    ("mean_words_seg",    "mean words / segment"),
    ("question_rate",     "question rate (overall)"),
    ("asymmetry_ratio",   "question asymmetry opener/other"),
    ("perform_retention", "PERFORM turn retention"),
]


def render(cols):
    """cols: list of (label, metrics_dict, granularity)."""
    w = 30
    head = f"{'metric':<{w}}" + "".join(f"{c[0]:>16}" for c in cols) + "   target"
    print(head); print("-" * len(head))
    for key, label in ROWS:
        cells = ""
        vshow = None
        for _, m, _g in cols:
            v = m.get(key)
            vshow = v if vshow is None else vshow
            cells += f"{fmt(key, v):>16}"
        t = TARGET.get(key, {})
        tgt = ""
        if t.get("kind") == "band":
            unit = "%" if key in ("reaction_ratio", "question_rate", "perform_retention") else ""
            lo = t['lo']*100 if unit else t['lo']; hi = t['hi']*100 if unit else t['hi']
            tgt = f"  {lo:g}-{hi:g}{unit}"
        elif t.get("kind") == "min":
            tgt = f"  >= {t['lo']:g}x"
        # verdict against the FIRST column (assumed = subject under test)
        vd = verdict(key, cols[0][1].get(key))
        print(f"{label:<{w}}{cells}{tgt}   {vd}")
    print()
    for lbl, m, g in cols:
        print(f"  [{lbl}] {m['segments']} {g}, ~{m['minutes']} min")


def main():
    ap = argparse.ArgumentParser(prog="scorecard")
    ap.add_argument("script", nargs="?", help="A:/B: transcript (script.txt)")
    ap.add_argument("--performed", help="performed.txt to measure PERFORM retention")
    ap.add_argument("--srt", help="reference .srt (NotebookLM) for the target column")
    ap.add_argument("--minutes", type=int, default=0, help="override est. length")
    a = ap.parse_args()

    cols = []
    if a.script:
        turns = parse_ab(Path(a.script).read_text(errors="replace"))
        segs = [t[1] for t in turns]; speakers = [t[0] for t in turns]
        minutes = a.minutes or sum(_words(s) for s in segs) / WPM
        retention = None
        if a.performed:
            perf = parse_ab(Path(a.performed).read_text(errors="replace"))
            retention = len(perf) / max(len(turns), 1)
        m = measure_segments(segs, minutes, speakers, retention)
        cols.append(("OURS (turns)", m, "turns"))
    if a.srt:
        cues, dur = parse_srt(Path(a.srt).read_text(errors="replace"))
        m = measure_segments(cues, dur or 1)
        cols.append(("NotebookLM (cues)", m, "cues"))
    if not cols:
        ap.error("give a script.txt and/or --srt")
    render(cols)


if __name__ == "__main__":
    main()
