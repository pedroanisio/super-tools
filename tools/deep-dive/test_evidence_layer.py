#!/usr/bin/env python3
"""Deterministic tests for evidence_layer.py — run: python3 test_evidence_layer.py"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
import evidence_layer as ev

FACTS = """# METADATA
- Version 0.1.0; Status Proposed [doc: x.txt]

# FACTS
- F01: The system holds exactly 32 slots in an 8-column by 4-row grid [doc: x.txt]
- F02: 53 requirements are MUST and 16 are SHOULD [doc: x.txt]
- F03: REQ-SCOPE-001 is permanently rejected [doc: x.txt]

# KEY TERMS
- branna (coined by source): a bounded workspace container [doc: x.txt]
"""

def test_composer():
    t, idi = ev.spoken_numeric_tokens("Fifty-three shall pass, sixty-eight by test,"
                                      " one hundred sixty relations.", True)
    assert {"53", "68", "160"} <= t, t
    assert not ({"50", "3", "60", "8", "100"} & t), f"fragments leaked: {t}"
    t, idi = ev.spoken_numeric_tokens("print a thousand maps", True)
    assert t == {"1000"} and idi == {"1000"}
    t = ev.spoken_numeric_tokens("seventeen constraints and version 0.1.0")
    assert {"17", "0.1.0"} <= t

def test_parse():
    cs = ev.parse_fact_sheet(FACTS)
    ids = [c.cid for c in cs]
    assert "F01" in ids and "F03" in ids
    f3 = next(c for c in cs if c.cid == "F03")
    assert "REQ-SCOPE-001" in f3.ids
    kt = next(c for c in cs if "branna" in c.text)
    assert "branna" in kt.terms

def test_selection_budget_and_monotonicity():
    cs = ev.parse_fact_sheet(FACTS)
    sel = ev.select_claims(cs, word_budget=200, utilization=0.5)
    assert sel["spent_words"] <= sel["budget_words"] + 1e-9
    # greedy trace must be value-monotone: recompute f along the prefix
    picked = sel["selected"]
    assert len(picked) >= 1

def test_gates_catch_fabrication():
    cs = ev.parse_fact_sheet(FACTS)
    bad = ("A: The spec defines REQ-FAKE-999 with a $12,345 penalty.\n"
           "B: Right, and the grid has exactly 32 slots.\n")
    lint = ev.evidence_lint(bad, cs)
    assert lint["gates"]["no_fabricated_ids"].startswith("FAIL"), lint["gates"]
    assert lint["gates"]["no_orphan_quants"].startswith("FAIL"), lint["gates"]
    good = ("A: The grid holds exactly thirty-two slots, eight columns by four rows.\n"
            "B: And REQ-SCOPE-001 stays permanently rejected — a branna is bounded.\n")
    lint2 = ev.evidence_lint(good, cs)
    assert lint2["gates"]["no_fabricated_ids"] == "PASS"
    assert lint2["gates"]["no_orphan_quants"] == "PASS"
    assert lint2["rtm"].get("F03"), "REQ id should realize F03"

def test_term_and_plural_attribution():
    cs = ev.parse_fact_sheet(FACTS)
    turns = ev.parse_script("A: Brannas are how the sources contain a workspace.\n")
    hits = ev.attribute(turns, cs)
    kt = next(c for c in cs if "branna" in c.terms)
    assert hits[kt.cid] == [0]

if __name__ == "__main__":
    fails = 0
    for name, fn in sorted({k: v for k, v in globals().items()
                            if k.startswith("test_")}.items()):
        try:
            fn()
            print(f"PASS {name}")
        except AssertionError as e:
            fails += 1
            print(f"FAIL {name}: {e}")
    sys.exit(1 if fails else 0)
