#!/usr/bin/env python3
"""
evidence_layer.py — Grounded Coverage Contract (GCC) for deepdive_engine v6+.

Adds an EVIDENCE verification plane to a pipeline that currently verifies
STYLE only. Three mechanically checkable capabilities, no LLM required:

  1. CLAIM REGISTER   parse the engine's own fact sheet into atomic claims
                      with IDs, numeric tokens, verbatim identifiers, terms.
  2. SELECTION        pick which claims a W-word episode MUST cover, by
                      budgeted maximization of a monotone submodular
                      coverage+diversity objective (Lin & Bilmes, ACL 2011;
                      budgeted greedy per Lin & Bilmes, NAACL 2010).
  3. EVIDENCE LINT    align the finished script back to the register:
                      claim coverage %, positional-skew profile, a
                      requirements-traceability matrix (claim -> turns),
                      orphan quantities (numbers with no source), and
                      fabricated identifiers. Hard gates are deterministic.

Zero third-party dependencies. Python 3.10+.

Interfaces
----------
  python3 evidence_layer.py plan --facts fact_sheet.md --minutes 21 [--beats 5]
  python3 evidence_layer.py lint --facts fact_sheet.md --script script.txt
                                 [--plan-selection selection.json] [--json out.json]
  python3 evidence_layer.py rtm  --facts fact_sheet.md --script script.txt

Or import: parse_fact_sheet, select_claims, evidence_lint, attribute.

Approximation guarantees (stated precisely; see report for provenance):
  - cardinality-constrained monotone submodular maximization: greedy is
    (1 - 1/e)-optimal [Nemhauser, Wolsey & Fisher 1978].
  - knapsack (word-budget) constraint: cost-benefit greedy, taking the
    better of the greedy set and the best single feasible element, is
    (1 - 1/sqrt(e))-optimal [Lin & Bilmes 2010]; (1 - 1/e) is attainable
    with partial enumeration [Sviridenko 2004] at impractical cost.

Design assumptions are flagged inline with:  [ASSUMPTION]
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

# ---------------------------------------------------------------------------
# Tokenization
# ---------------------------------------------------------------------------

_STOP = set("""
a an and are as at be been being but by for from has have if in into is it its
of on or that the their them then there these they this to was were will with
what when where which who whose why how not no nor so than too very can just
does do did doing done also both each few more most other some such only own
same s t don should now you your yours we our ours i he she his her him us
about above after again against all am any because before below between down
during further here once out over under until up while
""".split())

_NUM_RE = re.compile(r"""
    (?<![\w.])
    (?:\$|€|£)?\d{1,3}(?:,\d{3})+(?:\.\d+)?%?          # 10,000 / $1,299.50 / 12,000%
  | (?<![\w.])(?:\$|€|£)?\d+\.\d+(?:\.\d+)*%?           # 0.1.0 / 3.5 / $9.99 / 1.5%
  | (?<![\w.])(?:\$|€|£)?\d+%?                          # 70 / 32 / 80% / $200
