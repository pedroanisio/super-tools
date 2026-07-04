"""TDD for pos-to-rdf change-spec Part [PR]: dependency-tree extraction over the
serialized parse (`dep`/`head`) that pos-annotate now emits.

Fixtures are hand-authored JSON token records with explicit heads/deps, so the
parse is fully deterministic and no spaCy model is involved — pos-to-rdf is a
pure JSON->RDF transform and is tested as one. The corpus mirrors spec §T1.
"""

import importlib.util
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TOOL_MAIN = REPO / "tools" / "pos-to-rdf" / "main.py"


def load_tool_module():
    spec = importlib.util.spec_from_file_location("pos_to_rdf_main", TOOL_MAIN)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MOD = load_tool_module()


def para_from(spec, *, nps=(), ents=(), address="01U/0001"):
    """Build a pos-annotate-style paragraph from a compact token spec.

    spec: list of (text, lemma, pos, dep, head) where head is a 1-based token
    index, or 0 for a root (head == self). nps/ents: (substring, extra) pairs.
    """
    texts = [s[0] for s in spec]
    text = " ".join(texts)
    offs, cur = [], 0
    for w in texts:
        i = text.index(w, cur)
        offs.append((i, i + len(w)))
        cur = i + len(w)
    tokens = []
    for idx, (w, lemma, pos, dep, head) in enumerate(spec, start=1):
        tokens.append({
            "address": f"{address}/{idx:04d}", "i": idx, "text": w,
            "lemma": lemma, "pos": pos, "tag": pos, "dep": dep,
            "head": f"{address}/{(head or idx):04d}",
            "start": offs[idx - 1][0], "end": offs[idx - 1][1],
        })
    noun_phrases = [{"text": s, "start": text.index(s), "end": text.index(s) + len(s),
                     "root_pos": rp} for s, rp in nps]
    entities = [{"text": s, "label": lab, "start": text.index(s),
                 "end": text.index(s) + len(s)} for s, lab in ents]
    return {"address": address, "index": 1, "text": text, "tokens": tokens,
            "noun_phrases": noun_phrases, "entities": entities}


def triples(para, *, entities_only=False, min_len=2):
    return MOD.extract_triples_tree(para, entities_only=entities_only,
                                    min_len=min_len)


def simplify(ts):
    """-> set of (subject_label, pred_slug, object_repr_or_None, voice)."""
    out = set()
    for t in ts:
        obj = t["object"]
        o = None if obj is None else (obj["surface"] if obj["literal"]
                                      else obj["label"])
        out.add((t["subject"]["label"], t["pred_slug"], o, t["voice"]))
    return out


