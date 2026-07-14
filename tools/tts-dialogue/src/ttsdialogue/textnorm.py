"""Verbalizer: rewrite written text into the words a voice actually says.

The engines disagree about this, so we cannot delegate it: F5-TTS and
Chatterbox do *no* internal normalization (the raw string reaches the model),
while XTTS runs its own expander and reads "2026" as "two thousand and
twenty-six". One mangled token breaks the illusion, and the same script must
not read differently per engine — so this module produces the single canonical
spoken form and the engines only ever see words.

Everything is decided in ONE left-to-right pass over a master alternation
(``_MASTER``): the first pattern that matches at a position wins, and its
replacement is never rescanned. That is what makes the rewrite idempotent —
chained regex passes are the classic way to get "2026" -> "twenty twenty-six"
-> "twenty twenty-six" mangled again on the next sweep.

The semiotic classes are Sproat's (Zhang et al., "Neural Models of Text
Normalization for Speech Applications", Computational Linguistics 45:2): PLAIN
PUNCT DATE LETTERS CARDINAL VERBATIM MEASURE ORDINAL DECIMAL MONEY DIGIT TIME
FRACTION. What that literature calls an *unrecoverable error* — a token read as
a different number, so the listener cannot reconstruct the message — is the one
failure this module exists to prevent. Everything is therefore rule-based: the
same papers report that production systems stay on hand-written grammars
precisely because a neural verbalizer makes exactly that error, sporadically and
without warning.

Alternation order = most specific first, and it is load-bearing:

    email > url > US date > ISO date > time > ratio > currency > SSN > phone >
    rate > height > range > percent > unit > fraction > ordinal > plural >
    year > roman > abbreviation > scientific > decimal > hash > symbol >
    minus > number

e.g. currency precedes year so "$2026" is money, not a date; ISO date precedes
range so "2026-07-14" is not read as "twenty twenty-six to seven"; plural
precedes year so "1990s" is not "nineteen ninetys"; phone precedes range so
"555-1234" is not read as an *arithmetic span*; rate precedes unit so "100 km/h"
does not lose its "/h"; the trailing ``number`` rule is the catch-all that
guarantees no ASCII digit survives.

Known limits (deliberate — the ambiguity is not resolvable without semantics):

* a bare 4-digit run inside 1100-2099 reads as a year ("1234" is "twelve
  thirty-four") UNLESS context says otherwise: an id cue before it ("PIN 1234")
  or a plural noun after it ("1985 people") forces the cardinal. With no cue
  either way the year wins; write "1,234" for the cardinal.
* a bare 7-digit "555-1234" needs a cue word ("call", "phone", "at", ...) to read
  as a telephone number; without one it stays a range, because it is genuinely
  indistinguishable from "pages 100-2000". The longer shapes — "(555) 123-4567",
  "555-123-4567", "+1-800-555-0199", and the SSN "123-45-6789" — carry two
  separators, which no range has, so they need no cue.
* two bare numbers separated by a space read as one spaced-thousands group
  ("200 300" is "two hundred thousand three hundred"). Adjacent bare numerals are
  vanishingly rare in prose; formatted thousands are not.
* "in" is NOT a unit. Accepting it would turn "born in 1990 in Berlin" into
  "nineteen ninety inches" — the height rule ("5 ft 2 in") is the only place it
  is read, and only because "ft" anchors it.
* a Roman numeral is expanded only next to a cue: a counter word ("Chapter IV")
  reads as a cardinal, a proper noun ("Henry VIII") as a regnal ordinal. Bare
  ones are left alone — "MIX", "DID" and "I" are English words first.
* a pluralised unit is left as an abbreviation ("15kms" -> "fifteen kms"):
  accepting a plural "s" on every unit would turn "2 tbs of sugar" into
  terabytes, and an unexpanded abbreviation still speaks — a wrong word does not.
* idempotence holds for well-formed text, which is the contract the renderer
  needs. It is NOT unconditional: a rewrite that ends up abutting a bare ".tld"
  ("$5.co" -> "five dollars.co") leaves behind something a second pass cannot
  tell from a domain. Reaching that needs a missing space after a period, and no
  regex can distinguish "dollars.co" from a host — so it is pinned, not fixed.

Pure stdlib on purpose: no ttsdialogue import (this must stay importable from
anywhere in the package without a cycle), and ``num2words`` — used only for
non-English — is imported lazily and is entirely optional.
"""

from __future__ import annotations

import logging
import re
from re import Match

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────────────────────
# English number → words
# ─────────────────────────────────────────────────────────────────────────────

_ONES = (
    "zero", "one", "two", "three", "four", "five", "six", "seven", "eight",
    "nine", "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen",
    "sixteen", "seventeen", "eighteen", "nineteen",
)  # fmt: skip
_TENS = (
    "", "", "twenty", "thirty", "forty", "fifty",
    "sixty", "seventy", "eighty", "ninety",
)  # fmt: skip
_SCALES: tuple[tuple[int, str], ...] = (
    (10**12, "trillion"),
    (10**9, "billion"),
    (10**6, "million"),
    (10**3, "thousand"),
)

