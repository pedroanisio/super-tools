#!/usr/bin/env python3
"""
nlp-extract — extract every POS tag and named entity from a URL (or text).

Sibling to `extract-url` (a URL's readable text) and `page-archive`/`snapshot`
(the page itself). This takes the *readable text* of a page and runs it through
spaCy to produce a structured linguistic analysis:

  - POS:  every token's coarse Universal POS (NOUN, VERB, ...) and fine-grained
          Penn-Treebank tag (NN, VBD, ...), lemma, and character offsets, plus
          aggregate counts per tag.
  - NER:  every named entity (PERSON, ORG, GPE, DATE, MONEY, ...) with its label,
          a human description, character span, and aggregate counts.

Text sources (so it works on a URL, a file, or a pipe):
  - a URL            -> fetched here (requests + rotating UA -> trafilatura,
                       BeautifulSoup fallback; --render adds headless Chrome).
  - --file PATH      -> a local .txt (used as-is) or .html (text extracted).
  - - / stdin        -> raw text piped in, e.g. `extract-url URL --stdout | nlp-extract -`.

super-tools conventions
-----------------------
- Diagnostics -> stderr (Python ``logging``; level via ``ST_LOG_LEVEL``). The one
  line on stdout is data: the output directory path (or, with --stdout, the JSON).
- Output lands run-stamped under ``var/out/nlp-extract/<run-id>/`` (``ST_VAR`` /
  ``ST_RUN_ID`` from the launcher): nlp.json, entities.csv, summary.md, text.txt.

Dependencies
------------
    pip install spacy spacy-transformers requests trafilatura beautifulsoup4 lxml
    python -m spacy download en_core_web_trf     # default: RoBERTa transformer (accurate)
    python -m spacy download en_core_web_sm      # fast fallback if trf isn't installed
    # GPU is used automatically when available (great for trf); needs cupy:
    #   pip install "cupy-cuda12x"               # match your CUDA; else runs on CPU
    # optional, only for --render:  pip install playwright && playwright install chromium

Exit codes
----------
    0    analyzed
    4    no text could be obtained from the source
    3    the spaCy model is not installed (message says how to get it)
    130  interrupted
"""

from __future__ import annotations

# MANPAGE >>>
# NAME
#     nlp-extract — extract all POS tags and named entities (NER) from a URL or text
# NEEDS
#     binary: python3; spaCy packages and language model; Chromium for render mode; credential: none; service: target website for URL inputs.
# SYNOPSIS
#     nlp-extract (URL | --file PATH | -) [--model NAME] [--render] [--raw]
#                 [--no-tokens] [--include-text] [--max-chars N]
#                 [-o DIR] [--stdout]
# DESCRIPTION
#     Obtains the readable text of a source and runs spaCy over it to extract a
#     full part-of-speech tagging and named-entity recognition pass. The default
#     model is the accurate RoBERTa transformer pipeline en_core_web_trf (falling
#     back to en_core_web_sm if it is not installed), and a GPU is used when
#     available. For every token it records the coarse Universal POS, the
#     fine-grained tag, the lemma and character offsets; for every entity the
#     label, a description, and its span — plus per-tag and per-label counts and
#     self-documenting legends.
#     Before analysis the text is cleaned so the tags reflect prose, not citation
#     apparatus: everything from the first end-matter heading (References, See
#     also, Bibliography, ...) is trimmed and inline markers like [12] /
#     [citation needed] are removed (disable with --raw). nlp.json records what
#     was cut.
#     The text source is a URL (fetched via requests+trafilatura, with a
#     headless-Chrome --render fallback), a local file (--file; .html is reduced
#     to text), or stdin (-) so it pipes from `extract-url`. Output lands
#     run-stamped under var/out/nlp-extract/<run-id>/ (nlp.json, entities.csv,
#     summary.md, text.txt); the directory path is printed on stdout.
# OPTIONS
#     --model NAME        spaCy model (default: en_core_web_trf, the transformer
#                         pipeline; falls back to en_core_web_sm if not installed)
#     --file PATH         analyze a local file instead of a URL (.txt or .html)
#     -                   read the text to analyze from stdin
#     --render            for a URL, add a headless-Chrome fallback (needs playwright)
#     --raw               skip text cleaning (keep references + citation markers)
#     --no-tokens         omit the per-token list (keep entities + all counts)
#     --include-text      embed the analyzed text inside nlp.json
#     --max-chars N       analyze only the first N characters (0 = no limit)
#     -o, --output DIR    output directory (default under var/out/nlp-extract/<run-id>/)
#     --stdout            write nlp.json to stdout instead of printing the dir path
# ENVIRONMENT
#     ST_VAR, ST_RUN_ID, ST_LOG_LEVEL — set by the launcher.
# EXIT STATUS
#     0    analyzed
#     1    dependency missing (requests or spaCy missing)
#     2    usage error (bad option, missing argument, invalid value)
#     3    model not installed
#     4    no text obtained
#     130  interrupted
# KEYWORDS
#     nlp spacy pos part-of-speech tagging ner named-entity entities lemma
#     tokenize linguistics text url article extract tags language transformer
#     roberta en-core-web-trf gpu accuracy model
# SEE ALSO
#     extract-url - page-archive - st-man
# MANPAGE <<<

