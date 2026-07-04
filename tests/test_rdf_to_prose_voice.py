"""TDD for rdf-to-prose change-spec Part [RP]: voice-aware verbalization (C1) and
reading voice in narrative mode + the empty-object guard (C2).

No spaCy / lemminflect needed — the participle inflector must work from the
irregular table + regular-rule fallback, and graphs are built directly in rdflib.
"""

import importlib.util
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TOOL_MAIN = REPO / "tools" / "rdf-to-prose" / "main.py"


def load_tool_module():
    spec = importlib.util.spec_from_file_location("rdf_to_prose_main", TOOL_MAIN)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MOD = load_tool_module()


class ParticipleTests(unittest.TestCase):
    def test_irregular_participles(self):
        self.assertEqual(MOD._participle("write"), "written")
        self.assertEqual(MOD._participle("become"), "become")
        self.assertEqual(MOD._participle("do"), "done")

    def test_regular_participle_equals_past(self):
        self.assertEqual(MOD._participle("institute"), "instituted")
        self.assertEqual(MOD._participle("dissolve"), "dissolved")
        self.assertEqual(MOD._participle("edit"), "edited")


class PassiveAuxTests(unittest.TestCase):
    def test_singular_default_was(self):
        self.assertEqual(MOD._passive_aux("the book"), "was")
        self.assertEqual(MOD._passive_aux("the committee"), "was")

    def test_plural_were(self):
        self.assertEqual(MOD._passive_aux("Governments"), "were")
        self.assertEqual(MOD._passive_aux("the records"), "were")
        self.assertEqual(MOD._passive_aux("they"), "were")


class VerbalizeVoiceTests(unittest.TestCase):
    """Spec §C1 acceptance cases."""

    def test_negated_passive(self):
        self.assertEqual(
            MOD.verbalize("not_write_before", voice="passive",
                          subject_label="the book"),
            "was not written before")

    def test_agentless_passive_plural(self):
        self.assertEqual(
            MOD.verbalize("institute_among", voice="passive",
                          subject_label="Governments"),
            "were instituted among")

    def test_active_unchanged(self):
        self.assertEqual(MOD.verbalize("become", voice="active",
                                       subject_label="the lie"), "became")

    def test_default_active_back_compat(self):
        # existing single-arg callers must keep working
        self.assertEqual(MOD.verbalize("become"), "became")
        self.assertEqual(MOD.verbalize("not_seem_to"), "did not seem to")

    def test_simple_passive(self):
        self.assertEqual(
            MOD.verbalize("dissolve", voice="passive",
                          subject_label="the committee"),
            "was dissolved")


class NarrativeVoiceTests(unittest.TestCase):
    """Spec §C2 — narrative mode reads prop:voice and guards empty objects."""

    def make_graph(self, facts):
        """facts: list of (subj_label, pred_local, obj_label|None, voice, is_literal)."""
        from rdflib import Graph, URIRef, Literal, Namespace, RDF, RDFS
        KB = Namespace("https://faz.ai/kb/")
        PROP = Namespace("https://faz.ai/kb/prop/")
        STMT = Namespace("https://faz.ai/kb/stmt/")
        g = Graph()

        def node(lbl):
            iri = URIRef(KB[MOD._slug(lbl).removeprefix("n_")])
            g.add((iri, RDFS.label, Literal(lbl)))
            return iri

        for i, (sl, pl, ol, voice, is_lit) in enumerate(facts, start=1):
            s = node(sl)
            p = URIRef(PROP[pl])
            if ol is None:
                o = None
            elif is_lit:
                o = Literal(ol)
            else:
                o = node(ol)
            ev = URIRef(STMT[f"s{i}"])
            g.add((ev, RDF.type, RDF.Statement))
            g.add((ev, RDF.subject, s))
            g.add((ev, RDF.predicate, p))
            if o is not None:
                g.add((ev, RDF.object, o))
            g.add((ev, PROP.seq, Literal(i)))
            if voice == "passive":
                g.add((ev, PROP.voice, Literal("passive")))
        return g

    def render(self, g):
        return MOD.serialize_narrative_html(g, embed_jsonld=False, source_name="t")

    def test_passive_rendered_with_aux_and_participle(self):
        g = self.make_graph([
            ("Governments", "institute_among", "men", "passive", False),
        ])
        html = self.render(g)
        self.assertIn("were instituted among", html)
        self.assertIn("men", html)

    def test_active_still_past_tense(self):
        g = self.make_graph([("Party", "select", "version", "active", False)])
        html = self.render(g)
        self.assertIn("selected", html)
        self.assertNotIn("was selected", html)

    def test_statement_stream_carries_voice(self):
        g = self.make_graph([
            ("Book", "write", "1960", "passive", True),
        ])
        rows = MOD.statement_stream(g)
        self.assertEqual(len(rows), 1)
        # voice must be present as the last tuple element
        self.assertEqual(rows[0][-1], "passive")

    def test_empty_object_is_skipped_not_stranded(self):
        g = self.make_graph([
            ("Governments", "institute_among", "men", "passive", False),
            ("Ghost", "vanish", "   ", "active", True),   # whitespace literal
        ])
        html = self.render(g)
        self.assertIn("were instituted among", html)
        self.assertNotIn("vanished", html, "empty-object clause must be dropped")


if __name__ == "__main__":
    unittest.main()