# Words whose ordinal is not simply "+th".
_ORDINALS = {
    "one": "first", "two": "second", "three": "third", "five": "fifth",
    "eight": "eighth", "nine": "ninth", "twelve": "twelfth",
    "twenty": "twentieth", "thirty": "thirtieth", "forty": "fortieth",
    "fifty": "fiftieth", "sixty": "sixtieth", "seventy": "seventieth",
    "eighty": "eightieth", "ninety": "ninetieth", "hundred": "hundredth",
    "thousand": "thousandth", "million": "millionth", "billion": "billionth",
    "trillion": "trillionth",
}  # fmt: skip

# Longer than this and a digit run is an id/serial, not a quantity — reading
# "one quintillion two hundred..." would be absurd, so spell it out.
_MAX_CARDINAL_DIGITS = 15


def _cardinal(n: int) -> str:
    """American reading, no "and": 1234 -> "one thousand two hundred thirty-four"."""
    if n < 0:
        return f"minus {_cardinal(-n)}"
    if n < 20:
        return _ONES[n]
    if n < 100:
        tens, rem = divmod(n, 10)
        return _TENS[tens] + (f"-{_ONES[rem]}" if rem else "")
    if n < 1000:
        hundreds, rem = divmod(n, 100)
        head = f"{_ONES[hundreds]} hundred"
        return f"{head} {_cardinal(rem)}" if rem else head
    for scale, name in _SCALES:
        if n >= scale:
            count, rem = divmod(n, scale)
            head = f"{_cardinal(count)} {name}"
            return f"{head} {_cardinal(rem)}" if rem else head
    raise AssertionError("unreachable")  # pragma: no cover


def _spell(digits: str) -> str:
    """Digit-by-digit: "007" -> "zero zero seven"."""
    return " ".join(_ONES[int(c)] for c in digits)


def _integer(digits: str) -> str:
    """A run of digits as a quantity — unless it reads better as digits.

    Also the only guard on ``int()``: CPython refuses to parse a 4301-digit string
    at all, so every caller must come through here rather than call ``int`` itself.
    """
    if not digits:  # the whole part of a bare ".5"
        return "zero"
    if (len(digits) > 1 and digits[0] == "0") or len(digits) > _MAX_CARDINAL_DIGITS:
        return _spell(digits)
    return _cardinal(int(digits))


# Thousands separators. The space forms are what "1 000 000" is written with in
# most of Europe; NBSP and narrow-NBSP are what a word processor actually emits.
_THOUSANDS_SEP = (",", " ", "\u00a0", "\u202f")
# The same set as a regex character class, so the pattern and the stripper
# can never drift apart.
_SEP_CLASS = "[\u00a0\u202f ]"  # space forms only \u2014 the comma is spelled out in _NUM


def _number(raw: str) -> str:
    """A written number (thousands separators, optional fraction) as words."""
    for sep in _THOUSANDS_SEP:
        raw = raw.replace(sep, "")
    if "." in raw:
        whole, frac = raw.split(".", 1)
        return f"{_integer(whole)} point {_spell(frac)}"
    return _integer(raw)


def _ordinal(n: int) -> str:
    """21 -> "twenty-first" (only the final word inflects)."""
    words = _cardinal(n)
    m = re.search(r"[a-z]+$", words)
    assert m is not None
    last = m.group(0)
    return words[: m.start()] + _ORDINALS.get(last, last + "th")


def _year(n: int) -> str:
    """Year reading, not a cardinal: 2026 -> "twenty twenty-six", 1905 -> "nineteen
    oh five". Only sane for 1100-2099 (see ``_MASTER``'s year pattern)."""
    high, low = divmod(n, 100)
    if low == 0:
        # 2000 is "two thousand" but 1900 is "nineteen hundred".
        return _cardinal(n) if n % 1000 == 0 else f"{_cardinal(high)} hundred"
    if 2000 <= n <= 2009:
        return f"two thousand {_ONES[low]}"
    if low < 10:
        return f"{_cardinal(high)} oh {_ONES[low]}"
    return f"{_cardinal(high)} {_cardinal(low)}"


def _is_year(raw: str) -> bool:
    """A token that plausibly IS a year — i.e. one ``_year`` can actually read."""
    return bool(re.fullmatch(r"\d{4}", raw)) and 1100 <= int(raw) <= 2099


def _year_or_number(raw: str) -> str:
    """Year reading when the token plausibly IS a year, else a plain number."""
    return _year(int(raw)) if _is_year(raw) else _number(raw)


def _span(r1: str, r2: str, *, bare: bool) -> tuple[str, str]:
    """Both ends of a range, agreed on one register.

    Years need both ends to look like years, or the reading flips mid-range
    ("2-2024"). The one asymmetric form that is idiomatic is the abbreviated year
    span — "1939-45", "1990-95" — and it is admitted only on its own terms: no
    unit/percent suffix (that would prove a quantity), a non-round century, and an
    ascending second half. "1500-20 grams" is a weight, not a reign.
    """
    if bare and _is_year(r1) and re.fullmatch(r"\d{2}", r2):
        tail = int(r1) % 100
        if tail and int(r2) > tail:
            return _year(int(r1)), _number(r2)
    if _is_year(r1) and _is_year(r2):
        return _year(int(r1)), _year(int(r2))
    return _number(r1), _number(r2)


