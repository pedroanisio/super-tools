#!/usr/bin/env python3
"""
doc-envelope — wrap a document in a ULID "envelope" and give every paragraph a
stable, lexicographically sortable address (<ULID><sep><zero-padded-seq>).

The ULID encoder follows the ULID spec: 128 bits = a 48-bit millisecond Unix
timestamp + 80 bits of entropy, rendered as 26 Crockford Base32 chars
(https://github.com/ulid/spec). It is self-contained and interoperable with the
`python-ulid` package; run `--self-test` to verify the timestamp round-trips and
the format constraints hold. Stdlib only — no third-party dependencies.
"""

from __future__ import annotations

# MANPAGE >>>
# NAME
#     doc-envelope — ULID-stamp a document and address its paragraphs
# NEEDS
#     binary: python3; credential: none; service: none.
# SYNOPSIS
#     doc-envelope [FILE] [--ulid ULID] [--separator SEP] [--start N]
#                  [--pad WIDTH] [--tokens] [--lexicon] [--tokenizer MODE]
#                  [--format json|text] [--self-test]
# DESCRIPTION
#     Reads a text document (FILE, or stdin) and wraps it in an "envelope": one
#     ULID for the whole document plus a stable address for each paragraph of the
#     form <ULID><sep><zero-padded-sequence> (e.g. 01J.../0001). Paragraphs are
#     blocks separated by one or more blank lines. Zero-padding keeps lexical and
#     numeric order aligned, so the addresses sort the same way a human would
#     read them. The ULID itself is time-ordered, so envelopes also sort by
#     creation time. Output (JSON by default) goes to stdout; diagnostics to
#     stderr.
#
#     With --tokens, every token/word additionally becomes its own structure
#     carrying ITS OWN ULID, a three-level address <ULID>/<paragraph>/<token>,
#     paragraph/global indices, and character offsets into the paragraph text.
#     Token ULIDs are minted in reading order, so they too sort document-order.
#
#     With --lexicon, a type-level index is added: every DISTINCT word (compared
#     case-insensitively) collapses into one entry with its own ULID, occurrence
#     count, and the global token positions where it appears — a concordance /
#     vocabulary view, as opposed to --tokens' per-occurrence view. The two are
#     independent and may be combined. Type ULIDs are minted in first-appearance
#     order, so they sort document-order too.
# OPTIONS
#     --ulid ULID         use this envelope ULID instead of generating one
#     --separator SEP     address separator (default: '/')
#     --start N           first paragraph/token number (default: 1)
#     --pad WIDTH         zero-pad width for the paragraph sequence (default: auto)
#     --tokens            also emit a per-token structure (each with its own ULID)
#     --lexicon           also emit a type-level lexicon (one ULID per distinct word)
#     --tokenizer MODE    word (default) | wordpunct | whitespace
#     --format json|text  output format (default: json)
#     --self-test         run correctness checks and exit
#     -h, --help          show this manpage
# EXAMPLES
#     doc-envelope notes.md                       # JSON envelope on stdout
#     pbpaste | doc-envelope --format text        # address paragraphs from stdin
#     doc-envelope --tokens doc.txt               # + a ULID per token
#     doc-envelope --lexicon doc.txt              # + a ULID per distinct word
#     doc-envelope --tokens --tokenizer wordpunct doc.txt
#     doc-envelope --self-test
# EXIT STATUS
#     0  ok / self-test passed     1  input error
#     2  usage error (bad option, missing argument, invalid value)
# ENVIRONMENT
#     Reads stdin when no FILE is given; writes data to stdout, logs to stderr.
# KEYWORDS
#     ulid envelope paragraph token tokenize word lexicon vocabulary concordance
#     type frequency count address sortable identifier document text id
#     lexicographic crockford base32 monotonic
# SEE ALSO
#     extract-url - pdf-to-text - st-man
# MANPAGE <<<

import argparse
import json
import re
import secrets
import sys
import time
from collections import OrderedDict
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional

# Crockford's Base32 alphabet (excludes I, L, O, U to avoid transcription
# ambiguity). 32 symbols => 5 bits each.
_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_DECODE = {c: i for i, c in enumerate(_CROCKFORD)}
_TIME_BITS = 48
_RANDOM_BITS = 80
_ULID_LEN = 26  # ceil(128 / 5)


def _log(msg: str) -> None:
    """Diagnostics go to stderr, keeping stdout pure data (repo convention)."""
    print(f"doc-envelope: {msg}", file=sys.stderr)


def _encode_crockford(value: int, length: int) -> str:
    """Encode a non-negative integer as `length` Crockford Base32 chars (big-endian)."""
    chars = [""] * length
    for i in range(length - 1, -1, -1):
        chars[i] = _CROCKFORD[value & 0x1F]
        value >>= 5
    return "".join(chars)


