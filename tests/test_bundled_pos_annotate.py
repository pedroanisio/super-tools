"""TDD for the new `bundled-pos-annotate` tool: a fan-in annotator that takes many
doc-envelopes (like lexicon-bundle's inputs), annotates them with the dep/head
pipeline, and emits ONE merged annotated document spanning all sources.

Pure-function tests need no spaCy; one end-to-end test runs the real model and is
skipped when no parser-bearing model is installed.
"""

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TOOL_MAIN = REPO / "tools" / "bundled-pos-annotate" / "main.py"


def load_tool_module():
    spec = importlib.util.spec_from_file_location("bundled_pos_annotate_main", TOOL_MAIN)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def model_available(name="en_core_web_sm"):
    return importlib.util.find_spec(name) is not None


MOD = load_tool_module()


def envelope(ulid, *texts):
    return {"ulid": ulid, "paragraphs": [
        {"address": f"{ulid}/{i:04d}", "index": i, "text": t}
        for i, t in enumerate(texts, start=1)]}


class ParagraphExtractionTests(unittest.TestCase):
    def test_from_doc_envelope(self):
        doc = envelope("U1", "Hello world.")
        paras, meta = MOD.paragraphs_of(doc)
        self.assertEqual([p["text"] for p in paras], ["Hello world."])
        self.assertEqual(paras[0]["address"], "U1/0001")
        self.assertEqual(meta["envelope_ulid"], "U1")
        self.assertEqual(meta["paragraph_count"], 1)

    def test_from_pos_annotate_output(self):
        # a previously-annotated doc still carries paragraph text; re-extract it
        doc = {"envelope": {"ulid": "U2"},
               "annotation": {"paragraphs": [
                   {"address": "U2/0001", "index": 1, "text": "Yo there."}]}}
        paras, meta = MOD.paragraphs_of(doc)
        self.assertEqual([p["text"] for p in paras], ["Yo there."])
        self.assertEqual(meta["envelope_ulid"], "U2")


class CollectInputsTests(unittest.TestCase):
    def test_merges_and_tags_each_source(self):
        with tempfile.TemporaryDirectory() as d:
            f1 = Path(d) / "a.json"
            f2 = Path(d) / "b.json"
            f1.write_text(json.dumps(envelope("UA", "First.", "Second.")))
            f2.write_text(json.dumps(envelope("UB", "Third.")))
            paras, sources = MOD.collect_inputs([str(f1), str(f2)])
        self.assertEqual(len(paras), 3)                       # 2 + 1 paragraphs
        self.assertEqual([s["source_id"] for s in sources], [0, 1])
        self.assertEqual([s["envelope_ulid"] for s in sources], ["UA", "UB"])
        self.assertEqual([s["paragraph_count"] for s in sources], [2, 1])
        # paragraph addresses keep their source ULID -> still globally unique
        self.assertTrue(any(p["address"].startswith("UA/") for p in paras))
        self.assertTrue(any(p["address"].startswith("UB/") for p in paras))

    def test_dedupes_sources_by_envelope_ulid(self):
        # same envelope supplied twice (e.g. a bundle plus one of its sources, or
        # overlapping bundles) must be included once — idempotent, no colliding
        # addresses or double-counted paragraphs.
        with tempfile.TemporaryDirectory() as d:
            f1 = Path(d) / "a.json"
            f2 = Path(d) / "a_copy.json"   # different file, SAME envelope ULID
            f1.write_text(json.dumps(envelope("UDUP", "One.", "Two.")))
            f2.write_text(json.dumps(envelope("UDUP", "One.", "Two.")))
            paras, sources = MOD.collect_inputs([str(f1), str(f2)])
        self.assertEqual(len(sources), 1)
        self.assertEqual(len(paras), 2)

    def test_skips_bad_input_without_crashing(self):
        with tempfile.TemporaryDirectory() as d:
            good = Path(d) / "good.json"
            bad = Path(d) / "bad.json"
            good.write_text(json.dumps(envelope("UG", "Ok.")))
            bad.write_text("{not json")
            paras, sources = MOD.collect_inputs([str(bad), str(good)])
        self.assertEqual(len(sources), 1)
        self.assertEqual(sources[0]["envelope_ulid"], "UG")


def lexicon_bundle(sources_paths):
    """A minimal lexicon-bundle doc referencing sources by path."""
    return {
        "tool": "lexicon-bundle",
        "sources": [{"source_id": i, "path": p, "envelope_ulid": f"U{i}"}
                    for i, p in enumerate(sources_paths)],
        "lexicon": [{"token": "x", "provenance": []}],
    }