def _pluralize(words: str) -> str:
    """Plural of the last word only: "nineteen ninety" -> "nineteen nineties",
    "twenty twenty-six" -> "twenty twenty-sixes". The sibilant case is not
    decoration — "six" is the one number word that needs "-es", and a naive "+s"
    says "sixs", which no voice can pronounce."""
    head, sep, last = words.rpartition(" ")
    if last.endswith("y"):
        last = last[:-1] + "ies"
    elif last.endswith(("s", "x", "z", "ch", "sh")):
        last += "es"
    else:
        last += "s"
    return head + sep + last


# ─────────────────────────────────────────────────────────────────────────────
# Vocabularies
# ─────────────────────────────────────────────────────────────────────────────

# symbol → (major singular, major plural, minor singular, minor plural)
_CURRENCIES = {
    "$": ("dollar", "dollars", "cent", "cents"),
    "€": ("euro", "euros", "cent", "cents"),
    "£": ("pound", "pounds", "penny", "pence"),
    "¥": ("yen", "yen", "sen", "sen"),
}

# "$5m" / "$5 million" both mean the same thing to a listener.
_MAGNITUDES = {
    "thousand": "thousand",
    "million": "million",
    "billion": "billion",
    "trillion": "trillion",
    "k": "thousand",
    "m": "million",
    "bn": "billion",
    "b": "billion",
    "tn": "trillion",
}
_MAG_ALT = "|".join(sorted(_MAGNITUDES, key=len, reverse=True))

# Unit → (singular, plural). Multi-letter units match case-insensitively
# ("GB", "kHz"); the single-letter ones are lowercase-only, because "5M" far
# more often means five million than five meters.
_UNITS = {
    "km": ("kilometer", "kilometers"),
    "cm": ("centimeter", "centimeters"),
    "mm": ("millimeter", "millimeters"),
    "kg": ("kilogram", "kilograms"),
    "mg": ("milligram", "milligrams"),
    "lb": ("pound", "pounds"),
    "lbs": ("pound", "pounds"),
    "kb": ("kilobyte", "kilobytes"),
    "mb": ("megabyte", "megabytes"),
    "gb": ("gigabyte", "gigabytes"),
    "tb": ("terabyte", "terabytes"),
    "ms": ("millisecond", "milliseconds"),
    "hz": ("hertz", "hertz"),
    "khz": ("kilohertz", "kilohertz"),
    "mhz": ("megahertz", "megahertz"),
    "ghz": ("gigahertz", "gigahertz"),
    "mph": ("mile per hour", "miles per hour"),
    "kph": ("kilometer per hour", "kilometers per hour"),
    "ft": ("foot", "feet"),
    "oz": ("ounce", "ounces"),
    "yd": ("yard", "yards"),
    "mi": ("mile", "miles"),
    # "in" is deliberately NOT here: it is far too common a word, and "born in
    # 1990 in Berlin" would become "nineteen ninety inches". The height rule is
    # the only place inches are read, and there "ft" anchors it.
    "°f": ("degree Fahrenheit", "degrees Fahrenheit"),
    "°c": ("degree Celsius", "degrees Celsius"),
    "m": ("meter", "meters"),
    "g": ("gram", "grams"),
    "°": ("degree", "degrees"),
}
# A suffix only counts when NO letter follows it, or "5 grams" reads as "five
# gramsrams" (the "g" stolen out of the word) and "10 mètres" as "ten meters
# ètres". Any letter, not just ASCII — hence [^\W\d_] rather than [A-Za-z].
_NOT_LETTER = r"(?![^\W\d_])"

# ASCII-scoped ignorecase (?ai:) is load-bearing, not decoration: plain (?i:)
# folds 'ſ'->'s' and 'İ'->'i' under Unicode rules, so "lbſ"/"mİllion" would match
# a unit/magnitude and then miss the dict lookup (str.lower() does not fold them
# back) — a KeyError crash on text that merely *looks* like a unit.
_UNIT_ALT = (
    "(?ai:"
    + "|".join(sorted((u for u in _UNITS if len(u) > 1), key=len, reverse=True))
    + ")|["
    + "".join(sorted(u for u in _UNITS if len(u) == 1))
    + "]"
)

_MONTHS = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)  # fmt: skip

# How a URL/email is read out. Anything not listed is read as-is.
_SYMBOLS = {
    ".": " dot ",
    "/": " slash ",
    "-": " dash ",
    "_": " underscore ",
    "?": " question mark ",
    "=": " equals ",
    "&": " and ",
    "#": " hash ",
    "@": " at ",
    "%": " percent ",
    "+": " plus ",
    "~": " tilde ",
    ":": " colon ",
}
_TLDS = "com|org|net|io|dev|ai|co|edu|gov|app|info|xyz|me|uk|de|fr|br|jp|us|eu|tv"

# ─── FRACTION ────────────────────────────────────────────────────────────────
# Denominator → (singular, plural). Only the small denominators have a word; a
# bigger one reads "over", and a decimal numerator reads "out of" (a rating).
_DENOMINATORS = {
    2: ("half", "halves"),
    3: ("third", "thirds"),
    4: ("quarter", "quarters"),
    5: ("fifth", "fifths"),
    6: ("sixth", "sixths"),
    7: ("seventh", "sevenths"),
    8: ("eighth", "eighths"),
    9: ("ninth", "ninths"),
    10: ("tenth", "tenths"),
}

