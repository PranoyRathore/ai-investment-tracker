"""Disclosure scope, decided by code from the words in the quote.

Scope says whether a quote is about AI: ai_specific (names AI and nothing else),
ai_and_digital (names AI and other technology work) or broad_technology (names no AI). That is
a rule about words, and the LLM didn't follow it: it took AI from the surrounding passage or
from the analyst's question even when the quote named none. Code applies a word rule the same
way every time. The terms are in configs/extraction.yaml under `scope`.
"""

import re
from functools import lru_cache

import psycopg

from agentic_ai.config import cached_config


def rules() -> dict:
    return cached_config("extraction").get("scope", {})


def _words(terms: list[str], case_sensitive: bool) -> re.Pattern | None:
    if not terms:
        return None
    alts = "|".join(re.escape(t) for t in sorted(terms, key=len, reverse=True))
    plural = "" if case_sensitive else "s?"   # "predictive models" matches "predictive model"
    return re.compile(rf"(?<![A-Za-z0-9])(?:{alts}){plural}(?![A-Za-z0-9])", 0 if case_sensitive else re.IGNORECASE)


@lru_cache(maxsize=4)
def _patterns(key: str) -> tuple:
    cfg = rules()
    ai = [p for p in (_words(cfg.get("ai_terms", []) + cfg.get("ai_products", []), False),
                      _words(cfg.get("ai_abbreviations", []), True)) if p]
    followers = cfg.get("ai_followers", [])
    follow = re.compile(rf"^[\s-]*(?:enabled|powered|based|driven)?[\s-]*(?:{'|'.join(map(re.escape, followers))})(?![A-Za-z])",
                        re.IGNORECASE) if followers else None
    abbreviations = set(cfg.get("ai_abbreviations", []))
    other = [p for p in (_words([t for t in cfg.get("other_terms", []) if t not in abbreviations and not t.isupper()], False),
                         _words([t for t in cfg.get("other_terms", []) if t.isupper()], True)) if p]
    return ai, follow, other


def classify(quote: str) -> str:
    """ai_specific, ai_and_digital or broad_technology, from the quote's own words."""
    ai, follow, other = _patterns(str(sorted(rules().items())))
    spans = []
    for pattern in ai:
        for m in pattern.finditer(quote):
            end = m.end()
            if follow:
                f = follow.match(quote[end:])
                if f:
                    end += f.end()
            spans.append((m.start(), end))
    if not spans:
        return "broad_technology"
    rest = list(quote)
    for start, end in spans:
        rest[start:end] = " " * (end - start)
    rest = "".join(rest)
    return "ai_and_digital" if any(p.search(rest) for p in other) else "ai_specific"


def apply(conn: psycopg.Connection, ticker: str) -> int:
    """Set the scope of current, unreviewed disclosures from their quotes. Reviewed rows keep
    theirs, since a reviewer may have corrected it."""
    if not rules():
        return 0
    rows = conn.execute(
        "SELECT id, exact_quote, scope FROM disclosures WHERE ticker = %s AND superseded_by_run_id IS NULL "
        "AND review_status = 'unreviewed'", (ticker,)).fetchall()
    changed = 0
    for r in rows:
        s = classify(r["exact_quote"])
        if s != r["scope"]:
            conn.execute("UPDATE disclosures SET scope = %s WHERE id = %s", (s, r["id"]))
            changed += 1
    return changed