class TreeExtractionCorpusTests(unittest.TestCase):
    """Spec §T1 — exact (subject, predicate, object, voice) per syntactic class."""

    def test_coordination_inherits_subject(self):
        para = para_from([
            ("Winston", "Winston", "PROPN", "nsubj", 2),
            ("pushed", "push", "VERB", "root", 0),
            ("the", "the", "DET", "det", 4),
            ("speakwrite", "speakwrite", "NOUN", "dobj", 2),
            ("aside", "aside", "ADV", "advmod", 2),
            ("and", "and", "CCONJ", "cc", 2),
            ("settled", "settle", "VERB", "conj", 2),
            ("to", "to", "ADP", "prep", 7),
            ("his", "his", "DET", "poss", 10),
            ("job", "job", "NOUN", "pobj", 8),
        ], nps=[("the speakwrite", "NOUN"), ("his job", "NOUN")])
        got = simplify(triples(para))
        self.assertIn(("Winston", "push", "speakwrite", "active"), got)
        self.assertIn(("Winston", "settle_to", "job", "active"), got,
                      "conj verb must inherit the head verb's subject")

    def test_agentive_passive_promotes_agent_to_active(self):
        para = para_from([
            ("The", "the", "DET", "det", 2),
            ("records", "record", "NOUN", "nsubjpass", 4),
            ("were", "be", "AUX", "auxpass", 4),
            ("edited", "edit", "VERB", "root", 0),
            ("by", "by", "ADP", "agent", 4),
            ("the", "the", "DET", "det", 7),
            ("Party", "Party", "PROPN", "pobj", 5),
        ], nps=[("The records", "NOUN")], ents=[("Party", "ORG")])
        got = simplify(triples(para))
        self.assertEqual(got, {("Party", "edit", "records", "active")})

    def test_agentless_passive_keeps_subject_and_tags_voice(self):
        para = para_from([
            ("Governments", "government", "NOUN", "nsubjpass", 3),
            ("are", "be", "AUX", "auxpass", 3),
            ("instituted", "institute", "VERB", "root", 0),
            ("among", "among", "ADP", "prep", 3),
            ("men", "man", "NOUN", "pobj", 4),
        ])
        got = simplify(triples(para))
        self.assertEqual(got, {("Governments", "institute_among", "men", "passive")})

    def test_voice_is_not_inherited_across_clause(self):
        # participle 'deriving' under a passive clause stays ACTIVE
        para = para_from([
            ("Governments", "government", "NOUN", "nsubjpass", 3),
            ("are", "be", "AUX", "auxpass", 3),
            ("instituted", "institute", "VERB", "root", 0),
            ("deriving", "derive", "VERB", "advcl", 3),
            ("their", "their", "DET", "poss", 6),
            ("powers", "power", "NOUN", "dobj", 4),
            ("from", "from", "ADP", "prep", 4),
            ("the", "the", "DET", "det", 9),
            ("consent", "consent", "NOUN", "pobj", 7),
        ])
        got = simplify(triples(para))
        self.assertIn(("Governments", "derive", "powers", "active"), got)
        self.assertIn(("Governments", "derive_from", "consent", "active"), got)
        # the passive matrix clause has no object -> objless passive fact
        self.assertIn(("Governments", "institute", None, "passive"), got)
        # crucially, nothing from 'deriving' is tagged passive
        self.assertFalse(any(s == "governments" and slug.startswith("derive")
                             and voice == "passive"
                             for (s, slug, _o, voice) in got))

    def test_negated_passive_with_literal_object(self):
        para = para_from([
            ("The", "the", "DET", "det", 2),
            ("book", "book", "NOUN", "nsubjpass", 5),
            ("was", "be", "AUX", "auxpass", 5),
            ("not", "not", "PART", "neg", 5),
            ("written", "write", "VERB", "root", 0),
            ("before", "before", "ADP", "prep", 5),
            ("1960", "1960", "NUM", "pobj", 6),
        ], nps=[("The book", "NOUN")], ents=[("1960", "DATE")])
        got = simplify(triples(para))
        self.assertEqual(got, {("book", "not_write_before", "1960", "passive")})

    def test_copula_attr_object(self):
        para = para_from([
            ("Newspeak", "Newspeak", "PROPN", "nsubj", 2),
            ("was", "be", "AUX", "root", 0),
            ("the", "the", "DET", "det", 5),
            ("official", "official", "ADJ", "amod", 5),
            ("language", "language", "NOUN", "attr", 2),
        ], nps=[("the official language", "NOUN")])
        got = simplify(triples(para))
        self.assertEqual(got, {("Newspeak", "be", "official language", "active")})

    def test_conj_subject_and_no_junk_predicates(self):
        para = para_from([
            ("The", "the", "DET", "det", 2),
            ("Party", "Party", "PROPN", "nsubj", 3),
            ("selected", "select", "VERB", "root", 0),
            ("a", "a", "DET", "det", 5),
            ("version", "version", "NOUN", "dobj", 3),
            ("and", "and", "CCONJ", "cc", 3),
            ("set", "set", "VERB", "conj", 3),
            ("it", "it", "PRON", "dobj", 7),
            ("in", "in", "ADP", "prep", 7),
            ("motion", "motion", "NOUN", "pobj", 9),
        ], ents=[("Party", "ORG")])
        got = simplify(triples(para))
        self.assertEqual(got, {
            ("Party", "select", "version", "active"),
            ("Party", "set_in", "motion", "active"),
        }, "pronoun object 'it' dropped; no fragment predicates like red/inned")

    def test_objless_agentless_passive(self):
        para = para_from([
            ("The", "the", "DET", "det", 2),
            ("committee", "committee", "NOUN", "nsubjpass", 4),
            ("was", "be", "AUX", "auxpass", 4),
            ("dissolved", "dissolve", "VERB", "root", 0),
        ], nps=[("The committee", "NOUN")])
        got = simplify(triples(para))
        self.assertEqual(got, {("committee", "dissolve", None, "passive")})


class FilterTests(unittest.TestCase):
    def test_min_len_drops_short_subject(self):
        para = para_from([
            ("Governments", "government", "NOUN", "nsubjpass", 3),
            ("are", "be", "AUX", "auxpass", 3),
            ("instituted", "institute", "VERB", "root", 0),
            ("among", "among", "ADP", "prep", 3),
            ("men", "man", "NOUN", "pobj", 4),
        ])
        self.assertEqual(triples(para, min_len=20), [])

    def test_entities_only_requires_entity_object(self):
        para = para_from([
            ("Governments", "government", "NOUN", "nsubjpass", 3),
            ("are", "be", "AUX", "auxpass", 3),
            ("instituted", "institute", "VERB", "root", 0),
            ("among", "among", "ADP", "prep", 3),
            ("men", "man", "NOUN", "pobj", 4),
        ])
        # neither side is a named entity -> nothing survives entities_only
        self.assertEqual(triples(para, entities_only=True), [])