def _decode_crockford(text: str) -> int:
    value = 0
    for ch in text.upper():
        value = (value << 5) | _DECODE[ch]
    return value


class UlidGenerator:
    """Generates ULIDs that stay monotonic within a single millisecond.

    Within the same millisecond the 80-bit entropy is incremented rather than
    re-randomized, so lexical order matches creation order (the property that
    makes ULIDs useful as sortable identifiers).
    """

    def __init__(self) -> None:
        self._last_ms: int = -1
        self._last_rand: int = 0

    def new(self, timestamp_ms: Optional[int] = None) -> str:
        ms = timestamp_ms if timestamp_ms is not None else int(time.time() * 1000)
        if not 0 <= ms < (1 << _TIME_BITS):
            raise ValueError("timestamp does not fit in 48 bits")

        if ms == self._last_ms:
            self._last_rand += 1
            if self._last_rand >= (1 << _RANDOM_BITS):
                # Entropy exhausted in this ms; spin to the next millisecond.
                while ms <= self._last_ms:
                    ms = int(time.time() * 1000)
                self._last_ms = ms
                self._last_rand = secrets.randbits(_RANDOM_BITS)
        else:
            self._last_ms = ms
            self._last_rand = secrets.randbits(_RANDOM_BITS)

        value = (ms << _RANDOM_BITS) | self._last_rand
        return _encode_crockford(value, _ULID_LEN)


def ulid_timestamp_ms(ulid: str) -> int:
    """Recover the millisecond timestamp embedded in a ULID's first 10 chars."""
    if len(ulid) != _ULID_LEN:
        raise ValueError(f"ULID must be {_ULID_LEN} characters")
    return _decode_crockford(ulid[:10])  # first 50 bits; top 2 are always zero


# Paragraphs are blocks separated by one or more blank lines.
_PARAGRAPH_SPLIT = re.compile(r"\n\s*\n")

# Token strategies. \w/\W are Unicode-aware for str patterns, so accented words
# (e.g. "Japão") tokenize correctly.
#   word        words only:               "don't go!" -> [don, t, go]
#   wordpunct   words + standalone punct:  "don't go!" -> [don, ', t, go, !]
#   whitespace  non-space runs:            "don't go!" -> [don't, go!]
_TOKENIZERS = {
    "word": re.compile(r"\w+"),
    "wordpunct": re.compile(r"\w+|[^\w\s]"),
    "whitespace": re.compile(r"\S+"),
}


def split_paragraphs(text: str) -> list[str]:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    blocks = _PARAGRAPH_SPLIT.split(normalized)
    return [b.strip() for b in blocks if b.strip()]


def tokenize(text: str, mode: str) -> list[tuple[str, int, int]]:
    """Return [(token, start, end)] with char offsets into `text`."""
    return [(m.group(), m.start(), m.end()) for m in _TOKENIZERS[mode].finditer(text)]


@dataclass
class Token:
    ulid: str          # this token's own unique, time-ordered id
    address: str        # <envelope-ULID>/<paragraph-seq>/<token-seq>
    paragraph_index: int
    index: int          # 1-based position within its paragraph
    global_index: int   # 1-based position within the whole document
    text: str
    start: int          # char offset of the token within its paragraph text
    end: int


@dataclass
class Paragraph:
    address: str
    index: int
    text: str
    token_count: int = 0
    tokens: list[Token] = field(default_factory=list)


@dataclass
class LexEntry:
    """One distinct word *type* (not occurrence): every appearance of the same
    normalized form collapses into a single entry with its own ULID."""
    ulid: str            # this type's own id, minted at first appearance
    token: str           # normalized (casefolded) form — the dedup key
    canonical: str       # surface form as first seen in the document
    count: int           # how many times it occurs
    first_index: int     # 1-based global token index of the first occurrence
    positions: list[int] = field(default_factory=list)  # all 1-based global indices


@dataclass
class Envelope:
    ulid: str
    paragraph_count: int
    token_count: int = 0
    unique_tokens: int = 0
    paragraphs: list[Paragraph] = field(default_factory=list)
    lexicon: list[LexEntry] = field(default_factory=list)


def _sequence_width(count: int, start: int, pad: Optional[int]) -> int:
    """Digits to zero-pad the sequence to: explicit --pad, else enough for the
    largest index (min 4) so lexical order tracks numeric order."""
    if pad is not None:
        return pad
    if count <= 0:
        return 4
    return max(4, len(str(start + count - 1)))