class BundleExpansionTests(unittest.TestCase):
    def test_is_lexicon_bundle_detection(self):
        self.assertTrue(MOD.is_lexicon_bundle(lexicon_bundle(["a.json"])))
        self.assertFalse(MOD.is_lexicon_bundle(envelope("U1", "Hi.")))
        # our own merged output (has annotation) is not a lexicon bundle
        self.assertFalse(MOD.is_lexicon_bundle(
            {"tool": "bundled-pos-annotate", "sources": [], "annotation": {}}))

    def test_collect_inputs_expands_a_bundle_to_its_sources(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "src1.json").write_text(json.dumps(envelope("UX", "One.")))
            (Path(d) / "src2.json").write_text(json.dumps(envelope("UY", "Two.", "Three.")))
            # bundle references sources by BASENAME, living in the same dir
            bundle = Path(d) / "bundle.json"
            bundle.write_text(json.dumps(lexicon_bundle(["src1.json", "src2.json"])))
            paras, sources = MOD.collect_inputs([str(bundle)])
        self.assertEqual(len(paras), 3)               # 1 + 2 paragraphs
        self.assertEqual({s["envelope_ulid"] for s in sources}, {"UX", "UY"})

    def test_bundle_with_unresolvable_source_warns_and_skips(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "present.json").write_text(json.dumps(envelope("UP", "Here.")))
            bundle = Path(d) / "bundle.json"
            bundle.write_text(json.dumps(
                lexicon_bundle(["present.json", "missing.json"])))
            paras, sources = MOD.collect_inputs([str(bundle)])
        self.assertEqual(len(sources), 1)
        self.assertEqual(sources[0]["envelope_ulid"], "UP")


class MergedDocumentTests(unittest.TestCase):
    def test_shape(self):
        analysis = {
            "annotation_counts": {"paragraphs": 2, "tokens": 5},
            "pos_counts": {}, "tag_counts": {}, "entity_counts": {},
            "unique_entities": {}, "top_noun_phrases": [], "legend": {},
            "paragraphs": [{"address": "UA/0001"}, {"address": "UB/0001"}],
        }
        sources = [{"source_id": 0, "path": "a.json", "envelope_ulid": "UA",
                    "paragraph_count": 1}]
        model_meta = {"name": "en_core_web_sm"}
        doc = MOD.build_merged_document(sources, analysis, model_meta)
        self.assertEqual(doc["tool"], "bundled-pos-annotate")
        self.assertIn("run_id", doc)
        self.assertEqual(doc["sources"], sources)
        self.assertEqual(doc["model"], model_meta)
        self.assertIn("annotation", doc)
        self.assertEqual(len(doc["annotation"]["paragraphs"]), 2)
        # merged doc spans many sources -> no single passthrough envelope
        self.assertNotIn("envelope", doc)


class ResolvePathTests(unittest.TestCase):
    def test_dir_resolves_to_annotated_json(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "annotated.json").write_text("{}")
            self.assertEqual(MOD.resolve_path(d), Path(d) / "annotated.json")

    def test_missing_raises(self):
        with self.assertRaises(FileNotFoundError):
            MOD.resolve_path("/no/such/path.json")


@unittest.skipUnless(model_available(), "en_core_web_sm not installed")
class EndToEndTests(unittest.TestCase):
    def test_merges_two_envelopes_with_dep_head(self):
        with tempfile.TemporaryDirectory() as d:
            f1 = Path(d) / "e1.json"
            f2 = Path(d) / "e2.json"
            f1.write_text(json.dumps(envelope("01AAA", "Winston pushed the door.")))
            f2.write_text(json.dumps(envelope("01BBB", "The Party edited records.")))
            out = Path(d) / "out"
            rc = MOD.main([str(f1), str(f2), "--model", "en_core_web_sm",
                           "-o", str(out)])
            self.assertEqual(rc, 0)
            doc = json.loads((out / "annotated.json").read_text())
        paras = doc["annotation"]["paragraphs"]
        self.assertEqual(len(paras), 2)
        addrs = {p["address"] for p in paras}
        self.assertEqual(addrs, {"01AAA/0001", "01BBB/0001"})
        self.assertEqual(len(doc["sources"]), 2)
        # every token carries dep + head (the [PA] contract this tool depends on)
        for p in paras:
            for t in p["tokens"]:
                self.assertIn("dep", t)
                self.assertIn("head", t)

    def test_output_consumable_by_pos_to_rdf(self):
        pr_spec = importlib.util.spec_from_file_location(
            "p2r", REPO / "tools" / "pos-to-rdf" / "main.py")
        p2r = importlib.util.module_from_spec(pr_spec)
        pr_spec.loader.exec_module(p2r)
        with tempfile.TemporaryDirectory() as d:
            f1 = Path(d) / "e1.json"
            f1.write_text(json.dumps(envelope("01AAA", "The Party edited the records.")))
            out = Path(d) / "out"
            MOD.main([str(f1), "--model", "en_core_web_sm", "-o", str(out)])
            doc = json.loads((out / "annotated.json").read_text())
        # pos-to-rdf reads doc["annotation"]["paragraphs"] with dep/head -> triples
        triples = []
        for para in doc["annotation"]["paragraphs"]:
            triples += p2r.extract_triples(para, entities_only=False, min_len=2)
        self.assertTrue(triples, "merged annotation must yield triples in pos-to-rdf")


if __name__ == "__main__":
    unittest.main()
