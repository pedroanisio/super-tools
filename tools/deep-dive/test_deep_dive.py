#!/usr/bin/env python3
"""Self-test suite for deepdive_engine v8 — run: python3 test_deepdive_engine.py"""
import json, re, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
import main as E

OK = []

def check(name, cond):
    OK.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name)

# Strict output verification (scripted LLM; no network).
from dataclasses import FrozenInstanceError
from unittest.mock import patch
import tempfile
# _tmp/ is gitignored scratch, so a fresh clone does not have it yet.
_SCRATCH_ROOT = Path(__file__).resolve().parents[2] / "_tmp"
_SCRATCH_ROOT.mkdir(exist_ok=True)
SCRATCH = Path(tempfile.mkdtemp(prefix="st42-", dir=_SCRATCH_ROOT))

def plan_data():
    return dict(format="deep_dive", thesis="Thesis", hook_function=E.HOOK_FUNCTIONS[0],
        cold_open_image="Scene", central_metaphor="River", document_image="Map",
        mission_statement="", dramatized_detail="Dry detail", editorial_verdict="A verdict",
        consequence_leitmotif="32 slots", signoff_line="Follow the river",
        callback="River", closing_question="Where next?", tone_notes="curious",
        beats=[dict(id=1, title="Cold open and close", goal="Teach", fact_ids="F01",
                    word_budget=150, recap=False)])

class ScriptedLLM(E.LLM):
    def __init__(self, *replies):
        self.replies, self.calls = iter(replies), 0
    def complete(self, system, user, temperature, max_tokens):
        self.calls += 1
        return next(self.replies)

def rejects(name, fn, path):
    try:
        fn()
    except Exception as exc:
        check(name, isinstance(exc, getattr(E, "ModelOutputError", ())) and path in str(exc))
    else:
        check(name, False)

valid = json.dumps(plan_data())
for name, raw, path in [
    ("bad JSON", "{", "$"), ("prose", "Sure! " + valid, "$"),
    ("fenced prose", "Explanation\n```json\n" + valid + "\n```", "$"),
    ("trailing comma", valid[:-1] + ",}", "$"),
    ("duplicate", valid[:-1] + ', "thesis": "other"}', "$.thesis"),
    ("nested duplicate", valid.replace('"id": 1', '"id": 1, "id": 2'), "$.beats[0].id"),
    ("NaN", valid.replace('150', 'NaN'), "$.beats[0].word_budget"),
    ("Infinity", valid.replace('150', 'Infinity'), "$.beats[0].word_budget"),
    ("root array", "[]", "$"), ("missing", '{}', "$.format"),
    ("empty beats", json.dumps(dict(plan_data(), beats=[])), "$.beats"),
    ("unknown", json.dumps(dict(plan_data(), execute="evil")), "$.execute")]:
    rejects("strict: " + name, lambda raw=raw: E.parse_plan(raw, total_words=150), path)
for field, value in [("id", True), ("id", 0), ("word_budget", "150"),
                     ("word_budget", 0), ("title", " "), ("recap", "false"),
                     ("goal", []), ("fact_ids", []), ("extra", 1)]:
    data = plan_data(); data["beats"][0][field] = value
    rejects("beat: " + field + "=" + repr(value),
        lambda data=data: E.parse_plan(json.dumps(data), total_words=150), "$.beats[0]." + field)
data = plan_data(); data["beats"] *= 2
rejects("beat: duplicate ids", lambda: E.parse_plan(json.dumps(data), total_words=300), "$.beats[1].id")
rejects("plan: budget sum", lambda: E.parse_plan(valid, total_words=1000), "$.beats")
rejects("plan: hook enum", lambda: E.parse_plan(json.dumps(dict(plan_data(), hook_function="evil"))), "$.hook_function")
rejects("plan: sanitized leitmotif", lambda: E.parse_plan(valid, fidelity="sanitized"), "$.consequence_leitmotif")
try:
    parsed = E.parse_plan('```json\n' + valid + '\n```', total_words=150)
    check("plan: typed beats", isinstance(parsed, E.Plan) and isinstance(parsed.beats[0], E.Beat))
    try:
        parsed.thesis = "mutation"
        check("plan: frozen", False)
    except FrozenInstanceError:
        check("plan: frozen", isinstance(parsed.beats, tuple))
except (AttributeError, ValueError):
    check("plan: typed beats", False); check("plan: frozen", False)
