"""Optional derived layer: a mechanical HTML → Markdown transcription.

The pristine vendored bytes are always the artifact of record. When a catalog
file sets ``"derive": "markdown"``, this module additionally transcribes the
HTML into ``derived/<name>.md`` — headings, paragraphs, list items, definition
lists, ``<pre>`` blocks, and tables, in document order — with a provenance
frontmatter block, a disclaimer, and a **coverage ratio** (transcribed chars ÷
total document chars) so content loss is measurable rather than silent.

It does not interpret, validate, or correct the specification; it only
re-shapes the source's own text. Derived files are generated artifacts and are
regenerable from the pristine bytes — never hand-edit them.

Stdlib only: the extractor is an ``html.parser.HTMLParser`` subclass, so this
carries no BeautifulSoup dependency.
"""

from __future__ import annotations

import re
import textwrap
from dataclasses import dataclass
from html.parser import HTMLParser

_WS = re.compile(r"\s+")
SKIP_TAGS = {"script", "style", "head", "nav", "template", "noscript"}
TEXT_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6", "p", "li", "dt", "dd", "pre"}

DISCLAIMER = (
    "This document is a MECHANICAL EXTRACTION from the pristine vendored copy "
    "cited below. The generator does not interpret, validate, or correct the "
    "specification's content; it only transcribes headings, paragraphs, lists, "
    "definition lists, preformatted blocks, and tables. Any statement here is "
    "the source's, not the generator's. The authoritative artifact is the "
    "pristine file whose SHA-256 is recorded below; verify against it or the "
    "live source URL. This file is generated — never hand-edit it."
)


def decode(body: bytes, content_type: str) -> str:
    """Decode bytes to text, honouring a charset in the content-type if present."""
    m = re.search(r"charset=([\w\-]+)", content_type or "")
    if m:
        try:
            return body.decode(m.group(1), errors="replace")
        except LookupError:
            pass
    return body.decode("utf-8", errors="replace")


def derived_name(filename: str) -> str:
    stem = filename.rsplit(".", 1)[0] if "." in filename else filename
    return stem + ".md"


def _clean(text: str) -> str:
    return _WS.sub(" ", text.replace("\xa0", " ")).strip()


@dataclass
class Block:
    kind: str  # heading | para | li | dt | dd | pre | table
    level: int = 0  # heading depth when kind == "heading"
    text: str = ""
    rows: tuple = ()  # table rows when kind == "table"


