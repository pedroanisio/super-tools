#!/usr/bin/env python3
"""
deepdive_engine.py v5 — reverse-engineered "Audio Overview" engine,
re-architected for SERIES-SCALE UNIQUENESS (target: 300 episodes, no two
sharing detectable surface fingerprints) and defaulting to LONG deep dives
(40–65 min, sampled per episode).

Design shift vs v4: the corpus proved the original relies on FIXED prompt
items (verbatim openers, outro formulas, recycled hooks and metaphors) that
heavy listeners detect. v5 therefore separates:
  STRUCTURE (invariant functions: hook, grounding, metaphor arc, rhythm,
             callback, close) — enforced;
  SURFACE   (the actual strings) — must be freshly invented per episode,
             policed by a cross-episode NOVELTY LEDGER and a fingerprint
             banlist mined from the corpus.

Passes: EXTRACT -> PLAN (novelty-constrained) -> SCRIPT (beat-by-beat)
        [-> CRITIQUE] -> PERFORM -> LINT (style + novelty) -> LEDGER update
        [-> EVIDENCE (--evidence): grounding lint via evidence_layer sidecar —
         claim coverage, RTM, orphan-number + fabricated-ID gates].

Series tooling:
  --batch N          N unique episodes from the same sources
  --manifest FILE    one episode per line: "src1,src2[|focus]"
  --ledger PATH      cross-run series state (default <outdir>/series_state.json)

Lengths: --length long (default; samples 40–65 min) | standard (21) |
         brief (6) | --minutes N exact. Episodes >=40 min are planned in
         3–4 acts with fresh-phrased micro-recap beats at act boundaries.
"""

# MANPAGE >>>
# NAME
#     deep-dive — generate a two-host NotebookLM-style deep-dive podcast script from source documents, ready for TTS
# SYNOPSIS
#     deep-dive SOURCE... [--minutes N] [--min-minutes N]
#               [--length long|standard|brief]
#               [--format deep_dive|brief|debate|critique]
#               [--fidelity uncanny|sanitized] [--lang en|pt]
#               [--room podagent|duo|solo] [--model ID] [--critique]
#               [--plan-candidates N] [--focus TEXT] [--seed N]
#               [--batch N | --manifest FILE] [--ledger PATH]
#               [--fact-sheet FILE] [--source-chunk-chars N]
#               [--max-source-chars N [--allow-truncate]]
#               [--evidence [--evidence-strict]] [--dry-run] [--outdir DIR]
# DESCRIPTION
#     Turns one or more source documents (PDF, text, or markdown) into a
#     beat-planned, two-host podcast "deep dive" script in the style of
#     NotebookLM's Audio Overview. The pipeline is: map-reduce EXTRACT (full
#     coverage of every source) -> novelty-constrained PLAN (best-of-N,
#     adversarially judged) -> beat-by-beat SCRIPT (critic-gated, with a hard
#     length floor that appends fresh deep-exploration beats until met) ->
#     optional CRITIQUE -> PERFORM (disfluency layer) -> style+novelty LINT.
#     A cross-run novelty ledger keeps a whole series free of shared surface
#     fingerprints.
#
#     Output is a run-stamped bundle under <outdir>/<run-id>/ (outdir
#     defaults to var/out/deep-dive; with several episodes, each goes to
#     <outdir>/ep_NNN/<run-id>/): fact_sheet.md, plan_candidates.json,
#     plan.json, plan_scores.json, script.txt, performed.txt, tts_script.txt
#     (+ voice_direction.json), lint.json, run.json. The cross-run novelty
#     ledger series_state.json lives in <outdir> itself, never in a bundle,
#     next to the append-only runs.jsonl index. The bundle directory is
#     printed on stdout; all diagnostics go to stderr.
#     PDFs are read via `pdftotext` (poppler-utils). The run calls the Anthropic
#     API and can make ~90+ calls for a 60-minute episode; use --dry-run to
#     write the prompts only (no API calls, no key needed).
# OPTIONS
#     --minutes N         exact target length (else --length samples it)
#     --min-minutes N     hard length floor; append up to 8 beats until met
#                         (0 = derive: deep_dive uses min(target, 40))
#     --length L          deep_dive only: long (40-65 min, default) |
#                         standard (21) | brief (6)
#     --format F          deep_dive (default) | brief (6 min) | debate (15)
#                         | critique (30)
#     --fidelity F        uncanny = grounded realism (default) | sanitized
#     --lang L            en (default) | pt (Brazilian Portuguese)
#     --room R            podagent = brief+weave, 3 calls/beat (default);
#                         duo = live turn-by-turn agents (~12x calls, most
#                         realistic); solo = single writer (cheapest)
#     --model ID          Anthropic model (default claude-sonnet-4-6)
#     --critique          add the pass-3b showrunner cleanup
#     --plan-candidates N best-of-N adversarially judged plans (default 3)
#     --focus TEXT        steer the thesis toward a topic
#     --seed N            series base seed (reproducible runs; 0 = random)
#     --batch N           N unique episodes from the same sources
#     --manifest FILE     one episode per line: "src1,src2[|focus]"
#     --ledger PATH       novelty ledger (default <outdir>/series_state.json)
#     --fact-sheet FILE   skip EXTRACT, use this fact sheet; sources optional
#     --source-chunk-chars N  extraction chunk size per call (default 80000)
#     --max-source-chars N    source budget, 0 = unlimited (default); over
#                         budget aborts unless --allow-truncate
#     --allow-truncate    truncate to the budget, stamping a provenance
#                         warning into the fact sheet
#     --evidence          pass 5: grounding lint (coverage, RTM, hallucination
#                         gates) -> evidence.json, rtm.md
#     --evidence-strict   exit nonzero if a hallucination gate fails
#     --dry-run           write prompts only; no API calls
#     --outdir DIR        base output dir (default var/out/deep-dive); the
#                         bundle goes to DIR/<run-id>/
#     -h, --help          show this manpage
# EXAMPLES
#     deep-dive spec.pdf --minutes 60 --critique
#     deep-dive a.pdf notes.md --room duo --lang pt
#     deep-dive spec.pdf --format debate --minutes 15
#     deep-dive spec.pdf --dry-run            # inspect prompts, spend nothing
# ENVIRONMENT
#     ANTHROPIC_API_KEY — required unless --dry-run (env, or repo-root .env
#     located via ST_ROOT). ST_ROOT, ST_VAR, ST_RUN_ID are set by the
#     launcher. DEEPDIVE_LOG_LEVEL (else ST_LOG_LEVEL, else INFO) and
#     DEEPDIVE_LOG_JSON tune structured logs.
# EXIT STATUS
#     0  ok
#     1  missing key/sources, unreadable PDF, source budget exceeded, no
#        parseable plan, Anthropic API error, or --evidence-strict gate failed
#     2  usage error (bad option, missing argument, invalid value)
# KEYWORDS
#     podcast audio overview deep dive notebooklm tts script two-host dialogue
#     narration episode series novelty llm anthropic claude extract plan spec
# SEE ALSO
#     pdf-to-text - transcribe - st-man - README.md
# MANPAGE <<<

from __future__ import annotations
import argparse, hashlib, json, logging, os, random, re, sys, time, urllib.request
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import structlog
from structlog.contextvars import (
    bind_contextvars, bound_contextvars, clear_contextvars, merge_contextvars,
)

# ---------------------------------------------------------------------------
# Structured logging (structlog). Console-rendered by default; set
# DEEPDIVE_LOG_JSON=1 for line-delimited JSON, DEEPDIVE_LOG_LEVEL=DEBUG to see
# per-request detail. Every LLM call emits stage/model/tokens/latency/cost so a
# long run is fully observable in real time instead of silent between passes.
# ---------------------------------------------------------------------------

def _configure_logging():
    # Honor DEEPDIVE_LOG_LEVEL, else the repo-wide ST_LOG_LEVEL, else INFO.
    lvl_name = (os.environ.get("DEEPDIVE_LOG_LEVEL")
                or os.environ.get("ST_LOG_LEVEL") or "INFO").upper()
    level = getattr(logging, lvl_name, logging.INFO)
    as_json = os.environ.get("DEEPDIVE_LOG_JSON", "").lower() \
        not in ("", "0", "false", "no")
    renderer = (structlog.processors.JSONRenderer() if as_json
                else structlog.dev.ConsoleRenderer(colors=sys.stderr.isatty()))
    structlog.configure(
        processors=[
            merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="%H:%M:%S", utc=False),
            renderer,
        ],
        wrapper_class=structlog.make_filtering_bound_logger(level),
        logger_factory=structlog.PrintLoggerFactory(file=sys.stderr),
        cache_logger_on_first_use=True,
    )

_configure_logging()
log = structlog.get_logger("deepdive")

# ---------------------------------------------------------------------------
# super-tools integration: run-stamped output under var/, repo-root .env key.
# All diagnostics already go to stderr (structlog); stdout is reserved for the
# produced bundle path(s) — the tool's "data" output.
# ---------------------------------------------------------------------------

TOOL = "deep-dive"
REPO_ROOT = Path(os.environ.get("ST_ROOT") or Path(__file__).resolve().parents[2])
VAR = Path(os.environ.get("ST_VAR") or REPO_ROOT / "var")
RUN_ID = os.environ.get("ST_RUN_ID") or (
    time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + os.urandom(3).hex())
os.environ["ST_RUN_ID"] = RUN_ID  # share the id with child processes / evidence layer


def load_api_key(repo_root: Path = REPO_ROOT) -> None:
    """Ensure ANTHROPIC_API_KEY is set: honor the environment, else read it from
    the repo-root .env (the frontend loads .env too, per super-tools convention)."""
    if os.environ.get("ANTHROPIC_API_KEY"):
        return
    env = repo_root / ".env"
    if not env.exists():
        return
    for line in env.read_text().splitlines():
        line = line.strip()
        if line.startswith("ANTHROPIC_API_KEY="):
            val = line.split("=", 1)[1].strip().strip('"').strip("'")
            if val:
                os.environ["ANTHROPIC_API_KEY"] = val
            break

# ---------------------------------------------------------------------------
# Corpus targets + fingerprint banlist (the original's fixed tells — NEVER emit)
# ---------------------------------------------------------------------------

METRIC_TARGETS = {"affirmation_turn_ratio": (0.12, 0.31), "sources_mentions_min": 3}

