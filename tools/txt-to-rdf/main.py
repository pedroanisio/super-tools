#!/usr/bin/env python3
"""
txt-to-rdf — map free text into a validated RDF knowledge graph.

ARCHITECTURAL REQUIREMENT: LLMs will always produce some form of error.
Absence of output verification is a design defect, not a runtime bug.
All LLM output must be treated as untrusted and validated explicitly.

Sibling to `extract-url` (a URL's readable text) and `nlp-extract` (POS + NER).
Where nlp-extract gives you the *linguistic* structure of text, this gives you its
*semantic* structure: a set of subject-predicate-object triples expressed as real
RDF. Claude (Opus 4.8, structured outputs) reads the text and proposes triples that
reuse standard vocabularies (schema.org, foaf, dct, rdfs, owl); rdflib then builds
the graph and serializes it, so the output is guaranteed well-formed RDF — Turtle,
N-Triples, JSON-LD, or RDF/XML.

Text sources (so it works on a URL, a file, or a pipe):
  - a URL          -> readable text is fetched by delegating to the sibling
                      `extract-url` tool (extract-url URL --stdout --no-header).
  - --file PATH    -> a local file, read as UTF-8 text.
  - - / stdin      -> raw text piped in, e.g. `extract-url URL --stdout | txt-to-rdf -`.

super-tools conventions
-----------------------
- Diagnostics -> stderr (Python ``logging``; level via ``ST_LOG_LEVEL``). The one
  line on stdout is data: the output directory path (or, with --stdout, the RDF).
- Output lands run-stamped under ``var/out/txt-to-rdf/<run-id>/`` (``ST_VAR`` /
  ``ST_RUN_ID`` from the launcher): graph.<ext>, triples.json, source.txt, meta.json.

Exit codes
----------
    0    graph built
    2    no text could be obtained from the source
    3    dependency, API, ontology, or model output validation failed
    4    the model declined the request (stop_reason == "refusal")
    130  interrupted
"""

from __future__ import annotations

# MANPAGE >>>
# NAME
#     txt-to-rdf — map text (or a URL / file) into a validated RDF knowledge graph
# NEEDS
#     binary: python3; anthropic, rdflib; extract-url for URL inputs; credential: Anthropic API key; service: Anthropic API.
# SYNOPSIS
#     txt-to-rdf (URL | --file PATH | -) [--format turtle|ntriples|jsonld|xml]
#                [--base IRI] [--model NAME] [--max-chars N] [--no-header]
#                [--ontology [PATH]] [--reason] [-o DIR] [--stdout]
# DESCRIPTION
#     Reads the text of a source and extracts subject-predicate-object triples with
#     Claude (the accurate Opus model, using structured outputs), then builds and
#     serializes a real RDF graph with rdflib — so the result is always well-formed
#     RDF, not a best-effort string. Entities are minted as IRIs under --base and
#     typed with rdf:type + rdfs:label; standard vocabularies (schema.org, foaf,
#     dct, rdfs, owl) are reused where they fit, and literals get xsd datatypes
#     (dates, numbers, booleans) and language tags where appropriate.
#
#     The text source is a URL (readable text fetched via the sibling extract-url),
#     a local file (--file), or stdin (-) so it pipes from extract-url. Output lands
#     run-stamped under var/out/txt-to-rdf/<run-id>/ (graph.<ext>, triples.json,
#     source.txt, meta.json); the directory path is printed on stdout. With --stdout
#     the serialized graph is written to stdout instead.
# OPTIONS
#     --format KIND      RDF serialization: turtle (default) | ntriples | jsonld | xml
#     --base IRI         base namespace for minted entity IRIs
#                        (default https://faz.ai/kb/). A trailing / or # is added.
#     --model NAME       Claude model id (default claude-opus-4-8)
#     --file PATH        read text from a local file instead of a URL
#     -                  read the text from stdin
#     --max-chars N      cap the input at N characters (default: no cap). If the
#                        text is longer it is truncated and a loud warning is logged.
#     --no-header        omit the leading provenance comment block (turtle/ntriples)
#     --ontology [PATH]  merge the OWL core ontology (TBox) into the graph; bare
#                        --ontology uses the shipped ontology.ttl, or pass a PATH
#     --reason           materialize OWL 2 RL entailments with owlrl (implies
#                        --ontology): infers sameAs (entity resolution via
#                        InverseFunctional keys), inverse/symmetric/transitive
#                        relations, and type alignment. Needs the 'owlrl' package.
#     -o, --out DIR      write outputs to DIR instead of var/out/txt-to-rdf/<run-id>
#     --stdout           print the serialized graph to stdout (no files written)
# EXAMPLES
#     extract-url https://en.wikipedia.org/wiki/RDF --stdout | txt-to-rdf -
#     txt-to-rdf --file notes.txt --format jsonld --stdout
#     txt-to-rdf https://example.org/about --base https://acme.example/kb/
# ENVIRONMENT
#     ANTHROPIC_API_KEY   Anthropic API key (required; falls back to repo .env).
#     ST_LOG_LEVEL        debug | info (default) | warn | error
# EXIT STATUS
#     0 graph built; 1 no text could be obtained from the source.
#     2 usage error (bad option, missing argument, invalid value).
#     3 missing dep/key, API error, bad ontology, or rejected model output;
#     4 model refusal; 130 interrupted.
# KEYWORDS
#     rdf triples knowledge graph turtle ntriples json-ld owl semantic web ontology
#     subject predicate object linked data schema.org foaf dublin core extraction
# SEE ALSO
#     extract-url - nlp-extract - st-man
# MANPAGE <<<

