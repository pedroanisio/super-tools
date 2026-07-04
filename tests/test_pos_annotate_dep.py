"""TDD for pos-annotate change-spec Part [PA]: emit token `dep`/`head` (A1) and
guarantee the dependency parser whenever tokens are emitted (A2).

These tests build synthetic spaCy ``Doc`` objects with hand-set heads/deps using
``spacy.blank("en")`` — no trained model download is required — so the tricky
whitespace-skipping address mapping is exercised deterministically.
"""

import importlib.util
import json
import sys
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
TOOL_MAIN = REPO / "tools" / "pos-annotate" / "main.py"

try:
    import spacy
    from spacy.tokens import Doc
    HAVE_SPACY = True
except Exception:  # pragma: no cover - environment guard
    HAVE_SPACY = False


def load_tool_module():
    spec = importlib.util.spec_from_file_location("pos_annotate_main", TOOL_MAIN)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def fresh_agg():
    return {"pos": Counter(), "tag": Counter(), "ent": Counter(),
            "np": Counter(), "unique": {}}


@unittest.skipUnless(HAVE_SPACY, "spaCy not importable")
class DepHeadEmissionTests(unittest.TestCase):
    """A1 — every token record carries `dep` (lowercased) and `head` (an address)."""

    @classmethod
    def setUpClass(cls):
        cls.mod = load_tool_module()
        cls.vocab = spacy.blank("en").vocab

    def make_doc(self, words, spaces, heads, deps):
        # pos/tag are required so the aggregate counters and `pos`/`tag` fields
        # populate; values are irrelevant to the dep/head assertions.
        pos = ["X"] * len(words)
        tags = ["XX"] * len(words)
        lemmas = list(words)
        return Doc(self.vocab, words=words, spaces=spaces, heads=heads,
                   deps=deps, pos=pos, tags=tags, lemmas=lemmas)

    def annotate(self, doc):
        para = {"address": "DOC/0001", "index": 1, "text": "".join(
            t.text_with_ws for t in doc)}
        return self.mod.annotate_paragraph(
            para, doc, separator="/", token_pad=None, include_tokens=True,
            do_entities=False, do_noun_phrases=False, agg=fresh_agg())

    def test_subject_object_root_carry_dep_and_head(self):
        # "Winston pushed the speakwrite aside ."
        words = ["Winston", "pushed", "the", "speakwrite", "aside", "."]
        spaces = [True, True, True, True, False, False]
        heads = [1, 1, 3, 1, 1, 1]  # pushed is its own head (ROOT)
        deps = ["nsubj", "ROOT", "det", "dobj", "advmod", "punct"]
        out = self.annotate(self.make_doc(words, spaces, heads, deps))
        by_text = {t["text"]: t for t in out["tokens"]}

        self.assertEqual(by_text["pushed"]["dep"], "root")
        self.assertEqual(by_text["pushed"]["head"], by_text["pushed"]["address"],
                         "ROOT head must point at itself")
        self.assertEqual(by_text["Winston"]["dep"], "nsubj")
        self.assertEqual(by_text["Winston"]["head"], by_text["pushed"]["address"])
        self.assertEqual(by_text["speakwrite"]["dep"], "dobj")
        self.assertEqual(by_text["speakwrite"]["head"], by_text["pushed"]["address"])

    def test_head_address_skips_whitespace_tokens(self):
        # A whitespace token sits between 'pushed' and 'object'. The address `seq`
        # must skip it, and 'object's head must still resolve to 'pushed' — the
        # off-by-whitespace bug the spec warns about.
        words = ["A", "pushed", "\n  ", "object", "."]
        spaces = [True, False, False, True, False]
        heads = [1, 1, 1, 1, 1]
        deps = ["nsubj", "ROOT", "dep", "dobj", "punct"]
        out = self.annotate(self.make_doc(words, spaces, heads, deps))

        texts = [t["text"] for t in out["tokens"]]
        self.assertNotIn("\n  ", texts, "whitespace token must not be emitted")
        self.assertEqual(len(out["tokens"]), 4)
        self.assertEqual(out["counts"]["tokens"], 4)

        by_text = {t["text"]: t for t in out["tokens"]}
        # contiguous numbering 1..4 with no gap left by the skipped space token
        self.assertEqual(by_text["A"]["address"], "DOC/0001/0001")
        self.assertEqual(by_text["pushed"]["address"], "DOC/0001/0002")
        self.assertEqual(by_text["object"]["address"], "DOC/0001/0003")
        self.assertEqual(by_text["."]["address"], "DOC/0001/0004")
        # head resolves across the skipped whitespace token, not off-by-one
        self.assertEqual(by_text["object"]["head"], by_text["pushed"]["address"])

    def test_every_head_resolves_to_an_emitted_address(self):
        words = ["Dogs", "and", "cats", "ran", "."]
        spaces = [True, True, True, False, False]
        heads = [3, 0, 0, 3, 3]
        deps = ["nsubj", "cc", "conj", "ROOT", "punct"]
        out = self.annotate(self.make_doc(words, spaces, heads, deps))
        addrs = {t["address"] for t in out["tokens"]}
        for t in out["tokens"]:
            self.assertIn(t["head"], addrs,
                          f"{t['text']!r} head {t['head']!r} is not a real address")


class ParserRequirementTests(unittest.TestCase):
    """A2 — the parser is mandatory whenever the per-token list is emitted."""

    @classmethod
    def setUpClass(cls):
        cls.mod = load_tool_module()

    def test_parser_required_logic(self):
        pr = self.mod.parser_required
        self.assertTrue(pr(include_tokens=True, do_noun_phrases=False),
                        "tokens carry dep/head -> parser required")
        self.assertTrue(pr(include_tokens=False, do_noun_phrases=True),
                        "noun phrases need the parser")
        self.assertTrue(pr(include_tokens=True, do_noun_phrases=True))
        self.assertFalse(pr(include_tokens=False, do_noun_phrases=False),
                         "neither tokens nor noun phrases -> parser optional")

    def test_main_exits_3_when_tokens_requested_but_parser_absent(self):
        envelope = {"ulid": "01TEST", "paragraphs": [
            {"address": "DOC/0001", "index": 1, "text": "Winston pushed it."}]}
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "env.json"
            src.write_text(json.dumps(envelope), encoding="utf-8")
            # A model whose pipeline has no parser; tokens are on by default.
            parserless = SimpleNamespace(pipe_names=["tok2vec", "tagger", "ner"])
            with mock.patch.object(self.mod, "load_model",
                                   return_value=parserless):
                rc = self.mod.main([str(src), "--no-noun-phrases"])
            self.assertEqual(rc, 3,
                             "tokens requested + no parser must fail loudly (exit 3)")

    def test_main_requests_parser_when_only_tokens_are_emitted(self):
        # --no-noun-phrases keeps tokens; load_model must still be asked for a parser.
        envelope = {"paragraphs": [
            {"address": "DOC/0001", "index": 1, "text": "Winston pushed it."}]}
        seen = {}

        def fake_load_model(name, *, need_parser):
            seen["need_parser"] = need_parser
            return SimpleNamespace(pipe_names=["tok2vec", "tagger"])  # no parser

        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "env.json"
            src.write_text(json.dumps(envelope), encoding="utf-8")
            with mock.patch.object(self.mod, "load_model", fake_load_model):
                self.mod.main([str(src), "--no-noun-phrases"])
        self.assertTrue(seen.get("need_parser"),
                        "load_model must be called with need_parser=True for tokens")


if __name__ == "__main__":
    unittest.main()
