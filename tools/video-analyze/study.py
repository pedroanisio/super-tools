#!/usr/bin/env python3
"""channel-study — compare several video-analyze runs and write one consolidated report.

ARCHITECTURAL REQUIREMENT: LLMs will always produce some form of error.
Absence of output verification is a design defect, not a runtime bug.
All LLM output must be treated as untrusted and validated explicitly.

The manpage lives in bin/channel-study. The model reply is validated by
va.study_synthesis.parse_study inside va.llm.Analyst.call.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import logging
import os
import sys
from pathlib import Path

from va import study

TOOL = "channel-study"
LOG = logging.getLogger("video-analyze")
VAR = Path(os.environ.get("ST_VAR") or Path(__file__).resolve().parents[2] / "var")
EFFORTS = ("low", "medium", "high", "xhigh", "max")


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Parse the command line; a bad option, value or run-directory count exits 2."""
    p = argparse.ArgumentParser(prog=TOOL, description="Compare video-analyze runs; write one report.")
    p.add_argument("runs", nargs="+", type=Path, metavar="RUN_DIR")
    p.add_argument("-o", "--output", type=Path)
    p.add_argument("--title", default="Channel study")
    p.add_argument("--llm", choices=("auto", "on", "off"), default="auto")
    p.add_argument("--model", default="claude-opus-5-5")
    p.add_argument("--effort", choices=EFFORTS, default="medium")
    p.add_argument("--max-usd", type=float, default=1.0)
    p.add_argument("--corrections", type=int, choices=(0, 1, 2), default=1)
    p.add_argument("--api-key-env", default="ANTROPIC_API_KEY")
    p.add_argument("--no-cache", action="store_true")
    p.add_argument("--no-pdf", action="store_true")
    p.add_argument("--json", action="store_true")
    ns = p.parse_args(argv)
    if not ns.max_usd > 0:
        p.error("--max-usd must be positive")
    if not 2 <= len(ns.runs) <= study.MAX_VIDEOS:
        p.error(f"a channel study needs 2 to {study.MAX_VIDEOS} run directories, got {len(ns.runs)}")
    return ns


def model_part(ns: argparse.Namespace, runs: list[study.Run]) -> tuple[dict, int]:
    """Run the cross-video model request, or record why it was skipped.

    Returns the report's `model` entry and an exit status: 3 when `--llm on`
    cannot be honoured (no usable key or model), otherwise 0.
    """
    if ns.llm == "off":
        return {"skipped": "--llm off"}, 0
    from va import llm
    cfg = llm.Config(model=ns.model, effort=ns.effort, api_key_env=ns.api_key_env, max_usd=ns.max_usd,
                     use_cache=not ns.no_cache, corrections=ns.corrections,
                     cache_dir=VAR / "cache" / "video-analyze" / "llm")
    try:
        analyst = llm.Analyst(cfg)
        caps = analyst.verify_model()
        if not caps.get("image_input"):
            raise llm.LLMUnavailable(f"model {ns.model} does not accept images")
    except llm.LLMUnavailable as e:
        if ns.llm == "on":
            LOG.error("model part: %s", e)
            return {}, 3
        LOG.info("model part skipped: %s", e)
        return {"skipped": str(e)}, 0
    return study.run_model(analyst, runs), 0