# ─── RATE ("100 km/h") ───────────────────────────────────────────────────────
_PER = {"h": "hour", "hr": "hour", "s": "second", "sec": "second", "min": "minute"}
_PER_ALT = "|".join(sorted(_PER, key=len, reverse=True))

# ─── EXPN (abbreviations) ────────────────────────────────────────────────────
# NeMo's WhiteListFst: a lookup table, higher priority than the other classes.
# "St." is absent — it is the one context-dependent entry, resolved in _saint().
_ABBREV = {
    "dr": "Doctor",
    "mr": "Mister",
    "mrs": "Missus",
    "ms": "Miss",
    "prof": "Professor",
    "mt": "Mount",
    "jr": "Junior",
    "sr": "Senior",
    "ave": "Avenue",
    "blvd": "Boulevard",
    "rd": "Road",
    "no": "number",
    "vs": "versus",
    "etc": "et cetera",
    "approx": "approximately",
}
_ABBREV_ALT = "|".join(sorted([*_ABBREV, "st"], key=len, reverse=True))

# Expansions that are a sentence's last word as often as not. For these the
# abbreviating period may ALSO be the sentence's period, so it is put back when
# one plausibly ended there — "etc. The next point" must not weld into one
# breath. A title ("Dr. Smith") is never sentence-final, so it never gets one.
_SENTENCE_FINAL = {"et cetera", "Street", "Road", "Avenue", "Boulevard", "Junior", "Senior"}

# ─── ROMAN ───────────────────────────────────────────────────────────────────
_ROMAN_VALUES = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100, "D": 500, "M": 1000}

# Counter words: "Chapter IV" is a cardinal ("Chapter four"), not an ordinal.
_ROMAN_CARDINAL_CUES = {
    "chapter", "part", "book", "act", "scene", "volume", "vol", "section",
    "appendix", "war", "type", "phase", "grade", "level", "class", "figure",
    "table", "article", "stage", "mark",
}  # fmt: skip

# Roman-spellable English words. Without this, "I did the MIX" reads as a number.
_ROMAN_BLOCKLIST = {
    "MIX", "MID", "DID", "DIM", "MILD", "CIVIC", "LIVID", "VIVID", "MIMIC",
    "ILL", "LID", "DILL", "MILL", "CID", "DC", "CV", "ID", "IX", "MM", "CM",
}  # fmt: skip

# ─── YEAR context gate ───────────────────────────────────────────────────────
# A 4-digit run in the year window is a year by default. These override it.
_ID_CUES = {
    "pin", "code", "room", "apt", "suite", "no", "number", "model", "serial",
    "id", "item", "page", "line", "unit", "flight", "route", "form", "rule",
    "box", "lot", "case", "part", "sku", "ext", "extension",
}  # fmt: skip
_YEAR_CUES = {
    "in", "since", "by", "until", "till", "from", "born", "of", "year", "circa",
    "around", "about", "during", "after", "before", "through", "copyright",
    "spring", "summer", "autumn", "fall", "winter", "©", *(m.lower() for m in _MONTHS),
}  # fmt: skip
# Plurals that do not end in "s" — "1985 people" is a count, not a year.
_IRREGULAR_PLURALS = {
    "people", "men", "women", "children", "feet", "teeth", "mice", "geese", "folk",
}  # fmt: skip
# Words ending in "s" that are not plural nouns.
_NOT_PLURAL = {
    "was", "is", "has", "its", "this", "yes", "less", "us", "as", "his", "hers",
    "thus", "plus", "always", "perhaps", "across", "unless", "versus",
}  # fmt: skip

# ─── TELEPHONE ───────────────────────────────────────────────────────────────
# A bare "555-1234" is shaped exactly like "pages 100-2000", so it is only a
# phone number next to a cue. Up to three words may sit between ("reach me at").
_PHONE_CUE = re.compile(
    r"\b(?:call|calls|called|phone|phoned|dial|dialled|dialed|tel|telephone|text"
    r"|contact|reach|fax|extension|ext|number|at)\b(?:\s+\w+){0,3}\W*$",
    re.IGNORECASE,
)

# ─── VERBATIM ────────────────────────────────────────────────────────────────
_VERBATIM = {"×": "times", "÷": "divided by", "=": "equals", "&": "and"}


def _roman_value(token: str) -> int:
    """ "XIV" -> 14. The token is already known to be well-formed."""
    total, prev = 0, 0
    for char in reversed(token):
        value = _ROMAN_VALUES[char]
        total += -value if value < prev else value
        prev = max(prev, value)
    return total


def _word_before(src: str, start: int) -> str:
    """The word immediately left of ``start`` ("" if none)."""
    m = re.search(r"([^\W\d_]+)\W*$", src[:start])
    return m.group(1) if m else ""


def _word_after(src: str, end: int) -> str:
    """The word immediately right of ``end`` ("" if none)."""
    m = re.match(r"\W*([^\W\d_]+)", src[end:])
    return m.group(1) if m else ""


