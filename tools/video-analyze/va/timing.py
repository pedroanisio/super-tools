"""Per-frame timestamp (PTS) diagnostics from ffprobe.

Reads the presentation time of every decoded video frame and reports frame
count, nominal and median interval, repeated and backwards timestamps,
irregular intervals and the longest gaps.

A segment or concat join can look like a timestamp irregularity, and is not a
defect of the picture. ffprobe does not expose the encoder header (x264 SEI)
that would identify a join, so joins cannot be recognised reliably here. The
one thing that can be said is that an event coincides with a keyframe, and
such events are reported as notes ("timestamp irregularity at a keyframe"),
never counted as defects, and never called joins.
"""
from __future__ import annotations

import statistics
from pathlib import Path

from .media import run

TOLERANCE = 0.20      # an interval is irregular when it differs from the median by more than this share
VFR_SHARE = 0.05      # variable frame timing when at least this share of intervals is irregular
MAX_LISTED = 20       # events listed per kind; counts are always complete
EPS = 1e-9

JOIN_STATEMENT = (
    "Segment or concat joins cannot be identified reliably from ffprobe output (the encoder SEI header "
    "is not exposed), so no join is claimed. Events that coincide with a keyframe are listed as notes "
    "and are not counted as defects; a join is one possible cause among others."
)

NOTE_KIND = "timestamp irregularity at a keyframe"


def read_frames(path: Path) -> tuple[list[float], list[bool]]:
    """Frame times (seconds, decoder output order) and a keyframe flag per frame."""
    p = run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
             "frame=pts_time,best_effort_timestamp_time,pkt_pts_time,pkt_dts_time,key_frame,pict_type,flags",
             "-of", "compact=p=0", str(path)])
    if p.returncode != 0:
        raise ValueError(f"ffprobe could not read frame timestamps of {path.name}: {p.stderr.strip()[:300]}")
    times: list[float] = []
    keys: list[bool] = []
    for line in p.stdout.splitlines():
        kv = dict(item.split("=", 1) for item in line.split("|") if "=" in item)
        t = None
        for field in ("pts_time", "best_effort_timestamp_time", "pkt_pts_time", "pkt_dts_time"):
            try:
                t = float(kv[field])
                break
            except (KeyError, ValueError):
                continue
        if t is None:
            continue
        times.append(t)
        keys.append(kv.get("key_frame") == "1" or kv.get("flags", "").startswith("K"))
    return times, keys


def analyse_times(times: list[float], nominal_fps: float | None = None,
                  keyframes: list[bool] | None = None, tolerance: float = TOLERANCE) -> dict:
    """Pure analysis of a list of frame times; `keyframes[i]` is True when frame i is a keyframe."""
    n = len(times)
    if n < 3:
        return {"frames": n, "skipped": "fewer than three frames; no intervals worth analysing"}
    keyframes = keyframes if keyframes is not None else [False] * n
    iv = [times[i] - times[i - 1] for i in range(1, n)]
    positive = [x for x in iv if x > EPS]
    med = statistics.median(positive) if positive else 0.0

    dups, decs, irregular = [], [], []
    for i, x in enumerate(iv, start=1):
        event = {"frame": i, "t": round(times[i], 6), "interval_s": round(x, 6),
                 "at_keyframe": bool(keyframes[i])}
        if abs(x) <= EPS:
            dups.append({**event, "kind": "duplicate timestamp"})
        elif x < 0:
            decs.append({**event, "kind": "decreasing timestamp"})
        elif med > 0 and abs(x - med) / med > tolerance:
            irregular.append({**event, "kind": "irregular interval",
                              "ratio_to_median": round(x / med, 3)})

    defects = [e for e in dups + decs + irregular if not e["at_keyframe"]]
    at_key = sorted((e for e in dups + decs + irregular if e["at_keyframe"]), key=lambda e: e["frame"])
    notes = [{"kind": NOTE_KIND, "t": e["t"], "frame": e["frame"], "event": e["kind"],
              "interval_s": e["interval_s"], "confidence": "low",
              "recognised_by": "the event lands on a keyframe; nothing else was checked, so this is "
                               "consistent with a segment join but does not show one"}
             for e in at_key[:MAX_LISTED]]

    def count(kind: str) -> int:
        return sum(1 for e in defects if e["kind"] == kind)

    n_irreg = count("irregular interval")
    longest = sorted(((x, i) for i, x in enumerate(iv, start=1) if med > 0 and x > med * (1 + tolerance)),
                     reverse=True)[:5]
    out = {
        "frames": n,
        "nominal_interval_s": round(1 / nominal_fps, 6) if nominal_fps else None,
        "median_interval_s": round(med, 6),
        "tolerance": tolerance,
        "duplicate_timestamps": count("duplicate timestamp"),
        "decreasing_timestamps": count("decreasing timestamp"),
        "irregular_intervals": n_irreg,
        "irregular_share": round(n_irreg / len(iv), 4),
        "variable_frame_timing": n_irreg / len(iv) >= VFR_SHARE,
        "longest_gaps": [{"t": round(times[i], 6), "interval_s": round(x, 6),
                          "ratio_to_median": round(x / med, 3) if med else None,
                          "at_keyframe": bool(keyframes[i])} for x, i in longest],
        "events": [e for e in defects][:MAX_LISTED],
        "notes": notes,
        "notes_total": len(at_key),
        "join_detection": JOIN_STATEMENT,
    }
    return out


def pts_diagnostics(path: Path, nominal_fps: float | None = None) -> dict:
    times, keys = read_frames(path)
    return analyse_times(times, nominal_fps, keys)
