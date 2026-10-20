#!/usr/bin/env python3
"""Offline self-tests; run from this folder with ../../.venv/bin/python test_claim_chain.py."""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

# Loading the real module must not leave bytecode in the checkout.
sys.dont_write_bytecode = True
TOOL = Path(__file__).resolve().parent
ROOT = TOOL.parent.parent
spec = importlib.util.spec_from_file_location("claim_chain_under_test", TOOL / "main.py")
M = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = M
spec.loader.exec_module(M)


def paragraph(text, noun_phrases=False):
    """Small annotation fixture with real character offsets and explicit POS tags."""
    verbs = {"sees": "see", "visits": "visit", "sends": "send", "walks": "walk"}
    tokens = []
    entities = []
    nps = []
    for match in re.finditer(r"\w+|[^\w\s]", text):
        word = match.group()
        low = word.lower()
        pos = ("VERB" if low in verbs else "ADP" if low == "into" else
               "PART" if low == "not" else "CCONJ" if low == "and" else "DET" if low == "the" else
               "PRON" if low == "she" else "PUNCT" if not word.isalnum() else
               "ADV" if low in {"however", "then"} else "NOUN")
        tokens.append(dict(text=word, lemma=verbs.get(low, low), pos=pos,
                           is_stop=pos in {"DET", "PART", "ADP"},
                           is_punct=pos == "PUNCT", start=match.start(), end=match.end(),
                           address=f"DOC/0/{len(tokens)}"))
        if word in {"Alice", "Bob"}:
            entities.append(dict(text=word, label="PERSON", start=match.start(), end=match.end()))
        if pos in {"NOUN", "PRON"}:
            nps.append(dict(text=word, start=match.start(), end=match.end(), root_pos=pos))
    p = dict(text=text, tokens=tokens, entities=entities)
    if noun_phrases:
        p["noun_phrases"] = nps
    return p


def document(*paras):
    return {"envelope": {"token_count": sum(len(p["tokens"]) for p in paras)},
            "annotation": {"paragraphs": list(paras)}}


def narrative():
    return document(paragraph("Alice sees Bob. However Bob visits Alice."),
                    paragraph("The crew walks into harbor.", True),
                    paragraph(""))


def claim(**kw):
    values = dict(id="C0001", para_idx=0, sent_idx=0, section="NARRATIVE",
                  subjects=["Alice"], verbs=["see"], objects=["Bob"])
    values.update(kw)
    return M.Claim(**values)


