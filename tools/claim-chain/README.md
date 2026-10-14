# claim-chain

Part of [super-tools](../../README.md).

Reconstruct a `pos-annotate` `annotated.json` as **logic-bound chains of claims** —
one atomic subject/verb/object proposition per unit, each with entity anchors, a
logical connector to the next claim, and whatever metadata the source carries
(confidence, corroboration, temporal anchor, evidence citations).

Claims are extracted with the same mention-based Open-IE pass as the sibling
`pos-to-rdf` tool (noun-phrase chunks and named entities as the subject/object
units, a verb's trailing adposition folded into the predicate, negation
prefixed), degrading gracefully to a sentence-level SVO when the annotation has
no noun-phrase layer.

Two fixture shapes are detected automatically:

- **Single-paragraph investigative reports** (IANDE-style) — bullet / line-level
  claim units, inline `[conf 0.90]` evidence tags, embedded section headers.
- **Multi-paragraph narrative corpora** (novels, articles, books) — sentence-level
  claim units, discourse-marker connectors, paragraph-level section grouping.

## Usage

<!-- readme-example: skip: needs annotated.json from a pos-annotate run -->
```sh
claim-chain annotated.json                     # chain view (default)
claim-chain annotated.json --text              # prose with inline [Cxxxx] IDs
claim-chain annotated.json --json              # machine-readable Claim list
claim-chain annotated.json --rdf               # reified claims in Turtle
claim-chain annotated.json --all --out report.txt
claim-chain annotated.json --chain --para 6    # one paragraph
claim-chain annotated.json --chain --limit 50  # first N claims
```

The `--rdf` output uses `pos-to-rdf`'s `stmt:` vocabulary (`prop:seq`,
`prop:occursAt`, `prov:wasDerivedFrom`) plus `cc:connector` / `cc:section`, so a
claim chain merges cleanly with a `pos-to-rdf` graph of the same document.

Stdlib-only, offline, deterministic — no third-party dependencies. See
`st-man claim-chain` for the full manpage.