import argparse
import csv
import hashlib
import json
import logging
import os
import re
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

# ---------------------------------------------------------------------------
# super-tools runtime: var/ output, per-run id, stderr logging.
# ST_VAR / ST_RUN_ID are set by the launcher; fall back for direct invocation.
# ---------------------------------------------------------------------------
TOOL = "nlp-extract"
VAR = Path(os.environ.get("ST_VAR") or Path(__file__).resolve().parents[2] / "var")
RUN_ID = os.environ.get("ST_RUN_ID") or (
    datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + os.urandom(3).hex()
)
os.environ["ST_RUN_ID"] = RUN_ID  # share the id with any child processes

logging.basicConfig(
    level=os.environ.get("ST_LOG_LEVEL", "info").upper(),
    format="%(levelname)s " + TOOL + ": %(message)s",
    stream=sys.stderr,
)
log = logging.getLogger(TOOL)

DEFAULT_MODEL = "en_core_web_trf"   # most accurate: a RoBERTa transformer pipeline
FALLBACK_MODEL = "en_core_web_sm"   # fast CNN model, used if the default isn't installed
MIN_CHARS = 1  # any non-empty text is analyzable; URL fetch escalates below this
_GPU_ACTIVE = False  # set by load_model(): True when a CUDA GPU (via cupy) is in use


def run_out_dir() -> Path:
    """Created, run-stamped output dir: var/out/nlp-extract/<run-id>/."""
    d = VAR / "out" / TOOL / RUN_ID
    d.mkdir(parents=True, exist_ok=True)
    return d


# --------------------------------------------------------------------------- #
# Text acquisition — URL, file, or stdin. Self-contained (no sibling tool
# required), but the stdin path makes `extract-url URL --stdout | nlp-extract -`
# work too, reusing extract-url's tougher fetching when you want it.
# --------------------------------------------------------------------------- #
_UA_FALLBACK = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


def _random_ua() -> str:
    """A realistic Chrome/Linux UA (rotating via fake-useragent if available)."""
    try:
        from fake_useragent import UserAgent  # optional
        return UserAgent(os="Linux", browsers="Chrome", platforms="desktop").random
    except Exception:
        return _UA_FALLBACK


def _browser_headers() -> dict:
    return {
        "User-Agent": _random_ua(),
        "Accept": ("text/html,application/xhtml+xml,application/xml;q=0.9,"
                   "image/avif,image/webp,*/*;q=0.8"),
        "Accept-Language": "en;q=0.9,pt;q=0.8",
        "Upgrade-Insecure-Requests": "1",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
    }