def to_markdown(runs: list[study.Run], st: dict, title: str) -> str:
    """Render study.md: the validated model reading when there is one, then the measurement table."""
    syn = (st.get("model") or {}).get("study")
    L = [f"# {title}", "", f"{len(runs)} videos · generated {st['generated']}", ""]
    L += [f"- **{r.key}** {r.title} (`{r.dir}`)" for r in runs] + [""]
    if syn:
        L += ["## Channel signature", "", syn["channel_signature"], "", "## Formula", ""]
        L += [f"{i}. {s}" for i, s in enumerate(syn["formula"], 1)] + ["", "## Recurring techniques", ""]
        L += [f"- **{t['technique']}** ({', '.join(t['videos'])}; {t['confidence']}) — {t['evidence']} "
              f"*Reuse:* {t['how_to_reuse']}" for t in syn["recurring_techniques"]] + [""]
        if syn["differences"]:
            L += ["## Differences", ""] + [f"- **{d['aspect']}** — {d['observation']}" for d in syn["differences"]] + [""]
        L += ["## Per video", ""] + [f"- **{n['video']}** angle: {n['angle']} Standout: {n['standout']}"
                                     for n in syn["per_video"]] + [""]
        if syn["recommendations"]:
            L += ["## Recommendations", ""] + [f"{i}. {s}" for i, s in enumerate(syn["recommendations"], 1)] + [""]
    L += ["## Measurements", "", "| Measure | " + " | ".join(r.key for r in runs) + " | Across |",
          "|---|" + "---:|" * len(runs) + "---|"]
    L += [f"| {row['metric']} | " + " | ".join(row["shown"]) + f" | {row['verdict']} |" for row in st["comparison"]]
    notes = (st.get("model") or {}).get("notes") or []
    if notes:
        L += ["", "## Model notes", ""] + [f"- {n}" for n in notes]
    return "\n".join(L) + "\n"


def main(argv: list[str] | None = None) -> int:
    """Load the runs, compare them and write the report; returns the exit status the launcher documents."""
    ns = parse_args(argv)
    level = os.environ.get("ST_LOG_LEVEL", "info").upper()
    logging.basicConfig(level=logging.WARNING, format=f"%(levelname)s {TOOL}: %(message)s", stream=sys.stderr)
    LOG.setLevel({"WARN": "WARNING"}.get(level, level))
    try:
        runs = study.load_runs(ns.runs)
    except study.StudyInputError as e:
        LOG.error("%s", e)
        return 4
    if ns.llm == "on" and not os.environ.get(ns.api_key_env, "").strip():
        LOG.error("--llm on but %s is not set", ns.api_key_env)
        return 3
    out = ns.output or VAR / "out" / TOOL / os.environ.get("ST_RUN_ID", _dt.datetime.now(_dt.UTC)
                                                         .strftime("%Y%m%dT%H%M%SZ"))
    st: dict = {"tool": TOOL, "title": ns.title,
                "generated": _dt.datetime.now(_dt.UTC).strftime("%Y-%m-%d %H:%M UTC"),
                "videos": [{"key": r.key, "title": r.title, "run_dir": str(r.dir), "run_id": r.a.get("run_id"),
                            "sha256": r.a["input"].get("sha256"), "youtube_id": r.youtube_id,
                            "has_model_analysis": r.synthesis is not None} for r in runs],
                "comparison": study.comparison(runs), "shared_hues": study.shared_hues(runs)}
    model, rc = model_part(ns, runs)
    if rc:
        return rc
    st["model"] = model
    try:
        out.mkdir(parents=True, exist_ok=True)
        if model.get("transmission"):
            (out / "transmission.json").write_text(json.dumps(model["transmission"], indent=2), encoding="utf-8")
        (out / "study.json").write_text(json.dumps(st, indent=2, ensure_ascii=False), encoding="utf-8")
        (out / "study.md").write_text(to_markdown(runs, st, ns.title), encoding="utf-8")
        page = study.render_html(runs, st, ns.title)
        (out / "study.html").write_text(page, encoding="utf-8")
        pdf = None if ns.no_pdf else study.write_pdf(page, out / "study.pdf")
    except OSError as e:
        LOG.error("could not write the report: %s", e)
        return 1
    if (model.get("usage") or {}).get("spent_usd") is not None:
        LOG.info("model part: $%.2f spent", model["usage"]["spent_usd"])
    if ns.json:
        print(json.dumps(st, indent=2, ensure_ascii=False))
    else:
        print(pdf or out / "study.html")
    return 0


if __name__ == "__main__":
    sys.exit(main())