score = dict(candidate=1, hook=8, analogy=8, leitmotif=8, thesis=8, architecture=8, total=40)
verdict = dict(scores=[score], pick=1, why="Best plan")
for field, value in [("pick", 0), ("pick", 2), ("pick", True), ("pick", "1"),
                     ("why", []), ("scores", []), ("unknown", True)]:
    rejects("judge: " + field + "=" + repr(value),
        lambda field=field, value=value: E.parse_judge(json.dumps(dict(verdict, **{field: value})), 1), "$." + field)
for raw in ["prose", '{"pass": "false", "directives": []}', '{"pass": true}',
            '{"pass": true, "directives": [7]}', '{"pass": true, "directives": [], "extra": 1}']:
    with patch.object(E.log, "warning") as warning:
        typed_plan = E.parse_plan(valid)
        result = E._beat_critic(ScriptedLLM(raw), typed_plan, "facts", typed_plan.beats[0], ["A: Text"])
    check("critic: invalid cannot pass " + raw, result == (False, []) and warning.called)
# Exercise recovery branches through the real episode pipeline.
facts_path = SCRATCH / "supplied-facts.md"
facts_path.write_text("# FACTS\n- F01: There are 32 slots [doc: test]\n")
brief_plan = dict(plan_data(), format="brief")
p1 = json.dumps(brief_plan)
p2 = json.dumps(dict(brief_plan, thesis="Second candidate"))
for raw in ("prose", json.dumps(dict(verdict, pick=999))):
    out = SCRATCH / ("fallback-" + str(len(raw)))
    cfg = E.Config(outdir=out, minutes=1, fmt="brief", room="solo", plan_candidates=2,
                   fact_sheet_path=str(facts_path))
    with patch.object(E.log, "warning") as warning:
        res = E.run_episode([], cfg, ScriptedLLM(p1, p2, raw, "A: Content?",
            '{"pass":true,"directives":[]}', "A: Content?"), E.Ledger(out / "ledger.json"), 99)
    rd = Path(res["run_dir"])
    saved = json.loads((rd / "plan_scores.json").read_text())
    check("episode: explicit judge fallback " + raw,
          saved["fallback_candidate"] == 1 and warning.called
          and json.loads((rd / "plan.json").read_text())["thesis"] == brief_plan["thesis"])

out = SCRATCH / "invalid-candidates"
cfg = E.Config(outdir=out, minutes=1, fmt="brief", room="solo", plan_candidates=2,
               fact_sheet_path=str(facts_path))
with patch.object(E.log, "warning") as warning:
    try:
        E.run_episode([], cfg, ScriptedLLM("bad JSON", '{"beats": []}'), E.Ledger(out / "ledger.json"), 99)
        check("episode: all candidates fail", False)
    except SystemExit as exc:
        check("episode: all candidates fail", "all candidates failed" in str(exc) and warning.call_count == 2)

out = SCRATCH / "drop-candidate"
cfg.plan_candidates = 2; cfg.outdir = out
fake = ScriptedLLM("bad JSON", p1, "A: First?", "critic prose", "A: Second?",
                   "critic prose again", "A: Second?")
with patch.object(E.log, "warning") as warning:
    res = E.run_episode([], cfg, fake, E.Ledger(out / "ledger.json"), 99)
check("episode: drops invalid candidate", len(json.loads((Path(res["run_dir"]) / "plan_candidates.json").read_text())) == 1)
check("episode: critic bounded to two failed attempts", fake.calls == 7 and
      any(c.args[0] == "beat.ship_with_open_notes" for c in warning.call_args_list))

for raw in ('{}', '{"pass":true,"directives":[],"pass":false}', '{"pick":NaN}'):
    rejects("judge malformed: " + raw, lambda raw=raw: E.parse_judge(raw, 1), "$")
for field, value, path in [("hook", 11, "hook"), ("hook", True, "hook"),
                           ("total", 0, "total"), ("candidate", 2, "candidate")]:
    data = dict(verdict, scores=[dict(score, **{field: value})])
    rejects("judge score: " + field + repr(value), lambda data=data: E.parse_judge(json.dumps(data), 1), "$.scores[0]." + path)
