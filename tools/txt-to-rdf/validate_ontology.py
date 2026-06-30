#!/usr/bin/env python3
"""
Validate the txt-to-rdf core ontology three ways:

  1. SYNTAX     — it parses as Turtle / RDF.
  2. COVERAGE   — every OWL construct in the "must-have" set is actually present.
  3. SEMANTICS  — an OWL 2 RL reasoner (owlrl) produces the intended entailments
                  on a small probe ABox, and flags a deliberately inconsistent one.

Run:  python3 tools/txt-to-rdf/validate_ontology.py
Exit: 0 if every check passes, 1 otherwise.
"""
from __future__ import annotations

import os
import sys

from rdflib import Graph, Literal, Namespace, URIRef
from rdflib.namespace import OWL, RDF, RDFS, XSD

HERE = os.path.dirname(os.path.abspath(__file__))
ONTOLOGY = os.path.join(HERE, "ontology.ttl")

SCHEMA = Namespace("https://schema.org/")
FOAF = Namespace("http://xmlns.com/foaf/0.1/")
BASE = Namespace("https://faz.ai/kb/")

passed: list[str] = []
failed: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    (passed if ok else failed).append(name)
    mark = "PASS" if ok else "FAIL"
    print(f"  [{mark}] {name}" + (f" — {detail}" if detail else ""))


def reason(g: Graph) -> Graph:
    """Materialize OWL 2 RL entailments in place and return the graph."""
    import owlrl
    owlrl.DeductiveClosure(owlrl.OWLRL_Semantics).expand(g)
    return g


# --------------------------------------------------------------------------- 1
print("\n[1] SYNTAX")
onto = Graph()
try:
    onto.parse(ONTOLOGY, format="turtle")
    check("ontology.ttl parses as Turtle", True, f"{len(onto)} triples")
except Exception as e:  # noqa: BLE001
    check("ontology.ttl parses as Turtle", False, str(e))
    print("\nFATAL: cannot parse ontology; aborting.")
    sys.exit(1)

# --------------------------------------------------------------------------- 2
print("\n[2] COVERAGE — every must-have OWL construct is present")

def has_typed(p_type) -> bool:
    return any(True for _ in onto.subjects(RDF.type, p_type))

def has_predicate(pred) -> bool:
    return any(True for _ in onto.subject_objects(pred))

constructs = {
    "owl:Ontology header":        has_typed(OWL.Ontology),
    "owl:Class":                  has_typed(OWL.Class),
    "owl:ObjectProperty":         has_typed(OWL.ObjectProperty),
    "owl:DatatypeProperty":       has_typed(OWL.DatatypeProperty),
    "owl:AnnotationProperty":     has_typed(OWL.AnnotationProperty),
    "owl:SymmetricProperty":      has_typed(OWL.SymmetricProperty),
    "owl:TransitiveProperty":     has_typed(OWL.TransitiveProperty),
    "owl:FunctionalProperty":     has_typed(OWL.FunctionalProperty),
    "owl:InverseFunctionalProperty": has_typed(OWL.InverseFunctionalProperty),
    "owl:inverseOf":              has_predicate(OWL.inverseOf),
    "owl:equivalentClass":        has_predicate(OWL.equivalentClass),
    "owl:equivalentProperty":     has_predicate(OWL.equivalentProperty),
    "owl:disjointWith":           has_predicate(OWL.disjointWith),
    "owl:hasKey":                 has_predicate(OWL.hasKey),
    "rdfs:subClassOf backbone":   has_predicate(RDFS.subClassOf),
    "rdfs:domain / rdfs:range":   has_predicate(RDFS.domain) and has_predicate(RDFS.range),
}
for name, ok in constructs.items():
    check(name, ok)

# --------------------------------------------------------------------------- 3
print("\n[3] SEMANTICS — reasoner produces the intended entailments")

# 3a. equivalentClass: typing as base:Person yields schema:Person
g = onto + Graph()
g.add((BASE["e1"], RDF.type, BASE.Person))
reason(g)
check("equivalentClass: base:Person => schema:Person",
      (BASE["e1"], RDF.type, SCHEMA.Person) in g)

# 3b. SymmetricProperty: spouse is mutual
g = onto + Graph()
g.add((BASE.a, SCHEMA.spouse, BASE.b))
reason(g)
check("SymmetricProperty: spouse(a,b) => spouse(b,a)",
      (BASE.b, SCHEMA.spouse, BASE.a) in g)

# 3c. inverseOf: parent <-> children
g = onto + Graph()
g.add((BASE.p, SCHEMA.children, BASE.c))
reason(g)
check("inverseOf: children(p,c) => parent(c,p)",
      (BASE.c, SCHEMA.parent, BASE.p) in g)