import argparse
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
from dataclasses import asdict, dataclass, fields
from urllib.parse import urlsplit

LOG = logging.getLogger("txt-to-rdf")

DEFAULT_MODEL = "claude-opus-4-8"
DEFAULT_BASE = "https://faz.ai/kb/"
DEFAULT_ONTOLOGY = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ontology.ttl")

# Vocabularies always available to the model and bound on the graph. Keeping this
# list fixed (rather than only binding what the model declares) means common
# predicates resolve even if the model forgets to declare their prefix.
DEFAULT_NS = {
    "rdf": "http://www.w3.org/1999/02/22-rdf-syntax-ns#",
    "rdfs": "http://www.w3.org/2000/01/rdf-schema#",
    "owl": "http://www.w3.org/2002/07/owl#",
    "xsd": "http://www.w3.org/2001/XMLSchema#",
    "schema": "https://schema.org/",
    "foaf": "http://xmlns.com/foaf/0.1/",
    "dct": "http://purl.org/dc/terms/",
    "skos": "http://www.w3.org/2004/02/skos/core#",
}

FORMATS = {  # CLI name -> (rdflib serializer, file extension)
    "turtle": ("turtle", "ttl"),
    "ntriples": ("nt", "nt"),
    "jsonld": ("json-ld", "jsonld"),
    "xml": ("xml", "rdf"),
}

# JSON Schema for structured outputs. Every field is required and present (empty
# string when N/A) so it satisfies strict json_schema validation.
TRIPLE_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "namespaces": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "prefix": {"type": "string"},
                    "iri": {"type": "string"},
                },
                "required": ["prefix", "iri"],
            },
        },
        "triples": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "subject": {"type": "string"},
                    "predicate": {"type": "string"},
                    "object": {"type": "string"},
                    "object_kind": {"type": "string", "enum": ["iri", "literal"]},
                    "datatype": {"type": "string"},
                    "language": {"type": "string"},
                },
                "required": [
                    "subject", "predicate", "object",
                    "object_kind", "datatype", "language",
                ],
            },
        },
    },
    "required": ["namespaces", "triples"],
}


class ExtractionError(ValueError):
    """Untrusted model output failed structural or semantic verification."""


@dataclass(frozen=True)
class Namespace:
    prefix: str
    iri: str


@dataclass(frozen=True)
class Triple:
    subject: str
    predicate: str
    object: str
    object_kind: str
    datatype: str
    language: str


@dataclass(frozen=True)
class Extraction:
    namespaces: tuple[Namespace, ...]
    triples: tuple[Triple, ...]