check("critic: valid typed false", E.parse_critic('{"pass":false,"directives":["Fix"]}') == E.CriticVerdict(False, ("Fix",)))
check("judge: valid typed verdict", isinstance(E.parse_judge(json.dumps(verdict), 1), E.JudgeVerdict))
long_data = plan_data()
long_data["beats"] = [dict(long_data["beats"][0], id=i+1, word_budget=500) for i in range(12)]
long_raw = json.dumps(long_data)
check("plan: valid long budgets", len(E.parse_plan(long_raw, total_words=6000, minutes=40, beat_lo=9, beat_hi=14).beats) == 12)
for change, path in [(dict(word_budget=700), "word_budget"), (dict(recap=True), "recap")]:
    data = json.loads(long_raw); data["beats"][0].update(change)
    rejects("long plan: " + path, lambda data=data: E.parse_plan(json.dumps(data), minutes=40), "$.beats[0]." + path)
rejects("long plan: beat count", lambda: E.parse_plan(long_raw, minutes=40, beat_lo=13, beat_hi=14), "$.beats")
rejects("plan: hook cooldown", lambda: E.parse_plan(valid, cooldown=[E.HOOK_FUNCTIONS[0]]), "$.hook_function")
rejects("plan: wrong format", lambda: E.parse_plan(valid, fmt="brief"), "$.format")

for field in ("dramatized_detail", "editorial_verdict"):
    data = dict(plan_data(), consequence_leitmotif="", dramatized_detail="", editorial_verdict="")
    data[field] = "forbidden"
    rejects("sanitized: " + field, lambda data=data: E.parse_plan(json.dumps(data), fidelity="sanitized"), "$." + field)
for field in ("dramatized_detail", "editorial_verdict", "consequence_leitmotif"):
    data = dict(plan_data(), **{field: ""})
    rejects("uncanny: " + field, lambda data=data: E.parse_plan(json.dumps(data), fidelity="uncanny"), "$." + field)
data = dict(plan_data(), format="brief"); data["beats"][0]["word_budget"] = 300
rejects("brief: budget cap", lambda: E.parse_plan(json.dumps(data), fmt="brief"), "$.beats[0].word_budget")

for field in ("hook", "total"):
    data = dict(verdict, scores=[dict(score, **{field: 10 ** 400})])
    rejects("judge: huge " + field, lambda data=data: E.parse_judge(json.dumps(data), 1), "$.scores[0]." + field)
rejects("strict: overflow number", lambda: E.parse_plan(valid.replace('150', '1e999')), "$.beats[0].word_budget")
rejects("strict: extra object", lambda: E.parse_plan(valid + valid), "$")
rejects("strict: bare fence", lambda: E.parse_plan('```\n' + valid + '\n```'), "$")
rejects("strict: too deep", lambda: E.parse_plan('{"x":' + '[' * 2000 + '0' + ']' * 2000 + '}'), "$")

# Round 2 raw output verification (offline).
for label, raw, line in [("prose", "Here is dialogue", "line 1"),
    ("fence", "```\nA: Hi\n```", "line 1"), ("stage", "[music]", "line 1"),
    ("speaker", "C: Hi", "line 1"), ("empty turn", "A:", "line 1"),
    ("empty", " \n", "empty"), ("mixed", "A: Hi\n\nprose", "line 3")]:
    rejects("dialogue: " + label, lambda raw=raw: E.parse_dialogue(raw), line)
try:
    turns = E.parse_dialogue("\n A: Hi \nB: Yes: really\n")
    check("dialogue: typed", turns == (E.DialogueTurn("A", "Hi"), E.DialogueTurn("B", "Yes: really")))
    try:
        turns[0].text = "mutated"
        check("dialogue: frozen", False)
    except FrozenInstanceError:
        check("dialogue: frozen", True)
except AttributeError:
    check("dialogue: typed", False); check("dialogue: frozen", False)

def raw_episode(name, replies, critique=False, plan=None):
    out = SCRATCH / name
    cfg = E.Config(outdir=out, minutes=1, fmt="brief", room="solo", plan_candidates=1,
                   critique=critique, fact_sheet_path=str(facts_path))
    fake = ScriptedLLM(json.dumps(plan or brief_plan), *replies)
    result = E.run_episode([], cfg, fake, E.Ledger(out / "ledger.json"), 42)
    return Path(result["run_dir"]), fake

with patch.object(E.log, "warning"):
    try:
        raw_episode("raw-invalid", ["prose", "prose"])
        check("script: clean exit", False)
    except SystemExit as exc:
        check("script: clean exit", "beat 1" in str(exc) and "line 1" in str(exc))
    except Exception:
        check("script: clean exit", False)
check("script: no empty beat", not list((SCRATCH / "raw-invalid").glob("*/script.txt")) and
      not any(p.read_text().strip() for p in (SCRATCH / "raw-invalid").glob("*/script.partial.txt")))