class DispatcherTests(unittest.TestCase):
    def test_has_dependencies(self):
        with_dep = [{"dep": "root", "head": "a"}]
        without = [{"pos": "VERB"}]
        self.assertTrue(MOD.has_dependencies(with_dep))
        self.assertFalse(MOD.has_dependencies(without))
        self.assertFalse(MOD.has_dependencies([]))

    def test_dispatcher_uses_tree_when_deps_present(self):
        para = para_from([
            ("Cats", "cat", "NOUN", "nsubj", 2),
            ("chase", "chase", "VERB", "root", 0),
            ("mice", "mouse", "NOUN", "dobj", 2),
        ])
        ts = MOD.extract_triples(para, entities_only=False, min_len=2)
        self.assertTrue(ts and all("voice" in t for t in ts),
                        "tree path sets a voice on every triple")


class GraphPlumbingTests(unittest.TestCase):
    """Spec §B4 — voice reaches the reified graph + JSON; objless objects are safe."""

    def _neg_passive(self):
        para = para_from([
            ("The", "the", "DET", "det", 2),
            ("book", "book", "NOUN", "nsubjpass", 5),
            ("was", "be", "AUX", "auxpass", 5),
            ("not", "not", "PART", "neg", 5),
            ("written", "write", "VERB", "root", 0),
            ("before", "before", "ADP", "prep", 5),
            ("1960", "1960", "NUM", "pobj", 6),
        ], nps=[("The book", "NOUN")], ents=[("1960", "DATE")])
        return triples(para)

    def test_voice_on_reified_statement(self):
        g, stats = MOD.build_graph(self._neg_passive(), MOD.DEFAULT_BASE,
                                   provenance=False, ordered=True)
        self.assertEqual(stats["passive_facts"], 1)
        ttl = g.serialize(format="turtle")
        if isinstance(ttl, bytes):
            ttl = ttl.decode("utf-8")
        self.assertIn("voice", ttl)
        self.assertIn("passive", ttl)

    def test_triples_to_json_carries_voice(self):
        rows = MOD.triples_to_json(self._neg_passive(), MOD.DEFAULT_BASE)
        self.assertEqual(rows[0]["voice"], "passive")

    def test_objless_passive_does_not_crash_graph_or_json(self):
        para = para_from([
            ("The", "the", "DET", "det", 2),
            ("committee", "committee", "NOUN", "nsubjpass", 4),
            ("was", "be", "AUX", "auxpass", 4),
            ("dissolved", "dissolve", "VERB", "root", 0),
        ], nps=[("The committee", "NOUN")])
        ts = triples(para)
        g, stats = MOD.build_graph(ts, MOD.DEFAULT_BASE, provenance=False,
                                   ordered=True)
        self.assertEqual(stats["passive_facts"], 1)
        rows = MOD.triples_to_json(ts, MOD.DEFAULT_BASE)
        self.assertIsNone(rows[0]["o"])  # null object survives serialization


class CoordinationTests(unittest.TestCase):
    """Universal recall: coordinated subjects/objects each get their own fact via
    the `conj` dependency — no overfit word lists, pure parse structure."""

    def test_coordinated_subjects(self):
        # "Brazil and Japan won the game"
        para = para_from([
            ("Brazil", "Brazil", "PROPN", "nsubj", 4),
            ("and", "and", "CCONJ", "cc", 1),
            ("Japan", "Japan", "PROPN", "conj", 1),
            ("won", "win", "VERB", "root", 0),
            ("the", "the", "DET", "det", 6),
            ("game", "game", "NOUN", "dobj", 4),
        ])
        got = simplify(triples(para))
        self.assertEqual(got, {
            ("Brazil", "win", "game", "active"),
            ("Japan", "win", "game", "active"),
        })

    def test_coordinated_direct_objects(self):
        # "Brazil won the game and the title"
        para = para_from([
            ("Brazil", "Brazil", "PROPN", "nsubj", 2),
            ("won", "win", "VERB", "root", 0),
            ("the", "the", "DET", "det", 4),
            ("game", "game", "NOUN", "dobj", 2),
            ("and", "and", "CCONJ", "cc", 4),
            ("the", "the", "DET", "det", 7),
            ("title", "title", "NOUN", "conj", 4),
        ])
        got = simplify(triples(para))
        self.assertEqual(got, {
            ("Brazil", "win", "game", "active"),
            ("Brazil", "win", "title", "active"),
        })

    def test_coordinated_prepositional_objects(self):
        # "Brazil play in Houston and Dallas" -> prep folded, both pobjs kept
        para = para_from([
            ("Brazil", "Brazil", "PROPN", "nsubj", 2),
            ("play", "play", "VERB", "root", 0),
            ("in", "in", "ADP", "prep", 2),
            ("Houston", "Houston", "PROPN", "pobj", 3),
            ("and", "and", "CCONJ", "cc", 4),
            ("Dallas", "Dallas", "PROPN", "conj", 4),
        ])
        got = simplify(triples(para))
        self.assertEqual(got, {
            ("Brazil", "play_in", "Houston", "active"),
            ("Brazil", "play_in", "Dallas", "active"),
        })

    def test_no_coordination_is_unchanged(self):
        # plain SVO still yields exactly one fact (no spurious expansion)
        para = para_from([
            ("Cats", "cat", "NOUN", "nsubj", 2),
            ("chase", "chase", "VERB", "root", 0),
            ("mice", "mouse", "NOUN", "dobj", 2),
        ])
        self.assertEqual(simplify(triples(para)),
                         {("Cats", "chase", "mice", "active")})


