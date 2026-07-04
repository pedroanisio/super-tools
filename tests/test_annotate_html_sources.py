"""TDD: annotate-html should render a bundled-pos-annotate document (which carries
a `sources` manifest instead of a single `envelope`) with a meaningful title and a
source-count provenance line, not a blank envelope and a generic 'document' title.
"""

import importlib.util
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TOOL_MAIN = REPO / "tools" / "annotate-html" / "main.py"


def load_tool_module():
    spec = importlib.util.spec_from_file_location("annotate_html_main", TOOL_MAIN)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MOD = load_tool_module()


def annotation_block(*addresses):
    return {
        "annotation": {
            "annotation_counts": {"tokens": 0, "entities": 0,
                                  "unique_entities": 0, "noun_phrases": 0},
            "pos_counts": {}, "tag_counts": {}, "entity_counts": {},
            "unique_entities": {}, "top_noun_phrases": [],
            "legend": {"pos": {}, "tag": {}, "entity": {}},
            "paragraphs": [{"text": "Hi.", "tokens": [], "index": i + 1,
                            "address": a} for i, a in enumerate(addresses)],
        }
    }


class SourceDescriptorTests(unittest.TestCase):
    def test_bundle_manifest(self):
        data = {"sources": [{"envelope_ulid": "U1"}, {"envelope_ulid": "U2"}],
                **annotation_block("U1/0001", "U2/0001")}
        d = MOD.source_descriptor(data)
        self.assertTrue(d["is_bundle"])
        self.assertEqual(d["count"], 2)
        self.assertEqual(d["title"], "2 sources")
        self.assertEqual(d["ulids"], ["U1", "U2"])

    def test_single_envelope(self):
        data = {"envelope": {"ulid": "E1"}, "source": {"path": "/x/a.json"},
                **annotation_block("E1/0001")}
        d = MOD.source_descriptor(data)
        self.assertFalse(d["is_bundle"])
        self.assertEqual(d["title"], "/x/a.json")
        self.assertEqual(d["ulids"], ["E1"])

    def test_single_no_envelope_defaults(self):
        d = MOD.source_descriptor(annotation_block("x/0001"))
        self.assertFalse(d["is_bundle"])
        self.assertEqual(d["title"], "document")
        self.assertEqual(d["ulids"], [])


class BuildHtmlProvenanceTests(unittest.TestCase):
    def test_bundle_title_and_header(self):
        data = {"sources": [{"envelope_ulid": "U1"}, {"envelope_ulid": "U2"}],
                "model": {"name": "en_core_web_sm"},
                **annotation_block("U1/0001", "U2/0001")}
        html = MOD.build_html(data)
        self.assertIn("2 sources", html)
        # no blank "envelope <code></code>" artifact for a multi-source doc
        self.assertNotIn("envelope <code></code>", html)

    def test_single_envelope_header_unchanged(self):
        data = {"envelope": {"ulid": "E1"}, "source": {"path": "/x/a.json"},
                "model": {"name": "en_core_web_sm"},
                **annotation_block("E1/0001")}
        html = MOD.build_html(data)
        self.assertIn("envelope", html)
        self.assertIn("E1", html)
        self.assertIn("/x/a.json", html)


if __name__ == "__main__":
    unittest.main()