def _html_to_text(html: str, url: str | None = None) -> str:
    """Main-content text via trafilatura, falling back to all visible text."""
    try:
        import trafilatura
        text = trafilatura.extract(
            html, url=url, include_comments=False, include_tables=True,
            favor_recall=True,
        )
        if text and text.strip():
            return text.strip()
    except Exception as exc:  # trafilatura missing or failed -> fall through
        log.debug("trafilatura unavailable/failed: %s", exc)

    try:
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(html, "lxml")
        for tag in soup(["script", "style", "noscript", "template"]):
            tag.decompose()
        return soup.get_text(separator="\n", strip=True)
    except Exception as exc:
        log.debug("bs4 fallback failed: %s", exc)
        # Last resort: crude tag strip so a URL still yields *something*.
        return re.sub(r"<[^>]+>", " ", html)


def _fetch_render(url: str) -> tuple[str | None, dict]:
    """Render a JS-heavy page with headless Chrome (Playwright), bounded waits."""
    meta = {"method": "headless-chrome-render"}
    try:
        from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout
    except ImportError:
        log.warning("--render needs playwright (pip install playwright && "
                    "playwright install chromium); skipping render")
        meta["error"] = "playwright not installed"
        return None, meta
    try:
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch(channel="chrome", headless=True,
                                            args=["--no-sandbox"])
            except Exception:
                browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
            try:
                page = browser.new_context(user_agent=_random_ua()).new_page()
                page.goto(url, wait_until="domcontentloaded", timeout=30_000)
                try:
                    page.wait_for_load_state("networkidle", timeout=8_000)
                except PWTimeout:
                    pass
                html = page.content()
            finally:
                browser.close()
    except Exception as exc:
        meta["error"] = f"{type(exc).__name__}: {exc}"
        return None, meta
    return _html_to_text(html, url), meta


def fetch_url(url: str, *, render: bool = False, attempts: int = 3) -> tuple[str | None, dict]:
    """Fetch URL and return (readable_text, provenance-meta)."""
    meta: dict = {"source": "url", "url": url, "method": "requests+trafilatura"}
    try:
        import requests
    except ImportError:
        sys.exit("Missing dependency 'requests'. Install with: "
                 "pip install -r requirements.txt")

    referer = f"{urlparse(url).scheme}://{urlparse(url).netloc}/"
    sess = requests.Session()
    last_err = None
    for _ in range(attempts):
        try:
            headers = _browser_headers()
            headers["Referer"] = referer
            resp = sess.get(url, headers=headers, timeout=30, allow_redirects=True)
            meta["http_status"] = resp.status_code
            meta["final_url"] = resp.url
            meta["user_agent"] = headers["User-Agent"]
            resp.raise_for_status()
        except requests.RequestException as exc:
            last_err = exc
            continue  # rotate UA and retry
        resp.encoding = resp.apparent_encoding or resp.encoding
        text = _html_to_text(resp.text, url)
        if text and len(text) >= MIN_CHARS:
            return text, meta
        break  # got a page but no text -> try render if asked
    if last_err:
        meta["error"] = str(last_err)
        log.info("requests failed after %d tries: %s", attempts, last_err)

    if render:
        log.info("trying headless-Chrome render ...")
        text, rmeta = _fetch_render(url)
        meta.update({f"render_{k}": v for k, v in rmeta.items()})
        if text and len(text) >= MIN_CHARS:
            meta["method"] = "headless-chrome-render"
            return text, meta
    return None, meta


def read_file(path: Path) -> tuple[str, dict]:
    """Read a local file as analysis text; .html/.htm is reduced to readable text."""
    raw = path.read_text(encoding="utf-8", errors="replace")
    meta = {"source": "file", "path": str(path)}
    if path.suffix.lower() in (".html", ".htm", ".xhtml"):
        meta["method"] = "file-html+trafilatura"
        return _html_to_text(raw), meta
    meta["method"] = "file-text"
    return raw, meta


def read_stdin() -> tuple[str, dict]:
    """Read the text to analyze from stdin (the pipe-from-extract-url path)."""
    return sys.stdin.read(), {"source": "stdin", "method": "stdin"}


