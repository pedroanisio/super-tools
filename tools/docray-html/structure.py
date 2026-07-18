"""Generic structural reconstruction of extracted page text.

The original rebuild-book script hardwired one book's "Module N:" section
markers. This generalizes that: it auto-detects the dominant section keyword
(Module / Chapter / Part / Section / Unit / Lesson …) across the whole corpus
and builds a table of contents from it, falling back to heading heuristics when
a document has no such markers. The paragraph / heading / code-block
reconstruction is document-agnostic and kept as-is.
"""

from __future__ import annotations

import html
import re
from typing import Any

_SECTION_WORDS = ("module", "chapter", "part", "section", "unit", "lesson", "appendix")
# A line that is *only* a section marker, e.g. "Chapter 3:" or "Part IV".
_SECTION_LINE = re.compile(
    r"^(?P<word>%s)\s+(?P<num>\d{1,3}|[IVXLC]{1,6})\s*:?\s*$"
    % "|".join(_SECTION_WORDS),
    re.IGNORECASE,
)

SQL_START = re.compile(
    r"^(?:SELECT|INSERT|UPDATE|DELETE|CREATE|ALTER|DROP|GRANT|REVOKE|BACKUP|"
    r"RESTORE|BEGIN|COMMIT|ROLLBACK|USE|DELIMITER|EXPLAIN|FROM|WHERE|JOIN|"
    r"INNER\s+JOIN|LEFT\s+JOIN|RIGHT\s+JOIN|FULL\s+JOIN|ORDER\s+BY|GROUP\s+BY|"
    r"HAVING|VALUES|SET|ADD|FOREIGN\s+KEY|PRIMARY\s+KEY)\b",
    re.IGNORECASE,
)
CODE_HINT = re.compile(
    r"(?:;\s*$|\{\s*$|\}\s*[,;]?$|^\s*(?:--|#|//|<!--)|^\s*</?[A-Za-z][^>]*>|"
    r"\b(?:INT|VARCHAR|DECIMAL|DATE|TIME|TIMESTAMP|BOOLEAN|SERIAL|TEXT)\b)",
    re.IGNORECASE,
)