def _is_plural_noun(word: str) -> bool:
    """A plural noun following a 4-digit run makes it a count, not a year."""
    low = word.lower()
    if low in _IRREGULAR_PLURALS:
        return True
    return len(low) > 2 and low.endswith("s") and low not in _NOT_PLURAL


def _fraction(numerator: str, denominator: str) -> str:
    """ "1/2" -> "one half"; "4.5/5" -> "four point five out of five" (a rating);
    "355/113" -> "three hundred fifty-five over one hundred thirteen"."""
    num_words, den_words = _number(numerator), _number(denominator)
    if "." in numerator or "." in denominator:
        return f"{num_words} out of {den_words}"
    den = int(denominator) if len(denominator) <= _MAX_CARDINAL_DIGITS else 0
    if den not in _DENOMINATORS:
        return f"{num_words} over {den_words}"
    singular, plural = _DENOMINATORS[den]
    return f"{num_words} {singular if num_words == 'one' else plural}"


def _saint(src: str, start: int, end: int) -> str:
    """ "St." is Saint or Street, and only the neighbours can say which.

    A capitalized word BEFORE it is a street name ("Main St."); a capitalized word
    after it and nothing before is a person or a place ("St. Peter"). The street
    reading wins the tie, because "Main St. The road..." is a sentence boundary
    and "Saint" would swallow it.
    """
    before, after = _word_before(src, start), _word_after(src, end)
    if before and before[:1].isupper():
        return "Street"
    return "Saint" if after[:1].isupper() else "Street"


def _speak_host(raw: str) -> str:
    """Spoken form of a URL/host/path fragment. Digits are read individually —
    "web3" is "web three", never "web three thousand"."""
    raw = re.sub(r"^[a-z][a-z0-9+.-]*://", "", raw, flags=re.IGNORECASE)
    raw = re.sub(r"^www\.", "", raw, flags=re.IGNORECASE).rstrip("/")
    out = [f" {_ONES[int(c)]} " if c.isdigit() else _SYMBOLS.get(c, c) for c in raw]
    return " ".join("".join(out).split())


def _split_trailing_punct(raw: str) -> tuple[str, str]:
    """A URL greedily eats the sentence's final period — give it back."""
    tail = ""
    while raw and raw[-1] in ".,;:!?)]}\"'":
        tail = raw[-1] + tail
        raw = raw[:-1]
    return raw, tail


# ─────────────────────────────────────────────────────────────────────────────
# The single pass
# ─────────────────────────────────────────────────────────────────────────────

# A written number: thousands separators or a bare run, optional fraction. The
# lookahead stops the separator branch from half-eating a malformed run
# ("1,2345") and leaving a digit behind.
# Three forms, most specific first. The SPACE-separated form carries an extra
# letter-guard the comma form does not need: a space is a real word separator, so
# "$5 747s" must fall back to "$5" + the plural "747s" rather than eat "5 747" and
# leave a stray "s" behind. A comma can never begin a word, so it needs no guard.
_NUM = (
    r"\d{1,3}(?:,\d{3})+(?:\.\d+)?(?!\d)"
    rf"|\d{{1,3}}(?:{_SEP_CLASS}\d{{3}})+(?:\.\d+)?(?!\d){_NOT_LETTER}"
    r"|\d+(?:\.\d+)?"
)

# A range endpoint. A leading zero means an id or a date fragment ("01-02"), not a
# span — but a lone "0" is a perfectly good bound ("0-5 items").
_SPAN = r"(?:0|[1-9]\d*)(?:\.\d+)?"