class ClaimChainTests(unittest.TestCase):
    def test_usage_status_before_side_effects(self):
        source = Path(__file__).resolve().with_name("main.py")
        with tempfile.TemporaryDirectory() as scratch:
            env = {**os.environ, "ST_VAR": scratch, "ST_RUN_ID": "usage-test"}
            cases = [['offline-input'] + ["--unknown-option"], []]
            for argv in cases:
                with self.subTest(argv=argv):
                    result = subprocess.run([sys.executable, "-S", str(source), *argv],
                                            input="", text=True, capture_output=True, env=env)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertEqual(result.stdout, "")
                    self.assertIn("error:", result.stderr)
                    self.assertEqual(list(Path(scratch).iterdir()), [])

    def test_exit_status_documents_usage_error(self):
        source = Path(__file__).resolve().with_name("main.py").read_text()
        block = source.split("# EXIT STATUS\n", 1)[1].split("# MANPAGE <<<", 1)[0]
        self.assertTrue("2  usage error (bad option, missing argument, invalid value)" in block,
                        "EXIT STATUS must document usage errors as 2")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.env = dict(PATH=os.defpath, HOME=str(self.base), TMPDIR=str(self.base),
                        ST_ROOT=str(self.base), ST_VAR=str(self.base / "var"),
                        ST_RUN_ID="fixed-test-run", NO_COLOR="1", PYTHONDONTWRITEBYTECODE="1")
        self.environment = patch.dict(os.environ, self.env, clear=True)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        # Fail fast if a future implementation starts using network transports.
        self.network = patch.object(socket.socket, "connect", side_effect=AssertionError("network forbidden"))
        self.network.start()
        self.addCleanup(self.network.stop)

    def write_doc(self, doc=None):
        path = self.base / "annotated.json"
        path.write_text(json.dumps(narrative() if doc is None else doc), encoding="utf-8")
        return path

    def invoke(self, *args):
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with patch.object(sys, "argv", ["claim-chain", *map(str, args)]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                M.main()
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def test_lexical_connectors_and_section_defaults(self):
        for text, expected in [("However Alice runs", "BUT"), ("Alice however runs", "BUT"),
                               ("Thus Alice runs", "THEREFORE"), ("Alice thus runs", "THEREFORE"),
                               ("Next Alice runs", "THEN"), ("Alice finally runs", "THEN"),
                               ("If Alice runs", "IF"), ("Alice or Bob", "OR"),
                               ("Also Alice runs", "AND")]:
            with self.subTest(text=text):
                self.assertEqual(M._infer_connector("SEQUENCE", text), expected)
        for section, expected in [("SEQUENCE", "THEN"), ("DISPUTED", "BUT"),
                                  ("UNCERTAIN", "OR"), ("unknown", "AND")]:
            self.assertEqual(M._infer_connector(section, "Alice runs"), expected)
        for text, expected in [("Chapter 1", "CHAPTER"), ("Part two", "PART"),
                               ("Alice said", "DIALOGUE"), ("She felt cold", "INTERIORITY"),
                               ("Morning arrives", "SETTING"), ("The ministry", "POLITICAL"),
                               ("Always ready", "GENERAL"), ("Alice runs", "NARRATIVE")]:
            self.assertEqual(M._infer_narrative_section(text), expected)
        self.assertEqual(M._detect_iande_section("  WHAT HAPPENED next"), "SEQUENCE")
        self.assertIsNone(M._detect_iande_section("ordinary prose"))

    def test_metadata_parsing_and_absence(self):
        self.assertEqual(M._parse_iande_tag("[Corroborated, 3 independent origins, conf 0.90]"),
                         ("corroborated", 3, .9))
        self.assertEqual(M._parse_iande_tag("[disputed]"), ("disputed", None, None))
        self.assertEqual(M._parse_iande_tag("plain"), (None, None, None))
        for raw, expected in [("plain", None), ("T0", "T0"), ("T0 + 2 hours and 5 minutes", "T0+2h5m"),
                              ("T0 + 7 minutes", "T0+7m"), ("T0 + 1 hour", "T0+1h")]:
            self.assertEqual(M._parse_temporal(raw), expected)

    def test_token_helpers_svo_noise_dedup_and_punctuation(self):
        p = paragraph("Alice Alice sees Bob Bob. Planet ebook visits Gutenberg.")
        self.assertEqual(M._extract_svo(p["tokens"]), (["Alice"], ["see", "visit"], []))
        self.assertEqual(M._extract_svo(paragraph("Alice sees Bob.")["tokens"]),
                         (["Alice"], ["see"], ["Bob"]))
        self.assertEqual(M._extract_svo(paragraph("Alice Bob")["tokens"]), (["Alice", "Bob"], [], []))
        for lemma in ["m", "'", "12", "ebook"]:
            self.assertFalse(M._is_content_verb(dict(pos="VERB", is_stop=False, lemma=lemma)))
        self.assertFalse(M._is_content_verb(dict(pos="AUX", is_stop=True, lemma="be")))
        self.assertTrue(M._is_content_verb(dict(pos="AUX", is_stop=False, lemma="have")))
        self.assertEqual(M._reconstruct_text(paragraph("(Alice sees Bob), yes!")["tokens"]),
                         "(Alice sees Bob), yes!")
        self.assertEqual(len(M._split_sentences(paragraph("Alice! Bob? crew")["tokens"])), 3)
        self.assertEqual(M._split_sentences([]), [])

    def test_mentions_normalization_overlap_pronouns_and_literals(self):
        p = paragraph("Alice sees Bob.", True)
        p["noun_phrases"] += [dict(text="the crew", start=30, end=38, root_pos="NOUN"),
                              dict(text="she", start=40, end=43, root_pos="PRON"),
                              dict(text="x", start=44, end=45),
                              dict(text="ebook", start=46, end=51)]
        p["entities"].append(dict(text="2020", start=60, end=64, label="DATE"))
        self.assertEqual(M._build_mentions(p), [
            dict(start=0, end=5, label="Alice", ner="PERSON", literal=False),
            dict(start=11, end=14, label="Bob", ner="PERSON", literal=False),
            dict(start=60, end=64, label="2020", ner="DATE", literal=True),
            dict(start=30, end=38, label="crew", ner=None, literal=False)])
        self.assertEqual(M._normalize_phrase('  the  "crew" '), "crew")
        self.assertEqual(M._normalize_phrase("the a"), "")
        self.assertTrue(M._is_pronominal("she", None))

    def test_triples_negation_adposition_entities_and_same_sentence(self):
        p = paragraph("However Alice not walks into harbor and visits Bob.", True)
        triples = M._extract_triples(p)
        self.assertEqual([(t["subject"], t["predicate"], t["object"], t["first_in_sent"])
                          for t in triples], [("Alice", "not walk into", "harbor", True),
                                              ("harbor", "visit", "Bob", False)])
        claims = M._claims_from_triples(p, 4, "NARRATIVE")
        self.assertEqual([(c.subjects, c.verbs, c.objects, c.connector) for c in claims],
                         [(["Alice"], ["not walk into"], ["harbor"], "BUT"),
                          (["harbor"], ["visit"], ["Bob"], "AND")])
        self.assertEqual(claims[0].entities, [dict(text="Alice", label="PERSON")])
        self.assertEqual(claims[1].entities, [dict(text="Bob", label="PERSON")])
        self.assertEqual(claims[0].address, "DOC/0/3")

    def test_triples_reject_missing_slots_literal_subjects_and_noise_verbs(self):
        self.assertEqual(M._extract_triples({}), [])
        for text in ["visits Bob.", "Alice visits.", "she visits Bob."]:
            self.assertEqual(M._extract_triples(paragraph(text, True)), [])
        p = paragraph("2020 visits Bob.", True)
        p["entities"].append(dict(text="2020", label="DATE", start=0, end=4))
        self.assertEqual(M._extract_triples(p), [])
        p = paragraph("Alice visits Bob.", True)
        p["tokens"][1]["lemma"] = "ebook"
        self.assertEqual(M._extract_triples(p), [])

    def test_sentence_rejection_and_entity_spans(self):
        for text in ["Alice", "a b", "ebook planet", "quickly slowly"]:
            p = paragraph(text)
            if text == "quickly slowly":
                for t in p["tokens"]:
                    t["pos"] = "ADV"
            self.assertIsNone(M._claim_from_sentence(p["tokens"], [], 0, 0, "NARRATIVE", 1))
        p = paragraph("Alice sees Bob.")
        c = M._claim_from_sentence(p["tokens"], p["entities"] + [
            dict(text="outside", label="ORG", start=100, end=107)], 2, 3, "NARRATIVE", 7)
        self.assertEqual((c.id, c.para_idx, c.sent_idx, c.subjects, c.verbs, c.objects),
                         ("C0007", 2, 3, ["Alice"], ["see"], ["Bob"]))
        self.assertEqual(c.entities, [dict(text="Alice", label="PERSON"), dict(text="Bob", label="PERSON")])

    def test_narrative_dispatch_filters_renumbering_and_boundaries(self):
        doc = narrative()
        cs = M.extract_claims(doc)
        self.assertEqual([(c.id, c.para_idx, c.sent_idx, c.connector) for c in cs],
                         [("C0001", 0, 0, "AND"), ("C0002", 0, 1, "→PARA"), ("C0003", 1, 0, "AND")])
        self.assertEqual((cs[2].subjects, cs[2].verbs, cs[2].objects),
                         (["crew"], ["walk into"], ["harbor"]))
        self.assertEqual([c.id for c in M.extract_claims(doc, 1)], ["C0001"])
        self.assertEqual(M.extract_claims(doc, 99), [])
        doc = document(paragraph("ebook planet. Alice sees Bob."), paragraph(""))
        self.assertEqual([(c.id, c.sent_idx) for c in M.extract_claims(doc)], [("C0001", 1)])

    def test_investigative_bullets_continuations_metadata_sections_and_noise(self):
        text = ("Page 1\nCase 22\nProfile: ignored\n" + "a" * 60 + "\n\n"
                "tiny\nContext\nAlice sees Bob.\nWhat happened\n"
                "• T0 Alice sees Bob [corroborated, 2 independent origins, conf 0.90]\n"
                "relA/cred2\n• T0 + 2 hours and 5 minutes Bob visits Alice.\n"
                "What remains disputed\n• Alice sees Bob [disputed]\n")
        cs = M.extract_claims(document(paragraph(text)))
        self.assertEqual([(c.id, c.section, c.connector) for c in cs],
                         [("C0001", "CONTEXT", "→SECTION"), ("C0002", "SEQUENCE", "THEN"),
                          ("C0003", "SEQUENCE", "→SECTION"), ("C0004", "DISPUTED", "BUT")])
        self.assertEqual((cs[1].confidence, cs[1].corroboration, cs[1].origins,
                          cs[1].evidence, cs[1].temporal), (.9, "corroborated", 2, ["relA/cred2"], "T0"))
        self.assertEqual(cs[2].temporal, "T0+2h5m")
        self.assertEqual(cs[3].corroboration, "disputed")
        self.assertEqual(cs[0].subjects, ["Alice"])
        self.assertEqual(M.extract_claims(document(paragraph(""))), [])
        # --para is documented as narrative-only.
        self.assertEqual(M.extract_claims(document(paragraph(text)), 999), cs)

    def test_render_text_exact_unicode_metadata_and_empty_slots(self):
        c = claim(confidence=.9, corroboration="corroborated", entities=[dict(text="Alice", label="PERSON")])
        self.assertEqual(M.render_text([c]), "\n" + "═" * 70 + "\n  § NARRATIVE  (para 0)\n" +
                         "═" * 70 + "\n\n[C0001] [conf=0.90] [corroborated] [Alice] —see→ [Bob]  «PERSON:Alice»\n")
        self.assertEqual(M.render_text([]), "")
        self.assertIn("[—] ——→ [—]", M.render_text([claim(subjects=[], verbs=[], objects=[])]))

    def test_render_chain_exact_and_all_connector_arrows(self):
        c = claim(temporal="T0", confidence=.9, corroboration="corroborated", origins=2,
                  entities=[dict(text="Alice", label="PERSON")])
        self.assertEqual(M.render_chain([c]), "CLAIM CHAIN\n" + "=" * 70 + "\n\n" +
                         "┌─ § NARRATIVE  (para 0) " + "─" * 41 + "\n" +
                         "│ C0001: [Alice] —see→ [Bob]  [T0, conf=0.90, corroborated, n=2]  «PERSON:Alice»\n" +
                         "└" + "─" * 69)
        for conn, arrow in [("THEN", "THEN"), ("AND", "AND"), ("BUT", "BUT (contrast)"),
                            ("OR", "OR (alternative)"), ("THEREFORE", "THEREFORE"),
                            ("IF", "IF (conditional)"), ("→PARA", "─── paragraph boundary ───"),
                            ("→SECTION", "─── section boundary ─────"), ("CUSTOM", "CUSTOM")]:
            self.assertIn("│        ↓ " + arrow + "\n", M.render_chain([claim(connector=conn), claim(section="OTHER")]))
        self.assertIn("[—] ——→ [—]", M.render_chain([claim(subjects=[], verbs=[], objects=[])]))
        self.assertEqual(M.render_chain([]), "CLAIM CHAIN\n" + "=" * 70 + "\n\n└" + "─" * 69)

    def test_render_json_exact_fields_and_unicode(self):
        expected = dict(id="C0001", para_idx=0, sent_idx=0, section="NARRATIVE", subjects=["Alíce"],
                        verbs=["see"], objects=["Bob"], entities=[], connector="AND", address=None,
                        confidence=None, corroboration=None, origins=None, evidence=[], temporal=None)
        self.assertEqual(M.render_json([claim(subjects=["Alíce"])]),
                         json.dumps([expected], indent=2, ensure_ascii=False))
        self.assertEqual(M.render_json([]), "[]")

    def test_render_rdf_exact_provenance_escaping_and_incomplete_skip(self):
        prefixes = ("@prefix kb: <https://faz.ai/kb/> .\n@prefix prop: <https://faz.ai/kb/prop/> .\n"
                    "@prefix doc: <https://faz.ai/kb/doc/> .\n@prefix stmt: <https://faz.ai/kb/stmt/> .\n"
                    "@prefix cc: <https://faz.ai/cc/> .\n"
                    "@prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> .\n"
                    "@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .\n"
                    "@prefix prov: <http://www.w3.org/ns/prov#> .\n"
                    "@prefix skos: <http://www.w3.org/2004/02/skos/core#> .\n\n")
        expected = (prefixes + "stmt:doc_2_3 a rdf:Statement ;\n    rdf:subject kb:alice ;\n"
                    "    rdf:predicate prop:see ;\n    rdf:object kb:bob ;\n    prop:seq 1 ;\n"
                    '    cc:connector "AND" ;\n    cc:section "NARRATIVE" ;\n'
                    '    prop:occursAt "DOC/2/3" ;\n    prov:wasDerivedFrom doc:doc_2 .\n\n'
                    'kb:alice a skos:Concept ; rdfs:label "Alice" .\n'
                    'kb:bob a skos:Concept ; rdfs:label "Bob" .\n')
        self.assertEqual(M.render_rdf([claim(address="DOC/2/3"), claim(subjects=[])]), expected)
        fallback = M.render_rdf([claim(), claim(id="C0002", address="short")])
        self.assertIn("stmt:c0001 a rdf:Statement ;", fallback)
        self.assertIn('prop:occursAt "short" .', fallback)
        self.assertNotIn("prov:wasDerivedFrom doc:", fallback)
        self.assertEqual(M._slug(" !!! "), "_blank")
        self.assertEqual(M._ttl_str('a\\b"c\n\t\r'), '"a\\\\b\\"c\\n\\t"')
        self.assertEqual(M.render_rdf([]), prefixes)

    def test_main_modes_default_combination_and_diagnostics(self):
        path = self.write_doc()
        cs = M.extract_claims(narrative())
        diag = "[claim_chain] fixture=annotated.json  mode=narrative  paragraphs=3  tokens=15\n[claim_chain] extracted 3 claims\n"
        for flags, expected in [([], M.render_chain(cs)), (["--chain"], M.render_chain(cs)),
                                (["--text"], M.render_text(cs)), (["--json"], M.render_json(cs)),
                                (["--rdf"], M.render_rdf(cs)),
                                (["--text", "--json"], M.render_text(cs) + "\n\n" + M.render_json(cs)),
                                (["--all"], "\n\n".join(f(cs) for f in [M.render_chain, M.render_text, M.render_json, M.render_rdf]))]:
            with self.subTest(flags=flags):
                self.assertEqual(self.invoke(path, *flags), (0, expected + "\n", diag))

    def test_main_filters_limit_and_output_file(self):
        path = self.write_doc()
        for limit, count in [("1", 1), ("2", 2), ("20", 3)]:
            code, out, err = self.invoke(path, "--json", "--limit", limit)
            self.assertEqual(code, 0)
            self.assertEqual(len(json.loads(out)), count)
            self.assertTrue(err.endswith(f"[claim_chain] extracted {count} claims\n"))
        outpath = self.base / "résultat.txt"
        code, out, err = self.invoke(path, "--json", "--para", 1, "--out", outpath)
        self.assertEqual((code, out), (0, ""))
        self.assertEqual(json.loads(outpath.read_text(encoding="utf-8")),
                         json.loads(M.render_json(M.extract_claims(narrative(), 1))))
        self.assertEqual(err, "[claim_chain] fixture=annotated.json  mode=narrative  paragraphs=3  tokens=15\n"
                         f"[claim_chain] extracted 1 claims\n[claim_chain] written → {outpath}\n")
        self.assertEqual(self.invoke(path, "--json", "--para", 99)[1], "[]\n")

    def test_main_investigative_empty_and_missing_envelope(self):
        doc = document(paragraph("Alice sees Bob."))
        del doc["envelope"]
        path = self.write_doc(doc)
        code, out, err = self.invoke(path, "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)[0]["subjects"], ["Alice"])
        self.assertEqual(err, "[claim_chain] fixture=annotated.json  mode=iande  paragraphs=1  tokens=?\n"
                         "[claim_chain] extracted 1 claims\n")
        path = self.write_doc(document(paragraph("")))
        self.assertEqual(self.invoke(path, "--json")[1], "[]\n")

    def test_main_help_and_argument_errors(self):
        code, out, err = self.invoke("--help")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("Reconstruct pos-annotate annotated.json as logic-bound claim chains.", out)
        for flags, message in [([], "the following arguments are required: input"),
                               (["x", "--bogus"], "unrecognized arguments: --bogus"),
                               (["x", "--para", "oops"], "argument --para: invalid int value: 'oops'"),
                               (["x", "--limit", "oops"], "argument --limit: invalid int value: 'oops'"),
                               (["x", "--limit", "0"], "argument --limit: must be a positive integer (got: 0)"),
                               (["x", "--limit", "-1"], "argument --limit: must be a positive integer (got: -1)"),
                               (["x", "--out"], "argument --out: expected one argument")]:
            with self.subTest(flags=flags):
                code, out, err = self.invoke(*flags)
                self.assertEqual((code, out), (2, ""))
                self.assertTrue(err.startswith("usage: claim-chain "))
                self.assertEqual(err.splitlines()[-1], "claim-chain: error: " + message)

    def test_main_missing_file_and_malformed_input_errors(self):
        path = self.base / "missing.json"
        self.assertEqual(self.invoke(path), (1, "", f"Error: file not found: {path}\n"))
        path.write_text("{", encoding="utf-8")
        with self.assertRaisesRegex(json.JSONDecodeError, "Expecting property name enclosed in double quotes"):
            self.invoke(path)
        path.write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(KeyError, "annotation"):
            self.invoke(path)
        self.write_doc(document())
        with self.assertRaises(IndexError):
            self.invoke(self.base / "annotated.json")
        with self.assertRaises(IsADirectoryError):
            self.invoke(self.base)
        path = self.write_doc()
        with self.assertRaises(FileNotFoundError):
            self.invoke(path, "--out", self.base / "absent" / "out.txt")

    def launcher(self, *args, fail=False):
        fakebin = self.base / "fakebin"
        fakebin.mkdir(exist_ok=True)
        log = self.base / "argv.json"
        # The launcher's sole language-runtime command is recorded, then forwarded
        # to the real interpreter. Help must never invoke it.
        shim = fakebin / "python3"
        shim.write_text(f"#!{sys.executable}\nimport json, os, sys\n"
                        "with open(os.environ['ARGV_LOG'], 'w') as f: json.dump(sys.argv[1:], f)\n" +
                        ("print('fake runtime failed', file=sys.stderr)\nsys.exit(23)\n" if fail else
                         f"os.execv({sys.executable!r}, [{sys.executable!r}, *sys.argv[1:]])\n"), encoding="utf-8")
        shim.chmod(0o755)
        env = dict(self.env, PATH=str(fakebin) + os.pathsep + os.defpath, ARGV_LOG=str(log))
        proc = subprocess.run([str(ROOT / "bin" / "claim-chain"), *map(str, args)],
                              cwd=self.base, env=env, capture_output=True, text=True, timeout=10)
        recorded = json.loads(log.read_text()) if log.exists() else None
        return proc, recorded

    def test_launcher_help_is_real_manpage_without_runtime(self):
        proc, recorded = self.launcher("--help", fail=True)
        self.assertEqual((proc.returncode, proc.stderr, recorded), (0, "", None))
        source = (TOOL / "main.py").read_text(encoding="utf-8")
        block = source.split("# MANPAGE >>>\n", 1)[1].split("# MANPAGE <<<", 1)[0]
        self.assertEqual(proc.stdout, "\n".join(re.sub(r"^# ?", "", line) for line in block.splitlines()) + "\n")

    def test_launcher_missing_input_exit_and_exact_runtime_argv(self):
        path = self.base / "missing.json"
        proc, recorded = self.launcher(path, "--json")
        self.assertEqual(recorded, [str(TOOL / "main.py"), str(path), "--json"])
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr),
                         (1, "", f"Error: file not found: {path}\n"))

    def test_launcher_runtime_failure_and_success(self):
        proc, recorded = self.launcher("input.json", fail=True)
        self.assertEqual(recorded, [str(TOOL / "main.py"), "input.json"])
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (23, "", "fake runtime failed\n"))
        path = self.write_doc()
        proc, recorded = self.launcher(path, "--json", "--limit", "1")
        self.assertEqual(recorded, [str(TOOL / "main.py"), str(path), "--json", "--limit", "1"])
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(json.loads(proc.stdout)[0]["subjects"], ["Alice"])
        self.assertEqual(proc.stderr, "[claim_chain] fixture=annotated.json  mode=narrative  paragraphs=3  tokens=15\n"
                         "[claim_chain] extracted 1 claims\n")


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(ClaimChainTests)
    result = unittest.TextTestRunner(verbosity=2, stream=sys.stdout).run(suite)
    failed = {getattr(test, "test_case", test).id()
              for test, _ in result.failures + result.errors}
    passed = result.testsRun - len(failed) - len(result.skipped)
    print(f"{passed}/{result.testsRun} passed")
    sys.exit(0 if result.wasSuccessful() else 1)
