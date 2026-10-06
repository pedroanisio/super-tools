"""Split a long turn into synthesis chunks under a character limit, without cutting a number or a name.

Chatterbox's own demo caps a request at 300 characters and its T3 stops after 1000 speech tokens (about 20 s):
a longer turn must go to the model in pieces. A bad cut is audible, so the rules are conservative:

1. Break at a **sentence end** (``. ! ? …``) whenever a whole sentence fits; sentences are packed greedily.
2. A sentence longer than the limit is broken at a **clause mark** (``; : ,`` and dashes), the one nearest the limit.
3. With no clause mark in reach, at a plain space: the last allowed one before the limit.
4. A break is never allowed
   - inside a number or date (``47,03%``, ``2.224.965``, ``1º/02/2027``: a token with a digit stays whole),
   - between a figure and its unit or magnitude (``54 mil``, ``12 por cento``, ``R$ 5 milhões``),
   - inside a name: a run of capitalised words, including the lowercase particles that sit inside one
     (``Luiz Inácio Lula da Silva``, ``Câmara dos Deputados``),
   - after an abbreviation (``Sr.``, ``Dra.``, ``art.``) or a one-letter initial (``J. K. Rowling``).
5. If a chunk still cannot be split (one unbreakable run longer than the limit) it is cut at the nearest space
   and reported in ``Chunks.forced``; the caller should log it.

Torch-free and stdlib-only, so it is tested without any model.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

DEFAULT_LIMIT = 300

#: abbreviations whose full stop is not a sentence end (lowercase, without the dot)
ABBREVIATIONS = frozenset(
    "sr sra srs sras srta dr dra drs dras prof profa profs exmo exma ilmo ilma art arts inc cap caps fig figs "
    "nº n° tel av etc vs cf pág págs máx ltda cia mr mrs ms st jr sen dep gov pres".split()
)
#: lowercase words that may sit inside a name
PARTICLES = frozenset("de da do das dos e di du del della van von der la le y".split())
#: words that belong to the figure before them
UNITS = frozenset(
    "mil milhão milhões bilhão bilhões trilhão trilhões por cento pontos ponto vezes reais real dólares euros "
    "anos ano meses mês dias dia horas hora minutos segundos kg km m cm mm l ml %".split()
)
SENTENCE_END = re.compile(r"[.!?…]+[\"')\]”’]*$")
CLAUSE_END = re.compile(r"[;:,–—][\"')\]”’]*$")


@dataclass
class Chunks:
    parts: list[str]
    #: chunks that had to be cut at a plain space with no safe break available
    forced: list[str] = field(default_factory=list)


def _is_number(tok: str) -> bool:
    return any(c.isdigit() for c in tok)


def _is_cap(tok: str) -> bool:
    core = tok.strip("\"'([“‘")
    return bool(core) and core[0].isupper()


def _core(tok: str) -> str:
    return tok.strip(".,;:!?…\"')]”’([“‘").lower()


def _allowed_break(toks: list[str], i: int) -> bool:
    """May the text be cut between ``toks[i-1]`` and ``toks[i]``?"""
    prev, nxt = toks[i - 1], toks[i]
    if _is_number(prev) and (_core(nxt) in UNITS or nxt.startswith("%")):
        return False
    if _is_number(prev) and _is_number(nxt):
        return False  # "5 000": two figures side by side are one number
    if prev.rstrip(".").lower() in ABBREVIATIONS and prev.endswith("."):
        return False
    if re.fullmatch(r"[A-ZÀ-Ý]\.", prev):  # an initial
        return False
    # inside a name: capitalised (or particle) on both sides of the cut, with a capitalised word involved
    if _is_cap(prev) and _is_cap(nxt) and not SENTENCE_END.search(prev) and not CLAUSE_END.search(prev):
        return False
    if _core(nxt) in PARTICLES and _is_cap(prev) and i + 1 < len(toks) and _is_cap(toks[i + 1]):
        return False
    if _core(prev) in PARTICLES and i >= 2 and _is_cap(toks[i - 2]) and _is_cap(nxt):
        return False
    return True


def _sentences(text: str) -> list[str]:
    """Sentences, cut only where the last token ends a sentence and the next begins a new one."""
    toks = text.split()
    out: list[str] = []
    cur: list[str] = []
    for i, tok in enumerate(toks):
        cur.append(tok)
        nxt = toks[i + 1] if i + 1 < len(toks) else None
        if nxt is None:
            break
        if SENTENCE_END.search(tok):
            core = tok.rstrip(".!?…\"')]”’")
            is_abbrev = tok.endswith(".") and (core.lower() in ABBREVIATIONS or re.fullmatch(r"[A-ZÀ-Ý]", core) is not None)
            is_number_dot = _is_number(tok) and tok.endswith(".") and not tok.endswith("..")
            # a lowercase continuation after a full stop is not a new sentence ("p. ex. isso")
            if not is_abbrev and not is_number_dot and (nxt[0].isupper() or nxt[0].isdigit() or nxt[0] in "\"'“‘(¿¡"):
                out.append(" ".join(cur))
                cur = []
    if cur:
        out.append(" ".join(cur))
    return out


def _split_long(sentence: str, limit: int, forced: list[str]) -> list[str]:
    """Cut one over-long sentence at the best allowed break at or before ``limit`` characters, repeatedly."""
    toks = sentence.split()
    pieces: list[str] = []
    while toks:
        if len(" ".join(toks)) <= limit:
            pieces.append(" ".join(toks))
            break
        # candidate cuts i (toks[:i] goes into this piece), longest piece that fits first
        best_clause = best_plain = None
        length = 0
        for i in range(1, len(toks)):
            length = len(" ".join(toks[:i]))
            if length > limit:
                break
            if not _allowed_break(toks, i):
                continue
            if CLAUSE_END.search(toks[i - 1]) or toks[i - 1] in ("-", "–", "—"):
                best_clause = i
            best_plain = i
        # a clause mark wins when it is not absurdly early (keep at least a third of the limit)
        cut = None
        if best_clause is not None and len(" ".join(toks[:best_clause])) >= limit // 3:
            cut = best_clause
        elif best_plain is not None:
            cut = best_plain
        elif best_clause is not None:
            cut = best_clause
        if cut is None:  # nothing safe: cut at the last space that fits, and say so
            cut = 1
            for i in range(1, len(toks)):
                if len(" ".join(toks[:i])) > limit:
                    break
                cut = i
            forced.append(" ".join(toks[:cut]))
        pieces.append(" ".join(toks[:cut]))
        toks = toks[cut:]
    return pieces


def chunk_text(text: str, limit: int = DEFAULT_LIMIT) -> Chunks:
    """Split ``text`` into chunks of at most ``limit`` characters (see the module docstring for the rules)."""
    if limit < 20:
        raise ValueError("chunk limit must be at least 20 characters")
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return Chunks([text] if text else [])
    forced: list[str] = []
    parts: list[str] = []
    cur = ""
    for sent in _sentences(text):
        pieces = _split_long(sent, limit, forced) if len(sent) > limit else [sent]
        for k, piece in enumerate(pieces):
            if k == 0 and cur and len(cur) + 1 + len(piece) <= limit:
                cur = f"{cur} {piece}"
                continue
            if cur:
                parts.append(cur)
            cur = piece
    if cur:
        parts.append(cur)
    return Chunks(parts, forced)