# Every quantifier below is BOUNDED, and that is a correctness property, not
# tidiness: an unbounded local part / label chain backtracks quadratically, so one
# long token ("a.a.a.a…", "1-1-1-1…") stalls the whole render — 10 KB of it cost
# 1.7s. The bounds are the real ones (RFC 5321: 64-char local part, 63-char label)
# and are generous in label COUNT, because a chain that stops one label short does
# not fail cleanly — it matches the tail and leaves an orphan ("a.b dot c dot …").
_MASTER = re.compile(
    rf"""
      (?P<email>[A-Za-z0-9._%+-]{{1,64}}@[A-Za-z0-9-]{{1,63}}
                (?:\.[A-Za-z0-9-]{{1,63}}){{1,8}})
    | (?P<url>
          (?i:https?://|ftp://|www\.)[^\s<>]+
        | (?i:[a-z0-9][a-z0-9-]{{0,62}}(?:\.[a-z0-9-]{{1,63}}){{0,8}}\.(?:{_TLDS}))
          (?![A-Za-z0-9-])(?:/[^\s<>]*)?
      )
    | (?P<usdate>(?<![\d/])(?P<uym>0?[1-9]|1[0-2])/(?P<uyd>0?[1-9]|[12]\d|3[01])
                 /(?P<uyy>1[1-9]\d{{2}}|20\d{{2}})(?![\d/]))
    | (?P<date>(?<![\d.,-])(?P<dy>1[1-9]\d{{2}}|20\d{{2}})
               -(?P<dm>0[1-9]|1[0-2])-(?P<dd>0[1-9]|[12]\d|3[01])(?![\d-]))
    | (?P<time>(?<!\d)(?P<th>\d{{1,2}}):(?P<tm>[0-5]\d)(?!\d)
               (?:\s*(?P<tap>[AaPp])(?:\.\s?[Mm]\.?|\s?[Mm]){_NOT_LETTER})?)
    | (?P<ratio>(?<!\d)(?P<ra>\d{{1,4}}):(?P<rb>\d{{1,4}})(?!\d))
    | (?P<money>(?P<cur>[$€£¥])\s?(?P<mamt>{_NUM})
                (?:\s?(?ai:(?P<mmag>{_MAG_ALT})){_NOT_LETTER})?)
    | (?P<ssn>(?<![\d-])\d{{3}}-\d{{2}}-\d{{4}}(?![\d-]))
    | (?P<phone>(?<![\d-])
        (?:
            \+\d{{1,3}}[-.\s]\d{{3}}[-.\s]\d{{3}}[-.\s]\d{{4}}
          | \+\d{{1,3}}[-.\s]\d{{3}}[-.\s]\d{{4}}
          | \(\d{{3}}\)\s?\d{{3}}[-.\s]\d{{4}}
          | \d{{3}}[-.\s]\d{{3}}[-.\s]\d{{4}}
          | [2-9]\d{{2}}-\d{{4}}
        )(?![\d-]))
    | (?P<rate>(?<!\d)(?P<ratenum>{_NUM})\s?(?P<rateunit>{_UNIT_ALT})
               /(?ai:(?P<rateper>{_PER_ALT})){_NOT_LETTER})
    | (?P<height>(?<!\d)(?P<hft>\d{{1,2}})\s*(?ai:ft)\s*
                 (?P<hin>\d{{1,2}})\s*(?ai:in){_NOT_LETTER})
    | (?P<range>(?<![\d.,-])(?P<r1>{_SPAN})\s*[-–]\s*(?P<r2>{_SPAN})
                (?:\s?(?P<rsuf>%|(?:{_UNIT_ALT}){_NOT_LETTER}))?
                (?![-\d]))
    | (?P<pct>(?<!\d)(?P<pnum>{_NUM})\s?%)
    | (?P<unit>(?<!\d)(?P<unum>{_NUM})\s?(?P<uname>{_UNIT_ALT}){_NOT_LETTER})
    | (?P<frac>(?<![\w/])(?P<fn>{_NUM})\s*/\s*(?P<fd>{_NUM})(?![\d/]))
    | (?P<ord>(?<!\d)(?P<onum>\d{{1,{_MAX_CARDINAL_DIGITS}}})
              (?ai:st|nd|rd|th){_NOT_LETTER})
    | (?P<plural>(?<![\d.,])['’]?(?P<cnum>{_NUM})['’]?s{_NOT_LETTER})
    | (?P<year>(?<![\d.,])(?P<ynum>1[1-9]\d{{2}}|20\d{{2}})(?![.,]?\d))
    | (?P<roman>(?<![A-Za-z])(?=[MDCLXVI]{{2,}}(?![A-Za-z]))
                M{{0,4}}(?:CM|CD|D?C{{0,3}})(?:XC|XL|L?X{{0,3}})(?:IX|IV|V?I{{0,3}})
                (?![A-Za-z]))
    | (?P<abbr>(?<![\w.])(?ai:(?P<aname>{_ABBREV_ALT}))\.)
    | (?P<sci>(?<!\w)(?P<smant>{_NUM})(?ai:e)(?P<sexp>[+-]?\d{{1,3}})(?!\w))
    | (?P<dec>(?<![\w.])\.(?P<dfrac>\d+)(?!\d*\.\d))
    | (?P<hash>\#(?=\s?\d))
    | (?P<sym>[×÷=&])
    | (?P<neg>(?<![\w%)\]])-(?=[\d$€£¥]))
    | (?P<num>(?<!\d)(?:{_NUM}))
    """,
    re.VERBOSE,
)


def _pad(m: Match[str], words: str) -> str:
    """Keep a rewrite from welding itself to an adjacent letter: "v2" must be
    "v two", not the unpronounceable "vtwo"."""
    src, start, end = m.string, m.start(), m.end()
    if start and src[start - 1].isalpha() and words[:1].isalpha():
        words = " " + words
    if end < len(src) and src[end].isalpha() and words[-1:].isalpha():
        words += " "
    return words