def acquire_text(args: argparse.Namespace) -> tuple[str | None, dict]:
    """Resolve the text source from the CLI args -> (text, provenance-meta)."""
    if args.file:
        return read_file(args.file)
    src = args.source
    if src in (None, "-"):
        if src is None and sys.stdin.isatty():
            return None, {"source": "none",
                          "error": "no URL/--file given and stdin is a terminal"}
        return read_stdin()
    if re.match(r"^https?://", src, re.I):
        return fetch_url(src, render=args.render)
    p = Path(src)
    if p.exists():
        return read_file(p)
    return None, {"source": "unknown",
                  "error": f"'{src}' is neither an http(s) URL nor an existing file"}


# --------------------------------------------------------------------------- #
# Text cleaning — strip citation apparatus so POS/NER reflect PROSE, not the
# bibliography. On a Wikipedia article the reference list can be ~half the text
# and dominates the counts (publication dates -> DATE, authors -> PERSON,
# publishers -> ORG). Default-on; --raw disables it.
# --------------------------------------------------------------------------- #
# End-of-article headings: everything from the first one onward is end-matter
# (references, bibliographies, see-also/category lists) rather than prose.
_END_MATTER = {
    "see also", "notes", "references", "citations", "sources", "footnotes",
    "bibliography", "further reading", "external links", "works cited",
    "explanatory notes", "general references", "notes and references",
    "references and notes", "sources and notes", "primary sources",
}
# Inline editorial/citation markers that are never prose.
_CITATION_MARKERS = re.compile(
    r"\[\s*\d+\s*\]"                       # [12]
    r"|\[\s*[a-z]\s*\]"                    # [a]   (letter footnotes)
    r"|\[\s*(?:citation needed|clarification needed|page needed|update|sic|"
    r"verification needed|full citation needed|dead link|when\?|who\?|"
    r"by whom\?|according to whom\?|note \d+)\s*\]",
    re.I,
)


def clean_text(text: str) -> tuple[str, dict]:
    """Drop end-matter and inline citation markers; return (text, what-was-removed)."""
    info: dict = {"applied": True, "chars_before": len(text)}
    lines = text.split("\n")
    cut = None
    for i, ln in enumerate(lines):
        if ln.strip().rstrip(":").lower() in _END_MATTER:
            cut = i
            break
    # Only cut if a real heading is found with enough prose before it (so we
    # never gut a short doc that merely opens with one of these words).
    if cut is not None and cut >= 5:
        info["cut_heading"] = lines[cut].strip()
        info["lines_removed"] = len(lines) - cut
        lines = lines[:cut]
    text = "\n".join(lines)
    text, n = _CITATION_MARKERS.subn("", text)
    info["citation_markers_removed"] = n
    text = re.sub(r"[ \t]+\n", "\n", text)     # trailing spaces
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    info["chars_after"] = len(text)
    return text, info


# --------------------------------------------------------------------------- #
# NLP — load the model, run POS + NER.
# --------------------------------------------------------------------------- #
class ModelMissing(RuntimeError):
    """Raised when the requested spaCy model is not installed."""


def load_model(name: str):
    """Load a spaCy model for POS+NER (parser disabled, sentencizer added)."""
    try:
        import spacy
    except ImportError:
        sys.exit("Missing dependency 'spacy'. Install with: "
                 "pip install -r requirements.txt")
    # Use the GPU if one is available — transformer models (en_core_web_trf)
    # benefit greatly. A no-op falling back to CPU when cupy/CUDA isn't present.
    global _GPU_ACTIVE
    try:
        _GPU_ACTIVE = bool(spacy.prefer_gpu())
    except Exception:
        _GPU_ACTIVE = False
    try:
        # The parser is the slowest component and we don't need a dependency
        # tree for POS/NER; a rule-based sentencizer still gives sentence counts.
        nlp = spacy.load(name, exclude=["parser"])
    except OSError as exc:
        raise ModelMissing(name) from exc
    if "senter" not in nlp.pipe_names and "sentencizer" not in nlp.pipe_names:
        nlp.add_pipe("sentencizer")
    return nlp


