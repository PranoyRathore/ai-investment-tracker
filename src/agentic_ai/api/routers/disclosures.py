"""Disclosure search (also used by the CSV export) and the Source panel."""

import csv
import io

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse

from agentic_ai.api import services
from agentic_ai.api.deps import get_conn
from agentic_ai.api.schemas import Disclosure, DisclosurePage, Source
from agentic_ai.database import disclosures as ddb
from agentic_ai.database import passages

router = APIRouter(prefix="/api", tags=["disclosures"])
CSV_FIELDS = ["id", "ticker", "company", "fiscal_period", "doc_type", "disclosure_type", "scope",
              "summary", "exact_quote", "initiative", "amount_text", "amount_value", "amount_unit",
              "metric_name", "metric_value", "metric_unit", "direction", "is_forward_looking",
              "review_status", "source_url"]


def _filters(ticker, type_, scope, doc_type, period_from, period_to, q, review_status, initiative_id,
             include_boilerplate) -> dict:
    return {"tickers": [t.upper() for t in ticker or []], "types": type_ or [], "scopes": scope or [],
            "doc_types": doc_type or [], "period_from": period_from, "period_to": period_to, "q": q,
            "review_status": review_status, "initiative_id": initiative_id,
            "include_boilerplate": include_boilerplate}


@router.get("/disclosures", response_model=DisclosurePage)
def list_disclosures(
    ticker: list[str] | None = Query(None), type: list[str] | None = Query(None),
    scope: list[str] | None = Query(None), doc_type: list[str] | None = Query(None),
    period_from: str | None = None, period_to: str | None = None, q: str | None = None,
    review_status: str | None = None, initiative_id: int | None = None,
    include_boilerplate: bool = False, limit: int = Query(50, le=1000), offset: int = 0,
    conn: psycopg.Connection = Depends(get_conn),
):
    f = _filters(ticker, type, scope, doc_type, period_from, period_to, q, review_status,
                 initiative_id, include_boilerplate)
    rows, total = ddb.list_visible(conn, f, limit, offset)
    return {"items": rows, "total": total, "limit": limit, "offset": offset}


@router.get("/disclosures.csv")
def export_disclosures(
    ticker: list[str] | None = Query(None), type: list[str] | None = Query(None),
    scope: list[str] | None = Query(None), doc_type: list[str] | None = Query(None),
    period_from: str | None = None, period_to: str | None = None, q: str | None = None,
    include_boilerplate: bool = False, conn: psycopg.Connection = Depends(get_conn),
):
    """The filtered disclosures as CSV, with quotes and source links for citation."""
    f = _filters(ticker, type, scope, doc_type, period_from, period_to, q, None, None, include_boilerplate)
    rows, _ = ddb.list_visible(conn, f, limit=100000, offset=0)
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=CSV_FIELDS, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(rows)
    return StreamingResponse(iter([buf.getvalue()]), media_type="text/csv",
                             headers={"Content-Disposition": "attachment; filename=disclosures.csv"})


@router.get("/disclosures/{disclosure_id}", response_model=Disclosure)
def get_disclosure(disclosure_id: int, conn: psycopg.Connection = Depends(get_conn)):
    rows, _ = ddb.list_visible(conn, {"ids": [disclosure_id], "include_boilerplate": True}, 1, 0)
    row = rows[0] if rows else ddb.get(conn, disclosure_id)
    if row is None:
        raise HTTPException(404, f"No disclosure {disclosure_id}")
    return row


@router.get("/disclosures/{disclosure_id}/source", response_model=Source)
def disclosure_source(disclosure_id: int, conn: psycopg.Connection = Depends(get_conn)):
    d = ddb.get(conn, disclosure_id)
    if d is None:
        raise HTTPException(404, f"No disclosure {disclosure_id}")
    return services.source(conn, d["passage_id"], d["exact_quote"])


@router.get("/passages/{passage_id}/source", response_model=Source)
def passage_source(passage_id: str, quote: str | None = None, conn: psycopg.Connection = Depends(get_conn)):
    """The Source panel for any quote: criterion evidence, TEG measurements or search hits."""
    data = services.source(conn, passage_id, quote)
    if data is None:
        raise HTTPException(404, f"No passage {passage_id}")
    return data


@router.get("/documents/{document_id}")
def get_document(document_id: int, conn: psycopg.Connection = Depends(get_conn)) -> dict:
    """The stored copy: the document's record and every passage in order."""
    from agentic_ai.database import documents

    doc = documents.get(conn, document_id)
    if doc is None:
        raise HTTPException(404, f"No document {document_id}")
    rows = conn.execute(
        "SELECT id, position, section, speaker, page, is_table, text FROM passages "
        "WHERE document_id = %s ORDER BY position", (document_id,)).fetchall()
    company = services.company_details().get(doc["ticker"], {}).get("name", doc["ticker"])
    return {"document": {k: v for k, v in doc.items() if k not in ("last_error",)},
            "company": company, "passages": rows}