""", re.X)

# verbatim identifiers worth exact-match protection (engine-domain agnostic):
# REQ-SCOPE-001, ISO-9001, RFC 2119-style tags, F01 fact ids, r242, v0.1.0 ...
_ID_RE = re.compile(
    r"\b(?:[A-Z]{2,}(?:-[A-Z0-9]{2,})+|[A-Z]{3,}-\d+|F\d{2,3}|r\d{2,4}|v?\d+\.\d+\.\d+)\b")


def _norm(s: str) -> str:
    return unicodedata.normalize("NFKC", s)


def content_tokens(text: str) -> set[str]:
    toks = {t.strip("-'") for t in
            re.findall(r"[a-zA-Z][a-zA-Z\-']{2,}", _norm(text).lower())} - _STOP
    # [ASSUMPTION] light plural folding: 'brannas' must meet 'branna'.
    # Applied symmetrically to claims and turns, so Jaccard stays fair.
    return toks | {t[:-1] for t in toks if len(t) > 3 and t.endswith("s")}


def numeric_tokens(text: str) -> set[str]:
    """Normalized numeric tokens: strip currency/commas, keep % and dotted versions."""
    out = set()
    for m in _NUM_RE.finditer(_norm(text)):
        tok = m.group(0).lstrip("$€£").replace(",", "")
        out.add(tok)
        if tok.endswith("%"):
            out.add(tok[:-1])
    return out


_UNITS = {"zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
          "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
          "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
          "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18,
          "nineteen": 19}
_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60,
         "seventy": 70, "eighty": 80, "ninety": 90}
_MULT = {"hundred": 100, "thousand": 1000, "million": 1_000_000}
_IDIOM_HEADS = {"a", "the"}   # "a thousand maps", "the hundred ways"


def spoken_numeric_tokens(text: str, with_idioms: bool = False):
    """Digits plus SPOKEN numbers: scripts speak values ('seventy requirement
    records', 'one hundred sixty relations'), so spoken forms must count as
    realizations of digit claims. A small state machine converts each
    contiguous run of number-words into ONE composed value — no fragment
    tokens ('fifty-three' yields 53, never 50 and 3).

    Values introduced by 'a/the' + multiplier ('a thousand maps') are
    rhetorical idioms: still reported, tagged so gates can soften them.
    Returns a set, or (set, idiom_set) when with_idioms=True."""
    toks = numeric_tokens(text)
    idioms: set[str] = set()
    words = re.findall(r"[a-z]+", _norm(text).lower().replace("-", " "))
    i, n = 0, len(words)
    while i < n:
        w = words[i]
        idiom = False
        if w in _IDIOM_HEADS and i + 1 < n and words[i + 1] in _MULT:
            idiom, current, total, i = True, 1, 0, i + 1
        elif w in _UNITS or w in _TENS:
            current, total = 0, 0
        else:
            i += 1
            continue
        started = i
        while i < n:
            w = words[i]
            if w in _UNITS:
                current += _UNITS[w]
            elif w in _TENS:
                current += _TENS[w]
            elif w == "hundred":
                current = max(current, 1) * 100
            elif w in ("thousand", "million"):
                total += max(current, 1) * _MULT[w]
                current = 0
            elif w == "and" and i > started:
                pass
            else:
                break
            i += 1
        val = total + current
        tok = str(val)
        toks.add(tok)
        if idiom:
            idioms.add(tok)
    return (toks, idioms) if with_idioms else toks


# ---------------------------------------------------------------------------
# 1. Claim register
# ---------------------------------------------------------------------------

@dataclass
class Claim:
    cid: str
    text: str
    section: str
    doc: str
    quants: set[str] = field(default_factory=set)
    ids: set[str] = field(default_factory=set)
    terms: set[str] = field(default_factory=set)
    tokens: set[str] = field(default_factory=set)
    weight: float = 1.0
    words: int = 0

    def cost(self) -> float:
        # [ASSUMPTION] speaking a claim conversationally costs at least 18
        # words and roughly 0.9x the claim's own word count (dialogue
        # compresses citations but adds framing). Tunable, not derived.
        return max(18.0, 0.9 * self.words)


_SEC_RE = re.compile(r"^#\s*([A-Z][A-Z &'\-]+)\s*$", re.M)
_DOC_RE = re.compile(r"\[doc:\s*([^\]]+)\]")
_FID_RE = re.compile(r"^-\s*(F\d{2,3})\s*:\s*(.+)$")

_SEC_WEIGHT = {  # [ASSUMPTION] editorial priors: quantitative/coined/tension
    "FACTS": 1.0, "NUMERIC TABLES": 1.25, "KEY TERMS": 1.2,
    "TENSIONS": 1.15, "NAMED SCENARIOS & SECTIONS": 0.9, "METADATA": 0.6,
}


def parse_fact_sheet(md: str) -> list[Claim]:
    """Parse the engine's fact-sheet format (# SECTION headers, '- ' bullets,
    optional 'F##:' ids, optional '[doc: title]' provenance suffixes)."""
    claims: list[Claim] = []
    section, counter = "FACTS", 0
    for raw in md.splitlines():
        line = raw.rstrip()
        msec = _SEC_RE.match(line)
        if msec:
            section = msec.group(1).strip()
            continue
        if not line.lstrip().startswith("- "):
            continue
        body = line.lstrip()[2:].strip()
        mdoc = _DOC_RE.search(body)
        doc = mdoc.group(1).strip() if mdoc else ""
        body_clean = _DOC_RE.sub("", body).strip()
        mfid = _FID_RE.match("- " + body_clean) or _FID_RE.match(line.lstrip())
        if mfid:
            cid, text = mfid.group(1), mfid.group(2).strip()
        else:
            counter += 1
            cid, text = f"{section[:2]}{counter:02d}", body_clean
        terms = set()
        mterm = re.match(r"^\s*['\"]?([A-Za-z][\w \-]{1,40}?)['\"]?\s*"
                         r"\(coined by source\)", text)
        if mterm:
            terms.add(mterm.group(1).strip().lower())
        c = Claim(cid=cid, text=text, section=section, doc=doc,
                  quants=numeric_tokens(text), ids=set(_ID_RE.findall(text)),
                  terms=terms, tokens=content_tokens(text),
                  words=len(text.split()))
        w = _SEC_WEIGHT.get(section, 1.0)
        w *= 1.0 + 0.15 * min(len(c.quants), 4)        # numbers are precious
        w *= 1.25 if "(coined by source)" in text else 1.0
        c.weight = round(w, 3)
        claims.append(c)
    return claims


# ---------------------------------------------------------------------------
# 2. Budgeted submodular selection
# ---------------------------------------------------------------------------
# Objective over a selected set S ⊆ C (ground set = all claims):
#
#   f(S) = Σ_{c∈C} w_c · min( cov_S(c),  α · cov_C(c) )          (coverage,
#          saturated — Lin & Bilmes 2011 eq. class L1)
#        + λ · Σ_{g∈G} sqrt( Σ_{s∈S∩g} w_s )                      (diversity
#          reward over a partition G — Lin & Bilmes 2011 R1 form)
#
#   cov_S(c) = Σ_{s∈S} sim(s, c);  sim = Jaccard over content tokens.
#
# Monotone: both terms nondecreasing in S. Submodular: min(modular, const)
# is submodular; sqrt(modular) is concave-of-modular hence submodular;
# nonnegative sums preserve submodularity.
#
# [ASSUMPTION] the partition G groups claims by (section, doc) as a cheap
# topical proxy; the source papers use k-means clusters. This weakens the
# diversity term's semantics, not the guarantee.

def _sim(a: Claim, b: Claim) -> float:
    if not a.tokens or not b.tokens:
        return 0.0
    inter = len(a.tokens & b.tokens)
    if not inter:
        return 0.0
    return inter / len(a.tokens | b.tokens)


def select_claims(claims: list[Claim], word_budget: float,
                  alpha: float = 0.18, lam: float = 1.0,
                  utilization: float = 0.55) -> dict:
    """Budgeted greedy (cost-benefit rule + best-singleton comparison,
    Lin & Bilmes 2010). Returns selection with audit trail.

    word_budget: total episode words (minutes * WPM).
    utilization: [ASSUMPTION] fraction of episode words that carry claims
                 (rest is banter/transitions/callbacks). Default 0.55.
    """
    B = word_budget * utilization
    n = len(claims)
    simmat = [[0.0] * n for _ in range(n)]
    for i in range(n):
        for j in range(i, n):
            s = 1.0 if i == j else _sim(claims[i], claims[j])
            simmat[i][j] = simmat[j][i] = s
    covC = [sum(simmat[i]) for i in range(n)]          # cov over full set
    groups: dict[tuple, list[int]] = {}
    for i, c in enumerate(claims):
        groups.setdefault((c.section, c.doc), []).append(i)

    def f(sel: set[int]) -> float:
        cov = 0.0
        for i in range(n):
            ci = sum(simmat[j][i] for j in sel)
            cov += claims[i].weight * min(ci, alpha * covC[i])
        div = 0.0
        for idxs in groups.values():
            tot = sum(claims[j].weight for j in idxs if j in sel)
            div += math.sqrt(tot)
        return cov + lam * div

    sel: set[int] = set()
    spent, order = 0.0, []
    fS = f(sel)
    while True:
        best, best_gain_rate, best_gain = None, 0.0, 0.0
        for i in range(n):
            if i in sel or spent + claims[i].cost() > B:
                continue
            g = f(sel | {i}) - fS
            r = g / claims[i].cost()
            if r > best_gain_rate:
                best, best_gain_rate, best_gain = i, r, g
        if best is None:
            break
        sel.add(best)
        order.append(best)
        spent += claims[best].cost()
        fS += best_gain
    # Lin & Bilmes 2010: compare with best single feasible element.
    singles = [i for i in range(n) if claims[i].cost() <= B]
    if singles:
        bi = max(singles, key=lambda i: f({i}))
        if f({bi}) > fS:
            sel, order, spent, fS = {bi}, [bi], claims[bi].cost(), f({bi})
    return {
        "budget_words": round(B, 1), "spent_words": round(spent, 1),
        "objective": round(fS, 3),
        "selected": [claims[i].cid for i in order],
        "selected_detail": [
            {"cid": claims[i].cid, "weight": claims[i].weight,
             "cost_words": round(claims[i].cost(), 1),
             "section": claims[i].section,
             "text": claims[i].text[:140]} for i in order],
        "left_out": [claims[i].cid for i in range(n) if i not in sel],
        "params": {"alpha": alpha, "lambda": lam, "utilization": utilization},
    }


def beats_quota(selection: dict, beats: int) -> list[list[str]]:
    """Round-robin the greedy order into per-beat MUST-COVER checklists.
    Greedy order == marginal-value order, so early beats get anchors."""
    q: list[list[str]] = [[] for _ in range(max(1, beats))]
    for k, cid in enumerate(selection["selected"]):
        q[k % len(q)].append(cid)
    return q


# ---------------------------------------------------------------------------
# 3. Attribution + evidence lint
# ---------------------------------------------------------------------------

_TURN_RE = re.compile(r"^([AB])\s*:\s*(.*)$")


@dataclass
class Turn:
    idx: int
    host: str
    text: str
    quants: set[str]
    idiom_quants: set[str]
    ids: set[str]
    tokens: set[str]


def parse_script(script: str) -> list[Turn]:
    turns = []
    for line in script.splitlines():
        m = _TURN_RE.match(line.strip())
        if not m:
            continue
        host, text = m.groups()
        q, idi = spoken_numeric_tokens(text, with_idioms=True)
        turns.append(Turn(len(turns), host, text, q, idi,
                          set(_ID_RE.findall(text)), content_tokens(text)))
    return turns


def _distinctive(c: Claim, all_claims: list[Claim]) -> set[str]:
    """Tokens that identify THIS claim (appear in <=30% of claims)."""
    df: dict[str, int] = {}
    for cl in all_claims:
        for t in cl.tokens:
            df[t] = df.get(t, 0) + 1
    cap = max(2, int(0.30 * len(all_claims)))
    return {t for t in c.tokens if df.get(t, 0) <= cap}


def attribute(turns: list[Turn], claims: list[Claim],
              jaccard_theta: float = 0.34,
              containment_theta: float = 0.60,
              distinctive_min: int = 3) -> dict[str, list[int]]:
    """Deterministic claim->turns alignment. A turn realizes a claim iff:
      (a) shares a numeric token AND >=1 distinctive content token, or
      (b) contains one of the claim's verbatim IDs or coined terms, or
      (c) token containment |T∩C|/|C| >= containment_theta (short claims), or
      (d) Jaccard(T, C) >= jaccard_theta, or
      (e) >= distinctive_min of the claim's DISTINCTIVE tokens (tokens that
          identify this claim within the register) appear in the turn —
          catches heavy paraphrase of long claims where (c)/(d) dilute.
    Thresholds are [ASSUMPTION]s validated on the demo episode; the report's
    calibration section shows their sensitivity."""
    dist = {c.cid: _distinctive(c, claims) for c in claims}
    hits: dict[str, list[int]] = {c.cid: [] for c in claims}
    for t in turns:
        for c in claims:
            ok = False
            if c.ids and (c.ids & t.ids):
                ok = True
            elif c.terms and any(term in t.text.lower() for term in c.terms):
                ok = True
            elif c.quants and (c.quants & t.quants) and (dist[c.cid] & t.tokens):
                ok = True
            elif c.tokens:
                inter = len(c.tokens & t.tokens)
                if inter and inter / len(c.tokens) >= containment_theta:
                    ok = True
                elif inter and inter / len(c.tokens | t.tokens) >= jaccard_theta:
                    ok = True
                elif len(dist[c.cid] & t.tokens) >= distinctive_min:
                    ok = True
            if ok:
                hits[c.cid].append(t.idx)
    return hits


def evidence_lint(script: str, claims: list[Claim],
                  selection: dict | None = None,
                  orphan_gate_min_len: int = 2) -> dict:
    """The evidence report + hard gates. Deterministic, replayable."""
    turns = parse_script(script)
    hits = attribute(turns, claims)
    realized = [cid for cid, h in hits.items() if h]
    total_w = sum(c.weight for c in claims) or 1.0
    real_w = sum(c.weight for c in claims if hits[c.cid])

    # positional-skew profile of the SOURCE (are we only covering the top?)
    quart = [0, 0, 0, 0]
    qtot = [0, 0, 0, 0]
    for k, c in enumerate(claims):
        qi = min(3, k * 4 // max(1, len(claims)))
        qtot[qi] += 1
        if hits[c.cid]:
            quart[qi] += 1
    skew = [round(quart[i] / qtot[i], 3) if qtot[i] else None for i in range(4)]

    # orphan quantities: spoken numbers with no home in ANY claim
    allq = set().union(*(c.quants for c in claims)) if claims else set()
    allq |= {q[:-1] for q in allq if q.endswith("%")}
    orphans = []
    for t in turns:
        for q in sorted(t.quants - allq):
            digits = q.replace("%", "").replace(".", "")
            idiom = q in t.idiom_quants
            gate = (len(digits) >= orphan_gate_min_len
                    or "." in q or "%" in q) and not idiom
            orphans.append({"turn": t.idx, "host": t.host, "token": q,
                            "idiom": idiom, "gated": gate})
    gated_orphans = [o for o in orphans if o["gated"]]

    # fabricated identifiers: IDs in script absent from register
    all_ids = set().union(*(c.ids for c in claims)) if claims else set()
    fab_ids = sorted({i for t in turns for i in t.ids} - all_ids)

    substantive = [t for t in turns if len(t.text.split()) >= 12]
    covered_turns = {i for h in hits.values() for i in h}
    unsupported = [t.idx for t in substantive if t.idx not in covered_turns]

    out = {
        "turns": len(turns),
        "claims_total": len(claims),
        "claims_realized": len(realized),
        "claim_coverage": round(len(realized) / max(1, len(claims)), 3),
        "weighted_claim_coverage": round(real_w / total_w, 3),
        "coverage_by_source_quartile": skew,
        "orphan_quants": orphans,
        "orphan_quants_gated": len(gated_orphans),
        "fabricated_ids": fab_ids,
        "substantive_turns": len(substantive),
        "unsupported_substantive_turns": len(unsupported),
        "unsupported_turn_rate": round(
            len(unsupported) / max(1, len(substantive)), 3),
        "gates": {
            "no_orphan_quants": ("PASS" if not gated_orphans else
                                 f"FAIL ({len(gated_orphans)})"),
            "no_fabricated_ids": ("PASS" if not fab_ids else
                                  f"FAIL ({len(fab_ids)})"),
        },
    }
    if selection:
        sel = set(selection["selected"])
        got = [cid for cid in sel if hits.get(cid)]
        out["planned_claims"] = len(sel)
        out["planned_realized"] = len(got)
        out["planned_coverage"] = round(len(got) / max(1, len(sel)), 3)
        out["planned_missing"] = sorted(sel - set(got))
        out["gates"]["planned_coverage_ge_0.85"] = (
            "PASS" if out["planned_coverage"] >= 0.85
            else f"FAIL ({out['planned_coverage']})")
    out["rtm"] = {cid: h for cid, h in hits.items() if h}
    return out


def rtm_markdown(lint: dict, claims: list[Claim]) -> str:
    by_id = {c.cid: c for c in claims}
    lines = ["| Claim | Turns | Text |", "|---|---|---|"]
    for cid in sorted(lint["rtm"], key=lambda x: (len(x), x)):
        c = by_id.get(cid)
        turns = ",".join(map(str, lint["rtm"][cid][:8]))
        more = "…" if len(lint["rtm"][cid]) > 8 else ""
        lines.append(f"| {cid} | {turns}{more} | {(c.text[:90] if c else '')} |")
    missing = [c.cid for c in claims if c.cid not in lint["rtm"]]
    lines.append("")
    lines.append(f"**Unrealized claims ({len(missing)}):** " + ", ".join(missing))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# NLI hook (optional, external): per-sentence grounded verification
# ---------------------------------------------------------------------------
# The gates above are lexical and catch omission + numeric/ID fabrication.
# Paraphrase-level contradiction needs an entailment verifier. Interface:
# provide a callable verify(doc: str, sentence: str) -> bool and pass it to
# nli_pass(); MiniCheck-class models (Tang, Laban & Durrett, EMNLP 2024)
# implement exactly this signature at document scale. Not bundled here
# (requires model weights); the seam is what the engine needs.

def nli_pass(turns: list[Turn], fact_sheet: str, verify) -> dict:
    flagged = []
    for t in turns:
        if len(t.text.split()) >= 12 and not verify(fact_sheet, t.text):
            flagged.append(t.idx)
    return {"nli_checked": True, "nli_flagged_turns": flagged,
            "nli_flag_rate": round(len(flagged) / max(1, len(turns)), 3)}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser(description="Grounded Coverage Contract")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p1 = sub.add_parser("plan")
    p1.add_argument("--facts", required=True)
    p1.add_argument("--minutes", type=int, required=True)
    p1.add_argument("--wpm", type=int, default=150)
    p1.add_argument("--beats", type=int, default=0)
    p1.add_argument("--json", default="")
    p2 = sub.add_parser("lint")
    p2.add_argument("--facts", required=True)
    p2.add_argument("--script", required=True)
    p2.add_argument("--plan-selection", default="")
    p2.add_argument("--json", default="")
    p3 = sub.add_parser("rtm")
    p3.add_argument("--facts", required=True)
    p3.add_argument("--script", required=True)
    a = ap.parse_args()

    claims = parse_fact_sheet(Path(a.facts).read_text())
    if a.cmd == "plan":
        sel = select_claims(claims, a.minutes * a.wpm)
        if a.beats:
            sel["beats_quota"] = beats_quota(sel, a.beats)
        out = json.dumps(sel, indent=2, ensure_ascii=False)
        Path(a.json).write_text(out) if a.json else print(out)
    elif a.cmd == "lint":
        selection = (json.loads(Path(a.plan_selection).read_text())
                     if a.plan_selection else None)
        lint = evidence_lint(Path(a.script).read_text(), claims, selection)
        slim = {k: v for k, v in lint.items() if k != "rtm"}
        out = json.dumps(slim, indent=2, ensure_ascii=False)
        Path(a.json).write_text(json.dumps(lint, indent=2, ensure_ascii=False)) \
            if a.json else None
        print(out)
        gates = lint["gates"]
        return 0 if all(v.startswith("PASS") for v in gates.values()) else 2
    else:
        lint = evidence_lint(Path(a.script).read_text(), claims)
        print(rtm_markdown(lint, claims))
    return 0


if __name__ == "__main__":
    sys.exit(main())