class _Extractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[Block] = []
        self._skip = 0
        self._ctx: list[dict] = []  # open text containers (innermost last)
        self._tables: list[dict] = []  # open tables (innermost last)
        self._all_text: list[str] = []
        self.total_chars = 0
        self.captured_chars = 0

    # -- text container helpers --------------------------------------
    def _in_cell(self) -> bool:
        return bool(self._tables) and self._tables[-1]["cell"] is not None

    def _push_ctx(self, kind: str, level: int = 0) -> None:
        self._ctx.append({"kind": kind, "level": level, "parts": []})

    def _close_ctx_one(self) -> None:
        """Close the innermost text container; merge into parent or emit."""
        top = self._ctx.pop()
        if top["kind"] == "pre":
            text = "".join(top["parts"]).strip("\n")
            if text.strip():
                self.blocks.append(Block(kind="pre", text=text))
            return
        text = _clean("".join(top["parts"]))
        if not text:
            return
        if self._ctx:
            self._ctx[-1]["parts"].append(" " + text + " ")
        else:
            kind = top["kind"]
            if kind.startswith("h"):
                self.blocks.append(Block(kind="heading", level=top["level"], text=text))
            else:
                self.blocks.append(Block(kind=kind, text=text))

    def _close_ctx_while(self, kinds: tuple[str, ...]) -> None:
        while self._ctx and self._ctx[-1]["kind"] in kinds:
            self._close_ctx_one()

    def _close_all_ctx(self) -> None:
        while self._ctx:
            self._close_ctx_one()

    # -- table helpers -------------------------------------------------
    def _table_close_cell(self) -> None:
        t = self._tables[-1]
        if t["cell"] is not None:
            if t["row"] is None:
                t["row"] = []
            t["row"].append(_clean("".join(t["cell"])))
            t["cell"] = None

    def _table_close_row(self) -> None:
        t = self._tables[-1]
        self._table_close_cell()
        if t["row"] is not None:
            if any(c for c in t["row"]):
                t["rows"].append(tuple(t["row"]))
            t["row"] = None

    # -- parser events -------------------------------------------------
    def handle_starttag(self, tag: str, attrs) -> None:
        if tag in SKIP_TAGS:
            self._skip += 1
            return
        if self._skip:
            return

        # Inside a table cell everything is flattened into the cell text.
        if self._tables:
            if tag == "table":
                self._tables.append({"rows": [], "row": None, "cell": None, "nested": True})
            elif tag == "tr":
                self._table_close_row()
                self._tables[-1]["row"] = []
            elif tag in ("td", "th"):
                self._table_close_cell()
                if self._tables[-1]["row"] is None:
                    self._tables[-1]["row"] = []
                self._tables[-1]["cell"] = []
            elif tag == "br" and self._in_cell():
                self._tables[-1]["cell"].append("\n")
            return

        if tag == "table":
            self._close_all_ctx()
            self._tables.append({"rows": [], "row": None, "cell": None, "nested": False})
            return
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self._close_all_ctx()
            self._push_ctx(tag, level=int(tag[1]))
            return
        if tag == "p":
            self._close_ctx_while(("p", "h1", "h2", "h3", "h4", "h5", "h6"))
            self._push_ctx("p")
            return
        if tag == "li":
            self._close_ctx_while(("p", "h1", "h2", "h3", "h4", "h5", "h6"))
            if self._ctx and self._ctx[-1]["kind"] == "li":
                self._close_ctx_one()
            self._push_ctx("li")
            return
        if tag in ("dt", "dd"):
            self._close_ctx_while(("p", "dt", "dd"))
            self._push_ctx(tag)
            return
        if tag == "pre":
            self._close_ctx_while(("p",))
            self._push_ctx("pre")
            return
        if tag == "br" and self._ctx:
            self._ctx[-1]["parts"].append("\n" if self._ctx[-1]["kind"] == "pre" else " ")

    def handle_endtag(self, tag: str) -> None:
        if tag in SKIP_TAGS:
            self._skip = max(0, self._skip - 1)
            return
        if self._skip:
            return

        if self._tables:
            if tag == "table":
                self._table_close_row()
                done = self._tables.pop()
                if self._tables:
                    # Nested table: flatten its content into the outer cell.
                    flat = " ".join(c for r in done["rows"] for c in r)
                    if self._in_cell() and flat:
                        self._tables[-1]["cell"].append(" " + flat + " ")
                elif done["rows"]:
                    self.blocks.append(Block(kind="table", rows=tuple(done["rows"])))
            elif tag == "tr":
                self._table_close_row()
            elif tag in ("td", "th"):
                self._table_close_cell()
            return

        if tag in TEXT_TAGS:
            # Close up to and including the matching open container, if any.
            if any(c["kind"] == tag for c in self._ctx):
                while self._ctx:
                    is_match = self._ctx[-1]["kind"] == tag
                    self._close_ctx_one()
                    if is_match:
                        break

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        cleaned = _clean(data)
        if cleaned:
            self._all_text.append(cleaned)
            self.total_chars += len(cleaned)
        if self._tables:
            if self._in_cell() and cleaned:
                self._tables[-1]["cell"].append(data)
                self.captured_chars += len(cleaned)
            return
        if self._ctx:
            if self._ctx[-1]["kind"] == "pre":
                self._ctx[-1]["parts"].append(data)
                self.captured_chars += len(cleaned)
            elif cleaned:
                self._ctx[-1]["parts"].append(data)
                self.captured_chars += len(cleaned)

    def finish(self) -> None:
        while self._tables:
            self._table_close_row()
            done = self._tables.pop()
            if not self._tables and done["rows"]:
                self.blocks.append(Block(kind="table", rows=tuple(done["rows"])))
        self._close_all_ctx()

    @property
    def full_text(self) -> str:
        return " ".join(self._all_text)


def extract(html_text: str) -> tuple[list[Block], str, float]:
    """Return (blocks, full_text, coverage_ratio)."""
    ex = _Extractor()
    ex.feed(html_text)
    ex.finish()
    coverage = (ex.captured_chars / ex.total_chars) if ex.total_chars else 0.0
    return ex.blocks, ex.full_text, coverage


