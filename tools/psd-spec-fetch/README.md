---
disclaimer:
  notice: >-
    No information within this document should be taken for granted.
    Any statement or premise not backed by a real logical definition
    or verifiable reference may be invalid, erroneous, or a hallucination.
  generated_by: "Claude Opus 5.5 via Claude Code"
  date: "2026-10-14"
---

# psd-spec-fetch

Part of [super-tools](../../README.md).

Fetches Adobe's Photoshop File Formats Specification (PSD/PSB) from
`https://www.adobe.com/devnet-apps/photoshop/fileformatashtml/`. It transcribes
the headings, paragraphs and tables to Markdown mechanically, and it does not
interpret or validate the spec.

The output carries a provenance block: URL, HTTP status, SHA-256, run id and
revision. It lands in `var/out/psd-spec-fetch/<run-id>/`, and the Markdown path
is printed on stdout.

If the default URL cannot be fetched, the tool retries an Internet Archive
snapshot of it; `--no-fallback` turns that off. Output is refused (exit 3)
unless the page contains the expected spec markers; `--allow-unverified` emits
it anyway.

<!-- readme-example: skip: talks to the network -->
```sh
psd-spec-fetch                        # -> var/out/psd-spec-fetch/<run-id>/psd_spec.md
psd-spec-fetch -o psd-spec.md --json  # + provenance.json beside it
psd-spec-fetch --save-html            # + the fetched bytes, source.html, beside it
```

The other flags are `--url URL` and `--timeout S` (default 30).

Exit status:

- 0: ok;
- 1: missing dependency;
- 2: usage error (bad option, missing argument, invalid value);
- 3: the content is not the expected spec;
- 4: the source could not be retrieved.

The Python dependencies are in [requirements.txt](requirements.txt). The
manpage is the `MANPAGE` block in [main.py](main.py). Read it with
`psd-spec-fetch --help` or `st-man psd-spec-fetch`.