def parse_extraction(raw: str) -> Extraction:
    """Strict JSON decode and closed, typed parse matching TRIPLE_SCHEMA."""
    def reject_constant(value):
        raise ValueError(f"{value} is not a JSON value")

    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate key {key!r}")
            result[key] = value
        return result

    def closed(value, names, path):
        if not isinstance(value, dict):
            raise ExtractionError(f"{path}: expected object")
        unknown = set(value) - set(names)
        missing = set(names) - set(value)
        if unknown:
            raise ExtractionError(f"{path}: unknown fields {sorted(unknown)}")
        if missing:
            raise ExtractionError(f"{path}: missing fields {sorted(missing)}")

    def records(value, cls, path):
        if not isinstance(value, list):
            raise ExtractionError(f"{path}: expected array")
        names = [f.name for f in fields(cls)]
        result = []
        for i, item in enumerate(value):
            loc = f"{path}[{i}]"
            closed(item, names, loc)
            for name in names:
                if not isinstance(item[name], str):
                    raise ExtractionError(f"{loc}.{name}: expected string")
            if cls is Triple and item["object_kind"] not in {"iri", "literal"}:
                raise ExtractionError(f"{loc}.object_kind: expected iri or literal")
            result.append(cls(**item))
        return tuple(result)

    if not isinstance(raw, str):
        raise ExtractionError("response text: expected string")
    try:
        value = json.loads(raw, object_pairs_hook=unique_object, parse_constant=reject_constant)
    except (ValueError, RecursionError) as exc:
        raise ExtractionError(f"invalid JSON: {exc}") from None
    closed(value, ("namespaces", "triples"), "reply")
    return Extraction(records(value["namespaces"], Namespace, "namespaces"),
                      records(value["triples"], Triple, "triples"))


def validate_namespaces(data: Extraction, base: str) -> None:
    """Reject invalid declarations and attempts to redefine trusted prefixes."""
    known = dict(DEFAULT_NS, base=base)
    for i, entry in enumerate(data.namespaces):
        prefix, iri = entry.prefix.strip(), entry.iri.strip()
        if not re.fullmatch(r"[A-Za-z][\w.-]*", prefix):
            raise ExtractionError(f"namespaces[{i}].prefix: invalid prefix")
        try:
            absolute = bool(urlsplit(iri).scheme)
        except ValueError:
            absolute = False
        if not absolute or re.search(r'[\s<>"{}|^`\\]', iri):
            raise ExtractionError(f"namespaces[{i}].iri: expected absolute IRI")
        if prefix in known and known[prefix] != iri:
            raise ExtractionError(f"namespaces[{i}]: cannot shadow prefix {prefix!r}")
        known[prefix] = iri


def triple_problem(t: Triple) -> str | None:
    """Return an explicit recovery reason for an unusable RDF statement."""
    for name in ("subject", "predicate", "object"):
        if not getattr(t, name).strip():
            return f"{name}: must be non-empty"
    dtype, lang = t.datatype.strip(), t.language.strip()
    if dtype and lang:
        return "datatype and language cannot both be set"
    if t.object_kind != "literal" and (dtype or lang):
        return "datatype/language require object_kind literal"
    identifiers = [t.subject, t.predicate]
    if t.object_kind == "iri":
        identifiers.append(t.object)
    if dtype:
        identifiers.append(dtype)
    if any(re.search(r'[<>"{}|^`\\\x00-\x1f]', value.strip()) for value in identifiers):
        return "subject/predicate/IRI object/datatype must be IRI identifiers, not literals"
    if lang and not re.fullmatch(r"[A-Za-z]+(?:-[A-Za-z0-9]+)*", lang):
        return "language: invalid language tag"
    return None

SYSTEM_PROMPT = """\
You are an information-extraction engine that turns prose into RDF triples for a \
knowledge graph. Read the supplied text and emit the facts it states as \
subject-predicate-object triples, following these rules:

IDENTIFIERS
- Write subjects, predicates, and IRI-objects as CURIEs (prefix:local) or absolute \
IRIs. Use the predefined prefix `base:` for entities the text is about — mint a \
stable, lowercase, underscore-or-hyphen slug from the entity's name \
(e.g. base:marie_curie, base:nobel_prize_in_physics).
- Reuse standard vocabularies wherever they fit instead of inventing terms: \
rdf, rdfs, owl, schema (schema.org), foaf, dct (Dublin Core Terms), skos. \
Only invent a `base:`-namespaced predicate when no standard term is appropriate.
- The prefixes rdf, rdfs, owl, xsd, schema, foaf, dct, skos, and base are \
predefined — you do NOT need to declare them in `namespaces`. Declare ONLY any \
ADDITIONAL prefix you choose to use, giving its full IRI.

TYPING & LABELS
- For every entity, emit an rdf:type triple (use a schema.org class such as \
schema:Person / schema:Organization / schema:Place / schema:CreativeWork / \
schema:Event when reasonable) and an rdfs:label triple with its human-readable name.

LITERALS
- For data values (names, dates, counts, amounts, descriptions) set \
object_kind="literal". Set datatype to an xsd type when the value is structured: \
xsd:date (YYYY-MM-DD), xsd:gYear (YYYY), xsd:integer, xsd:decimal, xsd:boolean. \
For plain human-language strings leave datatype="" and set language to a BCP-47 \
tag (e.g. "en") when known; otherwise leave language="".
- For relationships between two entities set object_kind="iri" and leave \
datatype and language as "".

FIDELITY
- Assert only what the text supports. Do not invent facts, dates, or links. \
Prefer fewer, accurate triples over speculative ones. Resolve pronouns to the \
entity they refer to so triples are self-contained.

Return your answer ONLY through the required structured-output schema."""