try:
    rd, fake = raw_episode("raw-recovers", ["prose", "A: Valid", '{"pass":true,"directives":[]}', "A: Valid"])
    check("script: prose then valid", (rd / "script.txt").read_text() == "A: Valid" and fake.calls == 5)
except Exception:
    check("script: prose then valid", False)
two = dict(brief_plan, beats=[dict(brief_plan["beats"][0], word_budget=75),
                             dict(brief_plan["beats"][0], id=2, word_budget=75)])
try:
    raw_episode("raw-partial", ["A: Completed", '{"pass":true,"directives":[]}', "prose", "prose"], plan=two)
    check("script: checkpoint", False)
except SystemExit as exc:
    partials = list((SCRATCH / "raw-partial").glob("*/script.partial.txt"))
    check("script: checkpoint", "beat 2" in str(exc) and len(partials) == 1 and partials[0].read_text() == "A: Completed")
except Exception:
    check("script: checkpoint", False)
small = E.parse_plan(valid)
beat = E.replace(small.beats[0], word_budget=26)
args = (small, "facts", beat, [], {"A": "Host A", "B": "Host B"}, {"opener": "A"})
try:
    fake = ScriptedLLM("prose", "A: One two")
    check("duo: retry", E._duo_beat(fake, *args) == ["A: One two"] and fake.calls == 2)
except Exception:
    check("duo: retry", False)
fake = ScriptedLLM("prose", "prose")
rejects("duo: prose twice", lambda: E._duo_beat(fake, *args), "line 1")
check("duo: bound", fake.calls == 2)
rejects("duo: wrong speaker", lambda: E._duo_beat(ScriptedLLM("B: No", "B: No"), *args), "line 1")
rejects("duo: multiple turns", lambda: E._duo_beat(ScriptedLLM("A: One\nA: Two", "A: One\nA: Two"), *args), "one turn")
rejects("duo: tiny budget cannot ship empty", lambda: E._duo_beat(ScriptedLLM(), small, "facts",
    E.replace(beat, word_budget=1), [], {"A": "Host A", "B": "Host B"}, {"opener": "A"}), "empty")
for name, critique, reply in [("critique-prose", True, "prose"), ("critique-retention", True, "A: Short"),
    ("perform-prose", False, "A: New\nB: New\nprose"), ("perform-retention", False, "A: Short")]:
    original = "A: Original\nB: Original"
    replies = [original, '{"pass":true,"directives":[]}', reply]
    if critique:
        replies.append(original)
    with patch.object(E.log, "warning") as warning:
        rd, _ = raw_episode(name, replies, critique)
    check(name + ": original", (rd / "performed.txt").read_text() == original)
    if critique:
        check(name + ": logged", any(c.args[0] == "critique.kept_original" for c in warning.call_args_list))
rd, _ = raw_episode("perform-render", ["A: Original", '{"pass":true,"directives":[]}', "\n A: Revised \n"])
check("perform: render", (rd / "performed.txt").read_text() == "A: Revised")
for host, replies in [("A", [" "]), ("B", ["brief", " "])]:
    rejects("brief: empty " + host, lambda replies=replies: E._podagent_beat(ScriptedLLM(*replies),
        small, "facts", beat, [], {"A": "agenda", "B": "agenda"}, "style", {"contract_extra": ""}, {}), "host " + host)
rejects("weaver: prose", lambda: E._podagent_beat(ScriptedLLM("brief", "brief", "prose"),
    small, "facts", beat, [], {"A": "agenda", "B": "agenda"}, "style", {"contract_extra": ""}, {}), "line 1")
source = SCRATCH / "raw-source.txt"; source.write_text("x" * 30)
for name, size, replies, part in [("single", 100, ["prose"], "single"),
    ("partial", 20, ["prose"], "part 1/2"), ("merged", 20, ["- Claim", "- Claim", "prose"], "merged")]:
    rejects("facts: " + name, lambda size=size, replies=replies: E.extract_fact_sheet(ScriptedLLM(*replies),
        [str(source)], E.Config(source_chunk_chars=size)), part)
check("facts: provenance", E.extract_fact_sheet(ScriptedLLM("- Claim"), [str(source)],
    E.Config(source_chunk_chars=100, max_source_chars=10, allow_truncate=True)).startswith("> PROVENANCE WARNING:"))