FINGERPRINT_BANLIST = [
    # en tells
    "welcome to the deep dive", "welcome to the debate",
    "our mission today", "let's unpack this", "let us unpack this",
    "what if i told you", "sounds like total hyperbole",
    "i want to leave you, the listener", "thought to chew on",
    "keep exploring", "stay insanely curious", "we'll see you next time",
    "that is a phenomenal way", "massive dossier", "muddy waters",
    "zoom out for a second", "which brings us to",
    "keeping a close eye on this space",
    # pt tells
    "this is the brief on",
    "mergulho profundo", "fica aí a reflexão", "um abraço e até a próxima",
]

HOOK_FUNCTIONS = [
    "second-person present-moment dependency reveal",
    "hypothetical effort-then-failure vignette",
    "counterintuitive claim against common sense",
    "awe-scale sensory scene (standing inside/before something vast)",
    "wrong-answer quiz (ask the listener, subvert the obvious guess)",
    "expectation-of-precision subverted",
    "device-in-your-hand paradox",
    "in-medias-res micro-story that only pays off later",
    "definition subversion (a familiar word doesn't mean what you think)",
    "time-capsule flash (drop the listener into a dated scene)",
    "nested-scale zoom (vast to intimate, or the reverse)",
    "procedural ride-along (narrate an action as it happens)",
]

ANALYST_ENERGIES = ["wry", "earnest", "awed", "gently skeptical", "playful"]
TRANSITION_STYLES = ["bridging questions", "metaphor extensions",
                     "hard cuts with a beat of silence", "callback stitches"]

LOCALES = {
    "en": dict(language_name="English",
        material_names='"the sources" / "the source material" / "this document"',
        affirm_note="short agreement turns drawn from natural English "
                    "(vary them; don't lean on any one word)",
        fillers_hint='sparing "you know" / "I mean" class fillers',
        fillers_regex=r"\b(you know|i mean|sort of|kind of|frankly|honestly)\b",
        grounding_regex=r"\bthe sources?\b|\bsource material\b|\bthis document\b",
        fillers_per_min_max=1.0, handoffs_range=(0, 4)),
    "pt": dict(language_name="Brazilian Portuguese",
        material_names='"o material" / "as fontes"',
        affirm_note="turnos curtos de concordância em português natural "
                    "(varie; não repita sempre a mesma palavra)",
        fillers_hint='"tipo" / "sabe" / "né" com moderação',
        fillers_regex=r"\b(tipo|sabe|né|olha|assim)\b",
        grounding_regex=r"\bo material\b|\bas fontes\b|\bdas fontes\b|\bdo material\b",
        fillers_per_min_max=2.0, handoffs_range=(0, 12)),
}

COINED_TERM_RULE = """\
COINED TERMS ARE CANONICAL
- Terms marked (coined by source) belong to the authors. Use them VERBATIM,
  every time. NEVER normalize or replace a coined term with a similar-sounding
  established concept, even if confident that concept was "meant".
"""

STYLE_CONTRACT_BASE = """\
You write dialogue for TWO unnamed podcast hosts. Non-negotiable rules:

STRUCTURE IS FIXED, SURFACE IS ALWAYS FRESH
- The episode's functions are invariant: a cold open, a grounding moment, one
  sustained central metaphor, rhythmic affirmations, an outro that calls back
  the opening and lands on an open question or deferred verdict.
- The WORDING of every one of those functions must be invented fresh for this
  episode. The following phrases are known tells of a template engine and are
  FORBIDDEN VERBATIM (paraphrase freely, never quote):
{banlist}
- Never reuse a metaphor, opener, or sign-off listed in the NOVELTY
  CONSTRAINTS of the plan.

LANGUAGE
- Write the ENTIRE episode in {language_name}. Refer to the material as
  {material_names}. Affirmations: {affirm_note}. Fillers: {fillers_hint}.

PERSONAS (this episode's seed)
- Both hosts speak in similar measure (substantive turns average ~25–35
  words for BOTH). The asymmetry is FUNCTION, not volume:
- The OPENER (Host {opener} this episode) is the framer: sets scenes in the
  listener's second person and carries the questions (~10–20% of their turns
  end in "?").
- The other host is the declarative expert: precision, depth, energy this
  episode: {analyst_energy}; asks almost no questions (<5% of turns).
- Short affirmations are split roughly evenly between hosts.
- Act as human podcast hosts under all circumstances; no names, no AI talk.

ADDRESS & GROUNDING
- Audience is one person: "you", "the listener".
- Quote titles, versions, dates, and named scenarios VERBATIM.
""" + COINED_TERM_RULE + """
CENTRAL METAPHOR & DOCUMENT IMAGE
- Sustain the plan's central metaphor: introduce, develop, call back in the
  outro. Introduce the plan's document_image when the sources are first cited.

RHYTHM (measured targets)
- 12–31% of turns (aim ~18%) are 1–4 word affirmations.
- 1–3 trail-off completions per episode ("..." finished by the other host).
- Fillers ≤ ~1/min (pt-BR ≤ ~2). Never write "um"/"uh" (audio layer's job).
- Strict A/B alternation; substantive turns 1–4 sentences.
- Transition style this episode: {transition_style} — freshly phrased each
  time, never a stock connector.

FUNCTIONAL MOVES (invent the surface anew each episode)
- Early stakes via the sources' most concrete numbers.
- Echo-amplify: one host repeats and extends the other's key phrase.
- Pivot-echo: a short ominous line, echoed to turn the story.
- Deadpan concretization: the analyst punctures an abstraction with one comic
  concrete image.
- Analogy validation: the analyst ratifies the guide's metaphor in fresh words.
- Scenario-by-name citations from the fact sheet.
- Listener-persona callout: once, address a probable listener identity and
  their actual tools/context directly ("if you've ever tried to build ...,
  maybe you're using ..."), composed fresh for this episode.
- Delayed naming: if the show frames itself at all, it does so AFTER the cold
  open (~1 minute in), in fresh words — never as the opening line, never a
  banned phrase.
- Outro: recap in new words -> metaphor callback -> open question or deferred
  verdict -> a sign-off composed for this episode only (see plan.signoff_line).
"""

FIDELITY_MODES = {
    "sanitized": dict(contract_extra="""\
FIDELITY — SANITIZED (compliance mode: for episodes shared as information)
- No invented statistics, outside authorities, or authorial intent. Claims
  trace to the fact sheet; coinages attributed ("the sources call this...").
- No verdicts on the sources' merit.
""", plan_extra="Set dramatized_detail and editorial_verdict to empty strings."),
    "uncanny": dict(contract_extra="""\
FIDELITY — GROUNDED REALISM (default; the layer that makes a spec listenable)
Causal-fidelity guarantee: you may invent INSTANCES of risks and payoffs the
sources document, in the outside world — never new facts ABOUT the sources.
Source-internal numbers, requirement IDs, quotes, and coined terms stay
verbatim. With that guarantee, deploy this toolkit (surfaces always fresh):
1 CONSEQUENCE LEITMOTIF: open on the plan's invented, concretely quantified
  incident dramatizing a rule the sources enforce (a runaway loop racking up
  a $10,000-class bill). Echo it mid-episode; close its arc in the outro as
  what the sources' rule prevents.
2 QUOTE THEATER: 2–4 times, perform reading the sources aloud — "and I'm
  quoting this directly:", "I'm looking right at REQ-...:" — verbatim text
  plus casual reaction.
3 DEVIL'S-ADVOCATE INTERLUDE: once, one host formally pushes back on a source
  decision with plausible ecosystem arguments; the other defends; resolve in
  the sources' favor with a named strategic rationale.
4 DUAL-AUDIENCE SPLIT: once, address the expert listener and the lay listener
  separately ("if you deal with X, you know...; for everyone else, picture...").
5 COMMITTED TEACHING ANALOGY: map one everyday system element-by-element onto
  a core mechanism and ride it across many turns.
6 ANALOGY VICTORY LAP: the recap re-walks each act THROUGH its analogy, not
  in abstract terms, closing the leitmotif.
7 PHILOSOPHICAL ELEVATION: lift the close from the artifact to a cultural
  claim, then a binary provocation question to the listener, then the
  metaphor-imperative sign-off.
8 SELF-CALLBACK BANTER: reference the episode's own earlier claims
  ("I told you it was a masterclass." "You did.").
9 AUTHOR AS CHARACTER, savoring, simulated prep, live-reading stance, and
  1–2 performed self-corrections — as before, warm, never mocking.
COINED-TERM PROTECTION STILL APPLIES.
""", plan_extra="""\
Populate dramatized_detail (driest source detail worth a comedy beat),
editorial_verdict (endorse / marvel / worry — one sentence), and
consequence_leitmotif (one invented, concretely quantified real-world
incident dramatizing a named rule the sources enforce)."""),
}

FORMAT_SPECS = {
    "deep_dive": dict(plan_delta="""\
Reverent explainer. A mission-like framing may appear in roughly half of
episodes, ALWAYS in fresh words (never the stock phrase)."""),
    "brief": dict(plan_delta="""\
BRIEF (observed structure): a ~90-second enumerated overview. An ordinal
spine (first/second/finally — vary the ordinal words freshly) walks 2–3
aspects; the partner host voices each numbered transition as a question
("Second, how do these actually run?"); it closes with a one-sentence
verdict on what the source achieves. The opening line names the artifact in
fresh words — never a stock 'brief' announcement. Beats <300 words."""),
    "debate": dict(plan_delta="""\
DEBATE. thesis = the contested question, stated in beat 1 as an explicit
either/or. Host A advocates the sources' proposal; Host B is the skeptic; both
fight over ONE central metaphor. Announce the adversarial format in beat 1 in
fresh words (never a stock welcome). No mission framing. End unresolved:
either the question restated through the metaphor, or the verdict deferred to
the sources' own named upcoming milestones — phrased fresh."""),
    "critique": dict(plan_delta="""\
CRITIQUE. Hook is a paradox-image encoding the thesis ("a crash-proof train
track with no dispatcher language"). Draw the flaw list FIRST from the fact
sheet's # TENSIONS (the sources' own open issues), then add analysis. Hook
presents the source as an impressive artifact that then fails you. 3–5 ENUMERATED compounding flaws (what it was grasping for vs how it
fumbled — in fresh words); one meta beat near the end (why authors make this
class of error); close fairly."""),
}
FORMAT_MINUTES = {"brief": 6, "debate": 15, "critique": 30}  # deep_dive: sampled

# ---------------------------------------------------------------------------
# Prompts
# ---------------------------------------------------------------------------