def _expand(m: Match[str]) -> str:
    """Expand whichever alternation branch matched."""
    if m["email"]:
        raw, tail = _split_trailing_punct(m["email"])
        local, _, domain = raw.partition("@")
        return f"{_speak_host(local)} at {_speak_host(domain)}{tail}"

    if m["url"]:
        raw, tail = _split_trailing_punct(m["url"])
        return _speak_host(raw) + tail

    if m["usdate"]:
        month = _MONTHS[int(m["uym"]) - 1]
        return f"{month} {_ordinal(int(m['uyd']))}, {_year(int(m['uyy']))}"

    if m["date"]:
        month = _MONTHS[int(m["dm"]) - 1]
        return f"{month} {_ordinal(int(m['dd']))}, {_year(int(m['dy']))}"

    if m["time"]:
        hour, minute = int(m["th"]), int(m["tm"])
        words = _cardinal(hour or 12)  # 0:30 is "twelve thirty"
        if minute == 0:
            words += " o'clock"
        elif minute < 10:
            words += f" oh {_ONES[minute]}"
        else:
            words += f" {_cardinal(minute)}"
        return f"{words} {m['tap'].lower()} m" if m["tap"] else words

    if m["ratio"]:
        return f"{_number(m['ra'])} to {_number(m['rb'])}"

    if m["money"]:
        return _money(m["cur"], m["mamt"], m["mmag"])

    if m["ssn"]:
        return _speak_digit_groups(m["ssn"])

    if m["phone"]:
        return _phone(m)

    if m["rate"]:
        _, plural = _UNITS[m["rateunit"].lower()]
        return f"{_number(m['ratenum'])} {plural} per {_PER[m['rateper'].lower()]}"

    if m["height"]:
        feet, inches = int(m["hft"]), int(m["hin"])
        foot = "foot" if feet == 1 else "feet"
        inch = "inch" if inches == 1 else "inches"
        return f"{_cardinal(feet)} {foot} {_cardinal(inches)} {inch}"

    if m["range"]:
        suffix = m["rsuf"]
        left, right = _span(m["r1"], m["r2"], bare=suffix is None)
        if suffix == "%":
            return f"{left} to {right} percent"
        if suffix:
            return f"{left} to {right} {_UNITS[suffix.lower()][1]}"
        return f"{left} to {right}"

    if m["pct"]:
        return f"{_number(m['pnum'])} percent"

    if m["unit"]:
        singular, plural = _UNITS[m["uname"].lower()]
        words = _number(m["unum"])
        # Only an exact 1 is singular — "1.0 km" is "one point zero kilometers".
        return f"{words} {singular if words == 'one' else plural}"

    if m["frac"]:
        return _fraction(m["fn"], m["fd"])

    if m["ord"]:
        return _ordinal(int(m["onum"]))

    if m["plural"]:  # any pluralised number, decade or not: "1990s", "747s", "6s"
        return _pluralize(_year_or_number(m["cnum"]))

    if m["year"]:
        return _year_in_context(m)

    if m["roman"]:
        return _roman(m)

    if m["abbr"]:
        return _abbreviation(m)

    if m["sci"]:
        exponent = int(m["sexp"])
        power = _ordinal(abs(exponent))
        sign = "minus " if exponent < 0 else ""
        return f"{_number(m['smant'])} times ten to the {sign}{power}"

    if m["dec"]:  # a bare ".5" — the whole part is absent, not zero-width
        return f"zero point {_spell(m['dfrac'])}"

    if m["hash"]:
        return "number "

    if m["sym"]:
        return _VERBATIM[m["sym"]]

    if m["neg"]:  # a hyphen glued to an amount, not preceded by one, IS a minus
        return "minus "

    return _number(m["num"])


def _speak_digit_groups(raw: str) -> str:
    """Digit-by-digit, one group per separator: "123-45-6789" -> "one two three,
    four five, six seven eight nine". The comma is a prosodic boundary, and it is
    the whole reason a phone number is legible when spoken."""
    groups = re.findall(r"\d+", raw)
    return ", ".join(_spell(g) for g in groups)


def _phone(m: Match[str]) -> str:
    """A telephone number, digit by digit — or, for the one ambiguous shape, a range.

    "555-1234" and "pages 100-2000" are the same shape. Only the longer forms (two
    separators, parentheses, a country code) are decisive on their own; the bare
    7-digit form needs a cue word before it, and without one it falls back to the
    range reading it has always had.
    """
    raw = m["phone"]
    groups = re.findall(r"\d+", raw)
    if len(groups) == 2 and not _PHONE_CUE.search(m.string[: m.start()]):
        left, right = _span(groups[0], groups[1], bare=True)
        return f"{left} to {right}"
    spoken = _speak_digit_groups(raw)
    return f"plus {spoken}" if raw.startswith("+") else spoken


def _year_in_context(m: Match[str]) -> str:
    """A 4-digit run in the year window, read as what the neighbours say it is.

    coli_a_00349 s.88: the verbalization of a token depends on what it represents,
    and a sequence label is how you find out. This is that, in the small: an id cue
    before ("PIN 1234") or a plural noun after ("1985 people") makes it a count.
    With no cue either way the year reading wins, as it always has.
    """
    raw = m["ynum"]
    before = _word_before(m.string, m.start()).lower()
    if before in _ID_CUES:
        return _number(raw)
    if before in _YEAR_CUES:
        return _year(int(raw))
    if _is_plural_noun(_word_after(m.string, m.end())):
        return _number(raw)
    return _year(int(raw))


def _roman(m: Match[str]) -> str:
    """A Roman numeral, but only where a cue proves it is one.

    coli_a_00349 s.484 names the failure — "misreading the Roman numeral II as the
    third" — and the safe rule is to expand nothing without evidence: a counter word
    ("Chapter IV") gives a cardinal, a proper noun ("Henry VIII") a regnal ordinal,
    and anything else is left written, because "MIX" and "DID" are English first.
    """
    token = m["roman"]
    if token in _ROMAN_BLOCKLIST:
        return token
    before = _word_before(m.string, m.start())
    value = _roman_value(token)
    if before.lower() in _ROMAN_CARDINAL_CUES:
        return _cardinal(value)
    if before[:1].isupper():  # a regnal name: "Henry VIII" -> "Henry the eighth"
        return f"the {_ordinal(value)}"
    return token