class LiteralCleanupTests(unittest.TestCase):
    """Universal: untyped literal surfaces get a leading determiner stripped and
    whitespace collapsed; typed numerics are untouched."""

    def test_clean_literal_strips_leading_determiner(self):
        self.assertEqual(MOD.clean_literal("the 52nd minute"), "52nd minute")
        self.assertEqual(MOD.clean_literal("a  good   job"), "good job")

    def test_clean_literal_preserves_case_and_lone_determiner(self):
        self.assertEqual(MOD.clean_literal("1 p.m. ET"), "1 p.m. ET")
        self.assertEqual(MOD.clean_literal("the"), "the")  # not reduced to empty

    def test_literal_for_cleans_untyped_time(self):
        self.assertEqual(MOD.literal_for("TIME", "the 52nd minute"),
                         ("52nd minute", None))

    def test_literal_for_keeps_typed_numbers(self):
        self.assertEqual(MOD.literal_for("CARDINAL", "1,976"), ("1976", "xsd:decimal"))
        self.assertEqual(MOD.literal_for("DATE", "2026-06-30"), ("2026-06-30", "xsd:date"))

    def test_graph_emits_cleaned_literal(self):
        t = {
            "subject": {"label": "coverage", "surface": "coverage", "ner": None,
                        "literal": False},
            "object": {"label": "the 52nd minute", "surface": "the 52nd minute",
                       "ner": "TIME", "literal": True},
            "pred_slug": "start_at", "pred_label": "start at", "voice": "active",
            "paragraph": "01U/0001", "verb_address": "01U/0001/0003",
        }
        g, _ = MOD.build_graph([t], MOD.DEFAULT_BASE, provenance=False,
                               ordered=False)
        ttl = g.serialize(format="turtle")
        if isinstance(ttl, bytes):
            ttl = ttl.decode("utf-8")
        self.assertIn("52nd minute", ttl)
        self.assertNotIn("the 52nd minute", ttl)


class ObjlessPassiveGraphTests(unittest.TestCase):
    """Universal cleanliness: an agentless objectless passive must not leave an
    orphan subject + dangling predicate. It is dropped from a plain graph and
    captured as a reified event (no rdf:object) in --ordered mode."""

    def _objless(self):
        para = para_from([
            ("The", "the", "DET", "det", 2),
            ("inbox", "inbox", "NOUN", "nsubjpass", 4),
            ("was", "be", "AUX", "auxpass", 4),
            ("inundated", "inundate", "VERB", "root", 0),
        ], nps=[("The inbox", "NOUN")])
        return triples(para)

    def test_plain_graph_has_no_orphans(self):
        ts = self._objless()
        self.assertEqual(len(ts), 1)  # extractor still yields the fact
        g, stats = MOD.build_graph(ts, MOD.DEFAULT_BASE, provenance=False,
                                   ordered=False)
        self.assertEqual(len(g), 0, "no orphan subject/predicate in a plain graph")
        self.assertEqual(stats["predicates"], 0)
        self.assertEqual(stats["resources"], 0)

    def test_ordered_graph_reifies_without_object(self):
        from rdflib import RDF, URIRef
        ts = self._objless()
        g, stats = MOD.build_graph(ts, MOD.DEFAULT_BASE, provenance=False,
                                   ordered=True)
        stmts = list(g.subjects(RDF.type, RDF.Statement))
        self.assertEqual(len(stmts), 1)
        ev = stmts[0]
        prop_inundate = URIRef(MOD.ensure_slash(MOD.DEFAULT_BASE) + "prop/inundate")
        self.assertIn((ev, RDF.predicate, prop_inundate), g)
        self.assertIsNone(g.value(ev, RDF.object), "objless event has no rdf:object")
        self.assertEqual(stats["passive_facts"], 1)
        self.assertEqual(stats["ordered_events"], 1)


if __name__ == "__main__":
    unittest.main()