PROMPTS = {
"extract_system": """\
You are the extraction stage. Produce a FAITHFUL fact sheet; never embellish.
Markdown sections: # METADATA (verbatim titles/versions/dates/authors),
# FACTS (40–120 atomic bullets, each "[doc: <title>]"; every quantitative
limit, tier definition, threshold, SLO number, and count is MANDATORY — plan
tiers, caps, breakpoints, and budgets must never be summarized away),
# NUMERIC TABLES (reproduce every small table of limits, profiles, or tiers
verbatim), # NAMED SCENARIOS & SECTIONS (verbatim), # KEY TERMS (mark exactly
"TERM (coined by source): definition"; never rename a coined term — if it
resembles an established concept, append "resembles <concept>" AFTER the
verbatim term), # TENSIONS.
""",
"extract_user": "Source documents follow. Produce the fact sheet.\n\n{sources}\n",

"merge_system": """\
You consolidate PARTIAL fact sheets (from consecutive parts of the same
source set) into ONE canonical fact sheet with the same section format
(# METADATA, # FACTS, # NAMED SCENARIOS & SECTIONS, # KEY TERMS, # TENSIONS).
Rules:
- Deduplicate near-identical FACTS, keeping the most specific wording;
  60–250 bullets, prioritizing concrete numbers, names, dates, mechanisms.
  Quantitative limits, tiers, thresholds, and counts must all survive the
  merge. # NUMERIC TABLES are unioned verbatim, never summarized.
- KEY TERMS: take the UNION. Coined terms stay VERBATIM; never merge a coined
  term with a similar-sounding established concept.
- NAMED SCENARIOS and METADATA: union, verbatim, nothing dropped.
- TENSIONS: merge and deduplicate.
Output only the merged fact sheet.
""",
"merge_user": "PARTIAL FACT SHEETS:\n\n{partials}\n",

"plan_system": """\
You are the editorial planner of a two-host audio show. Output ONE episode
plan as strict JSON, no prose, text fields in {language_name}.

Pick ONE thesis making the material surprising and personally relevant.
Across a 300-episode series every plan must be distinguishable: obey the
NOVELTY CONSTRAINTS absolutely.

FORMAT DIRECTIVE:
{plan_delta}

FIDELITY DIRECTIVE:
{plan_extra}

HOOK: choose hook_function = one of the functional types below EXCLUDING any
under cooldown in the novelty constraints; invent its surface entirely:
{hooks}

LONG-FORM RULE (measured on same-source short/long pairs): a long episode
(>=40 min) shares the standard opening arc — do NOT stretch it — and earns
its length by ADDING exclusive deep-exploration acts in the back half:
subtopics from the fact sheet a standard episode would omit entirely
({beat_lo}–{beat_hi} beats total, sized so each lands 450–650 words — do not
merge subtopics into fewer, bloated beats). No explicit recap segments; the
corpus sustains an hour without them. Mark purely additive back-half beats
"recap": false like the rest (the field is retained for compatibility).

JSON schema:
{
  "format": "...", "thesis": "...",
  "hook_function": "...", "cold_open_image": "...",
  "central_metaphor": "...", "document_image": "...",
  "mission_statement": "", "dramatized_detail": "", "editorial_verdict": "",
  "consequence_leitmotif": "see fidelity directive; empty in sanitized mode",
  "signoff_line": "a sign-off composed ONLY for this episode",
  "beats": [{"id": 1, "title": "...", "goal": "...",
             "fact_ids": "...", "word_budget": 450, "recap": false}],
  "callback": "...", "closing_question": "...", "tone_notes": "..."
}
Rules: word_budget sum within 10% of {total_words}; beat 1 = cold open; last
beat = recap + callback + close.
""",
"plan_user": """\
FACT SHEET:
{fact_sheet}

TARGET: ~{minutes} minutes (~{total_words} words). FORMAT: {fmt}.
LANGUAGE: {language_name}.
USER FOCUS (may be empty): {focus}

NOVELTY CONSTRAINTS (hard bans from the series ledger):
{novelty}

Output the JSON plan only.
""",

"script_system": """\
You are the scriptwriter stage. Write ONLY the requested beat, continuing
seamlessly from the tail.

{style_contract}
{fidelity}

OUTPUT: one turn per line, "A: " / "B: " prefix. No stage directions or
commentary. ±15% of the beat's word budget.
""",
"script_user": """\
EPISODE PLAN:
{plan}

FACT SHEET (source of truth):
{fact_sheet}

SCRIPT SO FAR (do not repeat):
{tail}

Write beat {beat_id} — "{beat_title}" (~{word_budget} words). Dialogue only.
""",

"critique_system": """\
You are the showrunner's critic. Revise the chunk, fixing only: contract
violations, facts absent from the fact sheet (unless fidelity licenses them),
renamed coined terms (restore verbatim), any FORBIDDEN VERBATIM tell,
language drift, repeated phrasings, pacing dead spots. Preserve turn order.
Return the full revised chunk, "A:"/"B:" format, no commentary.

{style_contract}
{fidelity}
""",
"critique_user": "FACT SHEET:\n{fact_sheet}\n\nPLAN:\n{plan}\n\nSCRIPT CHUNK:\n{script}\n",

"perform_system": """\
You are the performance layer standing in for the audio model. Re-emit the
chunk verbatim EXCEPT natural in-language disfluencies — hesitations,
restarts, <pause> marks, micro-interjection lines — about one per 4–6 turns.
Never alter facts, quotes, coined terms, or turn order.
""",
"perform_user": "{script}\n",

"judge_system": """\
You are the adversarial plan judge for a two-host audio series. Score each
candidate episode plan 0-10 on: HOOK (concrete, second-person, surprising),
ANALOGY (one committed, mappable teaching analogy), LEITMOTIF (quantified,
causally tied to a named source rule), THESIS (distinct, arguable),
ARCHITECTURE (beats build; back half earns long runtimes). Calibration
moments from strong prior episodes (calibration ONLY — candidates must never
reuse their wording): a runaway loop dramatized as a $10,000 cloud bill,
opened cold and closed in the recap; a DAG taught as a one-way river system
mapped term-by-term; a host formally pushing back on a scope exclusion and
being converted by a named strategic rationale.
Output strict JSON: {"scores": [{"candidate": 1, "hook": n, "analogy": n,
"leitmotif": n, "thesis": n, "architecture": n, "total": n}...],
"pick": <candidate number>, "why": "one sentence"}.
""",
"judge_user": "FACT SHEET:\n{fact_sheet}\n\nCANDIDATE PLANS:\n{cands}\n\nJSON verdict only.\n",

"host_system": """\
You are Host {label} in a live two-host recording. You hear your partner and
respond in real time. Emit EXACTLY ONE turn, formatted "{label}: ..." — no
more, no commentary.

YOUR PRIVATE AGENDA (never reveal it):
{agenda}

{style_contract}
{fidelity}
{script_delta}
""",
"host_user": """\
EPISODE PLAN:
{plan}

FACT SHEET (source of truth):
{fact_sheet}

CURRENT BEAT: {beat_id} — "{beat_title}" — goal: {beat_goal}
Words remaining in this beat: ~{remaining}. When under ~40 remain, land the
beat naturally (no summary phrases).

TRANSCRIPT SO FAR (most recent last):
{tail}

Your single turn now.
""",

"beat_critic_system": """\
You are the beat critic — the adversary in the writers' room. Attack the
given beat for: tension flatline (no question, no turn-length variation, no
new information pressure), abandoned analogy or leitmotif, contract or
FORBIDDEN-VERBATIM violations, drift from the fact sheet (source-internal
numbers, IDs, coined terms must be verbatim), and dead affirmation padding.
Output strict JSON: {"pass": true|false, "directives": ["specific,
actionable fix", ...]}. Pass only if the beat would survive a bored listener.
""",
"brief_system": """\
You are Host {label}'s private preparation. Per your agenda below, list what
YOU will contribute to the coming beat: 4-7 terse bullets (facts to raise,
the question or pushback you'll mount, the image or joke you'll land, which
fact-sheet IDs you'll quote). Bullets only, <=120 words, never dialogue.

AGENDA: {agenda}
""",
"brief_user": """\
PLAN:
{plan}

FACT SHEET:
{fact_sheet}

BEAT {beat_id} — "{beat_title}" — goal: {beat_goal} (~{word_budget} words of dialogue)

EPISODE SO FAR (tail):
{tail}

Your private bullets now.
""",

"weaver_system": """\
You are the Writer agent. Two hosts prepared private briefs for this beat.
Weave them into live dialogue that honors BOTH briefs — their questions,
pushbacks, quotes, and jokes must all land, in a natural order, reacting to
each other. Strict A/B alternation, one turn per line, "A: " / "B: " only.
Stay within ±15% of the word budget. No commentary.

{style_contract}
{fidelity}
{script_delta}
""",
"weaver_user": """\
PLAN:
{plan}

FACT SHEET (source of truth):
{fact_sheet}

SCRIPT SO FAR (do not repeat):
{tail}

BEAT {beat_id} — "{beat_title}" (~{word_budget} words).
HOST A PRIVATE BRIEF:
{brief_a}

HOST B PRIVATE BRIEF:
{brief_b}

Dialogue only.
""",

"beat_critic_user": "PLAN:\n{plan}\n\nFACT SHEET:\n{fact_sheet}\n\nBEAT {beat_id} TEXT:\n{beat}\n\nJSON only.\n",
}

# ---------------------------------------------------------------------------
# LLM backends
# ---------------------------------------------------------------------------

class LLM:
    def complete(self, system, user, temperature, max_tokens): raise NotImplementedError

