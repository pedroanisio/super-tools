# rdf-article-pdf

Part of [super-tools](../../README.md).

Compose a **publication-grade article** from a `pos-to-rdf` graph and render it to
PDF.

Pipeline:

1. **Cherry-pick** the salient facts from the TTL — the reified `rdf:Statement`
   triples (subject/predicate/object, ordered by `prop:seq`) plus the concept and
   property label dictionaries.
2. **Compose** — hand that fact sheet to Claude (Opus 4.8, structured output) with
   a journalism brief; the model reconciles the facts into one coherent account,
   discards noise and contradictions, and writes a complete, extended article.
3. **Render** with ReportLab — masthead, standfirst, a key-facts card, justified
   body with section heads and a pull quote, and a drawn timeline of the key
   moments.

The finished PDF contains only the article: no provenance, run ids, model names,
or commentary about how the source was processed.

> This tool calls the **Anthropic API**. Unlike its deterministic sibling
> `rdf-prose-pdf`, it needs `ANTHROPIC_API_KEY` — set it in the environment or in
> the repo-root `.env` (located via `ST_ROOT`).

## Usage

<!-- readme-example: skip: calls an LLM API (network and credentials) and needs graph.ttl -->
```sh
rdf-article-pdf graph.ttl                      # -> article.pdf beside the graph
rdf-article-pdf graph.ttl -o out.pdf --save-json
rdf-article-pdf graph.ttl --model claude-opus-4-8
```

The graph argument is required. A missing graph, or a path that is not an existing
file, is a usage error (exit 2, `graph not found: PATH`). Bad options, missing
arguments and invalid values also exit 2. A graph with no statements exits 1
and writes no PDF or JSON.

## Model output

The model's reply is untrusted. `article.py` parses it into typed dataclasses
and rejects malformed JSON, JSON nested too deeply to decode, unknown or
missing fields, wrong types, blank or control-character text, fewer or more
than 5–8 key facts or timeline entries, duplicate key-fact labels, timeline
text too long for the drawn diagram, a line break in a timeline marker, and
section bodies under 350 words (half the lower end of the 700–1000 words the
brief asks for). A refusal or a reply cut off at
the token limit is rejected too. On any of these the tool lists each problem on
stderr, writes no PDF or JSON, and exits with status 3. There is one request
per run and no retry.

An article of 350 words or more that falls outside 700–1000 is kept: the brief
says "roughly", so the range is a target rather than a limit. The tool prints
`rdf-article-pdf: warning: the article has N words …` on stderr and still
writes the PDF, unshortened.

<!-- readme-example: cwd=repo requires=rdflib -->
```sh
cd tools/rdf-article-pdf
python3 test_article.py   # stdlib only, no network
python3 test_main.py      # needs rdflib; no ReportLab, no network
```

## Install

<!-- readme-example: skip: creates a venv and installs packages -->
```sh
cd tools/rdf-article-pdf && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
```

The launcher prefers this tool-local `.venv`, then system `python3`. See
`st-man rdf-article-pdf` for the full manpage.
