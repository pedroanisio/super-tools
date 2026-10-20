---
disclaimer:
  notice: >-
    No information within this document should be taken for granted.
    Any statement or premise not backed by a real logical definition
    or verifiable reference may be invalid, erroneous, or a hallucination.
  generated_by: "Claude Opus 5.5 via Claude Code"
  date: "2026-10-14"
---

# pdf-to-text

Part of [super-tools](../../README.md).

Extracts the text of one or more PDFs with PyMuPDF.

By default it writes one `<name>.txt` per input under
`var/out/pdf-to-text/<run-id>/` and prints the paths. A `manifest.json` beside
them records the source path, SHA-256, pages, character count and mode.
`--stdout` streams the text instead.

Pages are separated by a form feed (U+000C). Image-only pages yield no text
unless `--ocr` is given, which needs the Tesseract engine installed.

<!-- readme-example: skip: needs report.pdf and scan.pdf, and an OCR engine for --ocr -->
```sh
pdf-to-text report.pdf                  # -> var/out/pdf-to-text/<run-id>/report.txt
pdf-to-text report.pdf --stdout -p 1-5  # pages 1-5 to stdout
pdf-to-text report.pdf --json --layout  # per-page JSON, position-sorted text
pdf-to-text scan.pdf --ocr --ocr-lang por+eng
```

The other flags:

- `-o/--output PATH`: a file for one input, a directory for several;
- `--page-markers`: a `----- page N -----` banner;
- `--password PW`: for an encrypted PDF.

Exit status:

- 0: text extracted;
- 1: bad input;
- 2: usage error (bad option, missing argument, invalid value);
- 3: a PDF yielded no text;
- 130: interrupted.

Install the dependencies listed in [requirements.txt](requirements.txt) into a
tool-local venv; the launcher prefers it, then the repo `.venv`, then `python3`:

<!-- readme-example: skip: creates a venv and installs packages -->
```sh
cd tools/pdf-to-text && uv venv .venv && uv pip install -r requirements.txt
```

The manpage is the `MANPAGE` block in [main.py](main.py). Read it with
`pdf-to-text --help` or `st-man pdf-to-text`.