from io import BytesIO
payload = dict(stop_reason="max_tokens", content=[dict(type="text", text="A: Partial")],
               usage=dict(input_tokens=11, output_tokens=7))
client = object.__new__(E.AnthropicLLM)
client.model, client.key = "test-sonnet", "offline-stub"
client.calls = client.in_tokens = client.out_tokens = 0
with patch.object(E.urllib.request, "urlopen", return_value=BytesIO(json.dumps(payload).encode())) as http:
    rejects("transport: truncated", lambda: client.complete("system", "user", 0, 10), "truncated at max_tokens")
check("transport: usage and bound", (client.calls, client.in_tokens, client.out_tokens, http.call_count) == (1, 11, 7, 1))
class RecordingLLM(ScriptedLLM):
    def __init__(self, *replies):
        super().__init__(*replies); self.users = []
    def complete(self, system, user, temperature, max_tokens):
        self.users.append(user)
        return super().complete(system, user, temperature, max_tokens)
fake = RecordingLLM("A: First", "prose", "A: Second", '{"pass":true,"directives":[]}')
with patch.object(E.log, "warning"), patch.object(E, "replace", wraps=E.replace) as replaced:
    E._write_beat(fake, E.Config(room="solo"), small, "facts", beat, [], host_sys={}, agendas={},
        style="", fid={}, spec={}, seed={}, sys_prompt="writer")
check("critic: no empty directives", not replaced.called)
fake = RecordingLLM("prose", "A: Recovered", '{"pass":true,"directives":[]}')
with patch.object(E.log, "warning"):
    recovered = E._write_beat(fake, E.Config(room="solo"), small, "facts", beat, [], host_sys={}, agendas={},
        style="", fid={}, spec={}, seed={}, sys_prompt="writer")
check("script: parse error reaches writer", recovered == ["A: Recovered"] and
      "CRITIC DIRECTIVES: dialogue line 1" in fake.users[1])


if "--verification-only" in sys.argv:
    n_fail = sum(1 for _, c in OK if not c)
    print(f"\n{len(OK) - n_fail}/{len(OK)} passed")
    sys.exit(1 if n_fail else 0)

# 2) ledger novelty math
led = E.Ledger(Path(f"{SCRATCH}/ledger.json"))
led.data = {"episodes": [{"central_metaphor": "a lighthouse keeper's logbook",
                          "signoff_line": "keep the lamp lit",
                          "opening_words": "imagine standing on a cliff at dawn watching the ships",
                          "hook_function": E.HOOK_FUNCTIONS[0], "thesis": "t"}]}
bad = "A: Welcome to the deep dive. imagine standing on a cliff at dawn watching the ships come home."
v = led.check(E.parse_plan(json.dumps(dict(plan_data(), central_metaphor="the lighthouse keeper's LOGBOOK",
               signoff_line="Keep the lamp lit"))), bad)
check("ledger: fingerprint hit", "welcome to the deep dive" in v["fingerprint_hits"])
check("ledger: 6-gram collision", v["opening_6gram_collisions"] != "none")
check("ledger: metaphor collision", v["metaphor_collisions"] != "none")
check("ledger: signoff collision", v["signoff_collisions"] != "none")
good = "A: A parcel of land never argues with its survey, and neither does this document."
v2 = led.check(E.parse_plan(json.dumps(dict(plan_data(), central_metaphor="a land registry", signoff_line="mind the ink"))), good)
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
    out = Path(f"{SCRATCH}/{room}")
    cfg = E.Config(outdir=out, room=room, plan_candidates=2)
    Path(f"{SCRATCH}").mkdir(exist_ok=True)
    Path(f"{SCRATCH}/src.txt").write_text("Spec v1. PALS's Law (coined). 32 slots.")
    res = E.run_episode([f"{SCRATCH}/src.txt"], cfg, E.DryRunLLM(out),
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
ev_out = Path(f"{SCRATCH}/evidence")
ev_cfg = E.Config(outdir=ev_out, room="solo", plan_candidates=1, evidence=True)
Path(f"{SCRATCH}/ev_src.txt").write_text(
    "Spec v1. PALS's Law (coined by source). 32 slots. REQ-TPA-001 needs 70 records.")
res = E.run_episode([f"{SCRATCH}/ev_src.txt"], ev_cfg, E.DryRunLLM(ev_out),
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
Path(f"{SCRATCH}/big.txt").write_text("x" * 3500)
parts = list(E.source_parts([f"{SCRATCH}/big.txt"], 1200))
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
