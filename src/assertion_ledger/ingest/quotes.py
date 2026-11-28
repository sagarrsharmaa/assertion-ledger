"""Deterministic grounding checks for LLM-extracted claims (ADR-019).

The LLM proposes; these functions decide. Nothing here calls a model.

- `find_quote`: the quote must be copied from the document. Matching is exact, except
  that runs of whitespace and typographic quotes/dashes are treated as equal, and, as a
  last resort, a symbol or punctuation mark directly before a digit is ignored on both
  sides: gemini-3.1-flash-lite garbles "₹89,000" into "—89,000" or "\u200989,000" in about
  12% of quotes (docs/extraction-v1.md). Letters and digits must always match. Every
  later check (value, currency) reads the DOCUMENT's text at the located span, never
  the model's string, so a garbled quote can't smuggle in a value.
- `numbers_in` / `value_in_quote`: the extracted value must be written in the quote.
  "₹1,14,000", "INR 114,000", "114k" and "1.14 lakh" all read as 114000. A value the
  model *computed* (12 x a monthly fee, a currency conversion) is not in the quote and
  is rejected.
- `dates_in`: an effective date must be written in the document.
- `ref_ids` / `ref_matches`: "supersedes contract #935" links to an earlier record only
  through the identifier tokens ("935"), never through prose like "all previous contracts".
- `has_cue`: supersession and withdrawal claims need the wording to back them.
"""

import re
from datetime import date
from decimal import Decimal, InvalidOperation

_TYPO = str.maketrans(
    {
        "‘": "'",
        "’": "'",
        "‚": "'",
        "“": '"',
        "”": '"',
        "„": '"',
        "‐": "-",
        "‑": "-",
        "‒": "-",
        "–": "-",
        "—": "-",
        "−": "-",
        " ": " ",
        " ": " ",
        " ": " ",
    }
)


def _symbol_before_digit(chars: str, i: int) -> bool:
    """Is chars[i] a symbol/punctuation mark right before a number ("₹89", "₹ 89", "#935")?"""
    ch = chars[i]
    if ch.isalnum() or ch.isspace():
        return False
    nxt = chars[i + 1 : i + 3]
    return bool(nxt) and (nxt[0].isdigit() or (nxt[0] == " " and nxt[1:2].isdigit()))


def _normalize_with_map(text: str, *, drop_symbols: bool = False) -> tuple[str, list[int]]:
    """Translate typographic characters and collapse whitespace (optionally drop symbols
    right before digits); keep each output character's offset in the original text so a
    match can be mapped back."""
    out: list[str] = []
    offsets: list[int] = []
    in_space = False
    chars = text.translate(_TYPO)
    for i, ch in enumerate(chars):
        if drop_symbols and _symbol_before_digit(chars, i):
            continue
        if ch.isspace():
            if not in_space and out:
                out.append(" ")
                offsets.append(i)
            in_space = True
            continue
        in_space = False
        out.append(ch)
        offsets.append(i)
    if out and out[-1] == " ":
        out.pop()
        offsets.pop()
    return "".join(out), offsets


def find_quote(text: str, quote: str) -> tuple[int, int] | None:
    """(start, end) of `quote` in `text`, or None if it isn't there."""
    if not quote or not quote.strip():
        return None
    i = text.find(quote)
    if i >= 0:
        return i, i + len(quote)
    for drop_symbols in (False, True):
        norm_text, offsets = _normalize_with_map(text, drop_symbols=drop_symbols)
        norm_quote, _ = _normalize_with_map(quote, drop_symbols=drop_symbols)
        j = norm_text.find(norm_quote) if norm_quote else -1
        if j >= 0:
            start, end = offsets[j], offsets[j + len(norm_quote) - 1] + 1
            # widen to include a dropped symbol right before the span ("₹" in "₹89,000")
            while start > 0 and _symbol_before_digit(text.translate(_TYPO), start - 1):
                start -= 1
            return start, end
    return None


# ── numbers ──

_MULTIPLIERS = {
    "k": Decimal(1_000),
    "thousand": Decimal(1_000),
    "lakh": Decimal(100_000),
    "lakhs": Decimal(100_000),
    "lac": Decimal(100_000),
    "lacs": Decimal(100_000),
    "l": Decimal(100_000),
    "crore": Decimal(10_000_000),
    "crores": Decimal(10_000_000),
    "cr": Decimal(10_000_000),
    "million": Decimal(1_000_000),
    "mn": Decimal(1_000_000),
}
_NUMBER_RE = re.compile(
    r"(?<!\w)(?<!\d\.)(?<!\d,)"  # not glued to a word ("v4.1") or inside another number
    r"(\d{1,3}(?:,\d{2,3})+|\d+)(\.\d+)?"  # 114,000 · 1,14,000 · 89000 · 1.14
    r"(?:\s?(k|thousand|lakhs?|lacs?|l|crores?|cr|million|mn))?"
    r"(?![A-Za-z0-9])",
    re.IGNORECASE,
)