def visible_text(html_text: str) -> str:
    """The document's text with chrome (script/style/nav) stripped.

    Used by the marker gate to decide whether a fetched page is really the spec.
    """
    ex = _Extractor()
    ex.feed(html_text)
    ex.finish()
    return ex.full_text


# ─── Markdown rendering ──────────────────────────────────────────────


def _md_cell(text: str) -> str:
    return _clean(text).replace("|", r"\|")


def _table_md(rows: tuple) -> str:
    norm = [[_md_cell(c).replace("\n", "<br>") for c in r] for r in rows]
    width = max(len(r) for r in norm)
    norm = [r + [""] * (width - len(r)) for r in norm]
    header, *body = norm
    out = [
        "| " + " | ".join(header) + " |",
        "| " + " | ".join(["---"] * width) + " |",
    ]
    out += ["| " + " | ".join(r) + " |" for r in body]
    return "\n".join(out)


def _yaml_escape(value: object) -> str:
    return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"') + '"'


def render_markdown(
    blocks: list[Block],
    *,
    title: str,
    file_entry: dict,
    adapter_key: str,
    spec_name: str,
    spec_version: str,
    coverage: float,
    generator: str,
    generator_version: str,
) -> str:
    """Render extracted blocks as a provenance-stamped Markdown document."""
    fm: list[str] = ["---"]
    fm.append(f"title: {_yaml_escape(title)}")
    fm.append(f"adapter: {_yaml_escape(adapter_key)}")
    fm.append(f"spec_name: {_yaml_escape(spec_name)}")
    fm.append(f"spec_version: {_yaml_escape(spec_version)}")
    for k in ("url", "final_url", "http_status", "fetched_at", "content_type",
              "bytes", "sha256", "used_fallback", "markers_verified"):
        v = file_entry.get(k)
        key = "source_" + k if k in ("bytes", "sha256") else k
        if isinstance(v, bool):
            fm.append(f"{key}: {str(v).lower()}")
        elif isinstance(v, (int, float)) or v is None:
            fm.append(f"{key}: {v if v is not None else 'null'}")
        else:
            fm.append(f"{key}: {_yaml_escape(v)}")
    fm.append(f"transcription_coverage: {coverage:.4f}")
    fm.append(f"generator: {_yaml_escape(generator)}")
    fm.append(f"generator_version: {_yaml_escape(generator_version)}")
    fm.append("disclaimer: >")
    for line in textwrap.wrap(DISCLAIMER, width=88):
        fm.append(f"  {line}")
    fm.append("---")
    fm.append("")

    banner = (
        f"# {title}\n\n"
        f"> **Provenance.** Derived from pristine `{file_entry['filename']}` "
        f"(SHA-256 `{file_entry['sha256'][:16]}…`, {file_entry['bytes']} bytes), "
        f"fetched from `{file_entry.get('final_url', file_entry['url'])}` "
        f"at {file_entry['fetched_at']} (HTTP {file_entry.get('http_status')})"
        + (", via fallback" if file_entry.get("used_fallback") else "")
        + f". Transcription coverage {coverage:.1%}. "
        "Mechanical transcription — see frontmatter disclaimer.\n"
    )

    out: list[str] = ["\n".join(fm), banner]
    i = 0
    n = len(blocks)
    while i < n:
        b = blocks[i]
        if b.kind == "heading":
            out.append(f"{'#' * min(b.level + 1, 6)} {b.text}\n")
        elif b.kind == "para":
            out.append(b.text + "\n")
        elif b.kind == "li":
            items = []
            while i < n and blocks[i].kind == "li":
                items.append(f"- {blocks[i].text}")
                i += 1
            out.append("\n".join(items) + "\n")
            continue
        elif b.kind == "dt":
            out.append(f"**{b.text}**\n")
        elif b.kind == "dd":
            out.append(f": {b.text}\n")
        elif b.kind == "pre":
            fence = "~~~" if "```" in b.text else "```"
            out.append(f"{fence}\n{b.text}\n{fence}\n")
        elif b.kind == "table":
            out.append(_table_md(b.rows) + "\n")
        i += 1
    return "\n".join(out).rstrip() + "\n"
