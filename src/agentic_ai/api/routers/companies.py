"""Overview data and company profiles."""

import psycopg
from fastapi import APIRouter, Depends, HTTPException

from agentic_ai.api import services
from agentic_ai.api.deps import get_conn
from agentic_ai.api.schemas import Company

router = APIRouter(prefix="/api", tags=["companies"])


@router.get("/overview")
def get_overview(segment: str | None = None, conn: psycopg.Connection = Depends(get_conn)) -> dict:
    """Heatmap cells (company x quarter), document coverage and summary tiles."""
    return services.overview(conn, segment)


@router.get("/companies", response_model=list[Company])
def list_companies(conn: psycopg.Connection = Depends(get_conn)):
    return services.companies(conn)


@router.get("/companies/{ticker}")
def get_company(ticker: str, conn: psycopg.Connection = Depends(get_conn)) -> dict:
    """A company's profile, initiative timeline (with gone-quiet flags) and KPI values."""
    data = services.company(conn, ticker.upper())
    if data is None:
        raise HTTPException(404, f"No company {ticker}")
    return data