def numbers_in(text: str) -> list[Decimal]:
    """Every number written in `text`, with k/lakh/crore/million expanded."""
    found: list[Decimal] = []
    for whole, frac, unit in _NUMBER_RE.findall(text.translate(_TYPO)):
        try:
            number = Decimal(whole.replace(",", "") + (frac or ""))
        except InvalidOperation:  # pragma: no cover - the regex only admits digits
            continue
        if unit:
            number *= _MULTIPLIERS[unit.lower()]
        found.append(number)
    return found


def value_in_quote(value: float | int, quote: str) -> bool:
    try:
        target = Decimal(str(value))
    except InvalidOperation:
        return False
    return any(n == target for n in numbers_in(quote))


# ── currencies ──

CURRENCY_MARKERS = {
    "INR": re.compile(r"₹|\bINR\b|\bRs\.?(?=\s?\d)|\brupees?\b", re.IGNORECASE),
    "USD": re.compile(r"\$|\bUSD\b|\bdollars?\b", re.IGNORECASE),
    "EUR": re.compile(r"€|\bEUR\b|\beuros?\b", re.IGNORECASE),
    "GBP": re.compile(r"£|\bGBP\b|\bpounds?\b", re.IGNORECASE),
}


def currencies_in(text: str) -> set[str]:
    return {code for code, pattern in CURRENCY_MARKERS.items() if pattern.search(text)}


# ── dates ──

_MONTHS = {
    name: i
    for i, names in enumerate(
        [
            ("january", "jan"),
            ("february", "feb"),
            ("march", "mar"),
            ("april", "apr"),
            ("may",),
            ("june", "jun"),
            ("july", "jul"),
            ("august", "aug"),
            ("september", "sep", "sept"),
            ("october", "oct"),
            ("november", "nov"),
            ("december", "dec"),
        ],
        start=1,
    )
    for name in names
}
_MONTH = r"(" + "|".join(sorted(_MONTHS, key=len, reverse=True)) + r")\.?"
_DAY = r"(\d{1,2})(?:st|nd|rd|th)?"
_DATE_PATTERNS = [
    (re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b"), ("y", "m", "d")),
    (re.compile(rf"\b{_DAY}(?:\s+of)?\s+{_MONTH},?\s+(\d{{4}})\b", re.IGNORECASE), ("d", "M", "y")),
    (re.compile(rf"\b{_MONTH}\s+{_DAY},?\s+(\d{{4}})\b", re.IGNORECASE), ("M", "d", "y")),
]


def dates_in(text: str) -> set[date]:
    """Dates written as 2026-12-01, '1 December 2026', '1st of Dec 2026' or 'December 1, 2026'.
    Numeric forms like 01/12/2026 are skipped: day-first or month-first is ambiguous."""
    found: set[date] = set()
    for pattern, order in _DATE_PATTERNS:
        for match in pattern.finditer(text):
            parts = dict(zip(order, match.groups(), strict=True))
            month = _MONTHS[parts["M"].lower()] if "M" in parts else int(parts["m"])
            try:
                found.add(date(int(parts["y"]), month, int(parts["d"])))
            except ValueError:
                continue  # 31 February
    return found


def date_grounded(day: date, text: str, observed: date) -> bool:
    """A start date must be written in the document. The day the statement was made is
    always allowed ("effective immediately", "from today")."""
    return day == observed or day in dates_in(text)


# ── cues and references ──

SUPERSESSION_CUE = re.compile(r"supersed|replac|amend|in (?:place|lieu) of|revis", re.IGNORECASE)
WITHDRAWAL_CUE = re.compile(
    r"\bvoid|withdr[ae]w|cancel|rescind|revok|retract|in error|by mistake|"
    r"removed from|terminat|annul",
    re.IGNORECASE,
)


def has_cue(text: str, cue: re.Pattern[str]) -> bool:
    return cue.search(text) is not None


def ref_ids(ref: str) -> frozenset[str]:
    """Identifier tokens of a document reference: the tokens that contain a digit.
    'contract #935' -> {'935'}; 'Travel policy v4.1' -> {'v4.1'}; 'all previous contracts' -> {}."""
    tokens = ref.translate(_TYPO).casefold().split()
    ids = set()
    for tok in tokens:
        tok = tok.strip(".,;:()[]{}\"'").lstrip("#")
        if any(ch.isdigit() for ch in tok):
            ids.add(tok)
    return frozenset(ids)


def ref_matches(ref: str, source_ref: str | None) -> bool:
    """Does a reference written in a document point at the record with `source_ref`?
    Only identifier tokens count, so prose can never link to anything."""
    if not source_ref:
        return False
    ids = ref_ids(ref)
    return bool(ids) and ids == ref_ids(source_ref)