def build_envelope(
    text: str,
    *,
    ulid: Optional[str] = None,
    separator: str = "/",
    start: int = 1,
    pad: Optional[int] = None,
    tokens: bool = False,
    lexicon: bool = False,
    tokenizer: str = "word",
    generator: Optional[UlidGenerator] = None,
) -> Envelope:
    """Wrap `text` in an envelope: one ULID + one address per paragraph, and
    (when `tokens`) one structure per token — each with its own ULID and a
    ``<ULID><sep><paragraph><sep><token>`` address.

    With `lexicon`, also build a type-level index: every distinct (casefolded)
    word collapses into one ``LexEntry`` carrying its own ULID, occurrence count,
    and the global positions where it appears. Token/type ULIDs are both minted
    in reading order, so each set sorts document-order.

    Zero-padding keeps lexical and numeric order aligned.
    """
    gen = generator or UlidGenerator()
    envelope_ulid = ulid if ulid is not None else gen.new()

    blocks = split_paragraphs(text)
    para_width = _sequence_width(len(blocks), start, pad)

    # Tokenize once if either token addresses or the lexicon need it. Padding for
    # token addresses is a single uniform width across the whole document (keeps
    # every token address sortable side by side).
    need_tokens = tokens or lexicon
    tokenized = [tokenize(b, tokenizer) for b in blocks] if need_tokens else None
    token_width = (
        _sequence_width(max((len(t) for t in tokenized), default=0), start, None)
        if tokens else 4
    )

    paragraphs: list[Paragraph] = []
    global_index = 0
    # Preserves first-appearance order, so type ULIDs (minted below) sort document-order.
    types: "OrderedDict[str, LexEntry]" = OrderedDict()
    for offset, block in enumerate(blocks):
        p_index = start + offset
        p_addr = f"{envelope_ulid}{separator}{p_index:0{para_width}d}"
        para = Paragraph(address=p_addr, index=p_index, text=block)
        if need_tokens:
            for t_offset, (tok, s, e) in enumerate(tokenized[offset]):
                global_index += 1
                if tokens:
                    t_index = start + t_offset
                    para.tokens.append(Token(
                        ulid=gen.new(),
                        address=f"{p_addr}{separator}{t_index:0{token_width}d}",
                        paragraph_index=p_index,
                        index=t_index,
                        global_index=global_index,
                        text=tok,
                        start=s,
                        end=e,
                    ))
                if lexicon:
                    key = tok.casefold()
                    entry = types.get(key)
                    if entry is None:
                        types[key] = entry = LexEntry(
                            ulid="", token=key, canonical=tok,
                            count=0, first_index=global_index)
                    entry.count += 1
                    entry.positions.append(global_index)
            if tokens:
                para.token_count = len(para.tokens)
        paragraphs.append(para)

    # Mint type ULIDs in first-appearance order (a second pass keeps them
    # contiguous and monotonic, independent of any per-occurrence token ULIDs).
    lex_entries = list(types.values())
    for entry in lex_entries:
        entry.ulid = gen.new()

    return Envelope(
        ulid=envelope_ulid,
        paragraph_count=len(blocks),
        token_count=global_index,
        unique_tokens=len(lex_entries),
        paragraphs=paragraphs,
        lexicon=lex_entries,
    )