def slug(text: str) -> str:
    s = re.sub(r"[^A-Za-z0-9]+", "_", (text or "").strip().lower()).strip("_")
    return s or "_blank"


def read_source(args) -> str:
    """Return the input text from --file, stdin (-), or a URL (via extract-url)."""
    if args.file:
        try:
            return open(args.file, "r", encoding="utf-8", errors="replace").read()
        except OSError as e:
            LOG.error("cannot read --file %s: %s", args.file, e)
            sys.exit(1)
    if args.source == "-":
        return sys.stdin.read()
    # Otherwise treat the positional as a URL and delegate fetching to extract-url,
    # which already handles requests/trafilatura + a headless fallback and clean text.
    root = os.environ.get("ST_ROOT") or os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    )
    extract = os.path.join(root, "bin", "extract-url")
    if not (args.source or "").lower().startswith(("http://", "https://")):
        LOG.error("not a URL and no --file/-: %r (give a URL, --file PATH, or -)", args.source)
        sys.exit(1)
    if not os.path.exists(extract):
        LOG.error("URL input needs the sibling extract-url tool at %s", extract)
        sys.exit(3)
    LOG.info("fetching via extract-url: %s", args.source)
    try:
        out = subprocess.run(
            [extract, args.source, "--stdout", "--no-header"],
            capture_output=True, text=True, timeout=180,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        LOG.error("extract-url failed: %s", e)
        sys.exit(1)
    if out.returncode != 0 or not out.stdout.strip():
        LOG.error("extract-url returned no text (%s)", (out.stderr or "").strip()[:200])
        sys.exit(1)
    return out.stdout


def load_api_key() -> str:
    key = os.environ.get("ANTHROPIC_API_KEY")
    if key:
        return key
    root = os.environ.get("ST_ROOT")
    env_path = os.path.join(root, ".env") if root else None
    if env_path and os.path.exists(env_path):
        for line in open(env_path, encoding="utf-8", errors="replace"):
            if line.startswith("ANTHROPIC_API_KEY="):
                return line.split("=", 1)[1].strip().strip("\"'")
    LOG.error("ANTHROPIC_API_KEY not set (env or .env). Get one at https://console.anthropic.com/")
    sys.exit(3)


def extract_triples(text: str, model: str, base: str) -> Extraction:
    """Make one bounded API call and verify its untrusted response.

    ARCHITECTURAL REQUIREMENT: LLMs will always produce some form of error.
    Absence of output verification is a design defect, not a runtime bug.
    All LLM output must be treated as untrusted and validated explicitly.
    """
    try:
        import anthropic
    except ImportError:
        LOG.error("the 'anthropic' package is required (pip install anthropic)")
        sys.exit(3)

    client = anthropic.Anthropic(api_key=load_api_key(), max_retries=0)
    user = (
        f"The predefined `base:` prefix maps to <{base}>.\n\n"
        f"Extract RDF triples from the following text:\n\n{text}"
    )
    LOG.info("extracting triples with %s (%d chars in)", model, len(text))
    try:
        # Stream so a large triple set doesn't hit the SDK's non-streaming timeout.
        with client.messages.stream(
            model=model,
            max_tokens=32000,
            thinking={"type": "adaptive"},
            output_config={
                "effort": "high",
                "format": {"type": "json_schema", "schema": TRIPLE_SCHEMA},
            },
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": user}],
        ) as stream:
            msg = stream.get_final_message()
    except anthropic.APIStatusError as e:
        LOG.error("Anthropic API error %s: %s", getattr(e, "status_code", "?"), e)
        sys.exit(3)
    except anthropic.APIConnectionError as e:
        LOG.error("network error reaching the Anthropic API: %s", e)
        sys.exit(3)

    if msg.stop_reason == "refusal":
        LOG.error("model declined to process this text (stop_reason=refusal)")
        sys.exit(4)

    if msg.stop_reason == "max_tokens":
        raise ExtractionError("model output truncated (max_tokens)")
    if msg.stop_reason != "end_turn":
        raise ExtractionError(f"unexpected stop_reason: {msg.stop_reason}")
    texts = [b.text for b in msg.content if b.type == "text"]
    if len(texts) != 1:
        raise ExtractionError(f"expected exactly one text block, got {len(texts)}")
    data = parse_extraction(texts[0])
    validate_namespaces(data, base)
    u = getattr(msg, "usage", None)
    if u is not None:
        LOG.debug("tokens in=%s out=%s", getattr(u, "input_tokens", "?"),
                  getattr(u, "output_tokens", "?"))
    return data


def build_graph(data: Extraction, base: str):
    from rdflib import Graph, Literal, Namespace as RDFNamespace, URIRef

    g = Graph()
    nsmap = dict(DEFAULT_NS)
    nsmap["base"] = base
    validate_namespaces(data, base)
    for entry in data.namespaces:
        nsmap[entry.prefix.strip()] = entry.iri.strip()
    for pfx, iri in nsmap.items():
        g.namespace_manager.bind(pfx, RDFNamespace(iri), replace=True)

    def to_iri(token: str) -> URIRef:
        token = (token or "").strip()
        if re.match(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://", token) or token.startswith("urn:"):
            return URIRef(token)
        if ":" in token:
            pfx, local = token.split(":", 1)
            if pfx in nsmap:
                return URIRef(nsmap[pfx] + local)
            return URIRef(nsmap["base"] + slug(token))  # unknown prefix -> mint under base
        return URIRef(nsmap["base"] + slug(token))

    kept, skipped = 0, 0
    for i, t in enumerate(data.triples):
        problem = triple_problem(t)
        if problem:
            LOG.warning("skipping triple[%d]: %s", i, problem)
            skipped += 1
            continue
        s = to_iri(t.subject)
        p = to_iri(t.predicate)
        if t.object_kind == "literal":
            dtype, lang = t.datatype.strip(), t.language.strip()
            o = Literal(t.object, datatype=to_iri(dtype) if dtype else None,
                        lang=lang or None)
        else:
            o = to_iri(t.object)
        g.add((s, p, o))
        kept += 1
    LOG.info("built graph: %d kept, %d skipped, %d prefixes", kept, skipped, len(nsmap))
    if data.triples and not kept:
        raise ExtractionError("no valid triples")
    return g, nsmap, kept, skipped


def main() -> None:
    logging.basicConfig(
        level=getattr(logging, os.environ.get("ST_LOG_LEVEL", "info").upper(), logging.INFO),
        format="%(levelname)-5s %(name)s: %(message)s",
    )

    p = argparse.ArgumentParser(add_help=True, description="Map text to a validated RDF graph.")
    p.add_argument("source", nargs="?", default=None, help="URL, or - for stdin")
    p.add_argument("--file", help="read text from a local file")
    p.add_argument("--format", choices=list(FORMATS), default="turtle")
    p.add_argument("--base", default=DEFAULT_BASE, help="base IRI for minted entities")
    p.add_argument("--model", default=DEFAULT_MODEL)
    p.add_argument("--max-chars", type=int, default=0, help="cap input length (0 = no cap)")
    p.add_argument("--no-header", action="store_true", help="omit provenance comment block")
    p.add_argument("--ontology", nargs="?", const=DEFAULT_ONTOLOGY, default=None,
                   metavar="PATH", help="merge the OWL core ontology (default: shipped)")
    p.add_argument("--reason", action="store_true",
                   help="materialize OWL 2 RL entailments (owlrl); implies --ontology")
    p.add_argument("-o", "--out", help="output directory")
    p.add_argument("--stdout", action="store_true", help="print the graph to stdout")
    args = p.parse_args()

    if not args.file and not args.source:
        p.error("need a URL, --file PATH, or - (stdin)")

    base = args.base
    if not base.endswith(("/", "#")):
        base += "/"

    text = read_source(args)
    if not text.strip():
        LOG.error("no text obtained from the source")
        sys.exit(1)
    if args.max_chars and len(text) > args.max_chars:
        LOG.warning("input is %d chars; truncating to --max-chars=%d (facts past the "
                    "cut are dropped)", len(text), args.max_chars)
        text = text[: args.max_chars]

    try:
        data = extract_triples(text, args.model, base)
        graph, nsmap, n_kept, n_skipped = build_graph(data, base)
    except ExtractionError as exc:
        LOG.error("model output rejected: %s", exc)
        sys.exit(3)

    # Optional: merge the OWL core ontology (TBox) and/or materialize entailments.
    ontology_path = args.ontology or (DEFAULT_ONTOLOGY if args.reason else None)
    if ontology_path:
        if not os.path.exists(ontology_path):
            LOG.error("ontology not found: %s", ontology_path)
            sys.exit(3)
        before = len(graph)
        from rdflib.exceptions import ParserError
        from rdflib.plugins.parsers.notation3 import BadSyntax
        try:
            graph.parse(ontology_path, format="turtle")
        except (OSError, ValueError, SyntaxError, ParserError, BadSyntax) as exc:
            LOG.error("cannot load ontology %s: %s", ontology_path, exc)
            sys.exit(3)
        LOG.info("merged ontology %s (+%d axioms)", os.path.basename(ontology_path),
                 len(graph) - before)
    if args.reason:
        try:
            import owlrl
        except ImportError:
            LOG.error("--reason needs the 'owlrl' package (pip install owlrl)")
            sys.exit(3)
        before = len(graph)
        owlrl.DeductiveClosure(owlrl.OWLRL_Semantics).expand(graph)
        LOG.info("reasoned (OWL 2 RL): %d -> %d triples (+%d entailed)",
                 before, len(graph), len(graph) - before)
    n_triples = len(graph)

    serializer, ext = FORMATS[args.format]
    body = graph.serialize(format=serializer)
    if isinstance(body, bytes):
        body = body.decode("utf-8")

    src_sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    run_id = os.environ.get("ST_RUN_ID", "local")
    header = ""
    if not args.no_header and args.format in ("turtle", "ntriples"):
        src = args.file or args.source
        header = (
            f"# Generated by txt-to-rdf (super-tools)\n"
            f"# Source     : {src}\n"
            f"# Model       : {args.model}\n"
            f"# Run id      : {run_id}\n"
            f"# Base IRI    : {base}\n"
            f"# Triples     : {n_triples}\n"
            f"# Source SHA-256: {src_sha}\n\n"
        )
    rdf_text = header + body

    if args.stdout:
        sys.stdout.write(rdf_text if rdf_text.endswith("\n") else rdf_text + "\n")
        return

    # Run-stamped output dir, mirroring the other tools.
    if args.out:
        out_dir = args.out
    else:
        var = os.environ.get("ST_VAR") or os.path.join(
            os.environ.get("ST_ROOT", os.getcwd()), "var")
        out_dir = os.path.join(var, "out", "txt-to-rdf", run_id)
    os.makedirs(out_dir, exist_ok=True)

    graph_path = os.path.join(out_dir, f"graph.{ext}")
    with open(graph_path, "w", encoding="utf-8") as f:
        f.write(rdf_text if rdf_text.endswith("\n") else rdf_text + "\n")
    with open(os.path.join(out_dir, "triples.json"), "w", encoding="utf-8") as f:
        json.dump(asdict(data), f, ensure_ascii=False, indent=2)
    with open(os.path.join(out_dir, "source.txt"), "w", encoding="utf-8") as f:
        f.write(text)
    with open(os.path.join(out_dir, "meta.json"), "w", encoding="utf-8") as f:
        json.dump({
            "source": args.file or args.source,
            "model": args.model,
            "format": args.format,
            "base": base,
            "run_id": run_id,
            "source_sha256": src_sha,
            "n_triples": n_triples,
            "n_kept": n_kept,
            "n_skipped": n_skipped,
            "n_namespaces": len(nsmap),
            "ontology": os.path.basename(ontology_path) if ontology_path else None,
            "reasoned": bool(args.reason),
        }, f, ensure_ascii=False, indent=2)

    LOG.info("wrote %d triples -> %s", n_triples, graph_path)
    print(out_dir)  # data on stdout: the path we produced (pipe-friendly)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
