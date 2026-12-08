"""Ingestion status: document counts by status, and failed or flagged files. Also reviewer
agreement with the automatic checks (production monitoring)."""

import psycopg
from fastapi import APIRouter, Depends

from agentic_ai.api import services
from agentic_ai.api.deps import get_conn
from agentic_ai.api.schemas import IngestionStatus
from agentic_ai.database import monitoring

router = APIRouter(prefix="/api/ingestion", tags=["ingestion"])


@router.get("/status", response_model=IngestionStatus)
def ingestion_status(conn: psycopg.Connection = Depends(get_conn)):
    return services.ingestion_status(conn)


@router.get("/agreement")
def review_agreement(weeks: int = 12, conn: psycopg.Connection = Depends(get_conn)) -> dict:
    """How often reviewers overturn the judge, the criterion check and proposed links, by week."""
    rows = [dict(r) for r in monitoring.agreement(conn, weeks)]
    return {"weeks": rows, "totals": monitoring.totals(rows)}