# 3d. TransitiveProperty: containment chains
g = onto + Graph()
g.add((BASE.tower, SCHEMA.isPartOf, BASE.paris))
g.add((BASE.paris, SCHEMA.isPartOf, BASE.france))
reason(g)
check("TransitiveProperty: isPartOf chain => isPartOf(tower,france)",
      (BASE.tower, SCHEMA.isPartOf, BASE.france) in g)

# 3e. InverseFunctionalProperty (object-valued): shared homepage => sameAs
g = onto + Graph()
g.add((BASE.x, FOAF.homepage, BASE.site))
g.add((BASE.y, FOAF.homepage, BASE.site))
reason(g)
check("IFP (object): same homepage => x owl:sameAs y",
      (BASE.x, OWL.sameAs, BASE.y) in g or (BASE.y, OWL.sameAs, BASE.x) in g)

# 3f. InverseFunctionalProperty (literal-valued): shared email => sameAs (dedup)
g = onto + Graph()
g.add((BASE.m1, SCHEMA.email, Literal("curie@example.org")))
g.add((BASE.m2, SCHEMA.email, Literal("curie@example.org")))
reason(g)
check("IFP (literal): same email => m1 owl:sameAs m2 (entity resolution)",
      (BASE.m1, OWL.sameAs, BASE.m2) in g or (BASE.m2, OWL.sameAs, BASE.m1) in g)

# 3g. equivalentProperty: base:authored value seen under schema:author too
g = onto + Graph()
g.add((BASE.person, BASE.authored, BASE.book))
reason(g)
check("equivalentProperty: base:authored aligns to schema:creator",
      (BASE.person, SCHEMA.creator, BASE.book) in g)

# --------------------------------------------------------------------------- 3h
print("\n[3*] SEMANTICS — reasoner CATCHES a contradiction")

# owlrl is an entailment reasoner: it materializes consequences but does not
# itself raise on a clash. The reasoner-independent way to detect a violation is
# to close the graph (so subClassOf / equivalentClass are fully expanded) and
# then SPARQL-ASK for the contradiction patterns.
_DISJOINT_VIOLATION = """
ASK {
  ?x a ?c1, ?c2 .
  { ?c1 owl:disjointWith ?c2 } UNION { ?c2 owl:disjointWith ?c1 }
  FILTER (?c1 != ?c2)
}"""
_FUNCTIONAL_VIOLATION = """
ASK {
  ?p a owl:FunctionalProperty .
  ?x ?p ?v1, ?v2 .
  FILTER (?v1 != ?v2)
}"""

def is_inconsistent(graph: Graph) -> bool:
    import owlrl
    closed = graph + Graph()
    try:
        owlrl.DeductiveClosure(owlrl.OWLRL_Semantics).expand(closed)
    except Exception:  # noqa: BLE001 — some closures raise on a hard clash
        return True
    binding = {"owl": OWL}
    if any(closed.subjects(RDF.type, OWL.Nothing)):
        return True
    if bool(closed.query(_DISJOINT_VIOLATION, initNs=binding).askAnswer):
        return True
    if bool(closed.query(_FUNCTIONAL_VIOLATION, initNs=binding).askAnswer):
        return True
    return False

# Mis-typed entity: Person AND Organization are disjoint -> should be a clash.
bad = onto + Graph()
bad.add((BASE.acme, RDF.type, SCHEMA.Person))
bad.add((BASE.acme, RDF.type, SCHEMA.Organization))
check("disjointWith: Person & Organization on one entity is flagged",
      is_inconsistent(bad))

# Functional clash: a person with two different birth dates.
fp = onto + Graph()
fp.add((BASE.dup, RDF.type, SCHEMA.Person))
fp.add((BASE.dup, SCHEMA.birthDate, Literal("1867-11-07", datatype=XSD.date)))
fp.add((BASE.dup, SCHEMA.birthDate, Literal("1900-01-01", datatype=XSD.date)))
check("FunctionalProperty: two birth dates on one person is flagged",
      is_inconsistent(fp))

# Control: a consistent graph must NOT be flagged.
good = onto + Graph()
good.add((BASE.ok, RDF.type, SCHEMA.Person))
good.add((BASE.ok, SCHEMA.birthDate, Literal("1867-11-07", datatype=XSD.date)))
check("control: a consistent graph is NOT flagged", not is_inconsistent(good))

# --------------------------------------------------------------------------- summary
print(f"\n{'='*60}\n{len(passed)} passed, {len(failed)} failed")
if failed:
    print("FAILED: " + ", ".join(failed))
    sys.exit(1)
print("All ontology checks passed.")
