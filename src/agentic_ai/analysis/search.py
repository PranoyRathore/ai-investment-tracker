"""Hybrid keyword + semantic search, used by both flows and by Evidence Search.

Search only decides which passages deserve a closer look; it never establishes a fact.
If the embedding API can't be reached, search falls back to keyword results and says so.
"""

import logging
from dataclasses import dataclass, field

import psycopg

from agentic_ai.database import passages, runs
from agentic_ai.database.passages import Filters

log = logging.getLogger("agentic_ai.analysis")


@dataclass
class SearchResult:
    rows: list[dict]
    semantic: bool = True       # False when the query couldn't be embedded
    note: str | None = None
    queries: list[str] = field(default_factory=list)


class QueryEmbedder:
    """Embeds search phrases when they are used, with a small in-process cache. Nothing is
    stored in the database for them."""

    def __init__(self, embedder):
        self.embedder = embedder
        self.cache: dict[str, object] = {}

    def __call__(self, conn: psycopg.Connection | None, query: str):
        if self.embedder is None:
            return None
        if query not in self.cache:
            self.cache[query] = self.embedder.embed_query(query)
            if conn is not None:
                runs.count_usage(conn, "embed_query", 1)
        return self.cache[query]


def search(
    conn: psycopg.Connection, query: str, filters: Filters | None, query_embedder: QueryEmbedder | None,
    limit: int = 20, match_any: bool = True,
) -> SearchResult:
    vector, note = None, None
    if query_embedder is not None:
        try:
            vector = query_embedder(conn, query)
        except Exception as e:  # noqa: BLE001 - search still works without the vector
            log.warning("query embedding failed, using keyword search only: %s", e)
            note = "Semantic search is unavailable, so these are keyword results only."
    else:
        note = "Semantic search is off, so these are keyword results only."
    rows = passages.hybrid_search(conn, query, vector, filters, limit=limit, match_any=match_any)
    return SearchResult(rows, semantic=vector is not None, note=note, queries=[query])


def multi_search(
    conn: psycopg.Connection, queries: list[str], filters: Filters | None,
    query_embedder: QueryEmbedder | None, per_query: int = 10, limit: int = 20,
    terms: list[str] | None = None, term_limit: int = 40,
) -> SearchResult:
    """Run several concept queries and merge them by RRF over their result lists. Passages
    that name an exact term are always kept, after the ranked ones."""
    scores: dict[str, float] = {}
    by_id: dict[str, dict] = {}
    semantic, note = True, None
    for query in queries:
        result = search(conn, query, filters, query_embedder, limit=per_query)
        semantic = semantic and result.semantic
        note = note or result.note
        for rank, row in enumerate(result.rows, 1):
            scores[row["id"]] = scores.get(row["id"], 0.0) + 1.0 / (passages.RRF_K + rank)
            by_id.setdefault(row["id"], row)
    ranked = sorted(scores, key=lambda pid: (-scores[pid], pid))[:limit]
    rows = [{**by_id[pid], "score": scores[pid], "via": "search"} for pid in ranked]
    if terms:
        kept = {r["id"] for r in rows}
        for row in passages.phrase_matches(conn, terms, filters, limit=term_limit):
            if row["id"] not in kept:
                rows.append({**row, "via": "term"})
                kept.add(row["id"])
    return SearchResult(rows, semantic=semantic, note=note, queries=list(queries))


CONTEXT_CHARS = 800


def same_turn(a: dict, b: dict) -> bool:
    """True when two passages are the same speaker's turn or the same filing section, so
    text running from one into the other is consecutive."""
    return (not a.get("is_table") and not b.get("is_table")
            and a.get("section") == b.get("section") and a.get("speaker") == b.get("speaker"))


def with_context(conn: psycopg.Connection, row: dict, n: int = 1) -> str:
    """The passage with its neighbours, marked so the LLM knows which one to quote from.

    Neighbours show the text nearest the passage: the end of the one before and the start of
    the one after. A neighbour that continues the same speaker's turn or filing section is
    marked [continues]; a quote may run on into it (see `locate`)."""
    if n <= 0:
        return row["text"]
    parts = []
    for nb in passages.neighbours(conn, row["document_id"], row["position"], n):
        if nb["id"] == row["id"]:
            parts.append(f"<<PASSAGE>>\n{nb['text']}\n<</PASSAGE>>")
            continue
        if nb["is_table"]:
            continue
        text = nb["text"]
        if len(text) > CONTEXT_CHARS:
            text = ("…" + text[-CONTEXT_CHARS:]) if nb["position"] < row["position"] else (text[:CONTEXT_CHARS] + "…")
        label = "[continues]" if abs(nb["position"] - row["position"]) == 1 and same_turn(nb, row) else "[context]"
        parts.append(f"{label} {text}")
    return "\n\n".join(parts)


def locate(conn: psycopg.Connection, quote: str, row: dict, n: int = 1) -> dict | None:
    """The passage a quote belongs to, or None if the quote isn't in the text the LLM saw.

    Checked in order: the passage itself, a neighbour on its own, then the passage joined with
    a neighbour that continues the same turn or section (a quote that runs across a chunk
    boundary). A quote that crosses a boundary is kept on the passage it was read from."""
    from agentic_ai.analysis import verify

    if verify.quote_in_passage(quote, row["text"]):
        return row
    nbs = passages.neighbours(conn, row["document_id"], row["position"], n)
    for nb in nbs:
        if nb["id"] != row["id"] and verify.quote_in_passage(quote, nb["text"]):
            return passages.get(conn, nb["id"])
    for nb in nbs:
        if abs(nb["position"] - row["position"]) != 1 or not same_turn(nb, row):
            continue
        first, second = (nb, row) if nb["position"] < row["position"] else (row, nb)
        if verify.quote_in_passage(quote, f"{first['text']} {second['text']}"):
            return row
    return None
