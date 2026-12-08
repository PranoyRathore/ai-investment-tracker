"""Exact-quote and number checks, used by both flows.

A quote passes only if it appears in its passage after both are normalized the same way:
case, whitespace, and the characters EdgarTools rewrites (dashes, apostrophes and quotes)
are treated as equal. Nothing else is forgiven, so a stored quote is always the company's
own wording.
"""

import re

_EQUIVALENTS = str.maketrans({
    "‘": "'", "’": "'", "‚": "'", "′": "'", "`": "'",
    "“": '"', "”": '"', "„": '"', "″": '"',
    "‐": "-", "‑": "-", "‒": "-", "–": "-", "—": "-", "―": "-",
    "−": "-", " ": " ", " ": " ", " ": " ", "…": "...",
    "•": " ", "●": " ", "▪": " ",
})  # fmt: skip


def normalize(text: str) -> str:
    text = (text or "").translate(_EQUIVALENTS)
    text = text.replace("'", "")  # EdgarTools drops some apostrophes
    text = re.sub(r"\s*-\s*", "-", text)
    return " ".join(text.lower().split())


def quote_in_passage(quote: str, passage: str, min_chars: int = 12) -> bool:
    """True if the quote appears in the passage. Very short quotes don't count."""
    q = normalize(quote).strip(" .,;:")
    if len(q) < min_chars:
        return False
    return q in normalize(passage)


def find_quote(quote: str, passages: list[dict]) -> dict | None:
    """The first passage (dict with 'text') containing the quote, or None."""
    for p in passages:
        if quote_in_passage(quote, p["text"]):
            return p
    return None


_NUMBER = re.compile(r"(?<![\w.])-?\d[\d,]*(?:\.\d+)?")
_WORD_NUMBERS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
    "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "fifteen": 15, "twenty": 20,
    "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "ninety": 90, "hundred": 100,
    "half": 50, "a third": 33, "a quarter": 25,
}  # fmt: skip


def numbers_in(text: str) -> set[float]:
    """Every number written in the text, as digits or common words."""
    found = set()
    for m in _NUMBER.finditer(text or ""):
        try:
            found.add(float(m.group().replace(",", "")))
        except ValueError:
            continue
    lowered = (text or "").lower()
    for word, value in _WORD_NUMBERS.items():
        if re.search(rf"\b{word}\b", lowered):
            found.add(float(value))
    return found


def number_in_quote(value: float | None, quote: str) -> bool:
    """True if the value is written in the quote. None counts as present (nothing to check)."""
    if value is None:
        return True
    found = numbers_in(quote)
    return any(abs(value - n) < 1e-6 * max(1.0, abs(n)) for n in found)


def numbers_in_quote(values: list[float | None], quote: str) -> bool:
    return all(number_in_quote(v, quote) for v in values)