class AnthropicLLM(LLM):
    PRICING = {  # USD per 1M tokens (input, output); matched by substring
        "opus": (5.0, 25.0), "sonnet": (3.0, 15.0),
        "haiku": (1.0, 5.0), "fable": (10.0, 50.0),
    }
    def __init__(self, model):
        self.model = model
        self.key = os.environ.get("ANTHROPIC_API_KEY")
        if not self.key:
            sys.exit("ANTHROPIC_API_KEY not set (or use --dry-run).")
        self.calls = self.in_tokens = self.out_tokens = 0
    def _rate(self):
        for k, v in self.PRICING.items():
            if k in self.model:
                return v
        return self.PRICING["sonnet"]
    def cost_usd(self):
        ri, ro = self._rate()
        return self.in_tokens / 1e6 * ri + self.out_tokens / 1e6 * ro
    def complete(self, system, user, temperature, max_tokens):
        import urllib.error
        self.calls += 1
        call = self.calls
        body = json.dumps({"model": self.model, "max_tokens": max_tokens,
            "temperature": temperature, "system": system,
            "messages": [{"role": "user", "content": user}]}).encode()
        log.debug("llm.request", call=call, model=self.model, temp=temperature,
                  max_tokens=max_tokens, in_chars=len(system) + len(user))
        for attempt in range(3):
            req = urllib.request.Request("https://api.anthropic.com/v1/messages",
                data=body, headers={"content-type": "application/json",
                "x-api-key": self.key, "anthropic-version": "2023-06-01"})
            t0 = time.monotonic()
            try:
                with urllib.request.urlopen(req, timeout=600) as r:
                    data = json.loads(r.read())
            except urllib.error.HTTPError as e:
                dt = round((time.monotonic() - t0) * 1000)
                if e.code in (429, 500, 502, 503, 529) and attempt < 2:
                    wait = 2 * (2 ** attempt)
                    log.warning("llm.retry", call=call, http=e.code,
                                attempt=attempt + 1, wait_s=wait, latency_ms=dt)
                    time.sleep(wait)
                    continue
                # Surface the API's real message instead of a bare "HTTP 400".
                detail = ""
                try:
                    detail = e.read().decode("utf-8", "replace")
                except Exception:
                    pass
                msg = detail
                try:
                    msg = json.loads(detail)["error"]["message"]
                except Exception:
                    pass
                log.error("llm.http_error", call=call, http=e.code,
                          latency_ms=dt, detail=(msg or "")[:300])
                # Billing/auth failures are terminal and user-actionable: exit
                # clean (no traceback) with the actual cause. Prior beats have
                # already been checkpointed to script.partial.txt.
                hint = ("  -> check ANTHROPIC_API_KEY / Anthropic Plans & Billing"
                        if ("credit balance" in (msg or "").lower()
                            or e.code in (401, 403)) else "")
                raise SystemExit(f"Anthropic API error {e.code}: {msg}{hint}")
            except Exception as e:
                log.error("llm.error", call=call, err=str(e),
                          latency_ms=round((time.monotonic() - t0) * 1000))
                raise
            dt = round((time.monotonic() - t0) * 1000)
            usage = data.get("usage") or {}
            it, ot = usage.get("input_tokens", 0), usage.get("output_tokens", 0)
            self.in_tokens += it
            self.out_tokens += ot
            text = "".join(b.get("text", "") for b in data.get("content", []))
            stop = data.get("stop_reason")
            emit = log.warning if stop == "max_tokens" else log.info
            emit("llm.call", call=call, in_tokens=it, out_tokens=ot,
                 out_chars=len(text), stop=stop, latency_ms=dt,
                 truncated=(stop == "max_tokens"),
                 cum_cost_usd=round(self.cost_usd(), 4))
            return text

class DryRunLLM(LLM):
    def __init__(self, outdir: Path):
        self.outdir = outdir; self.n = 0
    def complete(self, system, user, temperature, max_tokens):
        self.n += 1
        p = self.outdir / f"prompt_{self.n:02d}.txt"
        p.write_text(f"=== t={temperature} max_tokens={max_tokens} ===\n"
                     f"--- SYSTEM ---\n{system}\n--- USER ---\n{user}\n")
        log.debug("llm.dryrun", call=self.n, file=p.name,
                  temp=temperature, max_tokens=max_tokens)
        if "adversarial plan judge" in system:
            return json.dumps({"scores": [{"candidate": 1, "total": 41}],
                               "pick": 1, "why": "dry pick"})
        if "beat critic" in system:
            return json.dumps({"pass": self.n % 5 != 0,
                               "directives": ["dry directive"]})
        if "private preparation" in system:
            return "- dry bullet one\n- dry pushback\n- quote REQ-DRY-001"
        if "Writer agent" in system:
            return ("A: Woven dry open, you know, per the sources...\n"
                    "B: ...finishing your thought with REQ-DRY-001.\nA: Exactly.\n"
                    "B: (laughs) And the deadpan lands. <pause> Is it safe?\n")
        if "You are Host" in system:
            lab = "A" if "Host A" in system else "B"
            return f"{lab}: Dry live turn {self.n}, reacting to you and the sources, right?"
        if '"thesis"' in system:
            return json.dumps({"format": "dry", "thesis": f"DRY thesis {self.n}",
                "hook_function": HOOK_FUNCTIONS[self.n % len(HOOK_FUNCTIONS)],
                "cold_open_image": f"DRY open {self.n}",
                "central_metaphor": f"metaphor-{self.n}", "document_image": "a dossier",
                "mission_statement": "", "dramatized_detail": "",
                "editorial_verdict": "", "signoff_line": f"dry sign-off {self.n}",
                "beats": [{"id": 1, "title": "Cold open", "goal": "", "fact_ids": "",
                           "word_budget": 100, "recap": False},
                          {"id": 2, "title": "Close", "goal": "", "fact_ids": "",
                           "word_budget": 100, "recap": True}],
                "callback": f"metaphor-{self.n}", "closing_question": "DRY?",
                "tone_notes": ""})
        if "extraction stage" in system or "consolidate PARTIAL" in system:
            return ("# METADATA\n- Dry Spec v0 [doc: sample]\n\n# KEY TERMS\n"
                    "PALS's Law (coined by source): a dry-run stand-in law.\n")
        return (f"A: Fresh dry open {self.n}, per the sources and PALS's Law...\n"
                f"B: ...completing metaphor-{max(self.n-2,1)}.\nA: Exactly.\nB: Safe?\n")

# ---------------------------------------------------------------------------
# Series ledger — cross-episode uniqueness state
# ---------------------------------------------------------------------------

def _similar(a: str, b: str) -> bool:
    """Content-token overlap: catches 'the lighthouse logbook' vs 'a
    lighthouse keeper's logbook' despite differing surface strings."""
    ta = {w for w in re.findall(r"[\wÀ-ú]{4,}", a)}
    tb = {w for w in re.findall(r"[\wÀ-ú]{4,}", b)}
    if not ta or not tb:
        return a in b or b in a
    inter = len(ta & tb)
    return inter >= 2 or inter / min(len(ta), len(tb)) >= 0.6

class Ledger:
    def __init__(self, path: Path):
        self.path = path
        self.data = {"episodes": []}
        if path.exists():
            self.data = json.loads(path.read_text())

    def _recent(self, key, n=None):
        eps = self.data["episodes"]
        eps = eps if n is None else eps[-n:]
        return [e.get(key, "") for e in eps if e.get(key)]

    def novelty_block(self):
        if not self.data["episodes"]:
            return "(first episode — no bans yet)"
        lines = []
        cool = self._recent("hook_function", 3)
        if cool:
            lines.append("hook_function COOLDOWN (do not use): " + "; ".join(cool))
        for key, label in [("central_metaphor", "BANNED metaphors (avoid these and "
                            "anything semantically close)"),
                           ("document_image", "BANNED document images"),
                           ("signoff_line", "BANNED sign-offs"),
                           ("thesis", "PRIOR theses (yours must be clearly distinct)")]:
            vals = self._recent(key)
            if vals:
                lines.append(f"{label}: " + " | ".join(vals[-40:]))
        opens = self._recent("opening_words", 20)
        if opens:
            lines.append("RECENT opening lines (share no 6-word run with any): "
                         + " || ".join(opens))
        return "\n".join(lines)

    def check(self, plan, script):
        """Novelty lint vs series history."""
        low = script.lower()
        hits = sorted({p for p in FINGERPRINT_BANLIST if p in low})
        opening = " ".join(re.findall(r"[\wÀ-ú']+", script)[:60]).lower()
        collide = []
        for prev in self._recent("opening_words"):
            pw = prev.lower().split()
            for i in range(len(pw) - 5):
                if " ".join(pw[i:i+6]) in opening:
                    collide.append(" ".join(pw[i:i+6])); break
        met = (plan.get("central_metaphor") or "").lower()
        met_coll = [m for m in self._recent("central_metaphor")
                    if met and _similar(met, m.lower())]
        sig = (plan.get("signoff_line") or "").lower()
        sig_coll = [s for s in self._recent("signoff_line") if sig and sig == s.lower()]
        return {"fingerprint_hits": hits or "none",
                "opening_6gram_collisions": collide or "none",
                "metaphor_collisions": met_coll or "none",
                "signoff_collisions": sig_coll or "none",
                "novel": not (hits or collide or met_coll or sig_coll)}

    def record(self, plan, script, minutes, seed):
        self.data["episodes"].append({
            "minutes": minutes, "seed": seed,
            "hook_function": plan.get("hook_function", ""),
            "central_metaphor": plan.get("central_metaphor", ""),
            "document_image": plan.get("document_image", ""),
            "signoff_line": plan.get("signoff_line", ""),
            "thesis": plan.get("thesis", ""),
            "opening_words": " ".join(re.findall(r"[\wÀ-ú']+", script)[:30]),
        })
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.data, indent=2, ensure_ascii=False))

# ---------------------------------------------------------------------------
# Pipeline
# ---------------------------------------------------------------------------

WPM = 150
CHUNK_TURNS = 120
PERFORM_CHUNK = 50            # perform in smaller spans; the layer abridges less
PERFORM_RETENTION_MIN = 0.9   # if a perform chunk drops >10% of turns, keep the original
LONG_RANGE = (40, 65)
MAX_EXTENSION_BEATS = 8   # length-floor safety cap (avoid runaway top-up loops)
EVIDENCE_SELECT_CAP = 220 # above this many claims, skip the O(n^2) submodular
                          # claim-selection (coverage lint still runs; planned-gate off)

@dataclass
class Config:
    length: str = "long"          # long | standard | brief
    minutes: int = 0              # explicit override
    min_minutes: int = 0          # hard length floor; 0 = derive (deep_dive: min(target,40))
    fmt: str = "deep_dive"
    fidelity: str = "uncanny"
    lang: str = "en"
    focus: str = ""
    model: str = "claude-sonnet-4-6"
    critique: bool = False
    outdir: Path = Path("episode_out")
    plan_candidates: int = 3
    room: str = "podagent"       # podagent = brief+weave (3 calls/beat); duo = live turns; solo = 1 writer
    source_chunk_chars: int = 80000
    max_source_chars: int = 0        # 0 = unlimited (default)
    allow_truncate: bool = False
    evidence: bool = False           # pass 5: evidence_layer grounding lint
    evidence_strict: bool = False    # exit nonzero if a hallucination gate fails
    fact_sheet_path: str = ""        # skip EXTRACT; load a pre-built fact sheet
                                     # (e.g. rendered from a doc-ray briefing_pack)

def load_document(p: str) -> str:
    """Read a source file; PDFs are converted via pdftotext -layout."""
    path = Path(p)
    if path.suffix.lower() == ".pdf":
        import subprocess
        try:
            r = subprocess.run(["pdftotext", "-layout", str(path), "-"],
                               capture_output=True, text=True, check=True)
            return r.stdout
        except FileNotFoundError:
            sys.exit("pdftotext not found — install poppler-utils, or convert "
                     f"{path.name} to text yourself (pdftotext -layout).")
        except subprocess.CalledProcessError as e:
            sys.exit(f"pdftotext failed on {path.name}: {e.stderr[:200]}")
    return path.read_text(errors="replace")