def analyze(text: str, nlp, *, include_tokens: bool = True) -> dict:
    """Run the pipeline and return a structured POS + NER analysis."""
    import spacy  # for spacy.explain (label/tag descriptions)

    # spaCy refuses very long docs by default (memory guard); raise the ceiling
    # to fit this text rather than crash.
    if len(text) + 1 > nlp.max_length:
        nlp.max_length = len(text) + 1
        log.warning("raised model max_length to %d for a long document", nlp.max_length)

    doc = nlp(text)

    pos_counts: Counter = Counter()
    tag_counts: Counter = Counter()
    tokens: list[dict] = []
    for tok in doc:
        if tok.is_space:
            continue
        pos_counts[tok.pos_] += 1
        tag_counts[tok.tag_] += 1
        if include_tokens:
            tokens.append({
                "i": tok.i,
                "text": tok.text,
                "lemma": tok.lemma_,
                "pos": tok.pos_,            # coarse Universal POS
                "tag": tok.tag_,            # fine-grained (e.g. Penn Treebank)
                "start": tok.idx,
                "end": tok.idx + len(tok.text),
                "is_stop": tok.is_stop,
                "is_alpha": tok.is_alpha,
                "is_punct": tok.is_punct,
                "like_num": tok.like_num,
                "ent_type": tok.ent_type_ or None,
            })

    entities: list[dict] = []
    entity_counts: Counter = Counter()
    unique: dict[str, Counter] = {}
    for ent in doc.ents:
        entity_counts[ent.label_] += 1
        unique.setdefault(ent.label_, Counter())[ent.text] += 1
        entities.append({
            "text": ent.text,
            "label": ent.label_,
            "description": spacy.explain(ent.label_),
            "start": ent.start_char,
            "end": ent.end_char,
            "start_token": ent.start,
            "end_token": ent.end,
        })

    n_tokens = sum(pos_counts.values())
    n_sents = sum(1 for _ in doc.sents)

    result: dict = {
        "counts": {
            "characters": len(text),
            "tokens": n_tokens,
            "sentences": n_sents,
            "entities": len(entities),
            "unique_entities": sum(len(c) for c in unique.values()),
            "pos_tags": len(pos_counts),
            "entity_labels": len(entity_counts),
        },
        "pos_counts": dict(pos_counts.most_common()),
        "tag_counts": dict(tag_counts.most_common()),
        "entity_counts": dict(entity_counts.most_common()),
        "unique_entities": {
            label: [{"text": t, "count": n} for t, n in c.most_common()]
            for label, c in sorted(unique.items())
        },
        "entities": entities,
        "legend": {
            "pos": {p: spacy.explain(p) for p in pos_counts},
            "tag": {t: spacy.explain(t) for t in tag_counts},
            "entity": {l: spacy.explain(l) for l in entity_counts},
        },
    }
    if include_tokens:
        result["tokens"] = tokens
    return result


# --------------------------------------------------------------------------- #
# Output rendering
# --------------------------------------------------------------------------- #
def build_document(text: str, source_meta: dict, analysis: dict, model_meta: dict,
                   *, include_text: bool) -> dict:
    """Assemble the full nlp.json document, provenance first."""
    doc: dict = {
        "tool": TOOL,
        "run_id": RUN_ID,
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": source_meta,
        "model": model_meta,
        "text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        **analysis,
    }
    if include_text:
        doc["text"] = text
    return doc


def write_entities_csv(path: Path, entities: list[dict]) -> None:
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["text", "label", "description", "start", "end"])
        for e in entities:
            w.writerow([e["text"], e["label"], e["description"] or "",
                        e["start"], e["end"]])