def _abbreviation(m: Match[str]) -> str:
    """A whitelisted abbreviation, period included.

    The period is consumed, so a sentence that ENDED on the abbreviation would lose
    its boundary ("etc. The next" -> "et cetera The next", one breathless run). For
    the expansions that plausibly end a sentence it is put back — see _SENTENCE_FINAL.
    """
    name = m["aname"].lower()
    if name == "st":
        words = _saint(m.string, m.start(), m.end())
    elif name == "no":
        # "No." is the word "no" unless a number follows it.
        rest = m.string[m.end() :]
        if not re.match(r"\s*\d", rest):
            return m.group(0)
        # "No.1" welds ("numberone") because the digit is not a letter and _pad only
        # separates letters. Carry the space — unless the source already has one.
        return _ABBREV["no"] + ("" if rest[:1].isspace() else " ")
    else:
        words = _ABBREV[name]

    if words in _SENTENCE_FINAL:
        rest = m.string[m.end() :]
        if not rest.strip() or re.match(r"\s+[A-Z]", rest):
            return words + "."
    return words


def _replace(m: Match[str]) -> str:
    return _pad(m, _expand(m))


def _money(symbol: str, amount: str, magnitude: str | None) -> str:
    """Currency the way a person says it: "$1.50" is "one dollar fifty", not
    "one point five zero dollars", and "$0.99" is "ninety-nine cents".

    The amount is compared as WORDS, never as int(): the capture is an unbounded
    digit run, and int() refuses to parse one past 4300 digits.
    """
    singular, plural, minor_sg, minor_pl = _CURRENCIES[symbol]
    # Every separator, not just the comma: "$5 747" reaches int() otherwise.
    for sep in _THOUSANDS_SEP:
        amount = amount.replace(sep, "")
    if magnitude:  # "$5 million" -> "five million dollars", never "$5 dollars million"
        return f"{_number(amount)} {_MAGNITUDES[magnitude.lower()]} {plural}"
    if "." in amount:
        whole, frac = amount.split(".", 1)
        if len(frac) > 2:  # not money any more — a plain decimal amount
            return f"{_number(amount)} {plural}"
        major, minor = _integer(whole), int(frac.ljust(2, "0"))  # frac: 2 digits max
        if major == "zero" and minor:
            return f"{_cardinal(minor)} {minor_sg if minor == 1 else minor_pl}"
        head = f"{major} {singular if major == 'one' else plural}"
        return head if minor == 0 else f"{head} {_cardinal(minor)}"
    words = _integer(amount)
    return f"{words} {singular if words == 'one' else plural}"


# ─────────────────────────────────────────────────────────────────────────────
# Non-English (optional, via num2words)
# ─────────────────────────────────────────────────────────────────────────────

# Every number-shaped token, separators included — because the SEPARATORS are what
# must be inspected: "3,14" is pi in pt/de, so a run touching a "." or a "," is left
# written rather than guessed at. Matching it (and rejecting it in the callback) is
# the only way a number can also be recognised when it merely ABUTS punctuation —
# "Temos 5." and "5, 6 e 7" are the common case, and a boundary rule that demanded
# a clean neighbour silently left their digits behind.
_FOREIGN_NUM = re.compile(r"\d[\d.,]*\d|\d")


def _base_language(language: str) -> str:
    """ "en_US" / " en-GB " -> "en". Both separators are in the wild (BCP-47 vs the
    POSIX locale spelling) and the engines are not consistent about which."""
    return re.split(r"[-_]", language.strip())[0].lower()


def _verbalize_foreign(text: str, language: str) -> str:
    """Numbers via num2words. A no-op if it is missing or has no such language —
    an un-expanded number still speaks; a crash mid-render does not."""
    try:
        from num2words import num2words  # type: ignore[import-untyped]
    except ImportError:
        logger.debug("num2words missing: leaving %r text unnormalized", language)
        return text

    # "pt-br" may or may not be a distinct converter; fall back to the base tag.
    lang = ""
    for candidate in dict.fromkeys((language.strip(), _base_language(language))):
        try:
            num2words(1, lang=candidate)
        except (NotImplementedError, ValueError, TypeError):
            continue
        lang = candidate
        break
    if not lang:
        logger.debug("num2words has no language %r: leaving text unnormalized", language)
        return text

    def one(m: Match[str]) -> str:
        raw = m.group(0)
        if not raw.isdigit() or len(raw) > _MAX_CARDINAL_DIGITS:
            return raw  # a separator (locale-ambiguous) or an id, not a quantity
        value = int(raw)
        to = "year" if len(raw) == 4 and 1100 <= value <= 2099 else "cardinal"
        try:
            return str(num2words(value, to=to, lang=lang))
        except (NotImplementedError, OverflowError, ValueError, TypeError):
            return raw  # this one number stays written; the rest still speak

    return _FOREIGN_NUM.sub(one, text)


def verbalize(text: str, language: str = "en") -> str:
    """Rewrite written forms into their spoken form (digits -> words, etc.)."""
    if not text:
        return text
    base = _base_language(language) if language else ""
    if base and base != "en":
        return _verbalize_foreign(text, language)
    return _MASTER.sub(_replace, text)
