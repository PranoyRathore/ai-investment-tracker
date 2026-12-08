"""Matching system outputs to labels.

The LLM rarely returns exactly the labeled text: it may quote one sentence where the label has
two, or the reverse. Two quotes match when, after the same normalization the quote check uses
(spacing, dashes, apostrophes), one contains the other, or they share at least half their
words. Matching is one-to-one: each label and each output is used at most once, best pairs
first.
"""

import re

from agentic_ai.analysis import verify

MIN_OVERLAP = 0.5


def _norm(text: str) -> str:
    return verify.normalize(text or "").strip(" .,;:“”\"'")


def words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", _norm(text).lower()))


def overlap(a: str, b: str) -> float:
    """1.0 when one quote contains the other, otherwise the share of shared words (Jaccard)."""
    na, nb = _norm(a).lower(), _norm(b).lower()
    if not na or not nb:
        return 0.0
    if na in nb or nb in na:
        return 1.0
    wa, wb = words(a), words(b)
    return len(wa & wb) / len(wa | wb) if wa and wb else 0.0


def quotes_match(a: str, b: str) -> bool:
    return overlap(a, b) >= MIN_OVERLAP


def match(labels: list[dict], outputs: list[dict], label_text=lambda x: x["quote"],
          output_text=lambda x: x["exact_quote"]) -> list[tuple[int, int, float]]:
    """One-to-one matches as (label index, output index, overlap), best overlap first."""
    pairs = sorted(
        ((overlap(label_text(lab), output_text(out)), i, j)
         for i, lab in enumerate(labels) for j, out in enumerate(outputs)),
        reverse=True,
    )
    used_l, used_o, result = set(), set(), []
    for score, i, j in pairs:
        if score < MIN_OVERLAP:
            break
        if i in used_l or j in used_o:
            continue
        used_l.add(i)
        used_o.add(j)
        result.append((i, j, score))
    return result


def contains(text: str, phrase: str) -> bool:
    """True if the passage text contains the phrase, after normalization."""
    return _norm(phrase).lower() in _norm(text).lower()