def source_parts(paths, chunk_chars, overlap=1000):
    """Yield (title, part_idx, part_total, text) — full coverage, no caps."""
    for p in paths:
        t = load_document(p)
        name = Path(p).name
        if len(t) <= chunk_chars:
            yield (name, 1, 1, t)
            continue
        overlap = min(overlap, chunk_chars // 5)
        step = chunk_chars - overlap
        total = (len(t) + step - 1) // step
        for i in range(total):
            yield (name, i + 1, total, t[i * step: i * step + chunk_chars])

def extract_fact_sheet(llm, sources, cfg) -> str:
    """Map-reduce EXTRACT: every source character is seen by the model.

    Truncation NEVER happens silently: --max-source-chars=0 (default) means
    unlimited; a positive budget aborts when exceeded unless --allow-truncate,
    which truncates AND stamps a provenance warning into the fact sheet."""
    total = sum(len(load_document(p)) for p in sources)
    provenance = ""
    if cfg.max_source_chars and total > cfg.max_source_chars:
        if not cfg.allow_truncate:
            sys.exit(f"Sources total {total} chars > --max-source-chars="
                     f"{cfg.max_source_chars}. Raise the budget, or pass "
                     f"--allow-truncate to cut with a provenance stamp.")
        provenance = (f"> PROVENANCE WARNING: sources total {total} chars; "
                      f"only the first {cfg.max_source_chars} were extracted "
                      f"(--allow-truncate). Facts beyond the cutoff are absent.\n\n")
    parts = list(source_parts(sources, cfg.source_chunk_chars))
    if provenance:
        budget, kept = cfg.max_source_chars, []
        for part in parts:
            if budget <= 0:
                break
            kept.append((part[0], part[1], part[2], part[3][:budget]))
            budget -= len(part[3])
        parts = kept
    if len(parts) == 1:
        name, _, _, text = parts[0]
        sheet = llm.complete(PROMPTS["extract_system"],
            PROMPTS["extract_user"].format(
                sources=f'<document title="{name}">\n{text}\n</document>'),
            0.2, 12000)
        return provenance + sheet
    log.info("extract.chunked", chars=total, parts=len(parts))
    # max_tokens sized so a dense chunk's fact sheet isn't clipped mid-extraction
    # (4000 truncated every part — visible as stop=max_tokens/truncated=True).
    partials = []
    for name, i, n, text in parts:
        block = (f'<document title="{name}" part="{i}/{n}">\n{text}\n</document>')
        partials.append(llm.complete(PROMPTS["extract_system"],
            PROMPTS["extract_user"].format(sources=block), 0.2, 12000))
        log.info("extract.part", name=name, part=i, of=n)
    merged = llm.complete(PROMPTS["merge_system"],
        PROMPTS["merge_user"].format(partials="\n\n=== PARTIAL ===\n\n".join(partials)),
        0.2, 16000)
    return provenance + merged

def parse_json_lenient(raw: str):
    raw = re.sub(r"^```(?:json)?|```$", "", raw.strip(), flags=re.M).strip()
    try:
        return json.loads(raw)
    except Exception:
        m = re.search(r"\{.*\}", raw, re.S)
        if m:
            return json.loads(re.sub(r",\s*([}\]])", r"\1", m.group(0)))
        raise ValueError("unparseable JSON from model: " + raw[:150])

def chunks(seq, n):
    for i in range(0, len(seq), n):
        yield seq[i:i+n]

def coined_terms(fact_sheet):
    terms = []
    for line in fact_sheet.splitlines():
        if "(coined by source)" in line:
            m = re.match(r"^[-*\s]*\**([^(*\n]+?)\**\s*\(coined by source\)", line)
            if m:
                terms.append(m.group(1).strip())
    return terms

def pick_minutes(cfg, rng):
    if cfg.minutes:
        return cfg.minutes
    if cfg.fmt != "deep_dive":
        return FORMAT_MINUTES[cfg.fmt]
    return {"long": rng.randint(*LONG_RANGE), "standard": 21, "brief": 6}[cfg.length]

def build_contract(loc, seed):
    return (STYLE_CONTRACT_BASE
        .replace("{banlist}", "\n".join(f'  - "{p}"' for p in FINGERPRINT_BANLIST))
        .replace("{language_name}", loc["language_name"])
        .replace("{material_names}", loc["material_names"])
        .replace("{affirm_note}", loc["affirm_note"])
        .replace("{fillers_hint}", loc["fillers_hint"])
        .replace("{analyst_energy}", seed["analyst_energy"])
        .replace("{opener}", seed["opener"])
        .replace("{transition_style}", seed["transition_style"]))

def _artifact(run_dir: Path, name: str, content, arts: list, **meta):
    """Write an artifact into the run dir, tag it in the run manifest with size
    + content hash, and log it. Every pass routes its output through here so no
    artifact is untracked. `content` may be str or bytes."""
    data = content.encode() if isinstance(content, str) else content
    (run_dir / name).write_bytes(data)
    arts.append({"file": name, "bytes": len(data),
                 "sha256": hashlib.sha256(data).hexdigest()[:16], **meta})
    log.info("artifact.write", file=name, bytes=len(data), **meta)

def _register(run_dir: Path, name: str, arts: list, **meta):
    """Record an already-written file (e.g. from _tts_export) in the manifest."""
    data = (run_dir / name).read_bytes()
    arts.append({"file": name, "bytes": len(data),
                 "sha256": hashlib.sha256(data).hexdigest()[:16], **meta})
    log.info("artifact.write", file=name, bytes=len(data), **meta)

def _evidence_pass(run_dir: Path, fact_sheet: str, script: str,
                   total_words: int, arts: list, strict: bool):
    """Pass 5 (optional): the evidence_layer Grounded Coverage Contract — a
    deterministic, LLM-free grounding audit of the finished script against the
    fact sheet. Writes evidence.json (+ rtm.md, + evidence_selection.json when
    the claim count is small enough for the submodular planner). Hallucination
    gates (orphan numbers, fabricated IDs, planned-coverage) are logged as
    warnings; returns (summary | None, strict_fail: bool)."""
    bind_contextvars(stage="evidence")
    try:
        import evidence_layer as EV          # sidecar, imported only when asked
    except Exception as e:
        log.warning("evidence.unavailable", err=str(e))
        return None, False
    claims = EV.parse_fact_sheet(fact_sheet)
    if not claims:
        log.warning("evidence.no_claims",
                    hint="fact sheet parsed to 0 claims; check extract format")
        return None, False
    selection = None
    if len(claims) <= EVIDENCE_SELECT_CAP:
        selection = EV.select_claims(claims, total_words)
        _artifact(run_dir, "evidence_selection.json",
                  json.dumps(selection, indent=2, ensure_ascii=False), arts,
                  pass_="evidence", selected=len(selection.get("selected", [])))
    else:
        log.info("evidence.selection_skipped", claims=len(claims),
                 cap=EVIDENCE_SELECT_CAP)
    ev = EV.evidence_lint(script, claims, selection)
    _artifact(run_dir, "evidence.json",
              json.dumps(ev, indent=2, ensure_ascii=False), arts, pass_="evidence")
    _artifact(run_dir, "rtm.md", EV.rtm_markdown(ev, claims), arts, pass_="evidence")
    gates = ev.get("gates", {})
    fails = [k for k, v in gates.items() if not str(v).startswith("PASS")]
    log.info("evidence.done", claims=len(claims),
             coverage=ev.get("claim_coverage"),
             weighted_coverage=ev.get("weighted_claim_coverage"),
             source_quartiles=ev.get("coverage_by_source_quartile"),
             orphan_quants=ev.get("orphan_quants_gated"),
             fabricated_ids=len(ev.get("fabricated_ids", [])),
             unsupported_turn_rate=ev.get("unsupported_turn_rate"), gates=gates)
    for k in fails:
        log.warning("evidence.gate_fail", gate=k, detail=gates[k])
    summary = {"claim_coverage": ev.get("claim_coverage"),
               "weighted_claim_coverage": ev.get("weighted_claim_coverage"),
               "orphan_quants_gated": ev.get("orphan_quants_gated"),
               "fabricated_ids": len(ev.get("fabricated_ids", [])), "gates": gates}
    if "planned_coverage" in ev:
        summary["planned_coverage"] = ev["planned_coverage"]
    return summary, bool(strict and fails)

def run_episode(sources, cfg: Config, llm: LLM, ledger: Ledger, ep_seed: int):
    rng = random.Random(ep_seed)
    seed = {"opener": rng.choice(["A", "B"]),
            "analyst_energy": rng.choice(ANALYST_ENERGIES),
            "transition_style": rng.choice(TRANSITION_STYLES)}
    cfg.outdir.mkdir(parents=True, exist_ok=True)
    # Each run gets a unique, sortable ID; all artifacts land in an ID-scoped
    # subdir so re-runs never clobber prior output, and a run.json manifest ties
    # every artifact (with hash) back to this ID. run_id rides the log context
    # so every line — across all passes — is attributable to the run.
    # Prefer the launcher/frontend-provided run id (ST_RUN_ID) so the bundle
    # lands exactly where super-tools collects it: var/out/deep-dive/<run-id>/.
    # Fall back to a self-generated sortable id for direct/standalone runs.
    run_id = os.environ.get("ST_RUN_ID") or \
        f"{datetime.now():%Y%m%dT%H%M%S}-{ep_seed & 0xffffff:06x}"
    run_dir = cfg.outdir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    bind_contextvars(run_id=run_id)
    arts: list = []
    spec, fid, loc = FORMAT_SPECS[cfg.fmt], FIDELITY_MODES[cfg.fidelity], LOCALES[cfg.lang]
    minutes = pick_minutes(cfg, rng)
    total_words = minutes * WPM
    # Beat granularity scales with target length so the planner sizes beats the
    # weaver can actually fill (~450-650 words). Reduces to the corpus-observed
    # 9-14 at the bottom of the long range; a 60-min target plans ~14-20.
    beat_lo = max(9, round(total_words / 650))
    beat_hi = max(14, round(total_words / 450))
    # Hard length floor: explicit --min-minutes, else derive (deep_dive targets
    # never accept below min(target, 40) min; other formats keep their own len).
    floor_min = cfg.min_minutes or (
        min(minutes, LONG_RANGE[0]) if cfg.fmt == "deep_dive" else 0)
    style = build_contract(loc, seed)
    log.info("episode.config", minutes=minutes, floor_min=floor_min,
             ep_seed=ep_seed, opener=seed["opener"],
             energy=seed["analyst_energy"], transition=seed["transition_style"],
             beats_lo=beat_lo, beats_hi=beat_hi, room=cfg.room, model=cfg.model)

    bind_contextvars(stage="extract")
    # A pre-built fact sheet (e.g. rendered from a doc-ray briefing_pack) bypasses
    # the map-reduce EXTRACT entirely: the whole pipeline downstream consumes only
    # this artifact, so its provenance is irrelevant as long as it parses.
    if cfg.fact_sheet_path:
        fact_sheet = Path(cfg.fact_sheet_path).read_text()
        log.info("extract.supplied", path=cfg.fact_sheet_path, chars=len(fact_sheet))
    else:
        log.info("extract.start", sources=len(sources))
        fact_sheet = extract_fact_sheet(llm, sources, cfg)
    _artifact(run_dir, "fact_sheet.md", fact_sheet, arts, pass_="extract")
    terms = coined_terms(fact_sheet)
    if terms:
        log.info("extract.coined_terms", terms=terms)

    bind_contextvars(stage="plan")
    log.info("plan.start", candidates=max(cfg.plan_candidates, 1),
             beats_lo=beat_lo, beats_hi=beat_hi)
    plan_sys = (PROMPTS["plan_system"]
        .replace("{plan_delta}", spec["plan_delta"])
        .replace("{plan_extra}", fid["plan_extra"])
        .replace("{language_name}", loc["language_name"])
        .replace("{hooks}", "\n".join(f"- {h}" for h in HOOK_FUNCTIONS))
        .replace("{beat_lo}", str(beat_lo)).replace("{beat_hi}", str(beat_hi))
        .replace("{total_words}", str(total_words)))
    cands = []
    for k in range(max(cfg.plan_candidates, 1)):
        raw = llm.complete(plan_sys, PROMPTS["plan_user"].format(
            fact_sheet=fact_sheet, minutes=minutes, total_words=total_words,
            fmt=cfg.fmt, focus=cfg.focus, language_name=loc["language_name"],
            novelty=ledger.novelty_block()), 1.0, 8000)
        try:
            cands.append(parse_json_lenient(raw))
        except Exception as e:
            log.warning("plan.candidate_unparseable", candidate=k + 1,
                        err=str(e)[:120])
    if not cands:
        sys.exit("pass 2 PLAN: all candidates failed to parse (try re-running)")
    # Persist ALL candidates, not just the winner — the discarded ones were
    # previously lost between the plan and script passes.
    _artifact(run_dir, "plan_candidates.json",
              json.dumps(cands, indent=2, ensure_ascii=False), arts,
              pass_="plan", n=len(cands))
    if len(cands) > 1:
        blob = "\n\n".join(f"CANDIDATE {i+1}:\n" +
                             json.dumps(c, indent=2, ensure_ascii=False)
                             for i, c in enumerate(cands))
        vraw = llm.complete(PROMPTS["judge_system"],
            PROMPTS["judge_user"].format(fact_sheet=fact_sheet, cands=blob),
            0.3, 900)
        verdict = parse_json_lenient(vraw)
        plan = cands[max(0, min(len(cands) - 1, int(verdict.get("pick", 1)) - 1))]
        _artifact(run_dir, "plan_scores.json",
                  json.dumps(verdict, indent=2, ensure_ascii=False), arts,
                  pass_="plan")
        log.info("plan.judged", pick=verdict.get("pick"),
                 why=str(verdict.get("why", ""))[:120])
    else:
        plan = cands[0]
    _artifact(run_dir, "plan.json", json.dumps(plan, indent=2, ensure_ascii=False),
              arts, pass_="plan", beats=len(plan["beats"]))

    bind_contextvars(stage="script")
    log.info("script.start", beats=len(plan["beats"]), room=cfg.room)
    sys_prompt = PROMPTS["script_system"].format(
        style_contract=style, fidelity=fid["contract_extra"])
    agendas = _agendas(seed, plan)
    host_sys = {h: PROMPTS["host_system"].format(
        label=h, agenda=agendas[h], style_contract=style,
        fidelity=fid["contract_extra"], script_delta=spec.get("script_delta", ""))
        for h in "AB"}
    ctx = dict(host_sys=host_sys, agendas=agendas, style=style, fid=fid,
               spec=spec, seed=seed, sys_prompt=sys_prompt)
    lines = []

    def _checkpoint():
        # Persist beats as they land so a mid-run failure (billing 4xx, crash)
        # never loses completed script work. Removed once script.txt is final.
        (run_dir / "script.partial.txt").write_text("\n".join(lines))

    beats = plan["beats"]
    body, outro = (beats[:-1], beats[-1]) if len(beats) > 1 else (beats, None)
    for bn, beat in enumerate(body, 1):
        with bound_contextvars(beat=beat["id"]):
            log.info("beat.start", n=bn, of=len(body), title=beat.get("title", ""),
                     word_budget=beat.get("word_budget"))
            bl = _write_beat(llm, cfg, plan, fact_sheet, beat, lines, **ctx)
            lines += bl
            _checkpoint()
            log.info("beat.done", beat=beat["id"], words=_script_word_count(bl),
                     running_words=_script_word_count(lines))

    # LENGTH FLOOR: never ship short. If the body (plus the reserved outro
    # budget) falls under the floor, append fresh additive deep-exploration
    # beats — drawn from as-yet-uncovered fact-sheet subtopics — until it clears
    # the floor or the safety cap trips. The outro is written LAST so the recap
    # and sign-off stay at the very end.
    floor_words = int(floor_min * WPM)
    outro_budget = outro.get("word_budget", 0) if outro else 0
    ext_id = max((b.get("id", 0) for b in beats), default=0) + 1
    ext_n = 0
    while (_script_word_count(lines) + outro_budget < floor_words
           and ext_n < MAX_EXTENSION_BEATS):
        ext_n += 1
        deficit = floor_words - outro_budget - _script_word_count(lines)
        ext_beat = {"id": ext_id, "title": f"Deep-exploration act {ext_n}",
                    "goal": ("ADDITIVE deep-exploration beat: open ONE substantive "
                             "subtopic from the fact sheet NOT yet covered above "
                             "(new mechanism, tier, threshold, scenario, or tension). "
                             "Sustain the central metaphor; NO recap, NO closing or "
                             "sign-off language — the episode continues after this."),
                    "fact_ids": "", "word_budget": max(320, min(650, deficit)),
                    "recap": False}
        log.info("script.extend", ext_beat=ext_n, have_words=_script_word_count(lines),
                 need_words=floor_words - outro_budget, budget=ext_beat["word_budget"])
        with bound_contextvars(beat=ext_beat["id"]):
            lines += _write_beat(llm, cfg, plan, fact_sheet, ext_beat, lines, **ctx)
            _checkpoint()
        ext_id += 1
    if outro:
        with bound_contextvars(beat=outro["id"]):
            log.info("beat.start", title=outro.get("title", ""), outro=True,
                     word_budget=outro.get("word_budget"))
            lines += _write_beat(llm, cfg, plan, fact_sheet, outro, lines, **ctx)
            _checkpoint()
    if _script_word_count(lines) < floor_words:
        log.warning("script.under_floor", words=_script_word_count(lines),
                    est_min=round(_script_word_count(lines) / WPM, 1),
                    floor_min=floor_min, extensions=ext_n)
    if cfg.critique:
        bind_contextvars(stage="critique")
        log.info("critique.start",
                 chunks=(len(lines) + CHUNK_TURNS - 1) // CHUNK_TURNS)
        revised = []
        for ch in chunks(lines, CHUNK_TURNS):
            out = llm.complete(PROMPTS["critique_system"].format(
                style_contract=style, fidelity=fid["contract_extra"]),
                PROMPTS["critique_user"].format(fact_sheet=fact_sheet,
                    plan=json.dumps(plan, indent=2, ensure_ascii=False),
                    script="\n".join(ch)), 0.4, len(ch) * 60 + 800)
            revised += [l for l in out.splitlines() if re.match(r"^[AB]: ", l)]
        lines = revised
    script = "\n".join(lines)
    _artifact(run_dir, "script.txt", script, arts, pass_="script",
              turns=len(lines), words=_script_word_count(lines))
    (run_dir / "script.partial.txt").unlink(missing_ok=True)  # superseded by script.txt

    bind_contextvars(stage="perform")
    log.info("perform.start",
             chunks=(len(lines) + PERFORM_CHUNK - 1) // PERFORM_CHUNK)
    performed, abridged = [], 0
    for ch in chunks(lines, PERFORM_CHUNK):
        out = llm.complete(PROMPTS["perform_system"],
            PROMPTS["perform_user"].format(script="\n".join(ch)), 0.7,
            len(ch) * 70 + 800)
        kept = [l for l in out.splitlines() if re.match(r"^[AB]:", l)]
        # The perform layer must RE-EMIT, not summarize. If it dropped turns,
        # keep the original chunk verbatim so the TTS bundle never loses content.
        if len(kept) < PERFORM_RETENTION_MIN * len(ch):
            abridged += 1
            log.warning("perform.abridged", in_turns=len(ch),
                        out_turns=len(kept), action="kept_original")
            performed.append("\n".join(ch))
        else:
            performed.append(out)
    if abridged:
        log.warning("perform.retention_guard", chunks_kept_original=abridged)
    performed_text = "\n".join(performed)
    _artifact(run_dir, "performed.txt", performed_text, arts, pass_="perform")
    _tts_export(performed_text, run_dir, plan, seed)
    _register(run_dir, "tts_script.txt", arts, pass_="perform")
    _register(run_dir, "voice_direction.json", arts, pass_="perform")

    lint = lint_script(script, minutes, cfg.fmt, plan, terms, cfg.fidelity, loc)
    lint["novelty"] = ledger.check(plan, script)
    words_final = _script_word_count(lines)
    est_min = round(words_final / WPM, 1)
    lint["length"] = (f"{words_final} words ~= {est_min} min "
                      f"[target {minutes}, floor {floor_min}: "
                      f"{'OK' if est_min >= floor_min else 'UNDER FLOOR'}]")
    lint["run_id"] = run_id
    bind_contextvars(stage="lint")
    _artifact(run_dir, "lint.json", json.dumps(lint, indent=2, ensure_ascii=False),
              arts, pass_="lint")
    log.info("lint.done", length=lint.get("length"), turns=lint.get("turns"),
             handoffs=lint.get("handoffs"),
             novel=(lint.get("novelty") or {}).get("novel"))
    ledger.record(plan, script, minutes, ep_seed)

    ev_summary, strict_fail = (None, False)
    if cfg.evidence:
        ev_summary, strict_fail = _evidence_pass(
            run_dir, fact_sheet, script, total_words, arts, cfg.evidence_strict)

    # Manifest: run_id -> config + every artifact (hash/size/pass). The
    # append-only runs.jsonl in the parent outdir indexes runs across invocations.
    manifest = {
        "run_id": run_id,
        "created": datetime.now().isoformat(timespec="seconds"),
        "sources": [str(s) for s in sources],
        "config": {"minutes": minutes, "floor_min": floor_min, "ep_seed": ep_seed,
                   "model": cfg.model, "room": cfg.room, "fmt": cfg.fmt,
                   "fidelity": cfg.fidelity, "lang": cfg.lang,
                   "plan_candidates": cfg.plan_candidates, **seed},
        "result": {"words": words_final, "est_min": est_min,
                   "beats": len(plan["beats"])},
        "artifacts": arts,
    }
    if ev_summary:
        manifest["evidence"] = ev_summary
    if isinstance(llm, AnthropicLLM):
        manifest["usage"] = {"calls": llm.calls, "in_tokens": llm.in_tokens,
                             "out_tokens": llm.out_tokens,
                             "cost_usd": round(llm.cost_usd(), 4)}
    (run_dir / "run.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False))
    with (cfg.outdir / "runs.jsonl").open("a") as fh:
        fh.write(json.dumps({"run_id": run_id, "created": manifest["created"],
                             "dir": run_id, "minutes": minutes,
                             "words": words_final,
                             "cost_usd": manifest.get("usage", {}).get("cost_usd"),
                             "coverage": (ev_summary or {}).get("claim_coverage")},
                            ensure_ascii=False) + "\n")
    log.info("run.done", run_id=run_id, dir=str(run_dir), artifacts=len(arts),
             words=words_final, est_min=est_min,
             **({"coverage": ev_summary["claim_coverage"]} if ev_summary else {}),
             **({k: manifest["usage"][k] for k in ("calls", "cost_usd")}
                if "usage" in manifest else {}))
    lint["run_dir"] = str(run_dir)
    if strict_fail:
        sys.exit("evidence gates failed (--evidence-strict): see evidence.json")
    return lint

def _tts_export(performed_text, outdir, plan, seed):
    """Dialogue-TTS hand-off using [S1]/[S2] speaker tags and (nonverbal)
    parentheticals — the convention consumed by Dia / MOSS-TTSD-class models —
    plus a voice_direction.json for instruction-following TTS (CosyVoice2
    class), per PodAgent's LLM-guided-style finding."""
    lines = []
    for l in performed_text.splitlines():
        m = re.match(r"^([AB]): ?(.*)", l)
        if not m:
            continue
        tag = "[S1]" if m.group(1) == "A" else "[S2]"
        lines.append(f"{tag} " + m.group(2).replace("<pause>", "(pause)"))
    (outdir / "tts_script.txt").write_text("\n".join(lines))
    direction = {
        "S1": {"host": "A", "role": "framer/guide",
               "style": "warm, curious, conversational; carries questions"},
        "S2": {"host": "B", "role": "expert/analyst",
               "style": f"{seed['analyst_energy']}; precise, savoring detail"},
        "episode_tone": plan.get("tone_notes", ""),
        "nonverbal_convention": "(laughs) (pause) (sighs) inline, Dia-style",
        "beats": [{"id": b["id"], "title": b["title"],
                   "style_hint": ("build energy" if i == 0 else
                                  "reflective, landing" if i == len(plan["beats"]) - 1
                                  else "engaged, driving")}
                  for i, b in enumerate(plan["beats"])],
    }
    (outdir / "voice_direction.json").write_text(
        json.dumps(direction, indent=2, ensure_ascii=False))

def _agendas(seed, plan):
    opener, other = seed["opener"], ("B" if seed["opener"] == "A" else "A")
    ag = {opener: (
        "You are the FRAMER. You open beats, keep the listener oriented in "
        "second person, carry most questions (~1 in 7 of your turns), drive "
        "the central metaphor and the consequence leitmotif, and voice the "
        "dual-audience split. React genuinely to your partner — build on "
        "what they actually said, never on what you expected."),
        other: (
        f"You are the EXPERT (energy: {seed['analyst_energy']}). You add one "
        "level more depth, perform quote theater from the fact sheet with "
        "IDs, savor details, land deadpan concretizations, and exactly once "
        "per act mount a devil's-advocate pushback before being convinced by "
        "a named rationale. Almost never ask questions. React to your "
        "partner's actual words.")}
    if plan.get("tone_notes"):
        for h in ag:
            ag[h] += " Episode tension: " + str(plan["tone_notes"])
    return ag

def _duo_beat(llm, plan, fact_sheet, beat, lines, host_sys, seed):
    beat_lines, words = [], 0
    speaker = seed["opener"] if not lines else (
        "B" if lines[-1].startswith("A") else "A")
    cap = max(6, beat["word_budget"] // 12)
    for _ in range(cap):
        remaining = beat["word_budget"] - words
        if remaining < 25:
            break
        tail = "\n".join((lines + beat_lines)[-16:]) or "(episode start)"
        out = llm.complete(host_sys[speaker], PROMPTS["host_user"].format(
            plan=json.dumps(plan, indent=2, ensure_ascii=False),
            fact_sheet=fact_sheet, beat_id=beat["id"],
            beat_title=beat["title"], beat_goal=beat.get("goal", ""),
            remaining=remaining, tail=tail), 0.9, 260)
        turn = next((l for l in out.splitlines()
                     if re.match(rf"^{speaker}: ", l)), None)
        if not turn:
            words_ = out.strip().splitlines()[0].split()
            turn = f"{speaker}: " + " ".join(words_[:40])
        beat_lines.append(turn)
        words += len(turn.split()) - 1
        speaker = "B" if speaker == "A" else "A"
    return beat_lines

def _podagent_beat(llm, plan, fact_sheet, beat, lines, agendas, style, fid, spec):
    """Host-Guest-Writer pattern (PodAgent, ACL 2025): each host drafts a
    private brief for the beat; a Writer agent weaves them into dialogue."""
    tail = "\n".join(lines[-14:]) or "(episode start)"
    briefs = {}
    for h in "AB":
        briefs[h] = llm.complete(
            PROMPTS["brief_system"].format(label=h, agenda=agendas[h]),
            PROMPTS["brief_user"].format(
                plan=json.dumps(plan, indent=2, ensure_ascii=False),
                fact_sheet=fact_sheet, beat_id=beat["id"],
                beat_title=beat["title"], beat_goal=beat.get("goal", ""),
                word_budget=beat["word_budget"], tail=tail), 0.9, 350)
    out = llm.complete(
        PROMPTS["weaver_system"].format(style_contract=style,
            fidelity=fid["contract_extra"],
            script_delta=spec.get("script_delta", "")),
        PROMPTS["weaver_user"].format(
            plan=json.dumps(plan, indent=2, ensure_ascii=False),
            fact_sheet=fact_sheet, tail=tail, beat_id=beat["id"],
            beat_title=beat["title"], word_budget=beat["word_budget"],
            brief_a=briefs["A"], brief_b=briefs["B"]),
        0.85, min(8000, int(beat["word_budget"] * 2.2) + 400))
    return [l for l in out.splitlines() if re.match(r"^[AB]: ", l)]

def _beat_critic(llm, plan, fact_sheet, beat, beat_lines):
    raw = llm.complete(PROMPTS["beat_critic_system"],
        PROMPTS["beat_critic_user"].format(
            plan=json.dumps(plan, indent=2, ensure_ascii=False),
            fact_sheet=fact_sheet, beat_id=beat["id"],
            beat="\n".join(beat_lines)), 0.3, 700)
    try:
        v = parse_json_lenient(raw)
        return bool(v.get("pass")), [str(d) for d in v.get("directives", [])][:5]
    except Exception:
        return True, []

def _script_word_count(lines):
    """Spoken words only (speaker labels excluded) — the basis for runtime≈words/WPM."""
    return sum(len(re.findall(r"[\w'À-ú]+", l.split(":", 1)[1]))
               for l in lines if ":" in l)

def _write_beat(llm, cfg, plan, fact_sheet, beat, lines, *, host_sys, agendas,
                style, fid, spec, seed, sys_prompt):
    """Generate one beat via the configured room, gated by up to 2 critic passes.
    Returns the beat's dialogue lines (does not mutate `lines`)."""
    beat_lines = []
    for attempt in range(2):
        if cfg.room == "duo":
            beat_lines = _duo_beat(llm, plan, fact_sheet, beat, lines, host_sys, seed)
        elif cfg.room == "podagent":
            beat_lines = _podagent_beat(llm, plan, fact_sheet, beat, lines,
                                        agendas, style, fid, spec)
        else:
            tail = "\n".join(lines[-12:]) or "(episode start)"
            out = llm.complete(sys_prompt, PROMPTS["script_user"].format(
                plan=json.dumps(plan, indent=2, ensure_ascii=False),
                fact_sheet=fact_sheet, tail=tail, beat_id=beat["id"],
                beat_title=beat["title"], word_budget=beat["word_budget"]),
                0.9, min(8000, int(beat["word_budget"] * 2.2) + 400))
            beat_lines = [l for l in out.splitlines() if re.match(r"^[AB]: ", l)]
        ok, directives = _beat_critic(llm, plan, fact_sheet, beat, beat_lines)
        if ok or attempt == 1:
            if not ok:
                log.warning("beat.ship_with_open_notes", beat=beat["id"],
                            directives=directives[:3])
            return beat_lines
        log.info("beat.critic_fail", beat=beat["id"], attempt=attempt + 1,
                 directives=directives[:3])
        beat = dict(beat, goal=beat.get("goal", "") +
                    " | CRITIC DIRECTIVES: " + "; ".join(directives))
    return beat_lines

# ---------------------------------------------------------------------------
# Style lint (per-episode)
# ---------------------------------------------------------------------------

def _tension_flat(turns):
    """Deciles with zero questions AND monotone turn length = drama flatline."""
    n = len(turns)
    if n < 20:
        return "n/a"
    flat = 0
    for d in range(10):
        seg = turns[n * d // 10: n * (d + 1) // 10]
        qs = sum(1 for t in seg if t.split(":", 1)[1].strip().endswith("?"))
        ws = [len(t.split(":", 1)[1].split()) for t in seg]
        varied = ws and (max(ws) - min(ws)) >= 12
        if qs == 0 and not varied:
            flat += 1
    return f"{flat} [{'OK' if flat <= 2 else 'OUT OF RANGE'}; target <=2]"

def _wpt_check(turns):
    """Corpus: both hosts average ~25-35 words/turn over substantive turns."""
    subs = [len(t.split(":", 1)[1].split()) for t in turns
            if len(t.split(":", 1)[1].split()) > 4]
    if not subs:
        return "n/a"
    m = round(sum(subs) / len(subs), 1)
    return (f"{m} [{'OK' if 15 <= m <= 110 else 'OUT OF RANGE'}; observed "
            f"25-100 depending on diarizer granularity]")

def _question_asymmetry(turns):
    """Corpus invariant: the opening host asks ~5x more questions (14% vs 3%)."""
    if not turns:
        return "n/a"
    opener = turns[0][0]  # 'A' or 'B'
    q = {"A": [0, 0], "B": [0, 0]}
    for t in turns:
        s = t[0]
        q[s][0] += t.split(":", 1)[1].strip().endswith("?")
        q[s][1] += 1
    other = "B" if opener == "A" else "A"
    ro = q[opener][0] / max(q[opener][1], 1)
    rx = q[other][0] / max(q[other][1], 1)
    good = ro >= 0.08 and (rx == 0 or ro / max(rx, 1e-9) >= 1.5)
    return (f"opener {round(100*ro)}% vs other {round(100*rx)}% "
            f"[{'OK' if good else 'OUT OF RANGE'}; corpus 14% vs 3%]")

def lint_script(script, minutes, fmt, plan=None, terms=None,
                fidelity="sanitized", loc=None):
    loc = loc or LOCALES["en"]
    turns = [l for l in script.splitlines() if re.match(r"^[AB]: ", l)]
    n = max(len(turns), 1)
    short = sum(1 for t in turns
                if len(re.findall(r"[\w'À-ú]+", t.split(":", 1)[1])) <= 4)
    handoffs = sum(1 for a, b in zip(turns, turns[1:])
                   if a.rstrip().endswith("...") and "..." in b.split(":", 1)[1][:12])
    fillers = len(re.findall(loc["fillers_regex"], script, re.I))
    ratio = round(short / n, 3)
    lo, hi = METRIC_TARGETS["affirmation_turn_ratio"]
    hlo, hhi = loc["handoffs_range"]
    ok = lambda c: "OK" if c else "OUT OF RANGE"
    r = {"turns": n,
         "affirmation_turn_ratio": f"{ratio} [{ok(lo <= ratio <= hi)}]",
         "handoffs": f"{handoffs} [{ok(hlo <= handoffs <= hhi)}]",
         "fillers_per_min": f"{round(fillers / max(minutes, 1), 2)} "
             f"[{ok(fillers / max(minutes, 1) <= loc['fillers_per_min_max'])}]",
         "second_person_cold_open": bool(re.search(
             r"\byou\b|\bvocê\b|\ba gente\b", " ".join(turns[:3]), re.I)),
         "mean_words_per_turn": _wpt_check(turns),
         "question_asymmetry": _question_asymmetry(turns),
         "sources_mentions": len(re.findall(loc["grounding_regex"], script, re.I)),
         "ends_with_question": script.rstrip().rstrip('"').endswith("?"),
         "tension_flat_deciles": _tension_flat(turns)}
    if terms:
        r["coined_terms"] = {t: ("present" if re.search(re.escape(t), script, re.I)
                                 else "MISSING") for t in terms}
    if plan and plan.get("central_metaphor"):
        words = re.findall(r"[\wÀ-ú]+", plan["central_metaphor"])
        key = max(words, key=len) if words else ""
        r["metaphor_callback"] = bool(key) and bool(
            re.search(re.escape(key), "\n".join(turns[-10:]), re.I))
    if fmt == "debate":
        deferral = bool(re.search(r"true test|remains to be seen|verdadeiro teste",
                                  script[-800:], re.I))
        r["debate_unresolved"] = r["ends_with_question"] or deferral
    if fmt == "critique":
        r["enumerated_flaws"] = len(set(re.findall(
            r"\b(first|second|third|fourth|fifth|primeir\w|segund\w|terceir\w)"
            r" (?:compounding )?(?:error|flaw|mistake|problem|erro|falha)",
            script, re.I)))
    if fidelity == "uncanny":
        lm = (plan or {}).get("consequence_leitmotif", "")
        toks = re.findall(r"\$?[\d,]+|\w{7,}", lm)
        key = max(toks, key=len) if toks else ""
        head = "\n".join(turns[: max(3, n // 5)])
        tail = "\n".join(turns[-max(3, (3 * n) // 10):])
        r["leitmotif_arc"] = (bool(key) and bool(re.search(re.escape(key), head, re.I))
                              and bool(re.search(re.escape(key), tail, re.I)))
        r["quote_theater"] = len(re.findall(
            r"quot(?:e|ing) (?:this|it|that|directly)|looking right at", script, re.I))
    if fidelity == "sanitized":
        fab = len(re.findall(
            r"\bhistorians\b|\bfamously\b|\bstudies show\b|\bexperts (?:say|agree)\b|"
            r"\bhistoriadores\b|\bestudos mostram\b", script, re.I))
        r["fabrication_markers"] = f"{fab} [{ok(fab == 0)}]"
    return r

# ---------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description="Deep-Dive engine v5 (series-scale)")
    ap.add_argument("sources", nargs="*", help="source files (or use --manifest)")
    ap.add_argument("--format", dest="fmt", default="deep_dive", choices=list(FORMAT_SPECS))
    ap.add_argument("--fidelity", default="uncanny", choices=list(FIDELITY_MODES),
                    help="uncanny = grounded realism (default); sanitized = compliance mode")
    ap.add_argument("--lang", default="en", choices=list(LOCALES))
    ap.add_argument("--length", default="long", choices=["long", "standard", "brief"],
                    help="long = 40–65 min sampled per episode (default)")
    ap.add_argument("--minutes", type=int, default=0, help="exact override")
    ap.add_argument("--min-minutes", type=int, default=0,
                    help="hard length floor; engine appends fresh deep-exploration "
                         "beats until met (0 = derive: deep_dive uses min(target,40))")
    ap.add_argument("--focus", default="")
    ap.add_argument("--model", default="claude-sonnet-4-6")
    ap.add_argument("--critique", action="store_true")
    ap.add_argument("--batch", type=int, default=1, help="N unique episodes")
    ap.add_argument("--manifest", default="",
                    help='file, one episode per line: "src1,src2[|focus]"')
    ap.add_argument("--ledger", default="",
                    help="cross-run series state (novelty ledger) path "
                         "(default: <outdir>/series_state.json)")
    ap.add_argument("--outdir", default="",
                    help="base output dir: bundles go to DIR/<run-id>/ "
                         "(DIR/ep_NNN/<run-id>/ with several episodes) "
                         "(default: var/out/deep-dive)")
    ap.add_argument("--seed", type=int, default=0, help="series base seed")
    ap.add_argument("--plan-candidates", type=int, default=3,
                    help="best-of-N adversarially judged plans")
    ap.add_argument("--room", default="podagent",
                    choices=["podagent", "duo", "solo"],
                    help="podagent = host briefs + writer weave, 3 calls/beat "
                         "(default); duo = live turn-by-turn agents (max "
                         "realism, ~12x calls); solo = single writer (cheapest)")
    ap.add_argument("--source-chunk-chars", type=int, default=80000,
                    help="per-call extraction chunk size (map-reduce)")
    ap.add_argument("--max-source-chars", type=int, default=0,
                    help="optional cost budget; 0 = unlimited")
    ap.add_argument("--allow-truncate", action="store_true",
                    help="with a budget: truncate loudly with provenance stamp")
    ap.add_argument("--fact-sheet", default="",
                    help="skip EXTRACT: load this pre-built fact sheet instead "
                         "(e.g. rendered from a doc-ray briefing_pack). Sources "
                         "become optional.")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--evidence", action="store_true",
                    help="pass 5: evidence_layer grounding lint (coverage, RTM, "
                         "orphan-number + fabricated-ID gates) -> evidence.json, rtm.md")
    ap.add_argument("--evidence-strict", action="store_true",
                    help="with --evidence: exit nonzero if a hallucination gate fails")
    a = ap.parse_args()

    if not a.dry_run:
        load_api_key()
    # Persistent tool output root: run bundles land in <base>/<run-id>/, while the
    # cross-run novelty ledger + run index persist at the root (never per-run, or
    # series-scale uniqueness would reset every run).
    base = Path(a.outdir) if a.outdir else VAR / "out" / TOOL
    base.mkdir(parents=True, exist_ok=True)
    ledger = Ledger(Path(a.ledger) if a.ledger else base / "series_state.json")

    jobs = []
    if a.manifest:
        for line in Path(a.manifest).read_text().splitlines():
            if not line.strip():
                continue
            srcs, _, focus = line.partition("|")
            jobs.append(([s.strip() for s in srcs.split(",")], focus.strip()))
    else:
        if not a.sources and not a.fact_sheet:
            sys.exit("Provide source files, --manifest, or --fact-sheet.")
        jobs = [(a.sources, a.focus)] * a.batch

    base_seed = a.seed or random.randrange(1 << 30)
    produced = []
    for i, (srcs, focus) in enumerate(jobs, 1):
        outdir = base / f"ep_{i:03d}" if len(jobs) > 1 else base
        cfg = Config(length=a.length, minutes=a.minutes,
                     min_minutes=a.min_minutes, fmt=a.fmt,
                     fidelity=a.fidelity, lang=a.lang, focus=focus,
                     model=a.model, critique=a.critique, outdir=outdir,
                     plan_candidates=a.plan_candidates, room=a.room,
                     source_chunk_chars=a.source_chunk_chars,
                     max_source_chars=a.max_source_chars,
                     allow_truncate=a.allow_truncate,
                     evidence=a.evidence, evidence_strict=a.evidence_strict,
                     fact_sheet_path=a.fact_sheet)
        if a.dry_run:
            (outdir / RUN_ID).mkdir(parents=True, exist_ok=True)
            llm = DryRunLLM(outdir / RUN_ID)   # prompts land in the run bundle
        else:
            llm = AnthropicLLM(a.model)
        clear_contextvars()
        bind_contextvars(ep=i)
        log.info("episode.begin", idx=i, of=len(jobs), outdir=str(outdir),
                 dry_run=a.dry_run, sources=len(srcs))
        lint = run_episode(srcs, cfg, llm, ledger, base_seed + i)
        produced.append(Path(lint.get("run_dir") or outdir))

    # Data -> stdout: the run-stamped bundle path(s) the run produced.
    for d in produced:
        sys.stdout.write(str(d.resolve()) + "\n")

if __name__ == "__main__":
    main()
