#!/usr/bin/env python3
"""Self-test suite for deepdive_engine v8 — run: python3 test_deepdive_engine.py"""
import json, re, shutil, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
import main as E

OK = []

def check(name, cond):
    OK.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name)

# 1) lenient JSON parsing
check("json: fenced", E.parse_json_lenient('```json\n{"a": 1}\n```') == {"a": 1})
check("json: trailing comma + prose",
      E.parse_json_lenient('Sure! {"a": [1, 2,], "b": 3,}')["b"] == 3)

# 2) ledger novelty math
led = E.Ledger(Path("/tmp/ddt/ledger.json"))
led.data = {"episodes": [{"central_metaphor": "a lighthouse keeper's logbook",
                          "signoff_line": "keep the lamp lit",
                          "opening_words": "imagine standing on a cliff at dawn watching the ships",
                          "hook_function": E.HOOK_FUNCTIONS[0], "thesis": "t"}]}
bad = "A: Welcome to the deep dive. imagine standing on a cliff at dawn watching the ships come home."
v = led.check({"central_metaphor": "the lighthouse keeper's LOGBOOK",
               "signoff_line": "Keep the lamp lit"}, bad)
check("ledger: fingerprint hit", "welcome to the deep dive" in v["fingerprint_hits"])
check("ledger: 6-gram collision", v["opening_6gram_collisions"] != "none")
check("ledger: metaphor collision", v["metaphor_collisions"] != "none")
check("ledger: signoff collision", v["signoff_collisions"] != "none")
good = "A: A parcel of land never argues with its survey, and neither does this document."
v2 = led.check({"central_metaphor": "a land registry", "signoff_line": "mind the ink"}, good)
check("ledger: clean pass", v2["novel"])

# 3) tension lint math
flat = "\n".join(f"{'AB'[i % 2]}: exactly ten words in every single turn here now" for i in range(60))
r = E.lint_script(flat, 20, "deep_dive")
check("tension: flatline detected", "OUT OF RANGE" in r["tension_flat_deciles"])
spiky = "\n".join((f"A: short one?" if i % 4 == 0 else
                   f"B: {'a much longer expansive turn with lots of words rolling on ' * 2}")
                  for i in range(60))
r2 = E.lint_script(spiky, 20, "deep_dive")
check("tension: varied passes", "OK" in r2["tension_flat_deciles"])

# 4) full dry-run per room mode -> artifacts + alternation + tts export
for room in ("podagent", "duo", "solo"):
    out = Path(f"/tmp/ddt/{room}")
    shutil.rmtree(out, ignore_errors=True)
    cfg = E.Config(outdir=out, room=room, plan_candidates=2)
    Path("/tmp/ddt").mkdir(exist_ok=True)
    Path("/tmp/ddt/src.txt").write_text("Spec v1. PALS's Law (coined). 32 slots.")
    res = E.run_episode(["/tmp/ddt/src.txt"], cfg, E.DryRunLLM(out),
                        E.Ledger(out / "ledger.json"), ep_seed=11)
    rd = Path(res["run_dir"])                       # per-run ID-scoped artifact dir
    script = (rd / "script.txt").read_text().splitlines()
    alt_ok = all(a[0] != b[0] for a, b in zip(script, script[1:])) if len(script) > 1 else True
    check(f"{room}: artifacts", all((rd / f).exists() for f in
          ("plan.json", "plan_candidates.json", "script.txt", "performed.txt",
           "tts_script.txt", "voice_direction.json", "lint.json",
           "plan_scores.json", "run.json")))
    manifest = json.loads((rd / "run.json").read_text())
    check(f"{room}: manifest run_id tags artifacts",
          manifest["run_id"] == rd.name and len(manifest["artifacts"]) >= 8
          and all("sha256" in a for a in manifest["artifacts"]))
    check(f"{room}: runs.jsonl index appended",
          (out / "runs.jsonl").exists()
          and manifest["run_id"] in (out / "runs.jsonl").read_text())
    check(f"{room}: strict A/B alternation", alt_ok)
    tts = (rd / "tts_script.txt").read_text()
    check(f"{room}: tts tags", tts.startswith("[S1]") or tts.startswith("[S2]"))
    check(f"{room}: no raw <pause> in tts", "<pause>" not in tts)

# 4b) evidence pass (--evidence) wires the sidecar + tags its artifacts
ev_out = Path("/tmp/ddt/evidence")
shutil.rmtree(ev_out, ignore_errors=True)
ev_cfg = E.Config(outdir=ev_out, room="solo", plan_candidates=1, evidence=True)
Path("/tmp/ddt/ev_src.txt").write_text(
    "Spec v1. PALS's Law (coined by source). 32 slots. REQ-TPA-001 needs 70 records.")
res = E.run_episode(["/tmp/ddt/ev_src.txt"], ev_cfg, E.DryRunLLM(ev_out),
                    E.Ledger(ev_out / "ledger.json"), ep_seed=7)
erd = Path(res["run_dir"])
check("evidence: artifacts written",
      all((erd / f).exists() for f in ("evidence.json", "rtm.md")))
ev = json.loads((erd / "evidence.json").read_text())
check("evidence: report shape",
      isinstance(ev.get("claim_coverage"), float) and "gates" in ev
      and "no_fabricated_ids" in ev["gates"])
evman = json.loads((erd / "run.json").read_text())
check("evidence: summary in manifest",
      evman.get("evidence", {}).get("gates") == ev["gates"])

# 5) chunked extraction covers all parts
Path("/tmp/ddt/big.txt").write_text("x" * 3500)
parts = list(E.source_parts(["/tmp/ddt/big.txt"], 1200))
check("extract: chunk count", len(parts) == 4 and parts[-1][2] == 4)
check("extract: full coverage", parts[-1][3].endswith("x") and
      sum(1 for _ in parts) == parts[0][2])

# 6) --help states where bundles and the cross-run ledger actually land:
#    bundles in <outdir>/<run-id>/, series_state.json in <outdir> itself.
import subprocess
_help = subprocess.run([sys.executable, str(Path(__file__).parent / "main.py"), "--help"],
                       capture_output=True, text=True, check=True).stdout
_help = " ".join(_help.split())
check("help: --outdir is the base dir, bundles go under <run-id>",
      "bundles go to DIR/<run-id>/" in _help
      and "default: var/out/deep-dive/<run-id>/" not in _help)
check("help: --ledger default is <outdir>/series_state.json",
      "(default: <outdir>/series_state.json)" in _help)

n_fail = sum(1 for _, c in OK if not c)
print(f"\n{len(OK) - n_fail}/{len(OK)} passed")
sys.exit(1 if n_fail else 0)
