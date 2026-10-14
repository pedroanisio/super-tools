#!/usr/bin/env python3
"""Self-test for the model-output boundary of rdf-article-pdf.

Every model reply here is handwritten and fed through a fake client: nothing
touches the network or a real model. The suite checks that a valid article
parses into the typed `Article`, and that malformed JSON, incomplete objects,
unknown fields, wrong types, out-of-range counts, adversarial values and
unusable replies (refusal, truncation, no text) each raise `ArticleInvalid`
with a problem naming the defect. It needs only the standard library.

Run: python3 test_article.py   (prints "N/M passed"; exit status 1 on failure)
"""

from __future__ import annotations

import contextlib
import copy
import io
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))

import article as A  # noqa: E402


SENTENCE = "The match turned on small details that only the patient side could exploit."


def prose(words: int) -> str:
    """Body text of exactly `words` words, in paragraphs of up to 70 words."""
    pool = SENTENCE.split() * (words // len(SENTENCE.split()) + 1)
    w = pool[:words]
    return "\n\n".join(" ".join(w[i:i + 70]) for i in range(0, len(w), 70))


def with_words(d: dict, words: int) -> dict:
    """`d` with its section bodies holding `words` words in total."""
    first = words // 2
    d["sections"][0]["body"] = prose(first)
    d["sections"][1]["body"] = prose(words - first)
    return d


def valid() -> dict:
    return with_words({
        "kicker": "Football",
        "headline": "Late winner settles the derby",
        "standfirst": "A stoppage-time header decided a tense afternoon.",
        "byline": "By Ana Costa",
        "dateline": "LISBON, 3 May",
        "sections": [
            {"heading": "A tight opening",
             "body": "The first half was cagey.\n\nNeither side found rhythm."},
            {"heading": "The decisive moment",
             "body": "In the 93rd minute the captain rose highest."},
        ],
        "key_facts": [
            {"label": "Final score", "value": "2-1"},
            {"label": "Winning goal", "value": "93rd minute"},
            {"label": "Venue", "value": "Estadio da Luz"},
            {"label": "Attendance", "value": "61,000"},
            {"label": "Red cards", "value": "One"},
        ],
        "timeline": [
            {"marker": "12'", "event": "Home side open the scoring."},
            {"marker": "38'", "event": "Visitors equalise from a corner."},
            {"marker": "61'", "event": "A red card reduces the visitors to ten."},
            {"marker": "88'", "event": "A penalty appeal is waved away."},
            {"marker": "90+3'", "event": "The captain heads the winner."},
        ],
        "pull_quote": {"text": "We never stopped believing.",
                       "attribution": "Home captain"},
    }, 800)


def block(kind: str, text: str = ""):
    return SimpleNamespace(type=kind, text=text)


class FakeMessages:
    def __init__(self, content, stop_reason):
        self.content, self.stop_reason, self.calls = content, stop_reason, []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(content=self.content, stop_reason=self.stop_reason)


class FakeClient:
    def __init__(self, text=None, *, stop_reason="end_turn", content=None):
        if content is None:
            content = [block("thinking"), block("text", text)]
        self.messages = FakeMessages(content, stop_reason)


FACTS = {"triples": ["a — b — c"], "entities": ["a"], "predicates": ["b"]}


def compose(client, warn=None) -> A.Article:
    kwargs = {} if warn is None else {"warn": warn}
    return A.compose_article(FACTS, model="test-model", repo_root=Path("."),
                             client=client, **kwargs)


class ParseValid(unittest.TestCase):
    def test_valid_output_parses_to_typed_article(self):
        art = A.parse_article(json.dumps(valid()))
        self.assertIsInstance(art, A.Article)
        self.assertIsInstance(art.sections[0], A.Section)
        self.assertIsInstance(art.key_facts[0], A.KeyFact)
        self.assertIsInstance(art.timeline[0], A.TimelineEntry)
        self.assertIsInstance(art.pull_quote, A.PullQuote)
        self.assertEqual(art.headline, "Late winner settles the derby")
        self.assertEqual(art.to_dict(), valid())

    def test_upper_bounds_are_inclusive(self):
        d = valid()
        d["key_facts"] = [{"label": f"L{i}", "value": "v"} for i in range(8)]
        d["timeline"] = [{"marker": "m" * A.MARKER_MAX, "event": "e" * A.EVENT_MAX}
                         for _ in range(8)]
        self.assertEqual(len(A.parse_article(json.dumps(d)).timeline), 8)

    def test_compose_returns_article_and_sends_schema(self):
        client = FakeClient(json.dumps(valid()))
        art = compose(client)
        self.assertIsInstance(art, A.Article)
        (call,) = client.messages.calls
        self.assertEqual(call["output_config"]["format"]["schema"], A.ARTICLE_SCHEMA)
        self.assertEqual(call["model"], "test-model")

    def test_schema_matches_dataclasses(self):
        self.assertEqual(A.schema_drift(), [])

    def test_fixture_word_count(self):
        self.assertEqual(A.article_words(A.parse_article(json.dumps(valid()))), 800)


class WordCount(unittest.TestCase):
    """The brief asks for roughly 700-1000 words: outside it is a warning, under half is rejected."""

    def words(self, n: int) -> A.Article:
        return A.parse_article(json.dumps(with_words(valid(), n)))

    def test_prompt_states_the_target_the_code_checks(self):
        lo, hi = A.WORDS_TARGET
        self.assertIn(f"roughly {lo}\u2013{hi} words across the sections", A.PROMPT)
        self.assertEqual(A.WORDS_FLOOR, lo // 2)

    def test_inside_target_no_warning(self):
        for n in A.WORDS_TARGET:
            self.assertEqual(A.length_warnings(self.words(n)), [], n)

    def test_short_article_kept_with_warning(self):
        (w,) = A.length_warnings(self.words(500))
        self.assertIn("500 words", w)
        self.assertIn("700 to 1000", w)

    def test_long_article_kept_with_warning(self):
        (w,) = A.length_warnings(self.words(1500))
        self.assertIn("1500 words", w)

    def test_floor_is_inclusive(self):
        self.assertEqual(A.article_words(self.words(A.WORDS_FLOOR)), A.WORDS_FLOOR)

    def test_below_floor_rejected(self):
        with self.assertRaises(A.ArticleInvalid) as cm:
            self.words(A.WORDS_FLOOR - 1)
        self.assertIn(f"sections: {A.WORDS_FLOOR - 1} words in the bodies, "
                      f"at least {A.WORDS_FLOOR}", cm.exception.problems)

    def test_adversarial_one_word_article_rejected(self):
        d = valid()
        d["sections"] = [{"heading": "H", "body": "Done."}]
        with self.assertRaises(A.ArticleInvalid) as cm:
            A.parse_article(json.dumps(d))
        self.assertIn("1 words in the bodies", "\n".join(cm.exception.problems))

    def test_compose_passes_warnings_to_warn(self):
        got: list[str] = []
        art = compose(FakeClient(json.dumps(with_words(valid(), 1200))), warn=got.append)
        self.assertIsInstance(art, A.Article)
        self.assertEqual(len(got), 1)
        self.assertIn("1200 words", got[0])

    def test_compose_default_warn_writes_stderr(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            compose(FakeClient(json.dumps(with_words(valid(), 600))))
        self.assertIn("warning: ", err.getvalue())
        self.assertIn("600 words", err.getvalue())

    def test_compose_in_target_is_silent(self):
        got: list[str] = []
        compose(FakeClient(json.dumps(valid())), warn=got.append)
        self.assertEqual(got, [])


class ParseInvalid(unittest.TestCase):
    def assertInvalid(self, payload, *needles):
        text = payload if isinstance(payload, str) else json.dumps(payload)
        with self.assertRaises(A.ArticleInvalid) as cm:
            A.parse_article(text)
        problems = "\n".join(cm.exception.problems)
        self.assertTrue(cm.exception.problems)
        for n in needles:
            self.assertIn(n, problems)
        return cm.exception

    def test_marker_line_break(self):
        d = valid()
        d["timeline"][0]["marker"] = "12'\n13'"
        self.assertInvalid(d, "timeline[0].marker: line break")

    # malformed JSON
    def test_malformed_json(self):
        self.assertInvalid('{"kicker": "x", ', "not valid JSON")

    def test_empty_text(self):
        self.assertInvalid("", "not valid JSON")

    def test_deeply_nested_array(self):
        self.assertInvalid("[" * 20000 + "]" * 20000,
                           "the reply is nested too deeply to decode")

    def test_deeply_nested_object(self):
        self.assertInvalid('{"a": ' * 20000 + "1" + "}" * 20000,
                           "the reply is nested too deeply to decode")

    def test_trailing_garbage(self):
        self.assertInvalid(json.dumps(valid()) + " and more", "not valid JSON")

    def test_top_level_not_object(self):
        self.assertInvalid("[1, 2]", "expected object")

    def test_nan_rejected(self):
        self.assertInvalid('{"kicker": NaN}', "not valid JSON")

    def test_duplicate_key_rejected(self):
        text = json.dumps(valid())[:-1] + ', "headline": "Second headline"}'
        self.assertInvalid(text, "duplicate key 'headline'")

    # incomplete objects
    def test_missing_top_level_field(self):
        d = valid()
        del d["pull_quote"]
        self.assertInvalid(d, "pull_quote: missing")

    def test_missing_nested_field(self):
        d = valid()
        del d["sections"][1]["body"]
        self.assertInvalid(d, "sections[1].body: missing")

    def test_empty_object(self):
        exc = self.assertInvalid({}, "headline: missing", "timeline: missing")
        self.assertEqual(len(exc.problems), 9)

    # unknown fields
    def test_unknown_top_level_field(self):
        d = valid()
        d["source_notes"] = "from the triples"
        self.assertInvalid(d, "source_notes: unknown field")

    def test_unknown_nested_field(self):
        d = valid()
        d["key_facts"][0]["confidence"] = "high"
        self.assertInvalid(d, "key_facts[0].confidence: unknown field")

    # wrong types
    def test_null_string(self):
        d = valid()
        d["headline"] = None
        self.assertInvalid(d, "headline: expected string, got null")

    def test_number_for_string(self):
        d = valid()
        d["key_facts"][0]["value"] = 2
        self.assertInvalid(d, "key_facts[0].value: expected string, got number")

    def test_bool_for_string(self):
        d = valid()
        d["kicker"] = True
        self.assertInvalid(d, "kicker: expected string, got boolean")

    def test_object_for_list(self):
        d = valid()
        d["timeline"] = {"marker": "1'", "event": "x"}
        self.assertInvalid(d, "timeline: expected array, got object")

    def test_string_for_object(self):
        d = valid()
        d["pull_quote"] = "We never stopped believing."
        self.assertInvalid(d, "pull_quote: expected object, got string")

    # out-of-range and adversarial values
    def test_too_few_key_facts(self):
        d = valid()
        d["key_facts"] = d["key_facts"][:4]
        self.assertInvalid(d, "key_facts: 4 items, expected 5 to 8")

    def test_too_many_timeline_entries(self):
        d = valid()
        d["timeline"] = d["timeline"] * 2
        self.assertInvalid(d, "timeline: 10 items, expected 5 to 8")

    def test_no_sections(self):
        d = valid()
        d["sections"] = []
        self.assertInvalid(d, "sections: 0 items, expected at least 1")

    def test_blank_headline(self):
        d = valid()
        d["headline"] = "   \n"
        self.assertInvalid(d, "headline: blank")

    def test_blank_section_body(self):
        d = valid()
        d["sections"][0]["body"] = "\n\n  \n\n"
        self.assertInvalid(d, "sections[0].body: blank")

    def test_blank_pull_quote_attribution(self):
        d = valid()
        d["pull_quote"]["attribution"] = ""
        self.assertInvalid(d, "pull_quote.attribution: blank")

    def test_duplicate_key_fact_label(self):
        d = valid()
        d["key_facts"][3]["label"] = " final SCORE "
        self.assertInvalid(d, "key_facts[3].label: duplicates key_facts[0]")

    def test_marker_too_long_for_timeline(self):
        d = valid()
        d["timeline"][2]["marker"] = "m" * (A.MARKER_MAX + 1)
        self.assertInvalid(d, f"timeline[2].marker: {A.MARKER_MAX + 1} characters")

    def test_event_too_long_for_timeline(self):
        d = valid()
        d["timeline"][4]["event"] = "word " * 100
        self.assertInvalid(d, "timeline[4].event:")

    def test_control_characters_rejected(self):
        d = valid()
        d["byline"] = "By Ana\x00Costa"
        self.assertInvalid(d, "byline: control character")

    def test_every_problem_is_reported(self):
        d = copy.deepcopy(valid())
        d["headline"] = ""
        d["extra"] = 1
        d["timeline"] = []
        exc = self.assertInvalid(d, "headline: blank", "extra: unknown field",
                                 "timeline: 0 items")
        self.assertEqual(len(exc.problems), 3)


class ComposeFailurePaths(unittest.TestCase):
    def assertComposeFails(self, client, needle):
        with self.assertRaises(A.ArticleInvalid) as cm:
            compose(client)
        self.assertIn(needle, "\n".join(cm.exception.problems))

    def test_refusal(self):
        self.assertComposeFails(
            FakeClient(json.dumps(valid()), stop_reason="refusal"), "refused")

    def test_max_tokens(self):
        text = json.dumps(valid())[:200]
        self.assertComposeFails(
            FakeClient(text, stop_reason="max_tokens"), "output token limit")

    def test_no_text_block(self):
        self.assertComposeFails(
            FakeClient(content=[block("thinking")]), "no text block")

    def test_multiple_text_blocks(self):
        content = [block("text", json.dumps(valid())), block("text", "{}")]
        self.assertComposeFails(FakeClient(content=content), "2 text blocks")

    def test_invalid_payload_through_compose(self):
        d = valid()
        d["key_facts"] = []
        self.assertComposeFails(FakeClient(json.dumps(d)), "key_facts: 0 items")

    def test_deeply_nested_reply_through_compose(self):
        self.assertComposeFails(FakeClient("[" * 20000 + "]" * 20000),
                                "the reply is nested too deeply to decode")

    def test_one_request_only(self):
        client = FakeClient("not json")
        with self.assertRaises(A.ArticleInvalid):
            compose(client)
        self.assertEqual(len(client.messages.calls), 1)


def main() -> int:
    suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
    result = unittest.TextTestRunner(verbosity=2, stream=sys.stdout).run(suite)
    total = result.testsRun
    failed = len(result.failures) + len(result.errors)
    print(f"\n{total - failed}/{total} passed")
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