def _cleaning_line(c: dict | None) -> str:
    """One-line provenance of the text-cleaning pass for summary.md."""
    if not c or not c.get("applied"):
        return "- Cleaning: disabled (--raw)"
    bits = [f"{c['chars_before']:,} → {c['chars_after']:,} chars"]
    if c.get("cut_heading"):
        bits.append(f"cut from '{c['cut_heading']}' ({c.get('lines_removed', 0)} lines)")
    bits.append(f"{c.get('citation_markers_removed', 0)} citation markers removed")
    return "- Cleaned: " + "; ".join(bits)


def render_summary_md(doc: dict) -> str:
    """A human-readable digest of the analysis."""
    c = doc["counts"]
    src = doc["source"]
    lines = [
        f"# nlp-extract — {src.get('url') or src.get('path') or src.get('source')}",
        "",
        f"- Run id: `{doc['run_id']}`",
        f"- Generated: {doc['generated_at_utc']}",
        f"- Source method: {src.get('method', '—')}",
        _cleaning_line(src.get("cleaning")),
        f"- Model: {doc['model'].get('name')} "
        f"(v{doc['model'].get('version', '?')}, spaCy {doc['model'].get('spacy_version', '?')})",
        f"- Text SHA-256: `{doc['text_sha256']}`",
        "",
        "## Counts",
        "",
        f"| metric | value |",
        f"| --- | ---: |",
        f"| characters | {c['characters']:,} |",
        f"| tokens | {c['tokens']:,} |",
        f"| sentences | {c['sentences']:,} |",
        f"| entities | {c['entities']:,} |",
        f"| unique entities | {c['unique_entities']:,} |",
        "",
        "## Part-of-speech distribution (Universal POS)",
        "",
        "| POS | description | count |",
        "| --- | --- | ---: |",
    ]
    legend = doc["legend"]
    for pos, n in doc["pos_counts"].items():
        lines.append(f"| {pos} | {legend['pos'].get(pos) or '—'} | {n:,} |")

    lines += ["", "## Named entities by label", "",
              "| label | description | total | unique |",
              "| --- | --- | ---: | ---: |"]
    for label, n in doc["entity_counts"].items():
        uniq = len(doc["unique_entities"].get(label, []))
        lines.append(f"| {label} | {legend['entity'].get(label) or '—'} | {n:,} | {uniq} |")
    if not doc["entity_counts"]:
        lines.append("| — | (no entities found) | 0 | 0 |")

    lines += ["", "## Top entities", ""]
    top = sorted(
        ((label, e["text"], e["count"])
         for label, items in doc["unique_entities"].items() for e in items),
        key=lambda r: r[2], reverse=True,
    )[:25]
    if top:
        lines += ["| entity | label | count |", "| --- | --- | ---: |"]
        for label, txt, n in top:
            lines.append(f"| {txt} | {label} | {n} |")
    else:
        lines.append("_None found._")
    lines.append("")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _nonnegative_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid int value: {value!r}") from None
    if number < 0:
        raise argparse.ArgumentTypeError(f"must be >= 0 (got: {value})")
    return number


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=TOOL,
        description="Extract all POS tags and named entities (NER) from a URL or text.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("source", nargs="?", default=None,
                   help="URL to analyze, a local file path, or '-' for stdin "
                        "(default: read stdin if piped).")
    p.add_argument("--file", type=Path, default=None,
                   help="Analyze a local file (.txt used as-is; .html reduced to text).")
    p.add_argument("--model", default=None,
                   help=f"spaCy model to load (default: {DEFAULT_MODEL}, "
                        f"falling back to {FALLBACK_MODEL} if not installed).")
    p.add_argument("--render", action="store_true",
                   help="For a URL, add a headless-Chrome fallback (needs playwright).")
    p.add_argument("--raw", action="store_true",
                   help="Skip text cleaning (keep references, citation markers, end-matter).")
    p.add_argument("--no-tokens", action="store_true",
                   help="Omit the per-token list (keep entities and all counts).")
    p.add_argument("--include-text", action="store_true",
                   help="Embed the analyzed text inside nlp.json.")
    p.add_argument("--max-chars", type=_nonnegative_int, default=0,
                   help="Analyze only the first N characters (0 = no limit).")
    p.add_argument("-o", "--output", type=Path, default=None,
                   help="Output directory. Defaults under var/out/nlp-extract/<run-id>/.")
    p.add_argument("--stdout", action="store_true",
                   help="Write nlp.json to stdout instead of printing the dir path.")
    return p


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)

    try:
        text, source_meta = acquire_text(args)
    except KeyboardInterrupt:
        log.warning("aborted")
        return 130
    except FileNotFoundError as exc:
        log.error("%s", exc)
        return 4

    if not text or not text.strip():
        log.error("no text could be obtained (%s)",
                  source_meta.get("error") or source_meta.get("method") or "empty")
        return 4

    if args.raw:
        source_meta["cleaning"] = {"applied": False}
    else:
        text, clean_info = clean_text(text)
        source_meta["cleaning"] = clean_info
        if not text.strip():
            log.error("text was empty after cleaning; re-run with --raw to keep it")
            return 4
        log.info("cleaned: %d -> %d chars (cut '%s', removed %d ref lines, %d markers)",
                 clean_info["chars_before"], clean_info["chars_after"],
                 clean_info.get("cut_heading", "—"),
                 clean_info.get("lines_removed", 0),
                 clean_info["citation_markers_removed"])

    if args.max_chars and args.max_chars > 0 and len(text) > args.max_chars:
        log.info("truncating text to %d chars (was %d)", args.max_chars, len(text))
        text = text[: args.max_chars]
        source_meta["truncated_to"] = args.max_chars

    requested = args.model or DEFAULT_MODEL
    log.info("loading model %s ...", requested)
    chosen = requested
    try:
        nlp = load_model(requested)
    except ModelMissing:
        py = sys.executable
        # No explicit --model and the powerful default is absent -> fall back to
        # the small model rather than failing, but say how to get the default.
        if args.model is None and requested != FALLBACK_MODEL:
            log.warning("model '%s' not installed; falling back to '%s' "
                        "(get the default with: %s -m spacy download %s)",
                        requested, FALLBACK_MODEL, py, requested)
            try:
                nlp = load_model(FALLBACK_MODEL)
                chosen = FALLBACK_MODEL
            except ModelMissing:
                log.error("neither '%s' nor '%s' is installed. Get one with:\n"
                          "    %s -m spacy download %s", requested, FALLBACK_MODEL,
                          py, requested)
                return 3
        else:
            log.error("spaCy model '%s' is not installed. Get it with:\n"
                      "    %s -m spacy download %s", requested, py, requested)
            return 3

    model_meta = {
        "name": chosen,
        "version": nlp.meta.get("version"),
        "spacy_version": nlp.meta.get("spacy_version"),
        "lang": nlp.meta.get("lang"),
        "pipeline": nlp.pipe_names,
        "device": "gpu" if _GPU_ACTIVE else "cpu",
    }
    log.info("model %s ready on %s", chosen, model_meta["device"])

    log.info("analyzing %d chars ...", len(text))
    try:
        analysis = analyze(text, nlp, include_tokens=not args.no_tokens)
    except KeyboardInterrupt:
        log.warning("aborted")
        return 130

    doc = build_document(text, source_meta, analysis, model_meta,
                         include_text=args.include_text)

    out_dir = args.output or run_out_dir()
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "nlp.json"
    json_path.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    write_entities_csv(out_dir / "entities.csv", analysis["entities"])
    (out_dir / "summary.md").write_text(render_summary_md(doc), encoding="utf-8")
    (out_dir / "text.txt").write_text(text, encoding="utf-8")

    c = analysis["counts"]
    log.info("%d tokens, %d entities (%d unique) across %d POS tags, %d labels",
             c["tokens"], c["entities"], c["unique_entities"],
             c["pos_tags"], c["entity_labels"])

    if args.stdout:
        sys.stdout.write(json.dumps(doc, ensure_ascii=False, indent=2) + "\n")
        log.info("wrote artifacts to %s", out_dir)
    else:
        print(out_dir)  # data on stdout: the dir of artifacts we produced
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
