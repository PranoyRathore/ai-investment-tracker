"""Hybrid search across passages and disclosures (Evidence Search)."""

import psycopg
from fastapi import APIRouter, Depends, Query

from agentic_ai.analysis.search import QueryEmbedder, search
from agentic_ai.api.deps import get_conn
from agentic_ai.api.schemas import SearchResponse
from agentic_ai.database import disclosures as ddb
from agentic_ai.database.passages import Filters
from agentic_ai.ingestion.segment import section_title

router = APIRouter(prefix="/api", tags=["search"])
_query_embedder: QueryEmbedder | None = None
_embedder_failed = False


def query_embedder() -> QueryEmbedder | None:
    global _query_embedder, _embedder_failed
    if _query_embedder is None and not _embedder_failed:
        try:
            from agentic_ai.ingestion.embed import get_embedder

            _query_embedder = QueryEmbedder(get_embedder())
        except Exception:  # noqa: BLE001 - keyword search still works
            _embedder_failed = True
    return _query_embedder


@router.get("/search", response_model=SearchResponse)
def hybrid_search(
    q: str, ticker: list[str] | None = Query(None), doc_type: list[str] | None = Query(None),
    period_from: str | None = None, period_to: str | None = None, semantic: bool = True,
    limit: int = Query(25, le=100), conn: psycopg.Connection = Depends(get_conn),
):
    filters = Filters(tickers=[t.upper() for t in ticker or []], doc_types=doc_type or [],
                      period_from=period_from, period_to=period_to, include_tables=False)
    qe = query_embedder() if semantic else None
    result = search(conn, q, filters, qe, limit=limit, match_any=len(q.split()) > 3)
    conn.commit()  # the query-embedding usage count
    discl, _ = ddb.list_visible(conn, {"tickers": filters.tickers, "q": q, "doc_types": filters.doc_types,
                                       "period_from": period_from, "period_to": period_to}, 25, 0)
    hits = [{**r, "section_title": section_title(r.get("section"), r.get("doc_type"))} for r in result.rows]
    return {"query": q, "semantic": result.semantic, "note": result.note, "passages": hits,
            "disclosures": discl}