def _self_test() -> int:
    gen = UlidGenerator()
    # 1. Format: 26 chars, all in the Crockford alphabet.
    u = gen.new()
    assert len(u) == _ULID_LEN, len(u)
    assert all(c in _CROCKFORD for c in u), u
    # 2. Timestamp round-trips.
    fixed = 1_700_000_000_000
    u2 = gen.new(fixed)
    assert ulid_timestamp_ms(u2) == fixed, ulid_timestamp_ms(u2)
    # 3. Monotonic within one ms => lexical order preserved.
    a = gen.new(fixed)
    b = gen.new(fixed)
    assert a < b, (a, b)
    # 4. Paragraph addressing.
    env = build_envelope("One.\n\nTwo.\n\n\nThree.", ulid="0" * 26)
    assert env.paragraph_count == 3, env.paragraph_count
    assert [p.index for p in env.paragraphs] == [1, 2, 3]
    assert env.paragraphs[0].address == "0" * 26 + "/0001"
    # 5. Token structures: each token gets a unique 26-char ULID and a 3-level
    #    address; offsets index back into the paragraph text.
    z = "0" * 26
    tenv = build_envelope("Brasil 2 x 1 Japão.\n\nFim.", ulid=z, tokens=True)
    p1 = tenv.paragraphs[0]
    # word mode (\w+): [Brasil, 2, x, 1, Japão] + [Fim] = 6; the '.' is not a word.
    assert tenv.token_count == 6, tenv.token_count
    assert p1.token_count == 5, p1.token_count
    t0 = p1.tokens[0]
    assert t0.text == "Brasil" and t0.address == z + "/0001/0001", t0
    assert p1.text[t0.start:t0.end] == "Brasil", (t0.start, t0.end)
    assert t0.global_index == 1 and p1.tokens[-1].text == "Japão"
    all_ulids = [t.ulid for p in tenv.paragraphs for t in p.tokens]
    assert all(len(u) == _ULID_LEN for u in all_ulids), "token ULID length"
    assert len(set(all_ulids)) == len(all_ulids), "token ULIDs must be unique"
    assert all_ulids == sorted(all_ulids), "token ULIDs must sort document-order"
    # 6. Lexicon: distinct (casefolded) types collapse; counts/positions tracked.
    lenv = build_envelope("The cat. The CAT sat.\n\nThe end.", ulid=z, lexicon=True)
    lex = {e.token: e for e in lenv.lexicon}
    assert lenv.token_count == 7, lenv.token_count          # The,cat,The,CAT,sat,The,end
    assert lenv.unique_tokens == 4, lenv.unique_tokens      # the, cat, sat, end (case-folded)
    assert lex["the"].count == 3 and lex["cat"].count == 2, lex["the"].count
    assert lex["the"].canonical == "The", lex["the"].canonical   # first-seen surface form
    assert lex["the"].positions == [1, 3, 6], lex["the"].positions
    assert lex["the"].first_index == 1
    lex_ulids = [e.ulid for e in lenv.lexicon]
    assert len(set(lex_ulids)) == len(lex_ulids), "type ULIDs must be unique"
    assert lex_ulids == sorted(lex_ulids), "type ULIDs must sort first-appearance order"
    _log("self-test: OK")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="doc-envelope",
        description="ULID-stamp a document and address its paragraphs.")
    parser.add_argument("path", nargs="?", help="input text file; reads stdin if omitted")
    parser.add_argument("--ulid", help="use this envelope ULID instead of generating one")
    parser.add_argument("--separator", default="/", help="address separator (default: '/')")
    parser.add_argument("--start", type=int, default=1, help="first paragraph number (default: 1)")
    parser.add_argument("--pad", type=int, default=None, help="zero-pad width for the sequence")
    parser.add_argument("--tokens", action="store_true",
                        help="also emit a per-token structure, each with its own ULID")
    parser.add_argument("--lexicon", action="store_true",
                        help="also emit a type-level lexicon: one ULID per distinct word")
    parser.add_argument("--tokenizer", choices=list(_TOKENIZERS), default="word",
                        help="tokenization strategy (default: word)")
    parser.add_argument("--format", choices=["json", "text"], default="json", help="output format")
    parser.add_argument("--self-test", action="store_true", help="run correctness checks and exit")
    args = parser.parse_args(argv)

    if args.self_test:
        return _self_test()

    if not args.path and sys.stdin.isatty():
        _log("no input: give a FILE or pipe text in, e.g. "
             "`doc-envelope notes.md` or `… | doc-envelope` (see --help)")
        return 1

    try:
        text = Path(args.path).read_text(encoding="utf-8") if args.path else sys.stdin.read()
    except OSError as exc:
        _log(f"cannot read input: {exc}")
        return 1

    env = build_envelope(text, ulid=args.ulid, separator=args.separator,
                         start=args.start, pad=args.pad,
                         tokens=args.tokens, lexicon=args.lexicon,
                         tokenizer=args.tokenizer)

    if args.format == "json":
        d = asdict(env)
        # Keep the default schema unchanged: only surface fields that were asked for.
        if not (args.tokens or args.lexicon):
            d.pop("token_count", None)
        if not args.lexicon:
            d.pop("unique_tokens", None)
            d.pop("lexicon", None)
        if not args.tokens:
            for p in d["paragraphs"]:
                p.pop("token_count", None)
                p.pop("tokens", None)
        print(json.dumps(d, ensure_ascii=False, indent=2))
    else:
        counts = []
        if args.tokens or args.lexicon:
            counts.append(f"{env.token_count} tokens")
        if args.lexicon:
            counts.append(f"{env.unique_tokens} unique")
        suffix = f", {', '.join(counts)}" if counts else ""
        print(f"Envelope ULID: {env.ulid}  ({env.paragraph_count} paragraphs{suffix})")
        for p in env.paragraphs:
            print(f"\n[{p.address}]\n{p.text}")
            if args.tokens:
                for t in p.tokens:
                    print(f"  {t.address}  {t.ulid}  {t.text!r}")
        if args.lexicon:
            print("\nLexicon (by first appearance):")
            for e in env.lexicon:
                print(f"  {e.ulid}  {e.count:>4}x  {e.canonical!r}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        sys.exit(130)