def repair_extracted_text(text: str) -> str:
    """Conservative cleanup — never invents missing content."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"(?<=\w)-\n(?=[a-z])", "", text)  # de-hyphenate wrapped words
    return "\n".join(line.rstrip() for line in text.splitlines()).strip()


def _roman_to_int(s: str) -> int:
    vals = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100}
    total, prev = 0, 0
    for ch in reversed(s.upper()):
        cur = vals.get(ch, 0)
        total += -cur if cur < prev else cur
        prev = max(prev, cur)
    return total


def detect_section_word(pages: list[dict[str, Any]]) -> str | None:
    """Return the dominant section keyword used as standalone markers, if any."""
    counts: dict[str, int] = {}
    for page in pages:
        for line in repair_extracted_text(str(page.get("text") or "")).splitlines():
            m = _SECTION_LINE.match(line.strip())
            if m:
                counts[m.group("word").lower()] = counts.get(m.group("word").lower(), 0) + 1
    if not counts:
        return None
    return max(counts, key=counts.get)


def looks_like_code(line: str) -> bool:
    s = line.strip()
    if not s:
        return False
    if SQL_START.search(s) or CODE_HINT.search(s):
        return True
    if s in {"(", ")", "{", "}", ");", "};"}:
        return True
    if re.match(r"^[A-Za-z_][A-Za-z0-9_]*\s*[:=]\s*['\"0-9{[]", s):
        return True
    return False


def is_heading(line: str, section_re: re.Pattern | None) -> bool:
    s = line.strip()
    if not s or len(s) > 110:
        return False
    if section_re and section_re.match(s):
        return True
    if s.endswith(":") and len(s.split()) <= 10 and not looks_like_code(s):
        return True
    words = re.findall(r"[A-Za-z0-9]+", s)
    if not words or len(words) > 12:
        return False
    capitalized = sum(1 for w in words if w[0].isupper() or w.isupper() or w.isdigit())
    return capitalized / len(words) >= 0.72 and not s.endswith((".", ";", ","))


def _merge_wrapped(lines: list[str]) -> str:
    pieces: list[str] = []
    for line in lines:
        s = line.strip()
        if not s:
            continue
        if pieces and pieces[-1].endswith("-") and s[0].islower():
            pieces[-1] = pieces[-1][:-1] + s
        else:
            pieces.append(s)
    return " ".join(pieces)


def find_sections(pages: list[dict[str, Any]], word: str | None) -> list[dict[str, Any]]:
    """Build a TOC of `<word> N` sections, keeping the last (real) occurrence."""
    if not word:
        return []
    line_re = re.compile(r"^%s\s+(\d{1,3}|[IVXLC]{1,6})\s*:?\s*$" % re.escape(word), re.IGNORECASE)
    stop_re = re.compile(r"^(?:Welcome|In this|This \w+|The |As |Throughout |By the end)\b", re.IGNORECASE)
    sections: list[dict[str, Any]] = []
    for page in pages:
        lines = repair_extracted_text(str(page.get("text") or "")).splitlines()
        for i, line in enumerate(lines):
            m = line_re.match(line.strip())
            if not m:
                continue
            raw = m.group(1)
            number = int(raw) if raw.isdigit() else _roman_to_int(raw)
            title_lines: list[str] = []
            k = i + 1
            while k < len(lines) and len(title_lines) < 3:
                cand = lines[k].strip()
                if not cand:
                    k += 1
                    continue
                if title_lines and stop_re.match(cand):
                    break
                if len(cand) > 90 or cand.endswith((".", "!", "?")):
                    break
                title_lines.append(cand)
                k += 1
            sections.append({
                "number": number,
                "title": " ".join(title_lines) or f"{word.title()} {number}",
                "page": int(page.get("page_number") or 0),
                "anchor": f"{word.lower()}-{number}",
            })
    uniq: dict[int, dict[str, Any]] = {}
    for item in sections:
        uniq[item["number"]] = item
    return [uniq[k] for k in sorted(uniq)]


def render_structured_text(text: str, word: str | None, anchor: str | None = None) -> str:
    """Reconstruct page text into headings, paragraphs and code blocks."""
    text = repair_extracted_text(text)
    if not text:
        return '<p class="empty-page">No extractable text was recorded for this page.</p>'

    section_re = (re.compile(r"^%s\s+(\d{1,3}|[IVXLC]{1,6})\s*:?\s*$" % re.escape(word), re.IGNORECASE)
                  if word else None)
    lines = text.splitlines()
    chunks: list[str] = []
    paragraph: list[str] = []
    code: list[str] = []
    i, used_anchor = 0, False

    def flush_paragraph() -> None:
        nonlocal paragraph
        if paragraph:
            body = _merge_wrapped(paragraph)
            if body:
                chunks.append(f"<p>{html.escape(body)}</p>")
            paragraph = []

    def flush_code() -> None:
        nonlocal code
        if code:
            body = "\n".join(code).strip("\n")
            if body:
                chunks.append(f"<pre><code>{html.escape(body)}</code></pre>")
            code = []

    while i < len(lines):
        raw = lines[i]
        s = raw.strip()

        if not s:
            flush_paragraph(); flush_code(); i += 1; continue

        sec = section_re.match(s) if section_re else None
        if sec:
            flush_paragraph(); flush_code()
            j = i + 1
            while j < len(lines) and not lines[j].strip():
                j += 1
            title = f"{word.title()} {sec.group(1)}"
            if j < len(lines) and not looks_like_code(lines[j].strip()):
                title += f": {lines[j].strip()}"
                i = j
            a = ""
            if anchor and not used_anchor:
                a = f' id="{html.escape(anchor, quote=True)}"'
                used_anchor = True
            chunks.append(f"<h2{a}>{html.escape(title)}</h2>")
            i += 1
            continue

        if code:
            balance = sum(x.count("(") + x.count("{") for x in code) - \
                sum(x.count(")") + x.count("}") for x in code)
            if looks_like_code(raw) or balance > 0 or raw.startswith((" ", "\t")):
                code.append(raw); i += 1; continue
            flush_code()

        if looks_like_code(raw):
            flush_paragraph(); code.append(raw); i += 1; continue

        if is_heading(s, section_re):
            flush_paragraph(); flush_code()
            level = "h3" if s.endswith(":") or len(s.split()) > 5 else "h2"
            chunks.append(f"<{level}>{html.escape(s.rstrip(':'))}</{level}>")
            i += 1
            continue

        paragraph.append(raw)
        if s.endswith((".", "!", "?")) and i + 1 < len(lines):
            nxt = lines[i + 1].strip()
            if is_heading(nxt, section_re) or looks_like_code(nxt):
                flush_paragraph()
        i += 1

    flush_paragraph(); flush_code()
    return "\n".join(chunks)
